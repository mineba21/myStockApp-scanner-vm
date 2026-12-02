"""자동매수 SHADOW 엔진 tick (Task 11): 가짜 시계·가짜 시장·임시 운영 DB·임시 저널."""
import dataclasses
import sqlite3
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest

from tests.auto_buy_us_fakes import FakeClock, FakeMarket, make_engine, ny_ts, seed_scan, utc_naive
from trading.auto_buy_us.limiter import CallBudget
from trading.auto_buy_us.market import AccountSnapshot
from trading.auto_buy_us.schema import upgrade_journal
from trading.auto_buy_us.settings import Settings
from trading.auto_buy_us.store import Store
from trading.auto_buy_us.worker import WorkerLock
from trading.auto_stop.us_calendar import NEW_YORK

D = Decimal
MON, TUE, WED, FRI = date(2026, 11, 23), date(2026, 11, 24), date(2026, 11, 25), date(2026, 11, 27)


def at(day, hh, mm=0, ss=0):
    return ny_ts(day.year, day.month, day.day, hh, mm, ss)


class Env:
    def __init__(self, tmp_path):
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from database.models import Base

        self.eng = create_engine("sqlite:///" + str(tmp_path / "op.db"))
        Base.metadata.create_all(self.eng)
        self.factory = sessionmaker(bind=self.eng, autocommit=False, autoflush=False)
        self.session = self.factory()
        self.path = str(tmp_path / "j.sqlite")
        upgrade_journal(self.path, allow_create=True)
        self.store = Store(self.path)
        # 검증 토큰 두 개를 기본으로 켠다 (rev4 10장 7). 토큰 없는 경우는 test_auto_buy_us_preopen 전용 시험이 맡는다.
        self.settings = dataclasses.replace(Settings.from_env(), mode="SHADOW", journal_path=self.path,
                                            calls_per_sec=1000.0, per_tr_per_sec=1000.0,
                                            startup_cooldown_sec=0,    # 재시작 쿨다운은 test_auto_buy_us_restart 몫
                                            verified_contracts=frozenset({"USA20101_PREOPEN", "USA20101_HIGH_SCOPE"}))
        self.clock = FakeClock(at(MON, 17))
        self.lock = WorkerLock(self.path, self.clock)                  # 이 Env 의 모든 엔진이 같은 작업자(같은 잠금)
        self.budget = CallBudget(self.settings, self.clock, self.clock.sleep)
        self.market = FakeMarket(self.clock, self.budget)
        self.notes: list = []
        self.reports: list = []
        self.report_late: list = []
        self.report_calendar: list = []
        self.report_fail: set = set()           # 이 날짜의 보고는 실패한다 (보고 재시도 시험)
        # 장전 검사 시험 보조 (rev4 H2): tick 이 거래일의 장전 창(09:25~09:29:30 ET)을 창 안 tick 없이 건너뛰면 먼저
        # 그날 09:26 tick 을 돈다 (FakeMarket 장전 관측 기본값 = 시세 대본). 장전 전용 시험은 False 로 끈다.
        self.auto_preopen = True
        self._last_tick: float | None = None
        self.engine = self.new_engine("A")

    def new_engine(self, label, settings=None, market=None, lock=None, executor=None):
        """label 은 표시용이다. lock 을 주지 않으면 Env 공용 잠금(같은 작업자)을 쓴다."""
        return make_engine(self.store, settings or self.settings, self.clock, market or self.market, self.budget,
                           self.factory, lock=lock or self.lock, notifier=lambda sev, text: self.notes.append((sev, text)) or True,
                           reporter=self._reporter, executor=executor)

    def _reporter(self, db, day, now, *, late=False, high_verified=None, calendar=None):
        if day in self.report_fail:
            raise RuntimeError(f"보고 실패 주입 {day}")
        self.reports.append(day)
        self.report_late.append(late)
        self.report_calendar.append(calendar)

    def use(self, executor, reprice=False):
        """기본 엔진을 이 executor 로 바꾼다 (같은 잠금·같은 작업자).

        reprice=True 면 재주문을 전제한 시험이다: env.settings 와 엔진에 max_replaces_per_session=3 을 명시한다
        (기본값은 0 — 재주문 비활성 경로의 회귀 보호는 기본 설정 시험이 맡는다).
        """
        if reprice:
            self.settings = dataclasses.replace(self.settings, max_replaces_per_session=3)
        self.executor = executor
        self.engine = self.new_engine("A", executor=executor)
        return executor

    def scan(self, day, tickers, **extra):
        rows = [{"ticker": t, "strict_filter_passed": True, "first_detected_at": utc_naive(
            datetime(day.year, day.month, day.day, 16, 31, tzinfo=NEW_YORK)), "market_condition": "BULL",
            "grade": "A", "signal_quality": "STRONG", "sector_name": "Tech", **extra} for t in tickers]
        seed_scan(self.session, utc_naive(datetime(day.year, day.month, day.day, 16, 30, tzinfo=NEW_YORK)),
                  utc_naive(datetime(day.year, day.month, day.day, 16, 40, tzinfo=NEW_YORK)), rows)

    def tick(self, t, engine=None):
        if self.auto_preopen:
            self._preopen_catch_up(t, engine)
        self.clock.set(t)
        self._last_tick = t
        return (engine or self.engine).tick()

    def _preopen_catch_up(self, t, engine):
        from trading.auto_stop.us_calendar import ny_date, session_for
        last = self._last_tick if self._last_tick is not None else self.clock.t
        d, end = ny_date(last), ny_date(t)
        while d <= end:
            if session_for(d, extra_closed=self.settings.extra_closed_dates,
                           extra_early=self.settings.extra_early_close_dates) is not None:
                if last < at(d, 9, 25) and t >= at(d, 9, 29, 30):
                    self.clock.set(at(d, 9, 26))
                    self._last_tick = at(d, 9, 26)
                    (engine or self.engine).tick()
            d += timedelta(days=1)

    def run(self, day, start, end, step=3, engine=None):
        """start~end(분 단위 (hh,mm)) 를 step 분 간격으로 tick."""
        t, last = at(day, *start), at(day, *end)
        while t <= last:
            self.tick(t, engine)
            t += step * 60

    def q(self, sql, *a):
        with self.store.read() as db:
            return [dict(r) for r in db.execute(sql, a).fetchall()]

    def orders(self, **where):
        sql = "SELECT * FROM abu_orders" + "".join(
            f"{' AND' if i else ' WHERE'} {k}=?" for i, k in enumerate(where)) + " ORDER BY id"
        return self.q(sql, *where.values())

    def events(self, kind):
        return self.q("SELECT * FROM abu_system_events WHERE kind=? ORDER BY id", kind)

    def plan_monday(self, tickers=("AAA", "BBB")):
        self.scan(MON, list(tickers))
        for t in tickers:
            self.market.exchanges[t] = "NAS"
        return self.tick(at(MON, 17))


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    yield e
    e.lock.close()
    e.session.close()
    e.eng.dispose()


# ── OFF / kill (잠금·재시작은 test_auto_buy_us_restart) ───────────────────────────────────────────────
def test_off_mode_does_nothing(env):
    eng = env.new_engine("A", dataclasses.replace(env.settings, mode="OFF"))
    out = env.tick(at(TUE, 9, 31), eng)
    assert out["status"] == "OFF"
    assert env.market.calls == []
    assert env.q("SELECT * FROM abu_runtime") == [] and env.orders() == []


def test_kill_switch(env):
    env.plan_monday()
    n = len(env.market.calls)
    eng = env.new_engine("A", dataclasses.replace(env.settings, kill=True))
    out = env.tick(at(TUE, 9, 31), eng)
    assert out["status"] == "KILLED" and len(env.market.calls) == n
    with env.store.read() as db:
        assert Store.get_runtime(db, "heartbeat") == pytest.approx(at(TUE, 9, 31))
    assert all(o["state"] == "PLANNED" for o in env.orders())


