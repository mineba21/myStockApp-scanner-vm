"""PR #15 API 안정성 (2026-11-29, Codex M1·M2 독립 리뷰 SHADOW BLOCKER).

모의 키움 서버(SimKiwoom)를 실제 KiwoomReadOnlyClient·runner.live_reader·LiveStopSellBroker·ShadowBroker·
web.kiwoom_holdings 토큰 캐시 경로 그대로 태운다. HTTP 요청마다 테스트 시계가 흐르므로 429 백오프·인증 재발급·재조회가
같은 시간 축에서 lease·tick 예산과 만난다. 실제 키움 API·실주문·실취소·운영 저널 없음."""
import json
import threading
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
import requests

import trading.kiwoom_readonly as kr
import web.kiwoom_holdings as kh
from tests.auto_stop_fakes import Harness, ts
from tests.test_auto_stop_review4 import SHADOW_ENV
from trading.auto_stop import brokers as B
from trading.auto_stop import quote_health as QH
from trading.auto_stop import runner
from trading.auto_stop.us_calendar import NEW_YORK
from trading.kiwoom_readonly import TOKEN_PATH, KiwoomConfig, KiwoomError, KiwoomReadOnlyClient

KST = timezone(timedelta(hours=9))
CFG = KiwoomConfig("APPKEY-sim-0001", "APPSECRET-sim-0001", "real", 15.0)
T0 = ts(2026, 11, 23, 10, 0)


# ═════════════════════ 모의 키움 ═════════════════════
class Resp:
    def __init__(self, status, data=None):
        self.status_code, self._data, self.headers = status, data or {}, {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code}", response=self)

    def json(self):
        return self._data


class SimKiwoom:
    """outcome: 'ok' | 429 | 401 | 500 | '8005' | 'timeout' | ('slow', 초). 계획이 없으면 'ok'.
    토큰 무효(valid 밖)면 업무 코드 8005 로 응답한다. 받은 요청은 received 에 (api, 종목, 시각) 으로 남는다."""

    def __init__(self, clock):
        self.clock = clock
        self.cost = {"token": 0.0, "usa20101": 0.5, "ust21070": 0.0}
        self.plan, self.valid, self.issued, self.received = {}, set(), [], []
        self.price, self.holdings, self.same_token = "50.00", {}, None
        self.heal_on_issue, self.on_request = True, None

    def queue(self, api, ticker, *outcomes):
        self.plan.setdefault((api, ticker), []).extend(outcomes)

    def take(self, api, ticker):
        q = self.plan.get((api, ticker)) or self.plan.get((api, "*"))
        return q.pop(0) if q else "ok"

    def count(self, api=None, ticker=None):
        return sum(1 for a, t, _ in self.received if (api is None or a == api) and (ticker is None or t == ticker))

    def post(self, url, headers=None, json=None, timeout=None, **kw):
        api = "token" if url.endswith(TOKEN_PATH) else (headers or {}).get("api-id")
        ticker = "" if api == "token" else str((json or {}).get("stk_cd") or "")
        out = self.take(api, ticker)
        cost = self.cost.get(api, 0.5)
        if isinstance(out, tuple) and out[0] == "slow":
            cost, out = out[1], "ok"
        self.received.append((api, ticker, self.clock()))
        if self.on_request:
            self.on_request(api, ticker)
        if out == "timeout" or (timeout is not None and cost > timeout):
            self.clock.advance(timeout if timeout is not None else cost)
            raise requests.Timeout("read timed out")
        self.clock.advance(cost)
        if isinstance(out, int):
            return Resp(out)
        if api == "token":
            tok = self.same_token or f"SIMTOKEN-{len(self.issued) + 1:04d}-" + "y" * 24
            if self.heal_on_issue:
                self.valid.add(tok)
            self.issued.append(tok)
            exp = datetime.now(KST) + timedelta(hours=23)
            return Resp(200, {"token": tok, "expires_dt": exp.strftime("%Y%m%d%H%M%S"), "return_code": 0})
        token = str((headers or {}).get("authorization") or "").split(" ")[-1]
        if out == "8005" or token not in self.valid:
            return Resp(200, {"return_code": 8005, "return_msg": "Token이 유효하지 않습니다"})
        if api == "usa20101":
            now = datetime.fromtimestamp(self.clock(), NEW_YORK)
            return Resp(200, {"stk_cd": ticker, "stex_tp": json.get("stex_tp"), "cur_prc": self.price,
                              "dt": now.strftime("%Y%m%d"), "bid_tm": now.strftime("%H:%M"), "return_code": 0})
        if api == "ust21070":
            rows = [{"stk_cd": t, "poss_qty": str(q), "sell_alowq": str(q), "frgn_stk_book_uv": "60"}
                    for t, q in self.holdings.items()]
            return Resp(200, {"result_list": rows, "return_code": 0})
        return Resp(200, {"return_code": 0})


