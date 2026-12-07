"""자동손절 LIVE 외부 주문 판정 (Codex 통합 리뷰 LIVE_BLOCKER, 2026-12-07). FakeBroker·임시 SQLite, 실주문 없음.

- 외부 매도 주문이 UNKNOWN 이거나 MODIFIED 인데 잔여가 있으면 신규 자동손절 매도를 막는다.
- 같은 주문번호라도 거래일이 다르면 별도 주문이다 (과거 내부 주문번호로 외부 미체결을 가리지 않는다).
- 내부 주문 귀속은 거래일·주문번호·종목·방향으로 확인하고, 모순이면 막는다.
- 실제로 종료된 외부 주문(FILLED·CANCELLED·REJECTED, 잔여 0 MODIFIED)은 정상 매도를 막지 않는다.
"""
from decimal import Decimal

import pytest

from tests.auto_stop_fakes import Harness


@pytest.fixture
def h(tmp_path, monkeypatch):
    return Harness(tmp_path, monkeypatch)


def trigger(h, price="44.00"):
    h.broker.price = Decimal(price)
    h.tick()


def row(number, state, *, side="SELL", qty=5, filled=0, remaining=None, day="20261123", ticker="T"):
    remaining = (qty - filled) if remaining is None else remaining
    return {"order_number": number, "ticker": ticker, "side": side, "quantity": qty, "filled_quantity": filled,
            "remaining_quantity": remaining, "state": state, "order_date": day, "price": "44.00",
            "ordered_at": h_now()}


def h_now():
    from tests.auto_stop_fakes import MON_10
    return MON_10


def blocked(h, pid):
    return h.broker.sells == [] and h.event(pid)["state"] == "NEEDS_REVIEW"


@pytest.mark.parametrize("ext", [
    row("777", "UNKNOWN", remaining=5),                    # 상태 불명 + 잔여
    row("777", "UNKNOWN", remaining=0),                    # 상태 불명 (잔여 0 이어도 상태를 확정할 수 없음)
    row("778", "MODIFIED", remaining=3),                   # 정정 후 잔여 있음
    row("779", "OPEN"),
    row("780", "PARTIAL", filled=2),
])
def test_uncertain_or_live_external_sell_blocks_new_sell(h, ext):
    pid = h.add()
    h.broker.external = [ext]
    trigger(h)
    assert blocked(h, pid)


def test_external_sell_with_missing_side_fails_closed(h):
    pid = h.add()
    ext = row("781", "UNKNOWN")
    del ext["side"]
    h.broker.external = [ext]
    trigger(h)
    assert blocked(h, pid)


@pytest.mark.parametrize("ext", [
    row("790", "FILLED", filled=5, remaining=0),
    row("791", "CANCELLED", remaining=0),
    row("792", "REJECTED", remaining=0),
    row("793", "MODIFIED", remaining=0),                   # 정정으로 원주문 잔여 0 (새 주문번호는 별도 행)
    row("794", "UNKNOWN", side="BUY", remaining=0),        # 매수 방향 상태 불명은 초과 매도 위험이 아님 (기존 기준 유지)
])
def test_closed_external_orders_do_not_block(h, ext):
    pid = h.add()
    h.broker.external = [ext]
    trigger(h)
    assert len(h.broker.sells) == 1 and h.event(pid)["state"] == "OPEN"


def test_same_order_number_on_previous_day_is_a_different_order(h):
    """어제 우리 주문번호 1000 이 오늘 외부 미체결 매도 1000 을 가리면 안 된다."""
    pid = h.add()
    trigger(h)                                             # 오늘(11-23) 주문 1000 접수
    h.broker.fill("1000", 10)
    h.tick()
    assert h.pos(pid)["state"] == "SOLD"
    # 다음 거래일: 새 포지션, 같은 번호의 외부 미체결 매도
    h.clock.advance(24 * 3600)
    h.broker.holding["T"] = {"qty": 10, "sellable": 10, "avg_cost": Decimal("60")}
    pid2 = h.add()
    h.broker.external = [row("1000", "OPEN", day="20261124")]
    trigger(h, "40.00")
    assert len(h.broker.sells) == 1 and h.event(pid2)["state"] == "NEEDS_REVIEW"


def test_own_order_row_is_recognized_by_date_and_number(h):
    pid = h.add()
    trigger(h)
    o = h.orders()[0]
    h.broker.fill(o["order_number"], 10)
    h.tick()
    assert h.pos(pid)["state"] == "SOLD"
    # 같은 날 새 포지션: 우리 이전 주문 행(체결 완료)이 주문내역에 보여도 외부로 보지 않는다
    h.broker.holding["T"] = {"qty": 10, "sellable": 10, "avg_cost": Decimal("60")}
    pid2 = h.add()
    h.broker.external = [row(o["order_number"], "FILLED", qty=10, filled=10, remaining=0)]
    trigger(h, "40.00")
    assert len(h.broker.sells) == 2 and h.event(pid2)["state"] == "OPEN"


def test_own_order_number_with_contradicting_identity_fails_closed(h):
    """우리 (거래일, 주문번호) 인데 방향이 다르면 귀속을 확정할 수 없다 → 차단."""
    pid = h.add()
    trigger(h)
    o = h.orders()[0]
    h.broker.fill(o["order_number"], 10)
    h.tick()
    h.broker.holding["T"] = {"qty": 10, "sellable": 10, "avg_cost": Decimal("60")}
    pid2 = h.add()
    h.broker.external = [row(o["order_number"], "FILLED", side="BUY", qty=10, filled=10, remaining=0)]
    trigger(h, "40.00")
    assert len(h.broker.sells) == 1 and h.event(pid2)["state"] == "NEEDS_REVIEW"


def test_order_history_failure_blocks_without_review(h):
    pid = h.add()

    def boom(ticker):
        raise RuntimeError("timeout")
    h.broker.day_orders = boom
    trigger(h)
    assert h.broker.sells == [] and h.event(pid)["state"] == "OPEN"     # 다음 tick 재확인 (fail closed)


def test_replace_precheck_also_blocks_uncertain_external_sell(h):
    pid = h.add()
    trigger(h, "44.00")
    h.broker.fill("1000", 3)
    h.tick()
    h.broker.external = [row("888", "UNKNOWN", remaining=2)]
    h.clock.advance(301)
    h.tick()
    assert h.broker.cancels == [] and len(h.broker.sells) == 1
