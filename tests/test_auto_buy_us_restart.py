"""단일 작업자 재시작·복구 (작업 3, 설계 10.1·10.3).

수명 flock(WorkerLock), 잠금 획득 직후 복구 점검(HTTP 없음), 미확정 전송 표지(api_phase), 재시작 60초 쿨다운,
429 기록 실패, 잠금 파일 이상(LOCK_REFUSED)을 가짜 시계·가짜 시장·임시 저널로 확인한다. 실주문·운영 DB 없음.
"""
from __future__ import annotations

import dataclasses
import hashlib
import os
import signal
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from tests.auto_buy_us_fakes import FakeClock, FakeMarket, kst_ts, make_engine
from tests.test_auto_buy_us_engine import MON, TUE, Env, at
from trading.auto_buy_us.limiter import BudgetExhausted, CallBudget, RateLimited
from trading.auto_buy_us.store import Store
from trading.auto_buy_us.worker import WorkerLock

ROOT = str(Path(__file__).resolve().parent.parent)


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    yield e
    e.lock.close()
    e.session.close()
    e.eng.dispose()


def _runtime(env, key):
    with env.store.read() as db:
        return Store.get_runtime(db, key)


def _set_runtime(env, key, value):
    with env.store.tx() as db:
        Store.set_runtime(db, key, value)


def _with_cooldown(env, sec=60):
    return dataclasses.replace(env.settings, startup_cooldown_sec=sec)


def _new_process(env, settings=None):
    """프로세스 교체를 흉내 낸다: 이전 잠금을 닫고(프로세스 종료) 새 WorkerLock·새 CallBudget·새 시장 대역으로 엔진을 만든다.

    새 CallBudget 은 이전 프로세스의 메모리(429 쿨다운·간격)를 하나도 모른다.
    """
    env.lock.close()
    settings = settings or env.settings
    lock = WorkerLock(env.path, env.clock)
    budget = CallBudget(settings, env.clock, env.clock.sleep)
    market = FakeMarket(env.clock, budget)
    market.prices, market.exchanges = env.market.prices, env.market.exchanges
    eng = make_engine(env.store, settings, env.clock, market, budget, env.factory, lock=lock,
                      notifier=lambda sev, text: env.notes.append((sev, text)) or True,
                      reporter=env._reporter)
    return eng, market, lock


def _journal_dump(path):
    db = sqlite3.connect(path)
    try:
        return "\n".join(db.iterdump())
    finally:
        db.close()


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _break_persist(monkeypatch, key, exc):
    real = Store.set_runtime

    def fake(db, k, value):
        if k == key:
            raise exc
        return real(db, k, value)
    monkeypatch.setattr(Store, "set_runtime", staticmethod(fake))


# ── 재시작 60초 쿨다운 ───────────────────────────────────────────────
def test_no_http_for_60s_after_lock(env):
    eng = env.new_engine("A", _with_cooldown(env))
    env.scan(MON, ["AAA"])
    env.market.exchanges["AAA"] = "NAS"
    env.tick(at(MON, 17), eng)
    env.tick(at(MON, 17, 0, 59), eng)
    assert env.market.calls == []
    assert env.lock.acquired_at == pytest.approx(at(MON, 17))
    env.tick(at(MON, 17, 1), eng)
    assert env.market.calls                                       # 잠금 획득 + 60초부터 전송
    assert min(c[0] for c in env.market.calls) >= at(MON, 17, 1)


def test_persisted_cooldown_longer_than_startup_wins(env):
    _set_runtime(env, "api_cooldown_until", at(MON, 17, 2))       # 잠금 획득(17:00) + 120초
    eng = env.new_engine("A", _with_cooldown(env))
    env.scan(MON, ["AAA"])
    env.market.exchanges["AAA"] = "NAS"
    for t in (at(MON, 17), at(MON, 17, 1), at(MON, 17, 1, 59)):
        env.tick(t, eng)
    assert env.market.calls == []
    env.tick(at(MON, 17, 2), eng)
    assert env.market.calls


