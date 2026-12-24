"""AUTO BUY MONITOR (조회 전용) 와 신호→계획→장전→가상 체결→가상 손절→일일 보고 전체 흐름."""
import sqlite3
import time

import pytest

from tests.auto_buy_us_fakes import make_engine
from tests.test_auto_buy_us_engine import MON, TUE, D, at, env  # noqa: F401  (env 는 픽스처)
from trading.auto_buy_us import monitor, report


def _run_day(env, step=1):
    """기본 rev4 설정(재주문 0)·실제 보고 함수로 이틀을 돈다. AAA 는 체결 후 손절, BBB 는 추격하지 않아 미체결."""
    env.engine = make_engine(env.store, env.settings, env.clock, env.market, env.budget, env.factory, lock=env.lock,
                             notifier=lambda sev, text: env.notes.append((sev, text)) or True,
                             reporter=report.session_reporter)
    env.plan_monday()
    env.market.set_price("AAA", lambda t: D("91.00") if t >= at(TUE, 11) else D(100))
    env.market.set_price("BBB", 105)
    env.run(TUE, (9, 31), (11, 2), step=step)
    env.run(TUE, (16, 1), (16, 3), step=1)


@pytest.fixture
def shadow_env(env, monkeypatch):  # noqa: F811
    monkeypatch.setenv("AUTO_BUY_US_RT_MODE", "SHADOW")
    monkeypatch.setenv("AUTO_BUY_US_RT_JOURNAL_PATH", env.path)
    monkeypatch.setenv("AUTO_BUY_US_RT_VERIFIED_CONTRACTS", "USA20101_PREOPEN")
    return env


def test_signal_to_stop_to_report_with_default_settings(shadow_env):
    env = shadow_env
    assert env.settings.max_replaces_per_session == 0
    _run_day(env)
    buys = env.orders(side="BUY")
    assert {(o["ticker"], o["state"]) for o in buys} == {("AAA", "FILLED"), ("BBB", "CANCELLED")}
    assert {o["kind"] for o in buys} == {"ENTRY"}                       # 추격 재주문 없음
    sells = env.orders(side="SELL")
    assert len(sells) == 3 and {(o["kind"], o["state"], o["limit_price"]) for o in sells} == {("STOP_EXIT", "FILLED", "91.00")}
    assert {o["executor"] for o in env.orders()} == {"SHADOW"}
    texts = [t for _, t in env.notes if TUE.isoformat() in t and "NOT_RECOMMENDED" in t]
    assert len(texts) == 1 and "NEED_MORE_DATA" in texts[0]             # 일일 보고는 한 번만 전송

    snap = monitor.snapshot(now=at(TUE, 16, 4))
    assert snap["ready"] and snap["mode"] == "SHADOW" and snap["non_shadow_orders"] == 0
    assert snap["positions"] == [] and len(snap["closed_positions"]) == 3
    assert snap["report"]["text"] == texts[0] and snap["last_report_day"] == TUE.isoformat()
    cash = {r["strategy"]: r["cash"] for r in env.q("SELECT strategy, cash FROM abu_sleeves")}
    for s in snap["strategies"]:
        assert s["cash"] == s["last_equity"] == cash[s["strategy"]]     # 포지션이 없으면 평가액 = 현금
        assert s["cum_return"] == pytest.approx(float(D(s["cash"]) / D(s["initial_cash"]) - 1))
        assert (s["entries"], s["closed"]) == (1, 1) and s["cum_return"] < 0
        assert s["verdict"] == "NOT_RECOMMENDED" and s["b01"] == "NEED_MORE_DATA" and s["live_approval"] is False
        assert (s["last_status"], s["cum_return_day"], s["incomplete_days"]) == ("COMPLETE", TUE.isoformat(), 0)
    assert snap["heartbeat_stale"] is False
    assert monitor.snapshot(now=at(TUE, 17))["heartbeat_stale"] is True


