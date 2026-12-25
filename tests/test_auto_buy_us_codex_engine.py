"""Codex 리뷰(1a17bf1) P2 감시·급변 3건, P3 장전 전송 기한."""
from __future__ import annotations

import sqlite3

import pytest

from tests.auto_buy_us_fakes import FakeClock, FakeKiwoomAdapter, ny_ts, orderbook
from tests.test_auto_buy_us_engine import MON, env  # noqa: F401  (픽스처)
from tests.test_auto_buy_us_review2 import TUE, _open_position, at
from trading.auto_buy_us import report
from trading.auto_buy_us.limiter import BudgetExhausted, CallBudget, RateLimited, S01Yield, ThrottledSession
from trading.auto_buy_us.market import AuthFailed
from trading.auto_buy_us.settings import Settings
from trading.auto_buy_us.store import Store


def _two_tickers(env):  # noqa: F811
    """첫 로트는 AAA, 나머지는 BBB 로 바꾼 보유 상태."""
    _open_position(env)
    ids = [r["id"] for r in env.q("SELECT id FROM abu_positions WHERE state='OPEN' ORDER BY id")]
    with env.store.tx() as db:
        for i in ids[1:]:
            db.execute("UPDATE abu_positions SET ticker='BBB' WHERE id=?", (i,))
    return len(ids) - 1


def _hold(env):  # noqa: F811
    with env.store.tx() as db:
        Store.set_runtime(db, "consecutive_errors", env.settings.max_consecutive_errors)


def _asked(env):  # noqa: F811
    return [c[2] for c in env.market.calls if c[1] == "quote"]


# ── 한 종목의 시세 오류 ────────────────────────────────────────────
def test_hold_rotates_so_other_tickers_keep_their_stop(env):  # noqa: F811
    n = _two_tickers(env)
    _hold(env)
    env.market.set_price("AAA", None)
    env.market.set_price("BBB", 85)
    env.market.calls.clear()
    env.tick(at(TUE, 10, 0))
    assert len(_asked(env)) == 1                               # 보류 중 tick 당 1건 제한은 그대로다
    env.tick(at(TUE, 10, 0, 30))
    assert "BBB" in _asked(env)
    assert len(env.q("SELECT id FROM abu_positions WHERE ticker='BBB' AND state='CLOSED'")) == n


def test_all_day_error_on_one_ticker_never_stops_the_rest(env):  # noqa: F811
    """장애 주입: AAA 만 하루 종일 무효, 중간에 전체 장애로 보류가 걸려도 BBB 는 계속 감시되고 늦은 급락에 청산된다."""
    n = _two_tickers(env)
    env.market.set_price("AAA", None)
    outage = (at(TUE, 11, 0), at(TUE, 11, 30))
    env.market.set_price("BBB", lambda t: None if outage[0] <= t < outage[1] else (85 if t >= at(TUE, 15, 0) else 100))
    env.run(TUE, (9, 31), (15, 30), step=1)
    b = sorted(c[0] for c in env.market.calls if c[1] == "quote" and c[2] == "BBB" and c[0] < at(TUE, 15, 0))
    assert max(y - x for x, y in zip(b, b[1:])) <= 180
    assert len(env.q("SELECT id FROM abu_positions WHERE ticker='BBB' AND state='CLOSED'")) == n


def test_unexpected_error_on_one_ticker_is_isolated(env):  # noqa: F811
    n = _two_tickers(env)
    env.market.set_price("BBB", 85)

    def hook(kind, ticker):
        if kind == "quote" and ticker == "AAA":
            raise TypeError("예상 밖 응답")
    env.market.hook = hook
    env.tick(at(TUE, 10, 0))
    assert len(env.q("SELECT id FROM abu_positions WHERE ticker='BBB' AND state='CLOSED'")) == n
    assert env.events("QUOTE_ERROR")


@pytest.mark.parametrize("exc", [RateLimited("429"), AuthFailed("8005"), BudgetExhausted("상한")])
def test_global_stops_still_stop_the_whole_tick(env, exc):  # noqa: F811
    _two_tickers(env)
    env.market.calls.clear()

    def hook(kind, ticker):
        raise exc
    env.market.hook = hook
    env.tick(at(TUE, 10, 0))
    assert len(_asked(env)) == 1


# ── 급변 미확인: 기록 실패·지표 일치 ─────────────────────────────────
def _jump_at_close(env):  # noqa: F811
    _open_position(env)
    env.run(TUE, (9, 31), (15, 55), step=4)
    env.tick(at(TUE, 15, 57))
    env.market.set_price("AAA", 60)
    n = {"n": 0}

    def hook(kind, ticker):
        n["n"] += kind == "quote"
        if n["n"] and n["n"] % 2 == 0:
            raise S01Yield("양보")
    env.market.hook = hook


def _close(env):  # noqa: F811
    with env.store.tx() as db:
        rows = [r for r in report.close_day(db, TUE.isoformat(), at(TUE, 16, 1)) if r["entries"]]
        return [(r, report.metrics(db, r["strategy"], day=TUE.isoformat())) for r in rows]


