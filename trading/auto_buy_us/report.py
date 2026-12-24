"""일별 성과·지표·마일스톤·운영 보고. 미완료·미관측 데이터는 정상 결과처럼 보이지 않게 표시한다.

저널 테이블만 읽고 쓰며(abu_daily_perf 한 행, abu_system_events 한 행) 네트워크·알림은 부르지 않는다.
"""
from __future__ import annotations

import json
from datetime import date, datetime, time as dtime, timedelta, timezone
from decimal import ROUND_HALF_EVEN, ROUND_HALF_UP, Decimal

from trading.auto_buy_us.fill_model import has_gap
from trading.auto_buy_us.ledger import lot_cost, sleeve_inputs
from trading.auto_buy_us.settings import STRATEGIES, Settings
from trading.auto_buy_us.sizing import unit_cost, unit_proceeds
from trading.auto_buy_us.store import Store
from trading.auto_stop.us_calendar import NEW_YORK, ny_date, session_for

MILESTONE_DAYS = (5, 20, 60, 120)
UNOBSERVED_STATES = ("EXPIRED_UNOBSERVED", "NOT_STARTED")
FLAG_LINE = "⚠ 미완료 데이터 포함"
CENT = Decimal("0.01")
STOP_ASSUMPTION = ("가상 손절은 손절가 이하 첫 유효 시세(급변 시 재확인 시세)로 즉시 청산된다고 가정한다. "
                   "실제 S01은 지정가 매도·재가격·미체결·이월이 있어 체결 가격과 시점이 다를 수 있다.")
LATE_MARK = "지연 생성: 현금·평가는 생성 시점 원장 기준"
OPEN_ORDER_STATES = ("PLANNED", "WORKING", "CANCEL_REQUESTED", "UNKNOWN")
PREOPEN_SOURCE = "PREOPEN"
# 장전 행(관측 PREOPEN·시도 표지 PREOPEN_SENT·무효화 PREOPEN_NOT_SENT)은 정규장 시세 통계·감시 공백에 넣지 않는다
NOT_PREOPEN = "COALESCE(source,'') NOT LIKE 'PREOPEN%'"
PREOPEN_LIMIT = "프리마켓 고점 미확인(1회 관측)"
HIGH_UNVERIFIED = "정규장 고가 미검증"
INSUFFICIENT = "데이터 부족: 성과 확정 불가"
UNSTARTED_ENTRY_STATES = ("PLANNED", "NOT_STARTED", "SKIPPED_OPEN", "BLOCKED")
# 보고는 엔진 설정을 받지 않으므로 관측 공백 판정은 설정 기본값(공백 300초, 관리 창 개장+60분)을 쓴다 (둘 다 env 로 바꾸지 않는다)
PRESTART_END = ("CHASE_7PCT", "CHASE_7PCT_PREOPEN", "PREOPEN_UNVERIFIED")   # 시작 전 종료 중 사이클 요약에 세는 사유
GAP_MAX_SEC = Settings.__dataclass_fields__["gap_max_sec"].default
BUY_MANAGE_MIN = Settings.__dataclass_fields__["buy_manage_min"].default


def _session(day, calendar=None):
    """엔진과 같은 거래 달력. calendar = (extra_closed, extra_early) 날짜 문자열 집합 쌍, None 이면 기본 달력."""
    closed, early = calendar or (frozenset(), frozenset())
    return session_for(day, extra_closed=closed, extra_early=early)


def _m(x) -> str:
    return str(Decimal(str(x)).quantize(CENT, rounding=ROUND_HALF_EVEN))


def _day_range(day: str) -> tuple[float, float]:
    d = date.fromisoformat(day)
    start = datetime.combine(d, dtime.min, NEW_YORK)
    return start.timestamp(), datetime.combine(d + timedelta(days=1), dtime.min, NEW_YORK).timestamp()


def _strategies(db) -> list[str]:
    have = {r[0] for r in db.execute("SELECT strategy FROM abu_sleeves")}
    return [s for s in STRATEGIES if s in have]


def priced_on(p, day: str | None) -> bool:
    """보고 공용 정의: 포지션은 그날(뉴욕 날짜) 유효 시세가 있을 때만 그날 평가된 것이다 (전일값 대입 금지)."""
    return (day is not None and p["last_valid_price"] is not None and p["last_valid_at"] is not None
            and ny_date(p["last_valid_at"]).isoformat() == day)


