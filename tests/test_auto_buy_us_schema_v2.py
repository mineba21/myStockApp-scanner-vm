"""auto_buy_us 저널 abu0002: 새 상태·STOP_EXIT·로트 연결, v1 이관 보존, 거부 조건. 네트워크·운영 DB 없음."""
import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from trading.auto_buy_us import schema
from trading.auto_buy_us.schema import (PRESERVED_TABLES, expected_objects, preservation_digest, schema_status,
                                        structure_diff, upgrade_journal, v2_incompatibilities)


@pytest.fixture(autouse=True)
def _s01_path_known(tmp_path):
    """배포 명령은 S01 저널 경로를 알아야 실행된다 (서비스 .env 와 같은 조건)."""
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("SCANNER_ORDER_JOURNAL_PATH", str(tmp_path / "s01-stop" / "scanner_orders.sqlite3"))
        yield


def conn(p):
    db = sqlite3.connect(p)
    db.execute("PRAGMA foreign_keys=ON")
    return db


@pytest.fixture
def v2(tmp_path):
    p = str(tmp_path / "j.sqlite")
    upgrade_journal(p, allow_create=True)
    return p


def file_sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def version(p):
    db = sqlite3.connect(p)
    try:
        return db.execute("SELECT version_num FROM abu_alembic_version").fetchone()[0]
    finally:
        db.close()


def _signal_decision(db, day="2026-11-02", ticker="AAA", strategy="B00"):
    db.execute("INSERT INTO abu_signals(session_day, scan_log_id, ticker, signal_key, is_first_detection, raw_json, "
               "strategy_version, captured_at) VALUES(?,?,?,?,1,'{}','v',1.0)", (day, 1, ticker, f"{ticker}-k"))
    sid = db.execute("SELECT max(id) FROM abu_signals").fetchone()[0]
    db.execute("INSERT INTO abu_decisions(strategy, session_day, signal_id, ticker, verdict, strategy_version, "
               "created_at) VALUES(?,?,?,?,'BUY','v',1.0)", (strategy, day, sid, ticker))
    return db.execute("SELECT max(id) FROM abu_decisions").fetchone()[0]


def _order(db, decision, state="PLANNED", kind="ENTRY", side="BUY", ticker="AAA", strategy="B00", position=None):
    db.execute("INSERT INTO abu_orders(strategy, side, kind, decision_id, position_id, ticker, qty, limit_price, "
               "state, executor, created_at) VALUES(?,?,?,?,?,?,10,'10.00',?,'SHADOW',1.0)",
               (strategy, side, kind, decision, position, ticker, state))
    return db.execute("SELECT max(id) FROM abu_orders").fetchone()[0]


def _position(db, state="OPEN", ticker="AAA", strategy="B00", replace=0, carry=0):
    db.execute("INSERT INTO abu_positions(strategy, ticker, qty, entry_price, initial_stop, state, opened_at, "
               "opened_day, session_replace_count, carry_over_count) VALUES(?,?,10,'10','9',?,1.0,'2026-11-02',?,?)",
               (strategy, ticker, state, replace, carry))
    return db.execute("SELECT max(id) FROM abu_positions").fetchone()[0]


# ── 새 저널은 v2 ────────────────────────────────────────────────
def test_fresh_journal_is_v2(tmp_path):
    p = str(tmp_path / "j.sqlite")
    assert upgrade_journal(p, allow_create=True) == "abu0002"
    assert schema_status(p)["schema_ready"]
    db = sqlite3.connect(p)
    assert structure_diff(db, version="abu0002") == []
    assert structure_diff(db)                              # 기본값(v1)과는 다르다
    db.close()


def test_expected_objects_default_v1_and_v2_differ():
    v1, v2_ = expected_objects(), expected_objects(version="abu0002")
    assert expected_objects("abu0001") == v1 and v1 != v2_
    assert "abu_positions_closed_no_update" in v2_ and "abu_positions_closed_no_update" not in v1
    assert set(v1) < set(v2_)


