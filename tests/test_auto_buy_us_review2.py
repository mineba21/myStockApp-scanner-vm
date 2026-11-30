"""Codex 독립 리뷰(157ffad) 재현 테스트: P1 4건·P2 3그룹. 가짜 시계·가짜 시장·임시 저널만 쓴다.

각 테스트는 수정 전 157ffad 에서 실패(결함 재현)하고 수정 후 통과해야 한다. 새 API 가 없어서 나는 오류는
결함 재현으로 세지 않는다 (그런 테스트는 기존 공개 동작만으로 결함을 관찰하도록 작성했다).
"""
from __future__ import annotations

import pytest

from tests.test_auto_buy_us_engine import MON, TUE, Env, at
from trading.auto_buy_us.store import LeaseLost, Store


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    yield e
    e.session.close()
    e.eng.dispose()


# ── P1-1: lease 상실 후 원장 쓰기 ─────────────────────────────────────

def _take_over_after_next_renew(env, owner="B"):
    """A 의 다음 lease 갱신이 성공한 직후 lease 가 만료되고 B 가 인수한다 (갱신과 쓰기 사이의 틈)."""
    real = env.store.renew_lease
    state = {"armed": True}

    def renew(*a, **k):
        out = real(*a, **k)
        if state["armed"]:
            state["armed"] = False
            env.clock.advance(env.settings.lease_sec + 1)
            assert env.store.acquire_lease(owner, env.clock(), env.settings.lease_sec)
        return out
    env.store.renew_lease = renew
    return state


def test_p1_lease_takeover_between_renew_and_write_commits_nothing(env):
    env.plan_monday()
    env.market.set_price("AAA", 100)
    env.market.set_price("BBB", 100)
    armed = {"on": False}

    def hook(kind, ticker):
        if kind == "quote" and not armed["on"]:
            armed["on"] = True
            _take_over_after_next_renew(env)      # 시세 조회 직후 갱신 성공 → 만료 → B 인수
    env.market.hook = hook
    out = env.tick(at(TUE, 9, 31))
    assert out["status"] == "LEASE_LOST"
    assert env.q("SELECT * FROM abu_quotes") == []
    assert all(o["state"] == "PLANNED" for o in env.orders())
    with env.store.read() as db:
        assert Store.get_runtime(db, "lease")["owner"] == "B"     # A 가 B 의 lease 를 해제하지 않았다


def test_p1_fenced_tx_rejects_after_takeover_and_rolls_back(env):
    tok = env.store.acquire_lease("A", env.clock(), 90)
    env.store.set_fence("A", tok, env.clock)
    env.clock.advance(91)
    assert env.store.acquire_lease("B", env.clock(), 90)
    with pytest.raises(LeaseLost):
        with env.store.tx() as db:
            Store.set_runtime(db, "probe", 1)
    with env.store.read() as db:
        assert Store.get_runtime(db, "probe") is None


def test_p1_fenced_tx_rejects_when_lease_expires_during_tx(env):
    tok = env.store.acquire_lease("A", env.clock(), 90)
    env.store.set_fence("A", tok, env.clock)
    with pytest.raises(LeaseLost):
        with env.store.tx() as db:
            Store.set_runtime(db, "probe", 1)
            env.clock.advance(91)                # 커밋 직전 만료
    with env.store.read() as db:
        assert Store.get_runtime(db, "probe") is None


def test_p1_same_owner_name_old_incarnation_is_fenced(env):
    """같은 owner 문자열(같은 프로세스 이름)이라도 다시 획득하면 이전 fencing token 은 무효다."""
    old = env.store.acquire_lease("A", env.clock(), 90)
    new = env.store.acquire_lease("A", env.clock(), 90)
    assert new != old
    stale = Store(env.path)
    stale.set_fence("A", old, env.clock)
    with pytest.raises(LeaseLost):
        with stale.tx() as db:
            Store.set_runtime(db, "probe", 1)
    stale.release_lease("A", token=old)          # 이전 작업자는 새 lease 를 해제하지 못한다
    with env.store.read() as db:
        assert Store.get_runtime(db, "lease")["token"] == new


def test_p1_fencing_token_monotonic_across_release(env):
    t1 = env.store.acquire_lease("A", env.clock(), 90)
    env.store.release_lease("A", token=t1)
    t2 = env.store.acquire_lease("B", env.clock(), 90)
    assert t2 > t1


