"""자동매수 SHADOW 성과·운영 보고 (Task 12): 불완전·미관측 데이터를 정상 결과로 내지 않는다."""
import json
from datetime import date, datetime
from decimal import Decimal

import pytest

from tests.auto_buy_us_fakes import ny_ts
from trading.auto_buy_us import ledger, report
from trading.auto_buy_us.market import AccountSnapshot
from trading.auto_buy_us.schema import upgrade_journal
from trading.auto_buy_us.store import Store

DAY = "2026-11-24"
NOW = ny_ts(2026, 11, 24, 17, 0)
PRICED = ny_ts(2026, 11, 24, 15, 59)
STALE = ny_ts(2026, 11, 23, 15, 59)


@pytest.fixture
def store(tmp_path):
    p = str(tmp_path / "j.sqlite")
    upgrade_journal(p, allow_create=True)
    s = Store(p)
    with s.tx() as db:
        ledger.init_sleeves(db, AccountSnapshot(at=1.0, net_asset_usd=Decimal("50000"),
                                                orderable_cash_usd=Decimal("1000"), holdings_count=0,
                                                complete=True, reason=None), 1.0)
    return s


def pos(db, strategy="B00", ticker="AAA", qty=10, entry="100", stop="90", last=None, last_at=None,
        state="OPEN", exit_price=None, opened_day="2026-11-23", closed_at=None):
    db.execute("INSERT INTO abu_positions(strategy,ticker,exchange,qty,entry_price,initial_stop,state,opened_at,"
               "opened_day,closed_at,exit_price,last_valid_price,last_valid_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
               (strategy, ticker, "NAS", qty, entry, stop, state, 1.0, opened_day, closed_at, exit_price, last,
                last_at))


def buy(db, state, ticker="AAA", strategy="B00", day=DAY):
    db.execute("INSERT INTO abu_orders(strategy,side,kind,ticker,exchange,qty,limit_price,state,executor,created_at,"
               "session_day) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
               (strategy, "BUY", "ENTRY", ticker, "NAS", 1, "10", state, "SHADOW", 1.0, day))


def perf(db, strategy, day, equity, status="COMPLETE"):
    db.execute("INSERT INTO abu_daily_perf(strategy,day,equity,cash,open_value,unpriced,entries,closed,status,"
               "created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
               (strategy, day, equity, "0", "0", 0 if status == "COMPLETE" else 1, 0, 0, status, 1.0))


def test_unpriced_day_incomplete(store):
    with store.tx() as db:
        pos(db, ticker="OLD", last="120", last_at=STALE)        # 전일 시세
        pos(db, ticker="NEW", last="110", last_at=PRICED)
        rows = report.close_day(db, DAY, NOW)
    b00 = next(r for r in rows if r["strategy"] == "B00")
    assert b00["status"] == "INCOMPLETE" and b00["unpriced"] == 1
    assert Decimal(b00["open_value"]) == Decimal("1100.00")     # 전일 포지션은 0 도 entry 도 아님
    assert Decimal(b00["equity"]) == Decimal(b00["cash"]) + Decimal("1100.00")
    other = next(r for r in rows if r["strategy"] == "B01")
    assert other["status"] == "COMPLETE" and other["unpriced"] == 0 and other["entries"] == 0


def test_close_day_idempotent(store):
    with store.tx() as db:
        pos(db, last="110", last_at=PRICED)
        first = report.close_day(db, DAY, NOW)
    with store.tx() as db:
        db.execute("UPDATE abu_positions SET last_valid_price='999', last_valid_at=?", (PRICED,))
        again = report.close_day(db, DAY, NOW + 5)
        n = db.execute("SELECT COUNT(*) FROM abu_daily_perf").fetchone()[0]
    assert n == 3 and again == first


def test_mdd_excludes_incomplete_flagged(store):
    with store.tx() as db:
        for d, eq, st in (("2026-11-20", "15500", "COMPLETE"), ("2026-11-23", "16000", "COMPLETE"),
                          ("2026-11-24", "12000", "INCOMPLETE"), ("2026-11-25", "15200", "COMPLETE")):
            perf(db, "B00", d, eq, st)
    with store.read() as db:
        m = report.metrics(db, "B00")
    assert m["mdd"] == pytest.approx(800 / 16000) and m["mdd_status"] == "INCOMPLETE_DAYS:1"
    assert m["cum_return"] == pytest.approx((15200 - 15000) / 15000)
    with store.read() as db:
        assert report.metrics(db, "B01")["cum_return"] is None


