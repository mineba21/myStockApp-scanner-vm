"""auto_buy_us ↔ 최신 S01(PR #15 API 안정화) 호환성: 호출 예산·인증 토큰·장애 상태 격리 (가짜 전송만).

- S01 LiveStopSellBroker.quote 는 이제 모든 예외를 QuoteUnavailable 로 감싼다. SHADOW 의 RateLimited·BudgetExhausted
  는 감싸여도 원래 예외로 엔진까지 올라가야 한다 (tick 즉시 정지·호출 0 유지).
- 토큰 발급은 web.kiwoom_holdings.get_token_entry (프로세스 공용 잠금·세대) 를 쓴다. SHADOW 예산 때문에 보내지 않은
  발급은 '발급 실패'로 기록되지 않아야 한다 (S01 대기자가 peer_failed 로 끝나지 않게).
- 강제 재발급은 SHADOW 가 쓴 토큰 세대를 stale_gen 으로 넘겨, S01 이 이미 갱신했으면 새로 발급하지 않는다.
- SHADOW 조회는 S01 의 AuthRecovery·조회 시간 예산·HTTP 집계 객체를 공유하지 않는다.
"""
from __future__ import annotations

import pytest

from tests.auto_buy_us_fakes import INVALID_TOKEN, FakeClock, FakeKiwoomAdapter, kst_ts, ny_ts, orderbook

MON_1002 = ny_ts(2026, 11, 23, 10, 2)
PEAK = kst_ts(2026, 11, 24, 9, 30)


@pytest.fixture
def settings():
    from trading.auto_buy_us.settings import Settings
    return Settings(mode="SHADOW", mode_block=None, journal_path="", kill=False)


@pytest.fixture(autouse=True)
def _clean_tokens(monkeypatch):
    import trading.auto_buy_us.market as market
    from web import kiwoom_holdings as kh
    monkeypatch.delenv("KIWOOM_US_ORDERBOOK_ASK_FIELD", raising=False)
    monkeypatch.delenv("KIWOOM_US_ORDERBOOK_BID_FIELD", raising=False)
    kh.clear_kiwoom_cache()
    kh.drain_token_events()
    monkeypatch.setattr(market, "_LAST_TOKEN_GEN", None, raising=False)
    yield
    kh.clear_kiwoom_cache()
    kh.drain_token_events()


def _rig(settings, t=MON_1002, script=None):
    from trading.auto_buy_us.limiter import CallBudget, ThrottledSession
    from trading.auto_buy_us.market import KiwoomMarketData
    from trading.auto_stop.brokers import LiveStopSellBroker
    from trading.kiwoom_readonly import KiwoomConfig, KiwoomReadOnlyClient

    clock = FakeClock(t)
    budget = CallBudget(settings, clock=clock, sleep=clock.sleep)
    session = ThrottledSession(budget)
    fake = FakeKiwoomAdapter(clock, script).mount(session)
    config = KiwoomConfig("k", "s", "real")
    client = KiwoomReadOnlyClient(config, session=session)
    reader = LiveStopSellBroker(config, client=client, token="T", allow_orders=False)
    budget.start_tick()
    return clock, budget, fake, reader, KiwoomMarketData(reader, budget, settings, clock=clock)


# --- 1. 호출 예산 예외가 S01 의 QuoteUnavailable 감싸기를 통과한다 ------------------

def test_s01_quote_now_wraps_rate_limited(settings):
    """전제 확인: 최신 S01 reader.quote 는 RateLimited 를 QuoteUnavailable 로 감싼다 (원인 사슬에는 남는다)."""
    from trading.auto_buy_us.limiter import RateLimited
    from trading.auto_stop.quotes import QuoteUnavailable
    _, _, fake, reader, _ = _rig(settings, script={"usa20101": (429, {"return_code": -1})})
    with pytest.raises(QuoteUnavailable) as info:
        reader.quote("AAPL", "ND")
    assert isinstance(info.value.__cause__, RateLimited)
    assert fake.count() == 1                        # S01 2/4/8초 429 재시도 없음


def test_market_quote_reraises_rate_limited(settings):
    from trading.auto_buy_us.limiter import RateLimited
    _, budget, fake, _, market = _rig(settings, script={"usa20101": (429, {"return_code": -1})})
    with pytest.raises(RateLimited):
        market.quote("AAPL", "ND")
    assert fake.count() == 1
    assert budget.cooldown_until > 0


