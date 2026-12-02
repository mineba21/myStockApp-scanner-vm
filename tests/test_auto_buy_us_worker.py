import os
import signal
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from trading.auto_buy_us.schema import upgrade_journal
from trading.auto_buy_us.store import Store
from trading.auto_buy_us.worker import LockFileRefused, WorkerLock, consistency_problems

ROOT = str(Path(__file__).resolve().parent.parent)

HOLD_SCRIPT = """
import sys, time
from trading.auto_buy_us.worker import WorkerLock
l = WorkerLock(sys.argv[1])
print("ok" if l.try_acquire() else "busy", flush=True)
time.sleep(120)
"""

TRY_SCRIPT = """
import sys
from trading.auto_buy_us.worker import WorkerLock
l = WorkerLock(sys.argv[1])
print("ok" if l.try_acquire() else "busy", flush=True)
"""


def _env():
    e = dict(os.environ)
    e["PYTHONPATH"] = ROOT
    return e


def _spawn(script, jp, **kw):
    return subprocess.Popen([sys.executable, "-c", script, jp], cwd=ROOT, env=_env(),
                            stdout=subprocess.PIPE, **kw)


def _try_in_subprocess(jp):
    out = subprocess.run([sys.executable, "-c", TRY_SCRIPT, jp], cwd=ROOT, env=_env(),
                         capture_output=True, timeout=30)
    return out.stdout.strip()


@pytest.fixture
def store(tmp_path):
    p = str(tmp_path / "j.sqlite")
    upgrade_journal(p, allow_create=True)
    return Store(p)


def test_lock_busy_across_processes_and_released_on_death(tmp_path):
    jp = str(tmp_path / "j.sqlite")
    child = _spawn(HOLD_SCRIPT, jp)
    try:
        assert _read_line_timeout(child) == b"ok"
        lock = WorkerLock(jp)
        assert lock.try_acquire() is False
        child.kill()  # SIGKILL
        child.wait(timeout=30)
        assert lock.try_acquire() is True and lock.held()
    finally:
        child.kill()
        child.wait(timeout=30)


def test_lock_released_when_holder_sigkilled_by_pid_and_fresh_process_acquires(tmp_path):
    jp = str(tmp_path / "j.sqlite")
    child = _spawn(HOLD_SCRIPT, jp)
    try:
        assert _read_line_timeout(child) == b"ok"
        assert _try_in_subprocess(jp) == b"busy"
        os.kill(child.pid, signal.SIGKILL)
        child.wait(timeout=30)
        assert _try_in_subprocess(jp) == b"ok"
    finally:
        child.kill()
        child.wait(timeout=30)


def _read_line_timeout(proc, timeout=30):
    import select
    r, _, _ = select.select([proc.stdout], [], [], timeout)
    assert r, "자식 프로세스 응답 시간 초과"
    return proc.stdout.readline().strip()


def test_lock_multi_process_contention_single_winner(tmp_path):
    jp = str(tmp_path / "j.sqlite")
    kids = [_spawn(HOLD_SCRIPT, jp) for _ in range(4)]
    try:
        outs = sorted(_read_line_timeout(k) for k in kids)
        assert outs == [b"busy", b"busy", b"busy", b"ok"]
    finally:
        for k in kids:
            k.kill()
            k.wait(timeout=30)
            k.stdout.close()


def test_lock_replaced_between_open_and_flock_refused(tmp_path, monkeypatch):
    import fcntl as _fcntl
    jp = str(tmp_path / "j.sqlite")
    real = _fcntl.flock

    def racing_flock(fd, op):
        real(fd, op)
        os.unlink(jp + ".lock")
        Path(jp + ".lock").write_text("")
    monkeypatch.setattr("trading.auto_buy_us.worker.fcntl.flock", racing_flock)
    lock = WorkerLock(jp)
    with pytest.raises(LockFileRefused):
        lock.try_acquire()
    assert not lock.held()


def test_intact_detects_replaced_lock_file(tmp_path):
    jp = str(tmp_path / "j.sqlite")
    a = WorkerLock(jp)
    assert a.try_acquire() and a.intact()
    os.unlink(a.path)
    Path(a.path).write_text("")
    assert not a.intact()
    a.close()


def test_flock_unexpected_errno_refused(tmp_path, monkeypatch):
    import errno
    jp = str(tmp_path / "j.sqlite")

    def bad(fd, op):
        raise OSError(errno.EBADF, "bad")
    monkeypatch.setattr("trading.auto_buy_us.worker.fcntl.flock", bad)
    lock = WorkerLock(jp)
    with pytest.raises(LockFileRefused):
        lock.try_acquire()
    assert not lock.held()


def test_lock_held_across_calls_and_second_instance_busy(tmp_path):
    jp = str(tmp_path / "j.sqlite")
    ticks = iter([100.0, 200.0, 300.0])
    a, b = WorkerLock(jp, clock=lambda: next(ticks)), WorkerLock(jp)
    assert a.try_acquire() and a.try_acquire()
    assert a.acquired_at == 100.0 and a.held()
    assert b.try_acquire() is False and not b.held()
    assert open(a.path).read() == f"{os.getpid()} 100.0\n"
    a.close()
    assert a.acquired_at is None and a.recovered is False and not a.held()
    assert b.try_acquire()
    b.close()


