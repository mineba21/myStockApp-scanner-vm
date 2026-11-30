"""자동매수 SHADOW 원장: 주문·체결·포지션·슬리브·가상 손절의 원자적 도메인 트랜잭션.

모든 함수는 호출 측이 연 Store.tx() 연결(db)을 받고 스스로 커밋하지 않는다.
상태 전이는 UPDATE … WHERE id=? AND state=? 이며 0행이면 StaleState (호출 측 tx 전체 롤백).
sqlite3.IntegrityError(불변 트리거·유니크 인덱스)는 잡지 않고 tx 를 중단시킨다.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal
from typing import Callable, Literal

from trading.auto_buy_us.decision import EntryPlan, OpenVerdict, RepriceRoom
from trading.auto_buy_us.market import AccountSnapshot, QuoteEvidence
from trading.auto_buy_us.settings import (FILL_MODEL, OPEN_CHECK_BASIS, RISK, SECTOR_CAP_PCT, SLEEVE_PCT,
                                          STRATEGIES, STRATEGY_VERSION)
from trading.auto_buy_us.sizing import SleeveState, sector_of, sleeve_state, unit_cost, unit_proceeds
from trading.auto_buy_us.store import Store

CENT = Decimal("0.01")
OPEN_BUY_STATES = ("PLANNED", "WORKING", "CANCEL_REQUESTED", "UNKNOWN")
_LIVE_STATES = OPEN_BUY_STATES
_OPEN_MARKS = ",".join("?" * len(OPEN_BUY_STATES))
_BUY_END = {"EXPIRED": "WORKING", "EXPIRED_UNOBSERVED": "WORKING", "NOT_STARTED": "PLANNED", "BLOCKED": "PLANNED"}


class StaleState(Exception):
    """기대한 상태가 아니다(이미 전이됨 등). 호출 측 tx 전체를 롤백한다."""


def _cents(x: Decimal) -> Decimal:
    return x.quantize(CENT, ROUND_HALF_UP)


def _money(x: Decimal) -> str:
    return str(_cents(x))


def _per_unit(fn, price) -> Decimal:
    return Decimal(repr(fn(price)))


def _json(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str)


def _s(v) -> str | None:
    return None if v is None else str(v)


# ── 주문 상태·이벤트 ─────────────────────────────────────────
def _event(db, order_id: int, frm, to: str, now: float, evidence: dict) -> None:
    db.execute("INSERT INTO abu_order_events(order_id,seq,from_state,to_state,at,evidence_json) "
               "SELECT ?, COALESCE(MAX(seq),0)+1, ?, ?, ?, ? FROM abu_order_events WHERE order_id=?",
               (order_id, frm, to, now, _json(evidence) if evidence else None, order_id))


def _move(db, order_id: int, frm: str, to: str, now: float, sets: dict | None = None,
          evidence: dict | None = None) -> None:
    """주문 상태 조건부 전이 + 이벤트. 종료 상태(열린 4개 상태가 아님)면 ended_at 기록."""
    sets = dict(sets or {})
    sets["state"] = to
    if to not in _LIVE_STATES:
        sets["ended_at"] = now
    cols = ", ".join(f"{k}=?" for k in sets)
    cur = db.execute(f"UPDATE abu_orders SET {cols} WHERE id=? AND state=?", (*sets.values(), order_id, frm))
    if cur.rowcount != 1:
        raise StaleState(f"order {order_id}: {frm} 상태가 아닙니다.")
    _event(db, order_id, frm, to, now, evidence or {})


def _insert_order(db, now: float, **c) -> int:
    c.setdefault("created_at", now)
    cols = ",".join(c)
    cur = db.execute(f"INSERT INTO abu_orders({cols}) VALUES({','.join('?' * len(c))})", tuple(c.values()))
    _event(db, cur.lastrowid, None, c["state"], now, {})
    return cur.lastrowid


def _order(db, order_id: int, side: str, state: str):
    row = db.execute("SELECT * FROM abu_orders WHERE id=?", (order_id,)).fetchone()
    if row is None or row["side"] != side or row["state"] != state:
        raise StaleState(f"order {order_id}: {side} {state} 가 아닙니다.")
    return row


def _position_move(db, position_id: int, states: tuple, to: str, sets: dict | None = None) -> None:
    sets = dict(sets or {})
    sets["state"] = to
    cols = ", ".join(f"{k}=?" for k in sets)
    mark = ",".join("?" * len(states))
    cur = db.execute(f"UPDATE abu_positions SET {cols} WHERE id=? AND state IN ({mark})",
                     (*sets.values(), position_id, *states))
    if cur.rowcount != 1:
        raise StaleState(f"position {position_id}: {'/'.join(states)} 상태가 아닙니다.")


def _sleeve_cash(db, strategy: str):
    r = db.execute("SELECT cash, realized_pnl FROM abu_sleeves WHERE strategy=?", (strategy,)).fetchone()
    if r is None:
        raise StaleState(f"sleeve {strategy} 가 없습니다.")
    return r


def _sleeve_set(db, strategy: str, cash: Decimal, pnl: Decimal, old) -> None:
    cur = db.execute("UPDATE abu_sleeves SET cash=?, realized_pnl=? WHERE strategy=? AND cash=? AND realized_pnl=?",
                     (_money(cash), _money(pnl), strategy, old["cash"], old["realized_pnl"]))
    if cur.rowcount != 1:
        raise StaleState(f"sleeve {strategy} 가 변경되었습니다.")


# ── 기록 ────────────────────────────────────────────────────
def record_quote(db, q: QuoteEvidence) -> int:
    cur = db.execute("INSERT INTO abu_quotes(ticker,exchange,requested_at,received_at,as_of,price,source,valid,"
                     "invalid_reason) VALUES(?,?,?,?,?,?,?,?,?)",
                     (q.ticker, q.exchange, q.requested_at, q.received_at, q.as_of, _s(q.price), q.source,
                      1 if q.valid else 0, q.invalid_reason))
    return cur.lastrowid


def record_account_snapshot(db, snap: AccountSnapshot) -> None:
    db.execute("INSERT INTO abu_account_snapshots(at,net_asset_usd,orderable_cash_usd,holdings_count,complete,reason) "
               "VALUES(?,?,?,?,?,?)",
               (snap.at, _s(snap.net_asset_usd), _s(snap.orderable_cash_usd), snap.holdings_count,
                1 if snap.complete else 0, snap.reason))


def init_sleeves(db, snapshot: AccountSnapshot, now: float) -> Decimal:
    """슬리브가 없을 때만 순자산×30%(센트 내림)로 세 전략을 초기화. 이미 있으면 기존 초기값 반환."""
    row = db.execute("SELECT initial_cash FROM abu_sleeves ORDER BY strategy LIMIT 1").fetchone()
    if row is not None:
        return Decimal(row["initial_cash"])
    if not snapshot.complete or snapshot.net_asset_usd is None:
        raise ValueError("계좌 스냅샷이 불완전해 슬리브를 초기화할 수 없습니다.")
    initial = (snapshot.net_asset_usd * SLEEVE_PCT).quantize(CENT, ROUND_FLOOR)
    basis = _json({"net_asset_usd": str(snapshot.net_asset_usd), "at": snapshot.at, "sleeve_pct": str(SLEEVE_PCT)})
    for strat in STRATEGIES:
        db.execute("INSERT INTO abu_sleeves(strategy,initial_cash,initial_basis_json,cash,realized_pnl,created_at) "
                   "VALUES(?,?,?,?,?,?)", (strat, str(initial), basis, str(initial), "0.00", now))
    return initial


def set_last_price(db, position_id: int, price: Decimal, at: float) -> None:
    db.execute("UPDATE abu_positions SET last_valid_price=?, last_valid_at=? WHERE id=? AND state!='CLOSED'",
               (str(price), at, position_id))


def _remaining(o) -> int:
    return o["qty"] - o["filled"]


def _open_buy_rows(db, strategy: str, exclude_order_id: int | None = None, *, planned: bool = True) -> list:
    """열린 BUY 주문(4개 상태)과 누적 체결량·결정 정보. 잔량 = qty − filled."""
    rows = db.execute(
        "SELECT o.id, o.ticker, o.state, o.qty, o.limit_price, s.sector_name, d.stop_price, "
        "COALESCE((SELECT MAX(f.cum_qty) FROM abu_fills f WHERE f.order_id=o.id), 0) AS filled "
        f"FROM abu_orders o JOIN abu_decisions d ON d.id=o.decision_id JOIN abu_signals s ON s.id=d.signal_id "
        f"WHERE o.strategy=? AND o.side='BUY' AND o.state IN ({_OPEN_MARKS}) ORDER BY o.id",
        (strategy, *OPEN_BUY_STATES)).fetchall()
    return [r for r in rows if r["id"] != exclude_order_id and r["qty"] - r["filled"] > 0
            and (planned or r["state"] != "PLANNED")]


def filled_qty(db, order_id: int) -> int:
    r = db.execute("SELECT MAX(cum_qty) FROM abu_fills WHERE order_id=?", (order_id,)).fetchone()
    return r[0] or 0


def _decision_stop(db, decision_id: int) -> Decimal:
    d = db.execute("SELECT stop_price FROM abu_decisions WHERE id=?", (decision_id,)).fetchone()
    if d is None or d["stop_price"] is None:
        raise StaleState(f"decision {decision_id}: 손절가가 없습니다.")
    return Decimal(d["stop_price"])


def cycle_fills(db, decision_id: int) -> tuple[int, Decimal]:
    """사이클(결정) BUY 체결 수량 합과 Σ qty×(price − K)."""
    K = _decision_stop(db, decision_id)
    qty, risk = 0, Decimal(0)
    for f in db.execute("SELECT f.qty, f.price FROM abu_fills f JOIN abu_orders o ON o.id=f.order_id "
                        "WHERE o.decision_id=? AND o.side='BUY'", (decision_id,)):
        qty += f["qty"]
        risk += f["qty"] * (Decimal(f["price"]) - K)
    return qty, risk


def replace_count(db, decision_id: int) -> int:
    return db.execute("SELECT COUNT(*) FROM abu_orders WHERE decision_id=? AND kind='REPLACE'",
                      (decision_id,)).fetchone()[0]


def open_buy_reservations(db, strategy: str, *, exclude_order_id: int | None = None,
                          planned: bool = True) -> tuple[Decimal, Decimal]:
    """(현금 예약, 위험 예약): 열린 BUY 마다 잔량 기준. 현금 Σcents(잔량×unit_cost(limit)), 위험 Σ잔량×(limit−K)."""
    cash, risk = Decimal(0), Decimal(0)
    for r in _open_buy_rows(db, strategy, exclude_order_id, planned=planned):
        rem, lim = _remaining(r), Decimal(r["limit_price"])
        cash += _cents(rem * _per_unit(unit_cost, lim))
        risk += rem * (lim - Decimal(r["stop_price"]))
    return cash, risk


def cash_available(db, strategy: str, *, exclude_order_id: int | None = None, planned: bool = True) -> Decimal:
    """슬리브 현금 − 다른 열린 BUY 의 현금 예약. planned=False 면 시작 전(PLANNED) 주문은 예약으로 세지 않는다."""
    return Decimal(_sleeve_cash(db, strategy)["cash"]) - open_buy_reservations(
        db, strategy, exclude_order_id=exclude_order_id, planned=planned)[0]


def sleeve_inputs(db, strategy: str, *, priced: Callable[[dict], bool] | None = None,
                  exclude_order_id: int | None = None) -> tuple[SleeveState, set]:
    """전략 슬리브 상태와 보유·진행 중 종목 (계획·보고 공용, 읽기 전용).

    priced 가 주어지면 priced(position) 가 거짓인 포지션은 last_price=None(미평가)으로 넘긴다 (보고용).
    열린 BUY(4개 상태)는 잔량 기준 예약·계획 위험으로 반영한다. exclude_order_id 는 그 주문을 뺀다.
    """
    sl = db.execute("SELECT cash FROM abu_sleeves WHERE strategy=?", (strategy,)).fetchone()
    positions, held = [], set()
    for p in db.execute("SELECT * FROM abu_positions WHERE strategy=? AND state!='CLOSED'", (strategy,)):
        p = dict(p)
        sec = db.execute(
            "SELECT s.sector_name FROM abu_orders o JOIN abu_decisions d ON d.id=o.decision_id "
            "JOIN abu_signals s ON s.id=d.signal_id WHERE o.strategy=? AND o.ticker=? AND o.side='BUY' "
            "AND EXISTS (SELECT 1 FROM abu_fills f WHERE f.order_id=o.id) ORDER BY o.id DESC LIMIT 1",
            (strategy, p["ticker"])).fetchone()
        last = p["last_valid_price"]
        if last is not None and priced is not None and not priced(p):
            last = None
        positions.append({"ticker": p["ticker"], "qty": p["qty"], "entry_price": float(p["entry_price"]),
                          "initial_stop": float(p["initial_stop"]),
                          "last_price": None if last is None else float(last),
                          "sector": sec["sector_name"] if sec else None})
        held.add(p["ticker"])
    buys = []
    for o in _open_buy_rows(db, strategy, exclude_order_id):
        rem, lim = _remaining(o), Decimal(o["limit_price"])
        buys.append({"sector": o["sector_name"],
                     "reserved_cash": float(_cents(rem * _per_unit(unit_cost, lim))),
                     "planned_risk": float(rem * (lim - Decimal(o["stop_price"])))})
        held.add(o["ticker"])
    return sleeve_state(float(Decimal(sl["cash"])), positions, buys), held


def _cycle_lot(db, decision_id: int):
    """이 사이클의 살아 있는 로트: 사이클 주문의 체결에 position_id 로 연결된 CLOSED 아닌 포지션."""
    return db.execute(
        "SELECT p.* FROM abu_positions p WHERE p.state!='CLOSED' AND EXISTS ("
        "SELECT 1 FROM abu_fills f JOIN abu_orders o ON o.id=f.order_id "
        "WHERE f.position_id=p.id AND o.decision_id=?) ORDER BY p.id DESC LIMIT 1", (decision_id,)).fetchone()


def reprice_room(db, order_id: int) -> RepriceRoom:
    """재주문 한도 여유 (C11): 이 주문의 예약을 뺀 슬리브 상태에서 현금·종목·섹터·Heat 의 남은 값."""
    o = db.execute(f"SELECT * FROM abu_orders WHERE id=? AND side='BUY' AND state IN ({_OPEN_MARKS})",
                   (order_id, *OPEN_BUY_STATES)).fetchone()
    if o is None:
        raise StaleState(f"order {order_id}: 열린 BUY 가 아닙니다.")
    st, _ = sleeve_inputs(db, o["strategy"], exclude_order_id=order_id)
    equity = Decimal(repr(st.equity))
    lot = _cycle_lot(db, o["decision_id"])
    lot_value = Decimal(0)
    if lot is not None:
        lot_value = lot["qty"] * Decimal(lot["last_valid_price"] if lot["last_valid_price"] is not None
                                         else lot["entry_price"])
    sec = db.execute("SELECT s.sector_name FROM abu_decisions d JOIN abu_signals s ON s.id=d.signal_id "
                     "WHERE d.id=?", (o["decision_id"],)).fetchone()
    sector_now = Decimal(repr(st.sector_values.get(sector_of(sec["sector_name"] if sec else None), 0.0)))
    pct = lambda v: Decimal(repr(v)) / 100  # noqa: E731
    return RepriceRoom(
        cash=cash_available(db, o["strategy"], exclude_order_id=order_id),
        position_value=pct(RISK["MAX_POSITION_PCT"]) * equity - lot_value,
        sector_value=pct(SECTOR_CAP_PCT) * equity - sector_now,
        heat_risk=pct(RISK["MAX_TOTAL_HEAT_PCT"]) * equity - Decimal(repr(st.entry_heat_usd)))


# ── 매수 ────────────────────────────────────────────────────
def save_plans(db, plans: list[EntryPlan], now: float, live_block: dict, *, expires_at: float) -> list[int]:
    order_ids: list[int] = []
    for p in plans:
        cur = db.execute(
            "INSERT INTO abu_decisions(strategy,session_day,signal_id,ticker,exchange,verdict,reasons,qty,"
            "decision_price,limit_price,stop_price,planned_risk,reserved_cash,entry_heat,live_block_reason,"
            "strategy_version,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (p.strategy, p.session_day, p.signal_id, p.ticker, p.exchange, p.verdict, _json(list(p.reasons)),
             p.qty, _s(p.decision_price), _s(p.limit_price), _s(p.stop_price), p.planned_risk, p.reserved_cash,
             p.entry_heat, live_block.get((p.strategy, p.ticker)), STRATEGY_VERSION, now))
        if p.verdict != "PLANNED":
            continue
        order_ids.append(_insert_order(
            db, now, strategy=p.strategy, side="BUY", kind="ENTRY", decision_id=cur.lastrowid, ticker=p.ticker,
            exchange=p.exchange, qty=p.qty, limit_price=str(p.limit_price), state="PLANNED", executor="SHADOW",
            fill_model=FILL_MODEL, open_check_basis=OPEN_CHECK_BASIS, session_day=p.session_day,
            expires_at=expires_at))
    return order_ids


def transition(db, order_id: int, frm: str, to: str, now: float, **evidence) -> None:
    sets = {"end_reason": evidence["end_reason"]} if "end_reason" in evidence else {}
    _move(db, order_id, frm, to, now, sets, evidence)


def start_buy(db, order_id: int, q_id: int, q: QuoteEvidence, verdict: OpenVerdict, ref: str, now: float) -> str:
    ev = {"quote_id": q_id, "price": _s(q.price), "as_of": q.as_of}
    if verdict.ok:
        _move(db, order_id, "PLANNED", "WORKING", now,
              {"created_at": now, "created_quote_id": q_id, "created_quote_as_of": q.as_of, "broker_ref": ref}, ev)
        return "WORKING"
    _move(db, order_id, "PLANNED", "SKIPPED_OPEN", now, {"end_reason": verdict.reason}, {**ev, "reason": verdict.reason})
    return "SKIPPED_OPEN"


def end_buy(db, order_id: int, to: Literal["EXPIRED", "EXPIRED_UNOBSERVED", "NOT_STARTED", "BLOCKED"],
            reason: str, now: float) -> None:
    frm = _BUY_END.get(to)
    if frm is None:
        raise StaleState(f"허용되지 않는 매수 종료 상태: {to}")
    _order(db, order_id, "BUY", frm)
    _move(db, order_id, frm, to, now, {"end_reason": reason}, {"reason": reason})


def buy_cash_short(db, order_id: int) -> bool:
    """시작 전 가상 현금 확인: 슬리브 현금 − 같은 전략의 다른 열린 BUY 예약분 < 이 주문 qty×unit_cost(지정가)."""
    o = _order(db, order_id, "BUY", "PLANNED")
    # 시작 전(PLANNED) 다른 주문은 예약으로 세지 않는다: 먼저 시작하는 주문이 계획 합계 때문에 막히지 않게 (기존 동작)
    return cash_available(db, o["strategy"], exclude_order_id=order_id, planned=False) < _cents(
        o["qty"] * _per_unit(unit_cost, Decimal(o["limit_price"])))


_FILL_STATES = ("WORKING", "CANCEL_REQUESTED", "UNKNOWN")


def record_buy_fill(db, order_id: int, qty: int, price: Decimal, q_id: int | None, now: float, *,
                    basis: str) -> int:
    """BUY 체결 한 건: 누적 체결·현금·사이클 로트 갱신. 누적이 주문 수량에 닿으면 FILLED. position_id 를 돌려준다."""
    o = db.execute("SELECT * FROM abu_orders WHERE id=?", (order_id,)).fetchone()
    if o is None or o["side"] != "BUY" or o["state"] not in _FILL_STATES:
        raise StaleState(f"order {order_id}: 체결을 받을 수 있는 BUY 상태가 아닙니다.")
    prev = filled_qty(db, order_id)
    if not 0 < qty <= o["qty"] - prev:
        raise StaleState(f"order {order_id}: 체결 수량 {qty} 이 잔량 {o['qty'] - prev} 범위를 벗어났습니다.")
    K = _decision_stop(db, o["decision_id"])
    sl = _sleeve_cash(db, o["strategy"])
    cost = _cents(qty * _per_unit(unit_cost, price))
    cash = Decimal(sl["cash"]) - cost
    if cash < 0:
        raise StaleState(f"order {order_id}: 슬리브 현금 부족 ({sl['cash']} < {cost})")
    lot = _cycle_lot(db, o["decision_id"])
    if lot is None:
        if db.execute("SELECT 1 FROM abu_positions WHERE strategy=? AND ticker=? AND state!='CLOSED'",
                      (o["strategy"], o["ticker"])).fetchone():
            raise StaleState(f"order {order_id}: 다른 사이클의 살아 있는 포지션이 있습니다.")
        position_id = db.execute(
            "INSERT INTO abu_positions(strategy,ticker,exchange,qty,entry_price,initial_stop,state,opened_at,"
            "opened_day,last_valid_price,last_valid_at) VALUES(?,?,?,?,?,?,'OPEN',?,?,?,?)",
            (o["strategy"], o["ticker"], o["exchange"], qty, str(price), str(K), now, o["session_day"],
             str(price), now)).lastrowid
    else:
        if lot["state"] not in ("OPEN", "NEEDS_REVIEW"):   # 늦은 체결은 빠짐없이 기록, 상태는 유지
            raise StaleState(f"position {lot['id']}: 체결을 더할 수 없는 상태입니다 ({lot['state']}).")
        position_id = lot["id"]
        new_qty = lot["qty"] + qty
        avg = ((lot["qty"] * Decimal(lot["entry_price"]) + qty * price) / new_qty).quantize(
            Decimal("0.00000001"), ROUND_HALF_UP)
        cur = db.execute("UPDATE abu_positions SET qty=?, entry_price=?, last_valid_price=?, last_valid_at=? "
                         "WHERE id=? AND state IN ('OPEN','NEEDS_REVIEW') AND qty=?",
                         (new_qty, str(avg), str(price), now, position_id, lot["qty"]))
        if cur.rowcount != 1:
            raise StaleState(f"position {position_id}: 변경되었습니다.")
    db.execute("INSERT INTO abu_fills(order_id,cum_qty,qty,price,at,quote_id,model,basis,position_id) "
               "VALUES(?,?,?,?,?,?,?,?,?)",
               (order_id, prev + qty, qty, str(price), now, q_id, FILL_MODEL, basis, position_id))
    _sleeve_set(db, o["strategy"], cash, Decimal(sl["realized_pnl"]), sl)
    if prev + qty == o["qty"]:
        _move(db, order_id, o["state"], "FILLED", now, None, {"price": str(price), "quote_id": q_id})
    return position_id


# ── 취소·재주문 ─────────────────────────────────────────────
@dataclass(frozen=True)
class Replacement:
    qty: int
    limit: Decimal
    quote_id: int
    quote_as_of: float | None
    broker_ref: str


def request_cancel(db, order_id: int, reason: str, now: float) -> None:
    _order(db, order_id, "BUY", "WORKING")
    _move(db, order_id, "WORKING", "CANCEL_REQUESTED", now, {"end_reason": reason}, {"reason": reason})


def mark_unknown(db, order_id: int, now: float, detail: str) -> None:
    o = _order(db, order_id, "BUY", "CANCEL_REQUESTED")
    _move(db, order_id, "CANCEL_REQUESTED", "UNKNOWN", now, None, {"detail": detail})
    Store.event(db, "WARN", "ORDER_UNKNOWN", now, order_id=order_id, ticker=o["ticker"], strategy=o["strategy"],
                detail=detail)


def confirm_cancel_and_replace(db, order_id: int, now: float, *, replacement: Replacement | None = None,
                               end_reason: str | None = None, max_replaces: int | None = None) -> int | None:
    """취소 확인(CANCEL_REQUESTED/UNKNOWN → CANCELLED) 과 REPLACE 생성을 호출 측 tx 안에서 한꺼번에 한다.

    replacement 는 원래 상태가 CANCEL_REQUESTED, end_reason 이 REPRICE, 재주문 수가 max_replaces 미만이고
    수량이 0 < qty ≤ 계획 목표 − 사이클 누적 체결일 때만 허용한다(아니면 ValueError, 아무것도 바꾸지 않는다). 도중에 실패하면 예외를 올린다: 호출 측 SAVEPOINT 가 되돌린다.
    """
    o = db.execute("SELECT * FROM abu_orders WHERE id=?", (order_id,)).fetchone()
    if o is None or o["side"] != "BUY" or o["state"] not in ("CANCEL_REQUESTED", "UNKNOWN"):
        raise StaleState(f"order {order_id}: 취소 확인을 받을 수 있는 BUY 상태가 아닙니다.")
    if replacement is not None:
        if o["state"] != "CANCEL_REQUESTED":
            raise ValueError("취소 결과가 불확실한(UNKNOWN) 주문은 재주문하지 않습니다.")
        if end_reason != "REPRICE":
            raise ValueError("재주문은 사유가 REPRICE 일 때만 허용됩니다.")
        if max_replaces is None or replace_count(db, o["decision_id"]) >= max_replaces:
            raise ValueError("재주문 한도에 도달했습니다.")
        # 상한은 계획 목표 − 사이클 누적 체결이다 (설계 8.2-5). 직전 주문의 잔량이 아니다: 한도 여유로 줄었던
        # REPLACE 뒤에 여유가 돌아오면 다음 REPLACE 는 직전 잔량보다 클 수 있다.
        target = db.execute("SELECT qty FROM abu_decisions WHERE id=?", (o["decision_id"],)).fetchone()
        if target is None:
            raise StaleState(f"order {order_id}: 결정(decision {o['decision_id']})이 없습니다.")
        if not 0 < replacement.qty <= target["qty"] - cycle_fills(db, o["decision_id"])[0]:
            raise ValueError("재주문 수량이 계획 목표 − 사이클 누적 체결 범위를 벗어났습니다.")
    sets = {} if end_reason is None else {"end_reason": end_reason}
    _move(db, order_id, o["state"], "CANCELLED", now, sets, {"from": o["state"], "reason": end_reason})
    if replacement is None:
        return None
    return _insert_order(
        db, now, strategy=o["strategy"], side="BUY", kind="REPLACE", decision_id=o["decision_id"],
        ticker=o["ticker"], exchange=o["exchange"], qty=replacement.qty, limit_price=str(replacement.limit),
        state="WORKING", executor=o["executor"], fill_model=o["fill_model"], open_check_basis=o["open_check_basis"],
        created_at=now, created_quote_id=replacement.quote_id, created_quote_as_of=replacement.quote_as_of,
        session_day=o["session_day"], expires_at=o["expires_at"], broker_ref=replacement.broker_ref)


# ── 가상 손절 매도 ───────────────────────────────────────────
def _new_sell(db, pos, kind: str, q_id, limit: Decimal, quote_as_of: float, session_day, now: float) -> int:
    return _insert_order(
        db, now, strategy=pos["strategy"], side="SELL", kind=kind, position_id=pos["id"], ticker=pos["ticker"],
        exchange=pos["exchange"], qty=pos["qty"], limit_price=str(limit), state="WORKING", executor="SHADOW",
        fill_model=FILL_MODEL, created_quote_id=q_id, created_quote_as_of=quote_as_of, session_day=session_day)


def _position(db, position_id: int):
    pos = db.execute("SELECT * FROM abu_positions WHERE id=?", (position_id,)).fetchone()
    if pos is None:
        raise StaleState(f"position {position_id} 가 없습니다.")
    return pos


def trigger_stop(db, position_id: int, q_id: int, limit: Decimal, quote_as_of: float, kind: str, now: float,
                 *, session_day: str) -> int:
    if kind not in ("ORIGINAL", "CARRY_OVER"):
        raise ValueError(f"kind 는 ORIGINAL/CARRY_OVER 여야 합니다: {kind!r}")
    pos = _position(db, position_id)
    if kind == "ORIGINAL":
        _position_move(db, position_id, ("OPEN",), "EXITING")
    else:
        if pos["state"] != "EXITING":
            raise StaleState(f"position {position_id}: EXITING 이 아닙니다.")
        if db.execute("SELECT 1 FROM abu_orders WHERE position_id=? AND side='SELL' AND state IN ('PLANNED','WORKING')",
                      (position_id,)).fetchone():
            raise StaleState(f"position {position_id}: 진행 중인 매도 주문이 있습니다.")
    return _new_sell(db, pos, kind, q_id, limit, quote_as_of, session_day, now)


def defer_stop(db, position_id: int, now: float) -> None:
    """마감 컷오프 뒤 손절 조건: 가상 매도 없이 EXITING 으로 두고 다음 세션 첫 시세에서 CARRY_OVER 매도를 낸다."""
    pos = _position(db, position_id)
    _position_move(db, position_id, ("OPEN",), "EXITING")
    Store.event(db, "INFO", "STOP_AFTER_CUTOFF", now, position_id=position_id, ticker=pos["ticker"],
                strategy=pos["strategy"])


def record_sell_fill(db, order_id: int, price: Decimal, q_id: int, now: float) -> None:
    o = _order(db, order_id, "SELL", "WORKING")
    pos = _position(db, o["position_id"])
    qty = o["qty"]
    sl = _sleeve_cash(db, o["strategy"])
    proceeds = _cents(qty * _per_unit(unit_proceeds, price))
    cost = _cents(qty * _per_unit(unit_cost, Decimal(pos["entry_price"])))
    _move(db, order_id, "WORKING", "FILLED", now, None, {"price": str(price), "quote_id": q_id})
    db.execute("INSERT INTO abu_fills(order_id,cum_qty,qty,price,at,quote_id,model,basis) VALUES(?,?,?,?,?,?,?,?)",
               (order_id, qty, qty, str(price), now, q_id, FILL_MODEL, "CUR_V1:price>=limit"))
    _position_move(db, o["position_id"], ("EXITING",), "CLOSED",
                   {"exit_reason": "STOP", "exit_price": str(price), "closed_at": now})
    _sleeve_set(db, o["strategy"], Decimal(sl["cash"]) + proceeds,
                Decimal(sl["realized_pnl"]) + proceeds - cost, sl)


def lot_cost(db, position) -> Decimal:
    """로트 원가: 연결된 체결이 있으면 체결별 센트 반올림 합, abu0001 로트는 평균 진입가로 환산."""
    fills = db.execute("SELECT f.qty, f.price FROM abu_fills f JOIN abu_orders o ON o.id=f.order_id "
                       "WHERE f.position_id=? AND o.side='BUY' ORDER BY f.order_id, f.cum_qty", (position["id"],)).fetchall()
    if not fills:
        return _cents(position["qty"] * _per_unit(unit_cost, Decimal(position["entry_price"])))
    return sum((_cents(f["qty"] * _per_unit(unit_cost, Decimal(f["price"]))) for f in fills), Decimal("0"))


def is_late_lot(db, position_id: int) -> bool:
    """같은 사이클(주문 decision_id)에 이미 CLOSED 된 다른 로트가 있으면 True. 연결 체결이 없으면 False."""
    return db.execute(
        "SELECT 1 FROM abu_fills f JOIN abu_orders o ON o.id=f.order_id "
        "JOIN abu_orders o2 ON o2.decision_id=o.decision_id JOIN abu_fills f2 ON f2.order_id=o2.id "
        "JOIN abu_positions p2 ON p2.id=f2.position_id "
        "WHERE f.position_id=? AND o.side='BUY' AND o2.side='BUY' AND p2.id!=? AND p2.state='CLOSED' LIMIT 1",
        (position_id, position_id)).fetchone() is not None


def stop_exit(db, position_id: int, ref_price: Decimal, q_id: int | None, now: float, *,
              reason: Literal["STOP", "STOP_LATE_FILL"]) -> int:
    """OPEN 로트를 즉시 가상 청산. 체결가는 ref_price 그대로, 10bp 는 unit_proceeds 에서 한 번만 적용.
    SELL 주문(FILLED)·체결·현금·실현손익·포지션 CLOSED 를 한 트랜잭션에 쓴다. 이미 CLOSED 면 StaleState."""
    if reason not in ("STOP", "STOP_LATE_FILL"):
        raise ValueError(f"reason 은 STOP/STOP_LATE_FILL 이어야 합니다: {reason!r}")
    from trading.auto_stop.us_calendar import ny_date
    pos = _position(db, position_id)
    if pos["state"] != "OPEN":
        raise StaleState(f"position {position_id}: OPEN 이 아닙니다.")
    qty = pos["qty"]
    cost = lot_cost(db, pos)
    proceeds = _cents(qty * _per_unit(unit_proceeds, ref_price))
    sl = _sleeve_cash(db, pos["strategy"])
    _position_move(db, position_id, ("OPEN",), "CLOSED",
                   {"exit_price": str(ref_price), "exit_reason": reason, "closed_at": now})
    sid = _insert_order(
        db, now, strategy=pos["strategy"], side="SELL", kind="STOP_EXIT", position_id=position_id,
        ticker=pos["ticker"], exchange=pos["exchange"], qty=qty, limit_price=str(ref_price), state="FILLED",
        executor="SHADOW", fill_model=FILL_MODEL, created_quote_id=q_id, session_day=ny_date(now).isoformat(),
        ended_at=now, end_reason=reason)
    db.execute("INSERT INTO abu_fills(order_id,cum_qty,qty,price,at,quote_id,model,basis,position_id) "
               "VALUES(?,?,?,?,?,?,?,?,?)",
               (sid, qty, qty, str(ref_price), now, q_id, FILL_MODEL, "STOP_EXIT:" + reason, position_id))
    _sleeve_set(db, pos["strategy"], Decimal(sl["cash"]) + proceeds,
                Decimal(sl["realized_pnl"]) + proceeds - cost, sl)
    return sid


def reprice_sell(db, order_id: int, limit: Decimal, q_id: int, quote_as_of: float, now: float) -> int:
    o = _order(db, order_id, "SELL", "WORKING")
    pos = _position(db, o["position_id"])
    _position_move(db, o["position_id"], ("EXITING",), "EXITING",
                   {"session_replace_count": pos["session_replace_count"] + 1})
    _move(db, order_id, "WORKING", "CANCELLED", now, {"end_reason": "REPRICE"}, {"reason": "REPRICE"})
    return _new_sell(db, pos, "REPLACE", q_id, limit, quote_as_of, o["session_day"], now)


def carry_over(db, session_day: str, now: float, *, max_carry_over: int) -> list[int]:
    rows = db.execute("SELECT id, position_id FROM abu_orders WHERE side='SELL' AND state='WORKING' "
                      "AND session_day=? ORDER BY id", (session_day,)).fetchall()
    out: list[int] = []
    for r in rows:
        _move(db, r["id"], "WORKING", "CANCELLED", now, {"end_reason": "CARRY_OVER"}, {"reason": "CARRY_OVER"})
        pos = _position(db, r["position_id"])
        count = pos["carry_over_count"] + 1
        _position_move(db, pos["id"], ("EXITING",), "EXITING",
                       {"carry_over_count": count, "session_replace_count": 0})
        if count > max_carry_over:
            _position_move(db, pos["id"], ("EXITING",), "NEEDS_REVIEW")
            Store.event(db, "WARN", "POSITION_NEEDS_REVIEW", now, position_id=pos["id"], ticker=pos["ticker"],
                        reason="CARRY_OVER_LIMIT", carry_over_count=count)
        out.append(pos["id"])
    return out


def needs_review(db, position_id: int, reason: str, now: float) -> None:
    pos = _position(db, position_id)
    _position_move(db, position_id, ("OPEN", "EXITING"), "NEEDS_REVIEW")
    for r in db.execute("SELECT id FROM abu_orders WHERE position_id=? AND side='SELL' AND state='WORKING'",
                        (position_id,)).fetchall():
        _move(db, r["id"], "WORKING", "CANCELLED", now, {"end_reason": "NEEDS_REVIEW"}, {"reason": reason})
    Store.event(db, "WARN", "POSITION_NEEDS_REVIEW", now, position_id=position_id, ticker=pos["ticker"],
                strategy=pos["strategy"], reason=reason)
