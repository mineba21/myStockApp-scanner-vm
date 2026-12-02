"""rev4 장전 프리마켓 검사(H2)와 검증 고가 (작업 2). 가짜 시계·가짜 시장·임시 운영 DB·임시 저널."""
import json
import dataclasses
import logging
from decimal import Decimal

import pytest

from tests.auto_buy_us_fakes import FakeClock, FakeKiwoomAdapter, FakeMarket, make_engine, ny_ts, orderbook
from tests.test_auto_buy_us_engine import MON, TUE, Env, at
from trading.auto_buy_us.limiter import BudgetExhausted, CallBudget
from trading.auto_buy_us.market import AuthFailed
from trading.auto_buy_us.worker import WorkerLock

D = Decimal
PRE, HIGH = "USA20101_PREOPEN", "USA20101_HIGH_SCOPE"


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    e.auto_preopen = False                 # 장전 tick 을 시험이 직접 돈다
    yield e
    e.lock.close()
    e.session.close()
    e.eng.dispose()


def _states(env, ticker):
    return sorted((o["strategy"], o["state"], o["end_reason"]) for o in env.orders(ticker=ticker, side="BUY"))


def _preopen_calls(env, ticker=None):
    return [c for c in env.market.calls if c[1] == "preopen" and (ticker is None or c[2] == ticker)]


def _preopen_rows(env, ticker):
    return env.q("SELECT * FROM abu_quotes WHERE source='PREOPEN' AND ticker=? ORDER BY id", ticker)


def _with(env, **kw):
    env.settings = dataclasses.replace(env.settings, **kw)
    env.engine = env.new_engine("A")


# ── 장전 7% 와 통과 ───────────────────────────────────────────────────
def test_preopen_chase_ends_cycle_permanently(env):
    env.plan_monday()
    env.market.set_preopen("AAA", 107)
    env.market.set_price("AAA", 100)
    env.market.set_price("BBB", 100)
    env.tick(at(TUE, 9, 26))
    aaa = env.orders(ticker="AAA", side="BUY")
    assert {(o["state"], o["end_reason"]) for o in aaa} == {("SKIPPED_OPEN", "CHASE_7PCT_PREOPEN")}
    assert {o["state"] for o in env.orders(ticker="BBB", side="BUY")} == {"PLANNED"}
    rows = _preopen_rows(env, "AAA")
    assert len(rows) == 1 and rows[0]["valid"] == 1 and D(rows[0]["price"]) == D("107")
    env.tick(at(TUE, 9, 31))
    env.tick(at(TUE, 9, 33))
    after = env.orders(ticker="AAA", side="BUY")
    assert len(after) == len(aaa)                                    # 주문 0건 (새 BUY 없음)
    assert {(o["state"], o["end_reason"]) for o in after} == {("SKIPPED_OPEN", "CHASE_7PCT_PREOPEN")}
    assert {o["state"] for o in env.orders(ticker="BBB", side="BUY")} <= {"WORKING", "FILLED"}


def test_preopen_pass_then_starts(env):
    env.plan_monday(("AAA",))
    env.market.set_preopen("AAA", 103)
    env.market.set_price("AAA", 103)
    env.tick(at(TUE, 9, 26))
    assert {o["state"] for o in env.orders(ticker="AAA", side="BUY")} == {"PLANNED"}
    assert [r["valid"] for r in _preopen_rows(env, "AAA")] == [1]
    env.tick(at(TUE, 9, 27))
    assert len(_preopen_calls(env, "AAA")) == 1                      # 응답 1건이면 끝
    env.tick(at(TUE, 9, 31))
    assert {(o["state"], o["limit_price"]) for o in env.orders(ticker="AAA", side="BUY")} == {("WORKING", "101.00")}


# ── 무효 관측: 그 종목만 보류 ─────────────────────────────────────────
_INVALID = {
    "no_token": ({"verified": frozenset()}, "PREOPEN_UNVERIFIED_CONTRACT"),
    "other_day": ({"as_of": at(MON, 9, 26)}, "not_today"),
    "after_open": ({"as_of": at(TUE, 9, 31)}, "not_preopen"),
    "before_4am": ({"as_of": at(TUE, 3, 59)}, "before_premarket"),
    "stale": ({"as_of": at(TUE, 9, 23)}, "stale"),
    "bad_symbol": ({"ticker": "AAAX"}, "symbol_mismatch"),
}