def test_429_persist_failure_keeps_memory_cooldown_and_urgent(env, monkeypatch):
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 100)
    env.market.rate_limited.add("AAA")
    _break_persist(monkeypatch, "api_cooldown_until", sqlite3.OperationalError("database is locked"))
    env.tick(at(TUE, 9, 31))
    n = len(env.market.calls)
    assert env.market.calls[-1][1:] == ("quote", "AAA")
    assert _runtime(env, "api_cooldown_until") is None            # 기록 실패
    ev = env.events("COOLDOWN_PERSIST_FAILED")
    assert len(ev) == 1 and ev[0]["level"] == "URGENT"            # busy 라도 WARN 으로 낮추지 않는다
    assert any(sev == "URGENT" and "COOLDOWN_PERSIST_FAILED" in text for sev, text in env.notes)
    env.market.rate_limited.clear()
    env.tick(at(TUE, 9, 31, 30))
    env.tick(at(TUE, 9, 31, 59))
    assert len(env.market.calls) == n                             # 메모리 쿨다운으로 60초 동안 0건
    env.tick(at(TUE, 9, 32))
    assert len(env.market.calls) > n


def test_new_process_after_unrecorded_429_waits_from_lock(env, monkeypatch):
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 100)
    env.market.rate_limited.add("AAA")
    _break_persist(monkeypatch, "api_cooldown_until", OSError("process died before recording"))
    env.tick(at(TUE, 9, 31))
    assert env.market.calls[-1][1:] == ("quote", "AAA")
    assert _runtime(env, "api_cooldown_until") is None            # 이전 작업자의 429 는 저널에 없다
    monkeypatch.undo()
    env.market.rate_limited.clear()
    eng, market, lock = _new_process(env, _with_cooldown(env))    # 새 프로세스: 새 잠금·새 메모리
    env.tick(at(TUE, 9, 31, 10), eng)
    assert lock.acquired_at == pytest.approx(at(TUE, 9, 31, 10))
    env.tick(at(TUE, 9, 31, 40), eng)
    env.tick(at(TUE, 9, 32, 9), eng)
    assert market.calls == []                                     # 잠금 획득 + 60초 안에는 0건
    env.tick(at(TUE, 9, 32, 10), eng)
    assert market.calls and market.calls[0][0] >= at(TUE, 9, 32, 10)


# ── api_phase (미확정 전송 표지) ─────────────────────────────────────
def test_api_phase_left_over_warns_and_is_cleared(env):
    _set_runtime(env, "api_phase", {"pid": 999999, "lock_acquired_at": 1.0, "started_at": 2.0})
    out = env.plan_monday(("AAA",))
    assert out["status"] == "OK"
    ev = env.events("API_PHASE_UNCLOSED")
    assert len(ev) == 1 and ev[0]["level"] == "WARN" and "999999" in ev[0]["details_json"]
    assert _runtime(env, "api_phase") is None                     # 새 작업자의 tick 이 정상 종료되면 지운다
    worker = _runtime(env, "worker")
    assert worker["pid"] == os.getpid() and worker["lock_acquired_at"] == pytest.approx(at(MON, 17))
    assert _runtime(env, "heartbeat") == pytest.approx(at(MON, 17))
    env.tick(at(MON, 17, 1))
    assert len(env.events("API_PHASE_UNCLOSED")) == 1             # 복구 점검은 잠금당 한 번


def test_api_phase_is_written_before_first_http(env):
    seen = []
    env.market.hook = lambda kind, ticker: seen.append(_runtime(env, "api_phase"))
    env.plan_monday(("AAA",))
    assert seen and seen[0]["pid"] == os.getpid()
    assert seen[0]["lock_acquired_at"] == pytest.approx(at(MON, 17))
    assert _runtime(env, "api_phase") is None