def test_v2_accepts_new_states_and_kind(v2):
    db = conn(v2)
    d = _signal_decision(db)
    _order(db, d, state="CANCEL_REQUESTED", ticker="AAA")
    d2 = _signal_decision(db, ticker="BBB")
    _order(db, d2, state="UNKNOWN", ticker="BBB")
    pos = _position(db)
    _order(db, None, state="FILLED", kind="STOP_EXIT", side="SELL", position=pos)
    with pytest.raises(sqlite3.IntegrityError):
        _order(db, None, state="BOGUS", ticker="ZZZ")
    with pytest.raises(sqlite3.IntegrityError):
        _order(db, None, kind="BOGUS", ticker="ZZZ")
    db.close()


def test_v2_open_index_blocks_new_order_while_cancel_requested(v2):
    db = conn(v2)
    d = _signal_decision(db)
    _order(db, d, state="CANCEL_REQUESTED")
    with pytest.raises(sqlite3.IntegrityError):
        _order(db, d, state="PLANNED")
    db.close()
    db = conn(v2)
    d = _signal_decision(db, ticker="BBB")
    _order(db, d, state="UNKNOWN", ticker="BBB")
    with pytest.raises(sqlite3.IntegrityError):
        _order(db, d, state="WORKING", ticker="BBB")
    db.close()


def test_v2_cancelled_order_is_immutable_but_open_is_not(v2):
    db = conn(v2)
    d = _signal_decision(db)
    oid = _order(db, d, state="CANCEL_REQUESTED")
    db.execute("UPDATE abu_orders SET state='CANCELLED', ended_at=2.0 WHERE id=?", (oid,))     # 열린 상태는 변경 가능
    with pytest.raises(sqlite3.IntegrityError, match="abu immutable"):
        db.execute("UPDATE abu_orders SET qty=1 WHERE id=?", (oid,))
    with pytest.raises(sqlite3.IntegrityError, match="abu immutable"):
        db.execute("DELETE FROM abu_orders WHERE id=?", (oid,))
    db.close()


def test_v2_closed_position_rejects_update_and_delete(v2):
    db = conn(v2)
    pid = _position(db)
    db.execute("UPDATE abu_positions SET qty=5 WHERE id=?", (pid,))                           # OPEN 은 변경 가능
    db.execute("UPDATE abu_positions SET state='CLOSED', closed_at=2.0 WHERE id=?", (pid,))
    with pytest.raises(sqlite3.IntegrityError, match="abu immutable"):
        db.execute("UPDATE abu_positions SET qty=1 WHERE id=?", (pid,))
    with pytest.raises(sqlite3.IntegrityError, match="abu immutable"):
        db.execute("DELETE FROM abu_positions WHERE id=?", (pid,))
    db.close()


def test_v2_fills_position_id_nullable(v2):
    db = conn(v2)
    d = _signal_decision(db)
    oid = _order(db, d, state="WORKING")
    pid = _position(db)
    db.execute("INSERT INTO abu_fills(order_id, cum_qty, qty, price, at) VALUES(?,?,?,?,1.0)", (oid, 5, 5, "10"))
    db.execute("INSERT INTO abu_fills(order_id, cum_qty, qty, price, at, position_id) VALUES(?,?,?,?,1.0,?)",
               (oid, 10, 5, "10", pid))
    assert [r[0] for r in db.execute("SELECT position_id FROM abu_fills ORDER BY cum_qty")] == [None, pid]
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO abu_fills(order_id, cum_qty, qty, price, at, position_id) VALUES(?,?,?,?,1.0,999)",
                   (oid, 11, 1, "10"))
    db.close()


# ── v1 → v2 이관 ────────────────────────────────────────────────
def make_v1_journal(tmp_path, seed=None, name="v1.sqlite"):
    p = str(tmp_path / name)
    assert upgrade_journal(p, allow_create=True, revision="abu0001") == "abu0001"
    if seed:
        db = conn(p)
        seed(db)
        db.commit()
        db.close()
    return p


