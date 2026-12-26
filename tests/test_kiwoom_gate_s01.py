"""승인기와 S01 LIVE 2단계·SHADOW·토큰 발급의 연결. 실제 제품 코드 + 가짜 키움 서버 + 가상 시간 (tests/kiwoom_gate_sim)."""
from __future__ import annotations

import logging
import time
from unittest import mock

import pytest

from tests.kiwoom_gate_sim import APP_KEY, ORDER_APIS, START, Sim
from trading import kiwoom_call_gate as G


@pytest.fixture(autouse=True)
def quiet():
    logging.disable(logging.CRITICAL)
    yield
    logging.disable(logging.NOTSET)


class Config:
    app_key, mode = APP_KEY, "real"


def sim(tmp_path, env="gate_shadow", seed=3, **kw):
    return Sim(env, seed, tmp_path, **kw)


def order_windows(s):
    """LIVE 손절이 진행 중인 구간: 하락을 처음 본 시세 요청부터 마지막 매도의 체결까지."""
    out = []
    for t in s.triggered:
        seen = next(c.at for c in s.sent("S01", "usa20101") if c.ticker == t and c.at >= s.srv.drop_at[t])
        last = [o for o in s.srv.orders if o.ticker == t][-1]
        out.append((seen, last.at))
    return out


# ── 등급 ─────────────────────────────────────────────────────
def test_same_tr_gets_priority_by_purpose(tmp_path):
    s = sim(tmp_path, "gate_off", p2=False).run()
    orders = [c for c in s.sent("S01") if c.api in ORDER_APIS]
    assert orders and {c.level for c in orders} == {G.P0}
    assert {c.level for c in s.sent("S01", "ust21150")} == {G.P0}          # 대조와 주문 직전 주문내역
    quotes = s.sent("S01", "usa20101")
    assert {c.level for c in quotes} == {G.P0, G.P1}                       # 주문 직전·취소 전 / 감시
    first = orders[0]
    before = [c for c in quotes if c.at < first.at][-1]
    assert before.level == G.P0 and before.ticker == first.ticker
    balances = s.sent("S01", "ust21070")
    assert {c.level for c in balances} == {G.P0, G.P1}


def test_levels_do_not_leak_out_of_the_tick(tmp_path):
    s = sim(tmp_path, "gate_off")
    s.on_tick = lambda s: levels.append(G._LEVEL.get())
    levels = []
    s.run(200)
    assert set(levels) == {G.P2} and {c.level for c in s.sent("P2")} == {G.P2}


# ── SHADOW 는 S01 일이 없는 시간에만 ─────────────────────────────
def test_no_shadow_call_while_s01_order_work_is_open(tmp_path):
    s = sim(tmp_path).run(1800)
    shadow = s.sent("SHADOW")
    assert len(shadow) > 20                                                # 막기만 해서 통과하는 시험이 아니다
    assert len(s.srv.orders) == 4
    for a, b in order_windows(s):
        assert not [c for c in shadow if a <= c.at <= b]


def test_no_shadow_call_during_or_just_before_s01_tick(tmp_path):
    s = sim(tmp_path, triggers=0).run(1800)
    shadow = s.sent("SHADOW")
    assert len(shadow) > 100
    for began, ended, _ in s.ticks:
        assert not [c for c in shadow if began - 4.9 < c.at < ended]
    at = [c.at for c in shadow]
    assert all(b - a >= 1.0 for a, b in zip(at, at[1:]))
    others = [c.at for c in s.srv.calls if c.who != "SHADOW"]
    assert not [1 for a in at if any(a - 1.0 < o < a for o in others)]     # 조용한 1초 뒤에만


@pytest.mark.parametrize("api", ["ust20001", "ust20003"])
def test_unknown_order_blocks_shadow_and_is_never_resent(tmp_path, api):
    """매도·취소 응답이 유실됐다: S01 의 UNKNOWN 정책 그대로이고, 그동안 SHADOW 는 나가지 않는다."""
    s = sim(tmp_path, triggers=1)
    s.srv.fill_plan, s.srv.confirm_delay = {}, {0: 1e9}          # 취소가 실제로는 처리되지 않았다
    s.srv.break_response = lambda c: c.api == api
    s.run(900)
    sent = s.sent("S01", api)
    assert len(sent) == 1
    assert s.orders[0]["state"] == ("UNKNOWN" if api == "ust20001" else "CANCEL_UNKNOWN")
    assert not [c for c in s.sent("SHADOW") if c.at >= sent[0].at]