def test_api_phase_write_failure_sends_nothing(env, monkeypatch):
    _break_persist(monkeypatch, "api_phase", sqlite3.OperationalError("disk I/O error"))
    env.scan(MON, ["AAA"])
    env.market.exchanges["AAA"] = "NAS"
    env.tick(at(MON, 17))
    assert env.market.calls == []
    assert env.q("SELECT * FROM abu_decisions") == []
    ev = env.events("API_PHASE_WRITE_FAILED")
    assert len(ev) == 1 and ev[0]["level"] == "URGENT"
    monkeypatch.undo()
    env.tick(at(MON, 17, 1))
    assert env.market.calls                                       # 다음 tick 에 기록되면 전송


def test_api_phase_write_busy_is_ledger_busy_and_sends_nothing(env, monkeypatch):
    _break_persist(monkeypatch, "api_phase", sqlite3.OperationalError("database is locked"))
    env.scan(MON, ["AAA"])
    env.market.exchanges["AAA"] = "NAS"
    out = env.tick(at(MON, 17))
    assert env.market.calls == []
    assert out["actions"].get("ledger_busy") == 1
    ev = env.events("LEDGER_BUSY")
    assert len(ev) == 1 and ev[0]["level"] == "WARN"


# ── 복구 점검 ────────────────────────────────────────────────────────
def _put_bad_position(env):
    """OPEN 포지션 수량(10)이 연결된 체결 합(4)과 다르다."""
    with env.store.tx() as db:
        db.execute("INSERT INTO abu_positions(strategy,ticker,exchange,qty,entry_price,initial_stop,state,opened_at,"
                   "opened_day) VALUES('B00','ZZZ','NAS',10,'10','9','OPEN',10.0,'2026-11-20')")
        pid = db.execute("SELECT max(id) FROM abu_positions").fetchone()[0]
        db.execute("INSERT INTO abu_orders(strategy,side,kind,ticker,qty,limit_price,state,executor,created_at) "
                   "VALUES('B00','BUY','ENTRY','ZZZ',10,'10','FILLED','SHADOW',1.0)")
        oid = db.execute("SELECT max(id) FROM abu_orders").fetchone()[0]
        db.execute("INSERT INTO abu_fills(order_id,cum_qty,qty,price,at,position_id) VALUES(?,4,4,'10',10.0,?)",
                   (oid, pid))
    return pid


def test_recovery_inconsistency_holds_until_key_removed(env):
    pid = _put_bad_position(env)
    env.scan(MON, ["AAA"])
    env.market.exchanges["AAA"] = "NAS"
    out = env.tick(at(MON, 17))
    assert out["status"] == "ERROR_HOLD"
    hold = _runtime(env, "recovery_hold")
    assert hold and "ZZZ" in hold["reason"] and hold["pid"] == os.getpid() and hold["at"] == pytest.approx(at(MON, 17))
    ev = env.events("RECOVERY_FAILED")
    assert len(ev) == 1 and ev[0]["level"] == "URGENT"
    assert any(sev == "URGENT" and "RECOVERY_FAILED" in text for sev, text in env.notes)
    assert env.market.calls == [] and env.q("SELECT * FROM abu_decisions") == []
    assert env.lock.recovered is False
    # 자동 해소 없음: 시간이 지나도 계속 보류 (새 이벤트·호출 없음)
    for t in (at(MON, 17, 1), at(MON, 18), at(TUE, 9, 31)):
        assert env.tick(t)["status"] == "ERROR_HOLD"
    assert len(env.events("RECOVERY_FAILED")) == 1 and env.market.calls == []
    # 키만 지우고 원인이 남아 있으면 다음 tick 에 다시 점검해 다시 보류한다
    with env.store.tx() as db:
        db.execute("DELETE FROM abu_runtime WHERE key='recovery_hold'")
    assert env.tick(at(TUE, 9, 32))["status"] == "ERROR_HOLD"
    assert len(env.events("RECOVERY_FAILED")) == 2 and _runtime(env, "recovery_hold")
    # 사람이 원인을 고치고 키를 지우면 이어 간다
    with env.store.tx() as db:
        db.execute("UPDATE abu_positions SET qty=4 WHERE id=?", (pid,))
        db.execute("DELETE FROM abu_runtime WHERE key='recovery_hold'")
    out = env.tick(at(TUE, 17))
    assert out["status"] == "OK" and env.lock.recovered is True


