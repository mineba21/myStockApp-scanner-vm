"""PR #15 잔여 API 안정성 (2026-11-29, Codex 2차 리뷰): 정상 종목 우선 감시·장애 복구 조회 제한, 조회 deadline 이후
HTTP 전송 금지, 토큰 문자열·발급 세대 일관성, 관리 종료 종목의 인증 장애 정리.

test_auto_stop_api_stability 의 모의 키움 서버(SimKiwoom)·runner 경로를 그대로 쓴다. 실제 키움·실주문·운영 저널 없음."""
import threading

import pytest

import web.kiwoom_holdings as kh
from tests.test_auto_stop_api_stability import (CFG, KST, T0, Resp, SimKiwoom, SimSession, _clean_token_cache,  # noqa: F401
                                                auth_state, quote_times, run, sim_harness, stat)
from trading.auto_stop import brokers as B
from trading.auto_stop.service import daily_report
from trading.kiwoom_readonly import KiwoomConfig, KiwoomError, KiwoomReadOnlyClient, _tagged
from datetime import datetime, timedelta


# ═════════════════════ 공통 도우미 ═════════════════════
def run_fixed(h, minutes=30):
    """APScheduler 30초 고정 스케줄: 앞 tick 이 늦게 끝나면 그 회차는 건너뛴다 (max_instances=1)."""
    start, outs = h.clock(), []
    for k in range(minutes * 2):
        target = start + 30 * k
        if h.clock() > target:
            outs.append({"status": "SKIPPED"})
            continue
        h.clock.set(target)
        outs.append(h.tick())
    h.clock.set(max(h.clock(), start + minutes * 60))
    return outs


def watch_rows(h):
    rep = daily_report(h.store, "2026-11-23", "SHADOW", h.st, now=h.clock())
    return {p["ticker"]: p for p in rep["watch"]["positions"]}


def healthy_summary(h, healthy):
    rows = watch_rows(h)
    ok = sum(rows[t]["ok_checks"] for t in healthy)
    exp = sum(rows[t]["expected_checks"] for t in healthy)
    gap = max(rows[t]["gaps"]["max_sec"] for t in healthy)
    return ok, exp, gap


class PagedSim(SimKiwoom):
    """잔고 연속조회 페이지(cont-yn)와 주문내역(ust21150) 응답을 더한 모의 서버."""

    def __init__(self, clock):
        super().__init__(clock)
        self.balance_pages = 1

    def post(self, url, headers=None, json=None, timeout=None, **kw):
        resp = super().post(url, headers=headers, json=json, timeout=timeout, **kw)
        api = (headers or {}).get("api-id")
        if api == "ust21070" and resp.status_code == 200 and self.balance_pages > 1:
            n = sum(1 for a, _, _ in self.received if a == "ust21070")
            if n % self.balance_pages:
                resp.headers = {"cont-yn": "Y", "next-key": f"k{n}"}
        if api == "ust21150" and resp.status_code == 200:
            resp._data = {"return_code": 0, "ovrs_ord_cntr": []}
        return resp


class FakeLock:
    """토큰 발급 잠금 대기를 흉내 낸다: acquire 하는 동안 테스트 시계가 wait 초 흐른다."""

    def __init__(self, clock, wait):
        self.clock, self.wait, self.timeouts = clock, wait, []

    def acquire(self, blocking=True, timeout=-1):
        self.timeouts.append(timeout)
        self.clock.advance(self.wait)
        return True

    def release(self):
        pass

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *a):
        self.release()


# ═════════════════════ STEP 1: 정상 종목 우선 감시 ═════════════════════
def test_mixed_30min_healthy_tickers_prioritized(tmp_path, monkeypatch):
    """Codex 30분 조건: 10종목, T0~T2 429 지속, 시세 HTTP 2초, 30초 고정 스케줄. 수정 전 정상 7종목 188/210
    (T3~T5 30, T6~T7 28, T8~T9 21). 정상 종목 감시를 먼저 확보하고 장애 종목 회복 조회는 tick 당 1회로 순환한다."""
    names = tuple(f"T{i}" for i in range(10))
    h = sim_harness(tmp_path, monkeypatch, tickers=names)
    h.sim.cost["usa20101"] = 2.0
    for bad in names[:3]:
        h.sim.queue("usa20101", bad, *[429] * 5000)
    outs = run_fixed(h)
    assert all(o["status"] == "OK" for o in outs)
    rows = watch_rows(h)
    for t in names[3:]:
        assert rows[t]["ok_checks"] == rows[t]["expected_checks"] == 30, (t, rows[t]["ok_checks"])
        assert rows[t]["gaps"]["max_sec"] <= 120
    assert not stat(h, "slot_deferred")                          # 정상 종목에 예산 연기 집중 없음
    for bad in names[:3]:                                        # 장애 종목도 회복 조회 기회를 순환으로 받는다
        assert len(quote_times(h, bad)) >= 10
    assert sum(stat(h, "http_requests").values()) == h.sim.count()


