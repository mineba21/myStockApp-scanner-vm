"""자동매수 SHADOW 가 LIVE 중인 S01 자동손절을 방해하지 않는지 (2026-12-24 통합, S01 코드 변경 없음).

- S01 tick 이 도는 동안 SHADOW 는 보내지 않는다. 토큰 발급은 발급 잠금을 쥔 채 기다리지 않는다.
- SHADOW 세션은 조회 TR 만 보낼 수 있다 (주문 TR 은 전송 계층에서 거부).
- SHADOW 시세는 S01 G7 원본 기록 파일에 섞이지 않는다.
- 정규장에 S01 이 감시 중이면 토큰 강제 재발급은 S01 몫이다.
- 스케줄러에서 SHADOW tick 은 S01 tick 과 어긋난 시각에 시작한다.
"""
from __future__ import annotations

import threading
import time

import pytest

from tests.auto_buy_us_fakes import FakeClock, FakeKiwoomAdapter, ny_ts, orderbook
from tests.test_auto_buy_us_engine import env  # noqa: F401  (픽스처)

MON_1002 = ny_ts(2026, 11, 23, 10, 2)
SAT_1002 = ny_ts(2026, 11, 21, 10, 2)
URL = "https://api.kiwoom.com/x"


@pytest.fixture
def settings():
    from trading.auto_buy_us.settings import Settings
    return Settings(mode="SHADOW", mode_block=None, journal_path="", kill=False)


def _rig(settings, busy=None, t=MON_1002, script=None):
    from trading.auto_buy_us.limiter import CallBudget, ThrottledSession
    clock = FakeClock(t)
    budget = CallBudget(settings, clock=clock, sleep=clock.sleep, s01_active=busy)
    budget.start_tick()
    session = ThrottledSession(budget)
    fake = FakeKiwoomAdapter(clock, script or {"usa20101": (200, {}), "oauth": (200, {})}).mount(session)
    return clock, budget, session, fake


# ── S01 tick 우선 ────────────────────────────────────────────
def test_waits_until_s01_tick_ends_then_sends(settings):
    clock_box = {}
    clock, budget, session, fake = _rig(settings, busy=lambda: clock_box["c"]() < MON_1002 + 3)
    clock_box["c"] = clock
    session.request("POST", URL, headers={"api-id": "usa20101"}, json={}, timeout=5)
    assert fake.count() == 1 and fake.calls[0][0] >= MON_1002 + 3


def test_long_s01_tick_skips_shadow_call_without_sending(settings):
    from trading.auto_buy_us.limiter import S01_WAIT_SEC, BudgetExhausted
    clock, budget, session, fake = _rig(settings, busy=lambda: True)
    with pytest.raises(BudgetExhausted) as info:
        session.request("POST", URL, headers={"api-id": "usa20101"}, json={}, timeout=5)
    assert info.value.not_sent and fake.count() == 0
    assert clock() - MON_1002 <= S01_WAIT_SEC + 1
    assert budget.drain_stats() == {("usa20101", "budget_skip"): 1}


def test_oauth_never_waits_for_s01(settings):
    """발급은 공용 _TOKEN_LOCK 을 쥔 상태다. 여기서 S01 을 기다리면 그 잠금을 기다리는 S01 이 멈춘다."""
    from trading.auto_buy_us.limiter import BudgetExhausted
    clock, budget, session, fake = _rig(settings, busy=lambda: True)
    with pytest.raises(BudgetExhausted):
        session.request("POST", "https://api.kiwoom.com/oauth2/token", json={}, timeout=5)
    assert clock.slept == [] and fake.count() == 0


def test_s01_starting_after_acquire_is_caught_at_send_boundary(settings):
    from trading.auto_buy_us.limiter import BudgetExhausted
    state = {"busy": False}
    _, budget, _, _ = _rig(settings, busy=lambda: state["busy"])
    budget.acquire("usa20101")
    state["busy"] = True
    with pytest.raises(BudgetExhausted):
        budget.check_send("usa20101")


def test_unreadable_s01_state_is_treated_as_busy(settings):
    from trading.auto_buy_us.limiter import BudgetExhausted

    def broken():
        raise RuntimeError("x")
    _, _, session, fake = _rig(settings, busy=broken)
    with pytest.raises(BudgetExhausted):
        session.request("POST", URL, headers={"api-id": "usa20101"}, json={}, timeout=5)
    assert fake.count() == 0