@pytest.mark.parametrize("case", list(_INVALID))
def test_preopen_invalid_blocks_only_that_ticker(env, case):
    override, reason = _INVALID[case]
    env.plan_monday()
    env.market.preopen_overrides["AAA"] = override
    env.market.set_price("AAA", 100)
    env.market.set_price("BBB", 100)
    env.tick(at(TUE, 9, 26))
    assert {(o["state"], o["end_reason"]) for o in env.orders(ticker="AAA", side="BUY")} == {
        ("BLOCKED", "PREOPEN_UNVERIFIED")}
    rows = _preopen_rows(env, "AAA")
    assert [(r["valid"], r["invalid_reason"]) for r in rows] == [(0, reason)]
    env.tick(at(TUE, 9, 27))
    assert len(_preopen_calls(env, "AAA")) == 1                      # 보낸 요청은 다시 보내지 않는다
    env.tick(at(TUE, 9, 31))
    assert {o["state"] for o in env.orders(ticker="BBB", side="BUY")} == {"WORKING"}
    assert {o["state"] for o in env.orders(ticker="AAA", side="BUY")} == {"BLOCKED"}


# ── 창 경계 (검토 중점 1) ────────────────────────────────────────────
def test_preopen_window_bounds(env):
    env.plan_monday()
    env.market.set_price("AAA", 100)
    env.market.set_price("BBB", 100)
    env.tick(at(TUE, 9, 24, 59))
    assert _preopen_calls(env) == []
    assert {o["state"] for o in env.orders(side="BUY")} == {"PLANNED"}
    env.tick(at(TUE, 9, 29, 30))                                     # 창이 끝난 뒤 첫 tick: 미응답은 보류
    assert _preopen_calls(env) == []
    assert {(o["state"], o["end_reason"]) for o in env.orders(side="BUY")} == {("BLOCKED", "PREOPEN_UNVERIFIED")}
    env.tick(at(TUE, 9, 31))
    assert {o["state"] for o in env.orders(side="BUY")} == {"BLOCKED"}


def test_preopen_window_start_inclusive_and_open_ends_window(env):
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 100)
    env.tick(at(TUE, 9, 25))                                         # 09:25:00 은 창 안
    assert len(_preopen_calls(env, "AAA")) == 1
    env.tick(at(TUE, 9, 31))
    assert {o["state"] for o in env.orders(ticker="AAA", side="BUY")} == {"WORKING"}


def test_preopen_unanswered_blocked_at_open_when_no_tick_after_window(env):
    """09:29:30~개장 사이 tick 이 없으면 개장 뒤 첫 처리에서 보류한다 (시작하지 않는다)."""
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 100)
    env.tick(at(TUE, 9, 31))
    assert _preopen_calls(env) == []
    assert {(o["state"], o["end_reason"]) for o in env.orders(ticker="AAA", side="BUY")} == {
        ("BLOCKED", "PREOPEN_UNVERIFIED")}
    assert [c for c in env.market.calls if c[1] == "quote"] == []


# ── 예산·429 재시도 ──────────────────────────────────────────────────
def test_preopen_budget_retry_within_window(env):
    env.plan_monday()
    env.market.set_price("AAA", 100)
    env.market.set_price("BBB", 100)
    tries = []

    def hook(kind, ticker):
        if kind == "preopen":
            tries.append(ticker)
            if len(tries) == 1:
                raise BudgetExhausted("usa20101: 시험 주입")

    env.market.hook = hook
    out = env.tick(at(TUE, 9, 26))
    assert out["status"] == "OK"
    assert env.q("SELECT * FROM abu_quotes WHERE source='PREOPEN'") == []   # 보내지 못함 → 기록 없음
    assert {o["state"] for o in env.orders(side="BUY")} == {"PLANNED"}
    env.tick(at(TUE, 9, 26, 30))
    assert [r["valid"] for r in _preopen_rows(env, "AAA")] == [1]
    assert [r["valid"] for r in _preopen_rows(env, "BBB")] == [1]
    env.tick(at(TUE, 9, 31))
    assert {o["state"] for o in env.orders(side="BUY")} == {"WORKING"}