def test_p1_read_connection_is_query_only(env):
    import sqlite3
    with pytest.raises(sqlite3.OperationalError):
        with env.store.read() as db:
            Store.set_runtime(db, "probe", 1)


def test_p1_notify_stops_when_lease_lost_and_keeps_event_pending(env):
    with env.store.tx() as db:
        Store.event(db, "WARN", "E1", env.clock())
        Store.event(db, "WARN", "E2", env.clock())
    sent = []

    def notifier(sev, text):
        sent.append(text)
        env.clock.advance(env.settings.lease_sec + 1)
        env.store.acquire_lease("B", env.clock(), env.settings.lease_sec)
        return True
    eng = env.new_engine("A")
    eng.notifier = notifier
    env.tick(at(MON, 17), eng)
    assert len(sent) == 1                        # 두 번째 이벤트는 lease 를 잃었으므로 보내지 않는다
    rows = env.q("SELECT kind, notified FROM abu_system_events WHERE kind IN ('E1','E2') ORDER BY id")
    assert [r["notified"] for r in rows] == [0, 0]   # 표시도 못 했다 (다음 작업자가 '중복 가능'으로 다시 보냄)


def test_p1_notify_inflight_resend_is_marked_possible_duplicate(env):
    with env.store.tx() as db:
        Store.event(db, "WARN", "E1", env.clock())
        Store.set_runtime(db, "notify_inflight", {"1": env.clock()})   # 이전 작업자가 보내다 중단
    texts = []
    eng = env.new_engine("A")
    eng.notifier = lambda sev, text: texts.append(text) or True
    env.tick(at(MON, 17), eng)
    assert any("#1" in t and "중복 가능" in t for t in texts)
    with env.store.read() as db:
        assert (Store.get_runtime(db, "notify_inflight") or {}) == {}