# ── 매수 사이클·거래 ─────────────────────────────────────────
def _cents(x: Decimal) -> Decimal:
    return x.quantize(CENT, ROUND_HALF_UP)


def _order_key(o) -> tuple:
    return ("d", o["decision_id"]) if o["decision_id"] is not None else ("o", o["id"])


def trades(db, strategy: str) -> list[dict]:
    """매수 사이클(decision_id)마다 한 건. 로트는 연결된 BUY 체결의 주문 decision 으로 묶는다.
    연결 체결이 없는 abu0001 로트는 포지션 하나가 거래 하나다."""
    groups: dict[tuple, list] = {}
    for p in db.execute("SELECT * FROM abu_positions WHERE strategy=? ORDER BY id", (strategy,)):
        f = db.execute("SELECT o.id, o.decision_id FROM abu_fills f JOIN abu_orders o ON o.id=f.order_id "
                       "WHERE f.position_id=? AND o.side='BUY' ORDER BY f.order_id, f.cum_qty LIMIT 1",
                       (p["id"],)).fetchone()
        key = _order_key(f) if f is not None else ("p", p["id"])
        groups.setdefault(key, []).append(p)
    # 같은 사이클에 열린 BUY(미확정 포함)가 남아 있으면 사이클은 아직 끝나지 않았다 (#8): 청산·PF·청산40 에 넣지 않는다
    open_cycles = {_order_key(o) for o in db.execute(
        "SELECT id, decision_id FROM abu_orders WHERE strategy=? AND side='BUY' AND state IN (?,?,?,?)",
        (strategy, *OPEN_ORDER_STATES))}
    out = []
    for key, lots in groups.items():
        qty = sum(p["qty"] for p in lots)
        cost = sum((lot_cost(db, p) for p in lots), Decimal(0))
        shut = [p for p in lots if p["state"] == "CLOSED" and p["exit_price"] is not None]
        proceeds = sum((_cents(p["qty"] * Decimal(repr(unit_proceeds(p["exit_price"])))) for p in shut), Decimal(0))
        sq = sum(p["qty"] for p in shut)
        live = [p for p in lots if p["state"] != "CLOSED"] or lots
        priced = [p for p in live if p["last_valid_at"] is not None and p["last_valid_price"] is not None]
        last = max(priced, key=lambda p: p["last_valid_at"]) if priced else None
        all_shut = all(p["state"] == "CLOSED" for p in lots)
        closed = all_shut and key not in open_cycles
        pending_buy = all_shut and not closed          # 포지션은 모두 청산됐지만 열린 BUY 가 남아 사이클 미확정 (#10)
        out.append({
            "key": key, "strategy": strategy, "qty": qty, "cost": cost, "proceeds": proceeds,
            "entry": sum(Decimal(p["entry_price"]) * p["qty"] for p in lots) / qty,
            "exit": (sum(Decimal(p["exit_price"]) * p["qty"] for p in shut) / sq) if shut and sq else None,
            "stop": lots[0]["initial_stop"], "closed": closed, "pending_buy": pending_buy,
            "last_price": last["last_valid_price"] if last else None,
            "last_valid_at": last["last_valid_at"] if last else None,
            "opened_day": min(p["opened_day"] for p in lots),
            "closed_at": max(p["closed_at"] for p in lots if p["closed_at"] is not None) if closed else None,
            "lots": len(lots),
        })
    return out


def _window_gap(db, session_day: str | None, orders: list, calendar=None) -> bool:
    """WORKING 이었던 구간(주문 생성~min(종료, 관리 창 끝))에 유효 시세 공백이 하나라도 있으면 True.

    10:30 WINDOW_END·재주문 취소로 끝난 미체결은 만료 경로(_expire_due)를 거치지 않으므로 보고 쪽에서 같은 기준으로 판정한다.
    구간을 알 수 없는 주문(종료 시각·세션 없음)은 판정하지 않는다.
    """
    try:
        sess = _session(date.fromisoformat(session_day), calendar) if session_day else None
    except ValueError:
        sess = None
    if sess is None:
        return False
    manage_end = sess.open_ts + BUY_MANAGE_MIN * 60
    for o in orders:
        if o["state"] != "CANCELLED" or o["ended_at"] is None:
            continue
        start, end = o["created_at"], min(o["ended_at"], manage_end)
        valid = [r[0] for r in db.execute(
            f"SELECT received_at FROM abu_quotes WHERE ticker=? AND valid=1 AND {NOT_PREOPEN} AND received_at BETWEEN ? AND ?",
            (o["ticker"], start, end))]
        if has_gap(valid, start, end, GAP_MAX_SEC):
            return True
    return False


