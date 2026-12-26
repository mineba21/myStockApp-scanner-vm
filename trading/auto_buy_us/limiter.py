"""SHADOW 호출 예산 (설계 §9.3, 단순화 설계 10.3).

account1 App Key 의 조회 한도(초당 5회)를 S01·주문·화면 조회와 공유하므로 SHADOW 는
전체 초당 1회·TR별 초당 1회·tick 당 20회, KST 09:00~10:00 호출 0, 429 즉시 정지 후 60초 쿨다운.
RateLimited·BudgetExhausted 는 KiwoomError 가 아니다: S01 의 429 재시도(_read_retry)와
QuoteUnavailable 변환을 타지 않고 호출자까지 그대로 올라간다 (재시도 루프 없음).

실제 전송 단위 보장 (메모리만, 단일 작업자):
- 전송 직전 검사 순서: 피크 시간 → 쿨다운(`max(429 쿨다운, not_before)`) → tick 상한 → 간격 대기 → 대기 뒤 같은 검사를
  다시 → 전송. `acquire` 는 DB 에 접근하지 않는다(전송 직전 DB 대기로 검사와 전송 사이가 벌어지지 않게).
- `not_before` 는 엔진의 복구 점검이 `hold_until` 로 건다: 잠금 획득 + 60초와 저널 `api_cooldown_until` 중 늦은 시각.
- 429 는 메모리 쿨다운을 건 뒤 `on_cooldown(until)` 으로 저널 기록을 요청한다. 기록이 실패해도(콜백 예외는 삼킨다)
  이 프로세스는 메모리 쿨다운으로 지키고, 다음 작업자는 잠금 획득 + 60초로 지킨다.
- ThrottledSession 은 리다이렉트를 따라가지 않고(allow_redirects=False) 어댑터 재시도 0 이다. 모든 HTTP 메서드가
  예산을 거친다. 전송마다 'sent' 를 세고, 보내지 않은 호출은 'budget_skip' 으로만 센다.
- 실제 전송 경계: 장착된 어댑터(`_SendGuardAdapter`)가 send() 진입에서 피크 시간·쿨다운을 대기 없이 다시 검사한다
  (`check_send`). acquire 통과 뒤 전송 전에 금지 시간에 들어가면 보내지 않는다(BudgetExhausted, not_sent).
- 조회 TR 만 보낸다(`READ_API_IDS`). 주문·취소를 포함한 그 밖의 요청은 세션과 어댑터 양쪽에서 거부한다(OrderPathRefused).
- S01 양보: `s01_active()` 가 참이면 보내지 않는다. 최대 `S01_WAIT_SEC` 기다렸다가 그래도 진행 중이면 BudgetExhausted.
  토큰 발급(oauth)은 공용 발급 잠금을 쥔 채 불리므로 **기다리지 않고** 바로 포기한다(기다리면 그 잠금을 기다리는 S01 과 맞물린다).
- 공통 승인기(trading/kiwoom_call_gate): `gate` 가 붙어 있으면 어댑터가 실제 전송 직전에 최종 승인을 받는다. S01 이 준 허가 시간,
  App Key 공통 429 쿨다운, 최근 1초 무호출, SHADOW 동시 1건을 모두 만족해야 한다. 거부는 S01Yield(not_sent)이고, 자리는 응답이 끝날
  때까지(timeout 과 무관하게) 쥔다. 운영 경로(`market.build_market_data`)는 항상 승인기를 붙인다.
"""
from __future__ import annotations

import logging
import math
import time
from collections import Counter
from contextlib import contextmanager
from datetime import datetime
from typing import Callable
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from trading.kiwoom_call_gate import P3, ShadowRefused, Ticket, limit_in_body
from trading.kiwoom_readonly import TOKEN_PATH

log = logging.getLogger(__name__)

KST = ZoneInfo("Asia/Seoul")
PEAK_START_HOUR, PEAK_END_HOUR = 9, 10
OAUTH_API_ID = "oauth"
OUTCOMES = ("sent", "ok", "err", "http_429", "timeout", "budget_skip")
_MAX_WAIT_ROUNDS = 8
S01_WAIT_SEC, S01_POLL_SEC = 8.0, 0.5
# SHADOW 가 보낼 수 있는 TR 전부: 시세, 예수금, 통화별 평가, 잔고, 토큰 발급
READ_API_IDS = frozenset({OAUTH_API_ID, "usa20101", "ust21110", "ust21120", "ust21070"})