# ── 계획 ─────────────────────────────────────────────────────────────
def test_unresolved_exchange_not_planned(env):
    env.scan(MON, ["AAA", "BBB"])
    env.market.exchanges.update({"AAA": "NAS", "BBB": None})
    env.tick(at(MON, 17))
    dec = {(d["strategy"], d["ticker"]): d for d in env.q("SELECT * FROM abu_decisions")}
    assert dec[("B00", "BBB")]["verdict"] == "EXCHANGE_UNRESOLVED"
    assert dec[("B00", "AAA")]["verdict"] == "PLANNED"
    assert all(o["ticker"] == "AAA" for o in env.orders())


def test_sleeve_init_pending_blocks_planning(env):
    env.scan(MON, ["AAA"])
    env.market.exchanges["AAA"] = "NAS"
    env.market.snapshot = AccountSnapshot(0.0, None, None, None, False, "ust21110 없음")
    env.tick(at(MON, 17))
    env.tick(at(MON, 17, 1))
    assert env.q("SELECT * FROM abu_decisions") == [] and env.q("SELECT * FROM abu_sleeves") == []
    assert len(env.events("SLEEVE_INIT_PENDING")) == 1


def test_plans_and_live_block(env):
    env.market.snapshot = AccountSnapshot(0.0, D("100000"), D("1000"), 0, True, None)
    env.plan_monday()
    sleeves = env.q("SELECT strategy, initial_cash FROM abu_sleeves ORDER BY strategy")
    assert [(s["strategy"], s["initial_cash"]) for s in sleeves] == [
        ("B00", "30000.00"), ("B00N", "30000.00"), ("B01", "30000.00")]
    per = {s: [o for o in env.orders(strategy=s)] for s in ("B00", "B00N", "B01")}
    assert [len(v) for v in per.values()] == [2, 2, 2]
    blocks = env.q("SELECT strategy, ticker, live_block_reason FROM abu_decisions WHERE verdict='PLANNED' "
                   "ORDER BY id")
    assert any(b["live_block_reason"] == "LIVE_INSUFFICIENT_ORDERABLE_CASH" for b in blocks)
    assert all(o["expires_at"] == pytest.approx(at(TUE, 16)) for o in env.orders())


# ── 하루 흐름 ────────────────────────────────────────────────────────
def test_full_day_fill_and_stop(env):
    from trading.auto_buy_us import ledger
    from trading.auto_buy_us.sizing import unit_cost, unit_proceeds
    env.use(None, reprice=True)                      # 재주문을 전제한 시험 (기본값 0)
    out = env.plan_monday()
    assert out["status"] == "OK" and out["phase"] == "AFTER_CLOSE"
    assert [len(env.orders(strategy=s)) for s in ("B00", "B00N", "B01")] == [2, 2, 2]
    env.market.set_price("AAA", lambda t: D("91.00") if t >= at(TUE, 11) else D(100))
    env.market.set_price("BBB", 105)

    assert env.tick(at(TUE, 9, 31))["phase"] == "REGULAR"
    aaa = [o for o in env.orders(ticker="AAA", side="BUY")]
    assert {o["state"] for o in aaa} == {"WORKING"}
    env.tick(at(TUE, 9, 33))
    assert {o["state"] for o in env.orders(ticker="AAA", side="BUY")} == {"FILLED"}
    pos = env.q("SELECT * FROM abu_positions WHERE ticker='AAA' AND strategy='B00'")[0]
    assert pos["state"] == "OPEN" and pos["entry_price"] == "101.00"
    # BBB(P=105) 는 ENTRY 101.00 에 체결되지 않는다 → 5분 뒤 REPLACE min(floor(105×1.01), 106.99) = 106.05 → 다음 분 체결
    env.tick(at(TUE, 9, 36))
    bbb = env.orders(ticker="BBB", side="BUY", strategy="B00")
    assert [(o["kind"], o["state"], o["end_reason"], o["limit_price"]) for o in bbb] == [
        ("ENTRY", "CANCELLED", "REPRICE", "101.00"), ("REPLACE", "WORKING", None, "106.05")]
    env.tick(at(TUE, 9, 38))
    bbb = env.orders(ticker="BBB", side="BUY", strategy="B00")
    assert [o["state"] for o in bbb] == ["CANCELLED", "FILLED"]
    bbb_pos = env.q("SELECT * FROM abu_positions WHERE ticker='BBB' AND strategy='B00'")[0]
    assert bbb_pos["entry_price"] == "106.05" and bbb_pos["qty"] == bbb[1]["qty"]
    env.tick(at(TUE, 11))                                  # 손절가 이하 첫 유효 시세: 그 시세로 즉시 STOP_EXIT
    pos = env.q("SELECT * FROM abu_positions WHERE id=?", pos["id"])[0]
    assert (pos["state"], pos["exit_price"], pos["exit_reason"]) == ("CLOSED", "91.00", "STOP")
    sell = env.orders(side="SELL", strategy="B00")[0]
    assert (sell["kind"], sell["state"], sell["limit_price"]) == ("STOP_EXIT", "FILLED", "91.00")
    env.tick(at(TUE, 11, 1))
    assert len(env.orders(side="SELL", strategy="B00")) == 1

    qty = env.orders(side="BUY", ticker="AAA", strategy="B00")[0]["qty"]
    cost = ledger._cents(qty * ledger._per_unit(unit_cost, D("101.00")))
    proceeds = ledger._cents(qty * ledger._per_unit(unit_proceeds, D("91.00")))   # 10bp 는 여기서 한 번만
    bbb_cost = ledger._cents(bbb[1]["qty"] * ledger._per_unit(unit_cost, D("106.05")))
    cash = env.q("SELECT cash FROM abu_sleeves WHERE strategy='B00'")[0]["cash"]
    assert D(cash) == D("30000.00") - cost + proceeds - bbb_cost
    for o in env.orders(ticker="AAA"):
        seqs = [e["seq"] for e in env.q("SELECT seq FROM abu_order_events WHERE order_id=? ORDER BY seq", o["id"])]
        assert seqs == list(range(1, len(seqs) + 1))
    assert len(env.q("SELECT * FROM abu_fills")) == 9      # 세 전략 × (AAA 매수 + AAA 매도 + BBB REPLACE 매수)

    env.tick(at(TUE, 16, 1))
    env.tick(at(TUE, 16, 2))
    # 월요일 보고(슬리브가 월 17:00 에 생겨 첫 tick 에서 지연 생성, 마감 트랜잭션 폐지) + 화요일 마감 보고
    assert env.reports == ["2026-11-23", "2026-11-24"]
    assert {(o["kind"], o["state"]) for o in env.orders(ticker="BBB")} == {("ENTRY", "CANCELLED"), ("REPLACE", "FILLED")}


def test_expired_vs_unobserved(env):
    """미체결 WORKING 은 장 마감까지 남지 않는다: 10:30 에 WINDOW_END 로 끝난다 (작업 7). 만료 분류는 아래 두 테스트."""
    from tests.auto_buy_us_fakes import ScriptedExecutor
    env.use(ScriptedExecutor(never_fill=True))
    env.plan_monday()
    env.market.set_price("AAA", 105)
    env.market.set_price("BBB", lambda t: None if at(TUE, 9, 50) <= t < at(TUE, 10) else D(105))
    env.run(TUE, (9, 31), (10, 28))
    for s in ("B00", "B00N", "B01"):
        for t in ("AAA", "BBB"):
            states = [o["state"] for o in env.orders(strategy=s, ticker=t)]
            assert states[-1] == "WORKING" and set(states[:-1]) <= {"CANCELLED"}
    env.tick(at(TUE, 10, 30))
    env.run(TUE, (10, 33), (15, 58), step=15)
    env.tick(at(TUE, 16, 1))
    orders = env.orders(side="BUY")
    assert {o["state"] for o in orders} == {"CANCELLED"}
    last = {(o["strategy"], o["ticker"]): o for o in orders}       # 사이클마다 마지막 주문
    assert {o["end_reason"] for o in last.values()} == {"WINDOW_END"}
    assert {o["ended_at"] for o in last.values()} == {at(TUE, 10, 30)}