def test_probe_follows_real_s01_tick_lock(monkeypatch):
    """가짜가 아니라 실제 S01 runner 의 tick 이 도는 동안 True, 끝나면 False."""
    from trading.auto_buy_us.s01_guard import s01_tick_active
    from trading.auto_stop import runner as s01
    entered, release = threading.Event(), threading.Event()

    def slow_from_env():
        entered.set()
        release.wait(5)
        raise RuntimeError("stop here")
    monkeypatch.setattr(s01.S.Settings, "from_env", staticmethod(slow_from_env))
    assert s01_tick_active() is False
    th = threading.Thread(target=s01.auto_stop_us_tick)
    th.start()
    try:
        assert entered.wait(5) and s01_tick_active() is True
    finally:
        release.set()
        th.join(5)
    assert s01_tick_active() is False


def test_runner_budget_uses_s01_probe(settings, monkeypatch):
    from trading.auto_buy_us import runner
    from trading.auto_buy_us.s01_guard import s01_tick_active
    monkeypatch.setattr(runner, "_BUDGET", None)
    assert runner._budget(settings).s01_active is s01_tick_active


# ── 주문 전송 경로 없음 ───────────────────────────────────────
@pytest.mark.parametrize("api_id", ["ust20000", "ust20001", "ust20002", "ust20003", "kt10000", "kt10001", "unknown"])
def test_session_refuses_everything_but_reads(settings, api_id):
    from trading.auto_buy_us.limiter import OrderPathRefused
    _, _, session, fake = _rig(settings, script={api_id: (200, {})})
    with pytest.raises(OrderPathRefused):
        session.request("POST", URL, headers={"api-id": api_id}, json={}, timeout=5)
    assert fake.count() == 0


@pytest.mark.parametrize("path,headers", [("/api/us/ordr", None), ("/api/us/ordr#/oauth2/token", None),
                                          ("/api/us/ordr?x=/oauth2/token", None), ("/x/oauth2/token", None),
                                          ("/api/us/ordr", {"api-id": "usa20101"})])
def test_session_refuses_order_path_and_fake_oauth(settings, path, headers):
    from trading.auto_buy_us.limiter import OrderPathRefused
    _, _, session, fake = _rig(settings)
    with pytest.raises(OrderPathRefused):
        session.request("POST", "https://api.kiwoom.com" + path, headers=headers, json={}, timeout=5)
    assert fake.count() == 0


def test_real_order_client_cannot_send_through_shadow_session(settings):
    """실제 주문 클라이언트를 SHADOW 세션에 붙여도 전송되지 않는다 (실주문 스위치가 켜져 있어도)."""
    from trading.auto_buy_us.limiter import OrderPathRefused, _SendGuardAdapter
    import requests
    _, budget, session, _ = _rig(settings)
    req = requests.Request("POST", URL, headers={"api-id": "ust20000"}, json={}).prepare()
    with pytest.raises(OrderPathRefused):                 # session.send 로 request() 를 우회해도 어댑터가 막는다
        _SendGuardAdapter(budget).send(req, timeout=5)


# ── G7 원본 기록 격리 ─────────────────────────────────────────
def test_shadow_quote_not_written_to_s01_capture(settings, monkeypatch, tmp_path):
    from trading.auto_buy_us import market as m
    from trading.auto_stop import quote_capture as qc
    from trading.kiwoom_readonly import KiwoomConfig
    monkeypatch.setenv("SCANNER_ORDER_JOURNAL_PATH", str(tmp_path / "s01.sqlite"))
    monkeypatch.setenv(qc.ENV_UNTIL, "2099-01-01T00:00:00")
    qc._reset_for_tests()
    now = time.time()
    _, budget, session, _ = _rig(settings, t=MON_1002,
                                 script={"usa20101": (200, {**orderbook("AAPL", "ND", "100.5", MON_1002)})})
    config = KiwoomConfig("k", "s", "real")
    reader = m.ShadowReader(config, client=m._OrderbookClient(config, session=session), token="T", allow_orders=False)
    q = reader.quote("AAPL", "ND")
    assert str(q.price) == "100.50" and now
    assert not (tmp_path / qc.CAPTURE_FILENAME).exists()


