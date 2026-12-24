"""Codex 리뷰(1a17bf1) P1 2건·P3 종료 코드: 자동매수가 S01·ETF 저널과 그 백업을 지우거나 덮어쓰지 않는다."""
from __future__ import annotations

import os
import sqlite3

import pytest

from scripts import auto_buy_us_journal_migrate as mig
from trading.auto_buy_us.schema import preflight_problems, upgrade_journal
from trading.auto_buy_us.settings import Settings
from trading.auto_buy_us.worker import LockFileRefused, WorkerLock


@pytest.fixture(autouse=True)
def _s01_path_known(tmp_path):
    """배포 명령은 S01 저널 경로를 알아야 실행된다 (서비스 .env 와 같은 조건)."""
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("SCANNER_ORDER_JOURNAL_PATH", str(tmp_path / "s01-stop" / "scanner_orders.sqlite3"))
        yield


def _s01(path):
    """주문 기록이 들어 있는 S01 저널 대역."""
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE orders(id INTEGER)")
    db.execute("INSERT INTO orders VALUES(1)")
    db.commit()
    db.close()
    os.chmod(path, 0o600)
    return path.read_bytes()


def _new_journal(folder, name="buy.sqlite3"):
    folder.mkdir(exist_ok=True)
    upgrade_journal(str(folder / name), allow_create=True)
    return folder / name


def _env(monkeypatch, journal, s01=None, allocation=None):
    monkeypatch.setenv("AUTO_BUY_US_RT_MODE", "SHADOW")
    monkeypatch.setenv("AUTO_BUY_US_RT_JOURNAL_PATH", str(journal))
    if s01 is not None:
        monkeypatch.setenv("SCANNER_ORDER_JOURNAL_PATH", str(s01))
    if allocation is not None:
        monkeypatch.setenv("ALLOCATION_JOURNAL_PATH", str(allocation))


# ── 경로 충돌: SHADOW 와 Migration 이 같은 기준으로 거부한다 ───────────────
@pytest.mark.parametrize("own,other", [("j", "j.lock"), ("j", "j-wal"), ("j", "j-shm"), ("j", "j-journal"),
                                       ("j-wal", "j"), ("j-shm", "j"), ("j-journal", "j")])
@pytest.mark.parametrize("which", ["s01", "allocation"])
def test_side_file_collision_blocks_shadow_and_migration(tmp_path, monkeypatch, own, other, which):
    before = _s01(tmp_path / other)
    _env(monkeypatch, tmp_path / own, **{which: tmp_path / other})
    s = Settings.from_env()
    assert s.mode == "OFF" and "겹" in s.mode_block
    assert preflight_problems(str(tmp_path / own))
    with pytest.raises(ValueError):
        upgrade_journal(str(tmp_path / own), allow_create=True)
    assert (tmp_path / other).read_bytes() == before


@pytest.mark.parametrize("link", ["symlink", "hardlink", "dir_symlink"])
def test_lock_linked_to_s01_journal_is_detected(tmp_path, monkeypatch, link):
    real = tmp_path / "real"
    real.mkdir()
    s01 = real / "orders.lock"
    before = _s01(s01)
    folder = tmp_path / "buy"
    if link == "dir_symlink":
        folder.symlink_to(real)
    else:
        folder.mkdir()
        (os.symlink if link == "symlink" else os.link)(s01, folder / "orders.lock")
    _env(monkeypatch, folder / "orders", s01=s01)
    assert Settings.from_env().mode == "OFF" and preflight_problems(str(folder / "orders"))
    assert s01.read_bytes() == before


def test_distinct_paths_stay_shadow(tmp_path, monkeypatch):
    _s01(tmp_path / "scanner_orders.sqlite3")
    _env(monkeypatch, tmp_path / "auto_buy_us_shadow.sqlite3", s01=tmp_path / "scanner_orders.sqlite3",
         allocation=tmp_path / "allocation.sqlite3")
    assert Settings.from_env().mode == "SHADOW"