def test_avg_r_split(store):
    with store.tx() as db:
        pos(db, ticker="CLS", entry="100", stop="90", state="CLOSED", exit_price="90", closed_at=PRICED)
        pos(db, ticker="OPN", entry="100", stop="90", last="120", last_at=PRICED)
        pos(db, ticker="UNP", entry="100", stop="90")                       # 시세 없음 → 제외
    with store.read() as db:
        m = report.metrics(db, "B00", day=DAY)
    assert m["avg_r_closed"] == pytest.approx(-1.0)
    assert m["avg_r_incl_open"] == pytest.approx(0.5) and m["avg_r_unpriced_excluded"] == 1
    assert m["entries"] == 3 and m["closed"] == 1
    assert m["pf_closed"] == 0.0                                             # 손실만 있으면 PF 0


def test_fill_rate_excludes_unobserved(store):
    with store.tx() as db:
        for st, t in (("FILLED", "A"), ("EXPIRED", "B"), ("EXPIRED_UNOBSERVED", "C"), ("NOT_STARTED", "D")):
            buy(db, st, t)
    with store.read() as db:
        m = report.metrics(db, "B00")
    assert m["fill_rate"] == 0.5 and m["unobserved"] == 2 and m["observation_gap_rate"] == 0.5
    with store.read() as db:
        assert report.metrics(db, "B01")["fill_rate"] is None


def test_entries_40_and_no_live_approval(store):
    with store.tx() as db:
        for i in range(40):
            pos(db, ticker=f"T{i}", state="CLOSED", exit_price="100", closed_at=PRICED)
        perf(db, "B00", "2026-11-20", "1")
        for i in range(5):
            perf(db, "B00", f"2026-12-{i + 1:02d}", "1", "INCOMPLETE")
    with store.read() as db:
        m = report.milestones(db, "B00")
    assert m == {"trading_days": 6, "reached": [5], "entries_40": True, "closed": 40, "closed_40": True,
                 "verdict": "NOT_RECOMMENDED", "b01": "NEED_MORE_DATA", "live_approval": False}


def test_entries_40_is_separate_from_closed_40(store):
    """I9: 진입 40건은 운영 마일스톤일 뿐이다. 청산 40건과 따로 센다."""
    with store.tx() as db:
        for i in range(40):
            pos(db, ticker=f"T{i}", last="100", last_at=PRICED)
        for i in range(3):
            pos(db, ticker=f"C{i}", state="CLOSED", exit_price="90", closed_at=PRICED)
    with store.read() as db:
        m = report.milestones(db, "B00")
    assert m["entries_40"] is True and m["closed"] == 3 and m["closed_40"] is False
    assert m["live_approval"] is False


def test_report_flags_incomplete_first_line(store):
    with store.tx() as db:
        pos(db, ticker="OLD", last="120", last_at=STALE)
        report.close_day(db, DAY, NOW)
    with store.read() as db:
        text = report.daily_report(db, DAY)
    assert text.splitlines()[0] == "⚠ 미완료 데이터 포함"
    for sec in ("감시", "주문", "포지션", "API", "오류", "B00", "B01", "NOT_RECOMMENDED"):
        assert sec in text


def test_report_flags_unobserved_buy_and_clean_has_no_flag(store):
    with store.tx() as db:
        report.close_day(db, DAY, NOW)
    with store.read() as db:
        assert not report.daily_report(db, DAY).startswith("⚠")
    with store.tx() as db:
        buy(db, "NOT_STARTED")
    with store.read() as db:
        assert report.daily_report(db, DAY).startswith("⚠ 미완료 데이터 포함")


