import json
import sqlite3
from decimal import Decimal

import pytest

from trading.auto_buy_us import ledger
from trading.auto_buy_us.decision import EntryPlan, OpenVerdict
from trading.auto_buy_us.ledger import StaleState
from trading.auto_buy_us.market import AccountSnapshot, QuoteEvidence
from trading.auto_buy_us.schema import upgrade_journal
from trading.auto_buy_us.store import Store

DAY = "2026-11-30"
D = Decimal
BASIS = "CUR_V1:price<=limit"


@pytest.fixture
def store(tmp_path):
    p = str(tmp_path / "j.sqlite")
    upgrade_journal(p, allow_create=True)
    return Store(p)


def snap(net="50000", complete=True):
    return AccountSnapshot(at=1.0, net_asset_usd=D(net) if net is not None else None,
                           orderable_cash_usd=D("1000"), holdings_count=0, complete=complete,
                           reason=None if complete else "X")


def quote(price="50", valid=True, as_of=100.0):
    return QuoteEvidence("AAA", "NAS", 99.0, 100.5, as_of, D(price), "SRC", valid, None)


def seed_signal(db, ticker="AAA", i=1, sector=None):
    cur = db.execute(
        "INSERT INTO abu_signals(session_day,scan_log_id,ticker,signal_key,is_first_detection,raw_json,"
        "strategy_version,captured_at,sector_name) VALUES(?,?,?,?,1,'{}','RT1',1.0,?)",
        (DAY, i, ticker, f"{ticker}k", sector))
    return cur.lastrowid


def plan(sid, ticker="AAA", strategy="B00", verdict="PLANNED", qty=10, stop="45"):
    return EntryPlan(strategy=strategy, session_day=DAY, signal_id=sid, ticker=ticker, exchange="NAS",
                     verdict=verdict, reasons=["R"] if verdict != "PLANNED" else [], qty=qty if verdict == "PLANNED" else 0,
                     decision_price=D("50"), limit_price=D("50.5") if verdict == "PLANNED" else None,
                     stop_price=D(stop), planned_risk=50.0, reserved_cash=505.0, entry_heat=1.0)


def working_buy(store, ticker="AAA", strategy="B00", qty=10, init=True, sector=None, i=1):
    """sleeve 초기화 후 BUY 를 WORKING 까지 진행. order_id 반환."""
    with store.tx() as db:
        if init:
            ledger.init_sleeves(db, snap("50000"), 1.0)  # 각 15000
        sid = seed_signal(db, ticker, i, sector)
        oid = ledger.save_plans(db, [plan(sid, ticker, strategy, qty=qty)], 2.0, {}, expires_at=9999.0)[0]
        qid = ledger.record_quote(db, quote())
        ledger.start_buy(db, oid, qid, quote(), OpenVerdict(True), "REF1", 3.0)
    return oid


def one(store, sql, *a):
    with store.read() as db:
        return db.execute(sql, a).fetchone()


def test_buy_fill_atomic(store):
    oid = working_buy(store)
    # 같은 (strategy,ticker) 의 살아 있는 포지션을 심어 position 삽입이 실패하게 한다
    with store.tx() as db:
        db.execute("INSERT INTO abu_positions(strategy,ticker,exchange,qty,entry_price,initial_stop,state,"
                   "opened_at,opened_day) VALUES('B00','AAA','NAS',1,'1','0.5','OPEN',1.0,?)", (DAY,))
    with pytest.raises(StaleState):   # 다른 사이클의 살아 있는 포지션: 유니크 인덱스 이전에 StaleState 로 거부
        with store.tx() as db:
            ledger.record_buy_fill(db, oid, 10, D("50"), 1, 4.0, basis=BASIS)
    assert one(store, "SELECT state FROM abu_orders WHERE id=?", oid)["state"] == "WORKING"
    assert one(store, "SELECT COUNT(*) c FROM abu_fills")["c"] == 0
    assert one(store, "SELECT cash FROM abu_sleeves WHERE strategy='B00'")["cash"] == "15000.00"


def test_double_fill_rejected(store):
    oid = working_buy(store)
    with store.tx() as db:
        ledger.record_buy_fill(db, oid, 10, D("50"), 1, 4.0, basis=BASIS)
    with pytest.raises(StaleState):
        with store.tx() as db:
            ledger.record_buy_fill(db, oid, 10, D("50"), 1, 5.0, basis=BASIS)
    assert one(store, "SELECT COUNT(*) c FROM abu_positions")["c"] == 1