@pytest.mark.parametrize("n", [2, 5, 10])
def test_normal_watch_rate_30min(tmp_path, monkeypatch, n):
    h = sim_harness(tmp_path, monkeypatch, tickers=tuple(f"T{i}" for i in range(n)))
    h.sim.cost["usa20101"] = 2.0
    run_fixed(h)
    ok, exp, gap = healthy_summary(h, [f"T{i}" for i in range(n)])
    assert ok == exp == 30 * n and gap <= 60


@pytest.mark.parametrize("bad", [429, "timeout"])
def test_one_of_two_faulty(tmp_path, monkeypatch, bad):
    h = sim_harness(tmp_path, monkeypatch, tickers=("T0", "T1"))
    h.sim.cost["usa20101"] = 2.0
    h.sim.queue("usa20101", "T0", *[bad] * 5000)
    run_fixed(h)
    ok, exp, gap = healthy_summary(h, ["T1"])
    assert ok == exp == 30 and gap <= 120


def test_mixed_timeout_faulty(tmp_path, monkeypatch):
    names = tuple(f"T{i}" for i in range(10))
    h = sim_harness(tmp_path, monkeypatch, tickers=names)
    h.sim.cost["usa20101"] = 2.0
    for bad in names[:3]:
        h.sim.queue("usa20101", bad, *["timeout"] * 5000)
    run_fixed(h)
    ok, exp, gap = healthy_summary(h, names[3:])
    assert ok / exp >= 0.95 and gap <= 120


def test_watch_429_no_in_call_backoff(tmp_path, monkeypatch):
    """일반 감시 429 는 조회 안에서 2/4/8초를 기다리지 않는다 (요청 1회 후 다음 tick)."""
    h = sim_harness(tmp_path, monkeypatch, tickers=("T0", "T1"))
    h.sim.queue("usa20101", "T0", 429)
    run(h, 1)
    assert len(quote_times(h, "T0")) == 1 and quote_times(h, "T1")[0] - T0 == 0.5
    run(h, 1)                                                     # 같은 슬롯에서 다음 tick 에 다시 시도
    assert len(quote_times(h, "T0")) == 2 and stat(h, "quote_ok").get("T0") == 1


def test_common_rate_limit_stops_tick(tmp_path, monkeypatch):
    """서로 다른 종목이 연달아 429 면 공통 호출 제한으로 보고 그 tick 의 남은 시세 조회를 멈춘다."""
    names = tuple(f"T{i}" for i in range(6))
    h = sim_harness(tmp_path, monkeypatch, tickers=names)
    h.sim.queue("usa20101", "*", 429, 429, 429, 429, 429, 429)
    run(h, 1)
    assert h.sim.count("usa20101") == 2 and stat(h, "rate_limit_tick_stop") == {"": 1.0}
    assert sum(stat(h, "slot_rate_limit_deferred").values()) == 4
    h.sim.plan.clear()
    run(h, 1)                                                     # 다음 tick: 밀린 종목 먼저
    assert set(stat(h, "quote_ok")) == set(names)


def test_total_outage_then_recovery(tmp_path, monkeypatch):
    names = tuple(f"T{i}" for i in range(5))
    h = sim_harness(tmp_path, monkeypatch, tickers=names)
    run(h, 2)
    h.sim.queue("usa20101", "*", *["timeout"] * 60)
    outs = run(h, 8)
    assert all(o["status"] == "OK" for o in outs)
    assert h.store.runtime_get("quote_global_hold")               # 공통 장애 판정 유지
    h.sim.plan.clear()
    run(h, 16)
    assert not h.store.runtime_get("quote_global_hold")           # 회복 증거 후 해제
    before = dict(stat(h, "quote_ok"))
    run(h, 4)
    assert all(stat(h, "quote_ok").get(t, 0) > before.get(t, 0) for t in names)


def test_balance_and_watch_same_tick(tmp_path, monkeypatch):
    h = sim_harness(tmp_path, monkeypatch, tickers=("T0", "T1", "T2"))
    h.set(balance_sync_sec=30)
    h.sim.cost.update(ust21070=3.0)
    h.sim.queue("usa20101", "T0", *[429] * 50)
    run_fixed(h, minutes=5)
    ok, exp, gap = healthy_summary(h, ["T1", "T2"])
    assert ok == exp and h.sim.count("ust21070") >= 5