def test_p1_fencing_under_concurrent_workers(env):
    """실제 시계·여러 스레드·짧은 lease: 커밋된 쓰기의 token 순서가 절대 뒤로 가지 않는다 (이전 작업자 쓰기 없음)."""
    import random
    import threading
    import time as _t

    path = env.path
    stop = _t.monotonic() + 2.0
    errors = []

    def worker(name):
        store = Store(path, clock=_t.time)
        rnd = random.Random(name)
        while _t.monotonic() < stop:
            tok = store.acquire_lease(name, _t.time(), 0.05)
            if not tok:
                _t.sleep(rnd.uniform(0, 0.01))
                continue
            store.set_fence(name, tok, _t.time)
            try:
                for _ in range(3):
                    _t.sleep(rnd.uniform(0, 0.04))          # 일부는 lease 만료 뒤에 쓰기를 시도한다
                    with store.tx() as db:
                        hist = Store.get_runtime(db, "fence_hist") or []
                        hist.append(tok)
                        Store.set_runtime(db, "fence_hist", hist[-2000:])
            except LeaseLost:
                pass
            except Exception as exc:                        # pragma: no cover - 진단용
                errors.append(repr(exc))
            finally:
                store.clear_fence()

    threads = [threading.Thread(target=worker, args=(f"W{i}",)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    with env.store.read() as db:
        hist = Store.get_runtime(db, "fence_hist") or []
    assert len(hist) > 10
    assert hist == sorted(hist)


# ── P1-2: 마감 이월 실패 후 전날 매도 체결 ────────────────────────────

from decimal import Decimal as D  # noqa: E402

from tests.test_auto_buy_us_engine import FRI, WED  # noqa: E402


def _working_original_sell(env, day=TUE):
    """day 15:50 에 손절 발동 → ORIGINAL 매도 WORKING (지정가 90.54), 마감까지 미체결."""
    env.plan_monday(("AAA",))
    prices = {"v": D(100)}
    env.market.set_price("AAA", lambda t: prices["v"])
    for m in (31, 34):
        env.tick(at(day, 9, m))
    prices["v"] = D(91)
    env.tick(at(day, 15, 50))
    prices["v"] = D(85)
    sells = env.orders(side="SELL", strategy="B00")
    assert [(s["kind"], s["state"], s["limit_price"]) for s in sells] == [("ORIGINAL", "WORKING", "90.54")]
    return prices


def test_p1_carry_over_failure_does_not_mark_closed_or_fill_prior_day_sell(env, monkeypatch):
    from trading.auto_buy_us import ledger
    prices = _working_original_sell(env)

    def boom(*a, **k):
        raise RuntimeError("carry-over 실패 주입")
    monkeypatch.setattr(ledger, "carry_over", boom)
    env.tick(at(TUE, 16, 1))
    with env.store.read() as db:
        assert Store.get_runtime(db, "closed_day") != "2026-11-24"     # 마감 완료로 기록하지 않는다
    prices["v"] = D(95)                                                     # 전날 지정가 90.54 이상
    env.tick(at(WED, 9, 31))
    sells = env.orders(side="SELL", strategy="B00")
    assert all(s["state"] != "FILLED" for s in sells)
    assert env.q("SELECT * FROM abu_fills WHERE order_id IN (SELECT id FROM abu_orders WHERE side='SELL')") == []
    assert env.q("SELECT state FROM abu_positions WHERE strategy='B00'")[0]["state"] == "EXITING"


def test_p1_close_retry_recovers_without_duplicates(env, monkeypatch):
    from trading.auto_buy_us import ledger
    prices = _working_original_sell(env)
    real = ledger.carry_over
    monkeypatch.setattr(ledger, "carry_over", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    env.tick(at(TUE, 16, 1))
    monkeypatch.setattr(ledger, "carry_over", real)                         # 원인 해소 후 재실행
    prices["v"] = D(91)
    env.tick(at(WED, 9, 31))
    env.tick(at(WED, 9, 32))
    sells = env.orders(side="SELL", strategy="B00")
    assert [(s["kind"], s["state"]) for s in sells] == [("ORIGINAL", "CANCELLED"), ("CARRY_OVER", "WORKING")] \
        or [(s["kind"], s["state"]) for s in sells] == [("ORIGINAL", "CANCELLED"), ("CARRY_OVER", "FILLED")]
    pos = env.q("SELECT carry_over_count FROM abu_positions WHERE strategy='B00'")[0]
    assert pos["carry_over_count"] == 1                                     # 이월은 한 번만
    with env.store.read() as db:
        assert Store.get_runtime(db, "closed_day") == "2026-11-24"


def test_p1_prior_day_sell_never_fills_even_if_close_skipped(env, monkeypatch):
    """마감 처리가 아예 돌지 않은 경우(방어선): 체결 직전 매도 주문의 거래일을 현재 거래일과 대조한다."""
    from trading.auto_buy_us.engine import Engine
    prices = _working_original_sell(env)
    monkeypatch.setattr(Engine, "_close_session", lambda self, sess, now: True)
    prices["v"] = D(95)
    env.tick(at(WED, 9, 31))
    assert all(s["state"] != "FILLED" for s in env.orders(side="SELL"))


def test_p1_multi_day_downtime_over_holiday_carries_once_and_never_fills_original(env):
    prices = _working_original_sell(env)          # TUE ORIGINAL WORKING, 엔진은 WED·THU(휴장) 동안 멈춤
    prices["v"] = D(95)
    env.tick(at(FRI, 9, 31))                      # FRI(조기폐장일) 첫 tick: 직전 마감 세션은 WED
    sells = env.orders(side="SELL", strategy="B00")
    assert sells[0]["kind"] == "ORIGINAL" and sells[0]["state"] == "CANCELLED"
    assert all(not (s["kind"] == "ORIGINAL" and s["state"] == "FILLED") for s in sells)
    assert env.q("SELECT carry_over_count FROM abu_positions WHERE strategy='B00'")[0]["carry_over_count"] == 1


def test_p1_close_failure_holds_tick_and_records_urgent(env, monkeypatch):
    from trading.auto_buy_us import ledger
    _working_original_sell(env)
    monkeypatch.setattr(ledger, "carry_over", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    env.tick(at(TUE, 16, 1))
    n = len(env.market.calls)
    out = env.tick(at(WED, 9, 31))
    assert out["status"] == "CLOSE_HOLD"
    assert len(env.market.calls) == n                         # 시세 조회 없음
    ev = env.events("CLOSE_FAILED")
    assert ev and ev[0]["level"] == "URGENT"
    with env.store.read() as db:
        assert Store.get_runtime(db, "close_failed")["session_day"] == "2026-11-24"


def test_p1_early_close_friday_sell_carries_over_weekend(env):
    from tests.test_auto_buy_us_engine import MON as _MON  # noqa: F401
    from datetime import date
    nxt_mon = date(2026, 11, 30)
    env.scan(WED, ["AAA"])
    env.market.exchanges["AAA"] = "NAS"
    env.tick(at(WED, 17))                                    # WED 신호 → FRI(조기폐장 13:00) 계획
    prices = {"v": D(100)}
    env.market.set_price("AAA", lambda t: prices["v"])
    for m in (31, 34):
        env.tick(at(FRI, 9, m))
    prices["v"] = D(91)
    env.tick(at(FRI, 12, 40))
    prices["v"] = D(85)
    sells = env.orders(side="SELL", strategy="B00")
    assert [(s["kind"], s["state"]) for s in sells] == [("ORIGINAL", "WORKING")]
    prices["v"] = D(95)
    env.tick(at(nxt_mon, 9, 31))                             # 주말 뒤 첫 tick: FRI 마감 이월 → 새 CARRY_OVER
    sells = env.orders(side="SELL", strategy="B00")
    assert sells[0]["state"] == "CANCELLED"
    assert all(not (s["kind"] == "ORIGINAL" and s["state"] == "FILLED") for s in sells)


# ── P1-3: 개장 30분 기한을 주문 생성 시점에 다시 검사 ─────────────────

def test_p1_quote_returning_after_open_deadline_does_not_start_buy(env):
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 100)

    def slow(kind, ticker):
        if kind == "quote":
            env.clock.advance(2)                      # 09:59:59 에 보낸 조회가 10:00:01 에 돌아온다
    env.market.hook = slow
    env.tick(at(TUE, 9, 59, 59))
    buys = env.orders(side="BUY", ticker="AAA")
    assert all(o["state"] != "WORKING" for o in buys)
    assert {(o["state"], o["end_reason"]) for o in buys} == {("NOT_STARTED", "NO_VALID_QUOTE_30M")}


def test_p1_quote_returning_before_deadline_still_starts(env):
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 100)
    env.tick(at(TUE, 9, 59, 50))
    assert {o["state"] for o in env.orders(side="BUY", ticker="AAA")} == {"WORKING"}


def test_p1_started_order_may_fill_after_open_deadline(env):
    """이미 정상 개시된 WORKING 매수는 기한 뒤에도 만료 시각까지 체결될 수 있다 (개시 기한 ≠ 체결 허용 기간)."""
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 100)
    env.tick(at(TUE, 9, 59, 50))
    env.tick(at(TUE, 10, 5))
    assert {o["state"] for o in env.orders(side="BUY", ticker="AAA")} == {"FILLED"}


@pytest.mark.parametrize("signal_day,trade_day", [
    ((2026, 11, 25), (2026, 11, 27)),     # 추수감사절 다음 날 조기폐장일
    ((2026, 3, 6), (2026, 3, 9)),         # DST 시작 다음 거래일 (뉴욕 09:30 = UTC 13:30)
])
def test_p1_open_deadline_on_early_close_and_dst_days(env, signal_day, trade_day):
    from datetime import date
    sd, td = date(*signal_day), date(*trade_day)
    env.scan(sd, ["AAA"])
    env.market.exchanges["AAA"] = "NAS"
    env.tick(at(sd, 17))
    env.market.set_price("AAA", 100)
    env.market.hook = lambda kind, ticker: env.clock.advance(2) if kind == "quote" else None
    env.tick(at(td, 9, 59, 59))
    buys = env.orders(side="BUY", ticker="AAA")
    assert buys and {o["state"] for o in buys} == {"NOT_STARTED"}


# ── P1-4: SHADOW 자체 호출 제한을 실제 전송 단위로 ─────────────────────

from tests.auto_buy_us_fakes import FakeClock, FakeKiwoomAdapter, kst_ts, orderbook  # noqa: E402


def _settings():
    from trading.auto_buy_us.settings import Settings
    return Settings(mode="SHADOW", mode_block=None, journal_path="", kill=False)


def _journal_budget(env, clock, owner="A"):
    """저널 영속 상태를 붙인 CallBudget (엔진 tick 과 같은 방식: lease 를 쥔 Store)."""
    from trading.auto_buy_us.limiter import CallBudget, JournalBudgetState
    store = Store(env.path, clock=clock)
    tok = store.acquire_lease(owner, clock(), 3600)
    store.set_fence(owner, tok, clock)
    budget = CallBudget(_settings(), clock=clock, sleep=clock.sleep, require_state=True)
    budget.attach_state(JournalBudgetState(store, clock))
    budget.start_tick()
    return budget, store


def test_p1_peak_boundary_rechecked_after_spacing_wait():
    """08:59:59 호출 뒤 간격 대기(1초)를 마치면 09:00:00 이다 → 보내지 않는다."""
    from trading.auto_buy_us.limiter import BudgetExhausted, CallBudget
    clock = FakeClock(kst_ts(2026, 11, 24, 8, 59, 59))
    budget = CallBudget(_settings(), clock=clock, sleep=clock.sleep)
    budget.start_tick()
    budget.acquire("usa20101")
    clock.advance(0.5)                                  # 08:59:59.5 → 0.5초 대기 후 09:00:00.0
    with pytest.raises(BudgetExhausted):
        budget.acquire("usa20101")
    assert budget.calls_this_tick == 1


def test_p1_429_cooldown_survives_new_budget_and_process(env):
    from trading.auto_buy_us.limiter import BudgetExhausted, RateLimited
    clock = FakeClock(at(TUE, 10, 2))
    b1, s1 = _journal_budget(env, clock, "A")
    b1.acquire("usa20101")
    with pytest.raises(RateLimited):
        b1.on_response("usa20101", 429)
    s1.release_lease("A")
    clock.advance(5)
    b2, _ = _journal_budget(env, clock, "B")            # 새 프로세스: 새 CallBudget·새 lease
    with pytest.raises(BudgetExhausted):
        b2.acquire("ust21110")
    clock.advance(60)
    b2.acquire("ust21110")                              # 쿨다운 뒤 허용


def test_p1_spacing_holds_across_workers(env):
    clock = FakeClock(at(TUE, 10, 2))
    b1, s1 = _journal_budget(env, clock, "A")
    b1.acquire("usa20101")
    s1.release_lease("A")
    clock.advance(0.2)
    b2, _ = _journal_budget(env, clock, "B")
    b2.acquire("usa20101")
    assert clock.slept and abs(sum(clock.slept) - 0.8) < 1e-6   # 다른 작업자의 직전 전송 기준 1초 간격


def test_p1_unreadable_persistent_state_holds_sending(env):
    from trading.auto_buy_us.limiter import BudgetExhausted, CallBudget, JournalBudgetState
    clock = FakeClock(at(TUE, 10, 2))
    budget = CallBudget(_settings(), clock=clock, sleep=clock.sleep, require_state=True)
    budget.start_tick()
    with pytest.raises(BudgetExhausted):                # 상태가 붙지 않았다
        budget.acquire("usa20101")
    budget.attach_state(JournalBudgetState(Store(env.path + ".missing", clock=clock), clock))
    with pytest.raises(BudgetExhausted):                # 저널을 읽을 수 없다
        budget.acquire("usa20101")
    assert ("usa20101", "sent") not in budget.drain_stats()


class _RedirectAdapter(FakeKiwoomAdapter):
    """첫 응답이 302 (Location: 같은 호스트)."""

    def send(self, request, **kwargs):
        resp = super().send(request, **kwargs)
        if len(self.calls) == 1:
            resp.status_code = 302
            resp.headers["Location"] = "https://api.kiwoom.com/api/dostk/elsewhere"
        return resp


def test_p1_redirect_is_not_followed_and_counted_once():
    from trading.auto_buy_us.limiter import CallBudget, ThrottledSession
    clock = FakeClock(kst_ts(2026, 11, 24, 11, 0))
    budget = CallBudget(_settings(), clock=clock, sleep=clock.sleep)
    budget.start_tick()
    session = ThrottledSession(budget)
    fake = _RedirectAdapter(clock, {"usa20101": (200, orderbook("AAPL", "ND", "1", clock()))}).mount(session)
    import requests
    with pytest.raises(requests.HTTPError):             # 리다이렉트 응답은 따라가지도, 정상 데이터로 쓰지도 않는다
        session.post("https://api.kiwoom.com/api/dostk/x", headers={"api-id": "usa20101"}, json={})
    assert fake.count() == 1                            # 리다이렉트 후속 전송 없음
    stats = budget.drain_stats()
    assert stats[("usa20101", "sent")] == 1 and stats[("usa20101", "err")] == 1 and budget.calls_this_tick == 1


def test_p1_skipped_call_is_not_recorded_as_sent():
    from trading.auto_buy_us.limiter import BudgetExhausted, CallBudget, ThrottledSession
    clock = FakeClock(kst_ts(2026, 11, 24, 9, 30))
    budget = CallBudget(_settings(), clock=clock, sleep=clock.sleep)
    session = ThrottledSession(budget)
    FakeKiwoomAdapter(clock, {}).mount(session)
    with pytest.raises(BudgetExhausted):
        session.post("https://api.kiwoom.com/x", headers={"api-id": "usa20101"}, json={})
    assert budget.drain_stats() == {("usa20101", "budget_skip"): 1}


def test_p1_session_has_no_hidden_retries():
    from trading.auto_buy_us.limiter import CallBudget, ThrottledSession
    session = ThrottledSession(CallBudget(_settings()))
    for prefix in ("https://", "http://"):
        retries = session.get_adapter(prefix + "api.kiwoom.com").max_retries
        assert retries.total == 0 and not retries.redirect


def test_p1_engine_persists_cooldown_after_429(env):
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 100)
    env.market.rate_limited.add("AAA")
    env.tick(at(TUE, 9, 31))
    with env.store.read() as db:
        assert (Store.get_runtime(db, "api_budget") or {}).get("cooldown_until", 0) > at(TUE, 9, 31)