def test_cash_math(store):
    oid = working_buy(store)
    with store.tx() as db:
        pid = ledger.record_buy_fill(db, oid, 10, D("50"), 1, 4.0, basis=BASIS)
    assert one(store, "SELECT cash FROM abu_sleeves WHERE strategy='B00'")["cash"] == "14498.25"
    pos = one(store, "SELECT * FROM abu_positions WHERE id=?", pid)
    assert (pos["state"], pos["qty"], pos["entry_price"], pos["initial_stop"], pos["opened_day"]) == \
        ("OPEN", 10, "50", "45", DAY)
    fill = one(store, "SELECT * FROM abu_fills WHERE order_id=?", oid)
    assert (fill["cum_qty"], fill["qty"], fill["model"], fill["basis"]) == (10, 10, "CUR_V1", "CUR_V1:price<=limit")
    assert one(store, "SELECT state FROM abu_orders WHERE id=?", oid)["state"] == "FILLED"


def test_buy_fill_negative_cash_rejected(store):
    oid = working_buy(store, qty=10000)
    with pytest.raises(StaleState):
        with store.tx() as db:
            ledger.record_buy_fill(db, oid, 10000, D("50"), 1, 4.0, basis=BASIS)
    assert one(store, "SELECT state FROM abu_orders WHERE id=?", oid)["state"] == "WORKING"


def _open_position(store):
    oid = working_buy(store)
    with store.tx() as db:
        return ledger.record_buy_fill(db, oid, 10, D("50"), 1, 4.0, basis=BASIS)


def test_sell_fill_closes_and_realizes(store):
    pid = _open_position(store)
    with store.tx() as db:
        q = ledger.record_quote(db, quote("44"))
        sid = ledger.trigger_stop(db, pid, q, D("43.56"), 200.0, "ORIGINAL", 201.0, session_day=DAY)
        ledger.record_sell_fill(db, sid, D("44"), q, 202.0)
    pos = one(store, "SELECT * FROM abu_positions WHERE id=?", pid)
    assert (pos["state"], pos["exit_reason"], pos["exit_price"]) == ("CLOSED", "STOP", "44")
    proceeds = (D(repr(ledger.unit_proceeds(D("44")))) * 10).quantize(D("0.01"), "ROUND_HALF_UP")
    cost = (D(repr(ledger.unit_cost(D("50")))) * 10).quantize(D("0.01"), "ROUND_HALF_UP")
    sl = one(store, "SELECT cash, realized_pnl FROM abu_sleeves WHERE strategy='B00'")
    assert D(sl["cash"]) == D("14498.25") + proceeds
    assert D(sl["realized_pnl"]) == proceeds - cost
    assert sl["realized_pnl"].count(".") == 1 and len(sl["realized_pnl"].split(".")[1]) == 2
    fill = one(store, "SELECT basis FROM abu_fills WHERE order_id=?", sid)
    assert fill["basis"] == "CUR_V1:price>=limit"            # 매도는 지정가 이상


def test_stop_trigger_and_fill_events_sequence(store):
    pid = _open_position(store)
    with store.tx() as db:
        q = ledger.record_quote(db, quote("44"))
        sid = ledger.trigger_stop(db, pid, q, D("43.56"), 200.0, "ORIGINAL", 201.0, session_day=DAY)
        sid2 = ledger.reprice_sell(db, sid, D("43.0"), q, 210.0, 211.0)
        ledger.record_sell_fill(db, sid2, D("43"), q, 212.0)
    with store.read() as db:
        ev = db.execute("SELECT * FROM abu_order_events WHERE order_id=? ORDER BY seq", (sid,)).fetchall()
        ev2 = db.execute("SELECT * FROM abu_order_events WHERE order_id=? ORDER BY seq", (sid2,)).fetchall()
        o2 = db.execute("SELECT kind,state FROM abu_orders WHERE id=?", (sid2,)).fetchone()
        pos = db.execute("SELECT session_replace_count FROM abu_positions WHERE id=?", (pid,)).fetchone()
    assert [(e["seq"], e["from_state"], e["to_state"]) for e in ev] == [(1, None, "WORKING"), (2, "WORKING", "CANCELLED")]
    assert [(e["seq"], e["from_state"], e["to_state"]) for e in ev2] == [(1, None, "WORKING"), (2, "WORKING", "FILLED")]
    assert (o2["kind"], o2["state"]) == ("REPLACE", "FILLED")
    assert pos["session_replace_count"] == 1


