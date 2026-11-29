"""일별 성과·지표·마일스톤·운영 보고. 미완료·미관측 데이터는 정상 결과처럼 보이지 않게 표시한다.

저널 테이블만 읽고 쓰며(abu_daily_perf 한 행, abu_system_events 한 행) 네트워크·알림은 부르지 않는다.
"""
from __future__ import annotations

import json
from datetime import date, datetime, time as dtime, timedelta, timezone
from decimal import ROUND_HALF_EVEN, Decimal

from trading.auto_buy_us.ledger import sleeve_inputs
from trading.auto_buy_us.settings import STRATEGIES
from trading.auto_buy_us.sizing import unit_cost, unit_proceeds
from trading.auto_buy_us.store import Store
from trading.auto_stop.us_calendar import NEW_YORK, ny_date, session_for

MILESTONE_DAYS = (5, 20, 60, 120)
UNOBSERVED_STATES = ("EXPIRED_UNOBSERVED", "NOT_STARTED")
FLAG_LINE = "⚠ 미완료 데이터 포함"
CENT = Decimal("0.01")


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


# ── 일 마감 ──────────────────────────────────────────────────
def close_day(db, session_day: str, now: float) -> list[dict]:
    """전략별 abu_daily_perf 한 행. 이미 있으면 쓰지 않고 기존 행을 돌려준다."""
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
            if priced_on(p, session_day):
                open_value += p["qty"] * Decimal(p["last_valid_price"])
            else:
                unpriced += 1                       # 평가가 없는 포지션은 0 도 진입가도 대입하지 않는다
        entries = db.execute("SELECT COUNT(*) FROM abu_positions WHERE strategy=? AND opened_day<=?",
                             (strat, session_day)).fetchone()[0]
        closed = sum(1 for r in db.execute("SELECT closed_at FROM abu_positions WHERE strategy=? AND state='CLOSED'",
                                           (strat,))
                     if r["closed_at"] is not None and ny_date(r["closed_at"]).isoformat() <= session_day)
        rec = {"strategy": strat, "day": session_day, "equity": _m(cash + open_value), "cash": _m(cash),
               "open_value": _m(open_value), "unpriced": unpriced, "entries": entries, "closed": closed,
               "status": "INCOMPLETE" if unpriced else "COMPLETE", "created_at": now}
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


def metrics(db, strategy: str, day: str | None = None) -> dict:
    """day: 평가 기준일 (기본 = 그 전략의 최신 abu_daily_perf 날, 장중이면 호출 측이 오늘 세션을 넘긴다)."""
    sl = db.execute("SELECT initial_cash FROM abu_sleeves WHERE strategy=?", (strategy,)).fetchone()
    initial = float(Decimal(sl["initial_cash"])) if sl else None
    days = [dict(r) for r in db.execute("SELECT day,equity,status FROM abu_daily_perf WHERE strategy=? ORDER BY day",
                                        (strategy,))]
    if day is None and days:
        day = days[-1]["day"]
    complete = [float(d["equity"]) for d in days if d["status"] == "COMPLETE" and d["equity"] is not None]
    n_incomplete = sum(1 for d in days if d["status"] != "COMPLETE")
    cum = (complete[-1] - initial) / initial if complete and initial else None
    peak, mdd = initial, 0.0                       # 고점은 초기 자금에서 시작한다
    for e in complete:
        peak = e if peak is None else max(peak, e)
        if peak > 0:
            mdd = max(mdd, (peak - e) / peak)

    positions = [dict(r) for r in db.execute("SELECT * FROM abu_positions WHERE strategy=?", (strategy,))]
    closed = [p for p in positions if p["state"] == "CLOSED" and p["exit_price"] is not None]
    opened = [p for p in positions if p["state"] != "CLOSED"]
    pnls = [p["qty"] * unit_proceeds(p["exit_price"]) - p["qty"] * unit_cost(p["entry_price"]) for p in closed]
    gain, loss = sum(x for x in pnls if x > 0), -sum(x for x in pnls if x < 0)
    r_closed = [x for x in (_r(p["exit_price"], p["entry_price"], p["initial_stop"]) for p in closed) if x is not None]
    priced = [p for p in opened if priced_on(p, day)]
    r_open = [x for x in (_r(p["last_valid_price"], p["entry_price"], p["initial_stop"]) for p in priced)
              if x is not None]

    cnt = {r[0]: r[1] for r in db.execute(
        "SELECT state, COUNT(*) FROM abu_orders WHERE strategy=? AND side='BUY' GROUP BY state", (strategy,))}
    filled, expired = cnt.get("FILLED", 0), cnt.get("EXPIRED", 0)
    unobs = sum(cnt.get(s, 0) for s in UNOBSERVED_STATES)

    state, _held = sleeve_inputs(db, strategy, priced=lambda p: priced_on(p, day)) if sl else (None, None)
    entry_heat = current_heat = None
    heat_status = None
    if state is not None and state.equity > 0:
        entry_heat = state.entry_heat_usd / state.equity
        if state.unpriced or state.current_heat_usd is None:
            heat_status = "UNPRICED"
        else:
            current_heat = state.current_heat_usd / state.equity

    q_all = db.execute("SELECT COUNT(*) FROM abu_quotes").fetchone()[0]
    q_bad = db.execute("SELECT COUNT(*) FROM abu_quotes WHERE valid=0").fetchone()[0]
    lag = [r[0] for r in db.execute("SELECT received_at - as_of FROM abu_quotes WHERE valid=1 AND as_of IS NOT NULL")]
    out = {
        "strategy": strategy, "cum_return": cum, "mdd": mdd if complete else None,
        "mdd_status": f"INCOMPLETE_DAYS:{n_incomplete}" if n_incomplete else None,
        "pf_closed": gain / loss if closed and loss > 0 else None,
        "avg_r_closed": _avg(r_closed), "avg_r_incl_open": _avg(r_closed + r_open),
        "avg_r_unpriced_excluded": len(opened) - len(priced),
        "entries": len(positions), "closed": len(closed),
        "fill_rate": filled / (filled + expired) if filled + expired else None,
        "unobserved": unobs,
        "observation_gap_rate": unobs / (filled + expired + unobs) if filled + expired + unobs else None,
        "entry_heat": entry_heat, "current_heat": current_heat,
        "quote_invalid_rate": q_bad / q_all if q_all else None,
        "quote_freshness_p95_sec": _p95(lag),
    }
    if heat_status:
        out["current_heat_status"] = heat_status
    return out


