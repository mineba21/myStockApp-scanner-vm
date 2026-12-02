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


# ── 작업 6 리뷰 보강: 원장 stop_exit / needs_review ─────────────────────────────
def _sleeve(store):
    one, _ = _helpers()
    r = one(store, "SELECT cash, realized_pnl FROM abu_sleeves WHERE strategy='B00'")
    return r["cash"], r["realized_pnl"]


def _counts(store):
    one, _ = _helpers()
    return tuple(one(store, f"SELECT COUNT(*) c FROM {t}")["c"]
                 for t in ("abu_orders", "abu_order_events", "abu_fills", "abu_system_events"))


def test_stop_exit_refuses_needs_review_lot(store):
    one, _ = _helpers()
    pid, _ = open_lot(store)
    with store.tx() as db:
        ledger.needs_review(db, pid, "TEST", T)
    before = (_sleeve(store), _counts(store), dict(one(store, "SELECT * FROM abu_positions WHERE id=?", pid)))
    with pytest.raises(StaleState):
        with store.tx() as db:
            ledger.stop_exit(db, pid, D("91.50"), q_id=None, now=T + 1, reason="STOP")
    assert (_sleeve(store), _counts(store), dict(one(store, "SELECT * FROM abu_positions WHERE id=?", pid))) == before


def test_stop_exit_records_quote_ids(store):
    from trading.auto_buy_us.market import QuoteEvidence
    one, _ = _helpers()
    pid, _ = open_lot(store)
    with store.tx() as db:
        qid = ledger.record_quote(db, QuoteEvidence("AAA", "NAS", T, T, T - T % 60, D("91.50"), "FAKE", True, None))
        sid = ledger.stop_exit(db, pid, D("91.50"), q_id=qid, now=T, reason="STOP")
    assert one(store, "SELECT created_quote_id FROM abu_orders WHERE id=?", sid)["created_quote_id"] == qid
    assert one(store, "SELECT quote_id FROM abu_fills WHERE order_id=?", sid)["quote_id"] == qid


def test_double_exit_keeps_realized_pnl_and_cash(store):
    pid, _ = open_lot(store)
    with store.tx() as db:
        ledger.stop_exit(db, pid, D("91.50"), q_id=None, now=T, reason="STOP")
    before = (_sleeve(store), _counts(store))
    for reason in ("STOP", "STOP_LATE_FILL"):
        with pytest.raises(StaleState):
            with store.tx() as db:
                ledger.stop_exit(db, pid, D("80"), q_id=None, now=T + 1, reason=reason)
    assert (_sleeve(store), _counts(store)) == before


def test_needs_review_open_only(store):
    one, working_buy = _helpers()
    pid, _ = open_lot(store)
    orders_before = [dict(r) for r in _rows(store, "SELECT * FROM abu_orders ORDER BY id")]
    with store.tx() as db:
        ledger.needs_review(db, pid, "QUOTE_JUMP_UNCONFIRMED", T)
    assert one(store, "SELECT state FROM abu_positions WHERE id=?", pid)["state"] == "NEEDS_REVIEW"
    ev = one(store, "SELECT level, details_json FROM abu_system_events WHERE kind='POSITION_NEEDS_REVIEW'")
    assert ev["level"] == "WARN" and "QUOTE_JUMP_UNCONFIRMED" in ev["details_json"]
    assert [dict(r) for r in _rows(store, "SELECT * FROM abu_orders ORDER BY id")] == orders_before
    with pytest.raises(StaleState):                                  # 이미 NEEDS_REVIEW
        with store.tx() as db:
            ledger.needs_review(db, pid, "AGAIN", T + 1)
    with store.tx() as db:                                           # 옛 EXITING 행은 받지 않는다 (OPEN 만)
        xid = db.execute(
            "INSERT INTO abu_positions(strategy,ticker,exchange,qty,entry_price,initial_stop,state,opened_at,"
            "opened_day) VALUES('B01','XXX','NAS',1,'10','9','EXITING',1.0,'2026-11-30')").lastrowid
    with pytest.raises(StaleState):
        with store.tx() as db:
            ledger.needs_review(db, xid, "X", T + 2)
    oid = working_buy(store, ticker="BBB", strategy="B00N", qty=5, init=False, i=2)
    with store.tx() as db:                                           # CLOSED 로트도 받지 않는다
        cid = ledger.record_buy_fill(db, oid, 5, D("50"), None, 4.0, basis=BASIS)
        ledger.stop_exit(db, cid, D("44"), q_id=None, now=T, reason="STOP")
    before = _counts(store)
    with pytest.raises(StaleState):
        with store.tx() as db:
            ledger.needs_review(db, cid, "X", T + 3)
    assert _counts(store) == before