def test_buy_order_events_sequence(store):
    oid = working_buy(store)
    with store.tx() as db:
        ledger.record_buy_fill(db, oid, 10, D("50"), 1, 4.0, basis=BASIS)
    ev = one(store, "SELECT group_concat(COALESCE(from_state,'-')||'>'||to_state, ',') g FROM "
                    "(SELECT * FROM abu_order_events WHERE order_id=? ORDER BY seq)", oid)["g"]
    assert ev == "->PLANNED,PLANNED>WORKING,WORKING>FILLED"


def test_start_buy_skipped_open(store):
    with store.tx() as db:
        sid = seed_signal(db)
        oid = ledger.save_plans(db, [plan(sid)], 2.0, {}, expires_at=9999.0)[0]
        qid = ledger.record_quote(db, quote("44"))
        st = ledger.start_buy(db, oid, qid, quote("44"), OpenVerdict(False, "OPEN_BELOW_STOP"), "R", 3.0)
    assert st == "SKIPPED_OPEN"
    o = one(store, "SELECT state,end_reason FROM abu_orders WHERE id=?", oid)
    assert (o["state"], o["end_reason"]) == ("SKIPPED_OPEN", "OPEN_BELOW_STOP")


def test_end_buy_terminal_immutable(store):
    oid = working_buy(store)
    with store.tx() as db:
        ledger.end_buy(db, oid, "EXPIRED", "SESSION_END", 5.0)
    with pytest.raises((sqlite3.IntegrityError, StaleState)):
        with store.tx() as db:
            ledger.transition(db, oid, "EXPIRED", "WORKING", 6.0)
    with pytest.raises(StaleState):
        with store.tx() as db:
            ledger.end_buy(db, oid, "EXPIRED_UNOBSERVED", "X", 6.0)


def test_end_buy_allowed_transitions_only(store):
    oid = working_buy(store)
    with pytest.raises(StaleState):
        with store.tx() as db:
            ledger.end_buy(db, oid, "NOT_STARTED", "X", 5.0)  # WORKING → NOT_STARTED 불가
    with store.tx() as db:
        sid = seed_signal(db, "BBB", 2)
        o2 = ledger.save_plans(db, [plan(sid, "BBB")], 2.0, {}, expires_at=9999.0)[0]
        ledger.end_buy(db, o2, "BLOCKED", "KILL", 5.0)
        sid = seed_signal(db, "CCC", 3)
        o3 = ledger.save_plans(db, [plan(sid, "CCC")], 2.0, {}, expires_at=9999.0)[0]
    with pytest.raises(StaleState):
        with store.tx() as db:
            ledger.end_buy(db, o3, "EXPIRED", "X", 5.0)  # PLANNED → EXPIRED 불가


def test_init_sleeves_once(store):
    with store.tx() as db:
        a = ledger.init_sleeves(db, snap("50000.999"), 1.0)
    with store.tx() as db:
        b = ledger.init_sleeves(db, snap("90000"), 2.0)
    assert a == b == D("15000.29")
    with store.read() as db:
        rows = db.execute("SELECT * FROM abu_sleeves ORDER BY strategy").fetchall()
    assert [r["strategy"] for r in rows] == ["B00", "B00N", "B01"]
    assert all(r["initial_cash"] == r["cash"] == "15000.29" and r["realized_pnl"] == "0.00" for r in rows)
    basis = json.loads(rows[0]["initial_basis_json"])
    assert set(basis) == {"net_asset_usd", "at", "sleeve_pct"}


def test_init_sleeves_incomplete_raises(store):
    with pytest.raises(ValueError):
        with store.tx() as db:
            ledger.init_sleeves(db, snap(None, complete=False), 1.0)
    assert one(store, "SELECT COUNT(*) c FROM abu_sleeves")["c"] == 0


def test_carry_over_limit_review(store):
    pid = _open_position(store)
    with store.tx() as db:
        q = ledger.record_quote(db, quote("44"))
        ledger.trigger_stop(db, pid, q, D("43.56"), 200.0, "ORIGINAL", 201.0, session_day=DAY)
        assert ledger.carry_over(db, DAY, 300.0, max_carry_over=1) == [pid]
    p = one(store, "SELECT state,carry_over_count,session_replace_count FROM abu_positions WHERE id=?", pid)
    assert (p["state"], p["carry_over_count"]) == ("EXITING", 1)
    with store.tx() as db:
        q = ledger.record_quote(db, quote("44"))
        ledger.trigger_stop(db, pid, q, D("43.56"), 400.0, "CARRY_OVER", 401.0, session_day="2026-12-01")
        ledger.carry_over(db, "2026-12-01", 500.0, max_carry_over=1)
    p = one(store, "SELECT state,carry_over_count FROM abu_positions WHERE id=?", pid)
    assert (p["state"], p["carry_over_count"]) == ("NEEDS_REVIEW", 2)
    ev = one(store, "SELECT level,kind,details_json FROM abu_system_events WHERE kind='POSITION_NEEDS_REVIEW'")
    assert ev["level"] == "WARN" and "CARRY_OVER_LIMIT" in ev["details_json"]


