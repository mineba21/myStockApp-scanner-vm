"""SHADOW 호출 예산 (설계 §9.3).

account1 App Key 의 조회 한도(초당 5회)를 S01·주문·화면 조회와 공유하므로 SHADOW 는
전체 초당 1회·TR별 초당 1회·tick 당 20회, KST 09:00~10:00 호출 0, 429 즉시 정지 후 60초 쿨다운.
RateLimited·BudgetExhausted 는 KiwoomError 가 아니다: S01 의 429 재시도(_read_retry)와
QuoteUnavailable 변환을 타지 않고 호출자까지 그대로 올라간다 (재시도 루프 없음).

실제 전송 단위 보장 (Codex P1-4):
- 피크 시간·쿨다운·tick 상한·간격은 간격 대기 '뒤', 실제 전송 직전에 다시 검사한다.
- 429 쿨다운과 직전 전송 시각(전체·TR별)은 SHADOW 저널 runtime `api_budget` 에 영속한다(JournalBudgetState).
  프로세스 재시작·새 CallBudget·lease 인수 뒤에도 남은 쿨다운과 간격을 지킨다. 영속 상태를 확인할 수 없으면
  (require_state 인데 상태 없음·저널 읽기 실패) 보내지 않는다.
- ThrottledSession 은 리다이렉트를 따라가지 않고(allow_redirects=False) 어댑터 재시도 0 이다. 모든 HTTP 메서드가
  예산을 거친다. 전송마다 'sent' 를 세고, 보내지 않은 호출은 'budget_skip' 으로만 센다.
이 보장은 SHADOW 자체 호출 제한이다. account1 App Key 전체에서 S01 우선권을 보장하지는 않는다.
"""
from __future__ import annotations

import math
import time
from collections import Counter
from datetime import datetime
from zoneinfo import ZoneInfo

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

KST = ZoneInfo("Asia/Seoul")
PEAK_START_HOUR, PEAK_END_HOUR = 9, 10
OAUTH_API_ID = "oauth"
OUTCOMES = ("sent", "ok", "err", "http_429", "timeout", "budget_skip")
STATE_KEY = "api_budget"
_MAX_WAIT_ROUNDS = 8


class RateLimited(Exception):
    """429 응답: 그 tick 의 조회를 즉시 멈춘다."""


class BudgetExhausted(Exception):
    """쿨다운·tick 상한·피크 시간·영속 상태 불명이라 이번 호출을 보내지 않았다.

    not_sent: web.kiwoom_holdings.get_token_entry 는 이 표시가 있는 예외를 '발급 시도·실패'로 기록하지 않는다.
    (기록되면 같은 발급 잠금을 기다리던 S01 발급이 TokenIssueSkipped(peer_failed) 로 끝난다.)
    """
    not_sent = True


class JournalBudgetState:
    """SHADOW 저널 runtime `api_budget` = {cooldown_until, last_any, last_by_tr}.

    reserve 는 lease fencing 이 걸린 쓰기 tx 안에서 판단·기록한다 (lease 를 잃었으면 LeaseLost, 전송하지 않음).
    쿨다운 기록은 늘리기만 하는 안전 방향 쓰기라 lease 와 무관하게 남긴다 (lease 를 잃은 직후의 429 도 다음 작업자가
    지키도록).
    """

    def __init__(self, store, clock=time.time):
        self.store, self.clock = store, clock

    def reserve(self, api_id: str, now: float, gap_any: float, gap_tr: float) -> tuple[str, float]:
        """('cooldown', 남은초) · ('wait', 대기초) · ('ok', 0). 'ok' 면 전송 시각을 이미 기록했다."""
        from trading.auto_buy_us.store import Store
        with self.store.tx() as db:
            st = dict(Store.get_runtime(db, STATE_KEY) or {})
            until = float(st.get("cooldown_until") or 0)
            if now < until:
                return "cooldown", until - now
            by_tr = dict(st.get("last_by_tr") or {})
            due = max(float(st.get("last_any") or -math.inf) + gap_any,
                      float(by_tr.get(api_id, -math.inf)) + gap_tr)
            if due > now:
                return "wait", due - now
            by_tr[api_id] = now
            st.update(last_any=now, last_by_tr=by_tr)
            Store.set_runtime(db, STATE_KEY, st)
            return "ok", 0.0

    def extend_cooldown(self, until: float) -> None:
        from trading.auto_buy_us.store import Store
        with self.store._raw_tx(fenced=False) as db:
            st = dict(Store.get_runtime(db, STATE_KEY) or {})
            st["cooldown_until"] = max(float(st.get("cooldown_until") or 0), until)
            Store.set_runtime(db, STATE_KEY, st)


