"""rev4 작업 3: 엔진 리뷰 결함 #2(10:30 이후 가상 체결 추론 금지)·#4(오류 보류 첫 유효 시세)·#7(인증 관측 시각)."""
from __future__ import annotations

from decimal import Decimal as D

import pytest

from tests.auto_buy_us_fakes import ScriptedExecutor
from tests.test_auto_buy_us_engine import TUE, Env, at
from trading.auto_buy_us.executor import CancelResult
from trading.auto_buy_us.store import Store


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    yield e
    e.lock.close()
    e.session.close()
    e.eng.dispose()


def _start_working(env, price=103):
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", price)
    env.tick(at(TUE, 9, 31))
    buys = env.orders(side="BUY", ticker="AAA")
    assert {o["state"] for o in buys} == {"WORKING"}
    return buys


def test_no_virtual_fill_after_manage_end(env):
    """10:30 이후 받은 시세가 지정가 이하여도 가상 체결을 추론하지 않는다. 취소(WINDOW_END)만 한다."""
    _start_working(env)
    env.market.set_price("AAA", 100)                    # 지정가(101.00) 이하
    env.market.hook = lambda kind, ticker: env.clock.set(at(TUE, 10, 30, 5)) if kind == "quote" else None
    env.tick(at(TUE, 10, 29, 55))                       # tick 은 10:30 전에 시작, 시세는 10:30:05 에 수신
    buys = env.orders(side="BUY", ticker="AAA")
    assert {(o["state"], o["end_reason"]) for o in buys} == {("CANCELLED", "WINDOW_END")}
    assert env.q("SELECT * FROM abu_fills") == []
    assert env.q("SELECT * FROM abu_positions") == []


def test_executor_fill_after_deadline_still_recorded(env):
    """기한 뒤에도 executor 가 취소 보고에 실은 체결(누적 4)은 로트에 반영한다."""
    ex = env.use(ScriptedExecutor(never_fill=True))
    buys = _start_working(env)
    ex.cancel_script[buys[0]["id"]] = [CancelResult("CANCELLED", fill_qty=4, fill_price=D("101.00"))]
    env.market.hook = lambda kind, ticker: env.clock.set(at(TUE, 10, 30, 5)) if kind == "quote" else None
    env.tick(at(TUE, 10, 29, 55))
    assert [(f["qty"], f["cum_qty"]) for f in env.q("SELECT qty, cum_qty FROM abu_fills")] == [(4, 4)]
    assert [p["qty"] for p in env.q("SELECT qty FROM abu_positions")] == [4]
    assert [c for c in ex.calls if c[0] == "observe"] == []          # 기한 뒤에는 관측(체결 추론)을 부르지 않는다


def test_first_valid_quote_after_hold_applies_stop(env):
    """연속 오류 보류 중 첫 유효 시세가 손절가 이하면 같은 tick 에 STOP_EXIT, 오류 횟수는 0."""
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 100)
    for m in (31, 34):
        env.tick(at(TUE, 9, m))
    assert env.q("SELECT state FROM abu_positions")[0]["state"] == "OPEN"
    with env.store.tx() as db:
        Store.set_runtime(db, "consecutive_errors", env.settings.max_consecutive_errors)
    env.market.set_price("AAA", 92)                      # K=92 이하 (급변 아님)
    env.tick(at(TUE, 10, 0))
    sells = env.orders(side="SELL")
    assert sells and {(s["kind"], s["state"]) for s in sells} == {("STOP_EXIT", "FILLED")}
    assert {p["state"] for p in env.q("SELECT state FROM abu_positions")} == {"CLOSED"}
    with env.store.read() as db:
        assert not Store.get_runtime(db, "consecutive_errors")


def test_auth_retry_from_observation_time(env):
    """tick 시작 t 에 시작해 t+12 에 관측한 인증 실패: next_retry_at = (t+12)+60."""
    from trading.auto_buy_us.market import AuthFailed
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 100)
    env.tick(at(TUE, 9, 26))

    def hook(kind, ticker):
        if kind == "quote":
            env.clock.advance(12)
            raise AuthFailed("usa20101 HTTP 401")
    env.market.hook = hook
    t = at(TUE, 9, 31)
    assert env.tick(t)["status"] == "AUTH_ERROR"
    with env.store.read() as db:
        st = Store.get_runtime(db, "auth_state")
    assert st["last_at"] == t + 12
    assert st["next_retry_at"] == t + 12 + 60