def test_market_quote_reraises_budget_exhausted_without_http(settings):
    from trading.auto_buy_us.limiter import BudgetExhausted
    _, budget, fake, _, market = _rig(settings, t=PEAK,
                                      script={"usa20101": lambda b: (200, orderbook("AAPL", "ND", "1", PEAK))})
    with pytest.raises(BudgetExhausted):
        market.quote("AAPL", "ND")
    assert fake.count() == 0


def test_market_quote_ordinary_failure_still_invalid_evidence(settings):
    """예산 예외가 아닌 실패(timeout·업무 오류)는 기존처럼 invalid 시세 근거로 남는다."""
    _, _, _, _, market = _rig(settings, script={"usa20101": "TIMEOUT"})
    ev = market.quote("AAPL", "ND")
    assert ev.valid is False and ev.invalid_reason


def test_cooldown_after_429_blocks_following_tickers(settings):
    """429 뒤 같은 tick 의 다음 종목은 HTTP 를 보내지 않고 BudgetExhausted 로 올라간다."""
    from trading.auto_buy_us.limiter import BudgetExhausted, RateLimited
    clock, _, fake, _, market = _rig(settings, script={"usa20101": (429, {"return_code": -1})})
    with pytest.raises(RateLimited):
        market.quote("AAPL", "ND")
    clock.advance(5)
    with pytest.raises(BudgetExhausted):
        market.quote("MSFT", "ND")
    assert fake.count() == 1


# --- 2. 인증 상태 격리 ----------------------------------------------------------

def test_shadow_reader_has_no_s01_auth_recovery_or_read_budget(settings):
    _, _, _, reader, _ = _rig(settings)
    assert reader._auth is None                     # S01 AuthRecovery 를 붙이지 않는다 (S01 저널 runtime 미변경)
    assert reader.read_budget_sec is None
    assert reader.orders is None


def test_shadow_invalid_token_does_not_issue_or_record(settings):
    """8005 를 받아도 SHADOW 는 그 자리에서 재발급하지 않는다 (다음 tick 에 stale_gen 으로만)."""
    from web import kiwoom_holdings as kh
    from trading.auto_buy_us.market import AuthFailed
    _, _, fake, _, market = _rig(settings, script={"usa20101": (200, INVALID_TOKEN)})
    with pytest.raises(AuthFailed):
        market.quote("AAPL", "ND")
    assert market.token_invalid is True
    assert fake.count("oauth") == 0
    assert kh.drain_token_events() == []


def test_budget_exhausted_is_not_sent():
    from trading.auto_buy_us.limiter import BudgetExhausted
    assert getattr(BudgetExhausted("x"), "not_sent", False) is True


def test_budget_skipped_token_issue_not_recorded_as_failed_attempt(settings):
    """피크 시간에 SHADOW 가 토큰 발급을 시도해도 HTTP 를 보내지 않았으므로 발급 실패로 기록되지 않는다.
    (기록되면 같은 잠금을 기다리던 S01 발급이 TokenIssueSkipped(peer_failed) 로 끝난다.)"""
    from trading.auto_buy_us.limiter import BudgetExhausted, CallBudget, ThrottledSession
    from trading.kiwoom_readonly import KiwoomConfig, KiwoomReadOnlyClient
    from web import kiwoom_holdings as kh
    clock = FakeClock(PEAK)
    budget = CallBudget(settings, clock=clock, sleep=clock.sleep)
    session = ThrottledSession(budget)
    fake = FakeKiwoomAdapter(clock, {"oauth": (200, {"return_code": 0, "token": "N"})}).mount(session)
    config = KiwoomConfig("k", "s", "real")
    client = KiwoomReadOnlyClient(config, session=session)
    key = kh._token_key("account1", config)
    with pytest.raises(BudgetExhausted):
        kh.get_token_entry("account1", config, client, reason="auto_buy_us_tick")
    assert fake.count() == 0
    assert kh._TOKEN_ATTEMPTS.get(key, 0) == 0
    assert key not in kh._TOKEN_LAST_ATTEMPT
    assert kh.drain_token_events() == []


# --- 3. build_market_data: 토큰 발급 경로 ----------------------------------------

