"""운영 재생: 트리거 → 부분체결 → 취소 → 잔여 재주문 (Codex 독립 재생 시나리오를 저장소 회귀 테스트로 고정).

고정 시계·가짜 브로커·임시 저널만 사용한다. 검증 범위는 모의 재주문 전송 수량까지이며, 실제 키움 매도가능수량
필드 의미나 재주문 체결은 이 테스트로 확인하지 않는다.
"""
from decimal import Decimal

import pytest

from tests.auto_stop_fakes import Harness
from trading.kiwoom_orders import OrderUnknown


@pytest.fixture
def h(tmp_path, monkeypatch):
    return Harness(tmp_path, monkeypatch)


def _to_cancel_pending(h):
    pid = h.add(qty=10)
    h.broker.price = Decimal("44.00")
    h.tick()
    assert [s["qty"] for s in h.broker.sells] == [10]               # 손절가 도달 → 10주 매도
    h.broker.fill("1000", 4)                                         # 4주 부분체결
    h.tick()
    assert h.orders()[0]["state"] == "PARTIAL_FILLED"
    h.clock.advance(299)
    h.tick()
    assert h.broker.cancels == []                                    # 300초 전에는 취소하지 않음
    h.clock.advance(2)                                               # 원주문 전송 후 301초
    h.tick()
    assert h.broker.cancels == ["1000"] and h.orders()[0]["state"] == "CANCEL_PENDING"
    h.clock.advance(30)
    h.tick()                                                         # 취소 확정 전 다음 tick
    assert len(h.broker.sells) == 1                                  # 재주문 0회
    return pid


@pytest.mark.parametrize("cum_filled, sellable, expected_replace", [
    (4, 6, 6),         # 관리 잔여 6 · 매도가능 6 → 6주
    (6, 4, 4),         # 취소 대기 중 2주 추가 체결 → 관리 잔여 4 · 매도가능 4 → 4주
    (4, 2, 2),         # 관리 잔여 6 · 매도가능 2 → 2주
    (4, 0, 0),         # 관리 잔여 6 · 매도가능 0 → 재주문 없음
])
def test_partial_fill_cancel_then_replace_remaining(h, cum_filled, sellable, expected_replace):
    pid = _to_cancel_pending(h)
    h.broker.fill("1000", cum_filled, state="CANCELLED")
    h.broker.holding["T"]["sellable"] = sellable
    h.broker.price = Decimal("40.00")
    h.tick()
    assert h.orders()[0]["state"] == "CANCELLED" and h.orders()[0]["filled_qty"] == cum_filled
    replaces = [s["qty"] for s in h.broker.sells[1:]]
    assert replaces == ([expected_replace] if expected_replace else [])
    assert h.pos(pid)["remaining_managed_qty"] == 10 - cum_filled
    assert len(h.broker.cancels) == 1


def test_cancel_unknown_never_sends_more(h):
    h.add(qty=10)
    h.broker.price = Decimal("44.00")
    h.tick()
    h.broker.fill("1000", 4)
    h.tick()
    h.broker.cancel_exc = OrderUnknown("lost")
    h.clock.advance(301)
    h.tick()
    assert h.orders()[0]["state"] == "CANCEL_UNKNOWN"
    h.broker.cancel_exc = None
    for _ in range(4):
        h.clock.advance(30)
        h.tick()
    assert len(h.broker.sells) == 1 and h.broker.cancels == []