def seed_history(db):
    d = _signal_decision(db)
    pos = _position(db, state="CLOSED")
    db.execute("UPDATE abu_positions SET closed_at=3.0, exit_reason='STOP', exit_price='9' WHERE id=?", (pos,))
    buy = _order(db, d, state="FILLED")
    sell = _order(db, None, state="FILLED", kind="ORIGINAL", side="SELL", position=pos)
    _order(db, d, state="CANCELLED", kind="REPLACE")
    db.execute("INSERT INTO abu_fills VALUES(?,10,10,'10',1.0,NULL,'m','b')", (buy,))
    db.execute("INSERT INTO abu_fills VALUES(?,10,10,'9',2.0,NULL,'m','b')", (sell,))
    db.execute("INSERT INTO abu_order_events VALUES(?,1,NULL,'PLANNED',1.0,'{}')", (buy,))
    db.execute("INSERT INTO abu_sleeves VALUES('B00','10000','{}','9900','-100',1.0)")
    db.execute("INSERT INTO abu_daily_perf VALUES('B00','2026-11-02','9900','9900','0',0,1,1,'COMPLETE',1.0)")
    # 마지막 id 를 지워 AUTOINCREMENT 값이 max(id) 보다 커지게 한다 (열린 상태 행만 삭제 가능)
    tmp = _order(db, d, state="PLANNED", ticker="TMP")
    db.execute("DELETE FROM abu_orders WHERE id=?", (tmp,))


def digest_rows(p):
    db = sqlite3.connect(p)
    try:
        return preservation_digest(db)
    finally:
        db.close()


def sqlite_sequence(p):
    db = sqlite3.connect(p)
    try:
        return sorted(db.execute("SELECT name, seq FROM sqlite_sequence"))
    finally:
        db.close()


def test_v1_to_v2_preserves_history(tmp_path):
    p = make_v1_journal(tmp_path, seed_history)
    before, seq = digest_rows(p), sqlite_sequence(p)
    assert set(before) == set(PRESERVED_TABLES) and before["abu_orders"][0] == 3 and before["abu_fills"][0] == 2
    assert dict(seq)["abu_orders"] == 4
    assert upgrade_journal(p) == "abu0002"
    assert digest_rows(p) == before and sqlite_sequence(p) == seq
    assert schema_status(p)["schema_ready"]
    db = sqlite3.connect(p)
    assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    assert [r[0] for r in db.execute("SELECT position_id FROM abu_fills")] == [None, None]
    db.close()


def seed_sell_working(db):
    d = _signal_decision(db)
    pos = _position(db)
    _order(db, d, state="FILLED")
    _order(db, None, state="WORKING", kind="ORIGINAL", side="SELL", position=pos)


def seed_exiting(db):
    _position(db, state="EXITING")


def seed_replaced(db):
    _position(db, state="OPEN", replace=1)


def seed_carry(db):
    _position(db, state="NEEDS_REVIEW", carry=2)


def seed_buy_working(db):
    _order(db, _signal_decision(db), state="WORKING")


def seed_close_failed(db):
    db.execute("INSERT INTO abu_runtime VALUES('close_failed', '\"2026-11-02\"')")


@pytest.mark.parametrize("seed,code", [
    (seed_sell_working, "OPEN_SELL_ORDERS"), (seed_exiting, "INCOMPATIBLE_POSITION_EXITING"),
    (seed_replaced, "INCOMPATIBLE_POSITION_SELL_HISTORY"), (seed_carry, "INCOMPATIBLE_POSITION_SELL_HISTORY"),
    (seed_buy_working, "OPEN_BUY_WORKING"), (seed_close_failed, "CLOSE_INCOMPLETE")])
def test_v1_incompatible_refused_and_unchanged(tmp_path, seed, code):
    p = make_v1_journal(tmp_path, seed)
    h = file_sha(p)
    db = sqlite3.connect(p)
    assert code in v2_incompatibilities(db)
    db.close()
    with pytest.raises(ValueError, match=code):
        upgrade_journal(p)
    assert file_sha(p) == h and version(p) == "abu0001"


def test_revision_guard_itself_rolls_back(tmp_path, monkeypatch):
    """upgrade_journal 의 사전 검사를 우회해도 리비전 안의 거부 조건이 막고 전체를 되돌린다."""
    p = make_v1_journal(tmp_path, seed_exiting)
    h = file_sha(p)
    monkeypatch.setattr(schema, "_preflight_existing", lambda path: None)
    with pytest.raises(Exception, match="INCOMPATIBLE_POSITION_EXITING"):
        upgrade_journal(p)
    assert file_sha(p) == h and version(p) == "abu0001"


def test_v1_planned_buy_open_and_needs_review_positions_are_allowed(tmp_path):
    def seed(db):
        d = _signal_decision(db)
        _order(db, d, state="PLANNED")
        _position(db, state="OPEN", ticker="BBB")
        _position(db, state="NEEDS_REVIEW", ticker="CCC")
    p = make_v1_journal(tmp_path, seed)
    before = digest_rows(p)
    assert upgrade_journal(p) == "abu0002"
    assert digest_rows(p) == before


