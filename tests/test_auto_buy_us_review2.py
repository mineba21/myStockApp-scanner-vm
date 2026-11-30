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
