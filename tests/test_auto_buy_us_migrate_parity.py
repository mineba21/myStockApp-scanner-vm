"""Migration `--check` 와 실제 실행·직접 upgrade_journal 의 판정이 같다 (Codex rev4 P2): 같은 코드, 같은 사유."""
import os
import sqlite3

import pytest

from scripts.auto_buy_us_journal_migrate import main
from tests.test_auto_buy_us_schema_v2 import make_v1_journal, seed_exiting
from trading.auto_buy_us.schema import preflight_problems, upgrade_journal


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


CASES = [_fk, _incompatible, _wide_permission, _symlink, _corrupt, _foreign_object]


@pytest.mark.parametrize("make", CASES)
def test_check_run_and_direct_upgrade_refuse_with_same_reason(make, tmp_path, capsys):
    p = make(tmp_path)
    target = os.path.realpath(p)
    before = open(target, "rb").read()
    bk = str(tmp_path / "bk")
    assert main(["--journal", p, "--backup-dir", bk, "--check"]) == 2
    check_msg = capsys.readouterr().err.strip()
    assert main(["--journal", p, "--backup-dir", bk]) == 2
    run_msg = capsys.readouterr().err.strip()
    with pytest.raises(ValueError) as exc:
        upgrade_journal(p)
    problems = preflight_problems(p)
    assert problems and check_msg == run_msg == f"[중단] {'; '.join(problems)}" and str(exc.value) == "; ".join(problems)
    assert open(target, "rb").read() == before                  # 셋 다 원본을 바꾸지 않는다


def test_check_run_and_direct_upgrade_all_accept_clean_journal(tmp_path):
    p = make_v1_journal(tmp_path)
    assert preflight_problems(p) == []
    assert main(["--journal", p, "--backup-dir", str(tmp_path / "bk"), "--check"]) == 0
    assert main(["--journal", p, "--backup-dir", str(tmp_path / "bk")]) == 0
    assert upgrade_journal(p) == "abu0002"