# ── 토큰 ─────────────────────────────────────────────────────
@pytest.fixture
def tokens(monkeypatch):
    """get_token_entry 만 대역이다. 캐시·시도 기록은 실제 모듈 것을 비워 쓴다."""
    from trading.auto_buy_us import market as m
    from web import kiwoom_holdings as kh
    from trading.kiwoom_readonly import KiwoomConfig
    seen = {}

    def fake_entry(profile, config, client, *, force=False, reason=None, stale_gen=None, gate=None,
                   lock_timeout=None):
        seen.update(force=force, stale=stale_gen, timeout=config.timeout_seconds)
        return kh.TokenEntry("T", 7, True)
    monkeypatch.setattr(kh, "get_token_entry", fake_entry)
    monkeypatch.setattr(kh, "_TOKEN_CACHE", {})
    monkeypatch.setattr(kh, "_TOKEN_LAST_ATTEMPT", {})
    monkeypatch.setattr(m, "_TOKEN_NEED", None)
    monkeypatch.setattr(m, "_LAST_TOKEN_GEN", 7)
    monkeypatch.setattr("trading.auto_stop.settings.read_access_block_reason", lambda: None)
    monkeypatch.setattr(KiwoomConfig, "from_profile", classmethod(lambda cls, p: cls("k", "s", "real")))
    return seen


def _cache_token(gen):
    from trading.kiwoom_readonly import KiwoomConfig
    from web import kiwoom_holdings as kh
    key = kh._token_key("account1", KiwoomConfig("k", "s", "real"))
    kh._TOKEN_CACHE[key] = (time.monotonic() + 3600, "SHARED", gen)
    return key


@pytest.mark.parametrize("mode,t", [("OFF", MON_1002), ("LIVE", SAT_1002)])
@pytest.mark.parametrize("force", [True, False])
def test_shadow_issues_when_s01_is_not_watching(settings, tokens, monkeypatch, mode, t, force):
    from trading.auto_buy_us.limiter import CallBudget
    from trading.auto_buy_us.market import build_market_data
    monkeypatch.setenv("AUTO_STOP_US_MODE", mode)
    build_market_data(settings, CallBudget(settings, clock=FakeClock(t)), force_token=force)
    assert tokens["force"] is force


@pytest.mark.parametrize("mode", ["LIVE", "SHADOW"])
@pytest.mark.parametrize("force", [True, False])            # 무효 토큰(세대 7) / 빈 캐시
def test_no_issue_at_all_while_s01_watches(settings, tokens, monkeypatch, mode, force):
    """SHADOW 발급 실패는 같은 잠금을 기다리던 S01 을 peer_failed → 발급 cooldown 으로 몬다 (독립 리뷰 P1)."""
    from trading.auto_buy_us.limiter import CallBudget, S01Yield
    from trading.auto_buy_us.market import build_market_data
    monkeypatch.setenv("AUTO_STOP_US_MODE", mode)
    clock = FakeClock(MON_1002)
    budget = CallBudget(settings, clock=clock)
    if force:
        _cache_token(7)
    for _ in range(3):
        with pytest.raises(S01Yield) as info:
            build_market_data(settings, budget, force_token=force)
        assert info.value.not_sent and tokens == {}
        clock.t += 30
    _cache_token(8)                                          # S01 이 갱신 → 발급 없이 그 토큰을 쓴다
    md = build_market_data(settings, budget, force_token=force)
    assert md.reader.token == "SHARED" and tokens == {}


@pytest.mark.parametrize("cooldown,issued_at", [(60, 180), (600, 720)])      # 60초의 시도 + max(120, cooldown + 60)
def test_idle_s01_does_not_starve_shadow_forever(settings, tokens, monkeypatch, cooldown, issued_at):
    """감시할 포지션이 없는 S01 은 토큰을 갱신하지 않는다: S01 cooldown 보다 길게 발급 시도가 없을 때만 SHADOW 가 발급한다."""
    from trading.auto_buy_us.limiter import CallBudget, S01Yield
    from trading.auto_buy_us.market import build_market_data
    from web import kiwoom_holdings as kh
    monkeypatch.setenv("AUTO_STOP_US_MODE", "LIVE")
    monkeypatch.setenv("AUTO_STOP_US_AUTH_COOLDOWN_SEC", str(cooldown))
    clock = FakeClock(MON_1002)
    budget = CallBudget(settings, clock=clock)
    key = _cache_token(1)
    kh._TOKEN_CACHE.clear()
    outcomes = []
    for i in range(40):
        if i == 2:                                           # S01(또는 화면)이 발급을 시도했다 실패 → 다시 120초 기다린다
            kh._TOKEN_LAST_ATTEMPT[key] = {"ok": False, "requested_at": clock.t}
        try:
            build_market_data(settings, budget)
            outcomes.append(clock.t - MON_1002)
            break
        except S01Yield:
            clock.t += 30
    assert outcomes == [issued_at]
    # 어제의 '필요 구간'이 남아 있어도 오늘 첫 관측에서 바로 발급하지 않는다
    clock.t += 86400
    with pytest.raises(S01Yield):
        build_market_data(settings, budget)