@pytest.mark.parametrize("content", [None, b"PID 1\n", b"12 34.5\nmore", b"x"])
def test_worker_lock_never_truncates_a_file_it_did_not_write(tmp_path, content):
    """환경변수로 알 수 없는 파일이라도 잠금 파일 형식이 아니면 내용을 지우지 않는다."""
    lock = tmp_path / "orders.lock"
    before = _s01(lock) if content is None else content
    lock.write_bytes(before)
    lock.chmod(0o600)
    with pytest.raises(LockFileRefused):
        WorkerLock(str(tmp_path / "orders")).try_acquire()
    assert lock.read_bytes() == before


def test_worker_lock_reuses_its_own_file(tmp_path):
    a = WorkerLock(str(tmp_path / "j"))
    assert a.try_acquire()
    a.close()
    b = WorkerLock(str(tmp_path / "j"))
    assert b.try_acquire()
    b.close()


# ── 백업: 전용 폴더·식별 이름·배타 생성·자동 삭제 없음 ────────────────────
def _seed_s01_backups(folder, stem="orders", n=30):
    folder.mkdir()
    for i in range(n):
        (folder / f"{stem}-202601{i + 1:02d}T000000.sqlite3").write_text("S01")
    return {p.name: p.read_text() for p in folder.iterdir()}


@pytest.mark.parametrize("extra", [["--check"], []])
def test_shared_backup_folder_is_refused_and_s01_backups_survive(tmp_path, capsys, extra):
    j = _new_journal(tmp_path / "buy", "orders.sqlite3")
    before, own = _seed_s01_backups(tmp_path / "bk"), j.read_bytes()
    assert mig.main(["--journal", str(j), "--backup-dir", str(tmp_path / "bk"), *extra]) == 2
    assert "전용" in capsys.readouterr().err
    assert {p.name: p.read_text() for p in (tmp_path / "bk").iterdir()} == before and j.read_bytes() == own


def test_dedicated_subfolder_backups_are_identifiable_and_never_pruned(tmp_path):
    j = _new_journal(tmp_path / "buy", "orders.sqlite3")
    before = _seed_s01_backups(tmp_path / "bk")
    dest = tmp_path / "bk" / "auto_buy_us"
    for _ in range(33):
        mig.backup(str(j), str(dest))
    own = list(dest.iterdir())
    assert len(own) == 33 and all(p.name.startswith("auto_buy_us-orders-") for p in own)
    assert all(p.stat().st_mode & 0o777 == 0o600 for p in own)
    assert {p.name: p.read_text() for p in (tmp_path / "bk").glob("*.sqlite3")} == before
    assert sqlite3.connect(own[0]).execute("SELECT version_num FROM abu_alembic_version").fetchone() == ("abu0002",)


def test_backup_never_overwrites_an_existing_file(tmp_path, monkeypatch):
    from scripts import auto_buy_us_journal_backup as bk
    j = _new_journal(tmp_path / "buy")
    monkeypatch.setattr(bk, "_stamp", lambda: "20261224T000000-000000001")
    first = bk.backup(str(j), str(tmp_path / "bk"))
    data = first.read_bytes()
    with pytest.raises(OSError):
        bk.backup(str(j), str(tmp_path / "bk"))
    assert first.read_bytes() == data and [first] == list((tmp_path / "bk").iterdir())


@pytest.mark.parametrize("case", ["symlink", "s01_folder", "lock_path", "file"])
def test_unsafe_backup_folder_is_refused(tmp_path, monkeypatch, capsys, case):
    j = _new_journal(tmp_path / "buy")
    s01 = tmp_path / "stop" / "orders.sqlite3"
    s01.parent.mkdir()
    before = _s01(s01)
    monkeypatch.setenv("SCANNER_ORDER_JOURNAL_PATH", str(s01))
    dest = {"s01_folder": s01.parent, "lock_path": tmp_path / "buy" / "buy.sqlite3.lock"}.get(case, tmp_path / "bk")
    if case == "symlink":
        dest.symlink_to(s01.parent)
    if case == "file":
        dest.write_text("x")
    for extra in (["--check"], []):
        assert mig.main(["--journal", str(j), "--backup-dir", str(dest), *extra]) == 2
    assert s01.read_bytes() == before and [p.name for p in s01.parent.iterdir()] == ["orders.sqlite3"]
    assert case != "lock_path" or not dest.exists()