class SimSession:
    def __init__(self, sim):
        self.sim = sim

    def post(self, *a, **k):
        return self.sim.post(*a, **k)


@pytest.fixture(autouse=True)
def _clean_token_cache():
    def clear():
        kh._TOKEN_CACHE.clear(); kh._LAST_TOKEN.clear(); kh.drain_token_events()
        for name in ("_TOKEN_GEN", "_TOKEN_ATTEMPTS", "_TOKEN_LAST_ATTEMPT"):
            getattr(kh, name, {}).clear()
    clear()
    yield
    clear()


def sim_harness(tmp_path, monkeypatch, *, tickers=("CINF", "EVRG"), **over):
    """runner.broker_factory → live_reader → 실제 KiwoomReadOnlyClient(모의 세션) 경로."""
    h = Harness(tmp_path, monkeypatch, env=SHADOW_ENV, mode="SHADOW", price_interval_sec=60, balance_sync_sec=300,
                factory=lambda mode: factory(mode), **over)
    sim = SimKiwoom(h.clock)
    h.sim, h.made = sim, []
    monkeypatch.setattr(kr.KiwoomConfig, "from_profile", classmethod(lambda cls, profile, *a, **k: CFG))
    monkeypatch.setattr(kr, "KiwoomReadOnlyClient", lambda config, session=None: KiwoomReadOnlyClient(
        config, session=SimSession(sim)))

    def factory(mode):
        broker = runner.broker_factory(mode)
        reader = getattr(broker, "reader", broker)
        reader.clock, reader.sleep = h.clock, h.clock.advance
        h.made.append(reader)
        return broker
    h.clock.set(T0)
    for t in tickers:
        sim.holdings[t] = 10
        h.add(mode="SHADOW", ticker=t)
    return h


def run(h, n=1, step=30):
    outs = []
    for _ in range(n):
        start = h.clock()
        outs.append(h.tick())
        h.clock.set(max(h.clock(), start + step))
    return outs


def stat(h, metric, day="2026-11-23"):
    with h.store.tx() as db:
        return {r["key"]: r["value"] for r in db.execute(
            "SELECT key, value FROM auto_stop_daily_stats WHERE day=? AND mode='SHADOW' AND metric=?", (day, metric))}


def auth_state(h):
    return h.store.runtime_get("auth_state:account1") or {}


def quote_times(h, ticker):
    return [t for a, tk, t in h.sim.received if a == "usa20101" and tk == ticker]


