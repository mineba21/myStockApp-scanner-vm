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