# ── 종료 코드: 커밋 전 실패는 모두 2, 원본과 기존 백업 그대로 ───────────────
@pytest.mark.parametrize("target,exc", [
    ("backup", sqlite3.OperationalError("database or disk is full")), ("backup", OSError(28, "No space left")),
    ("backup", SystemExit("백업 무결성 검사 실패")), ("snapshot", sqlite3.DatabaseError("malformed")),
    ("preservation_digest", sqlite3.OperationalError("no such column: qty"))])
def test_failure_before_commit_is_exit_2_and_keeps_everything(tmp_path, monkeypatch, capsys, target, exc):
    j = _new_journal(tmp_path / "buy")
    assert mig.main(["--journal", str(j), "--backup-dir", str(tmp_path / "bk")]) == 0
    own = j.read_bytes()
    before = {p.name: p.read_bytes() for p in (tmp_path / "bk").iterdir()}
    capsys.readouterr()

    def boom(*a, **k):
        raise exc
    monkeypatch.setattr(mig, target, boom)
    assert mig.main(["--journal", str(j), "--backup-dir", str(tmp_path / "bk")]) == 2
    assert "[중단]" in capsys.readouterr().err
    assert j.read_bytes() == own and {p.name: p.read_bytes() for p in (tmp_path / "bk").iterdir()} == before


def test_failed_copy_leaves_no_partial_backup(tmp_path, monkeypatch):
    from scripts import auto_buy_us_journal_backup as bk
    j = _new_journal(tmp_path / "buy")
    monkeypatch.setattr(bk, "_copy", lambda *a: (_ for _ in ()).throw(sqlite3.OperationalError("disk full")))
    with pytest.raises(sqlite3.OperationalError):
        bk.backup(str(j), str(tmp_path / "bk"))
    assert list((tmp_path / "bk").iterdir()) == []


# ── 2차 리뷰: 검사한 파일과 실제로 여는 파일이 같다 ─────────────────────
@pytest.mark.parametrize("suffix", ["?shadow", "?mode=ro", "#x", "%3Fx"])
def test_migration_opens_exactly_the_checked_path(tmp_path, monkeypatch, suffix):
    """경로의 특수 문자가 접속 URL 로 해석되어 S01 저널에 테이블을 만들지 않는다."""
    s01 = tmp_path / "orders.sqlite3"
    before = _s01(s01)
    monkeypatch.setenv("SCANNER_ORDER_JOURNAL_PATH", str(s01))
    target = str(s01) + suffix
    upgrade_journal(target, allow_create=True)
    assert s01.read_bytes() == before
    assert sqlite3.connect(target).execute("SELECT version_num FROM abu_alembic_version").fetchone() == ("abu0002",)


@pytest.mark.parametrize("case", ["env_same", "other_db", "unversioned"])
def test_backup_command_refuses_a_journal_that_is_not_auto_buy(tmp_path, monkeypatch, capsys, case):
    from scripts import auto_buy_us_journal_backup as bk
    src = tmp_path / "src.sqlite3"
    if case == "unversioned":
        sqlite3.connect(src).close()
        src.write_bytes(b"")
    else:
        _s01(src)
    if case == "env_same":
        monkeypatch.setenv("SCANNER_ORDER_JOURNAL_PATH", str(src))
    assert bk.main(["--src", str(src), "--dest", str(tmp_path / "bk")]) == 2
    assert "[중단]" in capsys.readouterr().err and not (tmp_path / "bk").exists()


def test_backup_command_copies_auto_buy_journal(tmp_path):
    from scripts import auto_buy_us_journal_backup as bk
    j = _new_journal(tmp_path / "buy")
    assert bk.main(["--src", str(j), "--dest", str(tmp_path / "bk")]) == 0
    assert len(list((tmp_path / "bk").iterdir())) == 1