class OrderPathRefused(RuntimeError):
    """조회 허용 목록에 없는 요청 (주문 TR 포함). SHADOW 세션으로는 보내지 않는다."""


def _checked_api_id(headers, url) -> str:
    api_id, path = (headers or {}).get("api-id"), urlsplit(str(url)).path
    if not api_id and path == TOKEN_PATH:
        return OAUTH_API_ID
    if api_id not in READ_API_IDS or api_id == OAUTH_API_ID or "ordr" in path.lower():
        raise OrderPathRefused(f"자동매수 SHADOW 는 조회 TR 만 보낼 수 있습니다 (api-id={api_id!r}).")
    return api_id


class RateLimited(Exception):
    """429 응답: 그 tick 의 조회를 즉시 멈춘다."""


class BudgetExhausted(Exception):
    """쿨다운·tick 상한·피크 시간이라 이번 호출을 보내지 않았다.

    not_sent: web.kiwoom_holdings.get_token_entry 는 이 표시가 있는 예외를 '발급 시도·실패'로 기록하지 않는다.
    (기록되면 같은 발급 잠금을 기다리던 S01 발급이 TokenIssueSkipped(peer_failed) 로 끝난다.)
    """
    not_sent = True


class S01Yield(BudgetExhausted):
    """S01 자동손절에 양보해 보내지 않았다 (시세·계좌 상태에 대해 아무것도 말해 주지 않는다. 다음 tick 에 다시 시도)."""