def test_real_token_module_sees_no_attempt_when_shadow_yields(settings, monkeypatch):
    """실제 get_token_entry 경로: 양보하면 HTTP·발급 시도 기록·잠금 점유가 모두 없다."""
    from trading.auto_buy_us import market as m
    from trading.auto_buy_us.limiter import CallBudget, S01Yield
    from trading.kiwoom_readonly import KiwoomConfig, KiwoomReadOnlyClient
    from web import kiwoom_holdings as kh
    for name, value in (("_TOKEN_CACHE", {}), ("_TOKEN_LAST_ATTEMPT", {}), ("_TOKEN_ATTEMPTS", {})):
        monkeypatch.setattr(kh, name, value)
    monkeypatch.setattr(m, "_TOKEN_NEED", None)
    monkeypatch.setattr("trading.auto_stop.settings.read_access_block_reason", lambda: None)
    monkeypatch.setattr(KiwoomConfig, "from_profile", classmethod(lambda cls, p: cls("k", "s", "real")))
    monkeypatch.setattr(KiwoomReadOnlyClient, "issue_token", lambda self: pytest.fail("발급 요청"))
    monkeypatch.setenv("AUTO_STOP_US_MODE", "LIVE")
    with pytest.raises(S01Yield):
        m.build_market_data(settings, CallBudget(settings, clock=FakeClock(MON_1002)))
    assert kh._TOKEN_ATTEMPTS == {} and not kh._TOKEN_LOCK.locked()


def test_watching_uses_s01_calendar(monkeypatch):
    """SHADOW 전용 휴장일 설정이 S01 의 정규장 판단을 바꾸지 않는다."""
    from trading.auto_buy_us.s01_guard import s01_watching
    monkeypatch.setenv("AUTO_STOP_US_MODE", "LIVE")
    monkeypatch.setenv("AUTO_BUY_US_RT_EXTRA_CLOSED_DATES", "2026-11-23")
    assert s01_watching(MON_1002) is True and s01_watching(SAT_1002) is False


def test_budget_raises_s01_yield_type(settings):
    """엔진은 이 형을 보고 재확인을 미룬다. 일반 예산 소진과 구분돼야 한다."""
    from trading.auto_buy_us.limiter import BudgetExhausted, S01Yield
    _, budget, session, _ = _rig(settings, busy=lambda: True)
    with pytest.raises(S01Yield):
        session.request("POST", URL, headers={"api-id": "usa20101"}, json={}, timeout=5)
    _, budget, _, _ = _rig(settings, busy=lambda: False)
    budget.cooldown_until = MON_1002 + 60
    with pytest.raises(BudgetExhausted) as info:
        budget.acquire("usa20101")
    assert not isinstance(info.value, S01Yield)


def test_jump_unconfirmed_until_close_is_incomplete(env):  # noqa: F811
    """재확인만 계속 양보된 채 마감하면 옛 가격으로 COMPLETE 를 만들지 않는다."""
    from tests.test_auto_buy_us_review2 import TUE, _open_position, at
    from trading.auto_buy_us import report
    from trading.auto_buy_us.limiter import S01Yield
    _open_position(env)
    env.market.set_price("AAA", 60)
    calls = {"n": 0}

    def hook(kind, ticker):
        if kind == "quote":
            calls["n"] += 1
            if calls["n"] % 2 == 0:
                raise S01Yield("usa20101: 양보")
    env.market.hook = hook
    env.run(TUE, (15, 55), (15, 59), step=1)
    ev = env.events("JUMP_CONFIRM_DEFERRED")
    lots = len(env.q("SELECT id FROM abu_positions WHERE state='OPEN'"))
    assert lots and [e["level"] for e in ev].count("WARN") == lots and len(ev) == 5 * lots
    with env.store.tx() as db:
        rows = [r for r in report.close_day(db, TUE.isoformat(), at(TUE, 16, 1)) if r["entries"]]
    assert rows and all(r["status"] == "INCOMPLETE" and r["unpriced"] == 1 for r in rows)