def _cycles(db, strategy: str | None = None, calendar=None) -> list[dict]:
    """BUY 주문을 사이클(decision_id)로 묶고 시작·종료·체결 여부를 분류한다."""
    sql = "SELECT * FROM abu_orders WHERE side='BUY'" + (" AND strategy=?" if strategy else "") + " ORDER BY id"
    groups: dict[tuple, list] = {}
    for o in db.execute(sql, (strategy,) if strategy else ()):
        groups.setdefault((o["strategy"], *_order_key(o)), []).append(o)
    filled_orders = {r[0] for r in db.execute("SELECT DISTINCT f.order_id FROM abu_fills f "
                                              "JOIN abu_orders o ON o.id=f.order_id WHERE o.side='BUY'")}
    out = []
    for key, orders in groups.items():
        last = orders[-1]
        entry = next((o for o in orders if o["kind"] in ("ENTRY", "ORIGINAL")), orders[0])
        ended = all(o["state"] not in OPEN_ORDER_STATES for o in orders)
        reason = None
        if ended:
            reason = "FILLED" if last["state"] == "FILLED" else (last["end_reason"] or last["state"])
        filled = any(o["state"] == "FILLED" or o["id"] in filled_orders for o in orders)
        gap = ended and not filled and last["state"] != "EXPIRED_UNOBSERVED" and _window_gap(
            db, orders[0]["session_day"], orders, calendar)
        out.append({
            "key": key, "orders": orders, "day": orders[0]["session_day"],
            "started": entry["state"] not in UNSTARTED_ENTRY_STATES,
            "unobserved": last["state"] == "EXPIRED_UNOBSERVED" or gap,
            "unobserved_any": last["state"] in UNOBSERVED_STATES or gap,
            "gap_unobserved": gap,
            "filled": filled,
            "ended": ended, "end_reason": reason,
            "replaces": sum(1 for o in orders if o["kind"] == "REPLACE"),
            "unresolved": sum(1 for o in orders if o["state"] in ("CANCEL_REQUESTED", "UNKNOWN")),
        })
    return out


# ── 손절 감시 공백 ───────────────────────────────────────────
def stop_watch_gaps(db, day: str, strategy: str | None = None, calendar=None) -> list[dict]:
    """보유 로트마다 [max(opened_at, 개장), min(closed_at 또는 마감, 마감)] 구간의 유효 시세(정규장) 공백을 찾는다.

    공백이 gap_max_sec 를 넘으면 그 구간은 손절 감시가 끊겼으므로 '손절이 나지 않았다'고 말할 수 없다.
    구간을 알 수 없는 날(세션 없음)은 판정하지 않는다.
    """
    try:
        sess = _session(date.fromisoformat(day), calendar)
    except ValueError:
        sess = None
    if sess is None:
        return []
    sql = ("SELECT * FROM abu_positions WHERE opened_day<=? AND opened_at IS NOT NULL "
           "AND (closed_at IS NULL OR closed_at>=?)" + (" AND strategy=?" if strategy else "") + " ORDER BY id")
    out = []
    for p in db.execute(sql, (day, sess.open_ts, *((strategy,) if strategy else ()))):
        start = max(p["opened_at"], sess.open_ts)
        end = min(p["closed_at"] if p["closed_at"] is not None else sess.close_ts, sess.close_ts)
        if start >= end:
            continue
        valid = [r[0] for r in db.execute(
            f"SELECT received_at FROM abu_quotes WHERE ticker=? AND valid=1 AND {NOT_PREOPEN} "
            "AND received_at BETWEEN ? AND ?", (p["ticker"], start, end))]
        pts = [start] + sorted(valid) + [end]
        worst = max(b - a for a, b in zip(pts, pts[1:]))
        if worst > GAP_MAX_SEC:
            out.append({"strategy": p["strategy"], "ticker": p["ticker"], "position_id": p["id"],
                        "start": start, "end": end, "seconds": worst})
    return out