def test_session_reporter_writes_rows_and_one_event(store):
    with store.tx() as db:
        report.session_reporter(db, DAY, NOW)
    with store.read() as db:
        assert db.execute("SELECT COUNT(*) FROM abu_daily_perf").fetchone()[0] == 3
        ev = db.execute("SELECT level, notified, details_json FROM abu_system_events WHERE kind='DAILY_REPORT'"
                        ).fetchall()
    assert len(ev) == 1 and ev[0]["level"] == "INFO" and ev[0]["notified"] == 0
    d = json.loads(ev[0]["details_json"])
    assert d["day"] == DAY and "B00" in d["text"]


def test_engine_notify_sends_daily_report_once(tmp_path):
    from tests.test_auto_buy_us_engine import Env
    env = Env(tmp_path)
    with env.store.tx() as db:
        Store.event(db, "INFO", "DAILY_REPORT", 1.0, day=DAY, text="보고 본문")
        Store.event(db, "INFO", "OTHER_INFO", 1.0)
    env.engine._token = env.store.acquire_lease("A", env.clock(), 90)   # 알림 표시는 lease 소유자만 쓴다
    env.engine._notify()
    env.engine._notify()
    assert env.notes == [("INFO", "보고 본문")]
    with env.store.read() as db:
        assert db.execute("SELECT notified FROM abu_system_events WHERE kind='OTHER_INFO'").fetchone()[0] == 0


def test_runner_surfaces_mode_block(monkeypatch):
    from trading.auto_buy_us import runner
    monkeypatch.setenv("AUTO_BUY_US_RT_MODE", "LIVE")
    sent = []
    monkeypatch.setattr(runner, "notifier", lambda sev, text: sent.append((sev, text)) or True)
    runner._SCHEMA_NOTICES.clear()
    r = runner.auto_buy_us_tick()
    assert r["status"] == "OFF" and "LIVE" in r["reason"]
    runner.auto_buy_us_tick()
    assert len(sent) == 1 and sent[0][0] == "WARN"


# ── I4·MDD: 보고일 기준 평가, 초기 자금 기준 MDD ──────────────────────
def test_mdd_peak_starts_at_initial_cash(store):
    with store.tx() as db:                       # initial_cash = 15000
        perf(db, "B00", "2026-11-23", "14000")
        perf(db, "B00", "2026-11-24", "13500")
    with store.read() as db:
        assert report.metrics(db, "B00")["mdd"] == pytest.approx(1500 / 15000)


def test_metrics_prior_day_price_is_unpriced(store):
    with store.tx() as db:
        pos(db, ticker="NEW", entry="100", stop="90", last="120", last_at=PRICED)
        pos(db, ticker="OLD", entry="100", stop="90", last="110", last_at=STALE)    # 전일 가격
        perf(db, "B00", DAY, "15000", "INCOMPLETE")                                  # 최신 보고일 = DAY
    with store.read() as db:
        m = report.metrics(db, "B00")
    assert m["avg_r_incl_open"] == pytest.approx(2.0) and m["avg_r_unpriced_excluded"] == 1
    assert m["current_heat"] is None and m["current_heat_status"] == "UNPRICED"
    with store.read() as db:                      # 같은 날 체결가로만 평가된 포지션도 다음 날에는 미평가
        m2 = report.metrics(db, "B00", day="2026-11-25")
    assert m2["avg_r_unpriced_excluded"] == 2 and m2["current_heat_status"] == "UNPRICED"


def test_metrics_priced_today_gives_current_heat(store):
    with store.tx() as db:
        pos(db, ticker="NEW", entry="100", stop="90", last="120", last_at=PRICED)
    with store.read() as db:
        m = report.metrics(db, "B00", day=DAY)
    assert m["avg_r_unpriced_excluded"] == 0 and m.get("current_heat_status") is None
    assert m["current_heat"] is not None and m["current_heat"] > 0


def test_report_does_not_use_private_engine_sleeve():
    import inspect
    src = inspect.getsource(report)
    assert "Engine._sleeve" not in src and "from trading.auto_buy_us.engine" not in src
    assert callable(ledger.sleeve_inputs)


# ── I5: 계획 근거·URGENT 플래그·보고 누락, 보고 이벤트 중복 방지 ─────────
def _signal(db, day, ticker):
    cur = db.execute("INSERT INTO abu_signals(session_day,scan_log_id,ticker,signal_key,is_first_detection,raw_json,"
                     "strategy_version,captured_at) VALUES(?,?,?,?,?,?,?,?)",
                     (day, 1, ticker, f"US:{ticker}", 0, "{}", "RT1", 1.0))
    return cur.lastrowid


