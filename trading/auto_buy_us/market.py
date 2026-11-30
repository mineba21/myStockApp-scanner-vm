"""account1 키움 조회 전용 어댑터 (SHADOW). 시세·거래소 확정·계좌 스냅샷만, 주문 경로 없음.

S01 LiveStopSellBroker(allow_orders=False)를 조회 대역으로 재사용하되, 자기 전용
KiwoomReadOnlyClient + ThrottledSession 을 만들어 넘긴다 (S01 세션·429 계수를 건드리지 않는다).
체결 모델 CUR_V1 이므로 현재가(cur_prc)만 쓰고 1호가(bid)는 쓰지 않는다.
"""
from __future__ import annotations

import dataclasses
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

import requests

from trading.auto_buy_us.limiter import BudgetExhausted, CallBudget, RateLimited, ThrottledSession
from trading.auto_buy_us.settings import ACCOUNT_PROFILE
from trading.auto_buy_us.store import LeaseLost
from trading.auto_stop.brokers import US_EXCHANGES, BalanceUnavailable, LiveStopSellBroker
from trading.auto_stop.quotes import QuoteUnavailable, validate
from trading.auto_stop.us_calendar import market_clock
from trading.kiwoom_readonly import KiwoomConfig, KiwoomError, KiwoomReadOnlyClient

QUOTE_SOURCE = "KIWOOM_USA20101"
TOKEN_REASON = "auto_buy_us_tick"     # 토큰 발급 기록(S01 저널 auth_token_events 에도 쌓임)에서 SHADOW 발급을 구분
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


def _budget_cause(exc: BaseException) -> BaseException | None:
    """원인 사슬의 SHADOW 호출 예산 예외. 최신 S01 quote 는 모든 예외를 QuoteUnavailable 로 감싸므로 꺼내 다시 올린다."""
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, (RateLimited, BudgetExhausted, LeaseLost)):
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

    def quote(self, ticker: str, exchange: str) -> QuoteEvidence:
        ticker, exchange = ticker.strip().upper(), exchange.strip().upper()
        requested = self.clock()
        try:
            q = self.reader.quote(ticker, exchange)
        except (QuoteUnavailable, *_READ_ERRORS) as exc:
            return QuoteEvidence(ticker, exchange, requested, self.clock(), None, None,
                                 QUOTE_SOURCE, False, self._note(exc))
        received = self.clock()
        clk = market_clock(received, self.settings)
        reason = validate(q, received, clk, self.settings)
        return close_guard(QuoteEvidence(ticker, exchange, requested, received, q.as_of, q.price,
                                         q.source, reason is None, reason), clk.session)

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


def build_market_data(settings, budget: CallBudget, *, force_token: bool = False) -> KiwoomMarketData:
    """tick 마다 새 조회 어댑터를 만든다. 전용 세션이라 S01 의 세션 객체와 공유하지 않는다."""
    from trading.auto_stop.settings import read_access_block_reason
    reason = read_access_block_reason()
    if reason:
        raise ReadBlocked(reason)
    from web import kiwoom_holdings      # 무거운 web 모듈은 실제 조립 시에만
    global _LAST_TOKEN_GEN
    config = KiwoomConfig.from_profile(ACCOUNT_PROFILE)
    client = KiwoomReadOnlyClient(config, session=ThrottledSession(budget))
    # 강제 재발급은 SHADOW 가 실제로 쓴 토큰 세대를 stale_gen 으로 넘긴다: S01 등 다른 경로가 이미 새 세대를 발급했으면
    # 발급하지 않고 그 토큰을 쓴다. 이 프로세스에서 쓴 세대를 모르면(재시작 직후) 캐시 토큰은 무효 관측 이후에
    # 발급된 것이므로 강제하지 않는다. S01 의 발급 cooldown(gate)·조회 예산(lock_timeout)은 S01 전용이라 넘기지 않는다.
    stale = _LAST_TOKEN_GEN if force_token else None
    entry = kiwoom_holdings.get_token_entry(ACCOUNT_PROFILE, config, client, force=stale is not None,
                                            reason=TOKEN_REASON, stale_gen=stale)
    _LAST_TOKEN_GEN = entry.gen
    reader = LiveStopSellBroker(config, client=client, token=entry.token, token_gen=entry.gen, allow_orders=False)
    return KiwoomMarketData(reader, budget, settings, clock=budget.clock)
