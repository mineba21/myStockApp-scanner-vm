"""account1 키움 조회 전용 어댑터 (SHADOW). 시세·거래소 확정·계좌 스냅샷만, 주문 경로 없음.

S01 LiveStopSellBroker(allow_orders=False)를 조회 대역으로 재사용하되, 자기 전용
KiwoomReadOnlyClient + ThrottledSession 을 만들어 넘긴다 (S01 세션·429 계수를 건드리지 않는다).
체결 모델 CUR_V1 이므로 현재가(cur_prc)만 쓰고 1호가(bid)는 쓰지 않는다.
S01 Quote 에는 고가가 없어서, 자동매수 전용 `_OrderbookClient` 가 usa20101 응답 요약을 기억하고 `high_pric` 를 읽는다
(검증 토큰 USA20101_HIGH_SCOPE 가 있을 때만 엔진이 판정에 쓴다). 장전 관측(`preopen_quote`)은 정규장 검증 대신
`decision.preopen_reason` 을 적용한다 (rev4 1.3).
"""
from __future__ import annotations

import dataclasses
import time
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

import requests

from trading.auto_buy_us.decision import preopen_reason
from trading.auto_buy_us.limiter import BudgetExhausted, CallBudget, RateLimited, S01Yield, ThrottledSession
from trading.auto_buy_us.s01_guard import s01_watching
from trading.auto_buy_us.settings import ACCOUNT_PROFILE, PREOPEN_TOKEN
from trading.auto_stop.brokers import (US_EXCHANGES, BalanceUnavailable, LiveStopSellBroker, QuoteUnavailable,
                                       _parse_orderbook)
from trading.auto_stop.quotes import validate
from trading.auto_stop.us_calendar import market_clock
from trading import kiwoom_call_gate
from trading.kiwoom_readonly import KiwoomConfig, KiwoomError, KiwoomReadOnlyClient

QUOTE_SOURCE = "KIWOOM_USA20101"
PREOPEN_SOURCE = "PREOPEN"            # 장전 관측 (abu_quotes.source). 엔진이 이 값으로 장전 판정을 다시 계산한다
PREOPEN_SENT_SOURCE = "PREOPEN_SENT"          # 장전 조회 시도 표지 (HTTP 전에 남긴다, valid=0)
PREOPEN_NOT_SENT_SOURCE = "PREOPEN_NOT_SENT"  # 표지를 남겼지만 보내지 않은 것이 확실함 (표지 무효화, valid=0)
TOKEN_REASON = "auto_buy_us_tick"     # 토큰 발급 기록(S01 저널 auth_token_events 에도 쌓임)에서 SHADOW 발급을 구분
SHADOW_HTTP_TIMEOUT_SEC = 5.0         # 연결·읽기 단위 상한. 응답 전체의 종료 시간이 아니다 (S01 은 SHADOW 응답을 기다리지 않는다)
# 정규장 S01 감시가 시작되기 이만큼 전부터 발급하지 않는다. 그래도 응답이 개장을 넘겨 오면 버린다 (응답 시간에는 상한이 없다)
TOKEN_OPEN_GUARD_SEC = 60.0
# SHADOW 조회가 마지막으로 쓴 토큰 발급 세대 (프로세스 메모리, web.kiwoom_holdings 세대와 같은 범위).
_LAST_TOKEN_GEN: int | None = None
_READ_ERRORS = (KiwoomError, requests.RequestException)


@dataclass(frozen=True)
class QuoteEvidence:
    ticker: str
    exchange: str
    requested_at: float
    received_at: float
    as_of: float | None           # 증권사 시각 (usa20101 dt+bid_tm, 분 단위)
    price: Decimal | None         # 현재가 (센트)
    source: str
    valid: bool
    invalid_reason: str | None
    high: Decimal | None = None   # usa20101 high_pric (양수만). 저널에는 남기지 않는다. 쓰는 조건은 엔진이 정한다