def _rows(store, sql, *a):
    with store.read() as db:
        return db.execute(sql, a).fetchall()


# ── 작업 8: 엔진 가상 손절 (즉시 STOP_EXIT, 부분체결 중 손절, 늦은 체결 로트) ─────────────────
from tests.auto_buy_us_fakes import ScriptedExecutor  # noqa: E402
from tests.test_auto_buy_us_engine import TUE, WED, Env, at  # noqa: E402
from trading.auto_buy_us.executor import CancelResult, Observation  # noqa: E402

STRATS = ("B00", "B00N", "B01")


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    yield e
    e.lock.close()
    e.session.close()
    e.eng.dispose()


def _filled(env, price=100):
    """S=100, K=92, 지정가 101.00 매수가 9:33 에 전량 체결된 AAA 로트 (세 전략)."""
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", price)
    env.tick(at(TUE, 9, 31))
    env.tick(at(TUE, 9, 33))
    assert {o["state"] for o in env.orders(side="BUY")} == {"FILLED"}


def _lots(env, strategy="B00", ticker="AAA"):
    return env.q("SELECT * FROM abu_positions WHERE strategy=? AND ticker=? ORDER BY id", strategy, ticker)


def _sells(env, **where):
    return env.orders(side="SELL", **where)


def _sum(env, sql, *a):
    return env.q(sql, *a)[0]["s"] or 0


def _qty_invariants(env):
    """Σ BUY 체결 == Σ 로트 qty, Σ STOP_EXIT 체결 == Σ CLOSED 로트 qty, SELL 은 STOP_EXIT FILLED 뿐."""
    buys = _sum(env, "SELECT SUM(f.qty) s FROM abu_fills f JOIN abu_orders o ON o.id=f.order_id WHERE o.side='BUY'")
    lots = _sum(env, "SELECT SUM(qty) s FROM abu_positions")
    sold = _sum(env, "SELECT SUM(f.qty) s FROM abu_fills f JOIN abu_orders o ON o.id=f.order_id "
                     "WHERE o.side='SELL' AND o.kind='STOP_EXIT'")
    closed = _sum(env, "SELECT SUM(qty) s FROM abu_positions WHERE state='CLOSED'")
    assert buys == lots and sold == closed
    assert {(s["kind"], s["state"]) for s in _sells(env)} <= {("STOP_EXIT", "FILLED")}
    per_lot = env.q("SELECT position_id, COUNT(*) n FROM abu_orders WHERE side='SELL' GROUP BY position_id")
    assert all(r["n"] == 1 for r in per_lot)                        # 같은 로트는 한 번만 청산
    return buys, sold


def _partial_then(env, cancel=None):
    """9:31 WORKING(101.00) → 9:32 부분체결 4주 (세 전략). cancel 은 주문별 취소 대본."""
    ex = env.use(ScriptedExecutor(never_fill=True))
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 100)
    env.tick(at(TUE, 9, 31))
    for o in env.orders(side="BUY"):
        ex.observe_script[o["id"]] = [Observation("PARTIAL", D("101.00"), "SCRIPTED:partial", 4)]
        if cancel is not None:
            ex.cancel_script[o["id"]] = list(cancel)
    env.tick(at(TUE, 9, 32))
    assert {(p["state"], p["qty"]) for s in STRATS for p in _lots(env, s)} == {("OPEN", 4)}
    return ex


