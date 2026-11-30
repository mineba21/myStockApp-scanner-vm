"""자동매수 SHADOW 엔진: 단일 작업자 30초 tick (설계 §8.2, 단순화 설계 10장).

- 작업자는 하나다: `<저널>.lock` 수명 flock(`WorkerLock`)을 첫 SHADOW tick 에서 잡고 프로세스가 끝날 때까지 쥔다.
  잡지 못하면 BUSY, 잠금 파일이 안전하지 않거나 교체되었으면 LOCK_REFUSED (HTTP·저널 쓰기 없음).
- 잠금 획득 직후 복구 점검(HTTP 없음)을 통과해야 정상 tick 이 시작된다. `recovery_hold` 가 있거나 정합성이 깨졌으면
  ERROR_HOLD (사람이 키를 지울 때까지, 자동 해소 없음), DB 잠금 대기 초과면 RECOVERY_RETRY.
- HTTP 는 잠금 획득 + `startup_cooldown_sec`(60초)과 저널 `api_cooldown_until` 중 늦은 시각 이후에만 보낸다.
- tick 의 첫 HTTP 전에 `api_phase` 를 기록하고 tick 이 끝나면 지운다. 남아 있으면 직전 작업자가 응답을 다 받지 못했다.
- 모든 키움 호출은 DB 트랜잭션 밖에서 한다. 종목당 시세는 tick 안에서 한 번만 조회하고, 그 종목의 모든 주문·포지션을
  한 트랜잭션에서 처리한다.
- 원장 오류(StaleState·IntegrityError·ValueError 등)는 항목 단위 SAVEPOINT 로 격리하고 URGENT 이벤트를 남긴다 (R10).
  SQLite 잠금 대기 초과는 WARN `LEDGER_BUSY` 로 집계하고 다음 tick 에 다시 처리한다.
- 매수 상태 머신(단순화 설계 7장): 개장 30분 안에 시작, 개장 60분(10:30 ET)까지 5분 미체결이면 재주문(최대 3회),
  7%·손절가·위험 조건이면 잔량 취소, 취소 확인 전에는 새 주문 없음. 취소 확인과 REPLACE 는 한 SAVEPOINT 에서 처리한다(C5).
  시각 판정은 max(쓰기 시각, 시세 수신 시각)으로 한다(C6). executor 체결 보고는 주문 누적 수량이며 원장 누적과의
  차이만 반영한다(늦은 부분체결 중복 방지).
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from collections import Counter
from contextlib import contextmanager
from datetime import date, timedelta
from decimal import Decimal
from typing import Callable

from trading.auto_buy_us import ledger, strategy
from trading.auto_buy_us.decision import (OpenVerdict, Reprice, chase_hit, confirm_stop, end_condition, exit_limit,
                                          open_check, plan_entries, reprice_check, stop_check)
from trading.auto_buy_us.executor import ShadowExecutor
from trading.auto_buy_us.fill_model import has_gap
from trading.auto_buy_us.limiter import BudgetExhausted, CallBudget, RateLimited
from trading.auto_buy_us.market import AFTER_CLOSE, AccountSnapshot, AuthFailed, ReadBlocked, auth_failure, close_guard
from trading.auto_buy_us.settings import STRATEGIES
from trading.auto_buy_us.signals import capture_day
from trading.auto_buy_us.store import Store
from trading.auto_buy_us.worker import LockFileRefused, WorkerLock, consistency_problems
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
RT_COOLDOWN = "api_cooldown_until"   # 429 쿨다운 종료 시각 (늘리기만 한다)
RT_PHASE = "api_phase"               # 미확정 전송 표지 {pid, lock_acquired_at, started_at}
RT_WORKER = "worker"                 # 잠금 보유자 {pid, lock_acquired_at, at}
RT_HOLD = "recovery_hold"            # 복구 점검 실패 영속 보류 {reason, at, pid}. 사람만 지운다
OPEN_STATES = ledger.OPEN_BUY_STATES          # 열린 주문 상태 (BUY 4개, SELL 은 WORKING 만 쓴다)
_OPEN_MARKS = ",".join("?" * len(OPEN_STATES))
_UNSETTLED = ("CANCEL_REQUESTED", "UNKNOWN")   # 취소 결과를 기다리는 BUY (예약 유지, 만료하지 않음)
# 주문 + 사이클 결정 값 (S=decision_price, K=stop_price, 계획 위험, 목표 수량). SELL 은 결정이 없어 NULL 이다.
_ORDER_SQL = ("SELECT o.*, d.decision_price AS dec_price, d.stop_price AS dec_stop, d.planned_risk AS dec_risk, "
              "d.qty AS dec_qty FROM abu_orders o LEFT JOIN abu_decisions d ON d.id=o.decision_id ")
# 저널 기록 실패 시 직접 알림의 중복 억제 (프로세스 메모리만, 저널 상태 없음): (저널 경로, 오류 키) → 마지막 전송 시각
_DIRECT_SENT: dict[tuple[str, str], float] = {}


def _dec(v) -> Decimal | None:
    return None if v is None else Decimal(str(v))


def _ledger_busy(exc: BaseException) -> bool:
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


class Engine:
    def __init__(self, store: Store, market_factory: Callable[[CallBudget, bool], object], settings, *,
                 session_factory, budget: CallBudget, lock: WorkerLock, clock=time.time, executor=None,
                 notifier=None, reporter=None):
        self.store, self.market_factory, self.settings = store, market_factory, settings
        self.session_factory, self.budget, self.lock, self.clock = session_factory, budget, lock, clock
        self.executor = executor or ShadowExecutor()
        self.notifier, self.reporter = notifier, reporter
        self._reset()

    def _reset(self):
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
        # 잠금 확인까지는 저널을 열지 않는다 (잠금 파일 이상이면 HTTP·저널 쓰기 없음).
        try:
            got = self.lock.try_acquire()
        except LockFileRefused as exc:
            log.error("[자동매수 SHADOW] 잠금 파일 거부: %s", exc)
            out.update(status="LOCK_REFUSED", reason=str(exc))
            return out
        if not got:
            out["status"] = "BUSY"
            return out
        if not self.lock.intact():
            reason = (f"쥐고 있는 잠금 파일이 삭제되었거나 교체되었습니다: {self.lock.path}. "
                      "다른 작업자가 생겼을 수 있어 API 호출과 주문 처리를 멈춥니다. 사람이 확인한 뒤 프로세스를 다시 시작해야 합니다.")
            log.error("[자동매수 SHADOW] %s", reason)
            out.update(status="LOCK_REFUSED", reason=reason)
            return out
        if not self.lock.recovered:
            held = self._recover(now)
            if held is not None:
                out["status"] = held
                if held == "ERROR_HOLD":
                    self._notify_safely()               # RECOVERY_FAILED(URGENT) 를 보낸다. 알림 표시 외에는 쓰지 않는다
                return out
        return self._tick_locked(now, clk, out)

    def _recover(self, now) -> str | None:
        """잠금 획득 직후 복구 점검 (HTTP 없음). 통과하면 None, 아니면 tick 상태 값."""
        try:
            try:
                with self.store.read() as db:
                    hold = Store.get_runtime(db, RT_HOLD)
                    cooldown = Store.get_runtime(db, RT_COOLDOWN)
                    phase = Store.get_runtime(db, RT_PHASE)
                    problems = [] if hold is not None else consistency_problems(db)
                cooldown = float(cooldown or 0)
            except sqlite3.OperationalError:
                raise
            except Exception as exc:                   # 읽지 못한 값 = 확인할 수 없음 → 보류
                hold, phase, cooldown = None, None, 0.0
                problems = [f"복구 점검 중 저널을 읽을 수 없습니다: {type(exc).__name__}: {str(exc)[:200]}"]
            if hold is not None:
                self.actions["recovery_hold"] += 1
                return "ERROR_HOLD"                       # 사람이 키를 지우면 다음 tick 에 다시 점검한다
            if problems:
                reason = "; ".join(problems)
                log.error("[자동매수 SHADOW] 복구 점검 실패, 자동매수를 보류합니다: %s", reason)
                try:
                    with self.store.tx() as db:
                        Store.set_runtime(db, RT_HOLD, {"reason": reason, "at": now, "pid": os.getpid()})
                        Store.event(db, "URGENT", "RECOVERY_FAILED", now, reason=reason, problems=problems[:20])
                except Exception:                      # 잠금 대기 초과 포함: 이번 tick 은 보류, 다음 tick 에 다시 점검
                    log.error("[자동매수 SHADOW] recovery_hold 기록 실패 (다음 tick 에 다시 점검)", exc_info=True)
                    self._notify_direct("URGENT", "RECOVERY_FAILED", f"recovery|RECOVERY_FAILED: {reason[:ERROR_KEY_CHARS]}",
                                        reason=reason,
                                        note="저널에 recovery_hold 를 기록하지 못했습니다. 다음 tick 에 다시 점검합니다.")
                return "ERROR_HOLD"
            if phase is not None:
                with self.store.tx() as db:
                    Store.event(db, "WARN", "API_PHASE_UNCLOSED", now, previous=phase,
                                note="직전 작업자가 tick 의 응답을 다 받기 전에 끝났습니다. 잠금 획득 후 쿨다운을 적용합니다.")
        except sqlite3.OperationalError as exc:
            log.warning("[자동매수 SHADOW] 복구 점검 DB 대기 초과, 다음 tick 에 다시 점검: %r", exc)
            self.actions["recovery_retry"] += 1
            return "RECOVERY_RETRY"
        self.budget.hold_until(max(self.lock.acquired_at + self.settings.startup_cooldown_sec, cooldown))
        self.lock.recovered = True
        return None

    def _tick_locked(self, now, clk, out) -> dict:
        s = self.settings
        self.budget.on_cooldown = self._persist_cooldown
        try:
            try:
                if s.kill:
                    out["status"] = "KILLED"
                    self._expire_killed(now, clk)          # DB 전용 (호출 없음): 기한이 지난 PLANNED → BLOCKED(KILLED)
                else:
                    self.budget.start_tick()
                    out["status"] = self._work(now, clk)
            except Exception as exc:
                out["status"] = "ERROR"
                self._note_error("tick", {}, exc, kind="TICK_ERROR")   # _finish 에서 중복 억제 후 기록
            out["calls"] = self.budget.calls_this_tick
            out["actions"] = dict(self.actions)
            self._finish()
        finally:
            self.budget.on_cooldown = None
        return out

    def _persist_cooldown(self, until: float) -> None:
        """429 쿨다운을 저널에 남긴다 (늘리기만). 실패해도 메모리 쿨다운은 걸려 있다 → URGENT."""
        try:
            with self.store.tx() as db:
                cur = Store.get_runtime(db, RT_COOLDOWN)
                Store.set_runtime(db, RT_COOLDOWN, max(float(cur or 0), float(until)))
        except Exception as exc:
            self._note_error("cooldown_persist", {"until": until}, exc, level="URGENT",
                             kind="COOLDOWN_PERSIST_FAILED", busy_as_warn=False)

    def _work(self, now, clk) -> str:
        s = self.settings
        with self.store.read() as db:
            errors = Store.get_runtime(db, RT_ERRORS) or 0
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
        self._settle_without_quote(now, clk)           # 재시작 직후에도 남은 CANCEL_REQUESTED/UNKNOWN 확인부터 (HTTP 없음)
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
                    kind: str = "LEDGER_ERROR", busy_as_warn: bool = True):
        """오류를 모은다 (_finish 에서 기록). SQLite 잠금 대기 초과는 WARN LEDGER_BUSY 로 낮춘다 (다음 tick 에 재처리).

        busy_as_warn=False 는 안전 장치 기록 실패(429 쿨다운 등)처럼 원인과 관계없이 URGENT 여야 하는 경우다.
        """
        log.error("[자동매수 SHADOW] %s 오류 %s: %r", step, ctx, exc, exc_info=exc)
        if busy_as_warn and _ledger_busy(exc):
            level, kind = "WARN", "LEDGER_BUSY"
            self.actions["ledger_busy"] += 1
        key = f"{step}|{type(exc).__name__}: {str(exc)[:ERROR_KEY_CHARS]}"
        self._errors.append((level, kind, step, ctx, f"{type(exc).__name__}: {exc}", key))

    @contextmanager
    def _guard(self, db, step: str, **ctx):
        """항목 단위 SAVEPOINT. 실패하면 그 항목만 되돌리고 오류를 모은다 (같은 tick 에 재시도하지 않는다)."""
        db.execute("SAVEPOINT abu_guard")
        try:
            yield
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
        try:
            with self.store.tx() as db:
                seen = {k: t for k, t in (Store.get_runtime(db, RT_ERROR_DEDUPE) or {}).items()
                        if now - t < ERROR_DEDUPE_SEC}             # 창 밖 항목 정리
                for level, kind, step, ctx, text, key in errors:
                    if key in seen:
                        continue
                    seen[key] = now
                    Store.event(db, level, kind, now, step=step, error=text, **ctx)
                Store.set_runtime(db, RT_ERROR_DEDUPE, seen)
        except Exception:
            # 저널에 쓸 수 없으면 URGENT 만 직접 보낸다 (중복 억제 상태 없음: 실패가 이어지면 tick 마다 다시 보낸다).
            log.error("[자동매수 SHADOW] 오류 이벤트 기록 실패, URGENT 는 직접 알립니다", exc_info=True)
            for level, kind, step, ctx, text, key in errors:
                if level == "URGENT":
                    self._notify_direct(level, kind, key, step=step, error=text, **ctx)

    # ── 시장 어댑터 (tick 당 지연 생성) ───────────────────────────
    def _mkt(self):
        if self._market is not None or self._market_failed:
            return self._market
        with self.store.read() as db:
            force = bool(Store.get_runtime(db, RT_TOKEN))
            auth = dict(Store.get_runtime(db, RT_AUTH) or {})
        now = self.clock()
        if auth.get("open") and now < float(auth.get("next_retry_at") or 0):
            self._market_failed = True                 # 인증 실패 뒤 재시도 간격 안: 토큰 발급·조회를 하지 않는다
            self.actions["auth_retry_wait"] += 1
            return None
        if self.budget.wait_remaining(now) > 0:
            self._market_failed = True                 # 429·재시작 쿨다운 중: 이번 tick 은 로컬 처리만 한다
            self.actions["api_cooldown_wait"] += 1
            return None
        try:
            with self.store.tx() as db:                # 첫 HTTP 전에 미확정 전송 표지를 남긴다 (실패하면 보내지 않는다)
                Store.set_runtime(db, RT_PHASE, {"pid": os.getpid(), "lock_acquired_at": self.lock.acquired_at,
                                                 "started_at": now})
        except Exception as exc:
            self._market_failed = True
            self._note_error("api_phase", {}, exc, kind="API_PHASE_WRITE_FAILED")
            return None
        try:
            self._market = self.market_factory(self.budget, force)
            self._forced = force
        except (BudgetExhausted, RateLimited):
            self._market_failed = True
        except ReadBlocked as exc:
            self._market_failed = True
            self._note_error("market_build", {}, exc, level="WARN", kind="READ_BLOCKED")
        except Exception as exc:
            self._market_failed = True
            if auth_failure(exc):
                raise AuthFailed(f"시장 어댑터 생성(토큰 발급) 인증 실패: {type(exc).__name__}: {exc}") from exc
            self._note_error("market_build", {}, exc)
        return self._market

    def _auth_failed(self, now, exc, where):
        """인증 실패 기록: auth_state 열기·재시도 시각, 연속 오류 +1, URGENT AUTH_FAILED (중복 억제).

        재시도 시각은 실패를 확인한 시각(now) + 60초다 (tick 종료 시각이 아니다).
        """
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
        self._settle_without_quote(now, clk)           # DB 전용: 남은 취소 확인·10:30 WINDOW_END (재주문 없음)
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
            fresh = market.account_snapshot()
            if fresh.complete:
                self._auth_ok(self.clock())
            try:
                with self.store.tx() as db:
                    ledger.record_account_snapshot(db, fresh)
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
                    exchanges[t] = market.resolve_exchange(t)
            except (BudgetExhausted, RateLimited, AuthFailed):
                self._save_exchanges(exchanges)      # 진행분 보존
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
    def _watch(self, now, clk, held: bool) -> list:
        """조회 대상. 매수 중인 종목은 매 tick, 포지션(·매도)만 있는 종목은 quote_interval_sec 간격.

        매수 중 = 그날 PLANNED(시작 기한 전), 그날 WORKING/CANCEL_REQUESTED/UNKNOWN(관리 창 10:30 전).
        """
        s = self.settings
        today = clk.session.day.isoformat()
        start_deadline = clk.session.open_ts + s.open_check_wait_min * 60
        manage_end = clk.session.open_ts + s.buy_manage_min * 60
        buy_sql = []
        if now < manage_end:
            buy_sql.append(("SELECT ticker, exchange FROM abu_orders WHERE side='BUY' "
                            "AND state IN ('WORKING','CANCEL_REQUESTED','UNKNOWN') AND session_day=? AND expires_at>? "
                            "ORDER BY id", (today, now)))
        if now < start_deadline:
            buy_sql.append(("SELECT ticker, exchange FROM abu_orders WHERE side='BUY' AND state='PLANNED' "
                            "AND session_day=? AND expires_at>? ORDER BY id", (today, now)))
        with self.store.read() as db:
            rows, buying = [], set()
            for sql, args in (
                ("SELECT ticker, exchange FROM abu_orders WHERE side='SELL' AND state='WORKING' ORDER BY id", ()),
                ("SELECT ticker, exchange FROM abu_positions WHERE state IN ('OPEN','EXITING','NEEDS_REVIEW') "
                 "ORDER BY id", ())):                    # ② 보유 (NEEDS_REVIEW 는 가격만 감시)
                rows.extend((r["ticker"], r["exchange"]) for r in db.execute(sql, args))
            for sql, args in buy_sql:
                for r in db.execute(sql, args):
                    rows.append((r["ticker"], r["exchange"]))
                    buying.add(r["ticker"])
            seen, watch = set(), []
            for ticker, ex in rows:
                if ex is None or ticker in seen:
                    continue
                seen.add(ticker)
                if held or ticker in buying:
                    watch.append((ticker, ex))
                    continue
                last = db.execute("SELECT MAX(requested_at) FROM abu_quotes WHERE ticker=?", (ticker,)).fetchone()[0]
                if last is None or now - last >= s.quote_interval_sec - QUOTE_JITTER_SEC:
                    watch.append((ticker, ex))
        return watch[:1] if held else watch[:s.max_watch]

    def _regular(self, now, clk, held: bool):
        s = self.settings
        today = clk.session.day.isoformat()
        if clk.session.open_ts + s.open_check_wait_min * 60 <= now:
            self._expire_not_started(now, today)       # 시세 루프 전: 기한이 지난 PLANNED 는 시작하지 않는다
        watch = self._watch(now, clk, held)
        valid_n = invalid_n = 0
        rate_limited = False
        market = self._mkt() if watch else None
        for ticker, ex in watch if market is not None else ():
            if self.clock() >= clk.session.close_ts:
                self.actions["after_close_stop"] += 1
                break                                   # 마감 이후에는 조회하지 않는다
            try:
                q = close_guard(market.quote(ticker, ex), clk.session)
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
        except Exception as exc:
            self._note_error("ticker_tx", {"ticker": ticker}, exc)
            return
        if confirms:
            self._confirm(market, ticker, ex, confirms, clk)

    def _apply_quote(self, db, ticker, q, q_id, now, clk, held: bool) -> list:
        s, ex = self.settings, self.executor
        orders = [dict(r) for r in db.execute(
            _ORDER_SQL + f"WHERE o.ticker=? AND o.state IN ({_OPEN_MARKS}) ORDER BY o.id", (ticker, *OPEN_STATES))]
        confirms: list = []

        today = clk.session.day.isoformat()
        for o in orders:
            if o["side"] != "BUY" or o["session_day"] != today or not (o["expires_at"] or 0) > now:
                continue            # 이전 세션 BUY 는 만료·시세 없는 확인 몫이다 (다음 세션 시세로 시작·체결·재주문 금지)
            with self._guard(db, "buy", order_id=o["id"], ticker=ticker):
                self._buy_step(db, o, q, q_id, now, clk, held)

        # 매수 처리 뒤에 포지션을 다시 읽는다: 같은 tick 에 체결된 수량도 이 시세로 손절 판정한다.
        positions = [dict(r) for r in db.execute(
            "SELECT * FROM abu_positions WHERE ticker=? AND state IN ('OPEN','EXITING','NEEDS_REVIEW') ORDER BY id",
            (ticker,))]
        pos_by_id = {p["id"]: p for p in positions}
        sell_open = {o["position_id"] for o in orders if o["side"] == "SELL"}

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

    # ── 매수 상태 머신 (단순화 설계 7장·8.1·8.2·8.3) ──────────────────
    def _manage_end(self, session_day) -> float:
        """그 세션의 매수 관리 창 끝 (개장 + buy_manage_min). 세션을 모르면 이미 끝난 것으로 본다 (재주문 없는 쪽)."""
        sess = self._session(date.fromisoformat(session_day)) if session_day else None
        if sess is None:
            return float("-inf")
        return sess.open_ts + self.settings.buy_manage_min * 60

    def _buy_step(self, db, o, q, q_id, now, clk, held: bool) -> None:
        """그날 열린 BUY 하나를 유효 시세 q 로 처리한다 (호출 측 SAVEPOINT 안). 판정 순서는 작업 7 판정표를 따른다."""
        s, ex = self.settings, self.executor
        if o["state"] in _UNSETTLED:
            self._settle_cancel(db, o, q, q_id, now, clk, held)
            return
        S, K, P = Decimal(o["dec_price"]), Decimal(o["dec_stop"]), q.price
        t_eff = max(self.clock(), q.received_at)        # C6: 쓰기 시각과 시세 수신 시각 중 늦은 쪽
        if o["state"] == "PLANNED":
            if t_eff >= clk.session.open_ts + s.open_check_wait_min * 60:
                ledger.end_buy(db, o["id"], "NOT_STARTED", "NO_VALID_QUOTE_30M", now)
                self.actions["not_started"] += 1
                return
            if held:                                    # 오류 보류 중 유효 시세: 시작하지 않고 BLOCKED
                ledger.end_buy(db, o["id"], "BLOCKED", "ERROR_HOLD", now)
                self.actions["blocked"] += 1
                return
            # 7% 는 시작 검사보다 먼저 본다: 도달하면 이 신호는 영구 종료 (사이클이 주문 행으로 닫힌다)
            verdict = OpenVerdict(False, "CHASE_7PCT") if chase_hit(S, P) else open_check(K, P)
            ref = ""
            if verdict.ok and ledger.buy_cash_short(db, o["id"]):
                ledger.end_buy(db, o["id"], "BLOCKED", "INSUFFICIENT_CASH", now)
                self.actions["blocked"] += 1
                return
            if verdict.ok:
                res = ex.submit(o)
                if res.status != "ACCEPTED":
                    ledger.end_buy(db, o["id"], "BLOCKED", f"SUBMIT_{res.status}", now)
                    self.actions["blocked"] += 1
                    return
                ref = res.ref
            self.actions["buy_" + ledger.start_buy(db, o["id"], q_id, q, verdict, ref, now).lower()] += 1
            return
        # WORKING: 체결 판정 → 종료 조건 → 10:30 → 재주문 요청 (7.2)
        o["filled_qty"] = ledger.filled_qty(db, o["id"])
        obs = ex.observe(o, q)
        if self._apply_fill(db, o, obs.state == "FILLED", obs.qty, obs.price, q_id, now, obs.basis):
            return
        reason = end_condition(S, K, P)
        if reason is None and t_eff >= self._manage_end(o["session_day"]):
            reason = "WINDOW_END"
        if (reason is None and not held and now - o["created_at"] >= s.replace_after_sec
                and ledger.replace_count(db, o["decision_id"]) < s.max_replaces_per_session):
            v = self._reprice(db, o, P)
            reason = "REPRICE" if v.ok else v.reason
        if reason is None:
            return                                      # 유지 (재주문 3회 소진이면 10:30 까지)
        ledger.request_cancel(db, o["id"], reason, now)
        self.actions["buy_cancel_requested"] += 1
        self._settle_cancel(db, o, q, q_id, now, clk, held)

    def _apply_fill(self, db, o, filled: bool, reported_cum: int, price, q_id, now, basis: str) -> bool:
        """executor 의 누적 체결 보고를 반영한다: 원장 누적보다 늘어난 만큼만 기록. 주문이 FILLED 가 되면 True.

        filled=True(전량 체결 보고)면 누적을 주문 수량으로 본다. 보고가 주문 수량을 넘으면 원장이 StaleState 로 거부한다.
        """
        cum = max(int(reported_cum or 0), o["qty"] if filled else 0)
        prev = ledger.filled_qty(db, o["id"])
        inc = cum - prev
        if inc <= 0:
            return False                                # 이미 반영한 누적 보고 (중복 반영 금지)
        if price is None:
            raise ValueError(f"order {o['id']}: 체결 보고에 가격이 없습니다 (누적 {cum}).")
        ledger.record_buy_fill(db, o["id"], inc, Decimal(str(price)), q_id, now, basis=basis)
        done = prev + inc == o["qty"]
        self.actions["buy_filled" if done else "buy_partial"] += 1
        return done

    def _reprice(self, db, o, P) -> Reprice:
        """재주문 검사 (8.2, C11). 한도 여유는 지금 이 순간 원장 값(이 주문 예약 제외)이다."""
        filled, risk = ledger.cycle_fills(db, o["decision_id"])
        return reprice_check(S=Decimal(o["dec_price"]), K=Decimal(o["dec_stop"]), P=P, target_qty=o["dec_qty"],
                             filled_qty=filled, filled_risk=risk, planned_risk=Decimal(str(o["dec_risk"])),
                             room=ledger.reprice_room(db, o["id"]))

    def _settle_cancel(self, db, o, q, q_id, now, clk, held: bool) -> None:
        """CANCEL_REQUESTED/UNKNOWN 주문의 취소 결과를 확인한다 (호출 측 SAVEPOINT 안, C5).

        체결 보고 반영 → PENDING 유지 / UNKNOWN 표시 / CANCELLED 면 확인(+ 조건이 맞으면 같은 SAVEPOINT 에서 REPLACE).
        REPLACE 는 사유가 REPRICE 이고, 원래 상태가 CANCEL_REQUESTED 이고, 10:30 전이고, 같은 tick 의 유효 시세로
        재주문 검사를 다시 통과할 때만 만든다. q 가 없거나 보류 중이면 상태를 유지하고 다음 시세를 기다린다.
        """
        s, ex = self.settings, self.executor
        row = db.execute(_ORDER_SQL + "WHERE o.id=?", (o["id"],)).fetchone()
        if row is None or row["side"] != "BUY" or row["state"] not in _UNSETTLED:
            raise ledger.StaleState(f"order {o['id']}: 취소 확인 대상(CANCEL_REQUESTED/UNKNOWN)이 아닙니다.")
        o = dict(row)
        orig = o["state"]
        o["filled_qty"] = ledger.filled_qty(db, o["id"])
        r = ex.cancel(o)
        if self._apply_fill(db, o, False, r.fill_qty, r.fill_price, q_id, now, f"CANCEL_REPORT:{r.status}"):
            return                                      # 취소 전에 전량 체결됨
        if r.status == "PENDING":
            self.actions["buy_cancel_pending"] += 1
            return
        if r.status == "UNKNOWN":
            if orig == "CANCEL_REQUESTED":
                ledger.mark_unknown(db, o["id"], now, "executor 가 취소 결과를 확정할 수 없다고 답했습니다. 재주문 없이 예약을 유지합니다.")
            self.actions["buy_unknown"] += 1
            return
        if r.status != "CANCELLED":
            raise ValueError(f"order {o['id']}: 알 수 없는 취소 결과 {r.status!r}")
        reason = o["end_reason"]
        if orig == "UNKNOWN" or reason != "REPRICE":
            self._confirm_cancel(db, o, now, reason)
            return
        t_eff = max(self.clock(), q.received_at) if q is not None else self.clock()
        if t_eff >= self._manage_end(o["session_day"]):
            self._confirm_cancel(db, o, now, "WINDOW_END")   # 10:30 이후에는 REPLACE 를 만들지 않는다 (늦은 응답 포함)
            return
        if q is None or held:
            self.actions["buy_cancel_wait_quote"] += 1       # 같은 tick 유효 시세로 다시 검사해야 한다 (예약 유지)
            return
        if ledger.replace_count(db, o["decision_id"]) >= s.max_replaces_per_session:
            self._confirm_cancel(db, o, now, "REPLACE_LIMIT")
            return
        v = self._reprice(db, o, q.price)
        if not v.ok:
            self._confirm_cancel(db, o, now, v.reason)
            return
        res = ex.submit({**o, "kind": "REPLACE", "qty": v.qty, "limit_price": str(v.limit)})
        if res.status != "ACCEPTED":
            self._confirm_cancel(db, o, now, f"SUBMIT_{res.status}")
            return
        ledger.confirm_cancel_and_replace(
            db, o["id"], now, end_reason="REPRICE", max_replaces=s.max_replaces_per_session,
            replacement=ledger.Replacement(v.qty, v.limit, q_id, q.as_of, res.ref))
        self.actions["buy_cancelled"] += 1
        self.actions["buy_replace"] += 1

    def _confirm_cancel(self, db, o, now, reason) -> None:
        ledger.confirm_cancel_and_replace(db, o["id"], now, end_reason=reason)
        self.actions["buy_cancelled"] += 1

    def _settle_without_quote(self, now, clk) -> None:
        """매 tick `_expire_due` 직후 (HTTP 없음): 10:30 지난 그날 WORKING 은 WINDOW_END 취소, 남은 취소 대기는 다시 확인.

        장 마감 뒤 WORKING 은 만료 처리 몫이다(이 함수는 건드리지 않는다). 관리 창이 끝났는데 아직 확정되지 않은
        CANCEL_REQUESTED/UNKNOWN 은 URGENT ORDER_UNRESOLVED (1시간 중복 억제). 예약은 그대로 둔다.
        """
        with self.store.read() as db:
            rows = [dict(r) for r in db.execute(
                _ORDER_SQL + "WHERE o.side='BUY' AND o.state IN ('WORKING','CANCEL_REQUESTED','UNKNOWN') ORDER BY o.id")]
        for o in rows:
            if o["state"] == "WORKING":
                expires = o["expires_at"] if o["expires_at"] is not None else float("inf")
                if not self._manage_end(o["session_day"]) <= now < expires:
                    continue
            try:
                with self.store.tx() as db:
                    with self._guard(db, "buy_settle", order_id=o["id"], ticker=o["ticker"]):
                        if o["state"] == "WORKING":
                            ledger.request_cancel(db, o["id"], "WINDOW_END", now)
                            self.actions["buy_cancel_requested"] += 1
                        self._settle_cancel(db, o, None, None, now, clk, False)
            except Exception as exc:
                self._note_error("buy_settle_tx", {"order_id": o["id"]}, exc)
        with self.store.read() as db:
            left = [dict(r) for r in db.execute(
                "SELECT id, strategy, ticker, state, session_day FROM abu_orders WHERE side='BUY' "
                "AND state IN ('CANCEL_REQUESTED','UNKNOWN') ORDER BY id")]
        for o in left:
            if self._manage_end(o["session_day"]) <= now:
                self._note_error(
                    "order_unresolved", {"order_id": o["id"], "ticker": o["ticker"], "strategy": o["strategy"]},
                    RuntimeError(f"매수 주문 {o['id']}({o['ticker']}, {o['strategy']})이 관리 창(개장 후 "
                                 f"{self.settings.buy_manage_min}분)이 끝났는데도 {o['state']} 상태로 확정되지 않았습니다. "
                                 "재주문 없이 현금·위험 예약을 유지하고 계속 확인합니다."),
                    level="URGENT", kind="ORDER_UNRESOLVED", busy_as_warn=False)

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
        try:
            q2 = close_guard(market.quote(ticker, ex), clk.session)
        except (RateLimited, BudgetExhausted, AuthFailed) as exc:
            # 재확인 조회 실패: 급변을 확인할 수 없으므로 자동 판정을 멈추고 운영자 확인으로 넘긴다 (가상 체결 없음)
            self._review_unconfirmed(ticker, items, "JUMP_RECONFIRM_FAILED", f"{type(exc).__name__}: {exc}", None)
            raise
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
        except Exception as exc:
            self._note_error("confirm_review_tx", {"ticker": ticker}, exc)

    # ── tick 마무리 ──────────────────────────────────────────────
    def _finish(self):
        """오류 이벤트 → API 집계·heartbeat·worker → api_phase 삭제 → 알림. 한 단계가 실패해도 다음 단계를 실행한다.

        여기까지 오면 이 tick 의 HTTP 는 모두 응답을 받았거나 실패로 끝났다 (동기 호출). 그래서 api_phase 를 지운다.
        """
        now = self.clock()
        stats = self.budget.drain_stats()
        steps = (("flush_errors", lambda: self._flush_errors(now)),
                 ("heartbeat", lambda: self._write_heartbeat(now, stats)),
                 ("api_phase_clear", self._clear_phase),
                 ("notify", self._notify))
        for name, fn in steps:
            try:
                fn()
            except Exception:
                log.error("[자동매수 SHADOW] tick 마무리 단계 실패: %s", name, exc_info=True)

    def _write_heartbeat(self, now, stats):
        with self.store.tx() as db:
            for (api_id, outcome), n in stats.items():
                Store.count_api(db, now, api_id, outcome, n)
            Store.set_runtime(db, RT_HEARTBEAT, now)
            Store.set_runtime(db, RT_WORKER, {"pid": os.getpid(), "lock_acquired_at": self.lock.acquired_at, "at": now})

    def _clear_phase(self):
        with self.store.tx() as db:
            db.execute("DELETE FROM abu_runtime WHERE key=?", (RT_PHASE,))

    def _notify_direct(self, level: str, kind: str, key: str, **details):
        """저널을 거치지 않고 바로 보낸다 (저널 기록 실패 시 URGENT 용, 최선 노력). 예외는 로그만 남긴다.

        같은 (저널, 오류 키)는 ERROR_DEDUPE_SEC 동안 한 번만 보낸다 (프로세스 메모리, 재시작하면 다시 보낸다).
        """
        if self.notifier is None:
            return
        now = self.clock()
        for k in [k for k, t in _DIRECT_SENT.items() if now - t >= ERROR_DEDUPE_SEC]:
            del _DIRECT_SENT[k]                         # 창 밖 항목 정리
        dk = (self.store.path, key)
        if dk in _DIRECT_SENT:
            return
        _DIRECT_SENT[dk] = now
        text = f"{kind} [저널 기록 실패, 직접 전송] {json.dumps(details, ensure_ascii=False, sort_keys=True, default=str)}"
        try:
            self.notifier(level, text)
        except Exception:
            log.warning("[자동매수 SHADOW] 직접 알림 전송 실패", exc_info=True)

    def _notify_safely(self):
        try:
            self._notify()
        except Exception:
            log.error("[자동매수 SHADOW] 알림 처리 실패", exc_info=True)

    def _notify(self):
        """알림은 쓰기 트랜잭션 밖에서 보낸다. 외부 알림은 정확히 한 번을 보장할 수 없다 (최소 한 번, 중복 가능 표시).

        - 보내기 전에 `notify_inflight[event_id]` 를 기록하고, 보낸 뒤 같은 tx 에서 notified=1·inflight 제거.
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
            with self.store.tx() as db:
                cur = dict(Store.get_runtime(db, RT_NOTIFY_INFLIGHT) or {})
                cur[key] = self.clock()
                Store.set_runtime(db, RT_NOTIFY_INFLIGHT, cur)
            try:
                sent = self.notifier(r["level"], text)
            except Exception:
                log.warning("[자동매수 SHADOW] 알림 전송 실패", exc_info=True)
                sent = False
            with self.store.tx() as db:
                cur = dict(Store.get_runtime(db, RT_NOTIFY_INFLIGHT) or {})
                if sent:
                    db.execute("UPDATE abu_system_events SET notified=1 WHERE id=? AND notified=0", (r["id"],))
                    cur.pop(key, None)
                elif key not in inflight:
                    cur.pop(key, None)                          # 확실한 실패: 다음 tick 에 그냥 다시 보낸다
                Store.set_runtime(db, RT_NOTIFY_INFLIGHT, cur)