def test_shadow_stops_when_s01_stops(tmp_path):
    """S01 스레드가 죽으면 허가가 새로 나오지 않는다."""
    s = sim(tmp_path, triggers=0, p2=False)

    def die(s):
        if len(s.ticks) == 9:
            raise SystemExit
    s.on_tick = die
    with pytest.raises(AssertionError, match="SystemExit"):
        s.run(600)
    assert s.sent("SHADOW") and max(c.at for c in s.sent("SHADOW")) < START + 9 * 30


def test_off_mode_leaves_no_grant(tmp_path):
    s = sim(tmp_path, "gate_off", triggers=0)
    got = []
    s.on_tick = lambda s: got.append(G.gate_for(Config).status()["grant"])
    s.run(120)
    assert set(got) == {None}


def test_s01_hold_withholds_grant(tmp_path):
    s = sim(tmp_path, triggers=0, p2=False)
    s.srv.force_status = lambda c: 500 if c.who == "S01" and c.api == "usa20101" and c.at > START + 250 else None
    s.run(1050)
    assert max(c.at for c in s.sent("SHADOW")) < START + 650


def test_grant_never_outlives_the_scheduler_plan(monkeypatch):
    """tick 이 늦게 시작했어도 실제 다음 실행 예정 시각을 넘겨 허가하지 않는다."""
    from trading.auto_stop import runner
    now = time.time()
    got = []

    class Gate:
        grant_shadow = staticmethod(lambda until, epoch: got.append(until))
    runner._grant(Gate(), 1, started=now, tick_sec=30, next_run_at=lambda: now + 25)
    runner._grant(Gate(), 1, started=now, tick_sec=30, next_run_at=None)
    runner._grant(Gate(), 1, started=now, tick_sec=30, next_run_at=lambda: None)
    assert [round(t - now, 3) for t in got] == [20, 25, 25]


def test_grant_is_withdrawn_as_soon_as_a_tick_starts(tmp_path):
    """예정보다 일찍 시작한 tick 에서도 앞선 허가가 남아 있지 않다."""
    s = sim(tmp_path, triggers=0, p2=False)
    seen = []

    def early(s):
        G.gate_for(Config).grant_shadow(s.k.now() + 50)            # 다음 tick 까지 이어지는 허가
    s.on_tick = early
    s.srv.force_status = lambda c: seen.append(G.gate_for(Config).status()["grant"]) if c.who == "S01" else None
    s.run(200)
    assert len(seen) > 10 and set(seen) == {None}


# ── 429 ──────────────────────────────────────────────────────
@pytest.mark.parametrize("who", ["S01", "P2"])
@pytest.mark.parametrize("retry_after,block", [(None, 60), (150, 150)])
def test_429_seen_by_anyone_stops_shadow(tmp_path, who, retry_after, block):
    s = sim(tmp_path, triggers=0)
    s.srv.read_limit, s.srv.retry_after = 10 ** 6, retry_after
    hit = []

    def once(c):
        if c.who == who and c.at > START + 60 and not hit:
            hit.append(c)
            return 429
    s.srv.force_status = once
    s.run(480)
    t = hit[0].done
    assert not [c for c in s.sent("SHADOW") if t <= c.at < t + block - 1]
    assert [c for c in s.sent("SHADOW") if c.at > t + block]


def test_429_received_by_shadow_is_shared_with_every_process(tmp_path):
    """SHADOW 자신이 받은 429 도 같은 App Key 의 관측이다: 공유 상태에 남아 다른 프로세스의 SHADOW 도 막는다."""
    s = sim(tmp_path, triggers=0, p2=False)
    s.srv.retry_after = 200
    s.srv.force_status = lambda c: 429 if c.who == "SHADOW" else None
    s.run(150)
    (call,) = s.sent("SHADOW")
    with mock.patch.dict("os.environ", {"KIWOOM_CALL_GATE": "ON", "KIWOOM_CALL_GATE_DIR": str(s.dir / "gate")}):
        status = G.gate_for(Config).status()
    assert status["http_429"] == 1 and status["cooldown_until"] == pytest.approx(call.done + 200, abs=0.01)


@pytest.mark.parametrize("seed", [80, 86])
def test_shadow_adds_no_429_to_user_or_s01(tmp_path, seed):
    """화면 조회 묶음이 SHADOW 직후에 시작되는 경우까지, 429 는 SHADOW 가 없을 때와 같다."""
    base, s = (sim(tmp_path, env, seed).run(1800).result() for env in ("gate_off", "gate_shadow"))
    assert (s["s01_429"], s["p2_429"]) == (base["s01_429"], base["p2_429"]) and s["calls"]["SHADOW"] > 20


