"""자동매수 SHADOW 엔진: 단일 작업자 30초 tick (설계 §8.2).

- 모든 키움 호출은 DB 트랜잭션 밖에서 하고, 호출 전후로 lease 를 갱신한다 (잃으면 즉시 중단·쓰기 없음).
- 종목당 시세는 tick 안에서 한 번만 조회하고, 그 종목의 모든 주문·포지션을 한 트랜잭션에서 처리한다.
- 원장 오류(StaleState·IntegrityError·ValueError 등)는 항목 단위 SAVEPOINT 로 격리하고 URGENT 이벤트를 남긴다 (R10).
"""
from __future__ import annotations

import json
import logging
import time
from collections import Counter
from contextlib import contextmanager
from datetime import timedelta
from decimal import Decimal
from typing import Callable

from trading.auto_buy_us import ledger, strategy
from trading.auto_buy_us.decision import confirm_stop, exit_limit, open_check, plan_entries, stop_check
from trading.auto_buy_us.executor import ShadowExecutor
from trading.auto_buy_us.fill_model import has_gap
from trading.auto_buy_us.limiter import BudgetExhausted, CallBudget, JournalBudgetState, RateLimited
from trading.auto_buy_us.market import AFTER_CLOSE, AccountSnapshot, AuthFailed, ReadBlocked, auth_failure, close_guard
from trading.auto_buy_us.settings import STRATEGIES
from trading.auto_buy_us.signals import capture_day
from trading.auto_buy_us.store import LeaseLost, Store
from trading.auto_stop.us_calendar import market_clock, next_session, ny_date, session_for

log = logging.getLogger(__name__)

QUOTE_JITTER_SEC = 5          # 30초 tick 지터로 60초 간격 조회가 한 tick 밀리지 않게 하는 여유
SNAPSHOT_RETRY_SEC = 300      # 불완전한 계좌 스냅샷 재시도 간격
ERROR_DEDUPE_SEC = 3600       # 같은 (step, 오류) 알림 반복 억제
ERROR_KEY_CHARS = 200
NOTIFY_BATCH = 20
RT_ERRORS, RT_CLOSED, RT_EXCHANGES = "consecutive_errors", "closed_day", "exchanges"
RT_TOKEN, RT_HEARTBEAT, RT_PENDING_DAY = "token_invalid", "heartbeat", "sleeve_pending_day"
RT_NOTIFY_INFLIGHT = "notify_inflight"
RT_CLOSE_FAILED = "close_failed"
RT_AUTH = "auth_state"
AUTH_RETRY_SEC = 60        # 인증 실패 뒤 시장 어댑터(토큰 발급) 재시도 간격. 키움 공식 제한이 아니라 반복 발급 방지용 내부 정책
RT_ERROR_DEDUPE = "error_dedupe"


def _dec(v) -> Decimal | None:
    return None if v is None else Decimal(str(v))