@dataclass(frozen=True)
class AccountSnapshot:
    at: float
    net_asset_usd: Decimal | None        # ust21110 USD fc_entra + ust21120 USD evlt_amt
    orderable_cash_usd: Decimal | None   # ust21110 USD fc_ord_alowa
    holdings_count: int | None
    complete: bool
    reason: str | None


AFTER_CLOSE = "AFTER_CLOSE"


class AuthFailed(Exception):
    """인증 실패 확인 (최신 main 분류 계약: 업무 응답 8005·HTTP 401, 토큰 발급 실패). 그 tick 조회를 멈춘다."""


def auth_failure(exc: BaseException) -> bool:
    """S01 auth_recovery.token_invalid(8005·401, 감싼 예외까지)와 토큰 발급 실패(token_issue) 표시로만 판단한다.
    403·1903·5xx·시세 내용 오류는 인증 오류가 아니다. S01 코드는 import 만 한다."""
    from trading.auto_stop.auth_recovery import token_invalid
    seen, e = set(), exc
    while e is not None and id(e) not in seen:
        seen.add(id(e))
        if getattr(e, "token_issue", False) and not getattr(e, "not_sent", False):
            return True
        e = e.__cause__ or e.__context__
    return token_invalid(exc) is not None


class ReadBlocked(RuntimeError):
    """account1 조회 스위치가 꺼져 있음 (운영 설정 상태이지 원장 오류가 아니다)."""


def close_guard(q: "QuoteEvidence", session) -> "QuoteEvidence":
    """정규장 마감 시각 이후의 시세(as_of 또는 수신 시각 ≥ close_ts)는 근거로 쓰지 않는다 (invalid AFTER_CLOSE)."""
    if not q.valid or session is None:
        return q
    if (q.as_of is not None and q.as_of >= session.close_ts) or q.received_at >= session.close_ts:
        return dataclasses.replace(q, valid=False, invalid_reason=AFTER_CLOSE)
    return q


def preopen_evidence(ticker: str, exchange: str, requested: float, received: float, q, settings,
                     high: Decimal | None = None) -> QuoteEvidence:
    """S01 Quote 1건을 장전 관측 근거로 바꾼다 (source=PREOPEN). 토큰 → 종목·거래소 일치 → decision.preopen_reason."""
    clk = market_clock(received, settings)
    session = clk.session
    price = q.price if isinstance(q.price, Decimal) else None
    verified = getattr(settings, "verified_contracts", frozenset())
    if PREOPEN_TOKEN not in verified:
        reason = "PREOPEN_UNVERIFIED_CONTRACT"
    elif str(q.ticker or "").strip().upper() != ticker:
        reason = "symbol_mismatch"
    elif str(q.exchange or "").strip().upper() != exchange:
        reason = "exchange_mismatch"
    elif session is None:
        reason = "not_trading_day"
    else:
        reason = preopen_reason(price, q.as_of, received, session.open_ts, session.day, verified, settings)
    return QuoteEvidence(ticker, exchange, requested, received, q.as_of, price, PREOPEN_SOURCE,
                         reason is None, reason, high)


def _high(summary: dict | None) -> Decimal | None:
    """usa20101 high_pric → 양수 Decimal (센트). 부호(+/-)는 등락 표시라 cur_prc 처럼 절댓값. 없거나 0·해석 불가면 None."""
    value = _amount((summary or {}).get("high_pric"), absolute=True)
    if value is None or value <= 0:
        return None
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


