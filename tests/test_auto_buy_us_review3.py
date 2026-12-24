"""rev4 작업 3: 엔진 리뷰 결함 #2(10:30 이후 가상 체결 추론 금지)·#4(오류 보류 첫 유효 시세)·#7(인증 관측 시각)."""
from __future__ import annotations

from decimal import Decimal as D

import pytest

from tests.auto_buy_us_fakes import ScriptedExecutor
from tests.test_auto_buy_us_engine import TUE, Env, at
from trading.auto_buy_us.executor import CancelResult
from trading.auto_buy_us.store import Store


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    yield e
    e.lock.close()
    e.session.close()
    e.eng.dispose()


def _start_working(env, price=103):
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", price)
    env.tick(at(TUE, 9, 31))
    buys = env.orders(side="BUY", ticker="AAA")
    assert {o["state"] for o in buys} == {"WORKING"}
    return buys


def test_no_virtual_fill_after_manage_end(env):
    """10:30 이후 받은 시세가 지정가 이하여도 가상 체결을 추론하지 않는다. 취소(WINDOW_END)만 한다."""
    _start_working(env)
    env.market.set_price("AAA", 100)                    # 지정가(101.00) 이하
    env.market.hook = lambda kind, ticker: env.clock.set(at(TUE, 10, 30, 5)) if kind == "quote" else None
    env.tick(at(TUE, 10, 29, 55))                       # tick 은 10:30 전에 시작, 시세는 10:30:05 에 수신
    buys = env.orders(side="BUY", ticker="AAA")
    assert {(o["state"], o["end_reason"]) for o in buys} == {("CANCELLED", "WINDOW_END")}
    assert env.q("SELECT * FROM abu_fills") == []
    assert env.q("SELECT * FROM abu_positions") == []


def test_executor_fill_after_deadline_still_recorded(env):
    """기한 뒤에도 executor 가 취소 보고에 실은 체결(누적 4)은 로트에 반영한다."""
    ex = env.use(ScriptedExecutor(never_fill=True))
    buys = _start_working(env)
    ex.cancel_script[buys[0]["id"]] = [CancelResult("CANCELLED", fill_qty=4, fill_price=D("101.00"))]
    env.market.hook = lambda kind, ticker: env.clock.set(at(TUE, 10, 30, 5)) if kind == "quote" else None
    env.tick(at(TUE, 10, 29, 55))
    assert [(f["qty"], f["cum_qty"]) for f in env.q("SELECT qty, cum_qty FROM abu_fills")] == [(4, 4)]
    assert [p["qty"] for p in env.q("SELECT qty FROM abu_positions")] == [4]
    assert [c for c in ex.calls if c[0] == "observe"] == []          # 기한 뒤에는 관측(체결 추론)을 부르지 않는다


def test_first_valid_quote_after_hold_applies_stop(env):
    """연속 오류 보류 중 첫 유효 시세가 손절가 이하면 같은 tick 에 STOP_EXIT, 오류 횟수는 0."""
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 100)
    for m in (31, 34):
        env.tick(at(TUE, 9, m))
    assert env.q("SELECT state FROM abu_positions")[0]["state"] == "OPEN"
    with env.store.tx() as db:
        Store.set_runtime(db, "consecutive_errors", env.settings.max_consecutive_errors)
    env.market.set_price("AAA", 92)                      # K=92 이하 (급변 아님)
    env.tick(at(TUE, 10, 0))
    sells = env.orders(side="SELL")
    assert sells and {(s["kind"], s["state"]) for s in sells} == {("STOP_EXIT", "FILLED")}
    assert {p["state"] for p in env.q("SELECT state FROM abu_positions")} == {"CLOSED"}
    with env.store.read() as db:
        assert not Store.get_runtime(db, "consecutive_errors")