# ═════════════════════ STEP 4: Codex 92초 반례 ═════════════════════
def test_codex_92s_first_ticker_does_not_starve_second(tmp_path, monkeypatch):
    """첫 종목 429×3 → 401 → 재발급 → 429×4, HTTP 1회 8초. 수정 전: 92초 → lease 90초 만료 → 두 번째 종목 0회.
    일반 감시는 429 를 조회 안에서 기다리지 않는다 (다음 tick 에 재시도): 첫 종목 1회, 두 번째 종목 정상 감시."""
    h = sim_harness(tmp_path, monkeypatch)
    h.sim.cost["usa20101"] = 8.0
    h.sim.queue("usa20101", "CINF", 429, 429, 429, 401, 429, 429, 429, 429)
    out = run(h, 1)[0]
    assert out["status"] == "OK"                                     # lease 상실 없음
    assert h.sim.count("usa20101", "EVRG") >= 1                      # 두 번째 정상 종목 감시
    assert stat(h, "quote_ok").get("EVRG") == 1
    cinf = quote_times(h, "CINF")
    assert len(cinf) == 1 and quote_times(h, "EVRG")[0] - T0 == 8.0  # 429 백오프 sleep 없음
    rec = (h.store.runtime_get("quote_errors_recent") or [])[-1]
    assert rec["ticker"] == "CINF" and rec["category"] == "rate_limit" and rec["attempts"] == 1


def test_codex_92s_order_purpose_quote_stays_within_budget(tmp_path, monkeypatch):
    """주문 직전 필수 시세는 기존 2/4/8초 백오프를 유지하되 조회 예산(20초) 안에서만: 92초 → 18초."""
    h = sim_harness(tmp_path, monkeypatch, tickers=("CINF",))
    run(h, 1)
    b = h.made[-1]
    h.sim.cost["usa20101"] = 8.0
    h.sim.queue("usa20101", "CINF", 429, 429, 429, 401, 429, 429, 429, 429)
    start, before = h.clock(), h.sim.count("usa20101", "CINF")
    b.set_quote_retry_429(True)
    with pytest.raises(B.QuoteUnavailable) as e:
        b.quote("CINF", "ND")
    assert h.clock() - start == 18.0 and h.sim.count("usa20101", "CINF") - before == 2
    assert e.value.info["budget_exhausted"] is True and e.value.info["category"] == "rate_limit"


# ═════════════════════ STEP 1: 토큰 발급 실패 대응 ═════════════════════
@pytest.mark.parametrize("cache", ["empty", "expired"])
def test_initial_issue_failure_cooldown(tmp_path, monkeypatch, cache):
    h = sim_harness(tmp_path, monkeypatch, tickers=("CINF",))
    if cache == "expired":
        kh._TOKEN_CACHE[kh._token_key("account1", CFG)] = (time.monotonic() - 1, "SIMTOKEN-old")
    h.sim.queue("token", "", 500)
    run(h, 1)                                                       # 0초: 최초 발급 실패
    st = auth_state(h)
    assert st["open"] is True and st["last_result"] == "issue_failed"
    assert st["first_error_at"] == T0 and st["cooldown_until"] == T0 + 60
    err = st["last_issue_error"]
    assert err["http_status"] == 500 and err["requested_at"] is not None and err["failed_at"] == T0
    assert stat(h, "auth_issue_fail") and stat(h, "http_requests").get("token") == 1   # 실패한 발급도 실제 HTTP
    run(h, 1)                                                       # 30초: cooldown → 발급 생략
    assert h.sim.count("token") == 1 and stat(h, "auth_skip_cooldown")
    run(h, 1)                                                       # 60초: cooldown 종료 → 재발급·실제 조회
    assert h.sim.count("token") == 2 and stat(h, "quote_ok").get("CINF") == 1
    st = auth_state(h)
    assert st["open"] is False and st["last_incident"]["first_error_at"] == T0
    assert st["last_incident"]["outage_sec"] == pytest.approx(60.0)  # 최초 장애 ~ 첫 실제 조회 성공(잔고)
    assert st["last_incident"]["last_issue_error"]["http_status"] == 500


def test_issue_failure_cooldown_survives_restart(tmp_path, monkeypatch):
    h = sim_harness(tmp_path, monkeypatch, tickers=("CINF",))
    h.sim.queue("token", "", 500)
    run(h, 1)
    h.engine = h.new_engine("w2")                                   # 프로세스 재시작 (메모리 상태 없음)
    kh._TOKEN_CACHE.clear()
    run(h, 1)
    assert h.sim.count("token") == 1                                # 저널의 cooldown 으로 발급 생략