class _OrderbookClient(KiwoomReadOnlyClient):
    """usa20101 응답 요약(summary)을 (종목, 거래소)별로 기억한다. S01 은 Quote 로 바꾸며 고가를 버리기 때문이다."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.last_orderbook: dict[tuple[str, str], dict] = {}

    def get_overseas_orderbook(self, token: str, *, exchange: str, ticker: str):
        report = super().get_overseas_orderbook(token, exchange=exchange, ticker=ticker)
        self.last_orderbook[(ticker.strip().upper(), exchange.strip().upper())] = dict(report.get("summary") or {})
        return report


class ShadowReader(LiveStopSellBroker):
    """S01 조회 대역. `_quote_once` 만 바꾼다: S01 은 받은 응답을 G7 증거 파일에 기록하므로(capture_quote), 그대로 쓰면
    SHADOW 시세가 S01 LIVE 검증 증거에 섞이고 파일 상한(줄 수)을 함께 소모한다. 429 재시도도 하지 않는다(예산 예외로 정지)."""

    def _quote_once(self, ticker, exchange, diag):
        diag["attempts"] += 1
        try:
            raw = self.client.get_overseas_orderbook(self.token, exchange=exchange, ticker=ticker)["quote"]
        except Exception as exc:
            raise QuoteUnavailable(f"{ticker}: 시세 조회 실패", info=self._diag_info(diag)) from exc
        try:
            return _parse_orderbook(raw, ticker, exchange)
        except QuoteUnavailable as exc:
            exc.info = {**self._diag_info(diag), **exc.info}
            exc.responded = True          # 증권사가 응답했다 (인증은 통과, 시세 내용 문제)
            raise


def _budget_cause(exc: BaseException) -> BaseException | None:
    """원인 사슬의 SHADOW 호출 예산 예외. 최신 S01 quote 는 모든 예외를 QuoteUnavailable 로 감싸므로 꺼내 다시 올린다."""
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, (RateLimited, BudgetExhausted)):
            return exc
        exc = exc.__cause__ or exc.__context__
    return None


def _chain_text(exc: BaseException) -> str:
    """예외와 원인 사슬의 메시지 (S01 은 KiwoomError 를 QuoteUnavailable 로 감싸 원문을 잃는다)."""
    parts, seen = [], set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        text = str(exc)
        if text and text not in parts:
            parts.append(text)
        exc = exc.__cause__ or exc.__context__
    return " ← ".join(parts) or "알 수 없는 조회 오류"


def _usd_item(report: dict) -> dict:
    """통화 목록에서 USD 행 (web.kiwoom_holdings._currency_item 과 같은 crnc_code 비교)."""
    return next((item for item in report.get("items", [])
                 if str(item.get("crnc_code") or "").strip().upper() == "USD"), {})


def _amount(value, *, absolute: bool = False) -> Decimal | None:
    """금액 해석. 없거나 해석할 수 없으면 None (0 으로 대체하지 않는다)."""
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip().replace(",", "")
    if not text:
        return None
    try:
        result = Decimal(text)
    except InvalidOperation:
        return None
    if not result.is_finite():
        return None
    return abs(result) if absolute else result


class KiwoomMarketData:
    """조회 전용. RateLimited·BudgetExhausted 는 호출자(엔진 tick)까지 그대로 올라간다."""

    def __init__(self, reader, budget: CallBudget, settings, clock=time.time):
        self.reader, self.budget, self.settings, self.clock = reader, budget, settings, clock
        self.token_invalid = False
        self.token_gen = getattr(reader, "token_gen", None)

    def _note(self, exc: BaseException) -> str:
        """오류 원문. 예산 예외는 다시 올리고, 인증 실패면 token_invalid 를 세우고 AuthFailed 를 올린다."""
        budget_exc = _budget_cause(exc)
        if budget_exc is not None:
            raise budget_exc from None          # tick 즉시 정지 (invalid 근거로 남기지 않는다)
        text = _chain_text(exc)
        if auth_failure(exc):
            self.token_invalid = True
            raise AuthFailed(text) from exc
        return text

    def _orderbooks(self) -> dict:
        return getattr(getattr(self.reader, "client", None), "last_orderbook", None)

    def _read(self, ticker: str, exchange: str):
        """reader.quote 와 그 응답의 고가. 직전 응답의 고가가 섞이지 않게 조회 전에 기억을 지운다."""
        books = self._orderbooks()
        if isinstance(books, dict):
            books.pop((ticker, exchange), None)
        q = self.reader.quote(ticker, exchange)
        return q, (_high(books.get((ticker, exchange))) if isinstance(books, dict) else None)

    def quote(self, ticker: str, exchange: str) -> QuoteEvidence:
        ticker, exchange = ticker.strip().upper(), exchange.strip().upper()
        requested = self.clock()
        try:
            q, high = self._read(ticker, exchange)
        except (QuoteUnavailable, *_READ_ERRORS) as exc:
            return QuoteEvidence(ticker, exchange, requested, self.clock(), None, None,
                                 QUOTE_SOURCE, False, self._note(exc))
        received = self.clock()
        clk = market_clock(received, self.settings)
        reason = validate(q, received, clk, self.settings)
        return close_guard(QuoteEvidence(ticker, exchange, requested, received, q.as_of, q.price,
                                         q.source, reason is None, reason, high), clk.session)

    def preopen_quote(self, ticker: str, exchange: str) -> QuoteEvidence:
        """장전 관측 1건 (rev4 1.3). 정규장 validate·close_guard 대신 decision.preopen_reason 을 적용한다.

        RateLimited·BudgetExhausted 는 보내지 않은 것이라 그대로 올린다 (엔진이 창 안 다음 tick 에 다시 시도).
        보낸 뒤의 조회 오류는 무효 관측(source=PREOPEN, valid=False)으로 돌려준다. 인증 실패는 AuthFailed.
        """
        ticker, exchange = ticker.strip().upper(), exchange.strip().upper()
        requested = self.clock()
        try:
            q, high = self._read(ticker, exchange)
        except (QuoteUnavailable, *_READ_ERRORS) as exc:
            return QuoteEvidence(ticker, exchange, requested, self.clock(), None, None,
                                 PREOPEN_SOURCE, False, self._note(exc))
        return preopen_evidence(ticker, exchange, requested, self.clock(), q, self.settings, high)

    def resolve_exchange(self, ticker: str) -> str | None:
        """세 거래소 중 정확히 하나만 응답하면 그 거래소. 모호·미확인·일시 오류는 None.

        S01 probe_exchange 는 실패 원인을 버리므로(인증 오류 8005 를 '미확정'으로 숨김) 같은 규칙을 시세 조회
        (reader.quote, 원인 사슬 보존)로 직접 판단한다: 1903(조회 없음)·응답 종목 불일치는 '그 거래소 아님',
        그 밖의 오류는 미확정, 인증 실패는 AuthFailed.
        """
        ticker = ticker.strip().upper()
        found, failed = [], False
        for exchange in US_EXCHANGES:
            try:
                self.reader.quote(ticker, exchange)
            except (QuoteUnavailable, *_READ_ERRORS) as exc:
                text = self._note(exc)
                if "[1903:" in text or getattr(exc, "responded", False):
                    continue
                failed = True
                continue
            found.append(exchange)
        return found[0] if not failed and len(found) == 1 else None

    def account_snapshot(self) -> AccountSnapshot:
        client, token = self.reader.client, self.reader.token
        try:
            deposit = client.get_overseas_deposit(token)
            currency = client.get_overseas_currency_valuation(token)
        except _READ_ERRORS as exc:
            return AccountSnapshot(self.clock(), None, None, None, False, self._note(exc))
        cash_row, asset_row = _usd_item(deposit), _usd_item(currency)
        cash = _amount(cash_row.get("fc_entra"))
        evaluation = _amount(asset_row.get("evlt_amt"), absolute=True)
        orderable = _amount(cash_row.get("fc_ord_alowa"))
        reasons = []
        if cash is None:
            reasons.append("ust21110 USD 예수금(fc_entra)이 없습니다.")
        if evaluation is None:
            reasons.append("ust21120 USD 평가금액(evlt_amt)이 없습니다.")
        net = cash + evaluation if cash is not None and evaluation is not None else None
        # complete 는 순자산 필드만 본다. 주문가능금액·보유 종목 수는 참고값이라 사유에만 남긴다.
        if orderable is None:
            reasons.append("ust21110 USD 주문가능금액(fc_ord_alowa)이 없습니다.")
        try:
            holdings_count = len(self.reader.holdings())
        except (BalanceUnavailable, requests.RequestException) as exc:
            holdings_count = None
            reasons.append(self._note(exc))
        return AccountSnapshot(self.clock(), net, orderable, holdings_count,
                               net is not None, " / ".join(reasons) or None)


def _shared_token(kh, config, stale: int | None):
    """정규장 S01 감시 중: 공용 캐시의 토큰만 쓴다. 쓸 토큰이 없으면 얼마나 오래됐든 발급하지 않고 S01Yield (발급은 S01·화면 몫)."""
    hit = kh.peek_entry(ACCOUNT_PROFILE, config)
    if hit is not None and hit.gen != stale:
        return hit
    raise S01Yield("oauth: 정규장 S01 감시 중이라 토큰을 발급하지 않고 공용 캐시가 갱신되기를 기다립니다.")


def gate_blockers() -> dict[str, str]:
    """공통 승인기가 SHADOW 를 막고 있어 운영자 조치가 필요한 사유."""
    return kiwoom_call_gate.shadow_blockers(KiwoomConfig.from_profile(ACCOUNT_PROFILE))


def gate_status() -> dict:
    """모니터용 승인기 상태 (키움 호출 없음)."""
    gate = kiwoom_call_gate.gate_for(KiwoomConfig.from_profile(ACCOUNT_PROFILE))
    blockers = gate_blockers()
    status = gate.status() if gate is not None and "unreadable" not in blockers else {}
    return {"blockers": blockers, **status}


def build_market_data(settings, budget: CallBudget, *, force_token: bool = False) -> KiwoomMarketData:
    """tick 마다 새 조회 어댑터를 만든다. 전용 세션이라 S01 의 세션 객체와 공유하지 않는다."""
    from trading.auto_stop.settings import read_access_block_reason
    reason = read_access_block_reason()
    if reason:
        raise ReadBlocked(reason)
    from web import kiwoom_holdings      # 무거운 web 모듈은 실제 조립 시에만
    global _LAST_TOKEN_GEN
    config = KiwoomConfig.from_profile(ACCOUNT_PROFILE)
    config = dataclasses.replace(config, timeout_seconds=min(config.timeout_seconds, SHADOW_HTTP_TIMEOUT_SEC))
    budget.gate = kiwoom_call_gate.shadow_gate(config)
    client = _OrderbookClient(config, session=ThrottledSession(budget))
    # 강제 재발급은 SHADOW 가 실제로 쓴 토큰 세대를 stale_gen 으로 넘긴다: S01 등 다른 경로가 이미 새 세대를 발급했으면
    # 발급하지 않고 그 토큰을 쓴다. 이 프로세스에서 쓴 세대를 모르면(재시작 직후) 캐시 토큰은 무효 관측 이후에
    # 발급된 것이므로 강제하지 않는다. detached: 발급 응답을 기다리는 동안 S01 도 쓰는 발급 잠금을 쥐지 않는다.
    # 정규장에 S01 이 감시 중이면 발급(일반·강제)은 S01 몫이다: `_shared_token` 참고.
    stale = _LAST_TOKEN_GEN if force_token else None
    now = budget.clock()
    if s01_watching(now) or s01_watching(now + TOKEN_OPEN_GUARD_SEC):
        entry = _shared_token(kiwoom_holdings, config, stale)
    else:
        try:
            entry = kiwoom_holdings.get_token_entry(ACCOUNT_PROFILE, config, client, force=stale is not None,
                                                    reason=TOKEN_REASON, stale_gen=stale, detached=True,
                                                    accept=lambda: not s01_watching(budget.clock()))
        except kiwoom_holdings.TokenIssueSkipped as exc:
            raise S01Yield(f"oauth: {exc}") from exc
    _LAST_TOKEN_GEN = entry.gen
    reader = ShadowReader(config, client=client, token=entry.token, token_gen=entry.gen, allow_orders=False)
    return KiwoomMarketData(reader, budget, settings, clock=budget.clock)