def test_v2_removes_obsolete_runtime_keys(tmp_path):
    def seed(db):
        for k in ("lease", "lease_seq", "api_budget", "notify_inflight", "closed_day", "heartbeat", "exchanges"):
            db.execute("INSERT INTO abu_runtime VALUES(?,?)", (k, json.dumps(1)))
        db.execute("INSERT INTO abu_runtime VALUES('close_failed','null')")     # JSON null 은 거부 조건이 아니다
    p = make_v1_journal(tmp_path, seed)
    assert upgrade_journal(p) == "abu0002"
    db = sqlite3.connect(p)
    keys = {r[0] for r in db.execute("SELECT key FROM abu_runtime")}
    db.close()
    assert keys == {"heartbeat", "exchanges"}            # JSON null 인 close_failed 도 지운다


def test_digest_mismatch_rolls_back(tmp_path, monkeypatch):
    p = make_v1_journal(tmp_path, seed_history)
    h = file_sha(p)
    real, calls = schema.preservation_digest, []      # 리비전은 upgrade 때마다 새로 import 되어 이 값을 가져간다

    def fake(db):
        out = real(db)
        calls.append(1)
        if len(calls) == 2:
            out["abu_orders"] = (out["abu_orders"][0], "tampered")
        return out
    monkeypatch.setattr(schema, "preservation_digest", fake)
    with pytest.raises(Exception, match="해시"):
        upgrade_journal(p)
    assert len(calls) == 2 and file_sha(p) == h and version(p) == "abu0001"


def test_direct_upgrade_refuses_fk_violation(tmp_path):
    p = make_v1_journal(tmp_path)
    db = sqlite3.connect(p)
    db.execute("INSERT INTO abu_order_events VALUES(999,1,NULL,'PLANNED',1.0,'{}')")   # foreign_keys=OFF(기본)
    db.commit()
    db.close()
    h = file_sha(p)
    with pytest.raises(ValueError, match="외래키"):
        upgrade_journal(p)
    assert file_sha(p) == h


def test_direct_upgrade_refuses_corrupt_file(tmp_path):
    p = tmp_path / "bad.sqlite"
    p.write_bytes(b"this is not a database" * 50)
    p.chmod(0o600)
    with pytest.raises(ValueError):
        upgrade_journal(str(p))


def test_v2_rerun_is_idempotent(v2):
    assert upgrade_journal(v2) == "abu0002"


def test_migration_connection_only_turns_foreign_keys_off(tmp_path, monkeypatch):
    p = make_v1_journal(tmp_path, seed_history)
    seen = []
    real = schema.preservation_digest

    def spy(db):
        seen.append(db.execute("PRAGMA foreign_keys").fetchone()[0])
        return real(db)
    monkeypatch.setattr(schema, "preservation_digest", spy)
    assert upgrade_journal(p) == "abu0002"
    assert seen == [0, 0]                                  # 마이그레이션 연결은 OFF
    from trading.auto_buy_us.store import Store
    rt = Store(p).connect()                                # 런타임 연결은 ON
    try:
        assert rt.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    finally:
        rt.close()
    assert "defer_foreign_keys" not in (Path(schema.MIGRATIONS_DIR) / "env.py").read_text()


# ── 배포 스크립트 ───────────────────────────────────────────────
def run_script(*args):
    from scripts.auto_buy_us_journal_migrate import main
    return main(list(args))


def test_migrate_script_v1_to_v2_ok(tmp_path, capsys):
    p = make_v1_journal(tmp_path, seed_history)
    before = digest_rows(p)
    assert run_script("--journal", p, "--backup-dir", str(tmp_path / "bk")) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["result"] == "OK" and out["schema_version"] == "abu0002"
    rep = json.loads(Path(out["report_file"]).read_text())
    assert rep["result"] == "OK" and rep["problems"] == []
    assert digest_rows(p) == before and schema_status(p)["schema_ready"]
    assert list((tmp_path / "bk").glob("*.sqlite3"))