class Engine:
    def __init__(self, store: Store, market_factory: Callable[[CallBudget, bool], object], settings, *,
                 session_factory, budget: CallBudget, clock=time.time, owner: str, executor=None, notifier=None,
                 reporter=None):
        self.store, self.market_factory, self.settings = store, market_factory, settings
        self.session_factory, self.budget, self.clock, self.owner = session_factory, budget, clock, owner
        self.executor = executor or ShadowExecutor()
        self.notifier, self.reporter = notifier, reporter
        self._reset()

    def _reset(self):
        self._token = None
        self._market = None
        self._market_failed = False
        self._forced = False
        self._errors: list = []
        self.actions: Counter = Counter()

    # ── tick ─────────────────────────────────────────────────────
    def tick(self) -> dict:
        s = self.settings
        if s.mode != "SHADOW":
            return {"status": "OFF", "phase": "CLOSED", "calls": 0, "actions": {}}
        self._reset()
        now = self.clock()
        clk = market_clock(now, s)
        phase = "REGULAR" if clk.is_open else ("AFTER_CLOSE" if clk.after_close else "CLOSED")
        out = {"status": "OK", "phase": phase, "calls": 0, "actions": {}}
        token = self.store.acquire_lease(self.owner, now, s.lease_sec)
        if not token:
            out["status"] = "LEASE_BUSY"
            return out
        self._token = token
        self.store.set_fence(self.owner, token, self.clock)    # 이후 모든 쓰기 tx 가 lease·token 을 확인한다
        self.budget.attach_state(JournalBudgetState(self.store, self.clock))   # 호출 제한 영속 상태 (lease 안에서만)
        try:
            return self._tick_owned(now, clk, out)
        finally:
            self.budget.attach_state(None)
            self.store.clear_fence()

    def _tick_owned(self, now, clk, out) -> dict:
        s = self.settings
        lost = False
        try:
            if s.kill:
                out["status"] = "KILLED"
                self._expire_killed(now, clk)          # DB 전용 (호출 없음): 기한이 지난 PLANNED → BLOCKED(KILLED)
            else:
                self.budget.start_tick()
                out["status"] = self._work(now, clk)
        except LeaseLost:
            lost = True
            out["status"] = "LEASE_LOST"
        except Exception as exc:
            out["status"] = "ERROR"
            self._note_error("tick", {}, exc, kind="TICK_ERROR")   # _finish 에서 중복 억제 후 기록
        out["calls"] = self.budget.calls_this_tick
        out["actions"] = dict(self.actions)
        if not lost:
            try:
                self._renew()                  # 마무리 쓰기 전 lease 확인: 잃었으면 쓰지도 해제하지도 않는다
            except LeaseLost:
                lost = True
                out["status"] = "LEASE_LOST"
        if not lost:
            try:
                self._finish()
            except LeaseLost:
                out["status"] = "LEASE_LOST"          # 마무리 쓰기 도중 lease 상실: 해제도 하지 않는다
                return out
            except BaseException:
                self.store.release_lease(self.owner, token=self._token)
                raise
            self.store.release_lease(self.owner, token=self._token)
        return out

    def _renew(self):
        self.store.renew_lease(self.owner, self.clock(), self.settings.lease_sec, token=self._token)

    def _work(self, now, clk) -> str:
        s = self.settings
        with self.store.read() as db:
            errors = Store.get_runtime(db, RT_ERRORS) or 0
            auth = dict(Store.get_runtime(db, RT_AUTH) or {})
        # 인증 미복구 중에는 재시도 간격 동안 조회 자체를 하지 않으므로 신규 판단이 생기지 않는다. 재시도에서 실제 유효
        # 응답을 받으면 그것이 복구 근거라 그 tick 의 판단은 정상 진행한다 (held 에 섞지 않는다).
        held = errors >= s.max_consecutive_errors
        try:
            status = self._work_inner(now, clk, held)
        except AuthFailed as exc:
            self._auth_failed(now, exc, "read")
            self._save_token_flag()
            return "AUTH_ERROR"
        with self.store.read() as db:
            if (Store.get_runtime(db, RT_AUTH) or {}).get("open"):
                return "AUTH_ERROR"
        return status

    def _work_inner(self, now, clk, held: bool) -> str:
        last = self._last_closed_session(now)
        self._expire_due(now)
        closed = True
        if last is not None:
            closed = self._close_session(last, now)
        if clk.is_open and not closed:
            # 직전 세션 마감(이월) 실패: 전날 매도 주문이 남아 있을 수 있으므로 이번 tick 은 시세 조회·체결을 하지 않는다
            self.actions["close_hold"] += 1
            self._save_token_flag()
            return "CLOSE_HOLD"
        if clk.is_open:
            self._regular(now, clk, held)
        elif last is not None:
            self._after_close(now, last)
        self._save_token_flag()
        return "ERROR_HOLD" if held and clk.is_open else "OK"

    # ── 오류 격리 ────────────────────────────────────────────────
    def _note_error(self, step: str, ctx: dict, exc: BaseException, *, level: str = "URGENT",
                    kind: str = "LEDGER_ERROR"):
        log.error("[자동매수 SHADOW] %s 오류 %s: %r", step, ctx, exc, exc_info=exc)
        key = f"{step}|{type(exc).__name__}: {str(exc)[:ERROR_KEY_CHARS]}"
        self._errors.append((level, kind, step, ctx, f"{type(exc).__name__}: {exc}", key))

    @contextmanager
    def _guard(self, db, step: str, **ctx):
        """항목 단위 SAVEPOINT. 실패하면 그 항목만 되돌리고 오류를 모은다 (같은 tick 에 재시도하지 않는다)."""
        db.execute("SAVEPOINT abu_guard")
        try:
            yield
        except LeaseLost:
            raise
        except Exception as exc:
            db.execute("ROLLBACK TO abu_guard")
            db.execute("RELEASE abu_guard")
            self._note_error(step, ctx, exc)
        else:
            db.execute("RELEASE abu_guard")

    def _flush_errors(self, now):
        if not self._errors:
            return
        errors, self._errors = self._errors, []
        with self.store.tx() as db:
            seen = {k: t for k, t in (Store.get_runtime(db, RT_ERROR_DEDUPE) or {}).items()
                    if now - t < ERROR_DEDUPE_SEC}             # 창 밖 항목 정리
            for level, kind, step, ctx, text, key in errors:
                if key in seen:
                    continue
                seen[key] = now
                Store.event(db, level, kind, now, step=step, error=text, **ctx)
            Store.set_runtime(db, RT_ERROR_DEDUPE, seen)

    # ── 시장 어댑터 (tick 당 지연 생성) ───────────────────────────
    def _mkt(self):
        if self._market is not None or self._market_failed:
            return self._market
        with self.store.read() as db:
            force = bool(Store.get_runtime(db, RT_TOKEN))
            auth = dict(Store.get_runtime(db, RT_AUTH) or {})
        if auth.get("open") and self.clock() < float(auth.get("next_retry_at") or 0):
            self._market_failed = True                 # 인증 실패 뒤 재시도 간격 안: 토큰 발급·조회를 하지 않는다
            self.actions["auth_retry_wait"] += 1
            return None
        self._renew()
        try:
            self._market = self.market_factory(self.budget, force)
            self._forced = force
        except (BudgetExhausted, RateLimited):
            self._market_failed = True
        except LeaseLost:
            raise
        except ReadBlocked as exc:
            self._market_failed = True
            self._note_error("market_build", {}, exc, level="WARN", kind="READ_BLOCKED")
        except Exception as exc:
            self._market_failed = True
            if auth_failure(exc):
                raise AuthFailed(f"시장 어댑터 생성(토큰 발급) 인증 실패: {type(exc).__name__}: {exc}") from exc
            self._note_error("market_build", {}, exc)
        else:
            self._renew()
        return self._market

    def _auth_failed(self, now, exc, where):
        """인증 실패 기록: auth_state 열기·재시도 시각, 연속 오류 +1, URGENT AUTH_FAILED (중복 억제)."""
        self.actions["auth_failed"] += 1
        with self.store.tx() as db:
            st = dict(Store.get_runtime(db, RT_AUTH) or {})
            if not st.get("open"):
                st.update(open=True, first_at=now, count=0)
            st.update(last_at=now, count=int(st.get("count") or 0) + 1, where=where,
                      error=f"{type(exc).__name__}: {str(exc)[:200]}", next_retry_at=now + AUTH_RETRY_SEC)
            Store.set_runtime(db, RT_AUTH, st)
        self._set_errors(None)
        self._note_error("auth", {"where": where}, exc, kind="AUTH_FAILED")

    def _auth_ok(self, now):
        """실제 응답을 받았다: 열린 인증 장애를 닫는다 (INFO AUTH_RECOVERED)."""
        with self.store.read() as db:
            st = dict(Store.get_runtime(db, RT_AUTH) or {})
        if not st.get("open"):
            return
        with self.store.tx() as db:
            Store.set_runtime(db, RT_AUTH, {"open": False, "recovered_at": now, "last": st})
            Store.event(db, "INFO", "AUTH_RECOVERED", now, failures=st.get("count"), first_at=st.get("first_at"))
        self.actions["auth_recovered"] += 1

    def _save_token_flag(self):
        m = self._market
        if m is None:
            return
        flag = bool(getattr(m, "token_invalid", False))
        if flag or self._forced:
            with self.store.tx() as db:
                Store.set_runtime(db, RT_TOKEN, flag)

    def _call(self, fn, *args):
        """키움 호출 1건: 전후 lease 갱신. Budget/RateLimited 는 호출자가 처리."""
        self._renew()
        result = fn(*args)
        self._renew()
        return result

    # ── 세션 계산 ────────────────────────────────────────────────
    def _session(self, day):
        s = self.settings
        return session_for(day, extra_closed=s.extra_closed_dates, extra_early=s.extra_early_close_dates)

    def _last_closed_session(self, now):
        today = ny_date(now)
        for i in range(11):
            sess = self._session(today - timedelta(days=i))
            if sess is not None and sess.close_ts <= now:
                return sess
        return None

    def _next_session(self, day):
        s = self.settings
        return next_session(day, extra_closed=s.extra_closed_dates, extra_early=s.extra_early_close_dates)

    # ── 만료 처리 (DB 전용) ───────────────────────────────────────
    def _expire_killed(self, now, clk):
        self._expire_due(now, killed=True)
        if clk.is_open and clk.session.open_ts + self.settings.open_check_wait_min * 60 <= now:
            self._expire_not_started(now, clk.session.day.isoformat(), killed=True)

    def _expire_due(self, now, killed: bool = False):
        """expires_at 이 지난 BUY 를 종료한다. closed_day 와 무관하게 매 tick 실행하며 실패한 쓰기는 같은 tick 에 재시도하지 않는다."""
        s = self.settings
        with self.store.read() as db:
            due = [dict(r) for r in db.execute(
                "SELECT * FROM abu_orders WHERE side='BUY' AND state IN ('PLANNED','WORKING') "
                "AND expires_at IS NOT NULL AND expires_at<=? ORDER BY id", (now,))]
        for o in due:
            try:
                with self.store.tx() as db:
                    with self._guard(db, "session_close", order_id=o["id"], ticker=o["ticker"]):
                        close_ts = o["expires_at"]
                        if o["state"] == "WORKING":
                            valid = [r[0] for r in db.execute(
                                "SELECT received_at FROM abu_quotes WHERE ticker=? AND valid=1 "
                                "AND received_at BETWEEN ? AND ?", (o["ticker"], o["created_at"], close_ts))]
                            gap = has_gap(valid, o["created_at"], close_ts, s.gap_max_sec)
                            to = "EXPIRED_UNOBSERVED" if gap else "EXPIRED"
                            ledger.end_buy(db, o["id"], to, "SESSION_CLOSE", now)
                        elif killed:
                            to = "BLOCKED"
                            ledger.end_buy(db, o["id"], to, "KILLED", now)
                        else:
                            to = "NOT_STARTED"
                            ledger.end_buy(db, o["id"], to, "NO_VALID_QUOTE", now)
                        self.actions[to.lower()] += 1
            except LeaseLost:
                raise
            except Exception as exc:
                self._note_error("session_close_tx", {"order_id": o["id"]}, exc)

    # ── 세션 마감 처리 (DB 전용) ──────────────────────────────────
    def _close_session(self, sess, now) -> bool:
        """직전 세션 마감 처리. 이월(carry-over)과 마감 완료 기록을 한 트랜잭션으로 묶는다.

        이월 중 하나라도 실패하면 전부 되돌리고 마감 완료일을 기록하지 않는다 (다음 tick 에 처음부터 재실행, 중복 없음).
        반환: 마감 완료 여부. False 면 호출자는 신규 체결·성과 확정을 보류한다. 보고서 생성 실패는 마감을 막지 않는다.
        """
        day = sess.day.isoformat()
        s = self.settings
        with self.store.read() as db:
            if Store.get_runtime(db, RT_CLOSED) == day:
                return True
            has_sleeves = db.execute("SELECT 1 FROM abu_sleeves LIMIT 1").fetchone() is not None
        try:
            with self.store.tx() as db:
                sell_days = [r[0] for r in db.execute(
                    "SELECT DISTINCT session_day FROM abu_orders WHERE side='SELL' AND state='WORKING' "
                    "AND session_day<=? ORDER BY session_day", (day,))]
                for d in sell_days:
                    ids = ledger.carry_over(db, d, now, max_carry_over=s.max_carry_over_sessions)
                    self.actions["carry_over"] += len(ids)
                if self.reporter is not None and has_sleeves:
                    with self._guard(db, "reporter", session_day=day):
                        self.reporter(db, day, now)
                Store.set_runtime(db, RT_CLOSED, day)
                Store.set_runtime(db, RT_CLOSE_FAILED, None)
        except LeaseLost:
            raise
        except Exception as exc:
            self.actions["close_failed"] += 1
            self._note_error("close_session", {"session_day": day}, exc, kind="CLOSE_FAILED")
            with self.store.tx() as db:
                Store.set_runtime(db, RT_CLOSE_FAILED, {"session_day": day, "at": now,
                                                        "error": f"{type(exc).__name__}: {str(exc)[:200]}"})
            return False
        return True

    # ── 마감 후 / 휴장: 신호 수집·계획 ────────────────────────────
    def _after_close(self, now, last):
        day = last.day.isoformat()
        nxt = self._next_session(last.day)
        if nxt is None or now >= nxt.open_ts:
            return
        with self.store.read() as db:
            row = db.execute("SELECT status FROM abu_signal_days WHERE session_day=?", (day,)).fetchone()
            status = row["status"] if row else None
            planned = db.execute("SELECT 1 FROM abu_decisions WHERE session_day=? LIMIT 1",
                                 (nxt.day.isoformat(),)).fetchone()
        if status is None:
            try:
                status = capture_day(self.store, self.session_factory, last.day, now, self.settings)
            except LeaseLost:
                raise
            except Exception as exc:
                self._note_error("capture", {"session_day": day}, exc)
                return
            if status == "CAPTURED":
                self.actions["captured"] += 1
        if status != "CAPTURED" or planned:
            return
        try:
            self._plan(now, last, nxt)
        except (BudgetExhausted, RateLimited):
            self.actions["plan_deferred"] += 1

    def _snapshot_row(self, last):
        with self.store.read() as db:
            r = db.execute("SELECT * FROM abu_account_snapshots WHERE at>=? ORDER BY id DESC LIMIT 1",
                           (last.close_ts,)).fetchone()
            sleeves = db.execute("SELECT COUNT(*) FROM abu_sleeves").fetchone()[0]
        return (dict(r) if r else None), sleeves

    @staticmethod
    def _as_snapshot(r) -> AccountSnapshot:
        return AccountSnapshot(r["at"], _dec(r["net_asset_usd"]), _dec(r["orderable_cash_usd"]),
                               r["holdings_count"], bool(r["complete"]), r["reason"])

    def _plan(self, now, last, nxt):
        s = self.settings
        pday = nxt.day.isoformat()
        snap, sleeves = self._snapshot_row(last)
        stale = snap is not None and not snap["complete"] and not sleeves and now - snap["at"] >= SNAPSHOT_RETRY_SEC
        if snap is None or stale:
            market = self._mkt()
            if market is None:
                return
            fresh = self._call(market.account_snapshot)
            if fresh.complete:
                self._auth_ok(self.clock())
            try:
                with self.store.tx() as db:
                    ledger.record_account_snapshot(db, fresh)
            except LeaseLost:
                raise
            except Exception as exc:
                self._note_error("record_account_snapshot", {}, exc)
                return
            snap, sleeves = self._snapshot_row(last)
        if not sleeves:
            ok = False
            if snap["complete"]:
                try:
                    with self.store.tx() as db:
                        ledger.init_sleeves(db, self._as_snapshot(snap), now)
                    ok = True
                except ValueError:
                    ok = False
                except LeaseLost:
                    raise
                except Exception as exc:
                    self._note_error("init_sleeves", {}, exc)
                    return
            if not ok:
                with self.store.tx() as db:
                    if Store.get_runtime(db, RT_PENDING_DAY) != pday:
                        Store.set_runtime(db, RT_PENDING_DAY, pday)
                        Store.event(db, "WARN", "SLEEVE_INIT_PENDING", now, session_day=pday,
                                    reason=snap["reason"])
                return
        with self.store.read() as db:
            signals = [dict(r) for r in db.execute(
                "SELECT * FROM abu_signals WHERE session_day=? ORDER BY id", (last.day.isoformat(),))]
            exchanges = dict(Store.get_runtime(db, RT_EXCHANGES) or {})
        eligible = sorted({sig["ticker"] for sig in signals
                           if any(strategy.evaluate(sig)[pool][0] for pool in ("B00", "B01"))})
        missing = [t for t in eligible if t not in exchanges]
        if missing:
            market = self._mkt()
            if market is None:
                return
            try:
                for t in missing:
                    exchanges[t] = self._call(market.resolve_exchange, t)
            except (BudgetExhausted, RateLimited, AuthFailed):
                self._save_exchanges(exchanges)      # 진행분 보존 (LeaseLost 는 쓰기 없이 전파)
                raise
            self._save_exchanges(exchanges)
        all_plans = []
        with self.store.read() as db:
            for name in STRATEGIES:
                state, held = ledger.sleeve_inputs(db, name)
                plans = plan_entries(signals, name, state, held, exchanges, pday)
                all_plans.extend(plans)
        live_block = self._live_block(all_plans, snap)
        try:
            with self.store.tx() as db:
                ledger.save_plans(db, all_plans, now, live_block, expires_at=nxt.close_ts)
                Store.set_runtime(db, RT_EXCHANGES, {t: e for t, e in exchanges.items() if e is not None})
        except LeaseLost:
            raise
        except Exception as exc:
            self._note_error("save_plans", {"session_day": pday}, exc)
            return
        self.actions["plans_saved"] += sum(1 for p in all_plans if p.verdict == "PLANNED")

    def _save_exchanges(self, exchanges: dict):
        with self.store.tx() as db:
            Store.set_runtime(db, RT_EXCHANGES, exchanges)

    @staticmethod
    def _live_block(plans, snap) -> dict:
        block = {}
        if not snap["complete"]:
            return {(p.strategy, p.ticker): "LIVE_ACCOUNT_SNAPSHOT_INCOMPLETE" for p in plans
                    if p.verdict == "PLANNED"}
        orderable = _dec(snap["orderable_cash_usd"])
        if orderable is None:                       # 순자산은 확인됐지만 주문가능금액(fc_ord_alowa)을 모름
            return {(p.strategy, p.ticker): "LIVE_ORDERABLE_CASH_UNKNOWN" for p in plans if p.verdict == "PLANNED"}
        cum: dict = {}
        for p in plans:
            if p.verdict != "PLANNED":
                continue
            cum[p.strategy] = cum.get(p.strategy, 0.0) + p.reserved_cash
            if Decimal(str(cum[p.strategy])) > orderable:
                block[(p.strategy, p.ticker)] = "LIVE_INSUFFICIENT_ORDERABLE_CASH"
        return block

    # ── 정규장 ───────────────────────────────────────────────────
    def _watch(self, now, today: str, held: bool) -> list:
        s = self.settings
        with self.store.read() as db:
            rows = []
            for sql, args in (
                ("SELECT ticker, exchange FROM abu_orders WHERE side='SELL' AND state='WORKING' ORDER BY id", ()),
                ("SELECT ticker, exchange FROM abu_positions WHERE state IN ('OPEN','EXITING','NEEDS_REVIEW') "
                 "ORDER BY id", ()),                    # ② 보유 (NEEDS_REVIEW 는 가격만 감시)
                ("SELECT ticker, exchange FROM abu_orders WHERE side='BUY' AND state='WORKING' AND session_day=? "
                 "AND expires_at>? ORDER BY id", (today, now)),
                ("SELECT ticker, exchange FROM abu_orders WHERE side='BUY' AND state='PLANNED' AND session_day=? "
                 "AND expires_at>? ORDER BY id", (today, now))):
                rows.extend((r["ticker"], r["exchange"]) for r in db.execute(sql, args))
            seen, watch = set(), []
            for ticker, ex in rows:
                if ex is None or ticker in seen:
                    continue
                seen.add(ticker)
                last = db.execute("SELECT MAX(requested_at) FROM abu_quotes WHERE ticker=?", (ticker,)).fetchone()[0]
                if held or last is None or now - last >= s.quote_interval_sec - QUOTE_JITTER_SEC:
                    watch.append((ticker, ex))
        return watch[:1] if held else watch[:s.max_watch]

    def _regular(self, now, clk, held: bool):
        s = self.settings
        today = clk.session.day.isoformat()
        if clk.session.open_ts + s.open_check_wait_min * 60 <= now:
            self._expire_not_started(now, today)       # 시세 루프 전: 기한이 지난 PLANNED 는 시작하지 않는다
        watch = self._watch(now, today, held)
        valid_n = invalid_n = 0
        rate_limited = False
        market = self._mkt() if watch else None
        for ticker, ex in watch if market is not None else ():
            if self.clock() >= clk.session.close_ts:
                self.actions["after_close_stop"] += 1
                break                                   # 마감 이후에는 조회하지 않는다
            try:
                self._renew()
                q = close_guard(market.quote(ticker, ex), clk.session)
                self._renew()
            except RateLimited:
                rate_limited = True
                self.actions["rate_limited"] += 1
                break
            except BudgetExhausted:
                self.actions["budget_skip"] += 1
                break
            if q.valid:
                valid_n += 1
            elif q.invalid_reason != AFTER_CLOSE:       # 마감 이후 시세는 조회 오류가 아니다
                invalid_n += 1
            try:
                self._process_ticker(market, ticker, ex, q, clk, held)
            except (RateLimited, BudgetExhausted) as exc:
                rate_limited = rate_limited or isinstance(exc, RateLimited)
                break
            if held and q.valid:
                break
        if valid_n:
            self._auth_ok(self.clock())
            self._set_errors(0)
        elif invalid_n or rate_limited:
            self._set_errors(None)

    def _set_errors(self, value):
        with self.store.tx() as db:
            cur = Store.get_runtime(db, RT_ERRORS) or 0
            new = 0 if value == 0 else cur + 1
            if new != cur:
                Store.set_runtime(db, RT_ERRORS, new)

    def _expire_not_started(self, now, today: str, killed: bool = False):
        to, reason = ("BLOCKED", "KILLED") if killed else ("NOT_STARTED", "NO_VALID_QUOTE_30M")
        with self.store.tx() as db:
            for o in db.execute("SELECT id, ticker FROM abu_orders WHERE side='BUY' AND state='PLANNED' "
                                "AND session_day=?", (today,)).fetchall():
                with self._guard(db, "not_started", order_id=o["id"], ticker=o["ticker"]):
                    ledger.end_buy(db, o["id"], to, reason, now)
                    self.actions[to.lower()] += 1

    def _process_ticker(self, market, ticker, ex, q, clk, held: bool):
        now = self.clock()
        confirms: list = []
        try:
            with self.store.tx() as db:
                q_id = ledger.record_quote(db, q)
                self.actions["quotes"] += 1
                if q.valid:
                    confirms = self._apply_quote(db, ticker, q, q_id, now, clk, held)
        except LeaseLost:
            raise
        except Exception as exc:
            self._note_error("ticker_tx", {"ticker": ticker}, exc)
            return
        if confirms:
            self._confirm(market, ticker, ex, confirms, clk)

    def _apply_quote(self, db, ticker, q, q_id, now, clk, held: bool) -> list:
        s, ex = self.settings, self.executor
        orders = [dict(r) for r in db.execute(
            "SELECT o.*, d.stop_price AS dec_stop FROM abu_orders o LEFT JOIN abu_decisions d "
            "ON d.id=o.decision_id WHERE o.ticker=? AND o.state IN ('PLANNED','WORKING') ORDER BY o.id", (ticker,))]
        positions = [dict(r) for r in db.execute(
            "SELECT * FROM abu_positions WHERE ticker=? AND state IN ('OPEN','EXITING','NEEDS_REVIEW') ORDER BY id",
            (ticker,))]
        pos_by_id = {p["id"]: p for p in positions}
        sell_open = {o["position_id"] for o in orders if o["side"] == "SELL"}
        confirms: list = []

        today = clk.session.day.isoformat()
        for o in orders:
            if o["side"] != "BUY" or o["session_day"] != today or not (o["expires_at"] or 0) > now:
                continue            # 이전 세션 BUY 는 만료 처리 몫이다 (다음 세션 시세로 시작·체결 금지)
            with self._guard(db, "buy", order_id=o["id"], ticker=ticker):
                if o["state"] == "PLANNED":
                    # 개장 30분 개시 기한을 상태 전환 직전에 다시 본다 (tick 시작 시각이 아니라 시세 수신·쓰기 시각).
                    if max(self.clock(), q.received_at) >= clk.session.open_ts + s.open_check_wait_min * 60:
                        ledger.end_buy(db, o["id"], "NOT_STARTED", "NO_VALID_QUOTE_30M", now)
                        self.actions["not_started"] += 1
                        continue
                    if held:            # 오류 보류 중 유효 시세: 시작하지 않고 BLOCKED
                        ledger.end_buy(db, o["id"], "BLOCKED", "ERROR_HOLD", now)
                        self.actions["blocked"] += 1
                        continue
                    verdict = open_check(Decimal(o["dec_stop"]), q.price)
                    ref = ""
                    if verdict.ok and ledger.buy_cash_short(db, o["id"]):
                        ledger.end_buy(db, o["id"], "BLOCKED", "INSUFFICIENT_CASH", now)
                        self.actions["blocked"] += 1
                        continue
                    if verdict.ok:
                        res = ex.submit(o)
                        if res.status != "ACCEPTED":
                            ledger.end_buy(db, o["id"], "BLOCKED", f"SUBMIT_{res.status}", now)
                            self.actions["blocked"] += 1
                            continue
                        ref = res.ref
                    self.actions["buy_" + ledger.start_buy(db, o["id"], q_id, q, verdict, ref, now).lower()] += 1
                else:
                    obs = ex.observe(o, q)
                    if obs.state == "FILLED":
                        ledger.record_buy_fill(db, o["id"], obs.price, q_id, now)
                        self.actions["buy_filled"] += 1

        for p in positions:
            with self._guard(db, "position", position_id=p["id"], ticker=ticker):
                prev = _dec(p["last_valid_price"])
                if p["state"] == "NEEDS_REVIEW":
                    ledger.set_last_price(db, p["id"], q.price, now)    # 가격만: 손절·주문 없음 (자동 해소 없음)
                elif p["state"] == "OPEN":
                    v = stop_check(Decimal(p["initial_stop"]), q.price, prev, s)
                    if v.action == "CONFIRM":
                        if not held:
                            confirms.append((p["id"], q.price))
                        continue
                    ledger.set_last_price(db, p["id"], q.price, now)
                    if v.action == "TRIGGER" and not held:
                        if clk.before_cutoff:
                            self._trigger(db, p, q_id, q, "ORIGINAL", now, clk)
                        else:
                            ledger.defer_stop(db, p["id"], now)
                            self.actions["stop_deferred"] += 1
                else:
                    ledger.set_last_price(db, p["id"], q.price, now)
                    if p["id"] not in sell_open and clk.before_cutoff and not held:
                        self._trigger(db, p, q_id, q, "CARRY_OVER", now, clk)

        for o in orders:
            if o["side"] != "SELL":
                continue
            if o["session_day"] != today:
                # 이전 거래일 매도 주문은 마감 이월로만 정리한다. 현재 거래일 시세로 체결·재가격하지 않는다.
                self.actions["stale_sell_skipped"] += 1
                self._note_error("stale_sell", {"order_id": o["id"], "ticker": ticker, "session_day": o["session_day"]},
                                 RuntimeError("이전 거래일 매도 주문이 WORKING 으로 남아 있습니다 (마감 이월 미완료)."),
                                 kind="STALE_SELL_ORDER")
                continue
            with self._guard(db, "sell", order_id=o["id"], ticker=ticker):
                obs = ex.observe(o, q)
                if obs.state == "FILLED":
                    ledger.record_sell_fill(db, o["id"], obs.price, q_id, now)
                    self.actions["sell_filled"] += 1
                    continue
                pos = pos_by_id.get(o["position_id"])
                if (pos is not None and not held and clk.before_cutoff
                        and now - o["created_at"] >= s.replace_after_sec
                        and pos["session_replace_count"] < s.max_replaces_per_session):
                    try:
                        limit = exit_limit(q.price, s)
                    except ValueError as exc:
                        ledger.needs_review(db, pos["id"], str(exc), now)
                        self.actions["needs_review"] += 1
                        continue
                    ledger.reprice_sell(db, o["id"], limit, q_id, q.as_of, now)
                    self.actions["sell_repriced"] += 1
        return confirms

    def _trigger(self, db, pos, q_id, q, kind, now, clk):
        try:
            limit = exit_limit(q.price, self.settings)
        except ValueError as exc:
            ledger.needs_review(db, pos["id"], str(exc), now)
            self.actions["needs_review"] += 1
            return
        ledger.trigger_stop(db, pos["id"], q_id, limit, q.as_of, kind, now, session_day=clk.session.day.isoformat())
        self.actions["stop_" + kind.lower()] += 1

    def _confirm(self, market, ticker, ex, items: list, clk):
        """급변 시세 확인: 같은 tick 안에서 종목당 1회 재조회 (호출은 tx 밖, 두 번째 시세는 별도 tx 로 기록)."""
        s = self.settings
        self._renew()
        try:
            q2 = close_guard(market.quote(ticker, ex), clk.session)
        except (RateLimited, BudgetExhausted, AuthFailed) as exc:
            # 재확인 조회 실패: 급변을 확인할 수 없으므로 자동 판정을 멈추고 운영자 확인으로 넘긴다 (가상 체결 없음)
            self._review_unconfirmed(ticker, items, "JUMP_RECONFIRM_FAILED", f"{type(exc).__name__}: {exc}", None)
            raise
        self._renew()
        now = self.clock()
        if not q2.valid:
            self._review_unconfirmed(ticker, items, "JUMP_RECONFIRM_INVALID", q2.invalid_reason, q2)
            return
        try:
            with self.store.tx() as db:
                q2_id = ledger.record_quote(db, q2)
                self.actions["quotes"] += 1
                for pos_id, first in items:
                    with self._guard(db, "confirm", position_id=pos_id, ticker=ticker):
                        pos = db.execute("SELECT * FROM abu_positions WHERE id=?", (pos_id,)).fetchone()
                        if pos is None or pos["state"] != "OPEN":
                            continue
                        v = confirm_stop(first, q2.price, Decimal(pos["initial_stop"]), s)
                        if v.action == "REVIEW":
                            ledger.needs_review(db, pos_id, v.reason, now)
                            self.actions["needs_review"] += 1
                            continue
                        ledger.set_last_price(db, pos_id, q2.price, now)
                        if v.action == "TRIGGER":
                            if clk.before_cutoff:
                                self._trigger(db, pos, q2_id, q2, "ORIGINAL", now, clk)
                            else:
                                ledger.defer_stop(db, pos_id, now)
                                self.actions["stop_deferred"] += 1
        except LeaseLost:
            raise
        except Exception as exc:
            self._note_error("confirm_tx", {"ticker": ticker}, exc)

    def _review_unconfirmed(self, ticker, items: list, code: str, detail, q2):
        """급변 재확인이 무효·실패: OPEN 포지션을 NEEDS_REVIEW 로 (실패 근거 보존, 매도·체결 없음)."""
        now = self.clock()
        try:
            with self.store.tx() as db:
                q2_id = ledger.record_quote(db, q2) if q2 is not None else None
                for pos_id, first in items:
                    with self._guard(db, "confirm_review", position_id=pos_id, ticker=ticker):
                        pos = db.execute("SELECT state FROM abu_positions WHERE id=?", (pos_id,)).fetchone()
                        if pos is None or pos["state"] != "OPEN":
                            continue
                        reason = json.dumps({"code": code, "detail": str(detail)[:200], "first_price": str(first),
                                             "reconfirm_quote_id": q2_id}, ensure_ascii=False)
                        ledger.needs_review(db, pos_id, reason, now)
                        self.actions["needs_review"] += 1
        except LeaseLost:
            raise
        except Exception as exc:
            self._note_error("confirm_review_tx", {"ticker": ticker}, exc)

    # ── tick 마무리 ──────────────────────────────────────────────
    def _finish(self):
        now = self.clock()
        stats = self.budget.drain_stats()
        self._flush_errors(now)
        with self.store.tx() as db:
            for (api_id, outcome), n in stats.items():
                Store.count_api(db, now, api_id, outcome, n)
            Store.set_runtime(db, RT_HEARTBEAT, now)
        self._notify()

    def _notify(self):
        """알림은 쓰기 트랜잭션 밖에서 보낸다. 외부 알림은 정확히 한 번을 보장할 수 없다 (최소 한 번, 중복 가능 표시).

        - 보내기 전에 fenced tx 로 `notify_inflight[event_id]` 를 기록하고, 보낸 뒤 같은 tx 에서 notified=1·inflight 제거.
        - lease 를 잃으면(갱신 실패·fenced tx 거부) 즉시 멈춘다. 남은 이벤트는 다음 작업자가 보낸다.
        - 이전 작업자가 inflight 로 남긴 이벤트는 보냈는지 알 수 없으므로 '#id 중복 가능' 을 붙여 다시 보낸다.
        """
        if self.notifier is None:
            return
        with self.store.read() as db:
            rows = [dict(r) for r in db.execute(
                "SELECT id, level, kind, details_json FROM abu_system_events "
                "WHERE notified=0 AND (level IN ('WARN','URGENT') OR kind='DAILY_REPORT') ORDER BY id LIMIT ?",
                (NOTIFY_BATCH,))]
            inflight = dict(Store.get_runtime(db, RT_NOTIFY_INFLIGHT) or {})
        for r in rows:
            key = str(r["id"])
            text = f"{r['kind']} {r['details_json'] or ''}".strip()
            if r["kind"] == "DAILY_REPORT":
                text = json.loads(r["details_json"] or "{}").get("text") or text
            if key in inflight:
                text = f"[#{key} 중복 가능: 이전 전송 결과 미확인] {text}"
            self._renew()                                       # LeaseLost 면 여기서 멈춘다
            with self.store.tx() as db:
                cur = dict(Store.get_runtime(db, RT_NOTIFY_INFLIGHT) or {})
                cur[key] = self.clock()
                Store.set_runtime(db, RT_NOTIFY_INFLIGHT, cur)
            try:
                sent = self.notifier(r["level"], text)
            except Exception:
                log.warning("[자동매수 SHADOW] 알림 전송 실패", exc_info=True)
                sent = False
            with self.store.tx() as db:                         # lease 를 잃었으면 LeaseLost (inflight 유지)
                cur = dict(Store.get_runtime(db, RT_NOTIFY_INFLIGHT) or {})
                if sent:
                    db.execute("UPDATE abu_system_events SET notified=1 WHERE id=? AND notified=0", (r["id"],))
                    cur.pop(key, None)
                elif key not in inflight:
                    cur.pop(key, None)                          # 확실한 실패: 다음 tick 에 그냥 다시 보낸다
                Store.set_runtime(db, RT_NOTIFY_INFLIGHT, cur)