def _jump_unconfirmed(db, p, day: str) -> bool:
    """마지막 유효가 뒤에 확인하지 못한 급변 시세가 있는가: 그 유효가는 그날의 평가 근거가 될 수 없다."""
    return db.execute("SELECT 1 FROM abu_system_events WHERE kind='JUMP_CONFIRM_DEFERRED' AND at>=? "
                      "AND json_extract(details_json,'$.position_id')=? AND json_extract(details_json,'$.day')=? LIMIT 1",
                      (p["last_valid_at"], p["id"], day)).fetchone() is not None


# ── 일 마감 ──────────────────────────────────────────────────
def close_day(db, session_day: str, now: float, *, late: bool = False, calendar=None) -> list[dict]:
    """전략별 abu_daily_perf 한 행. 이미 있으면 쓰지 않고 기존 행을 돌려준다. late 면 항상 INCOMPLETE."""
    out = []
    for strat in _strategies(db):
        row = db.execute("SELECT * FROM abu_daily_perf WHERE strategy=? AND day=?", (strat, session_day)).fetchone()
        if row is not None:
            out.append(dict(row))
            continue
        cash = Decimal(db.execute("SELECT cash FROM abu_sleeves WHERE strategy=?", (strat,)).fetchone()["cash"])
        open_value, unpriced = Decimal(0), 0
        for p in db.execute("SELECT * FROM abu_positions WHERE strategy=? AND state!='CLOSED' AND opened_day<=?",
                            (strat, session_day)):
            if priced_on(p, session_day) and not _jump_unconfirmed(db, p, session_day):
                open_value += p["qty"] * Decimal(p["last_valid_price"])
            else:
                unpriced += 1                       # 평가가 없는 포지션은 0 도 진입가도 대입하지 않는다
        gaps = len(stop_watch_gaps(db, session_day, strat, calendar))
        tr = trades(db, strat)
        entries = sum(1 for t in tr if t["opened_day"] <= session_day)
        closed = sum(1 for t in tr if t["closed"] and t["closed_at"] is not None
                     and ny_date(t["closed_at"]).isoformat() <= session_day)
        rec = {"strategy": strat, "day": session_day, "equity": _m(cash + open_value), "cash": _m(cash),
               "open_value": _m(open_value), "unpriced": unpriced, "entries": entries, "closed": closed,
               "status": "INCOMPLETE" if (unpriced or late or gaps) else "COMPLETE", "created_at": now}
        db.execute("INSERT INTO abu_daily_perf(strategy,day,equity,cash,open_value,unpriced,entries,closed,status,"
                   "created_at) VALUES(:strategy,:day,:equity,:cash,:open_value,:unpriced,:entries,:closed,"
                   ":status,:created_at)", rec)
        out.append(rec)
    return out


# ── 지표 ─────────────────────────────────────────────────────
def _r(price, entry, stop):
    risk = float(entry) - float(stop)
    return None if risk <= 0 else (float(price) - float(entry)) / risk


def _avg(xs):
    return sum(xs) / len(xs) if xs else None


def _p95(xs):
    if not xs:
        return None
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(0.95 * len(xs) + 0.999999) - 1)]


