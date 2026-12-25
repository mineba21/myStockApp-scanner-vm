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
    """마감 트랜잭션 대신 `_catch_up_reports` 가 만든 DAILY_REPORT 를 엔진이 한 번만 보낸다 (INFO 일반 이벤트는 보내지 않는다)."""
    from tests.test_auto_buy_us_engine import MON, Env, at
    env = Env(tmp_path)
    env.engine.reporter = report.session_reporter
    env.plan_monday()
    env.tick(at(MON, 17, 5))
    env.tick(at(MON, 17, 10))
    with env.store.tx() as db:
        Store.event(db, "INFO", "OTHER_INFO", 1.0)
    env.engine._notify()
    daily = [t for _, t in env.notes if "일일" in t or "B00" in t]
    assert len(daily) == 1 and "B00" in daily[0]
    with env.store.read() as db:
        assert db.execute("SELECT COUNT(*) FROM abu_system_events WHERE kind='DAILY_REPORT'").fetchone()[0] == 1
        assert db.execute("SELECT notified FROM abu_system_events WHERE kind='DAILY_REPORT'").fetchone()[0] == 1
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
    assert "누락 거래일: 2026-11-23, 2026-11-24 (2일)" in text
    with store.read() as db:
        assert "누락 거래일" not in report.daily_report(db, "2026-11-20")


def test_session_reporter_does_not_duplicate_daily_report(store):
    with store.tx() as db:
        report.session_reporter(db, DAY, NOW)
    with store.tx() as db:
        report.session_reporter(db, DAY, NOW + 60)
    with store.read() as db:
        assert db.execute("SELECT COUNT(*) FROM abu_system_events WHERE kind='DAILY_REPORT'").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM abu_daily_perf").fetchone()[0] == 3


# ── 작업 9: 사이클 단위 지표·지연 생성·사이클 요약·가정 문구 ─────────────────
def _dec(db, ticker, strategy="B00", day=DAY):
    sig = _signal(db, "2026-11-23", ticker)
    cur = db.execute("INSERT INTO abu_decisions(strategy,session_day,signal_id,ticker,verdict,stop_price,"
                     "strategy_version,created_at) VALUES(?,?,?,?,'PLANNED','90','RT1',1.0)",
                     (strategy, day, sig, ticker))
    return cur.lastrowid