def test_preopen_429_retries_after_cooldown_within_window(env):
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 100)
    env.market.preopen_rate_limited.add("AAA")
    env.tick(at(TUE, 9, 25))
    assert env.q("SELECT * FROM abu_quotes WHERE source='PREOPEN'") == []
    env.market.preopen_rate_limited.clear()
    env.tick(at(TUE, 9, 25, 30))                                     # 429 쿨다운 60초 안: 보내지 않는다
    assert len(_preopen_calls(env, "AAA")) == 1
    env.tick(at(TUE, 9, 26, 30))
    assert [r["valid"] for r in _preopen_rows(env, "AAA")] == [1]
    env.tick(at(TUE, 9, 31))
    assert {o["state"] for o in env.orders(ticker="AAA", side="BUY")} == {"WORKING"}


# ── 같은 종목을 여러 전략이 계획 (검토 중점 2) ──────────────────────────
@pytest.mark.parametrize("outcome", ["chase", "invalid", "pass"])
def test_preopen_shared_ticker(env, outcome):
    env.plan_monday(("AAA",))
    plans = env.orders(ticker="AAA", side="BUY")
    assert len({o["strategy"] for o in plans}) >= 2                  # 두 전략 이상이 같은 종목
    env.market.set_price("AAA", 100)
    if outcome == "chase":
        env.market.set_preopen("AAA", 107)
    elif outcome == "invalid":
        env.market.set_preopen("AAA", None)
    env.tick(at(TUE, 9, 26))
    env.tick(at(TUE, 9, 27))
    assert len(_preopen_calls(env, "AAA")) == 1
    want = {"chase": ("SKIPPED_OPEN", "CHASE_7PCT_PREOPEN"), "invalid": ("BLOCKED", "PREOPEN_UNVERIFIED"),
            "pass": ("PLANNED", None)}[outcome]
    assert {(o["state"], o["end_reason"]) for o in env.orders(ticker="AAA", side="BUY")} == {want}


# ── 장전 창 중간 재시작 (검토 중점 3) ─────────────────────────────────
def test_preopen_startup_cooldown_blocks(env):
    env.plan_monday()
    env.market.set_price("AAA", 100)
    env.market.set_price("BBB", 100)
    env.lock.close()                                                 # 프로세스 교체: 잠금 09:29:00 획득, 쿨다운 60초
    settings = dataclasses.replace(env.settings, startup_cooldown_sec=60)
    env.lock = WorkerLock(env.path, env.clock)
    budget = CallBudget(settings, env.clock, env.clock.sleep)
    market = FakeMarket(env.clock, budget)
    market.prices, market.exchanges = env.market.prices, env.market.exchanges
    eng = make_engine(env.store, settings, env.clock, market, budget, env.factory, lock=env.lock)
    env.tick(at(TUE, 9, 29), eng)
    assert env.lock.acquired_at == pytest.approx(at(TUE, 9, 29))
    assert market.calls == []
    env.tick(at(TUE, 9, 29, 30), eng)
    assert market.calls == []
    assert {(o["state"], o["end_reason"]) for o in env.orders(side="BUY")} == {("BLOCKED", "PREOPEN_UNVERIFIED")}
    env.tick(at(TUE, 9, 31), eng)
    assert {o["state"] for o in env.orders(side="BUY")} == {"BLOCKED"}
    assert [c for c in market.calls if c[1] in ("quote", "preopen")] == []


# ── 토큰 없는 기본 설정 (검토 중점 4) ─────────────────────────────────
def test_no_token_blocks_all_quietly(env, caplog):
    _with(env, verified_contracts=frozenset())
    env.plan_monday()
    env.market.set_price("AAA", 100)
    env.market.set_price("BBB", 100)
    statuses = [env.tick(at(TUE, 9, m, s))["status"] for m, s in ((25, 0), (26, 0), (27, 30), (29, 0), (29, 30))]
    statuses += [env.tick(at(TUE, 9, m))["status"] for m in (31, 35, 45)]
    assert set(statuses) == {"OK"}
    assert _preopen_calls(env) == []                                 # 쓸 수 없는 관측에 API 예산을 쓰지 않는다
    assert {(o["state"], o["end_reason"]) for o in env.orders(side="BUY")} == {("BLOCKED", "PREOPEN_UNVERIFIED")}
    warns = env.events("PREOPEN_UNVERIFIED_CONTRACT")
    assert [w["level"] for w in warns] == ["WARN"]
    assert env.events("TICK_ERROR") == []
    assert env.q("SELECT * FROM abu_system_events WHERE level='URGENT'") == []
    assert [sev for sev, _ in env.notes if sev != "INFO"] == ["WARN"]
    # M2: 설정 상태(WARN)는 틱마다 ERROR 로그를 남기지 않는다
    assert [r for r in caplog.records if r.levelname == "ERROR" and "preopen" in r.getMessage()] == []
    assert [r for r in caplog.records if r.levelname == "WARNING" and "preopen" in r.getMessage()]