def test_auth_retry_from_observation_time(env):
    """tick 시작 t 에 시작해 t+12 에 관측한 인증 실패: next_retry_at = (t+12)+60."""
    from trading.auto_buy_us.market import AuthFailed
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 100)
    env.tick(at(TUE, 9, 26))

    def hook(kind, ticker):
        if kind == "quote":
            env.clock.advance(12)
            raise AuthFailed("usa20101 HTTP 401")
    env.market.hook = hook
    t = at(TUE, 9, 31)
    assert env.tick(t)["status"] == "AUTH_ERROR"
    with env.store.read() as db:
        st = Store.get_runtime(db, "auth_state")
    assert st["last_at"] == t + 12
    assert st["next_retry_at"] == t + 12 + 60


# ── Task 4: 인프라 리뷰 결함 #3·#5·#6 ───────────────────────────────
def test_forked_child_does_not_own_lock(tmp_path):
    import os
    import signal
    from trading.auto_buy_us.worker import WorkerLock
    lock = WorkerLock(str(tmp_path / "j.sqlite"))
    assert lock.try_acquire() and lock.held()
    pid = os.fork()
    if pid == 0:                                    # 자식: 결과를 종료코드로 전달
        code = 99
        try:
            signal.alarm(5)
            code = (0 if not lock.held() else 1) | (0 if not lock.intact() else 2) | (0 if not lock.try_acquire() else 4)
        finally:
            os._exit(code)
    _, status = os.waitpid(pid, 0)
    assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0
    assert lock.held() and lock.intact()            # 자식이 부모 잠금을 풀지 않았다
    other = WorkerLock(str(tmp_path / "j.sqlite"))
    assert other.try_acquire() is False             # 부모 잠금이 여전히 유효
    lock.close()


def _budget(now_kst):
    from datetime import datetime
    from types import SimpleNamespace
    from trading.auto_buy_us.limiter import CallBudget, KST
    ts = datetime(2026, 12, 1, *now_kst, tzinfo=KST).timestamp()
    s = SimpleNamespace(max_calls_per_tick=20, calls_per_sec=1.0, per_tr_per_sec=1.0, cooldown_429_sec=60)
    return CallBudget(s, clock=lambda: ts, sleep=lambda x: None)


def test_peak_guard_blocks_before_0900_kst():
    from trading.auto_buy_us.limiter import BudgetExhausted
    b = _budget((8, 59, 50))
    with pytest.raises(BudgetExhausted):
        b.acquire("usa20101", guard_sec=11.0)
    assert b.calls_this_tick == 0


def test_peak_guard_allows_outside():
    b = _budget((8, 59, 40))
    b.acquire("usa20101", guard_sec=11.0)
    assert b.calls_this_tick == 1


def test_throttled_session_passes_timeout_guard():
    from trading.auto_buy_us.limiter import ThrottledSession
    seen = []
    b = _budget((8, 59, 40))
    orig = b.acquire
    b.acquire = lambda api_id, *, guard_sec=0.0: (seen.append(guard_sec), orig(api_id, guard_sec=guard_sec))
    s = ThrottledSession(b)
    for kw, want in (({"timeout": 5}, 6), ({"timeout": (3, 7)}, 11), ({}, 11)):
        try:
            s.request("GET", "http://127.0.0.1:9/x", headers={"api-id": "usa20101"}, **kw)
        except Exception:
            pass
    assert seen == [6, 11, 11]


def test_abu0002_structure_mismatch_rolls_back(tmp_path, monkeypatch):
    import hashlib
    from pathlib import Path
    from trading.auto_buy_us import schema
    p = str(tmp_path / "v1.sqlite")
    assert schema.upgrade_journal(p, allow_create=True, revision="abu0001") == "abu0001"
    h0 = hashlib.sha256(Path(p).read_bytes()).hexdigest()
    real = schema.structure_diff
    monkeypatch.setattr(schema, "structure_diff",
                        lambda db, version="abu0001": ["정의 다름: injected"] if version == "abu0002" else real(db, version))
    with pytest.raises(Exception, match="구조"):
        schema.upgrade_journal(p)
    assert hashlib.sha256(Path(p).read_bytes()).hexdigest() == h0
    assert schema.schema_status(p)["schema_version"] == "abu0001"