# ═════════════════════ STEP 2: deadline 이후 HTTP 전송 금지 ═════════════════════
def _after_deadline(h, start, budget=20.0, api=None):
    """남은 예산이 최소 요청 시간(1초)보다 짧은 시점 이후에 서버가 받은 요청."""
    limit = start + budget - B.MIN_HTTP_TIMEOUT_SEC
    return [(a, t) for a, tk, t in h.sim.received if t > limit and (api is None or a == api)]


def test_token_lock_wait_35s_no_issue_after_deadline(tmp_path, monkeypatch):
    """강제 재발급이 잠금을 35초 기다린 뒤 예산이 지났으면 발급 HTTP 를 보내지 않는다 (수정 전: 35.5초에 전송)."""
    h = sim_harness(tmp_path, monkeypatch, tickers=("CINF",))
    run(h, 2)
    lock = FakeLock(h.clock, 35)
    monkeypatch.setattr(kh, "_TOKEN_LOCK", lock)
    h.sim.queue("usa20101", "CINF", "8005")
    start = h.clock()
    run(h, 1)
    assert h.sim.count("token") == 1 and not _after_deadline(h, start)
    assert lock.timeouts and 0 < lock.timeouts[0] <= 20            # 잠금 대기 자체도 남은 예산으로 제한
    assert stat(h, "auth_skip_budget") and not stat(h, "auth_issue_fail")   # 보내지 않은 발급은 발급 실패가 아님


def test_order_history_backoff_stops_at_deadline(tmp_path, monkeypatch):
    """주문내역 429 백오프: 다섯 번째 요청을 예산 밖에서 보내지 않는다 (수정 전: 32초에 전송)."""
    h = sim_harness(tmp_path, monkeypatch, tickers=("CINF",))
    h.sim.__class__ = PagedSim
    h.sim.balance_pages = 1
    run(h, 1)
    b = h.made[-1]
    h.sim.cost["ust21150"] = 4.0
    h.sim.queue("ust21150", "*", *[429] * 20)
    start = h.clock()
    with pytest.raises(KiwoomError):                              # 자동 손절 기본: 예산을 아는 백오프
        b.day_orders("CINF")
    assert not _after_deadline(h, start) and h.clock() - start <= 20
    b.evidence.sleeper = h.clock.advance                          # Codex 반례: 백오프가 예산을 모르고 기다려도
    start = h.clock()
    with pytest.raises(KiwoomError):
        b.day_orders("CINF")
    assert not _after_deadline(h, start)                          # 전송 직전 검사로 예산 밖 요청 0회


def test_balance_pagination_stops_at_deadline_and_never_partial(tmp_path, monkeypatch):
    h = sim_harness(tmp_path, monkeypatch, tickers=("CINF",))
    h.sim.__class__ = PagedSim
    run(h, 1)
    b = h.made[-1]
    h.sim.balance_pages = 10
    h.sim.cost["ust21070"] = 6.5
    start = h.clock()
    with pytest.raises(Exception):                               # 불완전한 잔고를 결과로 돌려주지 않는다
        b.holdings()
    assert not _after_deadline(h, start)
    assert sum(1 for a, _, t in h.sim.received if a == "ust21070" and t >= start) <= 3


def test_initial_issue_lock_wait_respects_budget(tmp_path, monkeypatch):
    h = sim_harness(tmp_path, monkeypatch, tickers=("CINF",))
    monkeypatch.setattr(kh, "_TOKEN_LOCK", FakeLock(h.clock, 35))
    run(h, 1)
    assert h.sim.count("token") == 0                              # 잠금 대기 35초 뒤 예산 밖: 최초 발급도 보내지 않음
    assert not stat(h, "auth_issue_fail") and stat(h, "http_requests") == {}


def test_initial_issue_slow_response_bounded(tmp_path, monkeypatch):
    h = sim_harness(tmp_path, monkeypatch, tickers=("CINF",))
    h.sim.queue("token", "", ("slow", 300))
    run(h, 1)
    assert h.sim.count("token") == 1 and auth_state(h)["last_issue_error"]["error_type"] == "Timeout"
    assert auth_state(h)["last_issue_error"]["failed_at"] - T0 <= 20     # 최초 발급도 조회 예산 안에서 끝난다