# ── 정규장 첫 시세의 검증 고가 ─────────────────────────────────────────
def test_verified_high_blocks_start(env):
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 103)
    env.market.set_high("AAA", "107.50")
    env.tick(at(TUE, 9, 26))
    env.tick(at(TUE, 9, 31))
    assert {(o["state"], o["end_reason"]) for o in env.orders(ticker="AAA", side="BUY")} == {
        ("SKIPPED_OPEN", "CHASE_7PCT")}
    ev = env.q("SELECT e.evidence_json FROM abu_order_events e JOIN abu_orders o ON o.id=e.order_id "
               "WHERE o.ticker='AAA' AND e.to_state='SKIPPED_OPEN'")
    assert json.loads(ev[0]["evidence_json"])["high"] == "107.50"      # M3: 근거 추적 (스키마 변경 없음)


def test_unverified_high_ignored(env):
    _with(env, verified_contracts=frozenset({PRE}))
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 103)
    env.market.set_high("AAA", "107.50")
    env.tick(at(TUE, 9, 26))
    env.tick(at(TUE, 9, 31))
    assert {(o["state"], o["limit_price"]) for o in env.orders(ticker="AAA", side="BUY")} == {("WORKING", "101.00")}


def test_buy_step_without_preopen_pass_blocks(env):
    """창 마감 처리를 건너뛰어도 _buy_step 의 시작 검사가 장전 통과 기록 없이 시작하지 않는다."""
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 100)
    env.engine._preopen_check = lambda now, clk, phase: None
    env.tick(at(TUE, 9, 31))
    assert {(o["state"], o["end_reason"]) for o in env.orders(ticker="AAA", side="BUY")} == {
        ("BLOCKED", "PREOPEN_UNVERIFIED")}


# ── 설정·순수 판정·조회 어댑터 ────────────────────────────────────────
def test_settings_parse_verified_contracts(monkeypatch, caplog):
    from trading.auto_buy_us.settings import Settings
    monkeypatch.delenv("AUTO_BUY_US_RT_VERIFIED_CONTRACTS", raising=False)
    assert Settings.from_env().verified_contracts == frozenset()
    monkeypatch.setenv("AUTO_BUY_US_RT_VERIFIED_CONTRACTS", "USA20101_PREOPEN, X")
    with caplog.at_level(logging.WARNING):
        s = Settings.from_env()
    assert s.verified_contracts == frozenset({PRE})
    assert "X" in caplog.text
    monkeypatch.setenv("AUTO_BUY_US_RT_VERIFIED_CONTRACTS", " usa20101_high_scope ,USA20101_PREOPEN,")
    assert Settings.from_env().verified_contracts == frozenset({PRE, HIGH})
    assert Settings(mode="SHADOW", mode_block=None, journal_path="", kill=False).verified_contracts == frozenset()


def test_preopen_reason_order():
    from trading.auto_buy_us.decision import preopen_reason
    from trading.auto_buy_us.settings import Settings
    s = Settings(mode="SHADOW", mode_block=None, journal_path="", kill=False)
    open_ts, rx = at(TUE, 9, 30), at(TUE, 9, 26, 10)
    ok = dict(price=D("100"), as_of=at(TUE, 9, 26), received_at=rx, session_open_ts=open_ts, session_day=TUE,
              verified=frozenset({PRE}), settings=s)
    assert preopen_reason(**ok) is None
    assert preopen_reason(**{**ok, "verified": frozenset({HIGH}), "price": None}) == "PREOPEN_UNVERIFIED_CONTRACT"
    assert preopen_reason(**{**ok, "price": D("0"), "as_of": None}) == "price_invalid"
    assert preopen_reason(**{**ok, "as_of": None}) == "no_quote_time"
    assert preopen_reason(**{**ok, "as_of": at(MON, 3, 0)}) == "not_today"
    assert preopen_reason(**{**ok, "as_of": at(TUE, 3, 59)}) == "before_premarket"
    assert preopen_reason(**{**ok, "as_of": at(TUE, 4, 0), "received_at": at(TUE, 4, 1)}) is None
    assert preopen_reason(**{**ok, "as_of": open_ts}) == "not_preopen"
    assert preopen_reason(**{**ok, "as_of": rx - 121}) == "stale"
    assert preopen_reason(**{**ok, "as_of": rx - 120}) is None