def test_missed_window_end_expires_by_observation_gap(env, monkeypatch):
    """10:30 처리를 놓친 WORKING(여기서는 WINDOW_END 취소 쓰기 실패)은 장 마감 만료가 안전망이다.

    관측이 이어진 종목은 EXPIRED, 관측 공백이 있으면 EXPIRED_UNOBSERVED (부분체결 포지션이 있어 10:30 뒤에도 시세를 본다).
    """
    from tests.auto_buy_us_fakes import ScriptedExecutor
    from trading.auto_buy_us import engine as eng_mod
    from trading.auto_buy_us.executor import Observation
    ex = env.use(ScriptedExecutor(never_fill=True))
    env.plan_monday()
    for o in env.orders(side="BUY", kind="ENTRY"):
        ex.observe_script[o["id"]] = [Observation("PARTIAL", D("101.00"), "SCRIPTED:partial", 4)]
    real = eng_mod.ledger.request_cancel

    def fail_window_end(db, order_id, reason, now):
        if reason == "WINDOW_END":
            raise ValueError("injected WINDOW_END write failure")
        return real(db, order_id, reason, now)
    monkeypatch.setattr(eng_mod.ledger, "request_cancel", fail_window_end)
    env.market.set_price("AAA", 105)
    env.market.set_price("BBB", lambda t: None if at(TUE, 11) <= t < at(TUE, 11, 10) else D(105))
    env.run(TUE, (9, 31), (15, 58))
    open_ = [o for o in env.orders(side="BUY") if o["state"] == "WORKING"]
    assert len(open_) == 6                                          # 10:30 취소를 못 했다
    assert env.events("LEDGER_ERROR") and env.events("LEDGER_ERROR")[0]["level"] == "URGENT"
    env.tick(at(TUE, 16, 1))
    last = {(o["strategy"], o["ticker"]): o for o in env.orders(side="BUY")}
    assert {o["state"] for k, o in last.items() if k[1] == "AAA"} == {"EXPIRED"}
    assert {o["state"] for k, o in last.items() if k[1] == "BBB"} == {"EXPIRED_UNOBSERVED"}


def test_not_started_without_quote(env):
    env.plan_monday(("AAA",))
    env.market.set_preopen("AAA", 100)                  # 장전 통과 (rev4 H2). 정규장 시세만 없다
    env.market.set_price("AAA", None)
    env.tick(at(TUE, 9, 31))
    env.tick(at(TUE, 9, 45))
    assert {o["state"] for o in env.orders()} == {"PLANNED"}
    env.tick(at(TUE, 10))
    assert {o["state"] for o in env.orders()} == {"NOT_STARTED"}
    assert {o["end_reason"] for o in env.orders()} == {"NO_VALID_QUOTE_30M"}


def test_skipped_open(env):
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 91)
    env.tick(at(TUE, 9, 31))
    assert {o["state"] for o in env.orders()} == {"SKIPPED_OPEN"}
    assert {o["end_reason"] for o in env.orders()} == {"OPEN_BELOW_STOP"}


def test_shared_ticker_queried_once_per_tick(env):
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 100)
    env.tick(at(TUE, 9, 31))
    assert [c[1:] for c in env.market.calls if c[1] == "quote"] == [("quote", "AAA")]
    orders = env.orders()
    assert len(orders) == 3 and {o["state"] for o in orders} == {"WORKING"}
    assert len({o["created_quote_id"] for o in orders}) == 1


def test_early_close_day_expires_at_1300(env):
    """조기폐장일(13:00)에도 매수 관리 창은 개장 + 60분(10:30)이다. 미체결 AAA 는 10:30 에 WINDOW_END 로 끝난다."""
    from tests.auto_buy_us_fakes import ScriptedExecutor
    env.use(ScriptedExecutor(never_fill={"AAA"}), reprice=True)
    env.scan(WED, ["AAA", "BBB"])
    env.market.exchanges.update({"AAA": "NAS", "BBB": "NAS"})
    env.tick(at(WED, 17))
    assert {o["session_day"] for o in env.orders()} == {"2026-11-27"}
    env.market.set_price("AAA", 105)
    env.market.set_price("BBB", lambda t: D(91) if t >= at(FRI, 12, 55) else D(100))
    env.run(FRI, (9, 31), (12, 58))
    for s in ("B00", "B00N", "B01"):
        aaa = env.orders(strategy=s, ticker="AAA")
        assert [o["kind"] for o in aaa] == ["ENTRY", "REPLACE", "REPLACE", "REPLACE"]
        assert (aaa[-1]["state"], aaa[-1]["end_reason"], aaa[-1]["ended_at"]) == (
            "CANCELLED", "WINDOW_END", at(FRI, 10, 31))             # 10:30 뒤 첫 tick
    # 마감 컷오프(12:55) 이후여도 손절가 이하 첫 유효 시세에서 즉시 STOP_EXIT (컷오프 이월 없음)
    pos = env.q("SELECT * FROM abu_positions WHERE ticker='BBB'")
    assert len(pos) == 3 and {(p["state"], p["exit_reason"], p["closed_at"]) for p in pos} == {
        ("CLOSED", "STOP", at(FRI, 12, 55))}
    assert {(o["ticker"], o["kind"], o["state"]) for o in env.orders(side="SELL")} == {("BBB", "STOP_EXIT", "FILLED")}
    assert env.events("STOP_AFTER_CUTOFF") == []
    env.tick(at(FRI, 13, 0, 30))
    assert {o["state"] for o in env.orders(ticker="AAA")} == {"CANCELLED"}   # 13:00 만료까지 남지 않는다
    assert env.reports[-1] == "2026-11-27"


def test_restart_gap_marks_unobserved(env):
    """재시작 지연으로 10:30 처리를 놓친 WORKING 은 장 마감에 EXPIRED_UNOBSERVED 로 만료한다 (관측 공백)."""
    from tests.auto_buy_us_fakes import ScriptedExecutor
    ex = env.use(ScriptedExecutor(never_fill=True), reprice=True)
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 105)
    env.run(TUE, (9, 31), (10, 0), engine=env.engine)
    last = {o["strategy"]: o for o in env.orders()}
    assert {o["state"] for o in last.values()} == {"WORKING"}
    env.lock.close()                      # A 가 죽은 상황 (OS 가 잠금을 푼다): 새 프로세스 B 가 장 마감 뒤에 이어받는다
    env.lock = WorkerLock(env.path, env.clock)
    other = env.new_engine("B", executor=ex)
    env.tick(at(TUE, 16, 1), other)
    orders = env.orders()
    last = {o["strategy"]: o for o in orders}
    assert {(o["state"], o["end_reason"]) for o in last.values()} == {("EXPIRED_UNOBSERVED", "SESSION_CLOSE")}
    assert {(o["state"], o["end_reason"]) for o in orders if o["id"] not in {x["id"] for x in last.values()}} == {
        ("CANCELLED", "REPRICE")}


def test_error_hold_after_5_errors(env):
    env.plan_monday()
    env.market.set_price("AAA", None)
    env.market.set_price("BBB", None)
    env.market.set_preopen("AAA", 100)                  # 장전 통과 (rev4 H2). 정규장 시세만 무효
    env.market.set_preopen("BBB", 100)
    for m in range(31, 36):
        assert env.tick(at(TUE, 9, m))["status"] == "OK"
    n = len([c for c in env.market.calls if c[1] == "quote"])
    env.market.set_price("AAA", 100)
    env.market.set_price("BBB", 100)
    out = env.tick(at(TUE, 9, 36))
    assert out["status"] == "ERROR_HOLD"
    assert len([c for c in env.market.calls if c[1] == "quote"]) == n + 1
    # 보류 중 유효 시세를 받은 PLANNED 는 BLOCKED(ERROR_HOLD), 나머지는 그대로
    assert {(o["state"], o["end_reason"]) for o in env.orders(ticker="AAA")} == {("BLOCKED", "ERROR_HOLD")}
    assert {o["state"] for o in env.orders(ticker="BBB")} == {"PLANNED"}
    assert env.tick(at(TUE, 9, 37))["status"] == "OK"
    assert {o["state"] for o in env.orders(ticker="BBB")} == {"WORKING"}