def metrics(db, strategy: str, day: str | None = None, calendar=None) -> dict:
    """day: 평가 기준일 (기본 = 그 전략의 최신 abu_daily_perf 날, 장중이면 호출 측이 오늘 세션을 넘긴다)."""
    sl = db.execute("SELECT initial_cash FROM abu_sleeves WHERE strategy=?", (strategy,)).fetchone()
    initial = float(Decimal(sl["initial_cash"])) if sl else None
    days = [dict(r) for r in db.execute("SELECT day,equity,status FROM abu_daily_perf WHERE strategy=? ORDER BY day",
                                        (strategy,))]
    if day is None and days:
        day = days[-1]["day"]
    sessions_missed = (len([d for d in _sessions_between(days[0]["day"], day, calendar)
                            if d not in {x["day"] for x in days}]) if days and day else 0)
    complete = [float(d["equity"]) for d in days if d["status"] == "COMPLETE" and d["equity"] is not None]
    n_incomplete = sum(1 for d in days if d["status"] != "COMPLETE")
    cum = (complete[-1] - initial) / initial if complete and initial else None
    peak, mdd = initial, 0.0                       # 고점은 초기 자금에서 시작한다
    for e in complete:
        peak = e if peak is None else max(peak, e)
        if peak > 0:
            mdd = max(mdd, (peak - e) / peak)

    tr = trades(db, strategy)
    closed = [t for t in tr if t["closed"] and t["exit"] is not None]
    pending = [t for t in tr if t["pending_buy"]]       # 열린 BUY 때문에만 미확정: 마지막 시세로 R 을 만들지 않는다
    opened = [t for t in tr if not t["closed"] and not t["pending_buy"]]
    pnls = [t["proceeds"] - t["cost"] for t in closed]
    gain, loss = sum(x for x in pnls if x > 0), -sum(x for x in pnls if x < 0)
    r_closed = [x for x in (_r(t["exit"], t["entry"], t["stop"]) for t in closed) if x is not None]
    priced = [t for t in opened if priced_on({"last_valid_price": t["last_price"],
                                              "last_valid_at": t["last_valid_at"]}, day)]
    r_open = [x for x in (_r(t["last_price"], t["entry"], t["stop"]) for t in priced) if x is not None]
    missing = sum(1 for p in db.execute("SELECT last_valid_price, last_valid_at FROM abu_positions "
                                        "WHERE strategy=? AND state!='CLOSED'", (strategy,)) if not priced_on(p, day))

    cyc = _cycles(db, strategy, calendar)
    started = [c for c in cyc if c["started"]]
    observed = [c for c in started if not c["unobserved"]]
    unobs = sum(1 for c in cyc if c["unobserved_any"])
    fill_den = len(observed)

    state, _held = sleeve_inputs(db, strategy, priced=lambda p: priced_on(p, day)) if sl else (None, None)
    entry_heat = current_heat = None
    heat_status = None
    if state is not None and state.equity > 0:
        entry_heat = state.entry_heat_usd / state.equity
        if state.unpriced or state.current_heat_usd is None:
            heat_status = "UNPRICED"
        else:
            current_heat = state.current_heat_usd / state.equity

    q_all = db.execute(f"SELECT COUNT(*) FROM abu_quotes WHERE {NOT_PREOPEN}").fetchone()[0]
    q_bad = db.execute(f"SELECT COUNT(*) FROM abu_quotes WHERE valid=0 AND {NOT_PREOPEN}").fetchone()[0]
    lag = [r[0] for r in db.execute(f"SELECT received_at - as_of FROM abu_quotes WHERE valid=1 AND as_of IS NOT NULL "
                                    f"AND {NOT_PREOPEN}")]
    out = {
        "strategy": strategy, "cum_return": cum, "mdd": mdd if complete else None,
        "mdd_status": f"INCOMPLETE_DAYS:{n_incomplete}" if n_incomplete else None,
        "pf_closed": float(gain / loss) if closed and loss > 0 else None,
        "avg_r_closed": _avg(r_closed), "avg_r_incl_open": _avg(r_closed + r_open),
        "avg_r_unpriced_excluded": len(opened) - len(priced),
        "mdd_excluded_days": n_incomplete, "mdd_missed_days": sessions_missed, "missing_data": missing,
        "r_pending_cycles": len(pending),
        "entries": len(tr), "closed": len(closed),
        "fill_rate": sum(1 for c in observed if c["filled"]) / fill_den if fill_den else None,
        "unobserved": unobs,
        "observation_gap_rate": unobs / (fill_den + unobs) if fill_den + unobs else None,
        "entry_heat": entry_heat, "current_heat": current_heat,
        "quote_invalid_rate": q_bad / q_all if q_all else None,
        "quote_freshness_p95_sec": _p95(lag),
    }
    if heat_status:
        out["current_heat_status"] = heat_status
    return out


def milestones(db, strategy: str) -> dict:
    n = db.execute("SELECT COUNT(DISTINCT day) FROM abu_daily_perf WHERE strategy=?", (strategy,)).fetchone()[0]
    tr = trades(db, strategy)
    entries, closed = len(tr), sum(1 for t in tr if t["closed"])
    # 진입 40건은 운영 마일스톤일 뿐 전략 성과 검증 완료가 아니다. 청산 40건과 따로 센다 (I9 결정).
    return {"trading_days": n, "reached": [d for d in MILESTONE_DAYS if n >= d], "entries_40": entries >= 40,
            "closed": closed, "closed_40": closed >= 40,
            "verdict": "NOT_RECOMMENDED", "b01": "NEED_MORE_DATA", "live_approval": False}