TUE_0926 = ny_ts(2026, 11, 24, 9, 26)


class _Rig:
    """실제 KiwoomMarketData + _OrderbookClient + 가짜 전송 (네트워크 없음)."""

    def __init__(self, t, script, verified=frozenset({PRE, HIGH})):
        from trading.auto_buy_us.limiter import ThrottledSession
        from trading.auto_buy_us.market import KiwoomMarketData, _OrderbookClient
        from trading.auto_buy_us.settings import Settings
        from trading.auto_stop.brokers import LiveStopSellBroker
        from trading.kiwoom_readonly import KiwoomConfig

        settings = Settings(mode="SHADOW", mode_block=None, journal_path="", kill=False,
                            verified_contracts=verified)
        self.clock = FakeClock(t)
        self.budget = CallBudget(settings, clock=self.clock, sleep=self.clock.sleep)
        session = ThrottledSession(self.budget)
        self.fake = FakeKiwoomAdapter(self.clock, script).mount(session)
        config = KiwoomConfig("k", "s", "real")
        self.client = _OrderbookClient(config, session=session)
        reader = LiveStopSellBroker(config, client=self.client, token="T", allow_orders=False)
        self.market = KiwoomMarketData(reader, self.budget, settings, clock=self.clock)
        self.budget.start_tick()


@pytest.fixture(autouse=True)
def _no_orderbook_fields(monkeypatch):
    monkeypatch.delenv("KIWOOM_US_ORDERBOOK_ASK_FIELD", raising=False)
    monkeypatch.delenv("KIWOOM_US_ORDERBOOK_BID_FIELD", raising=False)


def test_orderbook_client_captures_high():
    t = ny_ts(2026, 11, 24, 10, 2)
    highs = iter(["+107.50", "0", "abc"])
    rig = _Rig(t, {"usa20101": lambda b: (200, {**orderbook("AAPL", "ND", "103.00", t), "high_pric": next(highs)})})
    q = rig.market.quote("AAPL", "ND")
    assert q.valid and q.price == D("103.00") and q.high == D("107.50")
    assert rig.client.last_orderbook[("AAPL", "ND")]["high_pric"] == "+107.50"
    assert rig.market.quote("AAPL", "ND").high is None              # 0 은 고가로 쓰지 않는다
    assert rig.market.quote("AAPL", "ND").high is None              # 해석 불가


def test_kiwoom_preopen_quote_uses_preopen_rules():
    rig = _Rig(TUE_0926 + 10, {"usa20101": (200, orderbook("AAPL", "ND", "104.00", TUE_0926))})
    q = rig.market.preopen_quote("AAPL", "ND")
    assert (q.source, q.valid, q.invalid_reason, q.price) == ("PREOPEN", True, None, D("104.00"))
    assert rig.market.quote("AAPL", "ND").valid is False             # 정규장 검증은 개장 전 시세를 거부한다
    no_token = _Rig(TUE_0926 + 10, {"usa20101": (200, orderbook("AAPL", "ND", "104.00", TUE_0926))},
                    verified=frozenset({HIGH}))
    q2 = no_token.market.preopen_quote("AAPL", "ND")
    assert (q2.valid, q2.invalid_reason) == (False, "PREOPEN_UNVERIFIED_CONTRACT")
    mismatch = _Rig(TUE_0926 + 10, {"usa20101": (200, orderbook("MSFT", "ND", "104.00", TUE_0926))})
    q3 = mismatch.market.preopen_quote("AAPL", "ND")
    assert q3.valid is False and q3.source == "PREOPEN" and q3.price is None


# ── Codex rev4 A1: 장전 시도 표지 (응답 기록 실패 → 재조회 없이 그 종목 당일 보류) ─────────────────
def _marks(env, ticker):
    return [r["source"] for r in env.q("SELECT source FROM abu_quotes WHERE source LIKE 'PREOPEN%' AND ticker=? "
                                       "ORDER BY id", ticker)]