def test_stop_exit_at_first_quote_below_stop(env):
    from trading.auto_buy_us.sizing import unit_cost, unit_proceeds
    _filled(env)
    env.market.set_price("AAA", D("91.00"))
    env.tick(at(TUE, 11))
    qid = env.q("SELECT MAX(id) m FROM abu_quotes")[0]["m"]
    for s in STRATS:
        (lot,) = _lots(env, s)
        assert (lot["state"], lot["exit_price"], lot["exit_reason"], lot["closed_at"]) == (
            "CLOSED", "91.00", "STOP", at(TUE, 11))
        (sell,) = _sells(env, strategy=s)
        assert (sell["kind"], sell["state"], sell["qty"], sell["created_quote_id"]) == (
            "STOP_EXIT", "FILLED", lot["qty"], qid)
        fill = env.q("SELECT * FROM abu_fills WHERE order_id=?", sell["id"])[0]
        assert (fill["price"], fill["quote_id"], fill["position_id"]) == ("91.00", qid, lot["id"])
    qty = _lots(env)[0]["qty"]
    cost = ledger._cents(qty * ledger._per_unit(unit_cost, D("101.00")))
    proceeds = ledger._cents(qty * ledger._per_unit(unit_proceeds, D("91.00")))
    sl = env.q("SELECT cash, realized_pnl FROM abu_sleeves WHERE strategy='B00'")[0]
    assert D(sl["cash"]) == D("30000.00") - cost + proceeds
    assert D(sl["realized_pnl"]) == proceeds - cost
    _qty_invariants(env)


def test_gap_down_uses_quote_price(env):
    _filled(env)
    env.market.set_price("AAA", D("80.00"))                          # 손절가 92 아래로 갭다운: 92 를 가정하지 않는다
    env.tick(at(TUE, 11))
    assert {(p["state"], p["exit_price"]) for s in STRATS for p in _lots(env, s)} == {("CLOSED", "80.00")}
    assert {f["price"] for f in env.q("SELECT f.price FROM abu_fills f JOIN abu_orders o ON o.id=f.order_id "
                                      "WHERE o.side='SELL'")} == {"80.00"}


def test_gap_down_fill_and_stop_same_tick(env):
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 100)
    env.tick(at(TUE, 9, 31))
    assert {(o["state"], o["limit_price"]) for o in env.orders(side="BUY")} == {("WORKING", "101.00")}
    env.market.set_price("AAA", D("91.00"))                          # 같은 시세가 지정가 이하 + 손절가 이하
    env.tick(at(TUE, 9, 33))
    for s in STRATS:
        (buy,) = env.orders(side="BUY", strategy=s)
        assert buy["state"] == "FILLED"
        assert env.q("SELECT price FROM abu_fills WHERE order_id=?", buy["id"])[0]["price"] == "101.00"
        (lot,) = _lots(env, s)
        assert (lot["state"], lot["exit_price"], lot["exit_reason"]) == ("CLOSED", "91.00", "STOP")
        assert lot["opened_at"] == lot["closed_at"] == at(TUE, 9, 33)
        (sell,) = _sells(env, strategy=s)
        assert (sell["kind"], sell["state"]) == ("STOP_EXIT", "FILLED")
    _qty_invariants(env)


def test_jump_confirm_success_uses_second_quote(env):
    _filled(env)
    seq = iter([D("60.00"), D("60.50")])                             # 100 → 60 급변, 재조회 60.50 일치
    env.market.set_price("AAA", lambda t: next(seq))
    n = len([c for c in env.market.calls if c[1] == "quote"])
    env.tick(at(TUE, 11))
    assert len([c for c in env.market.calls if c[1] == "quote"]) == n + 2
    q2 = env.q("SELECT id, price FROM abu_quotes ORDER BY id DESC LIMIT 1")[0]
    assert q2["price"] == "60.50"
    for s in STRATS:
        (lot,) = _lots(env, s)
        assert (lot["state"], lot["exit_price"], lot["exit_reason"]) == ("CLOSED", "60.50", "STOP")
        (sell,) = _sells(env, strategy=s)
        assert sell["created_quote_id"] == q2["id"]
    _qty_invariants(env)


def test_jump_confirm_second_above_stop_no_exit(env):
    _filled(env)
    env.market.set_price("AAA", 125)
    env.tick(at(TUE, 10, 40))
    seq = iter([D("91.00"), D("92.50")])                             # 125 → 91 급변, 재조회 92.50: 일치하지만 K 위
    env.market.set_price("AAA", lambda t: next(seq))
    env.tick(at(TUE, 11))
    assert _sells(env) == []
    assert {(p["state"], p["last_valid_price"]) for s in STRATS for p in _lots(env, s)} == {("OPEN", "92.50")}