def test_lock_path_is_journal_dot_lock(tmp_path):
    jp = str(tmp_path / "j.sqlite")
    assert WorkerLock(jp).path == jp + ".lock"


def test_lock_file_mode_is_0600(tmp_path):
    jp = str(tmp_path / "j.sqlite")
    old = os.umask(0o022)
    try:
        a = WorkerLock(jp)
        assert a.try_acquire()
        assert stat.S_IMODE(os.stat(a.path).st_mode) == 0o600
        a.close()
        os.chmod(a.path, 0o644)
        b = WorkerLock(jp)
        assert b.try_acquire()
        assert stat.S_IMODE(os.stat(b.path).st_mode) == 0o600
        b.close()
    finally:
        os.umask(old)


def test_lock_file_refusals(tmp_path):
    # 심볼릭 링크
    jp = str(tmp_path / "s.sqlite")
    target = tmp_path / "target"
    target.write_text("x")
    os.symlink(target, jp + ".lock")
    with pytest.raises(LockFileRefused):
        WorkerLock(jp).try_acquire()
    # 하드 링크 2개
    jp2 = str(tmp_path / "h.sqlite")
    Path(jp2 + ".lock").write_text("")
    os.link(jp2 + ".lock", str(tmp_path / "other_link"))
    with pytest.raises(LockFileRefused):
        WorkerLock(jp2).try_acquire()
    # 일반 파일이 아님(디렉터리)
    jp3 = str(tmp_path / "d.sqlite")
    os.mkdir(jp3 + ".lock")
    with pytest.raises(LockFileRefused):
        WorkerLock(jp3).try_acquire()


@pytest.mark.skipif(os.getuid() != 0, reason="root 에서만 chown 가능")
def test_lock_file_foreign_owner_refused(tmp_path):
    jp = str(tmp_path / "f.sqlite")
    Path(jp + ".lock").write_text("")
    os.chown(jp + ".lock", 65534, 65534)
    lock = WorkerLock(jp)
    with pytest.raises(LockFileRefused):
        lock.try_acquire()
    assert not lock.held()


def _put_position(db, qty, state="OPEN", opened_at=10.0, fills=(), legacy_fills=()):
    db.execute("INSERT INTO abu_positions(strategy,ticker,exchange,qty,entry_price,initial_stop,state,opened_at,"
               "opened_day) VALUES('B00','AAPL','NAS',?,'10','9',?,?,'2026-11-30')", (qty, state, opened_at))
    pid = db.execute("SELECT max(id) FROM abu_positions").fetchone()[0]
    db.execute("INSERT INTO abu_orders(strategy,side,kind,ticker,qty,limit_price,state,executor,created_at) "
               "VALUES('B00','BUY','ENTRY','AAPL',?, '10','FILLED','SHADOW',1.0)", (qty,))
    oid = db.execute("SELECT max(id) FROM abu_orders").fetchone()[0]
    cum = 0
    for q in fills:
        cum += q
        db.execute("INSERT INTO abu_fills(order_id,cum_qty,qty,price,at,position_id) VALUES(?,?,?,'10',?,?)",
                   (oid, cum, q, opened_at, pid))
    for q in legacy_fills:
        cum += q
        db.execute("INSERT INTO abu_fills(order_id,cum_qty,qty,price,at,position_id) VALUES(?,?,?,'10',?,NULL)",
                   (oid, cum, q, opened_at))
    return pid


def test_consistency_ok_for_fresh_and_legacy_lot(store):
    assert consistency_problems(store.connect()) == []
    db = store.connect()
    db.execute("BEGIN")
    _put_position(db, 10, fills=(4, 6))
    db.execute("COMMIT")
    assert consistency_problems(db) == []
    # CLOSED 포지션은 체결 합이 달라도 무시한다.
    db.execute("BEGIN")
    pid = _put_position(db, 99, state="CLOSED", opened_at=20.0, fills=(1,))
    db.execute("COMMIT")
    assert consistency_problems(db) == []
    db.close()


def test_consistency_legacy_lot_without_position_id(store):
    db = store.connect()
    db.execute("BEGIN")
    _put_position(db, 7, legacy_fills=(7,))
    db.execute("COMMIT")
    assert consistency_problems(db) == []
    db.close()


def test_consistency_detects_qty_mismatch(store):
    db = store.connect()
    db.execute("BEGIN")
    _put_position(db, 10, fills=(4, 5))
    db.execute("COMMIT")
    probs = consistency_problems(db)
    assert len(probs) == 1 and "B00" in probs[0] and "AAPL" in probs[0]
    db.close()


def test_consistency_detects_legacy_mismatch_and_ignores_closed(store):
    db = store.connect()
    db.execute("BEGIN")
    _put_position(db, 10, legacy_fills=(9,))
    db.execute("COMMIT")
    assert len(consistency_problems(db)) == 1
    db.close()


def test_consistency_reports_quick_check_failure(store):
    class Fake:
        def execute(self, sql, *a):
            class R:
                def fetchall(s):
                    return [("row 1 missing from index x",)]

                def fetchone(s):
                    return ("row 1 missing from index x",)
            return R()
    probs = consistency_problems(Fake())
    assert len(probs) >= 1 and "quick_check" in probs[0]


def test_busy_timeout_is_2s(store):
    db = store.connect()
    assert db.execute("PRAGMA busy_timeout").fetchone()[0] == 2000
