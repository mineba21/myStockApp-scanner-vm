from decimal import Decimal

import pytest

from trading.auto_buy_us import ledger
from trading.auto_buy_us.ledger import StaleState
from trading.auto_buy_us.schema import upgrade_journal
from trading.auto_buy_us.sizing import unit_cost, unit_proceeds
from trading.auto_buy_us.store import Store

D = Decimal
T = 1_700_000_000.0
BASIS = "CUR_V1:price<=limit"


@pytest.fixture
def store(tmp_path):
    p = str(tmp_path / "j.sqlite")
    upgrade_journal(p, allow_create=True)
    return Store(p)


def _helpers():
    from tests.test_auto_buy_us_ledger import one, working_buy
    return one, working_buy


def open_lot(store, qty=10, price=D("101.00")):
    one, working_buy = _helpers()
    oid = working_buy(store, qty=qty)
    with store.tx() as db:
        pid = ledger.record_buy_fill(db, oid, qty, price, None, 4.0, basis=BASIS)
    return pid, oid


def test_stop_exit_raw_price_and_single_slippage(store):
    one, _ = _helpers()
    pid, _oid = open_lot(store, 10, D("101.00"))
    before = one(store, "SELECT cash, realized_pnl FROM abu_sleeves WHERE strategy='B00'")
    with store.tx() as db:
        sid = ledger.stop_exit(db, pid, D("91.50"), q_id=None, now=T, reason="STOP")
    fill = one(store, "SELECT * FROM abu_fills WHERE order_id=?", sid)
    p = one(store, "SELECT * FROM abu_positions WHERE id=?", pid)
    after = one(store, "SELECT cash, realized_pnl FROM abu_sleeves WHERE strategy='B00'")
    assert fill["price"] == "91.50" and p["exit_price"] == "91.50"
    assert p["state"] == "CLOSED" and p["exit_reason"] == "STOP" and p["closed_at"] == T
    assert fill["position_id"] == pid and fill["qty"] == 10 and fill["basis"] == "STOP_EXIT:STOP"
    proceeds = ledger._cents(10 * ledger._per_unit(unit_proceeds, D("91.50")))
    assert D(after["cash"]) - D(before["cash"]) == proceeds
    assert proceeds != ledger._cents(10 * ledger._per_unit(unit_proceeds, D("91.50") * D("0.999")))
    cost = ledger._cents(10 * ledger._per_unit(unit_cost, D("101.00")))
    assert D(after["realized_pnl"]) - D(before["realized_pnl"]) == proceeds - cost


def test_stop_exit_order_is_filled_and_immutable(store):
    import sqlite3
    one, _ = _helpers()
    pid, _ = open_lot(store)
    with store.tx() as db:
        sid = ledger.stop_exit(db, pid, D("91.50"), q_id=None, now=T, reason="STOP_LATE_FILL")
    o = one(store, "SELECT * FROM abu_orders WHERE id=?", sid)
    assert (o["side"], o["kind"], o["state"], o["limit_price"], o["end_reason"], o["ended_at"], o["position_id"]) == \
        ("SELL", "STOP_EXIT", "FILLED", "91.50", "STOP_LATE_FILL", T, pid)
    assert o["executor"] == "SHADOW" and o["qty"] == 10
    with store.read() as db:
        ev = db.execute("SELECT from_state,to_state FROM abu_order_events WHERE order_id=? ORDER BY seq", (sid,)).fetchall()
    assert [(e["from_state"], e["to_state"]) for e in ev] == [(None, "FILLED")]
    with pytest.raises(sqlite3.IntegrityError):
        with store.tx() as db:
            db.execute("UPDATE abu_orders SET limit_price='1' WHERE id=?", (sid,))