def test_jump_inconsistent_needs_review(env):
    _filled(env)
    seq = iter([D("60.00"), D("99.00")])                             # 재조회가 불일치
    env.market.set_price("AAA", lambda t: next(seq))
    env.tick(at(TUE, 11))
    assert {p["state"] for s in STRATS for p in _lots(env, s)} == {"NEEDS_REVIEW"}
    assert _sells(env) == [] and env.events("POSITION_NEEDS_REVIEW")
    env.market.set_price("AAA", D("50.00"))                          # NEEDS_REVIEW 는 가격만, 자동 청산 없음
    env.tick(at(TUE, 11, 2))
    assert _sells(env) == []
    assert {(p["state"], p["last_valid_price"]) for s in STRATS for p in _lots(env, s)} == {("NEEDS_REVIEW", "50.00")}


def test_engine_never_exits_needs_review_lot(env):
    _filled(env)
    with env.store.tx() as db:
        for p in db.execute("SELECT id FROM abu_positions").fetchall():
            ledger.needs_review(db, p["id"], "TEST", env.clock())
    env.market.set_price("AAA", D("80.00"))
    env.tick(at(TUE, 11))
    env.tick(at(TUE, 11, 2))
    assert _sells(env) == []
    assert {p["state"] for s in STRATS for p in _lots(env, s)} == {"NEEDS_REVIEW"}


def test_partial_fill_stop_cancels_remaining_and_blocks_buys(env):
    _partial_then(env)
    env.market.set_price("AAA", D("91.00"))
    env.tick(at(TUE, 9, 33))
    for s in STRATS:
        (buy,) = env.orders(side="BUY", strategy=s)
        assert (buy["state"], buy["end_reason"]) == ("CANCELLED", "STOP_REACHED")
        (lot,) = _lots(env, s)
        assert (lot["state"], lot["qty"], lot["exit_price"], lot["exit_reason"]) == ("CLOSED", 4, "91.00", "STOP")
        (sell,) = _sells(env, strategy=s)
        assert (sell["kind"], sell["qty"]) == ("STOP_EXIT", 4)
    n = len(env.orders(side="BUY"))
    env.market.set_price("AAA", 100)                                 # 다시 올라와도 그 사이클은 끝났다
    env.run(TUE, (9, 34), (10, 29), step=1)
    assert len(env.orders(side="BUY")) == n
    assert {o["state"] for o in env.orders(side="BUY")} == {"CANCELLED"}
    assert _qty_invariants(env) == (12, 12)


def _late_lot_flow(env, first_cancel: CancelResult, mid_state: str):
    _partial_then(env, cancel=[first_cancel, CancelResult("CANCELLED", 7, D("101.00"))])
    env.market.set_price("AAA", D("91.00"))
    env.tick(at(TUE, 9, 33))                                         # 매수 쪽 STOP_REACHED 취소 요청 + 로트 STOP_EXIT
    for s in STRATS:
        (buy,) = env.orders(side="BUY", strategy=s)
        assert (buy["state"], buy["end_reason"]) == (mid_state, "STOP_REACHED")
        assert [(p["state"], p["qty"]) for p in _lots(env, s)] == [("CLOSED", 4)]
    first = {s: dict(_lots(env, s)[0]) for s in STRATS}
    env.market.set_price("AAA", D("99.00"))                          # 손절가 위 시세 (늦은 로트는 가격과 무관)
    env.tick(at(TUE, 9, 34))                                         # 취소 확인 + 늦게 확인된 체결 3주 → 새 로트
    for s in STRATS:
        (buy,) = env.orders(side="BUY", strategy=s)
        assert (buy["state"], buy["end_reason"]) == ("CANCELLED", "STOP_REACHED")
        lots = _lots(env, s)
        assert [(p["state"], p["qty"]) for p in lots] == [("CLOSED", 4), ("OPEN", 3)]
        assert lots[1]["initial_stop"] == lots[0]["initial_stop"]
        assert len(_sells(env, strategy=s)) == 1                     # 이번 tick 에 열린 늦은 로트는 다음 시세에서
    env.tick(at(TUE, 9, 35))
    for s in STRATS:
        lots = _lots(env, s)
        assert dict(lots[0]) == first[s]                             # 확정된 첫 청산 기록은 불변
        assert (lots[1]["state"], lots[1]["exit_price"], lots[1]["exit_reason"]) == ("CLOSED", "99.00", "STOP_LATE_FILL")
        sells = _sells(env, strategy=s)
        assert [(x["kind"], x["qty"], x["end_reason"]) for x in sells] == [
            ("STOP_EXIT", 4, "STOP"), ("STOP_EXIT", 3, "STOP_LATE_FILL")]
    assert _qty_invariants(env) == (21, 21)
    n = len(_sells(env))
    env.tick(at(TUE, 9, 37))
    assert len(_sells(env)) == n                                     # 더 청산할 것이 없다