class CallBudget:
    """tick 단위 SHADOW 호출 예산. 프로세스당 하나(runner), 영속 상태는 엔진이 tick 마다 붙인다."""

    def __init__(self, settings, clock=time.time, sleep=time.sleep, *, require_state: bool = False):
        self.settings = settings
        self.clock, self.sleep = clock, sleep
        self.require_state = require_state
        self.state: JournalBudgetState | None = None
        self.calls_this_tick = 0
        self.cooldown_until = -math.inf
        self._last_any = -math.inf
        self._last_by_tr: dict[str, float] = {}
        self._stats: Counter = Counter()

    def attach_state(self, state: JournalBudgetState | None) -> None:
        self.state = state

    def start_tick(self) -> None:
        self.calls_this_tick = 0

    def _skip(self, api_id: str, reason: str):
        self._stats[(api_id, "budget_skip")] += 1
        raise BudgetExhausted(f"{api_id}: {reason}")

    def _gate(self, api_id: str, now: float) -> None:
        """전송 직전 검사 (대기 뒤에도 다시 부른다)."""
        if PEAK_START_HOUR <= datetime.fromtimestamp(now, KST).hour < PEAK_END_HOUR:
            self._skip(api_id, "KST 09:00~10:00 피크 시간에는 SHADOW 조회를 하지 않습니다.")
        if now < self.cooldown_until:
            self._skip(api_id, f"429 쿨다운 중입니다 ({int(self.cooldown_until - now) + 1}초 남음).")
        if self.calls_this_tick >= self.settings.max_calls_per_tick:
            self._skip(api_id, f"tick 당 호출 상한 {self.settings.max_calls_per_tick}회에 도달했습니다.")
        if self.require_state and self.state is None:
            self._skip(api_id, "영속 호출 제한 상태가 없어 보내지 않습니다.")

    def acquire(self, api_id: str) -> None:
        from trading.auto_buy_us.store import LeaseLost
        gap_any = 1.0 / self.settings.calls_per_sec
        gap_tr = 1.0 / self.settings.per_tr_per_sec
        for _ in range(_MAX_WAIT_ROUNDS):
            now = self.clock()
            self._gate(api_id, now)
            wait = max(self._last_any + gap_any, self._last_by_tr.get(api_id, -math.inf) + gap_tr) - now
            if wait > 0:
                self.sleep(wait)
                continue
            if self.state is not None:
                try:
                    verdict, sec = self.state.reserve(api_id, now, gap_any, gap_tr)
                except LeaseLost as exc:
                    exc.not_sent = True               # 토큰 발급 경로에서 '발급 실패'로 기록되지 않게
                    self._stats[(api_id, "budget_skip")] += 1
                    raise
                except Exception as exc:
                    self._skip(api_id, f"영속 호출 제한 상태를 확인할 수 없어 보내지 않습니다 ({type(exc).__name__}).")
                if verdict == "cooldown":
                    self.cooldown_until = max(self.cooldown_until, now + sec)
                    self._skip(api_id, f"429 쿨다운 중입니다 ({int(sec) + 1}초 남음, 영속 상태).")
                if verdict == "wait":
                    self.sleep(sec)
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
            if self.state is not None:
                try:
                    self.state.extend_cooldown(until)
                except Exception:
                    self.state = None if self.require_state else self.state   # 기록 실패: 이후 전송 보류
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


def _no_retry_adapter() -> HTTPAdapter:
    return HTTPAdapter(max_retries=Retry(total=0, connect=0, read=0, redirect=0, status=0, other=0,
                                         raise_on_redirect=False, raise_on_status=False))


class ThrottledSession(requests.Session):
    """SHADOW 전용 세션. 모든 요청이 예산을 거치고, 리다이렉트·어댑터 재시도 없이 요청 1건 = 전송 1건이다.
    429 는 응답을 돌려주기 전에 RateLimited 로 끊는다."""

    def __init__(self, budget: CallBudget):
        super().__init__()
        self.budget = budget
        self.mount("https://", _no_retry_adapter())
        self.mount("http://", _no_retry_adapter())

    def request(self, method, url, *args, headers=None, **kw):
        api_id = (headers or {}).get("api-id") or OAUTH_API_ID
        kw["allow_redirects"] = False
        self.budget.acquire(api_id)
        self.budget.on_sent(api_id)
        try:
            response = super().request(method, url, *args, headers=headers, **kw)
        except requests.Timeout:
            self.budget.on_timeout(api_id)
            raise
        except requests.RequestException:
            self.budget.on_error(api_id)
            raise
        self.budget.on_response(api_id, response.status_code)
        if 300 <= response.status_code < 400:
            # 리다이렉트는 따라가지 않는다 (후속 전송 없음). 응답 본문을 정상 데이터로 쓰지 않도록 오류로 끝낸다.
            raise requests.HTTPError(f"{api_id}: 리다이렉트 응답 {response.status_code} (따라가지 않음)",
                                     response=response)
        return response