class CallBudget:
    """SHADOW 호출 예산. 프로세스당 하나(runner): 429 쿨다운·간격·not_before 가 tick 을 넘어 유지된다."""

    def __init__(self, settings, clock=time.time, sleep=time.sleep, s01_active: Callable[[], bool] | None = None):
        self.settings = settings
        self.s01_active = s01_active         # S01 tick 진행 여부 (runner 가 s01_guard.s01_tick_active 를 넘긴다)
        self.clock, self.sleep = clock, sleep
        self.calls_this_tick = 0
        self.cooldown_until = -math.inf
        self.not_before: float = -math.inf
        self.send_by: float = math.inf       # 이 시각부터는 보내지 않는다 (장전 조회 기한, `send_until`)
        self.on_cooldown: Callable[[float], None] | None = None
        self.gate = None                     # 공통 승인기 (market.build_market_data 가 App Key 에 맞게 붙인다)
        self._last_any = -math.inf
        self._last_by_tr: dict[str, float] = {}
        self._stats: Counter = Counter()

    def start_tick(self) -> None:
        self.calls_this_tick = 0

    def hold_until(self, ts: float) -> None:
        """이 시각 전에는 보내지 않는다. 늘리기만 한다."""
        self.not_before = max(self.not_before, float(ts))

    @contextmanager
    def send_until(self, ts: float):
        """블록 안의 전송 기한. 간격·S01 대기가 끝난 뒤와 어댑터 전송 직전에 다시 검사한다 (넘으면 not_sent)."""
        previous, self.send_by = self.send_by, float(ts)
        try:
            yield
        finally:
            self.send_by = previous

    def wait_remaining(self, now: float) -> float:
        """429 쿨다운·not_before 가 끝날 때까지 남은 초 (0 이면 보낼 수 있다). 피크 시간·tick 상한은 보지 않는다."""
        return max(0.0, max(self.cooldown_until, self.not_before) - now)

    def _skip(self, api_id: str, reason: str):
        self._stats[(api_id, "budget_skip")] += 1
        raise BudgetExhausted(f"{api_id}: {reason}")

    @staticmethod
    def _in_peak(now: float, guard_sec: float) -> bool:
        """[09:00 KST − guard_sec, 10:00 KST) 인가. guard_sec 는 응답 대기(timeout) 중 피크에 걸치는 전송을 막는다."""
        k = datetime.fromtimestamp(now, KST)
        day0 = k.replace(hour=0, minute=0, second=0, microsecond=0)
        start = day0.timestamp() + PEAK_START_HOUR * 3600 - max(0.0, guard_sec)
        end = day0.timestamp() + PEAK_END_HOUR * 3600
        return start <= now < end

    def _gate_time(self, api_id: str, now: float, guard_sec: float) -> None:
        """전송 기한·피크 시간·쿨다운·S01 진행 검사 (대기 없음). 위반이면 BudgetExhausted(not_sent)."""
        if now >= self.send_by:
            self._skip(api_id, "전송 기한이 지나 보내지 않습니다.")
        if self._in_peak(now, guard_sec):
            self._skip(api_id, "KST 09:00~10:00 피크 시간에는 SHADOW 조회를 하지 않습니다.")
        hold = max(self.cooldown_until, self.not_before)
        if now < hold:
            what = "429 쿨다운" if self.cooldown_until >= self.not_before else "재시작 쿨다운(잠금 획득 후 대기)"
            self._skip(api_id, f"{what} 중입니다 ({int(hold - now) + 1}초 남음).")
        if self._s01_busy():
            self._stats[(api_id, "budget_skip")] += 1
            raise S01Yield(f"{api_id}: S01 자동손절 tick 이 진행 중이라 양보합니다.")

    def _s01_busy(self) -> bool:
        """S01 상태를 확인할 수 없으면 진행 중으로 본다 (보내지 않는 쪽)."""
        if self.s01_active is None:
            return False
        try:
            return bool(self.s01_active())
        except Exception:
            log.warning("[자동매수 SHADOW] S01 진행 여부 확인 실패, 이번 조회를 보내지 않습니다", exc_info=True)
            return True

    def check_send(self, api_id: str, guard_sec: float = 0.0) -> None:
        """실제 전송 경계(어댑터 send 진입)에서 한 번 더: 피크 시간·쿨다운·S01 진행을 대기 없이 검사한다 (Codex rev4 A4)."""
        self._gate_time(api_id, self.clock(), guard_sec)

    def clear_to_send(self, api_id: str, guard_sec: float = 0.0) -> None:
        """어댑터가 실제 전송 직전에 부른다: 자체 검사 → 공통 승인기의 최종 승인(통과하면 SHADOW 자리를 쥔다)."""
        for last in (False, False, True):
            self.check_send(api_id, guard_sec)
            if self.gate is None:
                return
            try:
                self.gate.admit_shadow(api_id)
                return
            except ShadowRefused as exc:
                if exc.retry_in is None or last or api_id == OAUTH_API_ID:
                    self._stats[(api_id, "budget_skip")] += 1
                    raise S01Yield(f"{api_id}: 공통 승인기가 보내지 않습니다. {exc}") from exc
                self.sleep(exc.retry_in)

    def _gate(self, api_id: str, now: float, guard_sec: float = 0.0) -> None:
        """전송 직전 검사 (대기 뒤에도 다시 부른다). 메모리만 본다."""
        self._gate_time(api_id, now, guard_sec)
        if self.calls_this_tick >= self.settings.max_calls_per_tick:
            self._skip(api_id, f"tick 당 호출 상한 {self.settings.max_calls_per_tick}회에 도달했습니다.")

    def acquire(self, api_id: str, *, guard_sec: float = 0.0) -> None:
        gap_any = 1.0 / self.settings.calls_per_sec
        gap_tr = 1.0 / self.settings.per_tr_per_sec
        s01_wait = 0.0 if api_id == OAUTH_API_ID else S01_WAIT_SEC
        for _ in range(_MAX_WAIT_ROUNDS):
            while s01_wait > 0 and self._s01_busy():
                self.sleep(S01_POLL_SEC)
                s01_wait -= S01_POLL_SEC
            now = self.clock()
            self._gate(api_id, now, guard_sec)
            wait = max(self._last_any + gap_any, self._last_by_tr.get(api_id, -math.inf) + gap_tr) - now
            if wait > 0:
                self.sleep(wait)
                continue
            self._last_any = now
            self._last_by_tr[api_id] = now
            self.calls_this_tick += 1
            return
        self._skip(api_id, "호출 간격 대기가 반복되어 보내지 않습니다.")

    def on_sent(self, api_id: str) -> None:
        self._stats[(api_id, "sent")] += 1

    def on_response(self, api_id: str, status_code) -> None:
        if status_code == 429:
            self._stats[(api_id, "http_429")] += 1
            until = self.clock() + self.settings.cooldown_429_sec
            self.cooldown_until = max(self.cooldown_until, until)
            if self.on_cooldown is not None:
                try:
                    self.on_cooldown(until)               # 저널 기록 요청. 실패해도 메모리 쿨다운은 이미 걸렸다
                except Exception:
                    log.warning("[자동매수 SHADOW] 429 쿨다운 기록 콜백 실패", exc_info=True)
            raise RateLimited(f"{api_id}: HTTP 429 — SHADOW 조회를 멈추고 "
                              f"{self.settings.cooldown_429_sec}초 쉽니다.")
        self._stats[(api_id, "ok" if status_code == 200 else "err")] += 1

    def on_timeout(self, api_id: str) -> None:
        self._stats[(api_id, "timeout")] += 1

    def on_error(self, api_id: str) -> None:
        """응답 없이 끝난 연결 오류 (timeout 제외)."""
        self._stats[(api_id, "err")] += 1

    def drain_stats(self) -> dict[tuple[str, str], int]:
        out, self._stats = dict(self._stats), Counter()
        return out