def milestones(db, strategy: str) -> dict:
    n = db.execute("SELECT COUNT(DISTINCT day) FROM abu_daily_perf WHERE strategy=?", (strategy,)).fetchone()[0]
    entries = db.execute("SELECT COUNT(*) FROM abu_positions WHERE strategy=?", (strategy,)).fetchone()[0]
    closed = db.execute("SELECT COUNT(*) FROM abu_positions WHERE strategy=? AND state='CLOSED'",
                        (strategy,)).fetchone()[0]
    # 진입 40건은 운영 마일스톤일 뿐 전략 성과 검증 완료가 아니다. 청산 40건과 따로 센다 (I9 결정).
    return {"trading_days": n, "reached": [d for d in MILESTONE_DAYS if n >= d], "entries_40": entries >= 40,
            "closed": closed, "closed_40": closed >= 40,
            "verdict": "NOT_RECOMMENDED", "b01": "NEED_MORE_DATA", "live_approval": False}


# ── 운영 보고 ────────────────────────────────────────────────
def _sessions_between(lo: str, hi: str) -> list[str]:
    """lo < 세션일 < hi (기본 거래 달력, 추가 휴장일 env 는 모름)."""
    d, end, out = date.fromisoformat(lo) + timedelta(days=1), date.fromisoformat(hi), []
    while d < end:
        if session_for(d) is not None:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def _prev_session(day: str) -> str | None:
    d = date.fromisoformat(day)
    for i in range(1, 11):
        if session_for(d - timedelta(days=i)) is not None:
            return (d - timedelta(days=i)).isoformat()
    return None


def _plan_basis(db, session_day: str, strats: list[str]) -> list[str]:
    """그날 계획의 근거: 신호일 수집 상태와 전략별 판단 verdict 건수."""
    row = db.execute("SELECT DISTINCT s.session_day FROM abu_decisions d JOIN abu_signals s ON s.id=d.signal_id "
                     "WHERE d.session_day=? ORDER BY s.session_day DESC LIMIT 1", (session_day,)).fetchone()
    sig_day = row[0] if row else _prev_session(session_day)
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


def _skipped_days(db, session_day: str) -> list[str]:
    """직전 보고일과 이 날 사이에 abu_daily_perf 행이 없는 세션일."""
    last = db.execute("SELECT MAX(day) FROM abu_daily_perf WHERE day<?", (session_day,)).fetchone()[0]
    if last is None:
        return []
    have = {r[0] for r in db.execute("SELECT DISTINCT day FROM abu_daily_perf WHERE day>? AND day<?",
                                     (last, session_day))}
    return [d for d in _sessions_between(last, session_day) if d not in have]


def _pct(x) -> str:
    return "불명" if x is None else f"{x * 100:.2f}%"