def test_migrate_script_check_reports_incompatibility_exit2(tmp_path, capsys):
    p = make_v1_journal(tmp_path, seed_buy_working)
    h = file_sha(p)
    assert run_script("--journal", p, "--backup-dir", str(tmp_path / "bk"), "--check") == 2
    assert "OPEN_BUY_WORKING" in capsys.readouterr().err
    assert run_script("--journal", p, "--backup-dir", str(tmp_path / "bk")) == 2
    assert file_sha(p) == h and not (tmp_path / "bk").exists()


def test_migrate_script_check_ok_on_clean_v1_does_not_change(tmp_path):
    p = make_v1_journal(tmp_path, seed_history)
    h = file_sha(p)
    assert run_script("--journal", p, "--backup-dir", str(tmp_path / "bk"), "--check") == 0
    assert file_sha(p) == h


def test_migrate_script_reports_changed_retained_runtime_key(tmp_path, monkeypatch):
    import scripts.auto_buy_us_journal_migrate as m

    def seed(db):
        db.execute("INSERT INTO abu_runtime VALUES('heartbeat','1.0')")
        db.execute("INSERT INTO abu_runtime VALUES('lease','{}')")
    p = make_v1_journal(tmp_path, seed)
    real, calls = m.runtime_digest, []

    def fake(db):
        calls.append(1)
        out = real(db)
        return (out[0], "tampered") if len(calls) == 2 else out
    monkeypatch.setattr(m, "runtime_digest", fake)
    assert run_script("--journal", p, "--backup-dir", str(tmp_path / "bk")) == 4
    # 정상 실행은 유지 키가 같다
    monkeypatch.undo()
    p2 = make_v1_journal(tmp_path, seed, name="v1b.sqlite")
    assert run_script("--journal", p2, "--backup-dir", str(tmp_path / "bk2")) == 0


def test_migrate_script_reports_nonnull_fill_position_id(tmp_path, monkeypatch):
    import scripts.auto_buy_us_journal_migrate as m
    p = make_v1_journal(tmp_path, seed_history)
    real = m.upgrade_journal

    def bad(path, **kw):
        out = real(path, **kw)
        db = sqlite3.connect(path)
        db.execute("DROP TRIGGER abu_fills_no_update")
        db.execute("UPDATE abu_fills SET position_id=1 WHERE rowid=1")
        db.commit()
        db.close()
        return out
    monkeypatch.setattr(m, "upgrade_journal", bad)
    assert run_script("--journal", p, "--backup-dir", str(tmp_path / "bk")) == 4
    reports = list((tmp_path / "bk").glob("auto_buy_us_migrate-*.json"))
    assert reports and "position_id 가 NULL 이 아닙니다" in reports[0].read_text()


def test_migrate_script_rerun_on_v2_allows_fill_position_id(tmp_path, v2):
    db = conn(v2)
    d = _signal_decision(db)
    oid = _order(db, d, state="WORKING")
    pid = _position(db)
    db.execute("INSERT INTO abu_fills(order_id, cum_qty, qty, price, at, position_id) VALUES(?,?,?,?,1.0,?)",
               (oid, 10, 10, "10", pid))
    db.commit()
    db.close()
    assert run_script("--journal", v2, "--backup-dir", str(tmp_path / "bk")) == 0


@pytest.mark.parametrize("target", ["secure_files", "schema_status"])
def test_migrate_script_post_commit_failure_is_exit4_with_backup(tmp_path, monkeypatch, capsys, target):
    """커밋 뒤 단계(권한 정리·스키마 검증) 실패는 롤백 불가 — exit 4 + 백업 경로·복원 안내 (exit 3 아님)."""
    p = make_v1_journal(tmp_path, seed_history)

    def boom(*a, **k):
        raise OSError("post-commit boom")
    monkeypatch.setattr(schema, target, boom)
    assert run_script("--journal", p, "--backup-dir", str(tmp_path / "bk")) == 4
    err = capsys.readouterr().err
    assert "백업" in err and "복원" in err and "롤백 불가" in err
    backups = list((tmp_path / "bk").glob("*.sqlite3"))
    assert backups and str(backups[0]) in err
    assert "트랜잭션 롤백, 저널 원본 유지" not in err
    reports = list((tmp_path / "bk").glob("auto_buy_us_migrate-*.json"))
    assert reports and json.loads(reports[0].read_text())["result"] == "FAILED_VERIFY"