# ── P2-5: 급변 시세 재확인 실패 → NEEDS_REVIEW ───────────────────────

from tests.test_auto_buy_us_engine import _open_position  # noqa: E402


def _review_rows(env):
    return env.q("SELECT state FROM abu_positions WHERE ticker='AAA' ORDER BY id")


def test_p2_jump_reconfirm_invalid_goes_to_needs_review(env):
    _open_position(env)
    seq = iter([D(60), None])                     # 100 → 60 급변, 재조회는 무효 시세
    env.market.set_price("AAA", lambda t: next(seq))
    env.tick(at(TUE, 10, 0))
    assert {r["state"] for r in _review_rows(env)} == {"NEEDS_REVIEW"}
    assert env.orders(side="SELL") == [] and env.q("SELECT * FROM abu_fills WHERE order_id IN "
                                                    "(SELECT id FROM abu_orders WHERE side='SELL')") == []
    ev = env.events("POSITION_NEEDS_REVIEW")
    assert ev and "JUMP_RECONFIRM_INVALID" in ev[0]["details_json"] and "first_price" in ev[0]["details_json"]


def test_p2_jump_reconfirm_rate_limited_goes_to_needs_review(env):
    _open_position(env)
    env.market.set_price("AAA", 60)
    calls = {"n": 0}

    def hook(kind, ticker):
        if kind == "quote":
            calls["n"] += 1
            if calls["n"] == 2:                      # 두 번째(재확인) 조회가 429
                from trading.auto_buy_us.limiter import RateLimited
                raise RateLimited("usa20101: HTTP 429")
    env.market.hook = hook
    env.tick(at(TUE, 10, 0))
    assert {r["state"] for r in _review_rows(env)} == {"NEEDS_REVIEW"}
    ev = env.events("POSITION_NEEDS_REVIEW")
    assert ev and "JUMP_RECONFIRM_FAILED" in ev[0]["details_json"]