def _num(x, nd=2) -> str:
    return "불명" if x is None else f"{x:.{nd}f}"


def daily_report(db, session_day: str) -> str:
    lo, hi = _day_range(session_day)
    strats = _strategies(db)
    perf = {r["strategy"]: dict(r) for r in db.execute("SELECT * FROM abu_daily_perf WHERE day=?", (session_day,))}
    unobserved = db.execute(
        "SELECT COUNT(*) FROM abu_orders WHERE side='BUY' AND session_day=? AND state IN (?,?)",
        (session_day, *UNOBSERVED_STATES)).fetchone()[0]
    urgent = db.execute("SELECT COUNT(*) FROM abu_system_events WHERE level='URGENT' AND at>=? AND at<?",
                        (lo, hi)).fetchone()[0]
    flagged = (unobserved > 0 or urgent > 0
               or any(s not in perf or perf[s]["status"] != "COMPLETE" for s in strats))

    lines = [FLAG_LINE] if flagged else []
    lines.append(f"[자동매수 SHADOW 일일 보고] {session_day}")
    skipped = _skipped_days(db, session_day)
    if skipped:
        lines.append("보고 누락: " + ", ".join(skipped))
    lines += ["", "■ 계획 근거", *_plan_basis(db, session_day, strats)]

    q = [dict(r) for r in db.execute("SELECT ticker, valid, received_at, as_of FROM abu_quotes "
                                     "WHERE received_at>=? AND received_at<?", (lo, hi))]
    lag = [r["received_at"] - r["as_of"] for r in q if r["valid"] and r["as_of"] is not None]
    lines += ["", "■ 감시",
              f"종목 {len({r['ticker'] for r in q})}개, 정상 시세 {sum(1 for r in q if r['valid'])}건, "
              f"누락·무효 {sum(1 for r in q if not r['valid'])}건, 최대 지연 {_num(max(lag) if lag else None, 0)}초"]

    ords = db.execute("SELECT side, state, COUNT(*) n FROM abu_orders WHERE session_day=? GROUP BY side, state",
                      (session_day,)).fetchall()
    lines += ["", "■ 주문", ", ".join(f"{r['side']} {r['state']} {r['n']}" for r in ords) or "주문 없음"]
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
        m, ms, p = metrics(db, s, day=session_day), milestones(db, s), perf.get(s)
        day_txt = ("기록 없음(불명)" if p is None
                   else "{} 자산 {} 미평가 {}".format(p["status"], p["equity"], p["unpriced"]))
        lines += ["", f"■ {s}",
                  f"일 평가: {day_txt}",
                  f"누적수익률 {_pct(m['cum_return'])}, MDD {_pct(m['mdd'])}"
                  + (f" ({m['mdd_status']})" if m["mdd_status"] else ""),
                  f"PF(청산) {_num(m['pf_closed'])}, 평균R 청산 {_num(m['avg_r_closed'])} / 미청산 포함 "
                  f"{_num(m['avg_r_incl_open'])} (시세 없음 제외 {m['avg_r_unpriced_excluded']})",
                  f"진입 {m['entries']}, 청산 {m['closed']}, 체결률 {_pct(m['fill_rate'])}, 미관측 {m['unobserved']}, "
                  f"관측공백률 {_pct(m['observation_gap_rate'])}",
                  f"Entry Heat {_pct(m['entry_heat'])}, Current Heat "
                  f"{'불명(미평가 포지션)' if m.get('current_heat_status') else _pct(m['current_heat'])}",
                  f"시세 무효율 {_pct(m['quote_invalid_rate'])}, 신선도 p95 {_num(m['quote_freshness_p95_sec'], 0)}초",
                  f"마일스톤: 거래일 {ms['trading_days']}, 도달 {ms['reached'] or '없음'}, "
                  f"진입40(운영 마일스톤) {ms['entries_40']}, 청산40 {ms['closed_40']}, "
                  f"판정 {ms['verdict']}, B01 {ms['b01']}, 실거래 승인 {ms['live_approval']}"]
    return "\n".join(lines)


def session_reporter(db, session_day: str, now: float) -> None:
    """Engine 마감 단계용: 일 마감 + 보고서를 시스템 이벤트 한 건으로 남긴다 (알림 전송은 엔진 몫)."""
    close_day(db, session_day, now)
    if db.execute("SELECT 1 FROM abu_system_events WHERE kind='DAILY_REPORT' "
                  "AND json_extract(details_json,'$.day')=? LIMIT 1", (session_day,)).fetchone():
        return                                      # 그날 보고는 이미 있다 (재호출 시 중복 없음)
    Store.event(db, "INFO", "DAILY_REPORT", now, day=session_day, text=daily_report(db, session_day))