@pytest.mark.parametrize("retry", ["500", "timeout", "429"])
def test_retry_failure_after_reissue_keeps_cooldown(tmp_path, monkeypatch, retry):
    """재발급 성공 뒤 재조회가 인증 외 오류로 끝나면 복구 미확인: cooldown 적용, 다음 tick 재발급 생략."""
    h = sim_harness(tmp_path, monkeypatch, tickers=("CINF",))
    run(h, 2)
    h.sim.valid.clear()
    h.sim.queue("usa20101", "CINF", "8005", *({"500": [500], "timeout": ["timeout"], "429": [429]}[retry]))
    run(h, 1)                                                       # 60초 슬롯: 8005 → 재발급 → 재조회 실패
    st = auth_state(h)
    assert h.sim.count("token") == 2 and st["open"] is True and st["last_result"] == "unverified"
    assert st["cooldown_until"] > h.clock() - 30 and stat(h, "auth_recovery_unverified") == {"quote": 1.0}
    h.sim.queue("usa20101", "CINF", "8005")                         # 다음 tick 에도 인증 오류
    run(h, 1)
    assert h.sim.count("token") == 2 and stat(h, "auth_skip_cooldown")


# ═════════════════════ STEP 2: 다른 조회 성공으로 장애 해제 금지 ═════════════════════
def test_other_success_does_not_clear_auth_failure(tmp_path, monkeypatch):
    h = sim_harness(tmp_path, monkeypatch)
    run(h, 2)
    h.sim.queue("usa20101", "CINF", *["8005"] * 20)                 # CINF 만 인증 오류 지속
    run(h, 1)                                                       # 60초: CINF 8005 → 재발급 → 8005, EVRG 성공
    assert h.engine._balance_sync(force=True, mode="SHADOW") if h.store.acquire_lease("w1", h.clock(), 90) else False
    h.engine._end_tick()                                            # 잔고 조회 성공
    st = auth_state(h)
    assert stat(h, "quote_ok").get("EVRG") == 2
    assert st["open"] is True and "quote:CINF" in st["failing"] and st["cooldown_until"] > h.clock()
    run(h, 1)                                                       # 90초: CINF 재실패 → cooldown 으로 발급 생략
    assert h.sim.count("token") == 2
    h.sim.plan.clear()
    run(h, 2)                                                       # 실패했던 CINF 의 실제 성공으로만 해제
    st = auth_state(h)
    assert st["open"] is False and st["last_incident"]["recovered_by"] == "quote:CINF"


# ═════════════════════ STEP 3: 동일 프로필 중복 발급 방지 ═════════════════════
class SlowIssuer:
    def __init__(self, delay=0.05, same=None, fail=False):
        self.delay, self.same, self.fail, self.n, self.lock = delay, same, fail, 0, threading.Lock()

    def issue_token(self):
        with self.lock:
            self.n += 1
            n = self.n
        time.sleep(self.delay)
        if self.fail:
            raise kr._tagged(KiwoomError("OAuth 토큰 발급 HTTP 오류: 500"), kind="http", http_status=500)
        exp = datetime.now(KST) + timedelta(hours=23)
        return {"token": self.same or f"T{n}-" + "z" * 24, "expires_dt": exp.strftime("%Y%m%d%H%M%S")}


def _both(f1, f2):
    out, errs, bar = [None, None], [None, None], threading.Barrier(2)

    def wrap(i, f):
        bar.wait()
        try:
            out[i] = f()
        except Exception as e:      # noqa: BLE001
            errs[i] = e
    ts_ = [threading.Thread(target=wrap, args=(i, f)) for i, f in enumerate((f1, f2))]
    for t in ts_:
        t.start()
    for t in ts_:
        t.join(5)
    return out, errs


def test_concurrent_force_from_holdings_and_auto_stop_single_issue():
    c = SlowIssuer()
    e0 = kh.get_token_entry("account1", CFG, c)
    out, errs = _both(lambda: kh._get_token("account1", CFG, c, force=True),               # 계좌 조회 (기존 형식)
                      lambda: kh.get_token_entry("account1", CFG, c, force=True, stale_gen=e0.gen).token)
    assert errs == [None, None] and c.n == 2 and out[0] == out[1]   # 최초 1 + 강제 1