def test_trigger_stop_kind_rules(store):
    pid = _open_position(store)
    with pytest.raises(StaleState):  # CARRY_OVER 는 EXITING 이 필요
        with store.tx() as db:
            ledger.trigger_stop(db, pid, 1, D("43"), 1.0, "CARRY_OVER", 2.0, session_day=DAY)
    with store.tx() as db:
        ledger.trigger_stop(db, pid, 1, D("43"), 1.0, "ORIGINAL", 2.0, session_day=DAY)
    with pytest.raises(StaleState):  # 두 번째 ORIGINAL 은 OPEN 이 아님
        with store.tx() as db:
            ledger.trigger_stop(db, pid, 1, D("43"), 1.0, "ORIGINAL", 3.0, session_day=DAY)
    with pytest.raises(StaleState):  # 이미 WORKING SELL 이 있음
        with store.tx() as db:
            ledger.trigger_stop(db, pid, 1, D("43"), 1.0, "CARRY_OVER", 3.0, session_day=DAY)


def test_needs_review_cancels_working_sell(store):
    pid = _open_position(store)
    with store.tx() as db:
        sid = ledger.trigger_stop(db, pid, 1, D("43"), 1.0, "ORIGINAL", 2.0, session_day=DAY)
        ledger.needs_review(db, pid, "QUOTE_JUMP_UNCONFIRMED", 3.0)
    assert one(store, "SELECT state FROM abu_positions WHERE id=?", pid)["state"] == "NEEDS_REVIEW"
    o = one(store, "SELECT state,end_reason FROM abu_orders WHERE id=?", sid)
    assert (o["state"], o["end_reason"]) == ("CANCELLED", "NEEDS_REVIEW")
    with pytest.raises(StaleState):
        with store.tx() as db:
            ledger.needs_review(db, pid, "AGAIN", 4.0)


def test_save_plans_writes_all_verdicts(store):
    with store.tx() as db:
        ids = [seed_signal(db, t, i) for i, t in enumerate(["A", "B", "C", "D", "E"], 1)]
        plans = [plan(ids[0], "A"), plan(ids[1], "B"), plan(ids[2], "C", verdict="INELIGIBLE"),
                 plan(ids[3], "D", verdict="HELD"), plan(ids[4], "E", verdict="RANK_CUT")]
        oids = ledger.save_plans(db, plans, 2.0, {("B00", "B"): "KILL"}, expires_at=777.0)
    assert len(oids) == 2
    with store.read() as db:
        decs = db.execute("SELECT * FROM abu_decisions ORDER BY id").fetchall()
        orders = db.execute("SELECT * FROM abu_orders ORDER BY id").fetchall()
    assert len(decs) == 5 and len(orders) == 2
    assert [d["live_block_reason"] for d in decs] == [None, "KILL", None, None, None]
    assert decs[0]["strategy_version"] == "RT1" and json.loads(decs[2]["reasons"]) == ["R"]
    o = orders[0]
    assert (o["side"], o["kind"], o["state"], o["executor"], o["fill_model"], o["open_check_basis"],
            o["expires_at"], o["qty"], o["limit_price"], o["session_day"], o["decision_id"]) == \
        ("BUY", "ENTRY", "PLANNED", "SHADOW", "CUR_V1", "FIRST_QUOTE", 777.0, 10, "50.5", DAY, decs[0]["id"])


def test_set_last_price_and_snapshot(store):
    pid = _open_position(store)
    with store.tx() as db:
        ledger.set_last_price(db, pid, D("51.2"), 9.0)
        ledger.record_account_snapshot(db, snap(None, complete=False))
    p = one(store, "SELECT last_valid_price,last_valid_at FROM abu_positions WHERE id=?", pid)
    assert (p["last_valid_price"], p["last_valid_at"]) == ("51.2", 9.0)
    s = one(store, "SELECT complete,net_asset_usd,reason FROM abu_account_snapshots")
    assert (s["complete"], s["net_asset_usd"], s["reason"]) == (0, None, "X")