def test_late_fill_after_stop_is_exited_next_quote(env):
    _late_lot_flow(env, CancelResult("PENDING"), "CANCEL_REQUESTED")


def test_unknown_then_fill_after_stop_creates_late_lot(env):
    _late_lot_flow(env, CancelResult("UNKNOWN"), "UNKNOWN")
    assert env.events("ORDER_UNKNOWN")


def test_late_lot_jump_is_reconfirmed(env):
    """늦은 로트도 급변이면 재확인 시세로 청산한다 (가격과 무관, 10bp 1회)."""
    _partial_then(env, cancel=[CancelResult("PENDING"), CancelResult("CANCELLED", 7, D("101.00"))])
    env.market.set_price("AAA", D("91.00"))
    env.tick(at(TUE, 9, 33))
    env.market.set_price("AAA", D("99.00"))
    env.tick(at(TUE, 9, 34))
    seq = iter([D("150.00"), D("151.00")])                           # 101 → 150 급변 (위쪽), 재조회 일치
    env.market.set_price("AAA", lambda t: next(seq))
    env.tick(at(TUE, 9, 35))
    for s in STRATS:
        lots = _lots(env, s)
        assert (lots[1]["state"], lots[1]["exit_price"], lots[1]["exit_reason"]) == ("CLOSED", "151.00", "STOP_LATE_FILL")
    _qty_invariants(env)


def test_same_lot_exited_once_across_confirm_and_normal_paths(env):
    """같은 tick: 매수 쪽 STOP_REACHED 취소 확인에서 잔량 체결이 같은 로트로 들어오고, 급변이라 재확인 경로로 청산.

    재확인 항목을 다시 넣어도(오래된 항목), 다음 tick 정상 경로가 다시 보아도 그 로트는 한 번만 청산된다.
    """
    from trading.auto_stop.us_calendar import market_clock
    _partial_then(env, cancel=[CancelResult("CANCELLED", 10, D("101.00"))])
    assert all(o["qty"] > 10 for o in env.orders(side="BUY"))
    seq = iter([D("60.00"), D("60.50")])
    env.market.set_price("AAA", lambda t: next(seq))
    env.tick(at(TUE, 9, 33))
    for s in STRATS:
        (buy,) = env.orders(side="BUY", strategy=s)
        assert (buy["state"], buy["end_reason"]) == ("CANCELLED", "STOP_REACHED")
        (lot,) = _lots(env, s)
        assert (lot["state"], lot["qty"], lot["exit_price"]) == ("CLOSED", 10, "60.50")
    env.market.set_price("AAA", D("50.00"))
    pids = [(p["id"], D("60.00")) for s in STRATS for p in _lots(env, s)]
    env.engine._confirm(env.market, "AAA", "NAS", pids, market_clock(env.clock(), env.settings))
    env.tick(at(TUE, 9, 35))
    assert len(_sells(env)) == 3
    assert _qty_invariants(env) == (30, 30)


def test_no_sell_orders_except_stop_exit(env):
    env.plan_monday(("AAA", "BBB"))
    env.market.set_price("AAA", lambda t: D("91.00") if t >= at(TUE, 11) else D(100))
    env.market.set_price("BBB", 100)
    env.run(TUE, (9, 31), (15, 58))
    env.tick(at(TUE, 16, 1))
    env.run(WED, (9, 31), (10, 0))
    sells = _sells(env)
    assert len(sells) == 3 and {(s["ticker"], s["kind"], s["state"]) for s in sells} == {("AAA", "STOP_EXIT", "FILLED")}
    assert env.q("SELECT COUNT(*) n FROM abu_orders WHERE side='SELL' AND state!='FILLED'")[0]["n"] == 0
    assert {p["state"] for s in STRATS for p in _lots(env, s, "BBB")} == {"OPEN"}
    assert env.q("SELECT COUNT(*) n FROM abu_order_events e JOIN abu_orders o ON o.id=e.order_id "
                 "WHERE o.side='SELL' AND e.to_state!='FILLED'")[0]["n"] == 0
    _qty_invariants(env)