def test_429_skips_rest_of_tick(env):
    env.plan_monday(("AAA", "BBB", "CCC"))
    for t in ("AAA", "BBB", "CCC"):
        env.market.set_price(t, 100)
    env.market.rate_limited = {"BBB"}
    out = env.tick(at(TUE, 9, 31))
    assert [c[2] for c in env.market.calls if c[0] >= at(TUE, 9, 31) and c[1] == "quote"] == ["AAA", "BBB"]  # 장전 관측(09:26) 제외
    assert out["status"] == "OK"
    rows = env.q("SELECT SUM(n) n FROM abu_api_calls WHERE outcome='http_429'")
    assert rows[0]["n"] == 1


def test_gap_down_does_not_assume_stop_price(env):
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", lambda t: D("80.00") if t >= at(TUE, 9, 35) else D(100))
    for m in (31, 33, 35):
        env.tick(at(TUE, 9, m))
    sell = env.orders(side="SELL", strategy="B00")[0]
    assert (sell["kind"], sell["state"], sell["limit_price"]) == ("STOP_EXIT", "FILLED", "80.00")
    fills = env.q("SELECT f.price FROM abu_fills f JOIN abu_orders o ON o.id=f.order_id "
                  "WHERE o.side='SELL' AND o.strategy='B00'")
    assert [f["price"] for f in fills] == ["80.00"]                 # 손절가 92 가 아니라 갭다운 시세
    assert env.q("SELECT exit_price FROM abu_positions WHERE strategy='B00'")[0]["exit_price"] == "80.00"


def _open_position(env):
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 100)
    for m in (31, 34):
        env.tick(at(TUE, 9, m))


def test_quote_jump_is_confirmed_in_same_tick(env):
    _open_position(env)
    seq = iter([D(60), D(60)])                 # 100 → 60 급변, 재조회 60 일치
    env.market.set_price("AAA", lambda t: next(seq))
    n = len([c for c in env.market.calls if c[1] == "quote"])
    env.tick(at(TUE, 10, 0))
    assert len([c for c in env.market.calls if c[1] == "quote"]) == n + 2
    assert [(s["kind"], s["state"]) for s in env.orders(side="SELL", strategy="B00")] == [("STOP_EXIT", "FILLED")]
    pos = env.q("SELECT state, exit_price FROM abu_positions WHERE strategy='B00'")[0]
    assert (pos["state"], pos["exit_price"]) == ("CLOSED", "60")      # 두 번째 유효 시세


def test_quote_jump_unconfirmed_needs_review(env):
    _open_position(env)
    seq = iter([D(60), D(99)])                 # 재조회가 불일치
    env.market.set_price("AAA", lambda t: next(seq))
    env.tick(at(TUE, 10, 0))
    assert env.orders(side="SELL") == []
    assert env.q("SELECT state FROM abu_positions WHERE strategy='B00'")[0]["state"] == "NEEDS_REVIEW"
    assert env.events("POSITION_NEEDS_REVIEW")


def test_token_invalid_forces_next_build(env):
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 100)
    forced = []
    def factory(budget, force):
        forced.append(force)
        return env.market
    from trading.auto_buy_us.engine import Engine
    eng = Engine(env.store, factory, env.settings, session_factory=env.factory, budget=env.budget,
                 clock=env.clock, lock=env.lock)
    env.tick(at(TUE, 9, 26))                            # 장전 검사는 기본 엔진으로 먼저 (rev4 H2)
    env.market.token_invalid = True
    env.tick(at(TUE, 9, 31), eng)
    env.market.token_invalid = False
    env.tick(at(TUE, 9, 33), eng)
    env.tick(at(TUE, 9, 35), eng)
    assert forced == [False, True, False]


# ── 이전 세션 BUY 격리 (F1) ──────────────────────────────────────────
def _fail_end_buy(monkeypatch, flag):
    from trading.auto_buy_us import engine as eng_mod
    real = eng_mod.ledger.end_buy
    def maybe(*a, **k):
        if flag["on"]:
            raise ValueError("injected close failure")
        return real(*a, **k)
    monkeypatch.setattr(eng_mod.ledger, "end_buy", maybe)


def test_stale_working_buy_not_filled_next_session(env, monkeypatch):
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 105)
    env.tick(at(TUE, 9, 31))
    assert {o["state"] for o in env.orders()} == {"WORKING"}
    flag = {"on": True}
    _fail_end_buy(monkeypatch, flag)
    env.tick(at(TUE, 16, 1))
    assert {o["state"] for o in env.orders()} == {"WORKING"}         # 마감 만료 실패
    env.market.set_price("AAA", 100)                                 # 지정가 이하 시세
    env.tick(at(WED, 9, 31))
    assert {o["state"] for o in env.orders()} == {"WORKING"}
    assert env.q("SELECT * FROM abu_fills") == []
    flag["on"] = False
    env.tick(at(WED, 9, 32))
    assert {o["state"] for o in env.orders()} <= {"EXPIRED", "EXPIRED_UNOBSERVED"}
    assert env.q("SELECT * FROM abu_fills") == []


def test_stale_planned_buy_not_started_next_session(env, monkeypatch):
    env.plan_monday(("AAA",))
    flag = {"on": True}
    _fail_end_buy(monkeypatch, flag)
    env.tick(at(TUE, 16, 1))
    env.market.set_price("AAA", 100)
    env.tick(at(WED, 9, 31))
    assert {o["state"] for o in env.orders()} == {"PLANNED"}
    flag["on"] = False
    env.tick(at(WED, 9, 32))
    assert {o["state"] for o in env.orders()} == {"NOT_STARTED"}


# ── 계획 단계 오류 (F2, F3) ─────────────────────────────────────
def test_save_plans_integrity_error_is_recorded_and_tick_finishes(env, monkeypatch):
    import sqlite3
    from trading.auto_buy_us import engine as eng_mod
    env.scan(MON, ["AAA"])
    env.market.exchanges["AAA"] = "NAS"
    def boom(*a, **k):
        raise sqlite3.IntegrityError("injected")
    monkeypatch.setattr(eng_mod.ledger, "save_plans", boom)
    out = env.tick(at(MON, 17))
    assert out["status"] == "OK"                      # 오류는 URGENT 이벤트로 남기고 tick 은 정상 종료
    ev = env.events("LEDGER_ERROR")
    assert ev and ev[0]["level"] == "URGENT" and "save_plans" in ev[0]["details_json"]
    with env.store.read() as db:
        assert Store.get_runtime(db, "heartbeat") == pytest.approx(at(MON, 17))
        assert Store.get_runtime(db, "api_phase") is None          # 마무리 쓰기까지 정상 종료
    assert any(sev == "URGENT" for sev, _ in env.notes)


def test_unexpected_exception_records_tick_error(env, monkeypatch):
    env.engine._after_close = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("bug"))
    out = env.tick(at(MON, 17))
    assert out["status"] == "ERROR"
    ev = env.events("TICK_ERROR")
    assert ev and ev[0]["level"] == "URGENT"
    with env.store.read() as db:
        assert Store.get_runtime(db, "heartbeat") is not None


# ── 장애 격리 ────────────────────────────────────────────────────────
def test_ledger_error_is_isolated_and_urgent(env, monkeypatch):
    from trading.auto_buy_us import engine as eng_mod
    env.plan_monday()
    env.market.set_price("AAA", 100)
    env.market.set_price("BBB", 100)
    real = eng_mod.ledger.start_buy
    def boom(db, order_id, *a, **k):
        o = db.execute("SELECT ticker FROM abu_orders WHERE id=?", (order_id,)).fetchone()
        if o["ticker"] == "AAA":
            raise ValueError("corrupt")
        return real(db, order_id, *a, **k)
    monkeypatch.setattr(eng_mod.ledger, "start_buy", boom)
    env.tick(at(TUE, 9, 31))
    states = {o["ticker"]: {x["state"] for x in env.orders(ticker=o["ticker"])} for o in env.orders()}
    assert states == {"AAA": {"PLANNED"}, "BBB": {"WORKING"}}
    ev = env.events("LEDGER_ERROR")
    assert ev and ev[0]["level"] == "URGENT"
    assert any(sev == "URGENT" for sev, _ in env.notes)
    assert env.q("SELECT COUNT(*) n FROM abu_system_events WHERE notified=0 AND level!='INFO'")[0]["n"] == 0


