from decimal import Decimal as D

import pytest

from trading.auto_buy_us.executor import LiveExecutor, ShadowExecutor
from trading.auto_buy_us.fill_model import buy_fill, has_gap, sell_fill
from trading.auto_buy_us.market import QuoteEvidence

T = 1_700_000_000.0 - (1_700_000_000.0 % 60)  # 분 경계


def q(as_of, price, received_at=None, valid=True):
    return QuoteEvidence("AAPL", "NAS", 0.0, received_at if received_at is not None else as_of + 1,
                         as_of, D(price), "S", valid, None if valid else "bad")


def order(side="BUY", created_at=None, created_quote_as_of=None):
    return {"side": side, "limit_price": "10.10",
            "created_at": T + 20 if created_at is None else created_at,
            "created_quote_as_of": created_quote_as_of}


def test_creation_quote_never_fills():
    o = order()
    assert buy_fill(o, q(T, "9.90", received_at=T + 10)) is None


def test_same_minute_quote_rejected():
    assert buy_fill(order(), q(T, "9.90", received_at=T + 30)) is None


def test_next_minute_fills_at_limit():
    assert buy_fill(order(), q(T + 60, "9.90")) == D("10.10")


def test_received_before_created_no_fill():
    assert buy_fill(order(created_at=T + 100), q(T + 60, "9.90", received_at=T + 90)) is None


def test_price_above_limit_no_fill():
    assert buy_fill(order(), q(T + 60, "10.11")) is None


def test_invalid_quote_never_fills():
    assert buy_fill(order(), q(T + 60, "9.90", valid=False)) is None
    assert sell_fill(order("SELL", created_quote_as_of=T), q(T + 60, "11", valid=False)) is None


def test_sell_needs_newer_as_of():
    o = order("SELL", created_quote_as_of=T + 60)
    assert sell_fill(o, q(T + 60, "11")) is None
    assert sell_fill(o, q(T + 120, "10.09")) is None
    assert sell_fill(o, q(T + 120, "10.10")) == D("10.10")


def test_has_gap_start_edge():
    assert has_gap([T + 400], T, T + 500, 300)


def test_has_gap_none():
    assert not has_gap([T + 250, T + 500], T, T + 700, 300)


def test_has_gap_ignores_outside_and_degenerate():
    assert not has_gap([T - 50, T + 250, T + 500, T + 900], T, T + 700, 300)
    assert has_gap([], T, T + 301, 300)
    assert not has_gap([], T, T, 300)


def test_live_executor_refuses():
    with pytest.raises(NotImplementedError):
        LiveExecutor()


def test_shadow_submit_virtual_ref():
    r = ShadowExecutor().submit({})
    assert r.status == "ACCEPTED" and r.ref.startswith("V")
    assert ShadowExecutor().cancel({}).status == "ACCEPTED"


def test_shadow_observe():
    ex = ShadowExecutor()
    ob = ex.observe(order(), q(T + 60, "9.90"))
    assert (ob.state, ob.price, ob.basis) == ("FILLED", D("10.10"), "CUR_V1:price<=limit")
    ob = ex.observe(order(), q(T, "9.90", received_at=T + 30))
    assert (ob.state, ob.price, ob.basis) == ("WORKING", None, "CUR_V1:no_fill")
    ob = ex.observe(order("SELL", created_quote_as_of=T), q(T + 60, "10.20"))
    assert (ob.state, ob.basis) == ("FILLED", "CUR_V1:price>=limit")
    assert ex.observe(order(), None).state == "WORKING"


def test_shadow_cancel_returns_broker_ref():
    r = ShadowExecutor().cancel({"broker_ref": "Vabc123def456"})
    assert r.status == "ACCEPTED" and r.ref == "Vabc123def456"