# ── 토큰 ─────────────────────────────────────────────────────
def test_expired_token_is_renewed_by_s01_only(tmp_path):
    s = sim(tmp_path, triggers=1)
    s.srv.expire_at = [START + 100, START + 260, START + 420]
    s.run()
    r = s.result()
    assert r["token"]["SHADOW"] == 0 and r["token"]["S01"] >= 2
    assert not [w for w in s.lock.waits if w[0] == "S01" and w[1] == "SHADOW"]
    assert len(s.srv.orders) == 2 and r["oversold"] == 0


def test_shadow_holds_when_no_shared_token_however_long(tmp_path):
    """S01 이 감시할 종목이 없어 토큰을 쓰지 않아도, 감시 시간에는 SHADOW 가 발급하지 않는다."""
    s = sim(tmp_path, positions=0, triggers=0, p2=False).run(1800)
    assert s.sent("SHADOW") == []


# ── 응답 정체 ─────────────────────────────────────────────────
def test_stalled_shadow_response_never_delays_s01(tmp_path):
    """SHADOW 응답이 timeout 5초를 넘겨 시험이 끝날 때까지 오지 않는다. 그 사이 손절이 난다: S01 의 모든 시각이 SHADOW 없을 때와 같다."""
    base = sim(tmp_path, "gate_off", p2=False).run()
    s = sim(tmp_path, p2=False)
    s.srv.stall = lambda c: 3600 if c.who == "SHADOW" else 0
    s.run()
    assert len(s.sent("SHADOW")) == 1
    key = lambda x: [(c.at, c.api, c.ticker, c.status) for c in x.sent("S01")]
    assert key(s) == key(base)


# ── SHADOW 자리의 주인 ─────────────────────────────────────────
def test_refused_thread_does_not_free_another_threads_slot(tmp_path, monkeypatch):
    """한 스레드의 요청이 멎어 있는 동안 다른 스레드가 거부돼도, 그 정리 과정이 먼저 나간 요청의 자리를 풀지 않는다."""
    import threading

    import requests
    from requests.adapters import HTTPAdapter

    from trading.auto_buy_us.limiter import CallBudget, S01Yield, ThrottledSession
    from trading.auto_buy_us.settings import Settings
    monkeypatch.setenv("KIWOOM_CALL_GATE", "ON")
    monkeypatch.setenv("KIWOOM_CALL_GATE_DIR", str(tmp_path / "gate"))
    monkeypatch.setenv("KIWOOM_GATE_EXCLUSIVE_KEY", G.fingerprint(APP_KEY))
    monkeypatch.setattr(G, "START_HOLD_SEC", 0.0)
    monkeypatch.setattr(G, "USER_ABSENT_SEC", 0.0)
    gate = G.gate_for(Config)
    gate.grant_shadow(time.time() + 50)
    entered, release, sent = threading.Event(), threading.Event(), []

    def hang(self, request, **kw):
        sent.append(1)
        entered.set()
        release.wait(20)
        r = requests.Response()
        r.status_code, r._content, r.request, r.url = 200, b"{}", request, request.url
        return r
    monkeypatch.setattr(HTTPAdapter, "send", hang)

    def post():
        # 스레드마다 예산이 따로여도(간격 제한이 막아 주지 않아도) 자리는 하나다
        budget = CallBudget(Settings.from_env(), clock=lambda: START + 120, sleep=lambda s: time.sleep(min(s, 1.1)))
        budget.gate = gate
        ThrottledSession(budget).post("https://api.kiwoom.com/api/us/mrkcond", headers={"api-id": "usa20101"}, json={},
                                      timeout=5)
    first = threading.Thread(target=post)
    first.start()
    try:
        assert entered.wait(10)
        time.sleep(1.1)                                    # 조용한 1초 조건은 지난 상태: 막는 것은 자리뿐이다
        for _ in range(2):
            with pytest.raises(S01Yield, match="1건"):
                post()
    finally:
        release.set()
        first.join(10)
    assert len(sent) == 1
    post()                                                 # 응답이 끝나면 자리가 풀린다
    assert len(sent) == 2