def test_waiting_force_reuses_issue_completed_by_other():
    c = SlowIssuer(delay=0.2)
    e0 = kh.get_token_entry("account1", CFG, c)
    holder = {}
    t = threading.Thread(target=lambda: holder.setdefault("a", kh.get_token_entry(
        "account1", CFG, c, force=True, stale_gen=e0.gen)))
    t.start()
    time.sleep(0.05)                                                 # A 가 잠금 안에서 발급 중
    b = kh.get_token_entry("account1", CFG, c, force=True, stale_gen=e0.gen)
    t.join(5)
    assert c.n == 2 and b.token == holder["a"].token and b.issued is False and b.gen == holder["a"].gen


def test_same_token_returned_is_new_generation():
    c = SlowIssuer(delay=0, same="SAME-" + "q" * 24)
    e0 = kh.get_token_entry("account1", CFG, c)
    e1 = kh.get_token_entry("account1", CFG, c, force=True, stale_gen=e0.gen)
    assert e1.token == e0.token and e1.gen == e0.gen + 1 and e1.issued is True
    e2 = kh.get_token_entry("account1", CFG, c, force=True, stale_gen=e0.gen)   # 이미 갱신된 세대 → 발급 없음
    assert e2.issued is False and e2.gen == e1.gen and c.n == 2


def test_new_token_and_expired_cache():
    c = SlowIssuer(delay=0)
    e0 = kh.get_token_entry("account1", CFG, c)
    e1 = kh.get_token_entry("account1", CFG, c, force=True, stale_gen=e0.gen)
    assert e1.token != e0.token and e1.gen == e0.gen + 1
    key = kh._token_key("account1", CFG)
    kh._TOKEN_CACHE[key] = (time.monotonic() - 1, e1.token)           # 만료 캐시
    e2 = kh.get_token_entry("account1", CFG, c, force=True, stale_gen=e0.gen)
    assert e2.issued is True and c.n == 3


def test_waiting_caller_does_not_repeat_failed_issue():
    c = SlowIssuer(delay=0.2, fail=True)
    errs = {}

    def a():
        try:
            kh.get_token_entry("account1", CFG, c, force=True)
        except Exception as e:      # noqa: BLE001
            errs["a"] = e
    t = threading.Thread(target=a)
    t.start()
    time.sleep(0.05)
    with pytest.raises(KiwoomError) as b:
        kh.get_token_entry("account1", CFG, c, force=True)
    t.join(5)
    assert c.n == 1 and "a" in errs and getattr(b.value, "peer_failed", False) is True
    assert getattr(b.value, "token_issue", False) is True


def test_other_account_token_independent():
    c1, c4 = SlowIssuer(delay=0), SlowIssuer(delay=0)
    cfg4 = KiwoomConfig("APPKEY-sim-0004", "APPSECRET-sim-0004", "real", 15.0)
    a = kh.get_token_entry("account1", CFG, c1)
    b = kh.get_token_entry("account4", cfg4, c4)
    kh.get_token_entry("account1", CFG, c1, force=True, stale_gen=a.gen)
    assert kh.get_token_entry("account4", cfg4, c4).gen == b.gen and c4.n == 1   # 다른 계좌 캐시·세대 독립


def test_auto_stop_recover_uses_generation_not_string(tmp_path, monkeypatch):
    """다른 경로가 같은 문자열 토큰을 재발급(새 세대)했으면 자동손절은 새로 발급하지 않고 그 세대로 재시도한다."""
    h = sim_harness(tmp_path, monkeypatch, tickers=("CINF",))
    run(h, 2)
    tok = h.sim.issued[0]
    h.sim.same_token = tok
    other = KiwoomReadOnlyClient(CFG, session=SimSession(h.sim))
    kh._get_token("account1", CFG, other, force=True)               # 다른 기능의 재발급 (같은 문자열)
    h.sim.queue("usa20101", "CINF", "8005")                          # 자동손절의 구 세대 요청이 거절됨
    run(h, 1)
    assert h.sim.count("token") == 2 and stat(h, "quote_ok").get("CINF") == 2
    events = h.store.runtime_get("auth_events") or []
    assert any(e["kind"] == "peer_refreshed" for e in events)