def test_notifier_failure_keeps_event_pending(env):
    env.scan(MON, ["AAA"])
    env.market.exchanges["AAA"] = "NAS"
    env.market.snapshot = AccountSnapshot(0.0, None, None, None, False, "x")
    eng = make_engine(env.store, env.settings, env.clock, env.market, env.budget, env.factory,
                      notifier=lambda *a: (_ for _ in ()).throw(RuntimeError("slack down")))
    assert env.tick(at(MON, 17), eng)["status"] == "OK"
    assert env.q("SELECT notified FROM abu_system_events WHERE kind='SLEEVE_INIT_PENDING'")[0]["notified"] == 0


# ── 스케줄러·러너 ────────────────────────────────────────────────────
def test_scheduler_registers_job():
    import scheduler

    class Fake:
        def __init__(self):
            self.jobs = []

        def add_job(self, func, trigger, **kw):
            self.jobs.append((func, trigger, kw))

    fake = Fake()
    scheduler._add_auto_buy_us_job(fake)
    (func, trigger, kw), = fake.jobs
    assert kw["id"] == scheduler.AUTO_BUY_US_JOB_ID == "auto_buy_us_rt_tick"
    assert kw["max_instances"] == 1 and kw["coalesce"] is True and kw["replace_existing"] is True
    assert trigger.interval == timedelta(seconds=30) and str(trigger.timezone) == "America/New_York"
    assert func is scheduler._run_auto_buy_us


def test_runner_schema_not_ready(tmp_path, monkeypatch):
    from trading.auto_buy_us import runner
    path = tmp_path / "missing.sqlite"
    monkeypatch.setenv("AUTO_BUY_US_RT_MODE", "SHADOW")
    monkeypatch.setenv("AUTO_BUY_US_RT_JOURNAL_PATH", str(path))
    sent = []
    monkeypatch.setattr(runner, "notifier", lambda sev, text: sent.append((sev, text)) or True)
    runner._SCHEMA_NOTICES.clear()
    assert runner.auto_buy_us_tick()["status"] == "SCHEMA_NOT_READY"
    assert runner.auto_buy_us_tick()["status"] == "SCHEMA_NOT_READY"
    assert not path.exists()
    assert len(sent) == 1 and sent[0][0] == "WARN"


def test_runner_off_and_no_journal(monkeypatch):
    from trading.auto_buy_us import runner
    monkeypatch.setenv("AUTO_BUY_US_RT_MODE", "OFF")
    assert runner.auto_buy_us_tick()["status"] == "OFF"
    monkeypatch.setenv("AUTO_BUY_US_RT_MODE", "SHADOW")
    monkeypatch.setenv("AUTO_BUY_US_RT_JOURNAL_PATH", "")
    assert runner.auto_buy_us_tick()["status"] == "NO_JOURNAL"


def test_runner_busy_and_error(tmp_path, monkeypatch):
    from trading.auto_buy_us import runner
    p = str(tmp_path / "j.sqlite")
    upgrade_journal(p, allow_create=True)
    monkeypatch.setenv("AUTO_BUY_US_RT_MODE", "SHADOW")
    monkeypatch.setenv("AUTO_BUY_US_RT_JOURNAL_PATH", p)
    monkeypatch.setattr(runner, "Engine", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    assert runner.auto_buy_us_tick()["status"] == "ERROR"
    assert runner._LOCK.acquire(blocking=False)
    try:
        assert runner.auto_buy_us_tick() == {"status": "BUSY"}
    finally:
        runner._LOCK.release()


# ── 최종 리뷰 수정 (I1·I2): 마감 이후 시세, 개장 30분 뒤 재시작 ─────────
def test_quote_received_after_close_is_invalid_and_not_used(env):
    # 마감 뒤에 받은 시세(89, 손절가 92 아래)를 썼다면 즉시 STOP_EXIT 가 생겼을 것이다
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", lambda t: D(100) if t < at(TUE, 15, 50) else (D(95) if t < at(TUE, 16) else D(89)))
    env.tick(at(TUE, 9, 31))
    env.tick(at(TUE, 9, 33))
    assert {o["state"] for o in env.orders(side="BUY")} == {"FILLED"}
    env.tick(at(TUE, 15, 52))
    assert env.orders(side="SELL") == []
    before = env.q("SELECT id, last_valid_price, last_valid_at FROM abu_positions ORDER BY id")

    def late(kind, ticker):             # tick 은 마감 전에 시작했지만 응답은 16:00 이후에 받는다
        env.clock.set(at(TUE, 16, 0, 5))
    env.market.hook = late
    env.tick(at(TUE, 15, 59, 50))
    assert env.orders(side="SELL") == []
    assert {p["state"] for p in env.q("SELECT state FROM abu_positions")} == {"OPEN"}
    assert env.q("SELECT id, last_valid_price, last_valid_at FROM abu_positions ORDER BY id") == before
    last = env.q("SELECT valid, invalid_reason FROM abu_quotes ORDER BY id DESC LIMIT 1")[0]
    assert last == {"valid": 0, "invalid_reason": "AFTER_CLOSE"}


def test_regular_loop_stops_at_close(env):
    # 장중 내내 조회 대상이 되도록 포지션을 연다 (WORKING 매수는 10:30 에 끝나 그 뒤에는 조회 대상이 아니다)
    env.plan_monday(("AAA", "BBB"))
    env.market.set_price("AAA", 100)
    env.market.set_price("BBB", 100)
    env.tick(at(TUE, 9, 31))
    env.tick(at(TUE, 9, 33))
    assert {o["state"] for o in env.orders(side="BUY")} == {"FILLED"}

    def late(kind, ticker):             # 첫 종목 조회 중에 마감 시각이 지난다
        env.clock.set(at(TUE, 16, 0, 1))
    env.market.hook = late
    n = len(env.market.calls)
    env.tick(at(TUE, 15, 59, 55))
    assert [c[2] for c in env.market.calls[n:]] == ["AAA"]


def test_restart_after_open_window_never_starts_planned(env):
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 100)
    env.tick(at(TUE, 11, 0))            # 그날 첫 tick 이 개장 90분 뒤
    orders = env.orders(side="BUY")
    assert {o["state"] for o in orders} == {"NOT_STARTED"}
    assert {o["end_reason"] for o in orders} == {"NO_VALID_QUOTE_30M"}


# ── I3: NEEDS_REVIEW 포지션은 가격만 감시한다 ─────────────────────────
def test_needs_review_positions_are_priced_but_never_acted_on(env):
    from trading.auto_buy_us import ledger, report
    _open_position(env)
    with env.store.tx() as db:
        for p in db.execute("SELECT id FROM abu_positions").fetchall():
            ledger.needs_review(db, p["id"], "TEST", env.clock())
    env.tick(at(TUE, 16, 1))
    env.market.set_price("AAA", 80)          # 손절가 아래여도 매도하지 않는다
    n = len([c for c in env.market.calls if c[1] == "quote"])
    env.tick(at(WED, 9, 31))
    assert len([c for c in env.market.calls if c[1] == "quote"]) == n + 1
    rows = env.q("SELECT state, last_valid_price, last_valid_at FROM abu_positions")
    assert {r["state"] for r in rows} == {"NEEDS_REVIEW"}
    assert {r["last_valid_price"] for r in rows} == {"80"}
    assert {r["last_valid_at"] for r in rows} == {at(WED, 9, 31)}
    assert env.orders(side="SELL") == []
    with env.store.tx() as db:
        perf = report.close_day(db, "2026-11-25", at(WED, 16, 1))
    # 평가는 있다(미평가 0). 다만 그날 시세가 09:31 한 건뿐이라 감시 공백(Task 5)이 있어 성과 확정은 불가(INCOMPLETE)다.
    assert {r["unpriced"] for r in perf if r["strategy"] in ("B00", "B01")} == {0}
    assert {r["status"] for r in perf} == {"INCOMPLETE"}


