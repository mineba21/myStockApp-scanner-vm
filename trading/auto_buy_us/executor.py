"""Executor: SHADOW 는 브로커 호출 없이 CUR_V1 으로 가상 체결. LIVE 는 구성 자체를 거부한다."""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from trading.auto_buy_us.fill_model import buy_fill
from trading.auto_buy_us.market import QuoteEvidence


@dataclass(frozen=True)
class SubmitResult:
    status: Literal["ACCEPTED", "REJECTED", "UNKNOWN"]
    ref: str | None = None
    reason: str | None = None


@dataclass(frozen=True)
class Observation:
    """observe 결과. qty 는 그 주문의 **누적** 체결 수량이다 (이번 보고분이 아니다)."""
    state: Literal["WORKING", "PARTIAL", "FILLED"]
    price: Decimal | None
    basis: str
    qty: int = 0


@dataclass(frozen=True)
class CancelResult:
    """cancel 결과. fill_qty 는 그 주문의 **누적** 체결 수량이다 (취소 전 체결 보고)."""
    status: Literal["CANCELLED", "PENDING", "UNKNOWN"]
    fill_qty: int = 0
    fill_price: Decimal | None = None


class ShadowExecutor:
    kind = "SHADOW"

    def submit(self, order: dict) -> SubmitResult:
        return SubmitResult("ACCEPTED", "V" + uuid.uuid4().hex[:12], None)

    def observe(self, order: dict, q: QuoteEvidence | None) -> Observation:
        """BUY 주문만 관찰한다. 가상 매도 주문은 없다 (손절은 원장 stop_exit 가 즉시 청산)."""
        if order.get("side") != "BUY":
            raise ValueError(f"SHADOW executor 는 BUY 주문만 관찰합니다: side={order.get('side')!r}")
        price = buy_fill(order, q) if q is not None else None
        if price is None:
            return Observation("WORKING", None, "CUR_V1:no_fill")
        # 체결 보고는 그 주문의 누적 체결 수량이다 (CUR_V1 은 전량 체결만 만든다). 엔진이 원장 누적과의 차이만 반영한다.
        return Observation("FILLED", price, "CUR_V1:price<=limit", order.get("qty", 0))

    def cancel(self, order: dict) -> CancelResult:
        return CancelResult("CANCELLED")


class LiveExecutor:
    kind = "LIVE"

    def __init__(self, *args, **kwargs):
        raise NotImplementedError("LIVE Executor 미구현 — 별도 승인 필요")