# ── 작업 5: 열린 BUY 예약 확장·부분체결·취소와 재주문 ──────────────────────
def uc(px):
    return D(repr(ledger.unit_cost(D(px))))


def cents(x):
    return x.quantize(D("0.01"), "ROUND_HALF_UP")


def _cancel_requested(store, oid, reason="REPRICE"):
    with store.tx() as db:
        ledger.request_cancel(db, oid, reason, 10.0)


def test_reservations_include_cancel_requested_and_unknown(store):
    working_buy(store, "AAA")                                   # B00 현금 15000
    oid2 = working_buy(store, "BBB", init=False, i=2)           # 다른 종목의 열린 주문
    with store.read() as db:
        base = ledger.cash_available(db, "B00", exclude_order_id=oid2)
        w = ledger.cash_available(db, "B00")
    assert w == base - cents(10 * uc("50.5"))
    with store.tx() as db:
        ledger.request_cancel(db, oid2, "REPRICE", 10.0)
    with store.read() as db:
        assert ledger.cash_available(db, "B00") == w
    with store.tx() as db:
        ledger.mark_unknown(db, oid2, 11.0, "응답 없음")
    with store.read() as db:
        assert ledger.cash_available(db, "B00") == w
        cash, risk = ledger.open_buy_reservations(db, "B00")
    assert cash == 2 * cents(10 * uc("50.5"))
    assert risk == 2 * 10 * (D("50.5") - D("45"))
    ev = one(store, "SELECT level,kind FROM abu_system_events WHERE kind='ORDER_UNKNOWN'")
    assert ev["level"] == "WARN"


def test_open_reservation_uses_remaining_qty(store):
    oid = working_buy(store)
    with store.tx() as db:
        ledger.record_buy_fill(db, oid, 4, D("50"), 1, 4.0, basis=BASIS)
    with store.read() as db:
        cash, risk = ledger.open_buy_reservations(db, "B00")
        assert ledger.filled_qty(db, oid) == 4
    assert cash == cents(6 * uc("50.5")) and risk == 6 * D("5.5")


def test_reprice_room_excludes_own_reservation(store):
    oid = working_buy(store, "AAA", sector="Tech")
    oid2 = working_buy(store, "BBB", init=False, sector="Tech", i=2)
    with store.tx() as db:
        ledger.record_buy_fill(db, oid, 4, D("50"), 1, 4.0, basis=BASIS)
    with store.read() as db:
        room = ledger.reprice_room(db, oid)
        st, _ = ledger.sleeve_inputs(db, "B00", exclude_order_id=oid)
    equity = D(repr(st.equity))
    other = cents(10 * uc("50.5"))                               # BBB 예약
    cash0 = D("15000.00") - cents(4 * uc("50"))
    assert room.cash == cash0 - other                           # 자기 잔량 예약은 빠지고 BBB 예약만 반영
    lot_value = 4 * D("50")
    assert equity == cash0 + lot_value
    assert room.position_value == D("0.15") * equity - lot_value
    assert room.sector_value == D("0.35") * equity - (lot_value + D(repr(float(other))))
    assert room.heat_risk == D("0.04") * equity - D(repr(st.entry_heat_usd))
    assert isinstance(room.cash, D) and isinstance(room.heat_risk, D)


def test_partial_fills_accumulate_into_one_lot(store):
    oid = working_buy(store)
    with store.tx() as db:
        p1 = ledger.record_buy_fill(db, oid, 4, D("101"), 1, 4.0, basis=BASIS)
    pos = one(store, "SELECT qty,entry_price FROM abu_positions WHERE id=?", p1)
    assert (pos["qty"], pos["entry_price"]) == (4, "101")
    assert one(store, "SELECT state FROM abu_orders WHERE id=?", oid)["state"] == "WORKING"
    with store.tx() as db:
        p2 = ledger.record_buy_fill(db, oid, 6, D("101.5"), 2, 5.0, basis=BASIS)
    assert p1 == p2
    pos = one(store, "SELECT * FROM abu_positions WHERE id=?", p1)
    assert (pos["qty"], pos["entry_price"], pos["state"], pos["initial_stop"]) == (10, "101.30000000", "OPEN", "45")
    assert one(store, "SELECT state FROM abu_orders WHERE id=?", oid)["state"] == "FILLED"
    assert one(store, "SELECT COUNT(*) c FROM abu_positions")["c"] == 1
    cash = one(store, "SELECT cash FROM abu_sleeves WHERE strategy='B00'")["cash"]
    assert D(cash) == D("15000.00") - cents(4 * uc("101")) - cents(6 * uc("101.5"))
    with store.read() as db:
        fills = db.execute("SELECT cum_qty,qty,position_id FROM abu_fills ORDER BY cum_qty").fetchall()
    assert [(f["cum_qty"], f["qty"], f["position_id"]) for f in fills] == [(4, 4, p1), (10, 6, p1)]