def _decision(db, strategy, day, sig, ticker, verdict):
    db.execute("INSERT INTO abu_decisions(strategy,session_day,signal_id,ticker,verdict,strategy_version,created_at) "
               "VALUES(?,?,?,?,?,?,?)", (strategy, day, sig, ticker, verdict, "RT1", 1.0))


def test_report_plan_basis_and_verdict_counts(store):
    with store.tx() as db:
        db.execute("INSERT INTO abu_signal_days(session_day,status) VALUES('2026-11-23','CAPTURED')")
        for t, v in (("A", "PLANNED"), ("B", "SIZE_ZERO"), ("C", "SIZE_ZERO")):
            _decision(db, "B00", DAY, _signal(db, "2026-11-23", t), t, v)
        report.close_day(db, DAY, NOW)
    with store.read() as db:
        text = report.daily_report(db, DAY)
    assert "신호일 2026-11-23 CAPTURED" in text
    assert "B00 PLANNED 1, SIZE_ZERO 2" in text and "B01 판단 없음" in text


def test_report_counts_heat_limited_as_policy_result(store):
    """I9: Heat 한도로 막힌 신규 매수는 정상 정책 결과로 따로 표시한다."""
    with store.tx() as db:
        db.execute("INSERT INTO abu_signal_days(session_day,status) VALUES('2026-11-23','CAPTURED')")
        for t, reasons in (("A", '["HEAT_LIMIT_EXCEEDED"]'), ("B", '["HEAT_LIMIT_EXCEEDED"]'), ("C", '["SECTOR_CAP"]')):
            sig = _signal(db, "2026-11-23", t)
            db.execute("INSERT INTO abu_decisions(strategy,session_day,signal_id,ticker,verdict,reasons,"
                       "strategy_version,created_at) VALUES('B00',?,?,?,'SIZE_ZERO',?,'RT1',1.0)",
                       (DAY, sig, t, reasons))
        report.close_day(db, DAY, NOW)
    with store.read() as db:
        text = report.daily_report(db, DAY)
    assert "B00 Heat 한도 제한 2건 (정상 정책 결과)" in text
    assert "B01 Heat 한도 제한" not in text
    assert "진입40(운영 마일스톤) False, 청산40 False" in text


def test_report_shows_missing_signal_day(store):
    with store.tx() as db:
        db.execute("INSERT INTO abu_signal_days(session_day,status) VALUES('2026-11-23','MISSED')")
        report.close_day(db, DAY, NOW)
    with store.read() as db:
        assert "신호일 2026-11-23 MISSED" in report.daily_report(db, DAY)
    with store.read() as db:
        assert "신호일 2026-11-24 기록 없음" in report.daily_report(db, "2026-11-25")


def test_report_flags_urgent_event(store):
    with store.tx() as db:
        report.close_day(db, DAY, NOW)
        Store.event(db, "URGENT", "LEDGER_ERROR", ny_ts(2026, 11, 24, 11, 0), step="x", error="y")
    with store.read() as db:
        assert report.daily_report(db, DAY).startswith("⚠ 미완료 데이터 포함")


def test_report_lists_skipped_session_days(store):
    with store.tx() as db:
        for s in ("B00", "B00N", "B01"):
            perf(db, s, "2026-11-20", "15000")
        report.close_day(db, "2026-11-25", NOW)
    with store.read() as db:
        text = report.daily_report(db, "2026-11-25")
    assert "보고 누락: 2026-11-23, 2026-11-24" in text
    with store.read() as db:
        assert "보고 누락" not in report.daily_report(db, "2026-11-20")


def test_session_reporter_does_not_duplicate_daily_report(store):
    with store.tx() as db:
        report.session_reporter(db, DAY, NOW)
    with store.tx() as db:
        report.session_reporter(db, DAY, NOW + 60)
    with store.read() as db:
        assert db.execute("SELECT COUNT(*) FROM abu_system_events WHERE kind='DAILY_REPORT'").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM abu_daily_perf").fetchone()[0] == 3
