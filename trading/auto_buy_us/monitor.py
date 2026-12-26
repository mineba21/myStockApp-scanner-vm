"""AUTO BUY MONITOR 조회 (읽기 전용). 저널을 mode=ro 로 열고 파일·테이블을 만들지 않는다.

화면 요청이 SHADOW 원장 쓰기를 막지 않게 가볍게 읽는다: 시세 전체를 훑는 `report.metrics` 는 부르지 않고, 성과는 마감 때
엔진이 만든 `abu_daily_perf` 와 일일 보고(DAILY_REPORT) 원문을 그대로 보여 준다. 값이 없으면 0 이 아니라 None(불명)이다.
"""
from __future__ import annotations

import json
import sqlite3
import time
from decimal import Decimal
from pathlib import Path

from trading.auto_buy_us import report
from trading.auto_buy_us.schema import schema_status
from trading.auto_buy_us.settings import COSTS, FILL_MODEL, HIGH_TOKEN, PREOPEN_TOKEN, STRATEGY_VERSION, Settings
from trading.auto_buy_us.store import Store

HEARTBEAT_STALE_SEC = 180
NOTICE = ("가상 매수·가상 손절 기록입니다. 실제 주문을 보내는 경로가 없습니다. 백테스트 판정 NOT_RECOMMENDED, "
          "B01 NEED_MORE_DATA 는 그대로이며 LIVE 승인이 아닙니다.")
_ORDER_COLS = ("strategy, ticker, side, kind, qty, limit_price, state, end_reason, session_day, created_at, ended_at")
_POS_COLS = ("strategy, ticker, qty, entry_price, initial_stop, state, opened_day, closed_at, exit_reason, exit_price, "
             "last_valid_price, last_valid_at")


def _rows(db, sql, args=()):
    return [dict(r) for r in db.execute(sql, args)]


def _strategy(db, s: str, calendar) -> dict:
    sl = db.execute("SELECT initial_cash, cash, realized_pnl FROM abu_sleeves WHERE strategy=?", (s,)).fetchone()
    perf = _rows(db, "SELECT day, equity, status, unpriced FROM abu_daily_perf WHERE strategy=? ORDER BY day", (s,))
    done = [p for p in perf if p["status"] == "COMPLETE" and p["equity"] is not None]
    initial = Decimal(sl["initial_cash"])
    ms = report.milestones(db, s)
    return {"strategy": s, "initial_cash": sl["initial_cash"], "cash": sl["cash"], "realized_pnl": sl["realized_pnl"],
            "last_day": perf[-1]["day"] if perf else None, "last_status": perf[-1]["status"] if perf else None,
            "last_equity": perf[-1]["equity"] if perf else None,
            "cum_return": float((Decimal(done[-1]["equity"]) - initial) / initial) if done and initial else None,
            "cum_return_day": done[-1]["day"] if done else None,      # 누적 수익률은 COMPLETE 인 날만 쓴다 (보고와 같은 규칙)
            "missed_days": len(set(report._sessions_between(perf[0]["day"], perf[-1]["day"], calendar))
                               - {p["day"] for p in perf}) if perf else 0,       # 행이 아예 없는 거래일
            "incomplete_days": len(perf) - len(done), "entries": len(report.trades(db, s)), "closed": ms["closed"],
            "trading_days": ms["trading_days"], "verdict": ms["verdict"], "b01": ms["b01"],
            "live_approval": ms["live_approval"]}


def _call_gate(s) -> dict | None:
    """공통 호출 승인기 상태. SHADOW 가 꺼져 있으면 계좌 설정을 읽지 않는다."""
    if s.mode != "SHADOW":
        return None
    from trading.auto_buy_us.market import gate_status
    try:
        return gate_status()
    except Exception as exc:
        return {"blockers": {"unreadable": f"승인기 상태를 확인할 수 없습니다 ({type(exc).__name__})."}}


def snapshot(now: float | None = None) -> dict:
    now = time.time() if now is None else now
    s = Settings.from_env()
    st = schema_status(s.journal_path)
    out = {"mode": s.mode, "mode_block": s.mode_block, "kill": s.kill, "notice": NOTICE,
           "strategy_version": STRATEGY_VERSION, "fill_model": FILL_MODEL, "costs": COSTS,
           "journal_configured": bool(s.journal_path), "schema_ready": st["schema_ready"],
           "schema_version": st["schema_version"], "schema_error": st["schema_error"],
           "preopen_verified": PREOPEN_TOKEN in s.verified_contracts,
           "high_verified": HIGH_TOKEN in s.verified_contracts, "call_gate": _call_gate(s), "ready": False}
    if not st["schema_ready"]:
        return out
    db = sqlite3.connect(Path(s.journal_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
    db.row_factory = sqlite3.Row
    try:
        db.execute("BEGIN")
        rt = {k: Store.get_runtime(db, k) for k in ("heartbeat", "recovery_hold", "consecutive_errors", "auth_state",
                                                    "api_cooldown_until", "last_report_day")}
        hb = rt["heartbeat"]
        day = db.execute("SELECT MAX(session_day) FROM abu_decisions").fetchone()[0]
        rep = db.execute("SELECT at, details_json FROM abu_system_events WHERE kind='DAILY_REPORT' "
                         "ORDER BY id DESC LIMIT 1").fetchone()
        out.update({
            "ready": True, "heartbeat": hb, "heartbeat_age_sec": None if hb is None else now - hb,
            "heartbeat_stale": s.mode == "SHADOW" and (hb is None or now - hb > HEARTBEAT_STALE_SEC),
            "recovery_hold": rt["recovery_hold"], "consecutive_errors": rt["consecutive_errors"] or 0,
            "auth_open": bool((rt["auth_state"] or {}).get("open")),
            "api_cooldown_until": rt["api_cooldown_until"], "last_report_day": rt["last_report_day"],
            "non_shadow_orders": db.execute("SELECT COUNT(*) FROM abu_orders WHERE executor!='SHADOW'").fetchone()[0],
            "signal_days": _rows(db, "SELECT session_day, status FROM abu_signal_days ORDER BY session_day DESC LIMIT 5"),
            "strategies": [_strategy(db, x, (s.extra_closed_dates, s.extra_early_close_dates))
                           for x in report._strategies(db)],
            "plan_day": day,
            "decisions": _rows(db, "SELECT strategy, verdict, COUNT(*) n FROM abu_decisions WHERE session_day=? "
                                   "GROUP BY strategy, verdict ORDER BY strategy, verdict", (day,)),
            "positions": _rows(db, f"SELECT {_POS_COLS} FROM abu_positions WHERE state!='CLOSED' ORDER BY strategy, ticker"),
            "closed_positions": _rows(db, f"SELECT {_POS_COLS} FROM abu_positions WHERE state='CLOSED' "
                                          "ORDER BY closed_at DESC LIMIT 20"),
            "orders": _rows(db, f"SELECT {_ORDER_COLS} FROM abu_orders ORDER BY id DESC LIMIT 40"),
            "events": _rows(db, "SELECT at, level, kind, details_json FROM abu_system_events WHERE level!='INFO' "
                                "ORDER BY id DESC LIMIT 20"),
            "report": None if rep is None else {"at": rep["at"], **json.loads(rep["details_json"] or "{}")},
        })
        return out
    finally:
        db.close()