def test_p2_jump_reconfirm_success_still_triggers_stop(env):
    _open_position(env)
    seq = iter([D(60), D(60)])
    env.market.set_price("AAA", lambda t: next(seq))
    env.tick(at(TUE, 10, 0))
    assert {r["state"] for r in _review_rows(env)} == {"EXITING"}
    assert env.events("POSITION_NEEDS_REVIEW") == []


# ── P2-6: 인증 실패 감지·복구 ─────────────────────────────────────────

NY_1002 = at(TUE, 10, 2)


def _mrig(script, t=NY_1002):
    from trading.auto_buy_us.limiter import CallBudget, ThrottledSession
    from trading.auto_buy_us.market import KiwoomMarketData
    from trading.auto_stop.brokers import LiveStopSellBroker
    from trading.kiwoom_readonly import KiwoomConfig, KiwoomReadOnlyClient
    clock = FakeClock(t)
    budget = CallBudget(_settings(), clock=clock, sleep=clock.sleep)
    session = ThrottledSession(budget)
    fake = FakeKiwoomAdapter(clock, script).mount(session)
    config = KiwoomConfig("k", "s", "real")
    reader = LiveStopSellBroker(config, client=KiwoomReadOnlyClient(config, session=session), token="T",
                                allow_orders=False)
    budget.start_tick()
    return KiwoomMarketData(reader, budget, _settings(), clock=clock), fake


