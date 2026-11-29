"""자동매수 SHADOW 원장: 주문·체결·포지션·슬리브·가상 손절의 원자적 도메인 트랜잭션.

모든 함수는 호출 측이 연 Store.tx() 연결(db)을 받고 스스로 커밋하지 않는다.
상태 전이는 UPDATE … WHERE id=? AND state=? 이며 0행이면 StaleState (호출 측 tx 전체 롤백).
sqlite3.IntegrityError(불변 트리거·유니크 인덱스)는 잡지 않고 tx 를 중단시킨다.
"""
from __future__ import annotations

import json
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal
from typing import Callable, Literal

from trading.auto_buy_us.decision import EntryPlan, OpenVerdict
from trading.auto_buy_us.market import AccountSnapshot, QuoteEvidence
from trading.auto_buy_us.settings import (FILL_MODEL, OPEN_CHECK_BASIS, SLEEVE_PCT, STRATEGIES,
                                          STRATEGY_VERSION)
from trading.auto_buy_us.sizing import SleeveState, sleeve_state, unit_cost, unit_proceeds
from trading.auto_buy_us.store import Store

CENT = Decimal("0.01")
_LIVE_STATES = ("PLANNED", "WORKING")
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
    """주문 상태 조건부 전이 + 이벤트. 종료 상태면 ended_at 기록."""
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


def sleeve_inputs(db, strategy: str, *, priced: Callable[[dict], bool] | None = None) -> tuple[SleeveState, set]:
    """전략 슬리브 상태와 보유·진행 중 종목 (계획·보고 공용, 읽기 전용).

    priced 가 주어지면 priced(position) 가 거짓인 포지션은 last_price=None(미평가)으로 넘긴다 (보고용).
    """
    sl = db.execute("SELECT cash FROM abu_sleeves WHERE strategy=?", (strategy,)).fetchone()
    positions, held = [], set()
    for p in db.execute("SELECT * FROM abu_positions WHERE strategy=? AND state!='CLOSED'", (strategy,)):
        p = dict(p)
        sec = db.execute(
            "SELECT s.sector_name FROM abu_orders o JOIN abu_decisions d ON d.id=o.decision_id "
            "JOIN abu_signals s ON s.id=d.signal_id WHERE o.strategy=? AND o.ticker=? AND o.side='BUY' "
            "AND o.state='FILLED' ORDER BY o.id DESC LIMIT 1", (strategy, p["ticker"])).fetchone()
        last = p["last_valid_price"]
        if last is not None and priced is not None and not priced(p):
            last = None
        positions.append({"ticker": p["ticker"], "qty": p["qty"], "entry_price": float(p["entry_price"]),
                          "initial_stop": float(p["initial_stop"]),
                          "last_price": None if last is None else float(last),
                          "sector": sec["sector_name"] if sec else None})
        held.add(p["ticker"])
    buys = []
    for o in db.execute(
            "SELECT o.ticker, s.sector_name, d.reserved_cash, d.planned_risk FROM abu_orders o "
            "JOIN abu_decisions d ON d.id=o.decision_id JOIN abu_signals s ON s.id=d.signal_id "
            "WHERE o.strategy=? AND o.side='BUY' AND o.state IN ('PLANNED','WORKING')", (strategy,)):
        buys.append({"sector": o["sector_name"], "reserved_cash": o["reserved_cash"] or 0.0,
                     "planned_risk": o["planned_risk"] or 0.0})
        held.add(o["ticker"])
    return sleeve_state(float(Decimal(sl["cash"])), positions, buys), held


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
    """시작 전 가상 현금 확인: 슬리브 현금 − 같은 전략의 다른 WORKING BUY 예약분 < 이 주문 qty×unit_cost(지정가)."""
    o = _order(db, order_id, "BUY", "PLANNED")
    cash = Decimal(_sleeve_cash(db, o["strategy"])["cash"])
    reserved = sum((_cents(r["qty"] * _per_unit(unit_cost, Decimal(r["limit_price"]))) for r in db.execute(
        "SELECT qty, limit_price FROM abu_orders WHERE strategy=? AND side='BUY' AND state='WORKING' AND id!=?",
        (o["strategy"], order_id))), Decimal(0))
    return cash - reserved < _cents(o["qty"] * _per_unit(unit_cost, Decimal(o["limit_price"])))


def record_buy_fill(db, order_id: int, price: Decimal, q_id: int, now: float) -> int:
    o = _order(db, order_id, "BUY", "WORKING")
    dec = db.execute("SELECT stop_price FROM abu_decisions WHERE id=?", (o["decision_id"],)).fetchone()
    if dec is None:
        raise StaleState(f"order {order_id}: 결정 행이 없습니다.")
    qty = o["qty"]
    sl = _sleeve_cash(db, o["strategy"])
    cost = _cents(qty * _per_unit(unit_cost, price))
    cash = Decimal(sl["cash"]) - cost
    if cash < 0:
        raise StaleState(f"order {order_id}: 슬리브 현금 부족 ({sl['cash']} < {cost})")
    _move(db, order_id, "WORKING", "FILLED", now, None, {"price": str(price), "quote_id": q_id})
    db.execute("INSERT INTO abu_fills(order_id,cum_qty,qty,price,at,quote_id,model,basis) VALUES(?,?,?,?,?,?,?,?)",
               (order_id, qty, qty, str(price), now, q_id, FILL_MODEL, "CUR_V1:price<=limit"))
    cur = db.execute(
        "INSERT INTO abu_positions(strategy,ticker,exchange,qty,entry_price,initial_stop,state,opened_at,"
        "opened_day,last_valid_price,last_valid_at) VALUES(?,?,?,?,?,?,'OPEN',?,?,?,?)",
        (o["strategy"], o["ticker"], o["exchange"], qty, str(price), dec["stop_price"], now, o["session_day"],
         str(price), now))
    _sleeve_set(db, o["strategy"], cash, Decimal(sl["realized_pnl"]), sl)
    return cur.lastrowid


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
               (order_id, qty, qty, str(price), now, q_id, FILL_MODEL, "CUR_V1:price<=limit"))
    _position_move(db, o["position_id"], ("EXITING",), "CLOSED",
                   {"exit_reason": "STOP", "exit_price": str(price), "closed_at": now})
    _sleeve_set(db, o["strategy"], Decimal(sl["cash"]) + proceeds,
                Decimal(sl["realized_pnl"]) + proceeds - cost, sl)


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