def _assert_unvalued(env):  # noqa: F811
    out = _close(env)
    assert out
    for row, m in out:
        assert (row["status"], row["unpriced"], m["missing_data"]) == ("INCOMPLETE", 1, 1)
        assert m["avg_r_incl_open"] is None and m["avg_r_unpriced_excluded"] == 1
        assert m["current_heat"] is None and m["current_heat_status"] == "UNPRICED"


def test_unconfirmed_jump_is_unvalued_everywhere(env):  # noqa: F811
    _jump_at_close(env)
    env.run(TUE, (15, 58), (15, 59), step=1)
    _assert_unvalued(env)


def test_deferred_event_write_failure_does_not_make_complete(env, monkeypatch):  # noqa: F811
    _jump_at_close(env)
    real = Store.event

    def event(db, level, kind, *a, **k):
        if kind == "JUMP_CONFIRM_DEFERRED":
            raise sqlite3.OperationalError("database is locked")
        return real(db, level, kind, *a, **k)
    monkeypatch.setattr(Store, "event", staticmethod(event))
    env.run(TUE, (15, 58), (15, 59), step=1)
    _assert_unvalued(env)


def _break_quote_tx(env, monkeypatch, broken):  # noqa: F811
    from trading.auto_buy_us import ledger
    real = ledger.record_quote

    def record(db, q):
        if broken["on"] and q.source != "PREOPEN":
            raise sqlite3.OperationalError("database is locked")
        return real(db, q)
    monkeypatch.setattr(ledger, "record_quote", record)


def test_quote_write_failure_near_close_does_not_make_complete(env, monkeypatch):  # noqa: F811
    """급변 시세를 저널에 전혀 쓰지 못한 채 마감해도, 다음 tick 이 마감 전에 미확인으로 남긴다."""
    from trading.auto_buy_us import engine as eng_mod
    _jump_at_close(env)
    env.market.hook = None
    broken = {"on": True}
    _break_quote_tx(env, monkeypatch, broken)
    env.run(TUE, (15, 58), (15, 59), step=1)
    assert eng_mod is not None
    broken["on"] = False
    env.tick(at(TUE, 16, 1))
    _assert_unvalued(env)


def test_restart_after_unrecorded_quote_does_not_make_complete(env, monkeypatch):  # noqa: F811
    """기록하지 못한 채 프로세스가 죽으면 api_phase 가 남아 새 작업자가 보유 로트를 미확인으로 본다."""
    from trading.auto_buy_us import engine as eng_mod
    from trading.auto_buy_us.worker import WorkerLock
    _jump_at_close(env)
    env.market.hook = None
    broken = {"on": True}
    _break_quote_tx(env, monkeypatch, broken)
    real_tx, dead = env.store.tx, {"on": False}

    def tx():
        if dead["on"]:
            raise sqlite3.OperationalError("database is locked")
        return real_tx()
    monkeypatch.setattr(env.store, "tx", tx)
    env.market.hook = lambda kind, t: dead.update(on=True)     # 조회를 보낸 뒤부터 저널에 쓸 수 없다
    env.tick(at(TUE, 15, 59))
    broken["on"] = dead["on"] = False
    env.market.hook = None
    env.lock.close()
    eng_mod._UNRECORDED.clear()                               # 새 프로세스: 메모리는 비어 있다
    env.lock = WorkerLock(env.path, env.clock)
    env.engine = env.new_engine("B")
    env.tick(at(TUE, 16, 1))
    _assert_unvalued(env)


def test_failed_position_step_is_not_valued_with_old_price(env, monkeypatch):  # noqa: F811
    """시세는 저장됐지만 그 로트의 판정이 실패하면 옛 가격으로 COMPLETE 를 만들지 않는다."""
    from trading.auto_buy_us import ledger
    _open_position(env)
    env.run(TUE, (9, 31), (15, 55), step=4)
    env.tick(at(TUE, 15, 58))
    env.market.set_price("AAA", 85)
    monkeypatch.setattr(ledger, "stop_exit", lambda *a, **k: (_ for _ in ()).throw(ValueError("원장 오류")))
    env.tick(at(TUE, 15, 59))
    _assert_unvalued(env)


def test_next_normal_price_clears_unconfirmed(env):  # noqa: F811
    _jump_at_close(env)
    env.tick(at(TUE, 15, 57, 30))
    env.market.hook = None
    env.market.set_price("AAA", 100)
    env.run(TUE, (15, 58), (15, 59), step=1)
    for row, m in _close(env):
        assert row["status"] == "COMPLETE" and row["unpriced"] == m["missing_data"] == 0
        assert m["current_heat"] is not None and m["avg_r_incl_open"] is not None