def test_recovery_hold_left_by_previous_worker_is_respected(env):
    _set_runtime(env, "recovery_hold", {"reason": "사람 확인 필요", "at": 1.0, "pid": 1})
    env.scan(MON, ["AAA"])
    env.market.exchanges["AAA"] = "NAS"
    assert env.tick(at(MON, 17))["status"] == "ERROR_HOLD"
    assert env.market.calls == [] and env.events("RECOVERY_FAILED") == []
    with env.store.tx() as db:
        db.execute("DELETE FROM abu_runtime WHERE key='recovery_hold'")
    assert env.tick(at(MON, 17, 1))["status"] == "OK"
    assert env.market.calls


@pytest.mark.parametrize("raw", ['"abc"', "not json {"])
def test_recovery_unreadable_runtime_holds(env, raw):
    """복구 점검이 runtime 값을 해석하지 못하면(잘못된 값·깨진 JSON) 확인할 수 없으므로 영속 보류한다 (HTTP 0)."""
    with env.store.tx() as db:
        db.execute("INSERT INTO abu_runtime(key,value) VALUES('api_cooldown_until', ?)", (raw,))
    env.scan(MON, ["AAA"])
    env.market.exchanges["AAA"] = "NAS"
    assert env.tick(at(MON, 17))["status"] == "ERROR_HOLD"
    hold = _runtime(env, "recovery_hold")
    assert hold and "읽을 수 없습니다" in hold["reason"]
    ev = env.events("RECOVERY_FAILED")
    assert len(ev) == 1 and ev[0]["level"] == "URGENT"
    assert env.market.calls == [] and env.lock.recovered is False
    assert env.tick(at(MON, 17, 5))["status"] == "ERROR_HOLD" and env.market.calls == []


def test_urgent_reaches_notifier_when_journal_unwritable(env, monkeypatch):
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 100)
    env.market.rate_limited.add("AAA")
    real = Store.set_runtime

    def fake(db, k, value):
        if k in ("api_cooldown_until", "error_dedupe"):        # 쿨다운 기록도, 오류 이벤트 기록도 실패
            raise sqlite3.OperationalError("disk I/O error")
        return real(db, k, value)
    monkeypatch.setattr(Store, "set_runtime", staticmethod(fake))
    env.notes.clear()
    env.tick(at(TUE, 9, 31))
    assert env.events("COOLDOWN_PERSIST_FAILED") == []          # 저널에는 남지 못했다
    assert any(sev == "URGENT" and "COOLDOWN_PERSIST_FAILED" in text and "직접 전송" in text
               for sev, text in env.notes)


def test_direct_urgent_is_deduped_in_memory_for_an_hour(env, monkeypatch):
    real = Store.set_runtime

    def fake(db, k, value):
        if k == "error_dedupe":                                   # 오류 이벤트 기록이 계속 실패한다
            raise sqlite3.OperationalError("disk I/O error")
        return real(db, k, value)
    monkeypatch.setattr(Store, "set_runtime", staticmethod(fake))
    env.engine._after_close = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("bug"))

    def direct():
        return [t for sev, t in env.notes if sev == "URGENT" and "TICK_ERROR" in t and "직접 전송" in t]
    assert env.tick(at(MON, 17))["status"] == "ERROR"
    assert env.tick(at(MON, 17, 0, 30))["status"] == "ERROR"
    assert len(direct()) == 1                                     # 30초 뒤 같은 오류: 다시 보내지 않는다
    env.tick(at(MON, 17, 59, 59))
    assert len(direct()) == 1
    env.tick(at(MON, 18, 0, 1))                                   # 3600초가 지나면 한 번 더
    assert len(direct()) == 2
    assert env.events("TICK_ERROR") == []