# ── 급변 재확인 중 양보 ────────────────────────────────────────
def test_jump_reconfirm_yielding_to_s01_retries_next_tick(env):  # noqa: F811
    from tests.test_auto_buy_us_review2 import TUE, _open_position, at
    from trading.auto_buy_us.limiter import S01Yield
    _open_position(env)
    env.market.set_price("AAA", 60)
    calls = {"n": 0}

    def hook(kind, ticker):
        if kind == "quote":
            calls["n"] += 1
            if calls["n"] == 2:
                raise S01Yield("usa20101: 양보")
    env.market.hook = hook
    env.tick(at(TUE, 10, 0))
    assert {r["state"] for r in env.q("SELECT state FROM abu_positions")} == {"OPEN"} and env.orders(side="SELL") == []
    env.tick(at(TUE, 10, 1))                                 # 다음 tick: 급변 판정과 재확인을 다시 거쳐 손절
    pos = env.q("SELECT state, exit_price FROM abu_positions")
    assert {(p["state"], p["exit_price"]) for p in pos} == {("CLOSED", "60")} and calls["n"] == 4


def test_shadow_http_timeout_is_short(settings, tokens):
    """이미 나간 SHADOW 요청이 S01 을 붙잡는 시간의 상한 (발급 잠금 포함)."""
    from trading.auto_buy_us.limiter import CallBudget
    from trading.auto_buy_us.market import SHADOW_HTTP_TIMEOUT_SEC, build_market_data
    build_market_data(settings, CallBudget(settings, clock=FakeClock(MON_1002)))
    assert tokens["timeout"] == SHADOW_HTTP_TIMEOUT_SEC == 5.0


# ── 스케줄러 위상 ─────────────────────────────────────────────
def test_scheduler_offsets_shadow_from_s01():
    import scheduler
    from apscheduler.schedulers.background import BackgroundScheduler
    sched = BackgroundScheduler(timezone=scheduler.KST)
    scheduler._add_auto_stop_job(sched)
    scheduler._add_auto_buy_us_job(sched)
    sched.start(paused=True)
    try:
        s01 = sched.get_job(scheduler.AUTO_STOP_JOB_ID)
        rt = sched.get_job(scheduler.AUTO_BUY_US_JOB_ID)
        gap = (rt.next_run_time - s01.next_run_time).total_seconds() % 30
        assert 13 <= gap <= 17
    finally:
        sched.shutdown(wait=False)


@pytest.mark.parametrize("break_it", ["path", "add"])
def test_shadow_registration_failure_does_not_stop_other_jobs(monkeypatch, break_it):
    """SHADOW 작업 등록이 실패해도 S01 자동손절과 스캔은 시작된다."""
    import importlib.util
    spec = importlib.util.find_spec("scheduler")               # 다른 시험이 바꿔 둔 start_scheduler 가 아닌 원본을 쓴다
    scheduler = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(scheduler)
    from apscheduler.schedulers.background import BackgroundScheduler
    monkeypatch.setattr(scheduler, "_sched", None)
    monkeypatch.setattr(BackgroundScheduler, "start", lambda self, *a, **k: None)
    if break_it == "path":
        monkeypatch.setenv("AUTO_BUY_US_RT_JOURNAL_PATH", "~nosuchuser/x.sqlite")
        monkeypatch.setenv("SCANNER_ORDER_JOURNAL_PATH", "/tmp/s01.sqlite")
    else:
        monkeypatch.setattr(scheduler, "_add_auto_buy_us_job", lambda s: 1 / 0)
    scheduler.start_scheduler()
    ids = {j.id for j in scheduler._sched.get_jobs()}
    assert scheduler.AUTO_STOP_JOB_ID in ids and (scheduler.AUTO_BUY_US_JOB_ID in ids) is (break_it == "path")


def test_unresolvable_journal_path_is_off_not_exception(monkeypatch):
    from trading.auto_buy_us.settings import Settings
    monkeypatch.setenv("AUTO_BUY_US_RT_MODE", "SHADOW")
    monkeypatch.setenv("AUTO_BUY_US_RT_JOURNAL_PATH", "~nosuchuser/x.sqlite")
    monkeypatch.setenv("SCANNER_ORDER_JOURNAL_PATH", "/tmp/s01.sqlite")
    s = Settings.from_env()
    assert s.mode == "OFF" and "해석할 수 없어" in s.mode_block