# ── I8: BLOCKED 전이 ─────────────────────────────────────────────────
def test_kill_switch_blocks_planned_at_expiry_without_calls(env):
    env.plan_monday(("AAA",))
    n = len(env.market.calls)
    eng = env.new_engine("A", dataclasses.replace(env.settings, kill=True))
    assert env.tick(at(TUE, 9, 45), eng)["status"] == "KILLED"
    assert {o["state"] for o in env.orders()} == {"PLANNED"}          # 30분 기한 전에는 그대로
    assert env.tick(at(TUE, 10, 0), eng)["status"] == "KILLED"
    assert {(o["state"], o["end_reason"]) for o in env.orders()} == {("BLOCKED", "KILLED")}
    assert len(env.market.calls) == n


def test_kill_switch_blocks_planned_at_session_close(env, monkeypatch):
    env.plan_monday(("AAA",))
    eng = env.new_engine("A", dataclasses.replace(env.settings, kill=True))
    # 30분 처리 없이 마감까지 간 PLANNED (예: 30분 시점 쓰기 실패)
    monkeypatch.setattr(eng, "_expire_not_started", lambda *a, **k: None)
    env.tick(at(TUE, 16, 1), eng)
    assert {(o["state"], o["end_reason"]) for o in env.orders()} == {("BLOCKED", "KILLED")}


def test_insufficient_sleeve_cash_blocks_before_start(env):
    from trading.auto_buy_us import ledger
    from trading.auto_buy_us.sizing import unit_cost
    env.plan_monday(("AAA", "BBB"))
    b00 = {o["ticker"]: o for o in env.orders(strategy="B00")}
    need = {t: ledger._cents(o["qty"] * ledger._per_unit(unit_cost, D(o["limit_price"]))) for t, o in b00.items()}
    with env.store.tx() as db:      # AAA 는 시작 가능, BBB 는 AAA 예약분을 빼면 부족
        db.execute("UPDATE abu_sleeves SET cash=? WHERE strategy='B00'", (str(need["AAA"] + need["BBB"] - D("0.01")),))
    env.market.set_price("AAA", 105)
    env.market.set_price("BBB", 105)
    env.tick(at(TUE, 9, 31))
    st = {o["ticker"]: (o["state"], o["end_reason"]) for o in env.orders(strategy="B00")}
    assert st == {"AAA": ("WORKING", None), "BBB": ("BLOCKED", "INSUFFICIENT_CASH")}
    assert {o["state"] for o in env.orders(strategy="B01")} == {"WORKING"}
    assert env.events("LEDGER_ERROR") == []


# ── I6·m8: 알림 중복 억제와 마무리 쓰기 ─────────────────────────
def test_error_dedupe_per_step_and_message(env):
    from trading.auto_buy_us.ledger import StaleState
    e = env.engine
    t0 = env.clock()
    for i in range(3):
        e._note_error("position", {"position_id": 1}, StaleState("x"))
        e._note_error("position", {"position_id": 2}, StaleState("y"))
        e._flush_errors(t0 + i * 30)
    assert len(env.events("LEDGER_ERROR")) == 2
    e._note_error("position", {"position_id": 1}, StaleState("x"))
    e._flush_errors(t0 + 3601)                       # 창이 지나면 다시 알림
    assert len(env.events("LEDGER_ERROR")) == 3
    with env.store.read() as db:
        kept = Store.get_runtime(db, "error_dedupe")
    assert len(kept) == 1                            # 창 밖 항목은 정리된다


def test_tick_error_is_deduped(env):
    env.engine._after_close = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("bug"))
    assert env.tick(at(MON, 17))["status"] == "ERROR"
    assert env.tick(at(MON, 17, 1))["status"] == "ERROR"
    ev = env.events("TICK_ERROR")
    assert len(ev) == 1 and ev[0]["level"] == "URGENT"


def test_read_access_block_is_warn_and_deduped(env, monkeypatch):
    from trading.auto_buy_us import market as market_mod
    from trading.auto_stop import settings as s01_settings
    from trading.auto_buy_us.engine import Engine
    env.plan_monday(("AAA",))
    monkeypatch.setattr(s01_settings, "read_access_block_reason", lambda: "조회 스위치 꺼짐")
    eng = Engine(env.store, lambda b, f: market_mod.build_market_data(env.settings, b), env.settings,
                 session_factory=env.factory, budget=env.budget, clock=env.clock, lock=env.lock)
    env.tick(at(TUE, 9, 31), eng)
    env.tick(at(TUE, 9, 33), eng)
    assert env.events("LEDGER_ERROR") == []
    ev = env.events("READ_BLOCKED")
    assert len(ev) == 1 and ev[0]["level"] == "WARN"


# ── T8: 주문가능금액 불명 → LIVE 차단 표시 ────────────────────────────
def test_unknown_orderable_cash_marks_live_block(env):
    env.market.snapshot = AccountSnapshot(0.0, D("100000"), None, 0, True, "fc_ord_alowa 없음")
    env.plan_monday()
    assert env.q("SELECT * FROM abu_sleeves")
    blocks = {d["live_block_reason"] for d in env.q("SELECT live_block_reason FROM abu_decisions "
                                                     "WHERE verdict='PLANNED'")}
    assert blocks == {"LIVE_ORDERABLE_CASH_UNKNOWN"}


# ── 마감 뒤 처리 (작업 10): 보고 재생성 · 계획 보류 · 알림 최소 한 번 ─────────────────────────────────
def _runtime(env, key):
    with env.store.read() as db:
        return Store.get_runtime(db, key)


def test_missed_days_listed_not_regenerated(env):
    """월 계획 → 화~목 다운 → 금 13:01 tick: 직전 마감 세션(금) 보고 1건만 만든다. 화·수는 만들지 않는다 (R4)."""
    env.auto_preopen = False                                         # 화~금 다운 (장전 tick 도 없다)
    env.plan_monday()
    env.tick(at(MON, 17, 5))
    assert env.reports == ["2026-11-23"] and env.report_late == [False]
    env.tick(at(FRI, 13, 1))                                         # 조기 마감 13:00 → 금 보고는 제때
    assert env.reports == ["2026-11-23", "2026-11-27"] and env.report_late == [False, False]
    assert _runtime(env, "last_report_day") == "2026-11-27"
    env.tick(at(FRI, 13, 4))
    assert env.reports == ["2026-11-23", "2026-11-27"]
    # 화·수 daily_perf 행은 없다 (엔진 테스트의 reporter 는 기록하지 않으므로 실제 report 모듈로도 확인: test_missed_days_listed_in_report)


def test_engine_passes_its_calendar_to_reporter(env):
    """보고서는 엔진과 같은 추가 휴장·조기폐장 달력을 받는다 (Codex rev4 P2)."""
    env.auto_preopen = False
    env.settings = dataclasses.replace(env.settings, extra_closed_dates=frozenset({"2026-11-25"}),
                                       extra_early_close_dates=frozenset({"2026-11-24"}))
    env.engine = env.new_engine("A", settings=env.settings)
    env.plan_monday()
    env.tick(at(MON, 17, 5))
    assert env.report_calendar[-1] == (frozenset({"2026-11-25"}), frozenset({"2026-11-24"}))


def test_real_reporter_uses_engine_early_close_calendar(env):
    """실제 report.session_reporter: 임시 조기폐장일(13:00)에 13:00 이후 시세가 없어도 손절 감시 공백·INCOMPLETE 가 아니다."""
    from trading.auto_buy_us import report
    env.settings = dataclasses.replace(env.settings, extra_early_close_dates=frozenset({"2026-11-24"}))
    env.engine = make_engine(env.store, env.settings, env.clock, env.market, env.budget, env.factory,
                             lock=env.lock, notifier=lambda sev, text: True, reporter=report.session_reporter)
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 100)
    env.run(TUE, (9, 31), (13, 6), step=1)                            # 13:00 마감 뒤 tick 에서 보고가 만들어진다
    assert [r["state"] for r in env.q("SELECT state FROM abu_positions WHERE strategy='B00'")] == ["OPEN"]
    perf = env.q("SELECT status, unpriced FROM abu_daily_perf WHERE strategy='B00' AND day='2026-11-24'")
    text = env.q("SELECT details_json FROM abu_system_events WHERE kind='DAILY_REPORT' "
                 "AND json_extract(details_json,'$.day')='2026-11-24'")[0]["details_json"]
    assert "손절 감시 공백: 0건" in text
    assert [(r["status"], r["unpriced"]) for r in perf] == [("COMPLETE", 0)]