def _fail_record(monkeypatch, source):
    """그 source 의 abu_quotes 기록을 실패시킨다 (state['on']=False 로 끈다)."""
    from trading.auto_buy_us import ledger
    real, state = ledger.record_quote, {"on": True}

    def record(db, q):
        if state["on"] and q.source == source:
            raise RuntimeError(f"주입: {source} 기록 실패")
        return real(db, q)

    monkeypatch.setattr(ledger, "record_quote", record)
    return state


def _restart(env):
    env.lock.close()
    env.lock = WorkerLock(env.path, env.clock)
    env.engine = env.new_engine("B")


@pytest.mark.parametrize("restart", [False, True])
def test_preopen_record_failure_blocks_without_requery(env, monkeypatch, restart):
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 103)
    fail = _fail_record(monkeypatch, "PREOPEN")
    env.tick(at(TUE, 9, 26))                                         # 응답은 받았지만 결과 기록 tx 실패
    assert len(_preopen_calls(env, "AAA")) == 1
    assert _marks(env, "AAA") == ["PREOPEN_SENT"]
    fail["on"] = False
    if restart:
        _restart(env)                                                # 새 WorkerLock·새 Engine: abu_quotes 로 다시 계산
    env.tick(at(TUE, 9, 27))
    assert len(_preopen_calls(env, "AAA")) == 1                      # 다시 조회하지 않는다
    assert {(o["state"], o["end_reason"]) for o in env.orders(ticker="AAA", side="BUY")} == {
        ("BLOCKED", "PREOPEN_UNVERIFIED")}
    env.tick(at(TUE, 9, 31))
    assert len(_preopen_calls(env, "AAA")) == 1
    assert {o["state"] for o in env.orders(ticker="AAA", side="BUY")} == {"BLOCKED"}


def test_preopen_sent_mark_without_result_blocks_buy_step(env, monkeypatch):
    """창 판정을 건너뛰어도 _buy_step 이 '표지만 있고 결과 없음'을 통과로 보지 않는다."""
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 103)
    fail = _fail_record(monkeypatch, "PREOPEN")
    env.tick(at(TUE, 9, 26))
    fail["on"] = False
    env.engine._preopen_check = lambda now, clk, phase: None
    env.tick(at(TUE, 9, 31))
    assert {(o["state"], o["end_reason"]) for o in env.orders(ticker="AAA", side="BUY")} == {
        ("BLOCKED", "PREOPEN_UNVERIFIED")}


def test_preopen_marker_write_failure_does_not_send(env, monkeypatch):
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 103)
    fail = _fail_record(monkeypatch, "PREOPEN_SENT")
    env.tick(at(TUE, 9, 26))
    assert _preopen_calls(env, "AAA") == []                          # 표지를 남기지 못하면 보내지 않는다
    assert _marks(env, "AAA") == []
    assert {o["state"] for o in env.orders(ticker="AAA", side="BUY")} == {"PLANNED"}
    fail["on"] = False
    env.tick(at(TUE, 9, 26, 30))                                     # 아직 시도하지 않았으므로 창 안 재시도
    assert len(_preopen_calls(env, "AAA")) == 1
    assert _marks(env, "AAA") == ["PREOPEN_SENT", "PREOPEN"]
    env.tick(at(TUE, 9, 31))
    assert {o["state"] for o in env.orders(ticker="AAA", side="BUY")} == {"WORKING"}


@pytest.mark.parametrize("why", ["budget", "429"])
def test_preopen_not_sent_marks_and_allows_retry(env, why):
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 103)
    if why == "budget":
        tries = []

        def hook(kind, ticker):
            if kind == "preopen":
                tries.append(ticker)
                if len(tries) == 1:
                    raise BudgetExhausted("usa20101: 시험 주입")
        env.market.hook = hook
    else:
        env.market.preopen_rate_limited.add("AAA")
    env.tick(at(TUE, 9, 26))
    assert _marks(env, "AAA") == ["PREOPEN_SENT", "PREOPEN_NOT_SENT"]
    assert {o["state"] for o in env.orders(ticker="AAA", side="BUY")} == {"PLANNED"}
    env.market.preopen_rate_limited.clear()
    env.tick(at(TUE, 9, 27, 30))
    assert len(_preopen_calls(env, "AAA")) == 2
    assert _marks(env, "AAA") == ["PREOPEN_SENT", "PREOPEN_NOT_SENT", "PREOPEN_SENT", "PREOPEN"]
    env.tick(at(TUE, 9, 31))
    assert {o["state"] for o in env.orders(ticker="AAA", side="BUY")} == {"WORKING"}