def test_429_then_401_complex_no_send_after_deadline(tmp_path, monkeypatch):
    h = sim_harness(tmp_path, monkeypatch, tickers=("CINF", "EVRG"))
    run(h, 1)
    b = h.made[-1]
    h.sim.cost["usa20101"] = 8.0
    h.sim.cost["token"] = 3.0
    h.sim.queue("usa20101", "CINF", 429, 401, 429, 429)
    start = h.clock()
    b.set_quote_retry_429(True)
    with pytest.raises(B.QuoteUnavailable):
        b.quote("CINF", "ND")
    assert not _after_deadline(h, start)


# ═════════════════════ STEP 3: 토큰 문자열·발급 세대 일관성 ═════════════════════
class CountingIssuer:
    def __init__(self, same=None, prefix="W"):
        self.n, self.same, self.prefix = 0, same, prefix

    def issue_token(self):
        self.n += 1
        exp = datetime.now(KST) + timedelta(hours=20)
        return {"token": self.same or f"{self.prefix}{self.n}-" + "v" * 24, "expires_dt": exp.strftime("%Y%m%d%H%M%S")}


class PortfolioClient:
    """계좌 조회 경로용. first_hook 은 첫 잔고 조회에서 한 번 부른다 (다른 경로 갱신 흉내)."""

    def __init__(self, issuer, dead, first_hook=None):
        self.issuer, self.dead, self.first_hook, self.calls = issuer, dead, first_hook, 0

    def issue_token(self):
        return self.issuer.issue_token()

    def _guard(self, token):
        self.calls += 1
        if self.calls == 1 and self.first_hook:
            self.first_hook()
        if str(token) in self.dead:
            raise KiwoomError("계좌 잔고 조회 실패 (3): 인증에 실패했습니다[8005:Token이 유효하지 않습니다]")

    def get_account_balance(self, token, **kw):
        self._guard(token)
        return {"summary": {}, "holdings": []}

    def get_overseas_account_balance(self, token, **kw):
        self._guard(token)
        return {"summary": {}, "holdings": [], "complete": True}

    def get_domestic_deposit(self, token, **kw):
        return {"summary": {}, "items": []}

    def get_overseas_deposit(self, token, **kw):
        return {"summary": {}, "items": []}

    def get_overseas_currency_valuation(self, token, **kw):
        return {"summary": {}, "items": []}

    def get_overseas_valuation(self, token, **kw):
        return {"summary": {}, "items": []}


@pytest.mark.parametrize("when", ["after_acquire", "during_request"])
@pytest.mark.parametrize("same", [False, True])
def test_holdings_path_uses_generation_of_token_it_used(monkeypatch, when, same):
    """최초 발급 1회 + 다른 경로 갱신 1회 → 계좌 조회의 인증 오류 처리는 세 번째 발급을 하지 않는다."""
    issuer = CountingIssuer(same="SAME-" + "s" * 24 if same else None)
    first = kh._get_token("account1", CFG, issuer)
    dead = {str(first)} if not same else set()

    def refresh():
        kh._get_token("account1", CFG, issuer, force=True)       # 다른 기능의 갱신 (새 세대)
        if same:
            dead.clear()

    if same:
        dead.add(str(first))                                     # 같은 문자열이지만 구 세대 요청은 거절된 상황
    client = PortfolioClient(issuer, dead, first_hook=refresh if when == "during_request" else None)
    if when == "after_acquire":
        real = kh._get_token
        state = {"done": False}

        def wrapped(*a, **k):
            tok = real(*a, **k)
            if not state["done"] and not k.get("force"):
                state["done"] = True
                refresh()
            return tok
        monkeypatch.setattr(kh, "_get_token", wrapped)
    monkeypatch.setattr(kh, "load_profile_configs", lambda: {"account1": CFG})
    kh._BALANCE_CACHE.update(expires_at=0.0, rows=[], accounts=[])
    kh._load_kiwoom_portfolio(force=True, client_factory=lambda cfg: client)
    assert issuer.n == 2