@pytest.mark.parametrize("own,other", [("j", "j"), ("j", "j.lock"), ("j-wal", "j")])
def test_monitor_never_opens_a_conflicting_journal(tmp_path, monkeypatch, own, other):
    from trading.auto_buy_us import monitor, schema
    _s01(tmp_path / other)
    if own != other:
        _s01(tmp_path / own)
    _env(monkeypatch, tmp_path / own, s01=tmp_path / other)

    def refuse(*a, **k):
        raise AssertionError(f"열면 안 되는 저널을 열었습니다: {a[0]}")
    monkeypatch.setattr(schema.sqlite3, "connect", refuse)
    out = monitor.snapshot()
    assert out["mode"] == "OFF" and not out["ready"] and out["mode_block"] and "겹" in out["schema_error"]


@pytest.mark.parametrize("linked", ["own", "s01"])
@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal", ".lock"])
def test_side_files_of_a_symlinked_journal_are_compared(tmp_path, monkeypatch, linked, suffix):
    """SQLite 는 본체 링크를 해석한 이름 옆에 보조 파일을 만든다: 그 이름으로도 비교한다."""
    real, alias = tmp_path / "real.db", tmp_path / "alias.db"
    alias.symlink_to(real)
    other = tmp_path / f"real.db{suffix}"
    _s01(other)
    _s01(real)
    _env(monkeypatch, *((alias, other) if linked == "own" else (other, alias)))
    s = Settings.from_env()
    assert s.mode == "OFF" and "겹" in s.mode_block


def test_refused_lock_file_keeps_its_permissions(tmp_path):
    lock = tmp_path / "j.lock"
    lock.write_text("메모")
    lock.chmod(0o644)
    with pytest.raises(LockFileRefused):
        WorkerLock(str(tmp_path / "j")).try_acquire()
    assert lock.stat().st_mode & 0o777 == 0o644


@pytest.mark.parametrize("tilde", ["own", "s01"])
def test_literal_tilde_folder_cannot_hide_the_s01_journal(tmp_path, monkeypatch, tilde):
    """`~` 는 셸 밖에서 글자 그대로의 폴더로 열릴 수 있다: 검사한 파일과 여는 파일이 달라지지 않게 한다."""
    home, cwd = tmp_path / "home", tmp_path / "app"
    home.mkdir()
    (cwd / "~").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(cwd)
    s01 = cwd / "~" / "orders.sqlite3"
    before = _s01(s01)
    own, other = ("~/orders.sqlite3", s01) if tilde == "own" else (s01, "~/orders.sqlite3")
    _env(monkeypatch, own, s01=other)
    assert Settings.from_env().mode == "OFF" and preflight_problems(str(own))
    with pytest.raises(ValueError):
        upgrade_journal(str(own), allow_create=True)
    from trading.auto_buy_us import monitor
    assert monitor.snapshot()["schema_version"] is None and s01.read_bytes() == before


# ── 최종 리뷰: 보호 대상을 모르면 진행하지 않는다·빈 파일 ──────────────────
@pytest.mark.parametrize("extra", [["--check"], [], ["--allow-create"]])
def test_commands_refuse_when_the_s01_journal_is_unknown(tmp_path, monkeypatch, capsys, extra):
    """서비스 환경변수 없이 실행하면 비교할 S01 경로가 없다: 통과가 아니라 거부다."""
    from scripts import auto_buy_us_journal_backup as bk
    j = _new_journal(tmp_path / "buy")
    monkeypatch.delenv("SCANNER_ORDER_JOURNAL_PATH", raising=False)
    assert mig.main(["--journal", str(j), "--backup-dir", str(tmp_path / "bk"), *extra]) == 2
    assert "SCANNER_ORDER_JOURNAL_PATH" in capsys.readouterr().err
    assert bk.main(["--src", str(j), "--dest", str(tmp_path / "bk")]) == 2
    assert not (tmp_path / "bk").exists()


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal", ".lock"])
def test_journal_named_like_a_side_file_is_refused(tmp_path, monkeypatch, suffix):
    monkeypatch.delenv("SCANNER_ORDER_JOURNAL_PATH", raising=False)
    with pytest.raises(ValueError):
        upgrade_journal(str(tmp_path / f"orders.sqlite3{suffix}"), allow_create=True)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("kind", ["zero_bytes", "no_objects"])