def test_fill_over_remaining_rejected(store):
    oid = working_buy(store)
    with store.tx() as db:
        ledger.record_buy_fill(db, oid, 4, D("50"), 1, 4.0, basis=BASIS)
    for bad in (7, 0, -1):
        with pytest.raises(StaleState):
            with store.tx() as db:
                ledger.record_buy_fill(db, oid, bad, D("50"), 1, 5.0, basis=BASIS)
    assert one(store, "SELECT COUNT(*) c FROM abu_fills")["c"] == 1


def test_fill_allowed_in_cancel_requested_and_unknown_only(store):
    oid = working_buy(store)
    _cancel_requested(store, oid)
    with store.tx() as db:
        ledger.record_buy_fill(db, oid, 3, D("50"), 1, 11.0, basis=BASIS)       # 늦은 부분체결
    with store.tx() as db:
        ledger.mark_unknown(db, oid, 12.0, "x")
        ledger.record_buy_fill(db, oid, 2, D("50"), 1, 13.0, basis=BASIS)
    assert one(store, "SELECT state FROM abu_orders WHERE id=?", oid)["state"] == "UNKNOWN"
    assert one(store, "SELECT end_reason, ended_at FROM abu_orders WHERE id=?", oid)["ended_at"] is None
    with store.tx() as db:
        ledger.confirm_cancel_and_replace(db, oid, 14.0)
    with pytest.raises(StaleState):
        with store.tx() as db:
            ledger.record_buy_fill(db, oid, 1, D("50"), 1, 15.0, basis=BASIS)


def test_fill_into_other_cycle_live_position_rejected(store):
    oid = working_buy(store)
    with store.tx() as db:
        db.execute("INSERT INTO abu_positions(strategy,ticker,exchange,qty,entry_price,initial_stop,state,"
                   "opened_at,opened_day) VALUES('B00','AAA','NAS',1,'1','0.5','OPEN',1.0,?)", (DAY,))
    with pytest.raises(StaleState):
        with store.tx() as db:
            ledger.record_buy_fill(db, oid, 4, D("50"), 1, 4.0, basis=BASIS)


def _replacement(qty=6, limit="51", ref="R2"):
    return ledger.Replacement(qty=qty, limit=D(limit), quote_id=1, quote_as_of=100.0, broker_ref=ref)


def test_cancel_confirm_with_replacement_is_atomic(store, monkeypatch):
    oid = working_buy(store)
    _cancel_requested(store, oid)
    def boom(*a, **k):
        raise sqlite3.IntegrityError("forced")
    monkeypatch.setattr(ledger, "_insert_order", boom)
    with pytest.raises(sqlite3.IntegrityError):
        with store.tx() as db:
            db.execute("SAVEPOINT r")
            try:
                ledger.confirm_cancel_and_replace(db, oid, 20.0, replacement=_replacement(), end_reason="REPRICE",
                                                  max_replaces=3)
            except sqlite3.IntegrityError:
                db.execute("ROLLBACK TO r")
                raise
    assert one(store, "SELECT state FROM abu_orders WHERE id=?", oid)["state"] == "CANCEL_REQUESTED"
    monkeypatch.undo()
    with store.tx() as db:
        rid = ledger.confirm_cancel_and_replace(db, oid, 20.0, replacement=_replacement(), end_reason="REPRICE",
                                                max_replaces=3)
    o = one(store, "SELECT * FROM abu_orders WHERE id=?", oid)
    r = one(store, "SELECT * FROM abu_orders WHERE id=?", rid)
    assert (o["state"], o["end_reason"], o["ended_at"]) == ("CANCELLED", "REPRICE", 20.0)
    assert (r["state"], r["kind"], r["qty"], r["limit_price"], r["decision_id"], r["session_day"], r["expires_at"],
            r["created_at"], r["broker_ref"], r["created_quote_id"], r["created_quote_as_of"], r["ended_at"]) == \
        ("WORKING", "REPLACE", 6, "51", o["decision_id"], o["session_day"], o["expires_at"], 20.0, "R2", 1, 100.0, None)
    assert (r["strategy"], r["ticker"], r["side"], r["executor"]) == ("B00", "AAA", "BUY", "SHADOW")