def test_recovery_failed_reaches_notifier_when_hold_unwritable(env, monkeypatch):
    _put_bad_position(env)
    real = Store.set_runtime

    def fake(db, k, value):
        if k == "recovery_hold":
            raise sqlite3.OperationalError("database is locked")
        return real(db, k, value)
    monkeypatch.setattr(Store, "set_runtime", staticmethod(fake))
    assert env.tick(at(MON, 17))["status"] == "ERROR_HOLD"
    assert _runtime(env, "recovery_hold") is None and env.events("RECOVERY_FAILED") == []
    assert any(sev == "URGENT" and "RECOVERY_FAILED" in text and "ZZZ" in text for sev, text in env.notes)
    assert env.market.calls == [] and env.lock.recovered is False


def test_recovery_db_busy_retries_without_hold(env):
    _set_runtime(env, "api_phase", {"pid": 4242, "lock_acquired_at": 1.0, "started_at": 2.0})
    other = sqlite3.connect(env.path, timeout=0, isolation_level=None)
    try:
        other.execute("BEGIN IMMEDIATE")                          # 다른 연결이 쓰기 잠금을 쥐고 있다
        out = env.tick(at(MON, 17))
        assert out["status"] == "RECOVERY_RETRY"
        other.execute("ROLLBACK")
        other.execute("BEGIN EXCLUSIVE")                          # 읽기까지 막는 경우
        assert env.tick(at(MON, 17, 0, 30))["status"] == "RECOVERY_RETRY"
        other.execute("ROLLBACK")
    finally:
        other.close()
    assert env.market.calls == []
    assert _runtime(env, "recovery_hold") is None and env.lock.recovered is False
    assert env.events("API_PHASE_UNCLOSED") == []
    env.scan(MON, ["AAA"])
    env.market.exchanges["AAA"] = "NAS"
    assert env.tick(at(MON, 17, 1))["status"] == "OK"             # 다음 tick 에 다시 점검해 통과
    assert len(env.events("API_PHASE_UNCLOSED")) == 1 and env.market.calls


# ── 잠금 ─────────────────────────────────────────────────────────────
def test_second_lock_same_process_is_busy(env):
    env.plan_monday()
    env.market.set_price("AAA", 100)
    env.market.set_price("BBB", 100)
    other = env.new_engine("B", lock=WorkerLock(env.path, env.clock))   # 다른 작업자 (다른 잠금 fd)
    seen = []

    def hook(kind, ticker):
        if not seen:
            seen.append(other.tick())
    env.market.hook = hook
    env.tick(at(TUE, 9, 31))
    assert seen[0]["status"] == "BUSY" and seen[0]["calls"] == 0
    buys = env.orders(side="BUY")
    assert len(buys) == len({(o["strategy"], o["ticker"]) for o in buys})
    assert env.q("SELECT order_id, COUNT(*) n FROM abu_order_events WHERE to_state='WORKING' "
                 "GROUP BY order_id HAVING n > 1") == []
    assert env.q("SELECT * FROM abu_fills") == []
    assert other.tick()["status"] == "BUSY"                       # tick 사이에도 잠금이 풀리지 않는다
    assert env.lock.held()


def test_lock_refused_symlink_makes_no_call_and_no_write(env, tmp_path):
    env.scan(MON, ["AAA"])
    env.market.exchanges["AAA"] = "NAS"
    target = tmp_path / "elsewhere"
    target.write_text("")
    os.symlink(target, env.lock.path)
    before, sha = _journal_dump(env.path), _sha(env.path)
    out = env.tick(at(MON, 17))
    assert out["status"] == "LOCK_REFUSED" and out["reason"]
    assert env.market.calls == []
    assert _journal_dump(env.path) == before and _sha(env.path) == sha


