"""Migration `--check` 와 실제 실행·직접 upgrade_journal 의 판정이 같다 (Codex rev4 P2): 같은 코드, 같은 사유."""
import os
import sqlite3

import pytest

from scripts.auto_buy_us_journal_migrate import main
from tests.test_auto_buy_us_schema_v2 import make_v1_journal, seed_exiting
from trading.auto_buy_us.schema import preflight_problems, upgrade_journal


@pytest.fixture(autouse=True)
def _s01_path_known(tmp_path):
    """배포 명령은 S01 저널 경로를 알아야 실행된다 (서비스 .env 와 같은 조건)."""
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("SCANNER_ORDER_JOURNAL_PATH", str(tmp_path / "s01-stop" / "scanner_orders.sqlite3"))
        yield


def _fk(tmp_path):
    p = str(tmp_path / "fk.sqlite")
    upgrade_journal(p, allow_create=True)
    db = sqlite3.connect(p)
    db.execute("INSERT INTO abu_order_events(order_id, seq, at, from_state, to_state, evidence_json) "
               "VALUES(999, 1, 1.0, NULL, 'PLANNED', '{}')")
    db.commit()
    db.close()
    return p


def _incompatible(tmp_path):
    return make_v1_journal(tmp_path, seed_exiting)


def _wide_permission(tmp_path):
    p = str(tmp_path / "wide.sqlite")
    upgrade_journal(p, allow_create=True)
    os.chmod(p, 0o644)
    return p


def _symlink(tmp_path):
    real = str(tmp_path / "real.sqlite")
    upgrade_journal(real, allow_create=True)
    link = tmp_path / "link.sqlite"
    link.symlink_to(real)
    return str(link)


def _corrupt(tmp_path):
    p = tmp_path / "bad.sqlite"
    p.write_bytes(b"this is not a database" * 50)
    p.chmod(0o600)
    return str(p)


def _foreign_object(tmp_path):
    p = str(tmp_path / "foreign.sqlite")
    upgrade_journal(p, allow_create=True)
    db = sqlite3.connect(p)
    db.execute("CREATE TABLE other_app(x)")
    db.commit()
    db.close()
    return p


def _v2_altered(tmp_path, name, *stmts):
    """정상 abu0002 저널을 만든 뒤 구조만 바꾼다 (버전 표시는 abu0002 그대로)."""
    p = str(tmp_path / name)
    upgrade_journal(p, allow_create=True)
    db = sqlite3.connect(p)
    for stmt in stmts:
        db.execute(stmt)
    db.commit()
    db.close()
    return p


def _v2_missing_index(tmp_path):       # Codex 재리뷰 재현: 필수 인덱스 누락 (--check 0 · 실행 4 로 엇갈렸음)
    return _v2_altered(tmp_path, "v2_missing_index.sqlite", "DROP INDEX abu_signals_key_day")


def _v2_index_mismatch(tmp_path):      # 같은 이름, 다른 정의
    return _v2_altered(tmp_path, "v2_index_mismatch.sqlite", "DROP INDEX abu_signals_key_day",
                       "CREATE INDEX abu_signals_key_day ON abu_signals(session_day)")


def _v2_unexpected_object(tmp_path):   # 기대에 없는 abu_ 객체
    return _v2_altered(tmp_path, "v2_unexpected.sqlite", "CREATE INDEX abu_extra_idx ON abu_signals(session_day)")


V2_STRUCTURE = {_v2_missing_index: "없음: abu_signals_key_day", _v2_index_mismatch: "정의 다름: abu_signals_key_day",
                _v2_unexpected_object: "예상 밖 객체: abu_extra_idx"}
CASES = [_fk, _incompatible, _wide_permission, _symlink, _corrupt, _foreign_object, *V2_STRUCTURE]


def _forbid_backup_and_upgrade(monkeypatch):
    """거부 사례에서는 백업도 Alembic upgrade 도 불리면 안 된다."""
    import alembic.command

    import scripts.auto_buy_us_journal_migrate as mig

    def boom(*a, **k):
        raise AssertionError("사전 거부 사례에서 백업·Migration 이 실행됨")
    monkeypatch.setattr(mig, "backup", boom)
    monkeypatch.setattr(alembic.command, "upgrade", boom)