# ═════════════════════ STEP 4: 시간 예산·감시 연속성 ═════════════════════
def test_first_429_second_ok(tmp_path, monkeypatch):
    h = sim_harness(tmp_path, monkeypatch)
    h.sim.cost["usa20101"] = 8.0
    h.sim.queue("usa20101", "CINF", *[429] * 8)
    assert run(h, 1)[0]["status"] == "OK" and stat(h, "quote_ok").get("EVRG") == 1


def test_first_timeout_second_ok(tmp_path, monkeypatch):
    h = sim_harness(tmp_path, monkeypatch)
    h.sim.queue("usa20101", "CINF", ("slow", 300))
    assert run(h, 1)[0]["status"] == "OK" and stat(h, "quote_ok").get("EVRG") == 1
    assert quote_times(h, "EVRG")[0] - T0 <= h.st.read_budget_sec + 0.001


def test_reissue_then_429(tmp_path, monkeypatch):
    h = sim_harness(tmp_path, monkeypatch)
    run(h, 2)
    h.sim.cost["usa20101"] = 8.0
    h.sim.queue("usa20101", "CINF", "8005", *[429] * 8)
    start = h.clock()
    assert run(h, 1)[0]["status"] == "OK"
    assert quote_times(h, "CINF")[-1] - start <= h.st.read_budget_sec
    assert quote_times(h, "EVRG")[-1] >= start and auth_state(h)["cooldown_until"] > start


def test_reissue_api_timeout(tmp_path, monkeypatch):
    h = sim_harness(tmp_path, monkeypatch)
    run(h, 2)
    h.sim.valid.clear()
    h.sim.queue("token", "", "timeout")
    start = h.clock()
    assert run(h, 1)[0]["status"] == "OK"
    st = auth_state(h)
    assert st["last_result"] == "issue_failed" and st["last_issue_error"]["error_type"] == "Timeout"
    assert h.clock() - start <= h.st.read_budget_sec * 2 + 1         # 발급 timeout 도 조회 예산 안
    assert h.sim.count("token") == 2                                 # EVRG 는 같은 tick 에 재발급하지 않음


def test_total_api_outage_no_lease_loss(tmp_path, monkeypatch):
    h = sim_harness(tmp_path, monkeypatch, tickers=tuple(f"T{i}" for i in range(10)))
    run(h, 1)
    h.sim.queue("usa20101", "*", *["timeout"] * 500)
    outs = run(h, 6)
    assert all(o["status"] == "OK" for o in outs)                    # 모든 tick 이 lease 안에서 끝난다
    failed = set(stat(h, "quote_fail")) | set(stat(h, "recovery_fail"))
    assert len(failed) == 10                                         # 모든 종목이 장애 기간에 조회·실패 기록됨
    for t in (f"T{i}" for i in range(10)):
        times = [x for x in quote_times(h, t) if x > T0 + 30]
        assert len(times) >= 1


@pytest.mark.parametrize("n", [2, 10])
def test_watch_all_tickers_normal(tmp_path, monkeypatch, n):
    h = sim_harness(tmp_path, monkeypatch, tickers=tuple(f"T{i}" for i in range(n)))
    run(h, 8)                                                        # 4분
    ok = stat(h, "quote_ok")
    assert len(ok) == n and all(v == 4 for v in ok.values())         # 종목마다 60초 슬롯 4회 모두 감시


