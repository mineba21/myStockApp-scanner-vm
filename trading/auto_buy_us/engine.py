"""자동매수 SHADOW 엔진: 단일 작업자 30초 tick (설계 §8.2, 단순화 설계 10장).

- 작업자는 하나다: `<저널>.lock` 수명 flock(`WorkerLock`)을 첫 SHADOW tick 에서 잡고 프로세스가 끝날 때까지 쥔다.
  잡지 못하면 BUSY, 잠금 파일이 안전하지 않거나 교체되었으면 LOCK_REFUSED (HTTP·저널 쓰기 없음).
- 잠금 획득 직후 복구 점검(HTTP 없음)을 통과해야 정상 tick 이 시작된다. `recovery_hold` 가 있거나 정합성이 깨졌으면
  ERROR_HOLD (영속 `recovery_hold` 키를 사람이 지울 때까지, 자동 해소 없음), DB 잠금 대기 초과면 RECOVERY_RETRY.
  (연속 오류 5회 보류 `consecutive_errors` 는 별개의 일시 보류다: 주문 시작·재주문·가상 손절 실행·급변 재확인을 멈추고
  다음 유효 시세에서 풀린다. 계획은 막지 않는다.)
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
- 가상 손절(단순화 설계 9장): OPEN 로트는 손절가 이하 첫 유효 시세(급변이면 같은 tick 재확인 시세)로 즉시 STOP_EXIT
  청산한다. 가상 매도 주문의 지정가·재가격·이월·마감 컷오프는 없다. NEEDS_REVIEW 로트는 가격만 감시한다.
  매수 처리 뒤 포지션을 다시 읽으므로 같은 tick 에 체결된 수량도 같은 시세로 판정한다(부분체결 중 손절, D11).
  늦게 확인된 체결로 생긴 로트(같은 사이클의 다른 로트가 이미 CLOSED)는 체결 반영 뒤 받은 첫 유효 시세에서 가격과
  관계없이 STOP_LATE_FILL 로 청산한다(설계자 결정 4).
- 장전 프리마켓 검사(rev4 1.3, H2): 거래일 09:25:00 ≤ t < 09:29:30 ET 의 tick 에서 그날 PLANNED BUY 의 종목마다
  usa20101 장전 관측을 `_mkt()` 경유로 1건 받는다 (같은 종목은 전략이 달라도 1건 공유, 응답을 받은 종목은 다시 보내지
  않고, 예산·429·쿨다운으로 보내지 못했으면 창 안 다음 tick 에 다시 시도). 관측은 abu_quotes(source='PREOPEN')에 남긴다.
  보내기 전에 시도 표지(source='PREOPEN_SENT')를 짧은 트랜잭션으로 남기고(실패하면 보내지 않음), 보내지 않은 것이 확실하면
  (BudgetExhausted·429) PREOPEN_NOT_SENT 로 무효화한다. 표지 뒤 결과 행이 없으면(응답 기록 실패 등) 다시 조회하지 않고
  그 종목을 BLOCKED(PREOPEN_UNVERIFIED) — `preopen_outcome`, 재시작 후에도 abu_quotes 로 다시 계산된다. 창 끝
  min(09:29:30, 개장) 이후에 받은 응답은 무효(late_response)다(저장된 결과로 판정할 때도 다시 적용).
  유효이고 P ≥ S×1.07 → SKIPPED_OPEN(CHASE_7PCT_PREOPEN), 유효이고 P < S×1.07 → 통과(PLANNED 유지), 무효 → 그 종목만
  BLOCKED(PREOPEN_UNVERIFIED). 창이 끝난 뒤 첫 처리(09:29:30 이후 또는 개장 뒤)에서 판정되지 않은 계획은 모두
  BLOCKED(PREOPEN_UNVERIFIED). 통과 여부는 runtime 키 없이 abu_quotes 로 다시 계산한다. 검증 토큰 USA20101_PREOPEN 이
  없으면 장전 조회를 보내지 않고(WARN 1건) 창이 끝날 때 보류하며, 신규 매수 시작 직전에도 현재 설정의 토큰을 다시
  확인한다(없으면 통과 기록이 있어도 보류). 정규장 첫 시세 시작 검사는 검증 토큰
  USA20101_HIGH_SCOPE 가 있을 때만 고가(high_pric) ≥ S×1.07 도 CHASE_7PCT 로 본다.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from collections import Counter
from contextlib import contextmanager
from datetime import date, datetime, time as dtime, timedelta
from decimal import Decimal
from typing import Callable

from trading.auto_buy_us import ledger, notify, strategy
from trading.auto_buy_us.decision import (OpenVerdict, Reprice, chase_hit, confirm_stop, end_condition, open_check,
                                          plan_entries, reprice_check, stop_check)
from trading.auto_buy_us.executor import ShadowExecutor
from trading.auto_buy_us.fill_model import has_gap
from trading.auto_buy_us.limiter import BudgetExhausted, CallBudget, RateLimited, S01Yield
from trading.auto_buy_us.market import (AFTER_CLOSE, PREOPEN_NOT_SENT_SOURCE, PREOPEN_SENT_SOURCE, PREOPEN_SOURCE,
                                        AccountSnapshot, AuthFailed, QuoteEvidence, ReadBlocked, auth_failure,
                                        close_guard)
from trading.auto_buy_us.settings import HIGH_TOKEN, PREOPEN_END, PREOPEN_START, PREOPEN_TOKEN, STRATEGIES
from trading.auto_buy_us.signals import capture_day
from trading.auto_buy_us.store import Store
from trading.auto_buy_us.worker import LockFileRefused, WorkerLock, consistency_problems
from trading.auto_stop.us_calendar import NEW_YORK, market_clock, next_session, ny_date, session_for

log = logging.getLogger(__name__)

QUOTE_JITTER_SEC = 5          # 30초 tick 지터로 60초 간격 조회가 한 tick 밀리지 않게 하는 여유
SNAPSHOT_RETRY_SEC = 300      # 불완전한 계좌 스냅샷 재시도 간격
ERROR_DEDUPE_SEC = 3600       # 같은 (step, 오류) 알림 반복 억제
ERROR_KEY_CHARS = 200
PARTIAL_GIVE_UP_SEC = 86400    # 한 채널에 전달된 알림을 다른 채널에 계속 시도하는 최대 시간
RT_ERRORS, RT_EXCHANGES = "consecutive_errors", "exchanges"
RT_TOKEN, RT_HEARTBEAT, RT_PENDING_DAY = "token_invalid", "heartbeat", "sleeve_pending_day"
RT_LAST_REPORT = "last_report_day"   # 마지막으로 일일 보고를 만든 세션일 (마감 트랜잭션 대신 매 tick 누락분을 채운다)
RT_AUTH = "auth_state"
AUTH_RETRY_SEC = 60        # 인증 실패 뒤 시장 어댑터(토큰 발급) 재시도 간격. 키움 공식 제한이 아니라 반복 발급 방지용 내부 정책
RT_ERROR_DEDUPE = "error_dedupe"
RT_COOLDOWN = "api_cooldown_until"   # 429 쿨다운 종료 시각 (늘리기만 한다)
RT_PHASE = "api_phase"               # 미확정 전송 표지 {pid, lock_acquired_at, started_at}
RT_WORKER = "worker"                 # 잠금 보유자 {pid, lock_acquired_at, at}
RT_NOTIFY = "notify_partial"          # {이벤트 id: {"ok": [보낸 채널], "at": 첫 전달 시각}}: 일부 채널에만 보낸 알림
RT_HOLD = "recovery_hold"            # 복구 점검 실패 영속 보류 {reason, at, pid}. 사람만 지운다
OPEN_STATES = ledger.OPEN_BUY_STATES          # 열린 BUY 주문 상태 4개 (SELL 은 생성과 동시에 FILLED 인 STOP_EXIT 뿐)
_OPEN_MARKS = ",".join("?" * len(OPEN_STATES))
_UNSETTLED = ("CANCEL_REQUESTED", "UNKNOWN")   # 취소 결과를 기다리는 BUY (예약 유지, 만료하지 않음)
_LATE_STOP = Decimal("Infinity")               # 늦은 체결 로트의 손절 기준: 어떤 유효 시세든 청산 (급변이면 재확인)
PREOPEN_WINDOW, PREOPEN_ENDED = "WINDOW", "ENDED"   # 장전 검사 단계: 창 안(조회) / 창이 끝난 뒤(미판정 보류, DB 전용)
PREOPEN_BLOCK = "PREOPEN_UNVERIFIED"
PREOPEN_CHASE = "CHASE_7PCT_PREOPEN"
PREOPEN_LATE = "late_response"     # 장전 창 끝 이후 수신 (decision.preopen_reason 과 같은 코드)
PREOPEN_UNSURE = "UNVERIFIED"      # 시도 표지 뒤 결과 기록이 없음: 보냈는지·무엇을 받았는지 모른다 → 그날 그 종목 보류


def preopen_outcome(rows) -> tuple[str, object]:
    """그날 그 종목의 PREOPEN* 행(id 순)으로 장전 상태를 정한다 (순수 함수, Codex rev4 A1).

    마지막 PREOPEN_SENT 이후 PREOPEN 결과가 있으면 ("RESULT", 그 행), PREOPEN_NOT_SENT 가 있으면 미시도
    ("UNTRIED", None), 둘 다 없으면 ("UNVERIFIED", None) — 다시 조회하지 않고 보류한다. 표지가 없으면 마지막 결과 행
    (있으면 RESULT, 없으면 UNTRIED).
    """
    rows = list(rows)
    sent = max((i for i, r in enumerate(rows) if r["source"] == PREOPEN_SENT_SOURCE), default=None)
    tail = rows if sent is None else rows[sent + 1:]
    results = [r for r in tail if r["source"] == PREOPEN_SOURCE]
    if results:
        return "RESULT", results[-1]
    if sent is None or any(r["source"] == PREOPEN_NOT_SENT_SOURCE for r in tail):
        return "UNTRIED", None
    return PREOPEN_UNSURE, None
# 주문 + 사이클 결정 값 (S=decision_price, K=stop_price, 계획 위험, 목표 수량).
_ORDER_SQL = ("SELECT o.*, d.decision_price AS dec_price, d.stop_price AS dec_stop, d.planned_risk AS dec_risk, "
              "d.qty AS dec_qty FROM abu_orders o LEFT JOIN abu_decisions d ON d.id=o.decision_id ")
# 저널 기록 실패 시 직접 알림의 중복 억제 (프로세스 메모리만, 저널 상태 없음): (저널 경로, 오류 키, 채널) → 마지막 전송 시각
_DIRECT_SENT: dict[tuple[str, str, str], float] = {}
# 받았지만 저널에 쓰지 못한 유효 시세 {저널 경로: {종목: (날짜, 시각)}}. 쓸 수 있게 되면 그 종목 로트를 미확인으로 남긴다
_UNRECORDED: dict[str, dict[str, tuple[str, float]]] = {}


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
                    # 정규장이었다면 직전 작업자가 받은 시세를 기록하지 못했을 수 있다: 다음 정상 가격 전까지 보유 로트를
                    # 평가하지 않는다. 장전·마감 뒤 조회는 로트 평가에 쓰지 않는다. 시각을 알 수 없으면 오늘 것으로 본다
                    seen = phase.get("started_at") if isinstance(phase, dict) else None
                    known = isinstance(seen, (int, float)) and 0 < seen <= now
                    seen = float(seen) if known else now
                    if not known or market_clock(seen, self.settings).is_open:
                        self._mark_unrecorded(db, None, ny_date(seen).isoformat(), seen)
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
            self._auth_failed(self.clock(), exc, "read")      # 관측 시각 기준 (#7): tick 시작 시각이 아니다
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
        if self._flush_unrecorded():                   # 쓰지 못한 시세가 남아 있으면 그날을 마감하지 않는다 (다음 tick)
            self._catch_up_reports(now)
        preopen = self._preopen_phase(now, clk)
        if clk.is_open:
            if preopen is not None:
                self._preopen_check(now, clk, preopen)  # 개장 뒤 처리: 판정되지 않은 계획 보류 (DB 전용, 시세 루프 전)
            self._regular(now, clk, held)
        else:
            if last is not None:
                self._after_close(now, last)           # 개장 전에는 그날 계획을 만든다 (이미 있으면 바로 돌아온다)
            if preopen is not None:
                self._preopen_check(now, clk, preopen)
        self._save_token_flag()
        return "ERROR_HOLD" if held and clk.is_open else "OK"

    # ── 오류 격리 ────────────────────────────────────────────────
    def _note_error(self, step: str, ctx: dict, exc: BaseException, *, level: str = "URGENT",
                    kind: str = "LEDGER_ERROR", busy_as_warn: bool = True):
        """오류를 모은다 (_finish 에서 기록). SQLite 잠금 대기 초과는 WARN LEDGER_BUSY 로 낮춘다 (다음 tick 에 재처리).

        busy_as_warn=False 는 안전 장치 기록 실패(429 쿨다운 등)처럼 원인과 관계없이 URGENT 여야 하는 경우다.
        """
        if level == "WARN":                         # 설정 상태 등 오류가 아닌 알림은 틱마다 ERROR 로그를 남기지 않는다
            log.warning("[자동매수 SHADOW] %s 경고 %s: %s", step, ctx, exc)
        else:
            log.error("[자동매수 SHADOW] %s 오류 %s: %r", step, ctx, exc, exc_info=exc)
        if busy_as_warn and _ledger_busy(exc):
            level, kind = "WARN", "LEDGER_BUSY"
            self.actions["ledger_busy"] += 1
        key = f"{step}|{type(exc).__name__}: {str(exc)[:ERROR_KEY_CHARS]}"
        self._errors.append((level, kind, step, ctx, f"{type(exc).__name__}: {exc}", key))

    @contextmanager
    def _guard(self, db, step: str, **ctx):
        """항목 단위 SAVEPOINT. 실패하면 그 항목만 되돌리고 오류를 모은다 (같은 tick 에 재시도하지 않는다)."""
        failed: list = []                              # 호출 측이 실패 여부를 볼 수 있게 넘긴다
        db.execute("SAVEPOINT abu_guard")
        try:
            yield failed
        except Exception as exc:
            db.execute("ROLLBACK TO abu_guard")
            db.execute("RELEASE abu_guard")
            failed.append(exc)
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
        if not self._flush_unrecorded():               # 남기지 못한 시세가 있으면 정규장 표지(api_phase)를 덮어쓰지 않는다
            self._market_failed = True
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
        """expires_at 이 지난 BUY 를 종료한다. 매 tick 실행하며 실패한 쓰기는 같은 tick 에 재시도하지 않는다."""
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

    # ── 일일 보고 (DB 전용) ───────────────────────────────────────
    def _catch_up_reports(self, now) -> None:
        """직전 마감 세션 하나의 보고만 만든다 (슬리브가 있을 때만). 누락일은 복원하지 않는다 (R4).

        last_report_day 가 그 세션이면 아무것도 하지 않는다. 다음 세션 개장 뒤에 만든 보고는 late 로 표시한다.
        그 사이 빠진 거래일은 보고서가 `누락 거래일` 로 표시만 하고 abu_daily_perf 행은 만들지 않는다.
        실패하면 오류를 남기고 다음 tick 에 다시 시도하되 다른 처리는 막지 않는다.
        """
        last = self._last_closed_session(now)
        if self.reporter is None or last is None:
            return
        try:
            with self.store.read() as db:
                last_day = Store.get_runtime(db, RT_LAST_REPORT)
                has_sleeves = db.execute("SELECT 1 FROM abu_sleeves LIMIT 1").fetchone() is not None
        except Exception as exc:
            self._note_error("report_read", {}, exc, kind="REPORT_FAILED")
            return
        if not has_sleeves or (last_day is not None and last_day >= last.day.isoformat()):
            return
        day = last.day.isoformat()
        nxt = self._next_session(last.day)
        late = nxt is not None and now >= nxt.open_ts
        try:
            with self.store.tx() as db:
                hv = HIGH_TOKEN in self.settings.verified_contracts
                cal = (self.settings.extra_closed_dates, self.settings.extra_early_close_dates)
                self.reporter(db, day, now, late=late, high_verified=hv, calendar=cal)
                Store.set_runtime(db, RT_LAST_REPORT, day)
        except Exception as exc:
            self._note_error("report", {"session_day": day}, exc, kind="REPORT_FAILED")
            return
        self.actions["reports"] += 1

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
        reason = self._plan_hold_reason(nxt.day.isoformat())
        if reason is not None:
            return
        try:
            self._plan(now, last, nxt)
        except (BudgetExhausted, RateLimited):
            self.actions["plan_deferred"] += 1

    def _plan_hold_reason(self, pday: str) -> str | None:
        """계획을 만들면 안 되는 사유 코드 (모든 전략을 함께 보류한다). 걸리면 URGENT PLAN_HELD 를 남긴다.

        - OPEN_PRIOR_BUY: pday 보다 이전 세션의 BUY 가 아직 열려 있다 (만료·취소 확정 실패 등)
        - RECOVERY_HOLD: 복구 점검 보류 키(사람만 지운다)가 남아 있다
        연속 오류 보류는 계획 보류 사유가 아니다: 시세 조회가 있어야 오류가 풀리므로 계획까지 막으면 교착된다. 그 보류는 다음
        세션의 주문 시작(BLOCKED ERROR_HOLD, 8.1-6)·재주문·가상 손절 실행·급변 재확인을 멈추며 첫 유효 시세에서 풀린다.
        """
        with self.store.read() as db:
            prior = db.execute(f"SELECT 1 FROM abu_orders WHERE side='BUY' AND state IN ({_OPEN_MARKS}) "
                               "AND session_day<? LIMIT 1", (*OPEN_STATES, pday)).fetchone() is not None
            hold = Store.get_runtime(db, RT_HOLD) is not None
        if prior:
            code = "OPEN_PRIOR_BUY"
        elif hold:
            code = "RECOVERY_HOLD"
        else:
            return None
        self.actions["plan_held"] += 1
        self._note_error("plan_hold", {"session_day": pday, "reason": code},
                         RuntimeError(f"다음 세션({pday}) 매수 계획을 보류합니다: {code}"),
                         level="URGENT", kind="PLAN_HELD", busy_as_warn=False)
        return code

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

    # ── 장전 프리마켓 검사 (rev4 1.3, H2) ─────────────────────────────
    @staticmethod
    def _preopen_bounds(session) -> tuple[float, float]:
        """장전 창 [09:25:00, min(09:29:30, 개장)) ET 의 시각."""
        start = datetime.combine(session.day, PREOPEN_START, tzinfo=NEW_YORK).timestamp()
        end = datetime.combine(session.day, PREOPEN_END, tzinfo=NEW_YORK).timestamp()
        return start, min(end, session.open_ts)

    def _preopen_phase(self, now, clk) -> str | None:
        """거래일 09:25 ~ 마감 전이면 장전 검사 단계 (창 안이면 WINDOW, 창이 끝났으면 ENDED). 그 밖에는 None."""
        sess = clk.session
        if sess is None or now >= sess.close_ts:
            return None
        start, end = self._preopen_bounds(sess)
        if now < start:
            return None
        return PREOPEN_WINDOW if now < end else PREOPEN_ENDED

    def _preopen_obs(self, db, session_day: str, ticker: str):
        """그 세션일(ET 달력일) 그 종목의 장전 상태: 미시도 None, 표지만 있고 결과 없음 PREOPEN_UNSURE,
        결과 (abu_quotes id, 근거). 결과는 수신 기한(창 끝 이후 수신이면 무효 late_response)을 다시 적용한다."""
        d = date.fromisoformat(session_day)
        lo = datetime.combine(d, dtime(0), tzinfo=NEW_YORK).timestamp()
        hi = datetime.combine(d + timedelta(days=1), dtime(0), tzinfo=NEW_YORK).timestamp()
        rows = db.execute("SELECT * FROM abu_quotes WHERE source LIKE 'PREOPEN%' AND ticker=? AND received_at>=? "
                          "AND received_at<? ORDER BY id", (ticker, lo, hi)).fetchall()
        kind, r = preopen_outcome(rows)
        if kind == "UNTRIED":
            return None
        if kind == PREOPEN_UNSURE:
            return PREOPEN_UNSURE
        valid, reason = bool(r["valid"]), r["invalid_reason"]
        sess = self._session(d)
        end = (self._preopen_bounds(sess)[1] if sess is not None
               else datetime.combine(d, PREOPEN_END, tzinfo=NEW_YORK).timestamp())
        if valid and r["received_at"] >= end:
            valid, reason = False, PREOPEN_LATE
        return r["id"], QuoteEvidence(r["ticker"], r["exchange"], r["requested_at"], r["received_at"], r["as_of"],
                                      _dec(r["price"]), r["source"], valid, reason)

    @staticmethod
    def _preopen_pass(o, q: QuoteEvidence) -> bool:
        return q.valid and not chase_hit(Decimal(o["dec_price"]), q.price)

    def _preopen_passed(self, db, o) -> bool:
        """장전 통과 = 그날 유효 장전 결과가 있고 P < S×1.07 (runtime 키 없이 abu_quotes 로 다시 계산)."""
        obs = self._preopen_obs(db, o["session_day"], o["ticker"])
        return isinstance(obs, tuple) and self._preopen_pass(o, obs[1])

    def _preopen_check(self, now, clk, phase: str) -> None:
        """그날 PLANNED BUY 의 장전 판정. WINDOW: 미응답 종목 조회 (`_mkt()` 경유). ENDED: 미판정 계획 보류 (HTTP 없음)."""
        s = self.settings
        day = clk.session.day.isoformat()
        with self.store.read() as db:
            plans = [dict(r) for r in db.execute(
                _ORDER_SQL + "WHERE o.side='BUY' AND o.state='PLANNED' AND o.session_day=? ORDER BY o.id", (day,))]
            seen = {}
            for p in plans:
                if p["ticker"] not in seen:
                    seen[p["ticker"]] = self._preopen_obs(db, day, p["ticker"])
        if not plans:
            return
        # 이미 받은 관측: 그 관측으로 판정 (기록 tx 뒤 판정이 실패했던 경우도 여기서 다시 맞춘다)
        observed = [p for p in plans if isinstance(seen[p["ticker"]], tuple)]
        if observed:
            self._preopen_apply(observed, seen, now)
        # 시도 표지 뒤 결과 기록이 없음 (응답 기록 실패·전송 중 중단): 다시 조회하지 않고 그 종목 당일 보류
        self._preopen_block([p for p in plans if seen[p["ticker"]] == PREOPEN_UNSURE], now)
        missing: dict = {}
        for p in plans:
            if seen[p["ticker"]] is None:
                missing.setdefault(p["ticker"], p["exchange"])
        if not missing:
            return
        if PREOPEN_TOKEN not in s.verified_contracts:
            # 쓸 수 없는 관측에 API 예산을 쓰지 않는다. 오류가 아니라 설정 상태라 WARN 1건 (같은 키는 1시간 중복 억제)
            self._note_error("preopen", {"session_day": day},
                             RuntimeError(f"{day} 장전 프리마켓 검사를 할 수 없습니다: 검증 토큰 {PREOPEN_TOKEN} 이 "
                                          "AUTO_BUY_US_RT_VERIFIED_CONTRACTS 에 없습니다. 조회하지 않고 계획 종목을 "
                                          f"BLOCKED({PREOPEN_BLOCK})로 보류합니다."),
                             level="WARN", kind="PREOPEN_UNVERIFIED_CONTRACT", busy_as_warn=False)
        if phase == PREOPEN_ENDED:
            self._preopen_block([p for p in plans if seen[p["ticker"]] is None], now)
            return
        if PREOPEN_TOKEN not in s.verified_contracts:
            return
        market = self._mkt()
        if market is None:
            return                                      # 쿨다운·인증 재시도 대기: 창 안 다음 tick 에 다시 시도
        _, end = self._preopen_bounds(clk.session)
        valid = False
        for ticker, ex in missing.items():
            if ex is None:
                continue                                # 거래소 미확정 계획은 없다 (창이 끝나면 보류)
            if self.clock() >= end:
                self.actions["preopen_window_end_stop"] += 1
                break                                   # 창이 끝난 뒤에는 보내지 않는다
            if not self._preopen_mark(ticker, ex, PREOPEN_SENT_SOURCE):
                break                                   # 시도 표지를 남기지 못하면 보내지 않는다 (다음 tick 재시도)
            try:
                with self.budget.send_until(end):       # S01·간격 대기 뒤, 실제 전송 직전에 창 끝을 다시 본다
                    q = market.preopen_quote(ticker, ex)
            except RateLimited:
                self.actions["rate_limited"] += 1
                self._preopen_mark(ticker, ex, PREOPEN_NOT_SENT_SOURCE)   # 결과 없음: 표지 무효화 (실패하면 보류)
                break
            except BudgetExhausted:
                self.actions["budget_skip"] += 1
                self._preopen_mark(ticker, ex, PREOPEN_NOT_SENT_SOURCE)   # 보내지 않음: 표지 무효화 (실패하면 보류)
                break
            valid = valid or q.valid
            self._preopen_record(q, [p for p in plans if p["ticker"] == ticker], now)
        if valid:
            self._auth_ok(self.clock())

    def _preopen_mark(self, ticker: str, exchange: str, source: str) -> bool:
        """장전 시도 표지(PREOPEN_SENT)·무효화(PREOPEN_NOT_SENT) 행을 짧은 트랜잭션으로 남긴다. 실패하면 False."""
        t = self.clock()
        try:
            with self.store.tx() as db:
                ledger.record_quote(db, QuoteEvidence(ticker, exchange, t, t, None, None, source, False, source))
            return True
        except Exception as exc:
            self._note_error("preopen_mark", {"ticker": ticker, "source": source}, exc)
            return False

    def _preopen_record(self, q: QuoteEvidence, plans: list, now) -> None:
        """장전 응답 1건을 남기고 그 종목의 계획마다 판정한다 (한 트랜잭션, 계획 단위 SAVEPOINT)."""
        try:
            with self.store.tx() as db:
                q_id = ledger.record_quote(db, q)
                self.actions["preopen_quotes"] += 1
                for p in plans:
                    with self._guard(db, "preopen", order_id=p["id"], ticker=p["ticker"]):
                        if self._preopen_decide(db, p, q, q_id, now) == "PASS":
                            self.actions["preopen_pass"] += 1
        except Exception as exc:
            self._note_error("preopen_tx", {"ticker": q.ticker}, exc)

    def _preopen_apply(self, plans: list, seen: dict, now) -> None:
        """저장된 관측으로 판정한다 (통과는 쓰기 없음: 판정이 필요한 계획이 없으면 트랜잭션도 열지 않는다)."""
        todo = [p for p in plans if not self._preopen_pass(p, seen[p["ticker"]][1])]
        if not todo:
            return
        try:
            with self.store.tx() as db:
                for p in todo:
                    q_id, q = seen[p["ticker"]]
                    with self._guard(db, "preopen", order_id=p["id"], ticker=p["ticker"]):
                        self._preopen_decide(db, p, q, q_id, now)
        except Exception as exc:
            self._note_error("preopen_tx", {}, exc)

    def _preopen_decide(self, db, p, q: QuoteEvidence, q_id, now) -> str | None:
        """계획 하나를 장전 관측으로 판정 (호출 측 SAVEPOINT 안). 이미 PLANNED 가 아니면 건드리지 않는다."""
        row = db.execute("SELECT state FROM abu_orders WHERE id=?", (p["id"],)).fetchone()
        if row is None or row["state"] != "PLANNED":
            return None
        if not q.valid:
            ledger.end_buy(db, p["id"], "BLOCKED", PREOPEN_BLOCK, now)
            self.actions["blocked"] += 1
            return "BLOCKED"
        if chase_hit(Decimal(p["dec_price"]), q.price):
            ledger.start_buy(db, p["id"], q_id, q, OpenVerdict(False, PREOPEN_CHASE), "", now)
            self.actions["buy_skipped_open"] += 1
            return "SKIPPED_OPEN"
        return "PASS"

    def _preopen_block(self, plans: list, now) -> None:
        """창이 끝났는데 장전 관측이 없는 계획: BLOCKED(PREOPEN_UNVERIFIED) (그 종목만)."""
        if not plans:
            return
        try:
            with self.store.tx() as db:
                for p in plans:
                    with self._guard(db, "preopen_block", order_id=p["id"], ticker=p["ticker"]):
                        row = db.execute("SELECT state FROM abu_orders WHERE id=?", (p["id"],)).fetchone()
                        if row is None or row["state"] != "PLANNED":
                            continue
                        ledger.end_buy(db, p["id"], "BLOCKED", PREOPEN_BLOCK, now)
                        self.actions["blocked"] += 1
        except Exception as exc:
            self._note_error("preopen_block_tx", {}, exc)

    # ── 정규장 ───────────────────────────────────────────────────
    def _watch(self, now, clk, held: bool) -> list:
        """조회 대상. 매수 중인 종목은 매 tick, 포지션만 있는 종목은 quote_interval_sec 간격.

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
            rows.extend((r["ticker"], r["exchange"]) for r in db.execute(   # 보유 (NEEDS_REVIEW 는 가격만 감시)
                "SELECT ticker, exchange FROM abu_positions WHERE state IN ('OPEN','NEEDS_REVIEW') ORDER BY id"))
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
            if held:
                # 보류 중에는 tick 당 1건만 본다. 가장 오래전에 조회한 종목부터 돌아가며 확인한다: 시세가 계속 무효인
                # 한 종목이 나머지 종목의 손절 감시를 막지 않는다 (조회할 때마다 abu_quotes 행이 남아 순서가 바뀐다)
                last = dict(db.execute("SELECT ticker, MAX(requested_at) FROM abu_quotes GROUP BY ticker").fetchall())
                watch = sorted(watch, key=lambda w: last.get(w[0]) or 0)[:1]
        return watch[:s.max_watch]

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
            except AuthFailed:
                raise
            except Exception as exc:                    # 이 종목만의 예상 밖 오류: 무효 시세로 남기고 다음 종목을 본다
                self._note_error("quote", {"ticker": ticker}, exc, kind="QUOTE_ERROR")
                q = self._error_quote(ticker, ex, exc)
            if q.valid:
                valid_n += 1
            elif q.invalid_reason != AFTER_CLOSE:       # 마감 이후 시세는 조회 오류가 아니다
                invalid_n += 1
            try:
                # 시세 적용은 유효 시세에만 일어나므로 보류(held) 중이어도 손절·급변 재확인은 항상 정상 처리한다 (#4).
                # 새 매수 시작·재주문만 보류 그대로다 (PLANNED → BLOCKED(ERROR_HOLD), 보수적 해석).
                self._process_ticker(market, ticker, ex, q, clk, held)
            except (RateLimited, BudgetExhausted) as exc:
                rate_limited = rate_limited or isinstance(exc, RateLimited)
                break
            except AuthFailed:
                raise
            except Exception as exc:                    # 급변 재확인 중 오류 등: 로트는 미확인으로 남아 있다
                self._note_error("quote_apply", {"ticker": ticker}, exc, kind="QUOTE_ERROR")
            if held and q.valid:
                break                                   # 보류 중 조회는 1건뿐이다 (_watch 가 1건으로 제한)
        if valid_n:
            self._auth_ok(self.clock())
            self._set_errors(0)
        elif invalid_n or rate_limited:
            self._set_errors(None)

    def _error_quote(self, ticker, ex, exc) -> QuoteEvidence:
        now = self.clock()
        return QuoteEvidence(ticker, ex, now, now, None, None, "ERROR", False, f"{type(exc).__name__}: {str(exc)[:200]}")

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
            if q.valid:                                 # 받은 가격이 사라졌다: 옛 가격으로 그날을 확정하지 않게 기억한다
                _UNRECORDED.setdefault(self.store.path, {})[ticker] = (clk.session.day.isoformat(), q.received_at)
            self._note_error("ticker_tx", {"ticker": ticker}, exc)
            return
        if confirms:
            self._confirm(market, ticker, ex, confirms, clk)

    def _apply_quote(self, db, ticker, q, q_id, now, clk, held: bool) -> list:
        """그 종목의 열린 BUY → 포지션 순서로 유효 시세 q 를 적용한다. 급변 재확인이 필요한 (로트 id, 첫 시세) 목록을 돌려준다.

        held(오류 보류)는 BUY 단계(시작·재주문)에만 영향을 준다. 유효 시세는 보류를 푸는 근거라 손절·재확인은 항상 적용한다.
        """
        s = self.settings
        today = clk.session.day.isoformat()
        orders = [dict(r) for r in db.execute(
            _ORDER_SQL + f"WHERE o.ticker=? AND o.side='BUY' AND o.state IN ({_OPEN_MARKS}) ORDER BY o.id",
            (ticker, *OPEN_STATES))]
        for o in orders:
            if o["session_day"] != today or not (o["expires_at"] or 0) > now:
                continue            # 이전 세션 BUY 는 만료·시세 없는 확인 몫이다 (다음 세션 시세로 시작·체결·재주문 금지)
            with self._guard(db, "buy", order_id=o["id"], ticker=ticker):
                self._buy_step(db, o, q, q_id, now, clk, held)

        # 매수 처리 뒤에 포지션을 다시 읽는다: 같은 tick 에 체결된 수량도 이 시세로 손절 판정한다 (D11).
        positions = [dict(r) for r in db.execute(
            "SELECT * FROM abu_positions WHERE ticker=? AND state IN ('OPEN','NEEDS_REVIEW') ORDER BY id", (ticker,))]
        confirms: list = []
        for p in positions:
            with self._guard(db, "position", position_id=p["id"], ticker=ticker) as failed:
                if p["state"] == "NEEDS_REVIEW":
                    ledger.set_last_price(db, p["id"], q.price, now)    # 가격만: 청산 없음 (자동 해소 없음)
                    continue
                late = ledger.is_late_lot(db, p["id"])
                if late and p["opened_at"] == now:
                    # 이번 tick 에 늦은 체결로 열린 로트: 체결 반영 뒤 받은 다음 유효 시세에서 청산한다
                    self.actions["late_lot_wait"] += 1
                    continue
                v = stop_check(_LATE_STOP if late else Decimal(p["initial_stop"]), q.price,
                               _dec(p["last_valid_price"]), s)
                if v.action == "CONFIRM":
                    ledger.mark_unconfirmed(db, [p["id"]], today, now)      # 시세와 같은 tx: 확인되면 set_last_price 가 지운다
                    confirms.append((p["id"], q.price))
                    continue
                ledger.set_last_price(db, p["id"], q.price, now)
                if v.action == "TRIGGER":
                    self._stop_exit(db, p["id"], v.ref, q_id, now, late)
            if failed:                                  # 이 로트만 되돌려졌다: 옛 가격을 오늘 평가에 쓰지 않는다
                ledger.mark_unconfirmed(db, [p["id"]], today, now)
        return confirms

    def _mark_unrecorded(self, db, ticker, day: str, at: float) -> None:
        """at 뒤에 정상 가격을 받지 못한 보유 로트를 미확인으로 남긴다 (ticker 가 None 이면 전부)."""
        ids = [r[0] for r in db.execute(
            "SELECT id FROM abu_positions WHERE state!='CLOSED' AND (? IS NULL OR ticker=?) "
            "AND (last_valid_at IS NULL OR last_valid_at<=?)", (ticker, ticker, at))]
        if ids:
            ledger.mark_unconfirmed(db, ids, day, at)

    def _flush_unrecorded(self) -> bool:
        """쓰지 못한 시세를 미확인 표시로 남긴다. 남길 것이 없거나 남겼으면 True."""
        lost = _UNRECORDED.get(self.store.path)
        if not lost:
            return True
        try:
            with self.store.tx() as db:
                for ticker, (day, at) in lost.items():
                    self._mark_unrecorded(db, ticker, day, at)
        except Exception as exc:
            self._note_error("unrecorded_quote", {"tickers": sorted(lost)}, exc)
            return False
        del _UNRECORDED[self.store.path]
        return True

    def _stop_exit(self, db, position_id, ref, q_id, now, late: bool) -> None:
        """즉시 가상 청산 (호출 측 SAVEPOINT 안). OPEN 이 아니면 원장이 StaleState 로 거부한다 (중복 청산 없음)."""
        reason = "STOP_LATE_FILL" if late else "STOP"
        ledger.stop_exit(db, position_id, ref, q_id, now, reason=reason)
        self.actions["stop_" + reason.lower()] += 1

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
            # H2: 현재 tick 설정에 장전 검증 토큰이 없거나 장전 통과 기록이 없으면 시작하지 않는다 (그 종목만)
            if PREOPEN_TOKEN not in s.verified_contracts or not self._preopen_passed(db, o):
                ledger.end_buy(db, o["id"], "BLOCKED", PREOPEN_BLOCK, now)
                self.actions["blocked"] += 1
                return
            if held:                                    # 오류 보류 중 유효 시세: 시작하지 않고 BLOCKED
                ledger.end_buy(db, o["id"], "BLOCKED", "ERROR_HOLD", now)
                self.actions["blocked"] += 1
                return
            # 7% 는 시작 검사보다 먼저 본다: 도달하면 이 신호는 영구 종료 (사이클이 주문 행으로 닫힌다).
            # 고가는 USA20101_HIGH_SCOPE 검증 토큰이 있을 때만 쓴다 (없으면 현재가만, rev4 1.4).
            high = getattr(q, "high", None) if HIGH_TOKEN in s.verified_contracts else None
            chase = chase_hit(S, P) or (high is not None and chase_hit(S, high))
            verdict = OpenVerdict(False, "CHASE_7PCT") if chase else open_check(K, P)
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
            self.actions["buy_" + ledger.start_buy(db, o["id"], q_id, q, verdict, ref, now, high=high).lower()] += 1
            return
        # WORKING: 10:30 선검사 → 체결 판정 → 종료 조건 → 재주문 요청 (7.2)
        # 10:30 이후 수신 시세로는 가상 체결을 추론하지 않는다 (#2). 기한 뒤 반영하는 체결은 취소 확인에서 executor 가
        # 보고한 것(CancelResult.fill_qty)뿐이다.
        o["filled_qty"] = ledger.filled_qty(db, o["id"])
        reason = None
        if t_eff >= self._manage_end(o["session_day"]):
            reason = "WINDOW_END"
        else:
            obs = ex.observe(o, q)
            if self._apply_fill(db, o, obs.state == "FILLED", obs.qty, obs.price, q_id, now, obs.basis):
                return
            reason = end_condition(S, K, P)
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
        if ledger.replace_count(db, o["decision_id"]) >= s.max_replaces_per_session:
            self._confirm_cancel(db, o, now, "REPLACE_LIMIT")   # 한도(기본 0) 소진: 시세 없이 확정, REPLACE 없음
            return
        if q is None or held:
            self.actions["buy_cancel_wait_quote"] += 1       # 같은 tick 유효 시세로 다시 검사해야 한다 (예약 유지)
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

    def _confirm(self, market, ticker, ex, items: list, clk):
        """급변 시세 확인: 같은 tick 안에서 종목당 1회 재조회 (호출은 tx 밖, 두 번째 시세는 별도 tx 로 기록).

        일치하고 손절 기준 이하면 두 번째 시세로 STOP_EXIT, 불일치면 NEEDS_REVIEW. 이미 OPEN 이 아닌 로트는 건너뛴다.
        """
        s = self.settings
        try:
            q2 = close_guard(market.quote(ticker, ex), clk.session)
        except S01Yield:
            # S01 에 양보해 보내지 않았을 뿐이다: 로트는 OPEN 그대로 두고 다음 tick 의 새 시세로 급변 판정부터 다시 한다
            self.actions["confirm_deferred_s01"] += 1
            self._record_deferred_confirm(ticker, items, clk)
            raise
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
                        late = ledger.is_late_lot(db, pos_id)
                        v = confirm_stop(first, q2.price, _LATE_STOP if late else Decimal(pos["initial_stop"]), s)
                        if v.action == "REVIEW":
                            ledger.needs_review(db, pos_id, v.reason, now)
                            self.actions["needs_review"] += 1
                            continue
                        ledger.set_last_price(db, pos_id, q2.price, now)
                        if v.action == "TRIGGER":
                            self._stop_exit(db, pos_id, v.ref, q2_id, now, late)   # 기준 시세 = 두 번째 유효 시세
        except Exception as exc:
            self._note_error("confirm_tx", {"ticker": ticker}, exc)

    def _record_deferred_confirm(self, ticker, items: list, clk):
        """미뤄진 급변 확인을 알린다 (알림은 로트마다 하루 1건). 평가 제외는 첫 시세와 함께 남긴 표시(mark_unconfirmed)가 맡는다."""
        now, day = self.clock(), clk.session.day.isoformat()
        try:
            with self.store.tx() as db:
                for pos_id, first in items:
                    seen = db.execute("SELECT 1 FROM abu_system_events WHERE kind='JUMP_CONFIRM_DEFERRED' "
                                      "AND json_extract(details_json,'$.position_id')=? "
                                      "AND json_extract(details_json,'$.day')=? LIMIT 1", (pos_id, day)).fetchone()
                    Store.event(db, "INFO" if seen else "WARN", "JUMP_CONFIRM_DEFERRED", now, position_id=pos_id, day=day,
                                ticker=ticker, first_price=str(first))
        except Exception as exc:
            self._note_error("confirm_deferred_tx", {"ticker": ticker}, exc)

    def _review_unconfirmed(self, ticker, items: list, code: str, detail, q2):
        """급변 재확인이 무효·실패: OPEN 포지션을 NEEDS_REVIEW 로 (실패 근거 보존, 청산·체결 없음)."""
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
        if not self._flush_unrecorded():
            return                                      # 받은 시세를 남기지 못했다: 표지를 두어 재시작해도 알 수 있게 한다
        with self.store.tx() as db:
            db.execute("DELETE FROM abu_runtime WHERE key=?", (RT_PHASE,))

    def _notify_direct(self, level: str, kind: str, key: str, **details):
        """저널을 거치지 않는 알림을 채널별 대기 목록에 넣는다 (저널 기록 실패 시 URGENT 용). 전송은 tick 끝의 `_notify` 가 한다.

        같은 (저널, 오류 키, 채널)은 보낸 뒤 ERROR_DEDUPE_SEC 동안 다시 보내지 않는다 (프로세스 메모리, 재시작하면 다시 보낸다).
        """
        now = self.clock()
        for k in [k for k, t in _DIRECT_SENT.items() if now - t >= ERROR_DEDUPE_SEC]:
            del _DIRECT_SENT[k]                         # 창 밖 항목 정리
        text = f"{kind} [저널 기록 실패, 직접 전송] {json.dumps(details, ensure_ascii=False, sort_keys=True, default=str)}"
        for name in notify.channels_of(self.notifier):
            if (self.store.path, key, name) not in _DIRECT_SENT:
                notify.dispatcher(self.store.path).queue_direct(name, notify.Item(("direct", key), level, text))

    def _notify_safely(self):
        try:
            self._notify()
        except Exception:
            log.error("[자동매수 SHADOW] 알림 처리 실패", exc_info=True)

    def _notify(self):
        """알림을 채널별로 보내고(쓰기 트랜잭션 밖, 제한 시간까지만 대기) 결과만 짧은 tx 로 남긴다 (최소 한 번 전송).

        설정된 모든 채널에 보낸 이벤트만 notified=1 이다. 일부 채널만 성공하면 `notify_partial` 에 남겨 실패한 채널만 다시
        보낸다. 결과 기록이 실패하거나 보낸 직후 크래시하면 같은 이벤트가 중복될 수 있다.
        """
        channels = notify.channels_of(self.notifier)
        if not channels:
            return
        d, now = notify.dispatcher(self.store.path), self.clock()
        self._record_sent(channels, d.collect(now), now)       # 지난 tick 에서 늦게 끝난 전송
        pending: dict[str, list] = {}
        try:
            with self.store.read() as db:
                rows = db.execute(
                    "SELECT id, level, kind, details_json FROM abu_system_events "
                    "WHERE notified=0 AND (level IN ('WARN','URGENT') OR kind='DAILY_REPORT') ORDER BY id").fetchall()
                partial = Store.get_runtime(db, RT_NOTIFY) or {}
            d.forget({r["id"] for r in rows})
            for r in rows:
                done = (partial.get(str(r["id"])) or {}).get("ok", ())
                item = notify.Item(r["id"], r["level"], self._event_text(r))
                for name in channels:
                    if name not in done:
                        pending.setdefault(name, []).append(item)
        except Exception:                                      # 저널을 읽지 못해도 직접 알림은 보낸다
            log.warning("[자동매수 SHADOW] 보낼 알림을 읽지 못했습니다", exc_info=True)
        self._record_sent(channels, d.send(channels, pending, now), now)

    @staticmethod
    def _event_text(r) -> str:
        if r["kind"] == "DAILY_REPORT":
            text = json.loads(r["details_json"] or "{}").get("text")
            if text:
                return text
        return f"{r['kind']} {r['details_json'] or ''}".strip()

    def _record_sent(self, channels, results, now) -> None:
        sent: dict[int, set] = {}
        for name, key, ok in results:
            if ok and isinstance(key, int):
                sent.setdefault(key, set()).add(name)
            elif ok:
                _DIRECT_SENT[(self.store.path, key[1], name)] = now
        try:
            with self.store.read() as db:
                before = Store.get_runtime(db, RT_NOTIFY) or {}
            partial, done = dict(before), []
            for i, names in sent.items():
                cur = partial.get(str(i)) or {"ok": [], "at": now}
                partial[str(i)] = {"ok": sorted(names | set(cur["ok"])), "at": cur["at"]}
            for i, cur in list(partial.items()):
                if set(channels) <= set(cur["ok"]) or now - cur["at"] >= PARTIAL_GIVE_UP_SEC:
                    done.append((int(i),))
                    del partial[i]
            if not done and partial == before:
                return
            with self.store.tx() as db:
                db.executemany("UPDATE abu_system_events SET notified=1 WHERE id=? AND notified=0", done)
                if partial != before:
                    Store.set_runtime(db, RT_NOTIFY, partial)
        except Exception:
            log.warning("[자동매수 SHADOW] 알림 발송 표시 실패 (다음 tick 에 다시 보낼 수 있음)", exc_info=True)