def test_agent_snapshot_uses_generation_of_token_it_used(monkeypatch):
    from agent_runtime import broker_capture
    from trading import kiwoom_readonly as api
    cfg4 = KiwoomConfig("APPKEY-sim-0004", "APPSECRET-sim-0004", "real", 15.0)
    issuers = {"account1": CountingIssuer(prefix="A"), "account4": CountingIssuer(prefix="K")}
    dead = set()
    state = {"refreshed": False}

    class Client:
        def __init__(self, config):
            self.config = config
            self.profile = "account1" if config is CFG else "account4"

        def issue_token(self):
            return issuers[self.profile].issue_token()

        def _check(self, token):
            if self.profile == "account1" and not state["refreshed"]:
                state["refreshed"] = True
                dead.add(str(token))
                kh._get_token("account1", CFG, Client(CFG), force=True)      # 인증 오류 직전 다른 경로 갱신
            if str(token) in dead:
                raise KiwoomError("미국주식 원장잔고 조회 실패 (8005): Token이 유효하지 않습니다")

        def get_overseas_account_balance(self, token):
            self._check(token)
            return {"complete": True, "holdings": []}

        def get_account_balance(self, token):
            self._check(token)
            return {"complete": True, "holdings": []}

    monkeypatch.setattr(api, "load_profile_configs", lambda: {"account1": CFG, "account4": cfg4})
    monkeypatch.setattr(api, "KiwoomReadOnlyClient", Client)
    broker_capture.load_snapshot()
    assert issuers["account1"].n == 2 and issuers["account4"].n == 1   # 세 번째 발급 없음, 다른 계좌 독립


def test_token_string_carries_generation_snapshot():
    issuer = CountingIssuer()
    t1 = kh._get_token("account1", CFG, issuer)
    t2 = kh._get_token("account1", CFG, issuer, force=True, stale_gen=t1.gen)
    assert (t1.gen, t2.gen) == (1, 2) and kh.peek_entry("account1", CFG) == (str(t2), 2, False)
    key = kh._token_key("account1", CFG)
    assert len(kh._TOKEN_CACHE[key]) == 3 and kh._TOKEN_CACHE[key][2] == 2   # 문자열·세대를 한 항목으로 저장


@pytest.mark.parametrize("n", [2, 5])
def test_concurrent_force_same_generation(n):
    import time as _t

    class Slow(CountingIssuer):
        def issue_token(self):
            _t.sleep(0.05)
            return super().issue_token()
    issuer = Slow()
    t0 = kh._get_token("account1", CFG, issuer)
    bar, out = threading.Barrier(n), []

    def f():
        bar.wait()
        out.append(kh._get_token("account1", CFG, issuer, force=True, stale_gen=t0.gen))
    ts = [threading.Thread(target=f) for _ in range(n)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(5)
    assert issuer.n == 2 and len({(str(x), x.gen) for x in out}) == 1


# ═════════════════════ STEP 4: 관리 종료 종목의 인증 장애 정리 ═════════════════════
def test_managed_end_removes_auth_target_without_recovery(tmp_path, monkeypatch):
    h = sim_harness(tmp_path, monkeypatch, tickers=("CINF", "EVRG"))
    run(h, 2)
    h.sim.queue("usa20101", "CINF", *["8005"] * 100)
    run(h, 1)
    st = auth_state(h)
    assert "quote:CINF" in st["failing"] and st["open"] is True
    cooldown = st["cooldown_until"]
    pid = next(p["id"] for p in h.store.positions(mode="SHADOW") if p["ticker"] == "CINF")
    h.store.update_position(pid, h.clock(), state="EXTERNAL_CLOSED", review_reason="테스트: 관리 종료")
    run(h, 14)                                                     # 7분
    st = auth_state(h)
    assert "quote:CINF" not in (st.get("failing") or {}) and st["open"] is False
    assert st["last_result"] == "observation_ended" and st["last_incident"]["closed_by"] == "observation_ended"
    assert st["last_incident"]["verified"] is False and st["last_incident"]["ended_targets"] == ["quote:CINF"]
    assert not stat(h, "auth_recovery_ok") and stat(h, "auth_observation_ended") == {"quote": 1.0}
    assert st["cooldown_until"] == cooldown                        # 관리 종료로 발급 제한을 풀지 않는다
    assert st["last_incident"]["first_error"]["where"] == "quote:CINF"   # 장애 이력 보존


def test_managed_end_keeps_other_failing_targets(tmp_path, monkeypatch):
    h = sim_harness(tmp_path, monkeypatch, tickers=("CINF", "EVRG", "ABC"))
    run(h, 2)
    h.sim.queue("usa20101", "CINF", *["8005"] * 100)
    h.sim.queue("usa20101", "EVRG", *["8005"] * 100)
    run(h, 4)
    assert {"quote:CINF", "quote:EVRG"} <= set(auth_state(h)["failing"])
    pid = next(p["id"] for p in h.store.positions(mode="SHADOW") if p["ticker"] == "CINF")
    h.store.update_position(pid, h.clock(), state="EXTERNAL_CLOSED", review_reason="테스트: 관리 종료")
    run(h, 2)
    st = auth_state(h)
    assert st["open"] is True and "quote:EVRG" in st["failing"] and "quote:CINF" not in st["failing"]
    assert "quote:CINF" in [e["target"] for e in st.get("ended_targets") or []]