@pytest.fixture
def live_env(monkeypatch, tmp_path):
    from trading.kiwoom_readonly import KiwoomConfig
    from web import kiwoom_holdings as kh
    monkeypatch.setenv("KIWOOM_WEB_ENABLED", "true")
    monkeypatch.setenv("SCANNER_ORDER_JOURNAL_PATH", str(tmp_path / "s01.sqlite"))
    monkeypatch.setattr(KiwoomConfig, "from_profile", classmethod(lambda cls, p: KiwoomConfig("k", "s", "real")))
    calls = []
    gen = {"n": 0}

    def fake_entry(profile, config, client, *, force=False, reason=None, stale_gen=None, gate=None,
                   lock_timeout=None, detached=False, accept=None):
        assert detached                    # 발급 응답을 기다리며 S01 과 공유하는 발급 잠금을 쥐지 않는다
        calls.append({"profile": profile, "force": force, "reason": reason, "stale_gen": stale_gen})
        gen["n"] += 1
        return kh.TokenEntry("T", gen["n"], True)
    monkeypatch.setattr(kh, "get_token_entry", fake_entry)
    return calls


def test_build_uses_token_entry_with_reason(settings, live_env):
    from trading.auto_buy_us.limiter import CallBudget
    from trading.auto_buy_us.market import build_market_data
    md = build_market_data(settings, CallBudget(settings))
    assert live_env == [{"profile": "account1", "force": False, "reason": "auto_buy_us_tick", "stale_gen": None}]
    assert md.token_gen == 1 and md.reader.token_gen == 1


def test_force_passes_stale_gen_of_token_shadow_used(settings, live_env):
    from trading.auto_buy_us.limiter import CallBudget
    from trading.auto_buy_us.market import build_market_data
    build_market_data(settings, CallBudget(settings))                       # gen 1 사용
    build_market_data(settings, CallBudget(settings), force_token=True)
    assert live_env[1] == {"profile": "account1", "force": True, "reason": "auto_buy_us_tick", "stale_gen": 1}


def test_force_after_restart_without_known_gen_is_not_forced(settings, live_env):
    """재시작 뒤(SHADOW 가 쓴 세대를 모름) 캐시 토큰은 이 프로세스에서 발급된 것이므로 강제 재발급하지 않는다."""
    from trading.auto_buy_us.limiter import CallBudget
    from trading.auto_buy_us.market import build_market_data
    build_market_data(settings, CallBudget(settings), force_token=True)
    assert live_env == [{"profile": "account1", "force": False, "reason": "auto_buy_us_tick", "stale_gen": None}]


def test_force_reuses_token_s01_already_refreshed(settings, monkeypatch, tmp_path):
    """실제 get_token_entry: S01 이 이미 새 세대를 발급했으면 SHADOW 의 강제 재발급은 HTTP 없이 그 토큰을 쓴다."""
    import trading.auto_buy_us.market as market
    from trading.auto_buy_us.limiter import CallBudget
    from trading.kiwoom_readonly import KiwoomConfig, KiwoomReadOnlyClient
    from web import kiwoom_holdings as kh
    monkeypatch.setenv("KIWOOM_WEB_ENABLED", "true")
    monkeypatch.setenv("SCANNER_ORDER_JOURNAL_PATH", str(tmp_path / "s01.sqlite"))
    config = KiwoomConfig("k", "s", "real")
    monkeypatch.setattr(KiwoomConfig, "from_profile", classmethod(lambda cls, p: config))
    s01_client = KiwoomReadOnlyClient(config)
    issued = []
    monkeypatch.setattr(s01_client, "issue_token",
                        lambda: issued.append("s01") or {"token": f"S{len(issued)}", "expires_dt": "20991231235959"})
    kh.get_token_entry("account1", config, s01_client, reason="auto_stop_tick")             # gen 1
    monkeypatch.setattr(market, "_LAST_TOKEN_GEN", 1)                                        # SHADOW 가 gen 1 을 썼다
    kh.get_token_entry("account1", config, s01_client, force=True, stale_gen=1, reason="auto_stop_tick")  # S01 갱신 gen 2
    sent = []
    monkeypatch.setattr(KiwoomReadOnlyClient, "issue_token", lambda self: sent.append(1) or {"token": "X"})
    md = market.build_market_data(settings, CallBudget(settings), force_token=True)
    assert sent == []                               # SHADOW 는 발급하지 않았다
    assert md.reader.token == "S2" and md.token_gen == 2