def test_existing_empty_journal_migrates_with_exit_0(tmp_path, monkeypatch, kind):
    monkeypatch.setenv("SCANNER_ORDER_JOURNAL_PATH", str(tmp_path / "stop" / "orders.sqlite3"))
    j = tmp_path / "buy" / "buy.sqlite3"
    j.parent.mkdir()
    j.touch(mode=0o600)
    if kind == "no_objects":
        db = sqlite3.connect(j)
        db.execute("PRAGMA user_version=1")
        db.commit()
        db.close()
    args = ["--journal", str(j), "--backup-dir", str(tmp_path / "bk")]
    assert mig.main([*args, "--check"]) == 0 and mig.main(args) == 0


def test_lost_table_after_migration_is_still_exit_4(tmp_path, monkeypatch):
    """빈 파일 허용이 보존 검사를 약하게 하지 않는다: 있던 표가 사라지거나 달라지면 그대로 4 다."""
    monkeypatch.setenv("SCANNER_ORDER_JOURNAL_PATH", str(tmp_path / "stop" / "orders.sqlite3"))
    j = _new_journal(tmp_path / "buy")
    real, n = mig.preservation_digest, {"n": 0}

    def digest(*a, **k):
        n["n"] += 1
        out = real(*a, **k)
        if n["n"] > 1:
            out.pop(sorted(out)[0])
        return out
    monkeypatch.setattr(mig, "preservation_digest", digest)
    assert mig.main(["--journal", str(j), "--backup-dir", str(tmp_path / "bk")]) == 4


# ── 경로 변형: --check·실제 실행·직접 호출이 같은 판정을 하고 아무 파일도 바꾸지 않는다 ─────
def _tree(root):
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


@pytest.mark.parametrize("owner", ["foreign", "s01"])
@pytest.mark.parametrize("spelling", ["~/db.sqlite3", "./~/db.sqlite3", ".//~/./db.sqlite3", "{cwd}/db.sqlite3-wal",
                                      "{cwd}/db.sqlite3-wal/.", "{cwd}/x/../db.sqlite3-shm/", "{cwd}/db.sqlite3.lock/x/..",
                                      "{cwd}/db.sqlite3 ", " {cwd}/db.sqlite3", "{cwd}/db.sqlite3 /.", "{cwd}/db.sqlite3/",
                                      "{cwd}/./db.sqlite3", "{cwd}/x/../db.sqlite3", "/{cwd}/db.sqlite3", "db.sqlite3"])
def test_respelled_path_is_refused_the_same_way_by_every_entry_point(tmp_path, monkeypatch, capsys, owner, spelling):
    home, cwd = tmp_path / "home", tmp_path / "app"
    home.mkdir()
    for d in ("~", "x"):
        (cwd / d).mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(cwd)
    for real in (cwd / "~" / "db.sqlite3", cwd / "db.sqlite3"):
        _s01(real)
    s01 = (cwd / "~" / "db.sqlite3" if "~" in spelling else cwd / "db.sqlite3") if owner == "s01" else tmp_path / "s01.sqlite3"
    monkeypatch.setenv("SCANNER_ORDER_JOURNAL_PATH", str(s01))
    path, before = spelling.format(cwd=cwd), _tree(tmp_path)
    args = ["--journal", path, "--backup-dir", str(tmp_path / "bk"), "--allow-create"]
    assert mig.main([*args, "--check"]) == 2
    reason = capsys.readouterr().err
    assert mig.main(args) == 2 and capsys.readouterr().err == reason
    with pytest.raises(ValueError) as exc:
        upgrade_journal(path, allow_create=True)
    assert str(exc.value) in reason
    assert _tree(tmp_path) == before