def test_preopen_not_sent_write_failure_blocks(env, monkeypatch):
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 103)

    def hook(kind, ticker):
        if kind == "preopen":
            raise BudgetExhausted("usa20101: 시험 주입")
    env.market.hook = hook
    fail = _fail_record(monkeypatch, "PREOPEN_NOT_SENT")
    env.tick(at(TUE, 9, 26))
    assert _marks(env, "AAA") == ["PREOPEN_SENT"]                    # 무효화 행을 남기지 못함 → 불확실
    fail["on"] = False
    env.market.hook = None
    env.tick(at(TUE, 9, 26, 30))
    assert len(_preopen_calls(env, "AAA")) == 1                      # 재조회하지 않고 보류
    assert {(o["state"], o["end_reason"]) for o in env.orders(ticker="AAA", side="BUY")} == {
        ("BLOCKED", "PREOPEN_UNVERIFIED")}


def test_preopen_outcome_rule():
    from trading.auto_buy_us.engine import preopen_outcome
    rows = lambda *s: [{"source": x, "id": i} for i, x in enumerate(s)]
    assert preopen_outcome([]) == ("UNTRIED", None)
    assert preopen_outcome(rows("PREOPEN_SENT")) == ("UNVERIFIED", None)
    assert preopen_outcome(rows("PREOPEN_SENT", "PREOPEN_NOT_SENT")) == ("UNTRIED", None)
    assert preopen_outcome(rows("PREOPEN_SENT", "PREOPEN")) == ("RESULT", {"source": "PREOPEN", "id": 1})
    assert preopen_outcome(rows("PREOPEN_SENT", "PREOPEN_NOT_SENT", "PREOPEN_SENT")) == ("UNVERIFIED", None)
    assert preopen_outcome(rows("PREOPEN_SENT", "PREOPEN_NOT_SENT", "PREOPEN_SENT", "PREOPEN"))[0] == "RESULT"
    assert preopen_outcome(rows("PREOPEN")) == ("RESULT", {"source": "PREOPEN", "id": 0})   # 표지 이전 기록


# ── Codex rev4 A2: 장전 응답 수신 기한 ────────────────────────────────────────
def test_preopen_late_response_blocks(env):
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 103)
    env.market.hook = lambda kind, ticker: env.clock.advance(6) if kind == "preopen" else None
    env.tick(at(TUE, 9, 29, 25))                                     # 09:29:25 요청, 09:29:31 수신 (as_of 09:29)
    rows = _preopen_rows(env, "AAA")
    assert [(r["valid"], r["invalid_reason"]) for r in rows] == [(0, "late_response")]
    assert rows[0]["received_at"] == pytest.approx(at(TUE, 9, 29, 31))
    assert {(o["state"], o["end_reason"]) for o in env.orders(ticker="AAA", side="BUY")} == {
        ("BLOCKED", "PREOPEN_UNVERIFIED")}
    env.market.hook = None
    env.tick(at(TUE, 9, 31))
    assert {o["state"] for o in env.orders(ticker="AAA", side="BUY")} == {"BLOCKED"}


def test_preopen_late_stored_row_not_used_after_window(env):
    """창이 끝난 뒤의 판정도 수신 시각 기한을 다시 적용한다 (저장된 유효 행이라도 늦게 받았으면 쓰지 않는다)."""
    from trading.auto_buy_us import ledger
    from trading.auto_buy_us.market import QuoteEvidence
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 103)
    late = at(TUE, 9, 29, 40)                                        # 창 안 tick 없음 (조회 0)
    with env.store.tx() as db:
        db.execute("INSERT INTO abu_quotes(ticker,exchange,requested_at,received_at,as_of,price,source,valid) "
                   "VALUES('AAA','NAS',?,?,?,'103','PREOPEN',1)", (late - 1, late, at(TUE, 9, 29)))
    env.tick(at(TUE, 9, 29, 45))
    assert {(o["state"], o["end_reason"]) for o in env.orders(ticker="AAA", side="BUY")} == {
        ("BLOCKED", "PREOPEN_UNVERIFIED")}