def _order(db, dec, kind, state, ticker="AAA", end_reason=None, strategy="B00", day=DAY):
    cur = db.execute("INSERT INTO abu_orders(strategy,side,kind,decision_id,ticker,exchange,qty,limit_price,state,"
                     "executor,created_at,session_day,end_reason) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (strategy, "BUY", kind, dec, ticker, "NAS", 10, "100", state, "SHADOW", 1.0, day, end_reason))
    return cur.lastrowid


def _lot(db, order_id, qty, entry, exit_price=None, ticker="AAA", reason=None, closed_at=PRICED):
    state = "CLOSED" if exit_price else "OPEN"
    cur = db.execute("INSERT INTO abu_positions(strategy,ticker,exchange,qty,entry_price,initial_stop,state,opened_at,"
                     "opened_day,closed_at,exit_price,exit_reason) VALUES('B00',?,'NAS',?,?,?,?,1.0,?,?,?,?)",
                     (ticker, qty, entry, "90", state, DAY, closed_at if exit_price else None, exit_price, reason))
    pid = cur.lastrowid
    db.execute("INSERT INTO abu_fills(order_id,cum_qty,qty,price,at,position_id) VALUES(?,?,?,?,?,?)",
               (order_id, qty, qty, entry, 1.0, pid))
    return pid


def test_report_contains_stop_assumption_and_cycle_summary(store):
    with store.tx() as db:
        report.close_day(db, DAY, NOW)
    with store.read() as db:
        text = report.daily_report(db, DAY)
    assert report.STOP_ASSUMPTION in text
    assert report.STOP_ASSUMPTION.startswith("가상 손절은 손절가 이하 첫 유효 시세(급변 시 재확인 시세)로 즉시 청산된다고")
    assert "매수 사이클: 시작 0, 재주문 0, 종료 사유 {}, 7% 종료 0, 미확정 주문 0, 늦은 체결 로트 0" in text
    assert text.index(report.STOP_ASSUMPTION) > text.index("■ B01")


def test_late_report_marked_and_incomplete(store):
    with store.tx() as db:
        perf(db, "B00", "2026-11-20", "15000")
        perf(db, "B00", "2026-11-23", "14000")
        rows = report.close_day(db, DAY, NOW, late=True)
    assert all(r["status"] == "INCOMPLETE" for r in rows)
    with store.read() as db:
        text = report.daily_report(db, DAY, late=True)
        m = report.metrics(db, "B00")
    assert text.splitlines()[0] == report.LATE_MARK == "지연 생성: 현금·평가는 생성 시점 원장 기준"
    assert m["mdd_status"] == "INCOMPLETE_DAYS:1" and m["mdd_excluded_days"] == 1
    with store.read() as db:
        assert report.LATE_MARK not in report.daily_report(db, DAY)
    with store.tx() as db:                                   # 엔진의 위치 인자 호출도 그대로 동작한다
        report.session_reporter(db, "2026-11-25", NOW)
        report.session_reporter(db, "2026-11-26", NOW, late=True)
        txt = [json.loads(r[0])["text"] for r in db.execute(
            "SELECT details_json FROM abu_system_events WHERE kind='DAILY_REPORT' ORDER BY id")]
        st = db.execute("SELECT status FROM abu_daily_perf WHERE day='2026-11-26' AND strategy='B00'").fetchone()[0]
    assert report.LATE_MARK not in txt[0] and txt[1].startswith(report.LATE_MARK) and st == "INCOMPLETE"


def test_late_lot_does_not_inflate_entries_or_closed(store):
    with store.tx() as db:
        d = _dec(db, "AAA")
        o1 = _order(db, d, "ENTRY", "CANCELLED", end_reason="STOP_REACHED")
        o2 = _order(db, d, "REPLACE", "FILLED")
        _lot(db, o1, 4, "100", "89")
        _lot(db, o2, 6, "99", "88", reason="STOP_LATE_FILL")
        tr = report.trades(db, "B00")
        m = report.metrics(db, "B00", day=DAY)
        ms = report.milestones(db, "B00")
    assert len(tr) == 1 and tr[0]["closed"] is True and tr[0]["qty"] == 10
    assert m["entries"] == 1 and m["closed"] == 1 and ms["closed"] == 1
    assert tr[0]["entry"] == Decimal("99.4") and tr[0]["exit"] == Decimal("88.4")
    expect_cost = sum(ledger._cents(q * ledger._per_unit(report.unit_cost, Decimal(px)))
                      for q, px in ((4, "100"), (6, "99")))
    expect_proc = sum(ledger._cents(q * ledger._per_unit(report.unit_proceeds, Decimal(px)))
                      for q, px in ((4, "89"), (6, "88")))
    assert tr[0]["cost"] == expect_cost and tr[0]["proceeds"] == expect_proc
    assert tr[0]["last_valid_at"] is None and tr[0]["opened_day"] == DAY


def test_trade_with_open_late_lot_is_not_closed(store):
    with store.tx() as db:
        d = _dec(db, "AAA")
        o1 = _order(db, d, "ENTRY", "FILLED")
        _lot(db, o1, 4, "100", "89")
        _lot(db, o1, 6, "99")                      # 아직 OPEN 인 로트
        m = report.metrics(db, "B00", day=DAY)
    assert m["entries"] == 1 and m["closed"] == 0


def test_fill_rate_per_cycle_counts_replaces_once(store):
    with store.tx() as db:
        d = _dec(db, "AAA")
        o1 = _order(db, d, "ENTRY", "CANCELLED", end_reason="REPRICE")
        o2 = _order(db, d, "REPLACE", "FILLED")
        _lot(db, o2, 10, "100")
        d2 = _dec(db, "BBB")
        _order(db, d2, "ENTRY", "EXPIRED", ticker="BBB")
        d3 = _dec(db, "CCC")
        _order(db, d3, "ENTRY", "EXPIRED_UNOBSERVED", ticker="CCC")
        d4 = _dec(db, "DDD")
        _order(db, d4, "ENTRY", "SKIPPED_OPEN", ticker="DDD", end_reason="CHASE_7PCT")
        m = report.metrics(db, "B00", day=DAY)
    assert m["fill_rate"] == 0.5                  # 체결 1 / (시작 3 - 미관측 1)
    assert o1 != o2
    with store.tx() as db:
        d = _dec(db, "ZZZ", day="2026-11-25")
        _order(db, d, "ENTRY", "CANCELLED", ticker="ZZZ", end_reason="WINDOW_END", day="2026-11-25")
        _order(db, d, "REPLACE", "FILLED", ticker="ZZZ", day="2026-11-25")
        only = report.metrics(db, "B00")
    assert only["fill_rate"] == 2 / 3


def test_cycle_summary_counts_end_reasons(store):
    with store.tx() as db:
        d = _dec(db, "AAA")                         # 취소 → 재주문 → 체결 (오래된 end_reason 잔존)
        _order(db, d, "ENTRY", "CANCELLED", end_reason="REPRICE")
        _order(db, d, "REPLACE", "FILLED", end_reason="STOP_REACHED")
        d2 = _dec(db, "BBB")
        _order(db, d2, "ENTRY", "CANCELLED", ticker="BBB", end_reason="CHASE_7PCT")
        d3 = _dec(db, "CCC")
        _order(db, d3, "ENTRY", "SKIPPED_OPEN", ticker="CCC", end_reason="CHASE_7PCT")
        d4 = _dec(db, "DDD")
        _order(db, d4, "ENTRY", "CANCELLED", ticker="DDD", end_reason="REPRICE")
        _order(db, d4, "REPLACE", "UNKNOWN", ticker="DDD")
        d5 = _dec(db, "EEE")
        _order(db, d5, "ENTRY", "CANCEL_REQUESTED", ticker="EEE")
        d6 = _dec(db, "FFF")
        _order(db, d6, "ENTRY", "NOT_STARTED", ticker="FFF")
        late = _order(db, d, "REPLACE", "FILLED", end_reason="REPRICE")        # 같은 사이클 늦은 체결
        _lot(db, late, 2, "100", "89", reason="STOP_LATE_FILL")
        report.close_day(db, DAY, NOW)
    with store.read() as db:
        text = report.daily_report(db, DAY)
    assert ("매수 사이클: 시작 4, 재주문 3, 종료 사유 {CHASE_7PCT: 2, FILLED: 1}, 7% 종료 2, 미확정 주문 2, "
            "늦은 체결 로트 1") in text


def test_report_shows_mdd_excluded_days_and_missing_data(store):
    with store.tx() as db:
        perf(db, "B00", "2026-11-20", "15000")
        perf(db, "B00", "2026-11-23", "15000", "INCOMPLETE")
        pos(db, ticker="OLD", last="120", last_at=STALE)
        report.close_day(db, DAY, NOW)              # INCOMPLETE (미평가 1)
    with store.read() as db:
        text = report.daily_report(db, DAY)
        m = report.metrics(db, "B00", day=DAY)
        ms = report.milestones(db, "B00")
    assert m["mdd_excluded_days"] == 2 and m["missing_data"] == 1
    assert "MDD 제외 거래일 2일, 데이터 누락(미평가 포지션) 1건" in text and "성과 확정 불가" in text
    assert "판정 NOT_RECOMMENDED, B01 NEED_MORE_DATA, 실거래 승인 False" in text
    assert ms["verdict"] == "NOT_RECOMMENDED" and ms["live_approval"] is False


# ── Task 5: 누락일 목록·미확정 사이클·손절 감시 공백·장전 한계 ─────────────────
def quote(db, ticker, t, source="TR", valid=1, as_of=None, price="100"):
    db.execute("INSERT INTO abu_quotes(ticker,exchange,requested_at,received_at,as_of,price,source,valid) "
               "VALUES(?,?,?,?,?,?,?,?)", (ticker, "NAS", t, t, as_of if as_of is not None else t, price, source, valid))


def lot(db, ticker="AAA", opened_at=None, closed_at=None, state="OPEN"):
    db.execute("INSERT INTO abu_positions(strategy,ticker,exchange,qty,entry_price,initial_stop,state,opened_at,"
               "opened_day,closed_at,exit_price) VALUES('B00',?,'NAS',10,'100','90',?,?,?,?,?)",
               (ticker, state, opened_at if opened_at is not None else ny_ts(2026, 11, 24, 9, 31), DAY, closed_at,
                "90" if closed_at else None))


def _full_coverage(db, ticker="AAA", skip=None):
    """09:30~16:00 을 2분 간격으로 덮는다 (skip=(시작, 끝) 구간은 비운다)."""
    t = ny_ts(2026, 11, 24, 9, 30)
    end = ny_ts(2026, 11, 24, 16, 0)
    while t <= end:
        if not (skip and skip[0] <= t <= skip[1]):
            quote(db, ticker, t)
        t += 120


def test_missed_days_listed_in_report(store):
    with store.tx() as db:
        perf(db, "B00", "2026-11-20", "15000")
        report.close_day(db, "2026-11-25", ny_ts(2026, 11, 25, 17, 0), late=True)
    with store.read() as db:
        txt = report.daily_report(db, "2026-11-25", late=True)
        assert db.execute("SELECT COUNT(*) FROM abu_daily_perf WHERE day IN ('2026-11-23','2026-11-24')"
                          ).fetchone()[0] == 0
    assert "누락 거래일: 2026-11-23, 2026-11-24 (2일)" in txt


def test_open_buy_cycle_not_counted_closed(store):
    """로트가 모두 CLOSED 여도 같은 사이클에 열린 BUY(UNKNOWN)가 남으면 closed=False (청산 40 에 세지 않는다)."""
    with store.tx() as db:
        dec = _dec(db, "AAA")
        first = _order(db, dec, "ENTRY", "FILLED")
        _order(db, dec, "REPLACE", "UNKNOWN")
        _lot(db, first, 10, "100", exit_price="95", closed_at=NOW)
    with store.read() as db:
        tr = report.trades(db, "B00")
        m = report.metrics(db, "B00")
        ms = report.milestones(db, "B00")
    assert len(tr) == 1 and tr[0]["closed"] is False
    assert m["closed"] == 0 and m["pf_closed"] is None and ms["closed"] == 0 and ms["closed_40"] is False


def test_stop_watch_gap_reported(store):
    with store.tx() as db:
        lot(db)
        _full_coverage(db, skip=(ny_ts(2026, 11, 24, 9, 59), ny_ts(2026, 11, 24, 10, 11)))
        rows = report.close_day(db, DAY, NOW)
    with store.read() as db:
        gaps = report.stop_watch_gaps(db, DAY)
        assert len(gaps) == 1 and gaps[0]["ticker"] == "AAA" and gaps[0]["seconds"] > 300
        txt = report.daily_report(db, DAY)
    assert "손절 감시 공백: 1건 [AAA]" in txt
    day_line = next(l for l in txt.split("■ B00")[1].splitlines() if l.startswith("일 평가"))
    assert "데이터 부족: 성과 확정 불가" in day_line and {r["strategy"]: r["status"] for r in rows}["B00"] == "INCOMPLETE"
    assert rows


def test_stop_watch_gap_closed_lot_interval_ends_at_close(store):
    with store.tx() as db:
        lot(db, closed_at=ny_ts(2026, 11, 24, 10, 0), state="CLOSED")
        t = ny_ts(2026, 11, 24, 9, 30)
        while t <= ny_ts(2026, 11, 24, 10, 0):
            quote(db, "AAA", t)
            t += 120                                   # 청산 뒤 공백은 감시 공백이 아니다
    with store.read() as db:
        assert report.stop_watch_gaps(db, DAY) == []


def test_no_gap_no_flag(store):
    with store.tx() as db:
        lot(db)
        _full_coverage(db)
    with store.read() as db:
        assert report.stop_watch_gaps(db, DAY) == []
        txt = report.daily_report(db, DAY)
    assert "손절 감시 공백: 0건" in txt
    day_line = next(l for l in txt.split("■ B00")[1].splitlines() if l.startswith("일 평가"))
    assert "성과 확정 불가" not in day_line


def test_preopen_quote_does_not_fill_gap_or_stats(store):
    """PREOPEN 관측은 감시 공백을 메우지 않고 시세 무효율·신선도에도 들어가지 않는다."""
    with store.tx() as db:
        lot(db)
        quote(db, "AAA", ny_ts(2026, 11, 24, 9, 26), source="PREOPEN", valid=0)     # 무효 장전
        quote(db, "AAA", ny_ts(2026, 11, 24, 9, 27), source="PREOPEN", as_of=ny_ts(2026, 11, 24, 8, 0))
        _full_coverage(db)
    with store.read() as db:
        m = report.metrics(db, "B00", day=DAY)
        assert m["quote_invalid_rate"] == 0.0
        assert m["quote_freshness_p95_sec"] == 0
        txt = report.daily_report(db, DAY)
    assert "시세 무효율 0.00%" in txt
    assert "누락·무효 0건" in txt


def test_preopen_limitation_lines(store, monkeypatch):
    monkeypatch.delenv("AUTO_BUY_US_RT_VERIFIED_CONTRACTS", raising=False)
    with store.read() as db:
        txt = report.daily_report(db, DAY)
    assert "프리마켓 고점 미확인(1회 관측)" in txt and "정규장 고가 미검증" in txt
    with store.read() as db:
        txt = report.daily_report(db, DAY, high_verified=True)
    assert "프리마켓 고점 미확인(1회 관측)" in txt and "정규장 고가 미검증" not in txt


def test_cycle_summary_counts_preopen_chase_and_unverified(store):
    with store.tx() as db:
        _order(db, _dec(db, "AAA"), "ENTRY", "SKIPPED_OPEN", ticker="AAA", end_reason="CHASE_7PCT_PREOPEN")
        _order(db, _dec(db, "BBB"), "ENTRY", "SKIPPED_OPEN", ticker="BBB", end_reason="CHASE_7PCT")
        _order(db, _dec(db, "CCC"), "ENTRY", "BLOCKED", ticker="CCC", end_reason="PREOPEN_UNVERIFIED")
    with store.read() as db:
        txt = report.daily_report(db, DAY)
    assert "7% 종료 2" in txt and "장전 7% 종료 1" in txt and "장전 미확인 1" in txt


# ── rev4 최종 리뷰: MDD 누락일·열린 BUY 미확정 R ──────────────────────────────
def test_mdd_counts_missed_sessions_without_perf_row(store):
    """첫 성과일과 기준일 사이 daily_perf 행이 없는 세션은 MDD 에서 조용히 빠지지 않고 세어 '성과 확정 불가'에 넣는다."""
    with store.tx() as db:
        perf(db, "B00", "2026-11-20", "15000")          # 금
        perf(db, "B00", "2026-11-24", "15000")          # 화 (11-23 월 누락)
    with store.read() as db:
        m = report.metrics(db, "B00", day=DAY)
        text = report.daily_report(db, DAY)
    assert m["mdd_missed_days"] == 1 and m["mdd_excluded_days"] == 0 and m["missing_data"] == 0
    assert "누락 1일 제외" in text and "데이터 부족: 성과 확정 불가" in text


def test_mdd_no_missed_days_keeps_decision_clean(store):
    with store.tx() as db:
        perf(db, "B00", "2026-11-23", "15000")
        perf(db, "B00", "2026-11-24", "15000")
    with store.read() as db:
        m = report.metrics(db, "B00", day=DAY)
        text = report.daily_report(db, DAY)
    assert m["mdd_missed_days"] == 0
    assert "누락 0일 제외" in text and "B00" in text
    assert "데이터 부족: 성과 확정 불가" not in text.split("■ B00")[1].split("■ B01")[0]


def test_pending_open_buy_cycle_excluded_from_r_incl_open(store):
    """열린 BUY 때문에만 미확정인 사이클은 마지막 시세로 R 을 만들지 않고 미확정 건수로만 센다."""
    with store.tx() as db:
        dec = _dec(db, "AAA")
        first = _order(db, dec, "ENTRY", "FILLED")
        _order(db, dec, "REPLACE", "UNKNOWN")
        pos(db, ticker="AAA", entry="100", stop="90", state="CLOSED", exit_price="95", closed_at=NOW,
            last="120", last_at=PRICED, opened_day=DAY)                     # 청산 로트지만 마지막 시세 120 이 남아 있다
        pid = db.execute("SELECT MAX(id) FROM abu_positions").fetchone()[0]
        db.execute("INSERT INTO abu_fills(order_id,cum_qty,qty,price,at,position_id) VALUES(?,?,?,?,?,?)",
                   (first, 10, 10, "100", 1.0, pid))
        pos(db, ticker="OPN", entry="100", stop="90", last="110", last_at=PRICED)    # 진짜 미청산: R=1
    with store.read() as db:
        m = report.metrics(db, "B00", day=DAY)
        text = report.daily_report(db, DAY)
    assert m["r_pending_cycles"] == 1 and m["closed"] == 0
    assert m["avg_r_incl_open"] == pytest.approx(1.0) and m["avg_r_closed"] is None
    assert m["avg_r_unpriced_excluded"] == 0
    assert "미확정 1" in text


def test_preopen_marker_rows_excluded_from_stats(store):
    """Codex rev4 A1: 시도 표지(PREOPEN_SENT)·무효화(PREOPEN_NOT_SENT) 행도 시세 통계·감시 공백에서 뺀다."""
    with store.tx() as db:
        lot(db)
        quote(db, "AAA", ny_ts(2026, 11, 24, 9, 26), source="PREOPEN_SENT", valid=0)
        quote(db, "AAA", ny_ts(2026, 11, 24, 9, 26), source="PREOPEN_NOT_SENT", valid=0)
        _full_coverage(db)
    with store.read() as db:
        m = report.metrics(db, "B00", day=DAY)
        assert m["quote_invalid_rate"] == 0.0
        txt = report.daily_report(db, DAY)
    assert "시세 무효율 0.00%" in txt
    assert "누락·무효 0건" in txt


# ── 거래 달력 통일 (Codex rev4 P2): 엔진과 같은 추가 휴장·조기폐장 달력 ─────────
EARLY_CAL = (frozenset(), frozenset({DAY}))              # DAY 13:00 조기폐장


def _early_close_coverage(db, ticker="AAA"):
    t = ny_ts(2026, 11, 24, 9, 30)
    while t <= ny_ts(2026, 11, 24, 13, 0):               # 13:00 이후 시세는 없다
        quote(db, ticker, t)
        t += 120


def test_early_close_calendar_no_stop_watch_gap(store):
    with store.tx() as db:
        lot(db)
        db.execute("UPDATE abu_positions SET last_valid_price='100', last_valid_at=?", (ny_ts(2026, 11, 24, 12, 59),))
        _early_close_coverage(db)
        rows = report.close_day(db, DAY, NOW, calendar=EARLY_CAL)
    with store.read() as db:
        assert report.stop_watch_gaps(db, DAY) != []     # 기본 달력은 16:00 마감으로 보아 공백
        assert report.stop_watch_gaps(db, DAY, calendar=EARLY_CAL) == []
        txt = report.daily_report(db, DAY, calendar=EARLY_CAL)
    assert {r["strategy"]: r["status"] for r in rows}["B00"] == "COMPLETE"
    assert "손절 감시 공백: 0건" in txt


def test_session_reporter_passes_calendar(store):
    with store.tx() as db:
        lot(db)
        db.execute("UPDATE abu_positions SET last_valid_price='100', last_valid_at=?", (ny_ts(2026, 11, 24, 12, 59),))
        _early_close_coverage(db)
        report.session_reporter(db, DAY, NOW, calendar=EARLY_CAL)
    with store.read() as db:
        assert {r["strategy"]: r["status"] for r in db.execute("SELECT strategy,status FROM abu_daily_perf")}["B00"] \
            == "COMPLETE"
        text = db.execute("SELECT details_json FROM abu_system_events WHERE kind='DAILY_REPORT'").fetchone()[0]
    assert "손절 감시 공백: 0건" in text


def test_extra_closed_day_not_counted_missed(store):
    cal = (frozenset({"2026-11-25"}), frozenset())       # 11-26 추수감사절은 기본 휴장, 11-27 은 조기폐장 세션
    with store.tx() as db:
        perf(db, "B00", "2026-11-24", "15000")
        perf(db, "B00", "2026-11-30", "15000")
    with store.read() as db:
        assert report.metrics(db, "B00")["mdd_missed_days"] == 2            # 25, 27
        assert report.metrics(db, "B00", calendar=cal)["mdd_missed_days"] == 1   # 27 만
        assert report._skipped_days(db, "2026-11-30") == ["2026-11-25", "2026-11-27"]
        assert report._skipped_days(db, "2026-11-30", cal) == ["2026-11-27"]
        assert report._prev_session("2026-11-26") == "2026-11-25"
        assert report._prev_session("2026-11-26", cal) == "2026-11-24"