def test_lock_file_replaced_after_acquire_is_refused(env):
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 100)
    n = len(env.market.calls)
    os.unlink(env.lock.path)                                      # 누군가 잠금 파일을 지우고 새로 만들었다
    Path(env.lock.path).write_text("")
    os.chmod(env.lock.path, 0o600)
    before, sha = _journal_dump(env.path), _sha(env.path)
    out = env.tick(at(TUE, 9, 31))
    assert out["status"] == "LOCK_REFUSED" and "잠금 파일" in out["reason"]
    assert len(env.market.calls) == n
    assert _journal_dump(env.path) == before and _sha(env.path) == sha
    assert env.tick(at(TUE, 9, 33))["status"] == "LOCK_REFUSED"   # 사람이 확인할 때까지 계속 거부


def test_lock_kept_between_ticks_and_in_off_mode(tmp_path, monkeypatch):
    from trading.auto_buy_us import runner
    p = str(tmp_path / "j.sqlite")
    from trading.auto_buy_us.schema import upgrade_journal
    upgrade_journal(p, allow_create=True)
    monkeypatch.setattr(runner, "_LOCKS", {})
    seen = []

    class StubEngine:
        def __init__(self, store, factory, settings, *, session_factory, budget, lock, **kw):
            seen.append((lock, budget))
            self.lock = lock

        def tick(self):
            return {"status": "OK" if self.lock.try_acquire() else "BUSY"}
    monkeypatch.setattr(runner, "Engine", StubEngine)
    monkeypatch.setenv("AUTO_BUY_US_RT_JOURNAL_PATH", p)
    monkeypatch.setenv("AUTO_BUY_US_RT_MODE", "SHADOW")
    try:
        assert runner.auto_buy_us_tick()["status"] == "OK"
        monkeypatch.setenv("AUTO_BUY_US_RT_MODE", "OFF")
        assert runner.auto_buy_us_tick()["status"] == "OFF"
        intruder = WorkerLock(p)
        assert intruder.try_acquire() is False                    # OFF 로 바뀌어도 잠금은 쥐고 있다
        monkeypatch.setenv("AUTO_BUY_US_RT_MODE", "SHADOW")
        assert runner.auto_buy_us_tick()["status"] == "OK"
        assert seen[0][0] is seen[1][0] and runner._LOCKS[p] is seen[0][0]
        assert intruder.try_acquire() is False
        assert seen[0][1] is seen[1][1] and not hasattr(seen[0][1], "require_state")
    finally:
        for lock in runner._LOCKS.values():
            lock.close()


def test_runner_lock_refused_sends_urgent_once(tmp_path, monkeypatch):
    from trading.auto_buy_us import runner
    from trading.auto_buy_us.schema import upgrade_journal
    p = str(tmp_path / "j.sqlite")
    upgrade_journal(p, allow_create=True)
    os.symlink(tmp_path / "elsewhere", p + ".lock")
    monkeypatch.setattr(runner, "_LOCKS", {})
    monkeypatch.setattr(runner, "build_market_data",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("시장 어댑터를 만들면 안 된다")))
    sent = []
    monkeypatch.setattr(runner, "notifier", lambda sev, text: sent.append((sev, text)) or True)
    runner._SCHEMA_NOTICES.clear()
    monkeypatch.setenv("AUTO_BUY_US_RT_JOURNAL_PATH", p)
    monkeypatch.setenv("AUTO_BUY_US_RT_MODE", "SHADOW")
    before = _journal_dump(p)
    try:
        r1, r2 = runner.auto_buy_us_tick(), runner.auto_buy_us_tick()
    finally:
        for lock in runner._LOCKS.values():
            lock.close()
    assert r1["status"] == r2["status"] == "LOCK_REFUSED"
    assert len(sent) == 1 and sent[0][0] == "URGENT" and "잠금" in sent[0][1]
    assert _journal_dump(p) == before