# ── 운영 보고 ────────────────────────────────────────────────
def _sessions_between(lo: str, hi: str, calendar=None) -> list[str]:
    """lo < 세션일 < hi (calendar 가 없으면 기본 거래 달력)."""
    d, end, out = date.fromisoformat(lo) + timedelta(days=1), date.fromisoformat(hi), []
    while d < end:
        if _session(d, calendar) is not None:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def _prev_session(day: str, calendar=None) -> str | None:
    d = date.fromisoformat(day)
    for i in range(1, 11):
        if _session(d - timedelta(days=i), calendar) is not None:
            return (d - timedelta(days=i)).isoformat()
    return None


def _plan_basis(db, session_day: str, strats: list[str], calendar=None) -> list[str]:
    """그날 계획의 근거: 신호일 수집 상태와 전략별 판단 verdict 건수."""
    row = db.execute("SELECT DISTINCT s.session_day FROM abu_decisions d JOIN abu_signals s ON s.id=d.signal_id "
                     "WHERE d.session_day=? ORDER BY s.session_day DESC LIMIT 1", (session_day,)).fetchone()
    sig_day = row[0] if row else _prev_session(session_day, calendar)
    st = db.execute("SELECT status FROM abu_signal_days WHERE session_day=?", (sig_day,)).fetchone() if sig_day else None
    lines = [f"신호일 {sig_day or '불명'} {st['status'] if st else '기록 없음'}"]
    for s in strats:
        cnt = db.execute("SELECT verdict, COUNT(*) n FROM abu_decisions WHERE strategy=? AND session_day=? "
                         "GROUP BY verdict ORDER BY verdict='PLANNED' DESC, verdict", (s, session_day)).fetchall()
        lines.append(f"{s} " + (", ".join(f"{r['verdict']} {r['n']}" for r in cnt) or "판단 없음"))
        heat = db.execute("SELECT COUNT(*) FROM abu_decisions WHERE strategy=? AND session_day=? "
                          "AND verdict='SIZE_ZERO' AND reasons LIKE '%HEAT%'", (s, session_day)).fetchone()[0]
        if heat:
            # Heat 한도로 신규 매수가 막힌 것은 정상 정책 결과다 (I9 결정: 한도 완화·강제 청산 없음).
            lines.append(f"{s} Heat 한도 제한 {heat}건 (정상 정책 결과)")
    return lines


def _skipped_days(db, session_day: str, calendar=None) -> list[str]:
    """직전 보고일과 이 날 사이에 abu_daily_perf 행이 없는 세션일."""
    last = db.execute("SELECT MAX(day) FROM abu_daily_perf WHERE day<?", (session_day,)).fetchone()[0]
    if last is None:
        return []
    have = {r[0] for r in db.execute("SELECT DISTINCT day FROM abu_daily_perf WHERE day>? AND day<?",
                                     (last, session_day))}
    return [d for d in _sessions_between(last, session_day, calendar) if d not in have]


def _pct(x) -> str:
    return "불명" if x is None else f"{x * 100:.2f}%"


def _num(x, nd=2) -> str:
    return "불명" if x is None else f"{x:.{nd}f}"


def _cycle_summary(db, session_day: str, calendar=None) -> str:
    cyc = [c for c in _cycles(db, None, calendar) if c["day"] == session_day]
    # 시작 전 종료(SKIPPED_OPEN 등)는 7% 종료만 센다
    ended = [c for c in cyc if c["ended"] and (c["started"] or c["end_reason"] in PRESTART_END)]
    reasons: dict[str, int] = {}
    for c in ended:
        reasons[c["end_reason"]] = reasons.get(c["end_reason"], 0) + 1
    chase = reasons.get("CHASE_7PCT", 0) + reasons.get("CHASE_7PCT_PREOPEN", 0)
    late = db.execute("SELECT COUNT(*) FROM abu_positions WHERE exit_reason='STOP_LATE_FILL' AND closed_at>=? "
                      "AND closed_at<?", _day_range(session_day)).fetchone()[0]
    body = ", ".join(f"{k}: {v}" for k, v in sorted(reasons.items()))
    return (f"매수 사이클: 시작 {sum(1 for c in cyc if c['started'])}, 재주문 {sum(c['replaces'] for c in cyc)}, "
            f"종료 사유 {{{body}}}, 7% 종료 {chase}, "
            f"미확정 주문 {sum(c['unresolved'] for c in cyc)}, 늦은 체결 로트 {late}, "
            f"장전 7% 종료 {reasons.get('CHASE_7PCT_PREOPEN', 0)}, 장전 미확인 {reasons.get('PREOPEN_UNVERIFIED', 0)}")