def _request_timeout(timeout) -> float:
    """requests timeout(숫자 또는 (connect, read))의 합. 없으면 10초."""
    if timeout is None:
        return 10.0
    if isinstance(timeout, (tuple, list)):
        return float(sum(t for t in timeout if t is not None))
    return float(timeout)


class _SendGuardAdapter(HTTPAdapter):
    """재시도 0 어댑터. send() 진입(실제 전송 직전)에서 피크 시간·쿨다운을 다시 검사한다.

    acquire 통과 뒤 전송까지 시간이 흐를 수 있어서(연결 준비 등) 금지 시간에 걸치면 보내지 않는다
    (BudgetExhausted, budget_skip 으로만 센다). api_id 는 요청 헤더 api-id(없으면 oauth), 여유는 timeout + 1초.
    """

    def __init__(self, budget: "CallBudget"):
        self.budget = budget
        super().__init__(max_retries=Retry(total=0, connect=0, read=0, redirect=0, status=0, other=0,
                                           raise_on_redirect=False, raise_on_status=False))

    def send(self, request, **kw):
        api_id = _checked_api_id(request.headers, request.url)
        self.budget.clear_to_send(api_id, guard_sec=_request_timeout(kw.get("timeout")) + 1.0)
        gate = self.budget.gate
        if gate is None:
            return super().send(request, **kw)
        ticket, status, retry_after = Ticket(P3, time.monotonic()), None, None
        try:
            response = super().send(request, **kw)
            status, retry_after = response.status_code, response.headers.get("Retry-After")
            return response
        finally:
            gate.after_send(ticket, status, retry_after)


def _no_retry_adapter(budget: "CallBudget") -> HTTPAdapter:
    return _SendGuardAdapter(budget)


class ThrottledSession(requests.Session):
    """SHADOW 전용 세션. 모든 요청이 예산을 거치고, 리다이렉트·어댑터 재시도 없이 요청 1건 = 전송 1건이다.
    429 는 응답을 돌려주기 전에 RateLimited 로 끊는다."""

    def __init__(self, budget: CallBudget):
        super().__init__()
        self.budget = budget
        self.mount("https://", _no_retry_adapter(budget))
        self.mount("http://", _no_retry_adapter(budget))

    def send(self, request, **kw):
        try:
            response = super().send(request, **kw)     # 본문까지 다 받은 뒤 돌아온다 (stream 아님)
            if self.budget.gate is not None and limit_in_body(response):
                self.budget.gate.limited(response.headers.get("Retry-After"))
            return response
        finally:
            if self.budget.gate is not None:
                self.budget.gate.release_shadow()

    def request(self, method, url, *args, headers=None, **kw):
        api_id = _checked_api_id(headers, url)
        kw["allow_redirects"] = False
        self.budget.acquire(api_id, guard_sec=_request_timeout(kw.get("timeout")) + 1.0)
        try:
            response = super().request(method, url, *args, headers=headers, **kw)
        except BudgetExhausted:
            raise                       # 전송 경계(어댑터 send)에서 거부: 보내지 않음 (budget_skip 은 이미 셌다)
        except requests.Timeout:
            self.budget.on_sent(api_id)
            self.budget.on_timeout(api_id)
            raise
        except requests.RequestException:
            self.budget.on_sent(api_id)
            self.budget.on_error(api_id)
            raise
        except BaseException:
            self.budget.on_sent(api_id)
            raise
        self.budget.on_sent(api_id)
        self.budget.on_response(api_id, response.status_code)
        if 300 <= response.status_code < 400:
            # 리다이렉트는 따라가지 않는다 (후속 전송 없음). 응답 본문을 정상 데이터로 쓰지 않도록 오류로 끝낸다.
            raise requests.HTTPError(f"{api_id}: 리다이렉트 응답 {response.status_code} (따라가지 않음)",
                                     response=response)
        return response