def test_repeated_failures_do_not_exclude_healthy_tickers(tmp_path, monkeypatch):
    names = tuple(f"T{i}" for i in range(10))
    h = sim_harness(tmp_path, monkeypatch, tickers=names)
    h.sim.cost["usa20101"] = 2.0
    for bad in ("T0", "T1", "T2"):
        h.sim.queue("usa20101", bad, *[429] * 400)
    outs = run(h, 8)
    assert all(o["status"] == "OK" for o in outs)
    ok = stat(h, "quote_ok")
    for t in names[3:]:
        assert ok.get(t, 0) >= 3, (t, ok)                           # 정상 종목은 4개 슬롯 중 대부분 감시
        gaps = [b - a for a, b in zip(quote_times(h, t), quote_times(h, t)[1:])]
        assert max(gaps) <= 120


def test_query_budget_exceeded_recorded(tmp_path, monkeypatch):
    """시간 예산 소진은 원인(429)과 함께 기록된다 (주문 직전 시세 경로: 백오프 유지)."""
    h = sim_harness(tmp_path, monkeypatch, tickers=("CINF",))
    run(h, 1)
    b = h.made[-1]
    h.sim.cost["usa20101"] = 9.0
    h.sim.queue("usa20101", "CINF", 429, 429, 429, 429)
    with pytest.raises(B.QuoteUnavailable) as e:
        b.quote("CINF", "ND")
    info = QH.classify(e.value)
    assert info["budget_exhausted"] is True and info["category"] == "rate_limit" and info["attempts"] == 2


def test_lease_lost_mid_query_keeps_http_stats_and_no_writes(tmp_path, monkeypatch):
    h = sim_harness(tmp_path, monkeypatch)
    run(h, 2)
    before = h.sim.count()

    def steal(api, ticker):
        if api == "usa20101" and ticker == "CINF":
            with h.store.tx() as db:
                db.execute("UPDATE auto_stop_runtime SET value=? WHERE key='lease'",
                           (json.dumps({"owner": "w9", "until": h.clock() + 900}),))
    h.sim.on_request = steal
    health_before = h.store.runtime_get("quote_health:SHADOW")
    out = run(h, 1)[0]
    assert out["status"] == "LEASE_LOST"
    assert h.store.runtime_get("quote_health:SHADOW") == health_before   # 소유권 필요한 상태는 바꾸지 않음
    sent = h.sim.count() - before
    counted = sum(stat(h, "http_requests").values())
    assert counted == h.sim.count() and sent >= 1                   # 중단된 tick 의 HTTP 도 누락 없음


def test_cutoff_reached_during_query_no_order(tmp_path, monkeypatch):
    h = sim_harness(tmp_path, monkeypatch, tickers=("CINF",))
    close = ts(2026, 11, 23, 16, 0)
    cutoff = close - h.st.session_cutoff_min * 60
    h.clock.set(cutoff - 120)
    run(h, 1)
    h.clock.set(cutoff - 5)
    h.sim.price = "40.00"                                           # 손절가 45 이하
    h.sim.queue("usa20101", "CINF", ("slow", 10))                   # 조회 중 cutoff 도달
    run(h, 3)
    assert all((o["sent_at"] or 0) < cutoff for o in h.orders())     # cutoff 이후 주문 전송 없음
    assert not [o for o in h.orders() if (o["sent_at"] or 0) >= cutoff]


# ═════════════════════ STEP 5: 실제 HTTP 요청 집계 ═════════════════════
def test_http_requests_match_server_including_initial_and_forced_token(tmp_path, monkeypatch):
    h = sim_harness(tmp_path, monkeypatch)
    run(h, 2)
    h.sim.valid.clear()                                              # 강제 재발급 유도
    run(h, 2)
    counted = stat(h, "http_requests")
    assert counted.get("token") == h.sim.count("token") == 2        # 최초 발급 + 강제 재발급 (중복 집계 없음)
    assert sum(counted.values()) == h.sim.count()                   # token_issue 는 HTTP 합계에 섞지 않는다
    assert sum(stat(h, "token_issue").values()) == 2
    assert all(k.startswith("auto_stop:") for k in stat(h, "token_issue"))