AUTH_8005 = {"return_code": 8005, "return_msg": "Token이 유효하지 않습니다"}


def test_p2_quote_http_401_is_detected_as_auth_failure():
    market, _ = _mrig({"usa20101": (401, {"return_code": -1, "return_msg": "unauthorized"})})
    try:
        market.quote("AAPL", "ND")
    except Exception:
        pass
    assert market.token_invalid is True


def test_p2_exchange_probe_8005_is_detected_as_auth_failure():
    market, _ = _mrig({"usa20101": (200, AUTH_8005)})
    try:
        market.resolve_exchange("AAPL")
    except Exception:
        pass
    assert market.token_invalid is True


def test_p2_non_auth_errors_are_not_auth_failures():
    """최신 main 분류 계약: 8005·HTTP 401 만 토큰 무효. 1903(조회 없음)·403·500 은 인증 오류가 아니다."""
    from tests.auto_buy_us_fakes import NOT_FOUND
    for script in ({"usa20101": (200, NOT_FOUND)}, {"usa20101": (403, {"return_code": -1})},
                   {"usa20101": (500, {"return_code": -1})}):
        market, _ = _mrig(script)
        ev = market.quote("AAPL", "ND")
        assert ev.valid is False and market.token_invalid is False


def test_p2_exchange_probe_still_resolves_single_exchange():
    from tests.auto_buy_us_fakes import NOT_FOUND

    def answer(body):
        if body.get("stex_tp") == "NY":
            return 200, orderbook(body["stk_cd"], "NY", "10", NY_1002)
        return 200, NOT_FOUND
    market, fake = _mrig({"usa20101": answer})
    assert market.resolve_exchange("IBM") == "NY" and fake.count("usa20101") == 3
    assert market.token_invalid is False