# ── 감시 시간 밖 SHADOW 발급 ────────────────────────────────────
@pytest.fixture
def tokens(monkeypatch):
    from web import kiwoom_holdings as kh
    for name in ("_TOKEN_CACHE", "_TOKEN_GEN", "_TOKEN_LAST_ATTEMPT", "_TOKEN_ATTEMPTS", "_LAST_TOKEN"):
        monkeypatch.setattr(kh, name, {})
    kh.drain_token_events()
    yield kh
    kh.drain_token_events()


def client(fn):
    return type("Client", (), {"issue_token": staticmethod(fn)})()


def issue(kh, fn, **kw):
    from trading.kiwoom_readonly import KiwoomConfig
    return kh.get_token_entry("account1", KiwoomConfig("k", "s", "real"), client(fn), reason="t", **kw)


GOOD = {"token": "NEW", "expires_dt": "20991231235959"}


def test_detached_issue_does_not_hold_the_shared_issue_lock(tokens):
    held = []
    entry = issue(tokens, lambda: held.append(tokens._TOKEN_LOCK.locked()) or GOOD, detached=True)
    assert held == [False] and entry.token == "NEW" and not tokens._TOKEN_LOCK.locked()
    assert issue(tokens, lambda: pytest.fail("다시 발급"), detached=True) == ("NEW", entry.gen, False)


def test_detached_failure_is_not_a_failed_attempt_for_s01(tokens):
    def fail():
        raise RuntimeError("발급 실패")
    with pytest.raises(RuntimeError) as info:
        issue(tokens, fail, detached=True)
    assert info.value.token_issue is True
    assert tokens._TOKEN_LAST_ATTEMPT == {} and tokens._TOKEN_ATTEMPTS == {}
    assert [e["ok"] for e in tokens.drain_token_events()] == [False]


def test_detached_result_never_replaces_what_others_issued_meanwhile(tokens):
    def slow():
        issue(tokens, lambda: {**GOOD, "token": "S01"})    # 응답을 기다리는 사이 S01 이 발급했다
        return GOOD
    assert issue(tokens, slow, detached=True).token == "S01"
    assert issue(tokens, lambda: pytest.fail("다시 발급")).token == "S01"


def test_detached_result_is_dropped_while_another_issue_is_running(tokens):
    def slow():
        tokens._TOKEN_LOCK.acquire()
        return GOOD
    try:
        with pytest.raises(tokens.TokenIssueSkipped):
            issue(tokens, slow, detached=True)
    finally:
        tokens._TOKEN_LOCK.release()
    assert tokens._TOKEN_CACHE == {}


@pytest.mark.parametrize("how", ["busy", "superseded", "not_accepted"])
def test_discarded_issue_leaves_a_record_but_no_trace_for_s01(tokens, how):
    """버린 응답은 발급 기록에 '버림'으로 남고, 세대·시도 번호·캐시는 SHADOW 가 발급하지 않았을 때와 같다."""
    before = {}

    def slow():
        if how == "busy":
            tokens._TOKEN_LOCK.acquire()
        elif how == "superseded":
            issue(tokens, lambda: {**GOOD, "token": "S01"})
        before.update({n: dict(getattr(tokens, n)) for n in ("_TOKEN_CACHE", "_TOKEN_GEN", "_TOKEN_LAST_ATTEMPT",
                                                             "_TOKEN_ATTEMPTS", "_LAST_TOKEN")})
        return GOOD
    try:
        out = issue(tokens, slow, detached=True, accept=lambda: how != "not_accepted")
        assert how == "superseded" and out.token == "S01"
    except tokens.TokenIssueSkipped as exc:
        assert how != "superseded" and exc.discarded and not getattr(exc, "not_sent", False)
    finally:
        if how == "busy":
            tokens._TOKEN_LOCK.release()
    assert all(getattr(tokens, n) == v for n, v in before.items())
    events = tokens.drain_token_events()
    assert [e.get("discarded") for e in events] == ([None] if how == "superseded" else []) + [how]
    assert "NEW" not in str(events)


