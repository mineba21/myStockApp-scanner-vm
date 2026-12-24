"""auto_buy_us 테스트 보조: 운영 DB(임시 SQLite) 시드 헬퍼."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone


def utc_naive(aware: datetime) -> datetime:
    """aware datetime → 운영 DB 방식의 naive UTC."""
    return aware.astimezone(timezone.utc).replace(tzinfo=None)


def seed_scan(session, started_utc, finished_utc, rows, triggered_by="scheduler", status="DONE", market="US"):
    """ScanLog 1건과 ScanResult 행을 넣고 ScanLog 를 돌려준다. rows 는 dict 목록(ticker 필수).

    scan_time 기본값은 started + 1분, market 기본값은 'US'. 시각은 naive UTC.
    """
    from database.models import ScanLog, ScanResult

    log = ScanLog(started_at=started_utc, finished_at=finished_utc, market=market,
                  status=status, triggered_by=triggered_by)
    session.add(log)
    session.flush()
    for r in rows:
        kw = {"scan_time": started_utc + timedelta(minutes=1), "market": "US", "price": 100.0,
              "pivot_price": 98.0, "stop_loss": 92.0, "signal_type": "BREAKOUT",
              "signal_date": "2026-11-24"}
        kw.update(r)
        session.add(ScanResult(**kw))
    session.commit()
    return log


# ---------------------------------------------------------------------------
# 키움 조회 대역 (Task 8): 가짜 시계 + api-id 별 대본 응답 어댑터. 네트워크 호출 없음.
# ---------------------------------------------------------------------------
import json
from zoneinfo import ZoneInfo

import requests
from requests.adapters import BaseAdapter
from requests.structures import CaseInsensitiveDict

NY = ZoneInfo("America/New_York")
KST = ZoneInfo("Asia/Seoul")


def ny_ts(y, m, d, hh, mm, ss=0) -> float:
    return datetime(y, m, d, hh, mm, ss, tzinfo=NY).timestamp()


def kst_ts(y, m, d, hh, mm, ss=0) -> float:
    return datetime(y, m, d, hh, mm, ss, tzinfo=KST).timestamp()


class FakeClock:
    """호출 가능한 시계. sleep 은 실제로 자지 않고 시각만 앞당긴다."""

    def __init__(self, t: float):
        self.t = float(t)
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.t

    def sleep(self, sec: float) -> None:
        self.slept.append(sec)
        self.t += sec

    def advance(self, sec: float) -> None:
        self.t += sec

    def set(self, t: float) -> None:
        self.t = float(t)


def orderbook(ticker: str, exchange: str, price: str, at: float) -> dict:
    """usa20101 응답 본문. dt/bid_tm 은 at(뉴욕 시각) 기준 분 단위."""
    local = datetime.fromtimestamp(at, NY)
    return {"return_code": 0, "stk_cd": ticker, "stex_tp": exchange, "cur_prc": price,
            "dt": local.strftime("%Y%m%d"), "bid_tm": local.strftime("%H:%M")}


NOT_FOUND = {"return_code": 1903, "return_msg": "[1903:조회 결과가 없습니다]"}
INVALID_TOKEN = {"return_code": 8005, "return_msg": "Token이 유효하지 않습니다"}


class FakeKiwoomAdapter(BaseAdapter):
    """세션에 mount 하는 전송 대역. api-id 헤더(없으면 'oauth')로 대본을 고른다.

    script[api_id] 는 (status, body) · callable(body_json) -> (status, body) · 그 목록(차례로 소비) 중 하나.
    값이 "TIMEOUT" 이면 requests.Timeout 을 낸다. calls 에 (시각, api_id, 요청 본문)을 남긴다.
    """

    def __init__(self, clock, script: dict | None = None):
        super().__init__()
        self.clock = clock
        self.script = dict(script or {})
        self.calls: list[tuple[float, str, dict]] = []

    def mount(self, session):
        session.mount("https://", self)
        session.mount("http://", self)
        return self

    def _answer(self, api_id, body):
        entry = self.script.get(api_id)
        if isinstance(entry, list):
            entry = entry.pop(0) if len(entry) > 1 else entry[0]
        if entry is None:
            return 500, {"return_code": -1, "return_msg": f"대본 없음: {api_id}"}
        if callable(entry):
            entry = entry(body)
        return entry

    def send(self, request, **kwargs):
        api_id = request.headers.get("api-id") or "oauth"
        body = json.loads(request.body) if request.body else {}
        self.calls.append((self.clock(), api_id, body))
        answer = self._answer(api_id, body)
        if answer == "TIMEOUT":
            raise requests.exceptions.ReadTimeout("fake timeout")
        status, payload = answer
        response = requests.Response()
        response.status_code = status
        response._content = json.dumps(payload).encode("utf-8")
        response.headers = CaseInsensitiveDict({"Content-Type": "application/json"})
        response.encoding = "utf-8"
        response.url = request.url
        response.request = request
        return response

    def close(self):
        pass

    def count(self, api_id: str | None = None) -> int:
        return sum(1 for _, a, _ in self.calls if api_id is None or a == api_id)


# ---------------------------------------------------------------------------
# 엔진 테스트 대역 (Task 11): 종목별 시세 대본 시장 + Engine 조립.
# ---------------------------------------------------------------------------
from decimal import Decimal


class FakeMarket:
    """KiwoomMarketData 대역. 모든 조회는 실제 CallBudget 을 거친다(호출 수·429·피크 시간 검증용).

    prices[ticker] 는 Decimal·None(무효 시세)·callable(now)->Decimal|None. rate_limited 종목은 429.
    calls 에 (시각, 종류, 종목)을 남기고 hook(kind, ticker) 로 호출 중 개입할 수 있다.
    """

    def __init__(self, clock, budget):
        self.clock, self.budget = clock, budget
        self.settings = getattr(budget, "settings", None)   # 장전 관측 검증(검증 토큰·시세 나이)에 쓴다
        self.prices: dict = {}
        self.highs: dict = {}                 # 정규장 시세의 고가 (usa20101 high_pric 대역). 없으면 None
        # 장전 관측 대본. 종목이 없으면 prices 대본을 장전 수신 시각에 평가한다 (Env auto_preopen 의 기본 통과).
        self.preopen_prices: dict = {}
        # 장전 관측 응답 변조 (무효 사례 시험): {종목: {"as_of": ts, "ticker": 응답 종목, "exchange": 응답 거래소,
        #                                              "verified": 검증 토큰 집합}}
        self.preopen_overrides: dict = {}
        self.preopen_rate_limited: set = set()   # 장전 조회만 429 (정규장 rate_limited 와 분리)
        self.exchanges: dict = {}
        self.rate_limited: set = set()
        self.snapshot = None
        self.calls: list = []
        self.hook = None
        self.token_invalid = False

    def set_price(self, ticker, value):
        self.prices[ticker] = value if callable(value) or value is None else Decimal(str(value))

    def set_preopen(self, ticker, value):
        self.preopen_prices[ticker] = value if callable(value) or value is None else Decimal(str(value))

    def set_high(self, ticker, value):
        self.highs[ticker] = value if callable(value) or value is None else Decimal(str(value))

    @staticmethod
    def _eval(spec, t):
        value = spec(t) if callable(spec) else spec
        return None if value is None else Decimal(str(value))

    def _spend(self, kind, ticker, api, n=1, rate_limit=False):
        self.calls.append((self.clock(), kind, ticker))
        if self.hook:
            self.hook(kind, ticker)
        for _ in range(n):
            self.budget.acquire(api)
            self.budget.on_response(api, 429 if rate_limit else 200)

    def quote(self, ticker, exchange):
        from trading.auto_buy_us.market import QuoteEvidence
        requested = self.clock()
        self._spend("quote", ticker, "usa20101", rate_limit=ticker in self.rate_limited)
        received = self.clock()
        spec = self.prices.get(ticker)
        price = spec(received) if callable(spec) else spec
        if price is None:
            return QuoteEvidence(ticker, exchange, requested, received, None, None, "FAKE", False, "no price")
        return QuoteEvidence(ticker, exchange, requested, received, received - received % 60,
                             Decimal(str(price)), "FAKE", True, None,
                             high=self._eval(self.highs.get(ticker), received))

    def preopen_quote(self, ticker, exchange):
        """장전 관측 대역: 대본 응답을 실제 장전 검증(market.preopen_evidence)에 통과시킨다."""
        import dataclasses as _dc

        from trading.auto_buy_us.market import PREOPEN_SOURCE, QuoteEvidence, preopen_evidence
        from trading.auto_stop.quotes import Quote
        requested = self.clock()
        self.calls.append((requested, "preopen", ticker))
        delay = 0.0
        if self.hook:
            self.hook("preopen", ticker)
            delay, self.clock.t = self.clock.t - requested, requested      # hook 이 흘린 시간은 응답 지연이다
        self.budget.acquire("usa20101")
        self.clock.t += delay
        self.budget.on_response("usa20101", 429 if ticker in self.preopen_rate_limited else 200)
        received = self.clock()
        spec = self.preopen_prices[ticker] if ticker in self.preopen_prices else self.prices.get(ticker)
        price = self._eval(spec, received)
        if price is None:
            return QuoteEvidence(ticker, exchange, requested, received, None, None, PREOPEN_SOURCE, False, "no price")
        ov = self.preopen_overrides.get(ticker, {})
        raw = Quote(ov.get("ticker", ticker), ov.get("exchange", exchange), price,
                    ov.get("as_of", received - received % 60), "FAKE")
        settings = self.settings
        if "verified" in ov:
            settings = _dc.replace(settings, verified_contracts=frozenset(ov["verified"]))
        return preopen_evidence(ticker, exchange, requested, received, raw, settings)

    def resolve_exchange(self, ticker):
        self._spend("resolve", ticker, "usa20101", n=3)
        return self.exchanges.get(ticker)

    def account_snapshot(self):
        from trading.auto_buy_us.market import AccountSnapshot
        self._spend("snapshot", None, "ust21110", n=3)
        snap = self.snapshot or AccountSnapshot(0.0, Decimal("100000"), Decimal("50000"), 0, True, None)
        return AccountSnapshot(self.clock(), snap.net_asset_usd, snap.orderable_cash_usd, snap.holdings_count,
                               snap.complete, snap.reason)


def make_engine(store, settings, clock, market, budget, session_factory, *, lock=None, notifier=None,
                reporter=None, executor=None):
    """lock 이 None 이면 그 저널의 새 WorkerLock 을 만든다 (같은 프로세스의 다른 잠금이 쥐고 있으면 BUSY)."""
    from trading.auto_buy_us.engine import Engine
    from trading.auto_buy_us.worker import WorkerLock
    if lock is None:
        lock = WorkerLock(store.path, clock)
    return Engine(store, lambda b, force: market, settings, session_factory=session_factory, budget=budget,
                  lock=lock, clock=clock, executor=executor, notifier=notifier, reporter=reporter)


# ---------------------------------------------------------------------------
# 매수 상태 머신 대역 (작업 7): 주문 id 별 대본 executor. LIVE 대비 경로(부분체결·취소 대기·불명확)를 검증한다.
# ---------------------------------------------------------------------------
from trading.auto_buy_us.executor import CancelResult, Observation, ShadowExecutor  # noqa: E402


class ScriptedExecutor(ShadowExecutor):
    """주문 id 별 대본을 차례로 쓰고 마지막 항목은 반복한다. 대본이 없으면 부모(SHADOW) 동작을 따른다.

    - 체결 보고(`Observation.qty`, `CancelResult.fill_qty`)는 그 주문의 **누적** 체결 수량으로 쓴다.
    - never_fill=True 면 대본 없는 observe 가 늘 WORKING 이다. 종목 집합을 주면 그 종목만 그렇다.
    - calls 에 (종류, 주문 id) 를 남긴다.
    """

    def __init__(self, observe_script: dict | None = None, cancel_script: dict | None = None, *,
                 never_fill=False):
        self.observe_script = {k: list(v) for k, v in (observe_script or {}).items()}
        self.cancel_script = {k: list(v) for k, v in (cancel_script or {}).items()}
        self.never_fill = never_fill
        self.calls: list = []

    @staticmethod
    def _next(script: list):
        return script.pop(0) if len(script) > 1 else script[0]

    def _never(self, order) -> bool:
        nf = self.never_fill
        if isinstance(nf, bool):
            return nf
        return order.get("ticker") in set(nf or ())

    def observe(self, order, q):
        self.calls.append(("observe", order.get("id")))
        script = self.observe_script.get(order.get("id"))
        if script:
            return self._next(script)
        if self._never(order):
            return Observation("WORKING", None, "SCRIPTED:never_fill")
        return super().observe(order, q)

    def cancel(self, order):
        self.calls.append(("cancel", order.get("id")))
        script = self.cancel_script.get(order.get("id"))
        if script:
            return self._next(script)
        return super().cancel(order)