def _auth_error(status=401):
    from trading.kiwoom_readonly import KiwoomError
    err = KiwoomError(f"OAuth 토큰 발급 HTTP 오류: {status}")
    err.kind, err.http_status, err.token_issue = "http", status, True
    return err


def test_p2_market_build_oauth_401_is_not_reported_as_normal_tick(env):
    env.plan_monday(("AAA",))
    calls = []

    def factory(budget, force):
        calls.append(force)
        raise _auth_error(401)
    eng = env.new_engine("A")
    eng.market_factory = factory
    out = env.tick(at(TUE, 9, 31), eng)
    assert out["status"] != "OK"
    with env.store.read() as db:
        assert (Store.get_runtime(db, "consecutive_errors") or 0) >= 1
    assert env.events("AUTH_FAILED")


def test_p2_auth_failure_bounded_retry_and_recovery(env):
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 100)
    state = {"fail": True}
    calls = []

    def factory(budget, force):
        calls.append(force)
        if state["fail"]:
            raise _auth_error(401)
        return env.market
    eng = env.new_engine("A")
    eng.market_factory = factory
    assert env.tick(at(TUE, 9, 31), eng)["status"] == "AUTH_ERROR"
    env.tick(at(TUE, 9, 31, 30), eng)                  # 재발급 쉬는 시간(60초) 안: 시장 어댑터를 만들지 않는다
    assert len(calls) == 1
    state["fail"] = False
    out = env.tick(at(TUE, 9, 32, 31), eng)
    assert len(calls) == 2 and out["status"] == "OK"
    with env.store.read() as db:
        assert not (Store.get_runtime(db, "auth_state") or {}).get("open")
    assert env.events("AUTH_RECOVERED")


def test_p2_quote_auth_failure_stops_tick_and_forces_refresh_next(env):
    env.plan_monday(("AAA", "BBB"))
    env.market.set_price("AAA", 100)
    env.market.set_price("BBB", 100)
    forced = []
    eng = env.new_engine("A")

    def factory(budget, force):
        forced.append(force)
        return env.market
    eng.market_factory = factory

    def hook(kind, ticker):
        from trading.auto_buy_us.market import AuthFailed
        if kind == "quote" and len(forced) == 1:
            env.market.token_invalid = True
            raise AuthFailed("usa20101 HTTP 401")
    env.market.hook = hook
    out = env.tick(at(TUE, 9, 31), eng)
    assert out["status"] == "AUTH_ERROR"
    assert len([c for c in env.market.calls if c[1] == "quote"]) == 1      # 무효 토큰으로 더 조회하지 않는다
    env.market.hook = None
    env.market.token_invalid = False
    env.tick(at(TUE, 9, 32, 31), eng)
    assert forced == [False, True]                                          # 다음 tick 에 1회 강제 갱신