def test_late_single_report_when_next_session_open(env):
    """수요일 마감 뒤 금 10:00 첫 tick: 수요일 보고 하나만, 다음 세션 개장 뒤라 late."""
    env.auto_preopen = False
    env.plan_monday()
    env.tick(at(MON, 17, 5))
    env.tick(at(FRI, 10, 0))
    assert env.reports == ["2026-11-23", "2026-11-25"] and env.report_late == [False, True]


def test_report_failure_does_not_block_and_retries(env):
    env.auto_preopen = False                                         # 화~금 다운 (장전 tick 도 없다)
    env.plan_monday()
    env.tick(at(MON, 17, 5))
    env.report_fail = {"2026-11-25"}
    env.tick(at(FRI, 10, 0))
    # 직전 마감 세션(수) 보고 실패 → last_report_day 는 그대로. 다른 처리(Tue PLANNED 만료)는 계속한다.
    assert env.reports == ["2026-11-23"] and _runtime(env, "last_report_day") == "2026-11-23"
    ev = env.events("REPORT_FAILED")
    assert len(ev) == 1 and ev[0]["level"] == "URGENT"
    assert {o["state"] for o in env.orders()} == {"NOT_STARTED"}
    env.report_fail = set()
    env.tick(at(FRI, 10, 3))
    assert env.reports == ["2026-11-23", "2026-11-25"]               # 화는 복원하지 않는다
    assert _runtime(env, "last_report_day") == "2026-11-25"


def test_first_run_reports_only_last_session(env):
    env.auto_preopen = False                                         # 화~금 다운 (장전 tick 도 없다)
    env.plan_monday()                                                # last_report_day 없음, 슬리브는 방금 생겼다
    assert _runtime(env, "last_report_day") is None and env.reports == []
    env.tick(at(FRI, 10, 0))
    assert env.reports == ["2026-11-25"] and _runtime(env, "last_report_day") == "2026-11-25"


def test_no_report_without_sleeves(env):
    env.market.snapshot = AccountSnapshot(0.0, None, None, None, False, "x")
    env.scan(MON, ["AAA"])
    env.market.exchanges["AAA"] = "NAS"
    env.tick(at(MON, 17))
    env.tick(at(MON, 17, 5))
    assert env.reports == [] and _runtime(env, "last_report_day") is None


def _plan_tuesday_with_unknown(env, *, resolve=False):
    from tests.auto_buy_us_fakes import ScriptedExecutor
    from trading.auto_buy_us.executor import CancelResult
    ex = env.use(ScriptedExecutor(never_fill=True), reprice=True)
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 103)
    env.tick(at(TUE, 9, 31))
    for o in env.orders(side="BUY"):
        ex.cancel_script[o["id"]] = [CancelResult("UNKNOWN")]
    env.tick(at(TUE, 9, 36))
    assert {o["state"] for o in env.orders(side="BUY")} == {"UNKNOWN"}
    env.scan(TUE, ["CCC"])
    env.market.exchanges["CCC"] = "NAS"
    return ex


def test_plan_held_while_prior_buy_unresolved(env):
    """화요일 UNKNOWN 이 남으면 화 마감 뒤 수요일 계획을 만들지 않고 PLAN_HELD(URGENT). 해소되면 계획한다."""
    from trading.auto_buy_us.executor import CancelResult
    ex = _plan_tuesday_with_unknown(env)
    env.tick(at(TUE, 17))
    env.tick(at(TUE, 17, 5))
    assert env.q("SELECT * FROM abu_decisions WHERE session_day='2026-11-25'") == []
    ev = env.events("PLAN_HELD")
    assert len(ev) == 1 and ev[0]["level"] == "URGENT"
    assert '"reason": "OPEN_PRIOR_BUY"' in ev[0]["details_json"] and "2026-11-25" in ev[0]["details_json"]
    assert any(sev == "URGENT" and "PLAN_HELD" in text for sev, text in env.notes)
    for o in env.orders(side="BUY"):
        ex.cancel_script[o["id"]] = [CancelResult("CANCELLED")]
    env.tick(at(TUE, 17, 10))                                        # 취소 확정(해소) → 같은 tick 은 아직 보류일 수 있다
    env.tick(at(TUE, 17, 15))
    assert {d["session_day"] for d in env.q("SELECT * FROM abu_decisions WHERE ticker='CCC'")} == {"2026-11-25"}
    assert env.orders(ticker="CCC")


def test_plan_held_on_recovery_hold(env):
    env.scan(MON, ["AAA"])
    env.market.exchanges["AAA"] = "NAS"
    env.tick(at(MON, 15))                                            # 잠금·복구 점검 통과 (이후 _recover 는 다시 안 돈다)
    with env.store.tx() as db:
        Store.set_runtime(db, "recovery_hold", {"reason": "사람 확인 필요", "at": 1.0, "pid": 1})
    assert env.tick(at(MON, 17))["status"] == "OK"
    assert env.q("SELECT * FROM abu_decisions") == []
    ev = env.events("PLAN_HELD")
    assert len(ev) == 1 and ev[0]["level"] == "URGENT" and '"reason": "RECOVERY_HOLD"' in ev[0]["details_json"]
    with env.store.tx() as db:
        db.execute("DELETE FROM abu_runtime WHERE key='recovery_hold'")
    env.tick(at(MON, 17, 5))
    assert env.q("SELECT * FROM abu_decisions WHERE session_day='2026-11-24'")


def test_consecutive_error_hold_does_not_hold_plan_and_clears_on_first_quote(env):
    """연속 오류 보류(consecutive_errors ≥ 한도)는 계획을 막지 않는다 (막으면 시세 조회가 없어 오류가 풀리지 않는 교착).
    다음 세션 첫 유효 시세에서 주문은 BLOCKED(ERROR_HOLD)로 끝나고 오류 횟수는 해제되며, 그 다음 세션 계획은 정상 시작한다.
    계획 전체를 보류하는 영속 보류는 사람이 지우는 recovery_hold 뿐이다 (PLAN_HELD 사유 RECOVERY_HOLD)."""
    env.scan(MON, ["AAA"])
    env.market.exchanges["AAA"] = "NAS"
    env.market.set_price("AAA", 103)
    env.tick(at(MON, 15))
    with env.store.tx() as db:
        Store.set_runtime(db, "consecutive_errors", env.settings.max_consecutive_errors)
    env.tick(at(MON, 17))
    assert env.events("PLAN_HELD") == []
    assert env.q("SELECT * FROM abu_decisions WHERE session_day='2026-11-24' AND verdict='PLANNED'")
    assert _runtime(env, "consecutive_errors") >= env.settings.max_consecutive_errors
    env.tick(at(TUE, 9, 31))
    assert {(o["state"], o["end_reason"]) for o in env.orders(side="BUY")} == {("BLOCKED", "ERROR_HOLD")}
    assert not _runtime(env, "consecutive_errors")
    env.scan(TUE, ["BBB"])
    env.market.exchanges["BBB"] = "NAS"
    env.market.set_price("BBB", 103)
    env.tick(at(TUE, 17))
    env.tick(at(WED, 9, 31))
    assert {o["state"] for o in env.orders(ticker="BBB")} == {"WORKING"}