# ── 전송 경로 ────────────────────────────────────────────────────────
def test_send_path_has_no_db_access(monkeypatch):
    from trading.auto_buy_us.settings import Settings
    clock = FakeClock(kst_ts(2026, 11, 24, 11, 0))
    s = Settings(mode="SHADOW", mode_block=None, journal_path="", kill=False)
    budget = CallBudget(s, clock=clock, sleep=clock.sleep)

    def no_db(*a, **k):
        raise AssertionError("전송 경로에서 DB 에 접근했다")
    monkeypatch.setattr(sqlite3, "connect", no_db)
    budget.start_tick()
    budget.acquire("usa20101")
    budget.on_response("usa20101", 200)
    clock.advance(1)
    budget.acquire("usa20101")
    with pytest.raises(RateLimited):
        budget.on_response("usa20101", 429)                       # on_cooldown 이 없어도 메모리 쿨다운
    with pytest.raises(BudgetExhausted):
        budget.acquire("usa20101")


def test_engine_send_path_has_no_db_access(env, monkeypatch):
    real = env.budget.acquire

    def guarded(api_id):
        with monkeypatch.context() as m:
            m.setattr(sqlite3, "connect", lambda *a, **k: (_ for _ in ()).throw(AssertionError("DB 접근")))
            real(api_id)
    env.budget.acquire = guarded
    env.plan_monday(("AAA",))
    assert env.market.calls and env.q("SELECT * FROM abu_decisions")


def test_429_callback_failure_is_swallowed_and_rate_limited():
    from trading.auto_buy_us.settings import Settings
    clock = FakeClock(kst_ts(2026, 11, 24, 11, 0))
    s = Settings(mode="SHADOW", mode_block=None, journal_path="", kill=False)
    budget = CallBudget(s, clock=clock, sleep=clock.sleep)
    budget.on_cooldown = lambda until: (_ for _ in ()).throw(RuntimeError("journal down"))
    budget.start_tick()
    budget.acquire("usa20101")
    with pytest.raises(RateLimited):
        budget.on_response("usa20101", 429)
    assert budget.cooldown_until == pytest.approx(clock() + 60)


def test_peak_rechecked_after_spacing_wait():
    """08:59:59 호출 뒤 간격 대기(1초)를 마치면 09:00:00 이다 → 보내지 않는다 (메모리 검사만)."""
    from trading.auto_buy_us.settings import Settings
    clock = FakeClock(kst_ts(2026, 11, 24, 8, 59, 59))
    budget = CallBudget(Settings(mode="SHADOW", mode_block=None, journal_path="", kill=False),
                        clock=clock, sleep=clock.sleep)
    budget.start_tick()
    budget.acquire("usa20101")
    clock.advance(0.5)
    with pytest.raises(BudgetExhausted):
        budget.acquire("usa20101")
    assert budget.calls_this_tick == 1


def test_hold_until_only_extends_and_is_rechecked_after_spacing_wait():
    from trading.auto_buy_us.settings import Settings
    clock = FakeClock(kst_ts(2026, 11, 24, 11, 0))
    budget = CallBudget(Settings(mode="SHADOW", mode_block=None, journal_path="", kill=False),
                        clock=clock, sleep=clock.sleep)
    budget.hold_until(clock() + 30)
    budget.hold_until(clock() + 10)                               # 줄이지 않는다
    assert budget.not_before == pytest.approx(clock() + 30)
    budget.not_before = -float("inf")
    budget.start_tick()
    budget.acquire("usa20101")
    clock.advance(0.5)
    budget.hold_until(clock() + 0.6)                              # 간격 대기(0.5초) 뒤에도 0.1초 남음
    with pytest.raises(BudgetExhausted):
        budget.acquire("usa20101")