@pytest.mark.parametrize("spelling", ["{d}/buy.sqlite3", "{d}/my buy$US.sqlite3", "{d}/매수.sqlite3"])
def test_normal_absolute_paths_still_migrate(tmp_path, spelling):
    (tmp_path / "buy").mkdir()
    path = spelling.format(d=tmp_path / "buy")
    args = ["--journal", path, "--backup-dir", str(tmp_path / "bk"), "--allow-create"]
    assert mig.main([*args, "--check"]) == 0 and mig.main(args) == 0 and mig.main(args) == 0
    assert upgrade_journal(path) == "abu0002"


# ── 공통 경로 기준: 표기를 어떻게 바꿔도 모든 진입점의 판정이 같다 ──────────────
def _verdicts(path, backup, capsys):
    """(--check, 실제 실행, 직접 호출) 결과. 거부는 사유 문구, 통과는 None."""
    out = []
    for extra in (["--check"], []):
        code = mig.main(["--journal", path, "--backup-dir", str(backup), "--allow-create", *extra])
        err = capsys.readouterr().err
        assert code in (0, 2), (path, code, err)          # 경로 문제를 3·4 로 미루지 않는다
        out.append(err.strip().removeprefix("[중단] ") if code else None)
    try:
        upgrade_journal(path, allow_create=True)
        out.append(None)
    except ValueError as exc:
        out.append(str(exc))
    return out


@pytest.mark.parametrize("name,allowed", [
    ("buy.sqlite3", True), ("buy$US.sqlite3", True), ("my buy.sqlite3", True), ("매수.sqlite3", True), ("~buy.sqlite3", True),
    ("buy.sqlite3 ", False), (" buy.sqlite3", False), ("buy.sqlite3\t", False), ("buy.sqlite3\u3000", False),
    ("buy\n.sqlite3", False), ("buy.sqlite3-wal", False), ("buy.sqlite3.lock", False)])
def test_every_spelling_of_a_path_gets_one_verdict(tmp_path, monkeypatch, capsys, name, allowed):
    from trading.auto_buy_us.schema import schema_status
    for n, (prefix, suffix) in enumerate((p, s) for p in ("{d}/", "{d}/./", "{d}/x/../", "", "./")
                                         for s in ("", "/", "/.", "//./", "/x/..")):
        d = tmp_path / str(n) / "data"
        (d / "x").mkdir(parents=True)
        monkeypatch.chdir(d)
        path, before = prefix.format(d=d) + name + suffix, _tree(d)
        got = _verdicts(path, tmp_path / str(n) / "bk", capsys)
        assert len(set(got)) == 1, (path, got)
        if allowed and (prefix, suffix) == ("{d}/", ""):          # 정리된 절대경로만 허용한다
            assert got[0] is None, (path, got)
            assert {k.split("-")[0] for k in _tree(d)} == {name} and schema_status(str(d / name))["schema_ready"]
        else:
            assert got[0], path
            assert _tree(d) == before and not (tmp_path / str(n) / "bk").exists()
            _env(monkeypatch, path)
            if path == path.strip():                      # 앞뒤 공백은 앱이 .env 를 읽을 때 이미 지운다
                assert Settings.from_env().mode == "OFF" and not schema_status(path)["schema_ready"]


@pytest.mark.parametrize("case", ["missing", "nested_missing", "file", "read_only", "target_is_folder"])
def test_new_journal_needs_a_usable_parent_folder(tmp_path, capsys, case):
    """`--check` 가 통과한 뒤 실제 실행이 폴더 때문에 실패하지 않는다. 폴더를 대신 만들지도 않는다."""
    parent = tmp_path / "data"
    if case == "nested_missing":
        parent = parent / "a" / "b"
    elif case == "file":
        parent.write_text("x")
    elif case == "read_only":
        parent.mkdir(mode=0o500)
        if os.access(parent, os.W_OK):
            pytest.skip("root 는 권한 검사를 받지 않는다")
    elif case == "target_is_folder":
        (parent / "buy.sqlite3").mkdir(parents=True)
    before = sorted(str(p) for p in tmp_path.rglob("*"))
    got = _verdicts(str(parent / "buy.sqlite3"), tmp_path / "bk", capsys)
    assert got[0] and len(set(got)) == 1
    assert sorted(str(p) for p in tmp_path.rglob("*")) == before
