"""SHADOW/LIVE 공통 판단 (순수 함수): 진입 계획, 개장 확인, 장전 관측 검증, 손절 판정, 7% 추격 상한·재주문 검사."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal
from typing import Literal, Optional

from trading.auto_buy_us import strategy
from trading.auto_buy_us.settings import (CHASE_PCT, LIMIT_PCT, PREMARKET_START, PREOPEN_END, PREOPEN_TOKEN, RISK,
                                         STRATEGIES)
from trading.auto_buy_us.sizing import SleeveState, sector_of, size_order, unit_cost
from trading.auto_stop import quotes
from trading.auto_stop.us_calendar import NEW_YORK, ny_date

ZERO = Decimal("0")


@dataclass(frozen=True)
class EntryPlan:
    strategy: str
    session_day: str
    signal_id: int
    ticker: str
    exchange: Optional[str]
    verdict: str   # PLANNED, INELIGIBLE, HELD, RANK_CUT, SIZE_ZERO, EXCHANGE_UNRESOLVED
    reasons: list
    qty: int
    decision_price: Decimal
    limit_price: Optional[Decimal]
    stop_price: Decimal
    planned_risk: float
    reserved_cash: float
    entry_heat: float


def _dec(v) -> Decimal:
    """유한 Decimal 로 변환. 없거나 비정상이면 0."""
    try:
        d = Decimal(str(v))
    except Exception:
        return ZERO
    return d if d.is_finite() else ZERO


def _plan(sig, strat, day, exch, verdict, reasons, state, qty=0, lim=None, risk=0.0, reserved=0.0, heat=None):
    return EntryPlan(strategy=strat, session_day=day, signal_id=sig["id"], ticker=sig["ticker"], exchange=exch,
                     verdict=verdict, reasons=list(reasons), qty=qty, decision_price=_dec(sig.get("price")),
                     limit_price=lim, stop_price=_dec(sig.get("stop_loss")), planned_risk=risk,
                     reserved_cash=reserved, entry_heat=state.entry_heat_usd if heat is None else heat)


def plan_entries(signals: list, strategy_name: str, state: SleeveState, held: set,
                 exchanges: dict, session_day: str) -> list:
    """신호마다 계획 행 1개. 반환 순서: 순위 정렬된 적격 신호(PLANNED/SIZE_ZERO/RANK_CUT) 뒤에
    나머지(INELIGIBLE/HELD/EXCHANGE_UNRESOLVED)를 입력 순서대로. PLANNED 마다 state 를 제자리 갱신한다."""
    cfg = STRATEGIES[strategy_name]
    topn = cfg["topn"]
    by_id: dict = {}
    candidates: list = []
    for sig in signals:
        ok, reasons = strategy.evaluate(sig)[cfg["pool"]]
        exch = exchanges.get(sig["ticker"])
        if not ok:
            by_id[sig["id"]] = _plan(sig, strategy_name, session_day, exch, "INELIGIBLE", reasons, state)
        elif sig["ticker"] in held:
            by_id[sig["id"]] = _plan(sig, strategy_name, session_day, exch, "HELD", ["HELD"], state)
        elif exch is None:
            by_id[sig["id"]] = _plan(sig, strategy_name, session_day, exch, "EXCHANGE_UNRESOLVED",
                                     ["EXCHANGE_UNRESOLVED"], state)
        else:
            candidates.append(sig)

    out: list = []
    for rank, sig in enumerate(strategy.ordered(candidates), start=1):
        exch = exchanges[sig["ticker"]]
        if topn is not None and rank > topn:
            out.append(_plan(sig, strategy_name, session_day, exch, "RANK_CUT", ["RANK_CUT"], state))
            continue
        price, stop = Decimal(str(sig["price"])), Decimal(str(sig["stop_loss"]))
        qty, reason, info = size_order(state, price, stop, sig.get("sector_name"))
        if reason is not None:
            out.append(_plan(sig, strategy_name, session_day, exch, "SIZE_ZERO", [reason], state,
                             lim=info.get("limit_price")))
            continue
        state.reserved_cash += info["reserved_cash"]
        state.entry_heat_usd += info["planned_risk"]
        sec = sector_of(sig.get("sector_name"))
        state.sector_values[sec] = state.sector_values.get(sec, 0.0) + info["reserved_cash"]
        out.append(_plan(sig, strategy_name, session_day, exch, "PLANNED", [], state, qty=qty,
                         lim=info["limit_price"], risk=info["planned_risk"], reserved=info["reserved_cash"]))
    out_ids = {p.signal_id for p in out}
    rest = [by_id[s["id"]] for s in signals if s["id"] in by_id and s["id"] not in out_ids]
    return out + rest


@dataclass(frozen=True)
class OpenVerdict:
    ok: bool
    reason: Optional[str] = None


def open_check(stop: Decimal, price: Decimal) -> OpenVerdict:
    if price <= stop:
        return OpenVerdict(False, "OPEN_BELOW_STOP")
    if (price - stop) / price * 100 < Decimal(str(RISK["MIN_R_PCT"])):
        return OpenVerdict(False, "OPEN_R_TOO_SMALL")
    return OpenVerdict(True, None)


def preopen_reason(price, as_of: Optional[float], received_at: float, session_open_ts: float, session_day: date,
                   verified: frozenset, settings) -> Optional[str]:
    """장전 프리마켓 관측(rev4 1.3)으로 쓸 수 없으면 사유 코드, 쓸 수 있으면 None.

    정규장 검증(S01 `validate` 의 pre_open 거부)·마감 가드는 적용하지 않는다. 판정 순서:
    토큰 → 수신 기한 → 가격 → 시세 시각 유무 → 당일 → 04:00 ET 이상 → 개장 전 → 시세 나이(수신 시각 기준) → 미래 시각.
    수신 기한: 응답을 장전 창 끝 min(09:29:30 ET, 개장) 이후에 받았으면 시세 시각과 관계없이 late_response.
    시세 시각(dt+bid_tm)은 ET 로 해석된 값이다 (rev4 10장 3).
    """
    if PREOPEN_TOKEN not in verified:
        return "PREOPEN_UNVERIFIED_CONTRACT"
    if received_at >= min(datetime.combine(session_day, PREOPEN_END, tzinfo=NEW_YORK).timestamp(), session_open_ts):
        return "late_response"
    if not isinstance(price, Decimal) or not price.is_finite() or price <= 0:
        return "price_invalid"
    if as_of is None:
        return "no_quote_time"
    if ny_date(as_of) != session_day:
        return "not_today"
    if as_of < datetime.combine(session_day, PREMARKET_START, tzinfo=NEW_YORK).timestamp():
        return "before_premarket"
    if as_of >= session_open_ts:
        return "not_preopen"
    age = received_at - as_of
    if age > settings.quote_max_age_sec:
        return "stale"
    if age < -60:                      # 분 단위 시각이라 1분까지는 허용 (S01 validate 와 같은 여유)
        return "future_time"
    return None


@dataclass(frozen=True)
class StopVerdict:
    action: Literal["NONE", "TRIGGER", "CONFIRM", "REVIEW"]
    reason: Optional[str] = None
    ref: Optional[Decimal] = None


def stop_check(stop: Decimal, price: Decimal, prev_price: Optional[Decimal], settings) -> StopVerdict:
    if price > stop:
        return StopVerdict("NONE")
    if quotes.is_jump(prev_price, price, settings):
        return StopVerdict("CONFIRM", "QUOTE_JUMP")
    return StopVerdict("TRIGGER", ref=price)


def confirm_stop(first: Decimal, second: Decimal, stop: Decimal, settings) -> StopVerdict:
    if not quotes.consistent(first, second, settings):
        return StopVerdict("REVIEW", "QUOTE_JUMP_UNCONFIRMED")
    return StopVerdict("TRIGGER", ref=second) if second <= stop else StopVerdict("NONE")


# ── 7% 추격 상한과 재주문 검사 (설계 8.2) ────────────────────────────────────
CENT = Decimal("0.01")


def _floor_cent(x: Decimal) -> Decimal:
    return x.quantize(CENT, ROUND_FLOOR)


def _ceil_cent(x: Decimal) -> Decimal:
    return x.quantize(CENT, ROUND_CEILING)


def _cents(x: Decimal) -> Decimal:
    return x.quantize(CENT, ROUND_HALF_UP)


def _uc(price: Decimal) -> Decimal:
    return Decimal(repr(unit_cost(price)))


def chase_cap(S: Decimal) -> Decimal:
    """S×1.07 보다 작은 가장 큰 센트 가격."""
    return _ceil_cent(S * (1 + CHASE_PCT)) - CENT


def chase_hit(S: Decimal, P: Decimal) -> bool:
    return P >= S * (1 + CHASE_PCT)


def reprice_limit(S: Decimal, P: Decimal) -> Decimal:
    return min(_floor_cent(P * (1 + LIMIT_PCT)), chase_cap(S))


def end_condition(S: Decimal, K: Decimal, P: Decimal) -> Optional[str]:
    if P <= K:
        return "STOP_REACHED"
    if chase_hit(S, P):
        return "CHASE_7PCT"
    return None


@dataclass(frozen=True)
class Reprice:
    ok: bool
    qty: int = 0
    limit: Optional[Decimal] = None
    reason: Optional[str] = None


@dataclass(frozen=True)
class RepriceRoom:
    """이 주문의 예약을 뺀 상태의 남은 여유 (C11). 원장이 계산하고 판단 함수는 받기만 한다."""
    cash: Decimal
    position_value: Decimal
    sector_value: Decimal
    heat_risk: Decimal


def _floor_div(a: Decimal, b: Decimal) -> int:
    return max(0, int((a / b).to_integral_value(ROUND_FLOOR)))


def reprice_check(*, S: Decimal, K: Decimal, P: Decimal, target_qty: int, filled_qty: int,
                  filled_risk: Decimal, planned_risk: Decimal, room: RepriceRoom) -> Reprice:
    remaining = target_qty - filled_qty
    if remaining <= 0:
        raise ValueError("남은 목표 수량이 없습니다")
    end = end_condition(S, K, P)
    if end is not None:
        return Reprice(False, reason=end)
    L = reprice_limit(S, P)
    r_pct = (L - K) / L * 100
    if r_pct < Decimal(str(RISK["MIN_R_PCT"])) or r_pct > Decimal(str(RISK["MAX_R_PCT"])):
        return Reprice(False, reason="RISK_LIMIT")
    per_share_risk = L - K
    uc = _uc(L)
    qty = min(remaining,
              _floor_div(planned_risk - filled_risk, per_share_risk),
              _floor_div(room.position_value, uc),
              _floor_div(room.sector_value, uc),
              _floor_div(room.heat_risk, per_share_risk))
    if qty <= 0:
        return Reprice(False, reason="RISK_LIMIT")
    cash = room.cash
    q = qty
    if _cents(q * uc) > cash:
        q = min(qty, _floor_div(cash, uc))
        while q < qty and _cents((q + 1) * uc) <= cash:
            q += 1
        while q > 0 and _cents(q * uc) > cash:
            q -= 1
    if q <= 0:
        return Reprice(False, reason="INSUFFICIENT_CASH")
    return Reprice(True, q, L, None)