def test_cancel_without_replacement_just_cancels(store):
    oid = working_buy(store)
    _cancel_requested(store, oid, "WINDOW_END")
    with store.tx() as db:
        assert ledger.confirm_cancel_and_replace(db, oid, 20.0, end_reason="WINDOW_END") is None
    o = one(store, "SELECT state,end_reason FROM abu_orders WHERE id=?", oid)
    assert (o["state"], o["end_reason"]) == ("CANCELLED", "WINDOW_END")


def test_unknown_never_replaces(store):
    oid = working_buy(store)
    _cancel_requested(store, oid)
    with store.tx() as db:
        ledger.mark_unknown(db, oid, 11.0, "x")
    with pytest.raises(ValueError):
        with store.tx() as db:
            ledger.confirm_cancel_and_replace(db, oid, 20.0, replacement=_replacement(), end_reason="REPRICE",
                                              max_replaces=3)
    assert one(store, "SELECT state FROM abu_orders WHERE id=?", oid)["state"] == "UNKNOWN"


def test_replacement_requires_reprice_reason(store):
    oid = working_buy(store)
    _cancel_requested(store, oid)
    for er in (None, "WINDOW_END"):
        with pytest.raises(ValueError):
            with store.tx() as db:
                ledger.confirm_cancel_and_replace(db, oid, 20.0, replacement=_replacement(), end_reason=er,
                                                  max_replaces=3)


def test_replacement_limit_of_three(store):
    oid = working_buy(store)
    for n in range(3):
        _cancel_requested(store, oid)
        with store.tx() as db:
            oid = ledger.confirm_cancel_and_replace(db, oid, 20.0 + n, replacement=_replacement(ref=f"R{n}"),
                                                    end_reason="REPRICE", max_replaces=3)
    with store.read() as db:
        did = db.execute("SELECT decision_id FROM abu_orders WHERE id=?", (oid,)).fetchone()[0]
        assert ledger.replace_count(db, did) == 3
    _cancel_requested(store, oid)
    with pytest.raises(ValueError):
        with store.tx() as db:
            ledger.confirm_cancel_and_replace(db, oid, 30.0, replacement=_replacement(), end_reason="REPRICE",
                                              max_replaces=3)
    assert one(store, "SELECT state FROM abu_orders WHERE id=?", oid)["state"] == "CANCEL_REQUESTED"


def test_replacement_qty_bounded_by_plan_target_minus_cycle_fills(store):
    """REPLACE 수량 상한은 계획 목표 − 사이클 누적 체결이다 (설계 8.2-5). 직전 주문의 잔량보다 커도 된다."""
    oid = working_buy(store, qty=10)
    with store.tx() as db:
        ledger.record_buy_fill(db, oid, 2, D("50"), 1, 4.0, basis=BASIS)    # 사이클 체결 2 → 상한 8
    _cancel_requested(store, oid)
    with store.tx() as db:                                                 # 한도 여유 때문에 줄어든 REPLACE1
        r1 = ledger.confirm_cancel_and_replace(db, oid, 20.0, replacement=_replacement(qty=3, ref="R1"),
                                               end_reason="REPRICE", max_replaces=3)
    _cancel_requested(store, r1)
    for bad in (9, 0):                                                     # 목표 − 사이클 체결 초과, 0
        with pytest.raises(ValueError):
            with store.tx() as db:
                ledger.confirm_cancel_and_replace(db, r1, 21.0, replacement=_replacement(qty=bad, ref="R2"),
                                                  end_reason="REPRICE", max_replaces=3)
        assert one(store, "SELECT state FROM abu_orders WHERE id=?", r1)["state"] == "CANCEL_REQUESTED"
    with store.tx() as db:                                                 # 여유가 늘면 REPLACE1 잔량(3)보다 크게
        r2 = ledger.confirm_cancel_and_replace(db, r1, 21.0, replacement=_replacement(qty=8, ref="R2"),
                                               end_reason="REPRICE", max_replaces=3)
    assert one(store, "SELECT qty, state FROM abu_orders WHERE id=?", r2)["qty"] == 8
    assert one(store, "SELECT state FROM abu_orders WHERE id=?", r1)["state"] == "CANCELLED"