def daily_report(db, session_day: str, *, late: bool = False, high_verified: bool | None = None,
                 calendar=None) -> str:
    lo, hi = _day_range(session_day)
    strats = _strategies(db)
    perf = {r["strategy"]: dict(r) for r in db.execute("SELECT * FROM abu_daily_perf WHERE day=?", (session_day,))}
    unobserved = db.execute(
        "SELECT COUNT(*) FROM abu_orders WHERE side='BUY' AND session_day=? AND state IN (?,?)",
        (session_day, *UNOBSERVED_STATES)).fetchone()[0]
    unobserved += sum(1 for c in _cycles(db, None, calendar) if c["day"] == session_day and c["gap_unobserved"])
    urgent = db.execute("SELECT COUNT(*) FROM abu_system_events WHERE level='URGENT' AND at>=? AND at<?",
                        (lo, hi)).fetchone()[0]
    gaps = stop_watch_gaps(db, session_day, None, calendar)
    if high_verified is None:                       # 직접 호출 전용 폴백. 엔진은 설정에서 계산한 값을 넘긴다
        high_verified = "USA20101_HIGH_SCOPE" in Settings.from_env().verified_contracts
    flagged = (late or unobserved > 0 or urgent > 0 or bool(gaps)
               or any(s not in perf or perf[s]["status"] != "COMPLETE" for s in strats))

    lines = ([LATE_MARK] if late else []) + ([FLAG_LINE] if flagged else [])
    lines.append(f"[자동매수 SHADOW 일일 보고] {session_day}")
    skipped = _skipped_days(db, session_day, calendar)
    if skipped:
        lines.append(f"누락 거래일: {', '.join(skipped)} ({len(skipped)}일) — 정상 거래일·손익 0 으로 보지 않는다")
    lines += ["", "■ 계획 근거", *_plan_basis(db, session_day, strats, calendar)]
    lines += ["", "■ 장전 검사 한계", PREOPEN_LIMIT] + ([] if high_verified else [HIGH_UNVERIFIED])

    q = [dict(r) for r in db.execute("SELECT ticker, valid, received_at, as_of FROM abu_quotes "
                                     f"WHERE received_at>=? AND received_at<? AND {NOT_PREOPEN}", (lo, hi))]
    lag = [r["received_at"] - r["as_of"] for r in q if r["valid"] and r["as_of"] is not None]
    lines += ["", "■ 감시",
              f"종목 {len({r['ticker'] for r in q})}개, 정상 시세 {sum(1 for r in q if r['valid'])}건, "
              f"누락·무효 {sum(1 for r in q if not r['valid'])}건, 최대 지연 {_num(max(lag) if lag else None, 0)}초",
              f"손절 감시 공백: {len(gaps)}건" + (f" [{', '.join(sorted({g['ticker'] for g in gaps}))}]" if gaps else "")]

    ords = db.execute("SELECT side, state, COUNT(*) n FROM abu_orders WHERE session_day=? GROUP BY side, state",
                      (session_day,)).fetchall()
    lines += ["", "■ 주문", ", ".join(f"{r['side']} {r['state']} {r['n']}" for r in ords) or "주문 없음",
              _cycle_summary(db, session_day, calendar)]
    if unobserved:
        lines.append(f"⚠ 미관측 매수 {unobserved}건 (체결 여부 불명)")

    pos = db.execute("SELECT state, COUNT(*) n FROM abu_positions WHERE state!='CLOSED' GROUP BY state").fetchall()
    stops = db.execute("SELECT COUNT(*) FROM abu_positions WHERE exit_reason IS NOT NULL AND closed_at>=? "
                       "AND closed_at<?", (lo, hi)).fetchone()[0]
    lines += ["", "■ 포지션·손절",
              ", ".join(f"{r['state']} {r['n']}" for r in pos) or "보유 포지션 없음",
              f"당일 손절 청산 {stops}건"]

    api: dict = {}
    for r in db.execute("SELECT minute, api_id, outcome, n FROM abu_api_calls"):
        t = datetime.strptime(r["minute"], "%Y-%m-%dT%H:%M").replace(tzinfo=timezone.utc)
        if lo <= t.timestamp() < hi:
            api[(r["api_id"], r["outcome"])] = api.get((r["api_id"], r["outcome"]), 0) + r["n"]
    n429 = sum(n for (_, o), n in api.items() if o == "http_429")
    lines += ["", "■ API", ", ".join(f"{a}/{o} {n}" for (a, o), n in sorted(api.items())) or "호출 기록 없음",
              f"429 {n429}건"]

    ev = db.execute("SELECT level, kind, COUNT(*) n FROM abu_system_events WHERE at>=? AND at<? AND kind!='DAILY_REPORT' "
                    "GROUP BY level, kind ORDER BY level, kind", (lo, hi)).fetchall()
    lines += ["", "■ 오류·이벤트", ", ".join(f"{r['level']} {r['kind']} {r['n']}" for r in ev) or "이벤트 없음"]

    for s in strats:
        m, ms, p = metrics(db, s, day=session_day, calendar=calendar), milestones(db, s), perf.get(s)
        day_txt = ("기록 없음(불명)" if p is None
                   else "{} 자산 {} 미평가 {}".format(p["status"], p["equity"], p["unpriced"]))
        if any(g["strategy"] == s for g in gaps):
            day_txt += f" — {INSUFFICIENT} (손절 감시 공백)"
        lines += ["", f"■ {s}",
                  f"일 평가: {day_txt}",
                  f"누적수익률 {_pct(m['cum_return'])}, MDD {_pct(m['mdd'])}"
                  + (f" ({m['mdd_status']})" if m["mdd_status"] else "")
                  + f", MDD 제외 거래일 {m['mdd_excluded_days']}일, 데이터 누락(미평가 포지션) {m['missing_data']}건, "
                  f"누락 {m['mdd_missed_days']}일 제외"
                  + (" — 데이터 부족: 성과 확정 불가"
                     if m["mdd_excluded_days"] or m["mdd_missed_days"] or m["missing_data"] else ""),
                  f"PF(청산) {_num(m['pf_closed'])}, 평균R 청산 {_num(m['avg_r_closed'])} / 미청산 포함 "
                  f"{_num(m['avg_r_incl_open'])} (시세 없음 제외 {m['avg_r_unpriced_excluded']}, 미확정 {m['r_pending_cycles']})",
                  f"진입 {m['entries']}, 청산 {m['closed']}, 체결률 {_pct(m['fill_rate'])}, 미관측 {m['unobserved']}, "
                  f"관측공백률 {_pct(m['observation_gap_rate'])}",
                  f"Entry Heat {_pct(m['entry_heat'])}, Current Heat "
                  f"{'불명(미평가 포지션)' if m.get('current_heat_status') else _pct(m['current_heat'])}",
                  f"시세 무효율 {_pct(m['quote_invalid_rate'])}, 신선도 p95 {_num(m['quote_freshness_p95_sec'], 0)}초",
                  f"마일스톤: 거래일 {ms['trading_days']}, 도달 {ms['reached'] or '없음'}, "
                  f"진입40(운영 마일스톤) {ms['entries_40']}, 청산40 {ms['closed_40']}, "
                  f"판정 {ms['verdict']}, B01 {ms['b01']}, 실거래 승인 {ms['live_approval']}"]
    lines += ["", STOP_ASSUMPTION]
    return "\n".join(lines)


def session_reporter(db, session_day: str, now: float, *, late: bool = False,
                     high_verified: bool | None = None, calendar=None) -> None:
    """Engine 마감 단계용: 일 마감 + 보고서를 시스템 이벤트 한 건으로 남긴다 (알림 전송은 엔진 몫)."""
    close_day(db, session_day, now, late=late, calendar=calendar)
    if db.execute("SELECT 1 FROM abu_system_events WHERE kind='DAILY_REPORT' "
                  "AND json_extract(details_json,'$.day')=? LIMIT 1", (session_day,)).fetchone():
        return                                      # 그날 보고는 이미 있다 (재호출 시 중복 없음)
    Store.event(db, "INFO", "DAILY_REPORT", now, day=session_day, text=daily_report(db, session_day, late=late, high_verified=high_verified,
                                                                   calendar=calendar))