def test_preopen_reason_late_response():
    from trading.auto_buy_us.decision import preopen_reason
    from trading.auto_buy_us.settings import Settings
    s = Settings(mode="SHADOW", mode_block=None, journal_path="", kill=False)
    ok = dict(price=D("100"), as_of=at(TUE, 9, 29), received_at=at(TUE, 9, 29, 29), session_open_ts=at(TUE, 9, 30),
              session_day=TUE, verified=frozenset({PRE}), settings=s)
    assert preopen_reason(**ok) is None
    assert preopen_reason(**{**ok, "received_at": at(TUE, 9, 29, 30)}) == "late_response"
    assert preopen_reason(**{**ok, "received_at": at(TUE, 9, 29, 30), "session_open_ts": at(TUE, 9, 29)}) == \
        "late_response"


# ── Codex rev4 A3: 신규 매수 직전 현재 검증 토큰 ───────────────────────────────
def test_preopen_token_removed_before_start_blocks(env):
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 103)
    env.tick(at(TUE, 9, 26))
    assert [r["valid"] for r in _preopen_rows(env, "AAA")] == [1]
    _with(env, verified_contracts=frozenset({HIGH}))                 # 장전 통과 뒤 토큰 제거
    env.tick(at(TUE, 9, 31))
    assert {(o["state"], o["end_reason"]) for o in env.orders(ticker="AAA", side="BUY")} == {
        ("BLOCKED", "PREOPEN_UNVERIFIED")}
    assert env.q("SELECT * FROM abu_orders WHERE side='BUY' AND state IN ('WORKING','FILLED')") == []


def test_high_check_uses_current_settings(env):
    _with(env, verified_contracts=frozenset({PRE}))
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 103)
    env.market.set_high("AAA", "107.50")
    env.tick(at(TUE, 9, 26))
    _with(env, verified_contracts=frozenset({PRE, HIGH}))            # 시작 tick 의 설정에 고가 토큰이 있다
    env.tick(at(TUE, 9, 31))
    assert {(o["state"], o["end_reason"]) for o in env.orders(ticker="AAA", side="BUY")} == {
        ("SKIPPED_OPEN", "CHASE_7PCT")}


# ── Task A 검토 이월: 표지 뒤 예외·타임아웃은 다시 조회하지 않고 그 종목만 보류 ───────────────────
@pytest.mark.parametrize("exc", [AuthFailed("시험: 인증 실패"), RuntimeError("시험: 예상 밖 오류")],
                         ids=["auth_failed", "unexpected"])
def test_preopen_exception_after_marker_blocks_without_requery(env, exc):
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 103)
    state = {"raise": True}

    def hook(kind, ticker):
        if kind == "preopen" and state["raise"]:
            raise exc
    env.market.hook = hook
    env.tick(at(TUE, 9, 26))
    assert len(_preopen_calls(env, "AAA")) == 1
    assert _marks(env, "AAA") == ["PREOPEN_SENT"]                    # 보낸 뒤 예외: 결과도 무효화도 없다
    state["raise"] = False
    env.tick(at(TUE, 9, 27))
    assert len(_preopen_calls(env, "AAA")) == 1                      # 다시 조회하지 않는다
    assert {(o["state"], o["end_reason"]) for o in env.orders(ticker="AAA", side="BUY")} == {
        ("BLOCKED", "PREOPEN_UNVERIFIED")}


def test_preopen_request_timeout_is_invalid_result_not_unsent(env, monkeypatch):
    """요청을 보낸 뒤 requests.Timeout: 무효 PREOPEN 결과로 기록되고 그 종목은 보류된다 (NOT_SENT 아님)."""
    env.plan_monday(("AAA",))
    rig = _Rig(at(TUE, 9, 26), {"usa20101": "TIMEOUT"})
    env.market.preopen_quote = lambda ticker, exchange: rig.market.preopen_quote(ticker, "ND")   # 실제 어댑터의 Timeout 처리
    env.tick(at(TUE, 9, 26))
    assert rig.fake.calls
    assert _marks(env, "AAA") == ["PREOPEN_SENT", "PREOPEN"]
    assert [r["valid"] for r in _preopen_rows(env, "AAA")] == [0]
    assert "PREOPEN_NOT_SENT" not in _marks(env, "AAA")
    assert {(o["state"], o["end_reason"]) for o in env.orders(ticker="AAA", side="BUY")} == {
        ("BLOCKED", "PREOPEN_UNVERIFIED")}