# ── P2-7: Migration 외래키 검사·파일 권한 ─────────────────────────────

import os  # noqa: E402
import sqlite3  # noqa: E402
import stat  # noqa: E402


def _fk_violating_journal(tmp_path):
    from trading.auto_buy_us.schema import upgrade_journal
    p = str(tmp_path / "fk.sqlite")
    upgrade_journal(p, allow_create=True)
    db = sqlite3.connect(p)
    db.execute("PRAGMA foreign_keys=OFF")
    db.execute("INSERT INTO abu_order_events(order_id, seq, at, from_state, to_state, evidence_json) "
               "VALUES(999, 1, 1.0, NULL, 'PLANNED', '{}')")
    db.commit()
    db.close()
    return p


def test_p2_check_mode_fails_on_foreign_key_violation(tmp_path):
    from scripts.auto_buy_us_journal_migrate import main
    p = _fk_violating_journal(tmp_path)
    before = open(p, "rb").read()
    code = main(["--journal", p, "--backup-dir", str(tmp_path / "bk"), "--check"])
    assert code == 2
    assert open(p, "rb").read() == before                      # --check 는 읽기 전용
    assert not (tmp_path / "bk").exists() or not list((tmp_path / "bk").glob("*.sqlite3"))


def test_p2_migration_refuses_foreign_key_violation_and_keeps_db(tmp_path):
    from scripts.auto_buy_us_journal_migrate import main
    p = _fk_violating_journal(tmp_path)
    before = open(p, "rb").read()
    code = main(["--journal", p, "--backup-dir", str(tmp_path / "bk")])
    assert code == 2
    assert open(p, "rb").read() == before                      # 자동 수정 없이 중단


def test_p2_new_journal_is_0600_under_umask_022(tmp_path):
    from scripts.auto_buy_us_journal_migrate import main
    old = os.umask(0o022)
    try:
        p = tmp_path / "new.sqlite"
        assert main(["--journal", str(p), "--backup-dir", str(tmp_path / "bk"), "--allow-create"]) == 0
    finally:
        os.umask(old)
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
    for side in ("-wal", "-shm", "-journal"):
        q = tmp_path / ("new.sqlite" + side)
        if q.exists():
            assert stat.S_IMODE(os.stat(q).st_mode) == 0o600


def test_p2_migration_refuses_symlink_target(tmp_path):
    from scripts.auto_buy_us_journal_migrate import main
    real = tmp_path / "real.sqlite"
    link = tmp_path / "link.sqlite"
    link.symlink_to(real)
    assert main(["--journal", str(link), "--backup-dir", str(tmp_path / "bk"), "--allow-create"]) == 2
    assert not real.exists()


def test_p2_migration_refuses_world_readable_existing_journal(tmp_path):
    from scripts.auto_buy_us_journal_migrate import main
    from trading.auto_buy_us.schema import upgrade_journal
    p = tmp_path / "wide.sqlite"
    upgrade_journal(str(p), allow_create=True)
    os.chmod(p, 0o644)
    assert main(["--journal", str(p), "--backup-dir", str(tmp_path / "bk"), "--check"]) == 2


def test_p2_migration_refuses_hard_linked_shared_file(tmp_path):
    from scripts.auto_buy_us_journal_migrate import main
    from trading.auto_buy_us.schema import upgrade_journal
    p = tmp_path / "a.sqlite"
    upgrade_journal(str(p), allow_create=True)
    os.link(p, tmp_path / "b.sqlite")
    assert main(["--journal", str(p), "--backup-dir", str(tmp_path / "bk"), "--check"]) == 2


def test_p2_off_mode_creates_no_file(tmp_path, monkeypatch):
    from trading.auto_buy_us import runner
    p = tmp_path / "off.sqlite"
    monkeypatch.setenv("AUTO_BUY_US_RT_MODE", "OFF")
    monkeypatch.setenv("AUTO_BUY_US_RT_JOURNAL_PATH", str(p))
    assert runner.auto_buy_us_tick()["status"] == "OFF"
    assert not p.exists()