# ── 장전 전송 기한 ───────────────────────────────────────────────
def test_preopen_deadline_is_rechecked_after_waiting_for_s01():
    s = Settings(mode="SHADOW", mode_block=None, journal_path="", kill=False)
    clock, end = FakeClock(ny_ts(2026, 11, 24, 9, 29, 28)), ny_ts(2026, 11, 24, 9, 29, 30)
    budget = CallBudget(s, clock=clock, sleep=clock.sleep, s01_active=lambda: clock() < end + 3)
    session, wire = ThrottledSession(budget), FakeKiwoomAdapter({"usa20101": lambda *a: orderbook(100)})
    session.mount("https://", wire)
    with budget.send_until(end), pytest.raises(BudgetExhausted) as info:
        session.request("POST", "https://api.kiwoom.com/api/us/mrkcond", headers={"api-id": "usa20101"}, json={}, timeout=5)
    assert info.value.not_sent and wire.calls == []
    with budget.send_until(end), pytest.raises(BudgetExhausted):
        budget.check_send("usa20101")                          # 어댑터 전송 경계도 같은 기한을 본다
    clock.t = end + 10
    budget.check_send("usa20101")                              # 블록을 벗어나면 정규장 조회에는 영향이 없다


def test_engine_applies_preopen_deadline_and_blocks_only_that_plan(env, monkeypatch):  # noqa: F811
    env.plan_monday(("AAA",))
    env.auto_preopen = False
    env.market.set_price("AAA", 100)
    sent, real = [], env.budget.on_response
    monkeypatch.setattr(env.budget, "on_response", lambda *a, **k: (sent.append(a[0]), real(*a, **k))[1])
    env.budget.s01_active = lambda: env.clock() < at(TUE, 9, 29, 33)
    env.tick(at(TUE, 9, 29, 28))
    assert sent == []
    env.budget.s01_active = None
    env.tick(at(TUE, 9, 29, 45))
    assert {(o["state"], o["end_reason"]) for o in env.orders(side="BUY")} == {("BLOCKED", "PREOPEN_UNVERIFIED")}


@pytest.mark.parametrize("phase", ["x", 1, {"started_at": "어제"}, {"started_at": None}, {"started_at": True}, {}])
def test_damaged_api_phase_does_not_stop_recovery(env, phase):  # noqa: F811
    """재시작 표지의 시각을 읽을 수 없으면 지금 시각으로 본다 (예외로 매 tick 이 멈추지 않는다)."""
    _open_position(env)
    with env.store.tx() as db:
        Store.set_runtime(db, "api_phase", phase)
    env.lock.recovered = False
    assert env.tick(at(TUE, 10, 0))["status"] == "OK"
    assert env.lock.recovered and env.events("API_PHASE_UNCLOSED")


def test_recovery_on_next_day_keeps_yesterdays_unconfirmed_mark(env):  # noqa: F811
    """전일 보고가 밀린 채 다음 날 장전 조회 중 죽어도 전일 표시는 남는다."""
    _jump_at_close(env)
    env.run(TUE, (15, 58), (15, 59), step=1)
    wed = at(TUE, 9, 27) + 86400
    with env.store.tx() as db:
        Store.set_runtime(db, "api_phase", {"started_at": wed})
    env.lock.recovered = False
    env.market.hook = None
    env.clock.t = wed + 30
    assert env.engine._recover(env.clock.t) is None
    _assert_unvalued(env)


@pytest.mark.parametrize("hhmm,unpriced", [((15, 59), 1), ((16, 0, 30), 0)])
def test_unclosed_phase_marks_lots_only_if_regular_quotes_could_be_lost(env, hhmm, unpriced):  # noqa: F811
    """마감 뒤 조회(계좌 참고·거래소 확인) 중에 죽은 것은 정규장 시세를 잃은 것이 아니다."""
    _open_position(env)
    env.run(TUE, (15, 57), (15, 59), step=1)
    with env.store.tx() as db:
        Store.set_runtime(db, "api_phase", {"started_at": at(TUE, *hhmm)})
    env.lock.recovered = False
    env.clock.t = at(TUE, 16, 1)
    assert env.engine._recover(env.clock.t) is None
    assert {row["unpriced"] for row, _ in _close(env)} == {unpriced}


def test_after_close_phase_does_not_replace_the_lost_quote_marker(env, monkeypatch):  # noqa: F811
    """시세를 남기지 못한 채 장후 조회로 넘어가 죽어도, 정규장 표지나 미확인 표시 중 하나는 남아 있다."""
    from trading.auto_buy_us import engine as eng_mod
    _jump_at_close(env)
    env.market.hook = None
    broken = {"on": True}
    _break_quote_tx(env, monkeypatch, broken)
    fail = {"on": True}
    real = eng_mod.Engine._mark_unrecorded

    def mark(self, *a):
        if fail["on"]:
            raise sqlite3.OperationalError("database is locked")
        return real(self, *a)
    monkeypatch.setattr(eng_mod.Engine, "_mark_unrecorded", mark)
    env.tick(at(TUE, 15, 59))
    env.clock.t = at(TUE, 16, 1)
    env.new_engine("A")._mkt()                                 # 장후 스냅샷을 위한 조회 준비, 그 직후 종료
    eng_mod._UNRECORDED.clear()
    broken["on"] = fail["on"] = False
    env.lock.recovered = False
    env.clock.t = at(TUE, 16, 2)
    assert env.new_engine("A")._recover(env.clock.t) is None
    _assert_unvalued(env)