def test_http_requests_count_initial_issue_failure(tmp_path, monkeypatch):
    h = sim_harness(tmp_path, monkeypatch)
    h.sim.queue("token", "", "timeout")
    run(h, 1)
    assert stat(h, "http_requests") == {"token": 1} and h.sim.count() == 1


def test_other_feature_token_issue_not_counted_as_auto_stop(tmp_path, monkeypatch):
    h = sim_harness(tmp_path, monkeypatch)
    run(h, 1)
    other = KiwoomReadOnlyClient(CFG, session=SimSession(h.sim))
    kh._get_token("account1", CFG, other, force=True)               # 계좌 조회 기능의 발급
    run(h, 1)
    assert stat(h, "http_requests").get("token") == 1               # 자동손절이 보낸 발급만
    assert stat(h, "token_issue").get("other:force:ok") == 1


def test_real_local_http_server_counts(tmp_path, monkeypatch):
    """로컬 HTTP 서버가 실제로 받은 요청 수 = 자동손절 http_requests 집계."""
    import http.server

    received = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            api = self.headers.get("api-id") or "token"
            received.append(api)
            if api == "token":
                exp = (datetime.now(KST) + timedelta(hours=23)).strftime("%Y%m%d%H%M%S")
                data = {"token": "LOCALTOKEN-" + "w" * 24, "expires_dt": exp, "return_code": 0}
            elif api == "ust21070":
                data = {"result_list": [{"stk_cd": "CINF", "poss_qty": "10", "sell_alowq": "10",
                                         "frgn_stk_book_uv": "60"}], "return_code": 0}
            else:
                now = datetime.fromtimestamp(clock(), NEW_YORK)
                data = {"stk_cd": body.get("stk_cd"), "stex_tp": body.get("stex_tp"), "cur_prc": "50.00",
                        "dt": now.strftime("%Y%m%d"), "bid_tm": now.strftime("%H:%M"), "return_code": 0}
            raw = json.dumps(data).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *a):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    local = f"http://127.0.0.1:{server.server_address[1]}"

    class Redirect(requests.Session):
        def post(self, url, *a, **k):
            return super().post(url.replace(kr.REAL_BASE_URL, local), *a, **k)

    h = sim_harness(tmp_path, monkeypatch, tickers=("CINF",))
    clock = h.clock
    monkeypatch.setattr(kr, "KiwoomReadOnlyClient", lambda config, session=None: KiwoomReadOnlyClient(
        config, session=Redirect()))
    h.set(balance_sync_sec=0)
    try:
        for _ in range(4):
            h.tick()
            h.clock.advance(60)
            if len(received) >= 10:
                break
        while len(received) < 10:
            h.tick()
            h.clock.advance(60)
    finally:
        server.shutdown()
    counted = stat(h, "http_requests")
    assert len(received) >= 10 and sum(counted.values()) == len(received)
    assert counted.get("token") == received.count("token") == 1


# ═════════════════════ STEP 6: 만료시간 표시 ═════════════════════
@pytest.mark.parametrize("expires", [None, "not-a-date", "2026"])
def test_unknown_expiry_is_not_shown_as_real(expires):
    class C:
        def issue_token(self):
            d = {"token": "TOK-" + "e" * 24}
            if expires is not None:
                d["expires_dt"] = expires
            return d
    kh._get_token("account1", CFG, C())
    ev = kh.drain_token_events()[-1]
    assert ev["remaining_sec"] is None and ev["token_expires_at"] is None and ev["expiry_known"] is False
    assert ev["cache_until"] is not None and ev["cached"] is True    # 캐시 재사용 예정(폴백 TTL)은 따로 표시


def test_known_expiry_shown():
    class C:
        def issue_token(self):
            exp = datetime.now(KST) + timedelta(hours=10)
            return {"token": "TOK-" + "k" * 24, "expires_dt": exp.strftime("%Y%m%d%H%M%S")}
    kh._get_token("account1", CFG, C())
    ev = kh.drain_token_events()[-1]
    assert ev["expiry_known"] is True and 35000 < ev["remaining_sec"] <= 36000 and ev["token_expires_at"]