def test_same_lot_cannot_be_exited_twice(store):
    one, _ = _helpers()
    pid, _ = open_lot(store)
    with store.tx() as db:
        ledger.stop_exit(db, pid, D("91.50"), q_id=None, now=T, reason="STOP")
    snap = (one(store, "SELECT cash, realized_pnl FROM abu_sleeves WHERE strategy='B00'")["cash"],
            one(store, "SELECT COUNT(*) c FROM abu_orders WHERE side='SELL'")["c"],
            one(store, "SELECT COUNT(*) c FROM abu_fills")["c"])
    with pytest.raises(StaleState):
        with store.tx() as db:
            ledger.stop_exit(db, pid, D("90"), q_id=None, now=T + 1, reason="STOP")
    assert snap == (one(store, "SELECT cash, realized_pnl FROM abu_sleeves WHERE strategy='B00'")["cash"],
                    one(store, "SELECT COUNT(*) c FROM abu_orders WHERE side='SELL'")["c"],
                    one(store, "SELECT COUNT(*) c FROM abu_fills")["c"])


def test_late_fill_after_close_creates_new_lot(store):
    one, working_buy = _helpers()
    oid = working_buy(store, qty=10)
    with store.tx() as db:
        p1 = ledger.record_buy_fill(db, oid, 4, D("101"), None, 4.0, basis=BASIS)
        ledger.request_cancel(db, oid, "REPRICE", 5.0)
    assert not _late(store, p1)
    with store.tx() as db:
        ledger.stop_exit(db, p1, D("91.50"), q_id=None, now=T, reason="STOP")
    closed_before = dict(one(store, "SELECT * FROM abu_positions WHERE id=?", p1))
    with store.tx() as db:
        p2 = ledger.record_buy_fill(db, oid, 3, D("101"), None, T + 1, basis=BASIS)
    assert p2 != p1
    assert _late(store, p2) is True
    assert dict(one(store, "SELECT * FROM abu_positions WHERE id=?", p1)) == closed_before
    p = one(store, "SELECT state, qty FROM abu_positions WHERE id=?", p2)
    assert (p["state"], p["qty"]) == ("OPEN", 3)
    buys = one(store, "SELECT SUM(f.qty) s FROM abu_fills f JOIN abu_orders o ON o.id=f.order_id WHERE o.side='BUY'")["s"]
    lots = one(store, "SELECT SUM(qty) s FROM abu_positions")["s"]
    assert buys == lots == 7


def _late(store, pid):
    with store.read() as db:
        return ledger.is_late_lot(db, pid)


def test_legacy_lot_cost_falls_back_to_entry_price(store):
    one, working_buy = _helpers()
    working_buy(store)
    with store.tx() as db:
        pid = db.execute(
            "INSERT INTO abu_positions(strategy,ticker,exchange,qty,entry_price,initial_stop,state,opened_at,"
            "opened_day,last_valid_price,last_valid_at) VALUES('B00','ZZZ','NAS',5,'50','45','OPEN',1.0,'2026-11-30','50',1.0)"
        ).lastrowid
        pos = db.execute("SELECT * FROM abu_positions WHERE id=?", (pid,)).fetchone()
        assert ledger.lot_cost(db, pos) == ledger._cents(5 * ledger._per_unit(unit_cost, D("50")))
        assert ledger.is_late_lot(db, pid) is False


def test_lot_cost_sums_linked_fills(store):
    one, working_buy = _helpers()
    oid = working_buy(store, qty=10)
    with store.tx() as db:
        pid = ledger.record_buy_fill(db, oid, 4, D("101"), None, 4.0, basis=BASIS)
        ledger.record_buy_fill(db, oid, 6, D("101.5"), None, 5.0, basis=BASIS)
        pos = db.execute("SELECT * FROM abu_positions WHERE id=?", (pid,)).fetchone()
        exp = ledger._cents(4 * ledger._per_unit(unit_cost, D("101"))) + ledger._cents(6 * ledger._per_unit(unit_cost, D("101.5")))
        assert ledger.lot_cost(db, pos) == exp