def test_incomplete_day_return_is_labelled_with_its_day(shadow_env):
    _run_day(shadow_env, step=30)                                       # 손절 감시 공백 → 그날은 INCOMPLETE
    for s in monitor.snapshot()["strategies"]:
        assert s["last_status"] == "INCOMPLETE" and s["incomplete_days"] == 1
        assert s["cum_return_day"] == MON.isoformat() and D(s["last_equity"]) != D(s["initial_cash"])


def test_missing_session_is_counted(shadow_env):
    env = shadow_env
    _run_day(env)
    with env.store.tx() as db:                                          # 수·금(추수감사절 목 휴장) 기록 없이 다음 월요일 행만 있다
        db.execute("INSERT INTO abu_daily_perf(strategy,day,equity,cash,open_value,unpriced,entries,closed,status,created_at) "
                   "VALUES('B00','2026-11-30','29733.14','29733.14','0.00',0,1,1,'COMPLETE',1.0)")
    assert {s["strategy"]: s["missed_days"] for s in monitor.snapshot()["strategies"]} == {"B00": 2, "B00N": 0, "B01": 0}


def test_snapshot_never_writes_or_creates(shadow_env, monkeypatch, tmp_path):
    _run_day(shadow_env)
    with sqlite3.connect(shadow_env.path) as db:
        before = list(db.iterdump())
    monitor.snapshot()
    with sqlite3.connect(shadow_env.path) as db:
        assert list(db.iterdump()) == before
    missing = tmp_path / "none.sqlite"
    monkeypatch.setenv("AUTO_BUY_US_RT_JOURNAL_PATH", str(missing))
    snap = monitor.snapshot()
    assert snap["ready"] is False and snap["schema_ready"] is False and not missing.exists()
    monkeypatch.setenv("AUTO_BUY_US_RT_JOURNAL_PATH", "")
    assert monitor.snapshot()["ready"] is False


def test_snapshot_reads_while_engine_holds_write_lock(shadow_env):
    _run_day(shadow_env)
    w = sqlite3.connect(shadow_env.path, timeout=1, isolation_level=None)
    try:
        w.execute("BEGIN IMMEDIATE")
        t = time.monotonic()
        assert monitor.snapshot()["ready"] and time.monotonic() - t < 1.5
        w.execute("ROLLBACK")
    finally:
        w.close()


@pytest.fixture
def client(monkeypatch):
    from fastapi.testclient import TestClient
    from web import app as app_module
    monkeypatch.setattr(app_module, "SITES_API_KEY", "k" * 32)
    return TestClient(app_module.app)


def test_api_requires_auth_and_is_get_only(client, shadow_env):
    url, auth = "/api/auto-buy-us/monitor", {"Authorization": "Bearer " + "k" * 32}
    assert client.get(url).status_code == 401
    r = client.get(url, headers=auth)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store" and r.json()["ready"]
    for m in ("post", "put", "delete", "patch"):
        assert getattr(client, m)(url, headers=auth).status_code == 405
    from web.auto_buy_us_api import router
    assert [(x.path, x.methods) for x in router.routes] == [(url, {"GET"})]


def test_api_failure_hides_details(client, monkeypatch):
    monkeypatch.setattr(monitor, "snapshot", lambda: (_ for _ in ()).throw(sqlite3.OperationalError("/secret/path")))
    r = client.get("/api/auto-buy-us/monitor", headers={"Authorization": "Bearer " + "k" * 32})
    assert r.status_code == 503 and "secret" not in r.text


def test_page_has_monitor_tab(client):
    from pathlib import Path
    html = Path("web/templates/index.html").read_text(encoding="utf-8")
    assert "{id:'autobuy'" in html and "function autoBuyPanel()" in html
    panel = html[html.index("function autoBuyPanel()"):html.index("function autoStopPanel()")]
    assert "method:" not in panel and panel.count("fetch(") == 1       # 조회 한 번뿐, 쓰기 요청 없음