@pytest.fixture
def boundary(tokens, monkeypatch):
    """S01 LIVE 의 개장(09:30) 직전에 SHADOW 가 토큰을 얻으려는 상황. issue_token 만 대역이다."""
    from tests.auto_buy_us_fakes import FakeClock, ny_ts
    from trading.auto_buy_us import market
    from trading.auto_buy_us.limiter import CallBudget
    from trading.auto_buy_us.settings import Settings
    from trading.kiwoom_readonly import KiwoomConfig, KiwoomReadOnlyClient
    monkeypatch.setenv("AUTO_STOP_US_MODE", "LIVE")
    monkeypatch.setattr(market, "_LAST_TOKEN_GEN", None)
    monkeypatch.setattr("trading.auto_stop.settings.read_access_block_reason", lambda: None)
    monkeypatch.setattr(KiwoomConfig, "from_profile", classmethod(lambda cls, p: cls("k", "s", "real")))
    opening = ny_ts(2026, 11, 23, 9, 30)

    class Case:
        clock = FakeClock(opening)
        issued = 0
        takes = 0.0

        def build(self, before_open, takes=0.0):
            self.clock.t, self.takes = opening - before_open, takes
            settings = Settings.from_env()
            return market.build_market_data(settings, CallBudget(settings, clock=self.clock))

        def issue_token(self):
            self.issued += 1
            self.clock.t += self.takes
            return GOOD
    case = Case()
    monkeypatch.setattr(KiwoomReadOnlyClient, "issue_token", lambda self: case.issue_token())
    return case


def test_shadow_token_answer_that_crosses_the_open_is_thrown_away(boundary, tokens):
    from trading.auto_buy_us.limiter import S01Yield
    with pytest.raises(S01Yield):
        boundary.build(before_open=61, takes=61)            # 개장 61초 전에 보냈고 응답은 개장 시각에 왔다
    assert boundary.issued == 1 and tokens._TOKEN_CACHE == {} == tokens._TOKEN_GEN == tokens._TOKEN_LAST_ATTEMPT
    assert [e["discarded"] for e in tokens.drain_token_events()] == ["not_accepted"]
    assert issue(tokens, lambda: {**GOOD, "token": "S01"}, force=True) == ("S01", 1, True)      # S01 의 발급은 첫 세대다


@pytest.mark.parametrize("before_open", [60, 30, 1, 0, -60])
def test_shadow_does_not_issue_from_a_minute_before_the_open(boundary, tokens, before_open):
    from trading.auto_buy_us.limiter import S01Yield
    with pytest.raises(S01Yield):
        boundary.build(before_open)
    assert boundary.issued == 0 and tokens.drain_token_events() == []
    issue(tokens, lambda: {**GOOD, "token": "S01"})         # S01 이 발급한 유효한 공유 토큰이 있으면 그것을 쓴다
    assert boundary.build(before_open).reader.token == "S01" and boundary.issued == 0


def test_shadow_may_issue_well_before_the_open(boundary, tokens):
    assert boundary.build(before_open=61, takes=2).reader.token == "NEW" and boundary.issued == 1


# ── SHADOW 가 받은 200 본문의 한도 초과 ────────────────────────────
def test_limit_in_a_200_body_received_by_shadow_rests_shadow(tmp_path, monkeypatch):
    """실제 응답 형식은 확인하지 못했다: 표지가 맞으면 쉬게 할 뿐이고 요청을 다시 보내지 않는다."""
    import requests
    from requests.adapters import HTTPAdapter

    from trading.auto_buy_us.limiter import CallBudget, S01Yield, ThrottledSession
    from trading.auto_buy_us.settings import Settings
    monkeypatch.setenv("KIWOOM_CALL_GATE", "ON")
    monkeypatch.setenv("KIWOOM_CALL_GATE_DIR", str(tmp_path / "gate"))
    monkeypatch.setenv("KIWOOM_GATE_EXCLUSIVE_KEY", G.fingerprint(APP_KEY))
    monkeypatch.setattr(G, "START_HOLD_SEC", 0.0)
    monkeypatch.setattr(G, "USER_ABSENT_SEC", 0.0)
    gate = G.gate_for(Config)
    gate.grant_shadow(time.time() + 50)
    sent = []

    def limited(self, request, **kw):
        sent.append(1)
        r = requests.Response()
        r.status_code, r.request, r.url = 200, request, request.url
        r._content = '{"return_code":5,"return_msg":"[1700:허용된 요청 개수를 초과하였습니다]"}'.encode()
        return r
    monkeypatch.setattr(HTTPAdapter, "send", limited)

    def post():
        budget = CallBudget(Settings.from_env(), clock=lambda: START + 120, sleep=lambda s: time.sleep(min(s, 1.1)))
        budget.gate = gate
        ThrottledSession(budget).post("https://api.kiwoom.com/api/us/mrkcond", headers={"api-id": "usa20101"}, json={},
                                      timeout=5)
    post()
    with pytest.raises(S01Yield, match="429"):
        post()
    assert len(sent) == 1