def test_cycle_fills_across_replacement(store):
    oid = working_buy(store)
    with store.tx() as db:
        ledger.record_buy_fill(db, oid, 4, D("50"), 1, 4.0, basis=BASIS)
    _cancel_requested(store, oid)
    with store.tx() as db:
        rid = ledger.confirm_cancel_and_replace(db, oid, 20.0, replacement=_replacement(), end_reason="REPRICE",
                                                max_replaces=3)
        ledger.record_buy_fill(db, rid, 6, D("52"), 1, 21.0, basis=BASIS)
        did = db.execute("SELECT decision_id FROM abu_orders WHERE id=?", (rid,)).fetchone()[0]
        qty, risk = ledger.cycle_fills(db, did)
    assert qty == 10 and risk == 4 * D("5") + 6 * D("7")
    assert one(store, "SELECT COUNT(*) c FROM abu_positions")["c"] == 1
    assert one(store, "SELECT qty FROM abu_positions")["qty"] == 10


def test_open_order_blocks_second_buy_while_cancel_requested(store):
    oid = working_buy(store)
    _cancel_requested(store, oid)
    with pytest.raises(sqlite3.IntegrityError):
        with store.tx() as db:
            ledger._insert_order(db, 12.0, strategy="B00", side="BUY", kind="REPLACE", ticker="AAA", exchange="NAS",
                                 qty=1, limit_price="51", state="WORKING", executor="SHADOW")


def test_buy_cash_short_counts_cancel_requested_reservation(store):
    working_buy(store, "AAA", qty=295)                          # 예약 ≈ 14.9k
    oid2 = working_buy(store, "BBB", init=False, i=2, qty=2)
    with store.tx() as db:
        db.execute("UPDATE abu_orders SET state='PLANNED' WHERE ticker='BBB'")  # 시작 전 상태 재현
    with store.tx() as db:
        ledger.request_cancel(db, 1, "REPRICE", 10.0)
    with store.read() as db:
        assert ledger.buy_cash_short(db, oid2) is True


def test_late_fill_into_needs_review_lot_is_recorded(store):
    oid = working_buy(store)
    with store.tx() as db:
        pid = ledger.record_buy_fill(db, oid, 4, D("101"), 1, 4.0, basis=BASIS)
    _cancel_requested(store, oid)
    with store.tx() as db:
        ledger.needs_review(db, pid, "TEST", 11.0)
    cash0 = D(one(store, "SELECT cash FROM abu_sleeves WHERE strategy='B00'")["cash"])
    with store.tx() as db:
        p2 = ledger.record_buy_fill(db, oid, 6, D("101.5"), 2, 12.0, basis=BASIS)
    assert p2 == pid
    pos = one(store, "SELECT qty,entry_price,state FROM abu_positions WHERE id=?", pid)
    assert (pos["qty"], pos["entry_price"], pos["state"]) == (10, "101.30000000", "NEEDS_REVIEW")
    assert one(store, "SELECT position_id FROM abu_fills WHERE cum_qty=10")["position_id"] == pid
    cash = D(one(store, "SELECT cash FROM abu_sleeves WHERE strategy='B00'")["cash"])
    assert cash == cash0 - cents(6 * uc("101.5"))
    assert one(store, "SELECT state FROM abu_orders WHERE id=?", oid)["state"] == "FILLED"


def test_second_partial_fill_failure_after_writes_rolls_back_all(store, monkeypatch):
    oid = working_buy(store)
    with store.tx() as db:
        pid = ledger.record_buy_fill(db, oid, 4, D("101"), 1, 4.0, basis=BASIS)
    cash0 = one(store, "SELECT cash FROM abu_sleeves WHERE strategy='B00'")["cash"]

    def boom(*a, **k):
        raise sqlite3.IntegrityError("forced after lot update and fill insert")
    monkeypatch.setattr(ledger, "_sleeve_set", boom)
    with pytest.raises(sqlite3.IntegrityError):
        with store.tx() as db:
            ledger.record_buy_fill(db, oid, 6, D("101.5"), 2, 5.0, basis=BASIS)
    pos = one(store, "SELECT qty,entry_price FROM abu_positions WHERE id=?", pid)
    assert (pos["qty"], pos["entry_price"]) == (4, "101")
    assert one(store, "SELECT COUNT(*) c FROM abu_fills")["c"] == 1
    assert one(store, "SELECT cash FROM abu_sleeves WHERE strategy='B00'")["cash"] == cash0
    assert one(store, "SELECT state FROM abu_orders WHERE id=?", oid)["state"] == "WORKING"