def test_expire_failure_then_retry_plans_once(env, monkeypatch):
    """review2 P1-2 '마감 실패 뒤 신규 계획 없음' 테스트의 대체 안전 시험.

    만료 쓰기 실패 → 이전 세션 BUY(PLANNED)가 열린 채로 남아 다음 계획을 만들지 않는다 → 다음 tick 에 만료 성공 → 계획 정확히 1회.
    """
    from trading.auto_buy_us import engine as eng_mod
    env.plan_monday(("AAA",))
    assert {o["state"] for o in env.orders()} == {"PLANNED"}
    env.scan(TUE, ["CCC"])
    env.market.exchanges["CCC"] = "NAS"
    real = eng_mod.ledger.end_buy
    monkeypatch.setattr(eng_mod.ledger, "end_buy", lambda *a, **k: (_ for _ in ()).throw(OSError("disk I/O error")))
    env.tick(at(TUE, 17))
    assert {o["state"] for o in env.orders(ticker="AAA")} == {"PLANNED"}
    assert env.q("SELECT * FROM abu_decisions WHERE ticker='CCC'") == []
    assert len(env.events("PLAN_HELD")) == 1
    monkeypatch.setattr(eng_mod.ledger, "end_buy", real)
    env.tick(at(TUE, 17, 5))
    assert {o["state"] for o in env.orders(ticker="AAA")} == {"NOT_STARTED"}
    n = len(env.q("SELECT * FROM abu_decisions WHERE ticker='CCC'"))
    assert n == 3 and len(env.orders(ticker="CCC")) == 3
    env.tick(at(TUE, 17, 10))
    assert len(env.q("SELECT * FROM abu_decisions WHERE ticker='CCC'")) == n       # 계획은 한 번만


def test_notify_marks_after_send_and_retries_on_failure(env):
    """review2 notify 시험(inflight 기반) 대체: 보낸 뒤에만 notified=1, 실패하면 다음 tick 에 다시 보낸다, inflight 상태 없음."""
    with env.store.tx() as db:
        Store.event(db, "WARN", "X_WARN", 1.0, a=1)
        Store.event(db, "INFO", "DAILY_REPORT", 1.0, day="2026-11-23", text="보고 본문")
        Store.event(db, "INFO", "OTHER_INFO", 1.0)
    sent, fail = [], {"on": True}

    def notifier(sev, text):
        if fail["on"]:
            raise RuntimeError("slack down")
        sent.append((sev, text))
        return True
    eng = make_engine(env.store, env.settings, env.clock, env.market, env.budget, env.factory, lock=env.lock,
                      notifier=notifier)
    eng._notify()
    assert sent == [] and [r["notified"] for r in env.q("SELECT notified FROM abu_system_events ORDER BY id")] == [0, 0, 0]
    fail["on"] = False
    eng._notify()
    assert [t.split(" ")[0] for _, t in sent] == ["X_WARN", "보고"]
    assert [r["notified"] for r in env.q("SELECT notified FROM abu_system_events ORDER BY id")] == [1, 1, 0]
    eng._notify()
    assert len(sent) == 2
    assert env.q("SELECT * FROM abu_runtime WHERE key='notify_inflight'") == []
    eng2 = make_engine(env.store, env.settings, env.clock, env.market, env.budget, env.factory, lock=env.lock,
                       notifier=lambda sev, text: False)          # 전송 거부(False)도 표시하지 않는다
    with env.store.tx() as db:
        Store.event(db, "URGENT", "Y_URGENT", 2.0)
    eng2._notify()
    assert env.q("SELECT notified FROM abu_system_events WHERE kind='Y_URGENT'")[0]["notified"] == 0


def test_notify_send_ok_but_mark_fails_resends_next_tick(env, monkeypatch):
    """전송 성공 뒤 notified=1 기록 tx 가 실패하면 표시되지 않아 다음 tick 에 다시 보낸다 (최소 한 번, 결정 8)."""
    with env.store.tx() as db:
        Store.event(db, "URGENT", "Z_URGENT", 1.0)
    sent = []
    eng = make_engine(env.store, env.settings, env.clock, env.market, env.budget, env.factory, lock=env.lock,
                      notifier=lambda sev, text: sent.append(text) or True)
    real = eng.store.tx

    def broken():
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(eng.store, "tx", broken)
    eng._notify()
    assert len(sent) == 1 and env.q("SELECT notified FROM abu_system_events")[0]["notified"] == 0
    monkeypatch.setattr(eng.store, "tx", real)
    eng._notify()
    assert len(sent) == 2 and env.q("SELECT notified FROM abu_system_events")[0]["notified"] == 1


def test_report_read_failure_does_not_skip_plan(env, monkeypatch):
    """_catch_up_reports 의 첫 읽기가 실패해도 오류만 남기고 이어서 계획한다."""
    from trading.auto_buy_us import engine as eng_mod
    env.plan_monday()                                                # 슬리브 생성
    env.scan(TUE, ["CCC"])
    env.market.exchanges["CCC"] = "NAS"
    orig = eng_mod.Store.get_runtime

    def flaky(db, key):
        if key == "last_report_day":
            raise sqlite3.OperationalError("database is locked")
        return orig(db, key)
    monkeypatch.setattr(eng_mod.Store, "get_runtime", staticmethod(flaky))
    env.tick(at(TUE, 17))
    assert env.q("SELECT * FROM abu_decisions WHERE ticker='CCC' AND verdict='PLANNED'")
    ev = env.events("LEDGER_BUSY") + env.events("REPORT_FAILED")
    assert ev


def test_held_trigger_exits_on_first_valid_quote_after_hold(env):
    """rev4 #4 로 바뀐 동작: 연속 오류 보류를 푸는 첫 유효 시세는 그 시세로 바로 손절을 판정한다
    (이전 D2: 청산을 미루고 다음 유효 시세로 넘김 → 손절이 한 tick 늦어지는 결함)."""
    _open_position(env)
    before = env.q("SELECT id, last_valid_price FROM abu_positions ORDER BY id")
    with env.store.tx() as db:
        Store.set_runtime(db, "consecutive_errors", env.settings.max_consecutive_errors)
    env.market.set_price("AAA", D(85))
    out = env.tick(at(TUE, 9, 40))
    assert out["status"] == "ERROR_HOLD"
    assert not _runtime(env, "consecutive_errors")                        # 유효 시세로 보류는 풀렸다
    closed = env.q("SELECT state, exit_price FROM abu_positions WHERE state='CLOSED'")
    assert before and {p["exit_price"] for p in closed} == {"85"}        # rev4 #4: 보류를 푸는 첫 유효 시세로 바로 청산


def test_held_jump_recovery_quote_is_reconfirmed_and_exits_at_second_quote(env):
    """보류(연속 오류) 중이어도 유효 시세는 보류를 풀며, 급변이면 재확인(두 번째 조회, 추가 HTTP 1건) 뒤 두 번째 시세로 청산한다."""
    _open_position(env)
    with env.store.tx() as db:
        Store.set_runtime(db, "consecutive_errors", env.settings.max_consecutive_errors)
    seq = iter([D("60.00"), D("60.50")])                      # 100 → 60 급변 회복 시세, 재확인 60.50 일치
    env.market.set_price("AAA", lambda t: next(seq))
    n = len([c for c in env.market.calls if c[1] == "quote"])
    out = env.tick(at(TUE, 9, 40))
    assert out["status"] == "ERROR_HOLD"
    assert len([c for c in env.market.calls if c[1] == "quote"]) == n + 2     # 보류 중 조회 1건 + 재확인 1건
    closed = env.q("SELECT state, exit_price, exit_reason FROM abu_positions WHERE state='CLOSED'")
    assert closed and {(p["exit_price"], p["exit_reason"]) for p in closed} == {("60.50", "STOP")}


def _window_end_metrics(env, price):
    from tests.auto_buy_us_fakes import ScriptedExecutor
    from trading.auto_buy_us import report
    env.use(ScriptedExecutor(never_fill=True))
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", price)
    env.run(TUE, (9, 31), (10, 33))
    with env.store.read() as db:
        return report.metrics(db, "B00", "2026-11-24"), report.daily_report(db, "2026-11-24")


def test_window_end_cancel_with_observation_gap_is_unobserved(env):
    """10:30 WINDOW_END 로 끝난 미체결도 WORKING 구간 공백이 있으면 정상 미체결이 아니다 (체결률 분모 제외, 미관측 1)."""
    m, text = _window_end_metrics(env, lambda t: None if at(TUE, 9, 40) <= t < at(TUE, 10, 29) else D(105))
    assert m["unobserved"] == 1 and m["fill_rate"] is None
    assert "미관측 매수 3건" in text          # 전략 3개 각각 1건


def test_window_end_cancel_without_gap_counts_as_unfilled(env):
    m, _text = _window_end_metrics(env, D(105))
    assert m["unobserved"] == 0 and m["fill_rate"] == 0.0
