"""CUR_V1 가상 체결 모델 (SHADOW). 현재가(cur_prc)만 사용하며 체결가 = 지정가."""
from __future__ import annotations

from decimal import Decimal

from trading.auto_buy_us.market import QuoteEvidence


def _limit(order: dict) -> Decimal:
    return Decimal(str(order["limit_price"]))


def _floor_minute(t: float) -> float:
    return t - (t % 60)


def buy_fill(order: dict, q: QuoteEvidence) -> Decimal | None:
    """생성 시각의 다음 분 이후 수신된 유효 시세가 지정가 이하이면 지정가로 체결."""
    limit = _limit(order)
    created = order["created_at"]
    if (q.valid and q.as_of is not None and q.price is not None
            and q.as_of >= _floor_minute(created) + 60
            and q.received_at > created
            and q.price <= limit):
        return limit
    return None


def sell_fill(order: dict, q: QuoteEvidence) -> Decimal | None:
    """생성 근거 시세보다 새 as_of 의 유효 시세가 지정가 이상이면 지정가로 체결."""
    base = order.get("created_quote_as_of")
    limit = _limit(order)
    if (q.valid and base is not None and q.as_of is not None and q.price is not None
            and q.as_of > base and q.price >= limit):
        return limit
    return None


def has_gap(valid_received_at: list[float], start: float, end: float, gap_max_sec: int) -> bool:
    """[start, end] 안의 유효 수신 시각 사이(양끝 포함)에 gap_max_sec 초과 공백이 있으면 True."""
    if start >= end:
        return False
    pts = [start] + sorted(t for t in valid_received_at if start <= t <= end) + [end]
    return any(b - a > gap_max_sec for a, b in zip(pts, pts[1:]))