@pytest.mark.parametrize("make", CASES)
def test_check_run_and_direct_upgrade_refuse_with_same_reason(make, tmp_path, capsys, monkeypatch):
    p = make(tmp_path)
    target = os.path.realpath(p)
    before = open(target, "rb").read()
    bk = str(tmp_path / "bk")
    _forbid_backup_and_upgrade(monkeypatch)
    assert main(["--journal", p, "--backup-dir", bk, "--check"]) == 2
    check_msg = capsys.readouterr().err.strip()
    assert main(["--journal", p, "--backup-dir", bk]) == 2
    run_msg = capsys.readouterr().err.strip()
    with pytest.raises(ValueError) as exc:
        upgrade_journal(p)
    problems = preflight_problems(p)
    assert problems and check_msg == run_msg == f"[중단] {'; '.join(problems)}" and str(exc.value) == "; ".join(problems)
    assert open(target, "rb").read() == before                  # 셋 다 원본을 바꾸지 않는다
    assert not os.path.exists(bk)                               # 백업·보고서 파일도 만들지 않는다


@pytest.mark.parametrize("make", list(V2_STRUCTURE))
def test_v2_structure_mismatch_reason_names_object(make, tmp_path):
    """abu0002 로 표시된 저널은 기대 v2 구조(structure_diff)와 비교해 구체적 사유로 거부한다."""
    problems = preflight_problems(make(tmp_path))
    assert len(problems) == 1 and V2_STRUCTURE[make] in problems[0] and "abu0002" in problems[0]


def _clean_v2(tmp_path):
    p = str(tmp_path / "clean_v2.sqlite")
    upgrade_journal(p, allow_create=True)
    return p


@pytest.mark.parametrize("make", [make_v1_journal, _clean_v2])   # abu0001 → abu0002 이관, abu0002 멱등
def test_check_run_and_direct_upgrade_all_accept_clean_journal(make, tmp_path):
    p = make(tmp_path)
    assert preflight_problems(p) == []
    assert main(["--journal", p, "--backup-dir", str(tmp_path / "bk"), "--check"]) == 0
    assert main(["--journal", p, "--backup-dir", str(tmp_path / "bk")]) == 0
    assert upgrade_journal(p) == "abu0002"


def test_new_journal_creation_still_works(tmp_path):
    p = str(tmp_path / "new.sqlite")
    assert preflight_problems(p) == []
    assert main(["--journal", p, "--backup-dir", str(tmp_path / "bk"), "--allow-create"]) == 0
    assert preflight_problems(p) == []
    assert upgrade_journal(p) == "abu0002"


@pytest.mark.parametrize("extra", [["--check"], []])
def test_unwritable_backup_dir_refused_before_any_change(tmp_path, capsys, extra):
    """커밋 뒤에 보고서를 못 써서 결과가 가려지지 않게, 시작 전에 거부한다."""
    import os
    if os.geteuid() == 0:
        pytest.skip("root 는 권한 검사를 받지 않는다")
    locked = tmp_path / "locked"
    locked.mkdir(mode=0o500)
    journal = tmp_path / "j" / "n.sqlite"
    journal.parent.mkdir()
    assert main(["--journal", str(journal), "--backup-dir", str(locked / "bk"), "--allow-create", *extra]) == 2
    assert "백업 폴더에 쓸 수 없습니다" in capsys.readouterr().err and not journal.exists()


def test_report_write_failure_does_not_hide_success(tmp_path, capsys, monkeypatch):
    from pathlib import Path
    monkeypatch.setattr(Path, "write_text", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    journal = tmp_path / "n.sqlite"
    assert main(["--journal", str(journal), "--backup-dir", str(tmp_path / "bk"), "--allow-create"]) == 0
    assert "보고서를 쓰지 못했습니다" in capsys.readouterr().err and journal.exists()