def test_post_commit_schema_failure_message_says_no_rollback(tmp_path, monkeypatch):
    from trading.auto_buy_us import schema
    p = str(tmp_path / "j.sqlite")
    monkeypatch.setattr(schema, "schema_status", lambda path: {"schema_ready": False, "schema_error": "x"})
    with pytest.raises(RuntimeError, match="롤백.*백업.*SCHEMA_NOT_READY"):
        schema.upgrade_journal(p, allow_create=True)


# ── Codex rev4 A4: 실제 HTTP 전송 경계에서 금지 시간·쿨다운 재검사 ──────────────────────
@pytest.mark.parametrize("what", ["peak", "cooldown"])
def test_send_boundary_rechecks_peak_and_cooldown(monkeypatch, what):
    from types import SimpleNamespace

    import requests
    from requests.adapters import HTTPAdapter

    from tests.auto_buy_us_fakes import FakeClock, kst_ts
    from trading.auto_buy_us.limiter import BudgetExhausted, CallBudget, ThrottledSession
    clock = FakeClock(kst_ts(2026, 12, 1, 8, 59, 40))
    s = SimpleNamespace(max_calls_per_tick=20, calls_per_sec=1.0, per_tr_per_sec=1.0, cooldown_429_sec=60)
    b = CallBudget(s, clock=clock, sleep=clock.sleep)
    b.start_tick()
    sent = []

    def fake_send(self, request, **kw):                 # 실제 전송 대역 (네트워크 없음)
        sent.append(request.url)
        r = requests.Response()
        r.status_code, r._content, r.request = 200, b"{}", request
        return r

    monkeypatch.setattr(HTTPAdapter, "send", fake_send)
    orig = b.acquire

    def acquire(api_id, *, guard_sec=0.0):              # acquire 통과 뒤, 전송 전에 시간이 흐른다 (연결 수립 등)
        orig(api_id, guard_sec=guard_sec)
        if what == "peak":
            clock.set(kst_ts(2026, 12, 1, 9, 0, 0))
        else:
            b.cooldown_until = clock() + 60

    b.acquire = acquire
    session = ThrottledSession(b)
    with pytest.raises(BudgetExhausted):
        session.request("POST", "https://api.kiwoom.com/x", headers={"api-id": "usa20101"}, json={}, timeout=5)
    assert sent == []
    assert b.drain_stats() == {("usa20101", "budget_skip"): 1}


def test_send_boundary_passes_normal_send(monkeypatch):
    import requests
    from requests.adapters import HTTPAdapter

    from tests.auto_buy_us_fakes import FakeClock, kst_ts
    from trading.auto_buy_us.limiter import CallBudget, ThrottledSession
    from types import SimpleNamespace
    clock = FakeClock(kst_ts(2026, 12, 1, 11, 0))
    s = SimpleNamespace(max_calls_per_tick=20, calls_per_sec=1.0, per_tr_per_sec=1.0, cooldown_429_sec=60)
    b = CallBudget(s, clock=clock, sleep=clock.sleep)
    b.start_tick()
    seen = []

    def fake_send(self, request, **kw):
        seen.append(kw.get("timeout"))
        r = requests.Response()
        r.status_code, r._content, r.request = 200, b"{}", request
        return r

    monkeypatch.setattr(HTTPAdapter, "send", fake_send)
    session = ThrottledSession(b)
    session.request("POST", "https://api.kiwoom.com/x", headers={"api-id": "usa20101"}, json={}, timeout=5)
    assert len(seen) == 1
    assert b.drain_stats() == {("usa20101", "sent"): 1, ("usa20101", "ok"): 1}
    retries = session.get_adapter("https://api.kiwoom.com").max_retries
    assert retries.total == 0 and not retries.redirect