# ── SIGKILL 뒤 다음 프로세스 ──────────────────────────────────────────
CHILD = """
import os, sys, time
from trading.auto_buy_us.store import Store
from trading.auto_buy_us.worker import WorkerLock
jp = sys.argv[1]
lock = WorkerLock(jp)
assert lock.try_acquire()
with Store(jp).tx() as db:          # tick 이 첫 HTTP 직전에 남기는 표지
    Store.set_runtime(db, "api_phase", {"pid": os.getpid(), "lock_acquired_at": lock.acquired_at,
                                        "started_at": time.time()})
print("phase", flush=True)
time.sleep(120)                     # 응답을 기다리는 중 SIGKILL
"""


def _read_line(proc, timeout=30):
    import select
    r, _, _ = select.select([proc.stdout], [], [], timeout)
    assert r, "자식 프로세스 응답 시간 초과"
    return proc.stdout.readline().strip()


def test_sigkilled_worker_mid_tick_next_process_recovers(env):
    env.scan(MON, ["AAA"])
    env.market.exchanges["AAA"] = "NAS"
    e = dict(os.environ)
    e["PYTHONPATH"] = ROOT
    child = subprocess.Popen([sys.executable, "-c", CHILD, env.path], cwd=ROOT, env=e, stdout=subprocess.PIPE)
    try:
        assert _read_line(child) == b"phase"
        eng = env.new_engine("next", _with_cooldown(env))
        assert env.tick(at(MON, 17), eng)["status"] == "BUSY"     # 살아 있는 작업자가 잠금을 쥐고 있다
        assert env.market.calls == [] and not env.lock.held()
        child_pid = _runtime(env, "api_phase")["pid"]
        assert child_pid == child.pid
        os.kill(child.pid, signal.SIGKILL)
        child.wait(timeout=30)
    finally:
        child.kill()
        child.wait(timeout=30)
        child.stdout.close()
    out = env.tick(at(MON, 17, 0, 10), eng)                       # OS 가 잠금을 풀었다 → 이 프로세스가 획득
    assert out["status"] == "OK" and env.lock.acquired_at == pytest.approx(at(MON, 17, 0, 10))
    ev = env.events("API_PHASE_UNCLOSED")
    assert len(ev) == 1 and ev[0]["level"] == "WARN" and str(child_pid) in ev[0]["details_json"]
    assert env.market.calls == []
    env.tick(at(MON, 17, 1, 9), eng)
    assert env.market.calls == []                                 # 획득 + 60초 안 0건
    assert _runtime(env, "api_phase") is None                     # 새 작업자 tick 정상 종료로 지워졌다
    env.tick(at(MON, 17, 1, 10), eng)
    assert env.market.calls and env.market.calls[0][0] >= at(MON, 17, 1, 10)


def test_direct_urgent_dedupe_starts_only_after_successful_send(env, monkeypatch):
    """직접 전송이 거부(False)되면 중복 억제를 시작하지 않아 다음 tick 에 다시 보낸다."""
    real = Store.set_runtime

    def fake(db, k, value):
        if k == "error_dedupe":
            raise sqlite3.OperationalError("disk I/O error")
        return real(db, k, value)
    monkeypatch.setattr(Store, "set_runtime", staticmethod(fake))
    env.engine._after_close = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("bug"))
    attempts: list = []
    env.engine.notifier = lambda sev, text: attempts.append(text) or len(attempts) > 1   # 첫 시도만 False
    assert env.tick(at(MON, 17))["status"] == "ERROR"
    assert len(attempts) == 1
    assert env.tick(at(MON, 17, 0, 30))["status"] == "ERROR"
    assert len(attempts) == 2                                     # 실패 뒤 바로 재전송
    env.tick(at(MON, 17, 1))
    assert len(attempts) == 2                                     # 성공 뒤에는 억제
