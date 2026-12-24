"""배포 문서의 저널 명령을 임시 앱 폴더에서 그대로 실행한다: .env 해석·우선순위·종료 코드가 앱과 같아야 한다."""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "auto_buy_us_vm_deploy.md"
DOC_BACKUP = "/var/backups/mystockapp/auto_buy_us"
SECRET = "s3cr3t-value-must-not-be-printed"


def _doc_commands() -> dict:
    """문서의 bash 블록 중 자동매수 저널 명령 {check, migrate, backup}."""
    out = {}
    for block in re.findall(r"```bash\n(.*?)```", DOC.read_text(encoding="utf-8"), re.S):
        if "auto_buy_us_journal_" in block:
            key = "backup" if "_journal_backup" in block else "check" if "--check" in block else "migrate"
            assert key not in out
            out[key] = block.strip()
    assert set(out) == {"check", "migrate", "backup"}
    return out


class App:
    """config.py 는 복사하고(.env 를 이 폴더에서 찾는다) 코드는 링크한 임시 앱 폴더. 실제 .env·운영 DB 와 무관하다."""

    def __init__(self, root: Path):
        self.root, self.data, self.bk = root / "app", root / "data", root / "backups" / "auto_buy_us"
        self.data.mkdir()
        self.bk.parent.mkdir()
        (self.root / ".venv" / "bin").mkdir(parents=True)
        shutil.copy(ROOT / "config.py", self.root)
        for d in ("scripts", "trading"):
            (self.root / d).symlink_to(ROOT / d)
        py = self.root / ".venv" / "bin" / "python"
        py.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
        py.chmod(0o755)
        self.s01 = root / "stop" / "scanner_orders.sqlite3"
        self.s01.parent.mkdir()
        self.s01_backup = self.bk.parent / "scanner_orders-20261201T000000.sqlite3"       # S01 백업은 상위 폴더에 있다
        for p in (self.s01, self.s01_backup):
            db = sqlite3.connect(p)
            db.execute("CREATE TABLE orders(id INTEGER)")
            db.commit()
            db.close()
        self.keep = {p: p.read_bytes() for p in (self.s01, self.s01_backup)}

    def dotenv(self, *lines):
        (self.root / ".env").write_text("\n".join((*lines, f"KIWOOM_APP_SECRET={SECRET}")) + "\n", encoding="utf-8")

    def sh(self, command, **env):
        r = subprocess.run(["bash", "-c", command.replace(DOC_BACKUP, str(self.bk))], cwd=self.root, text=True, timeout=60,
                           capture_output=True, env={"PATH": os.environ["PATH"], "HOME": str(self.root),
                                                     "PYTHONDONTWRITEBYTECODE": "1", "LC_ALL": "en_US.UTF-8", **env})
        assert SECRET not in r.stdout + r.stderr
        assert {p: p.read_bytes() for p in self.keep} == self.keep                       # S01 저널·백업 원본 보존
        return r

    def app_journal(self, **env) -> str:
        r = self.sh(".venv/bin/python -c 'import config; from trading.auto_buy_us.settings import Settings; "
                    "print(Settings.from_env().journal_path)'", **env)
        assert r.returncode == 0, r.stderr
        return r.stdout.rstrip("\n")


@pytest.fixture
def app(tmp_path):
    return App(tmp_path.resolve())


def _journal(r) -> str:
    return json.loads(r.stdout[r.stdout.index("{"):r.stdout.rindex("}") + 1])["journal"]


@pytest.mark.parametrize("line,name", [
    ("{k}={d}/buy.sqlite3", "buy.sqlite3"),
    ("{k}={d}/buy$US.sqlite3", "buy$US.sqlite3"),
    ("{k}='{d}/buy$US.sqlite3'", "buy$US.sqlite3"),
    ('{k}="{d}/my buy.sqlite3"', "my buy.sqlite3"),
    ("{k}={d}/my buy.sqlite3", "my buy.sqlite3"),
    ("{k} = {d}/buy.sqlite3   # 메모", "buy.sqlite3"),
    ("BASE={d}\n{k}=${{BASE}}/buy.sqlite3", "buy.sqlite3"),
    ("{k}={d}/buy$(touch pwned).sqlite3", "buy$(touch pwned).sqlite3"),
])
def test_documented_commands_use_the_same_journal_as_the_app(app, line, name):
    app.dotenv(line.format(k="AUTO_BUY_US_RT_JOURNAL_PATH", d=app.data), f"SCANNER_ORDER_JOURNAL_PATH={app.s01}")
    cmd, want = _doc_commands(), str(app.data / name)
    assert app.app_journal() == want
    check = app.sh(cmd["check"])
    assert (check.returncode, _journal(check)) == (0, want), check.stderr
    assert "exit=0" in check.stdout and list(app.data.iterdir()) == []
    done = app.sh(cmd["migrate"])
    assert (done.returncode, _journal(done)) == (0, want), done.stderr
    assert "exit=0" in done.stdout and '"abu0002"' in done.stdout
    assert [p.name for p in app.data.iterdir()] == [name] and not (app.root / "pwned").exists()
    first = app.sh(cmd["backup"])
    assert first.returncode == 0, first.stderr
    kept = {p: p.read_bytes() for p in app.bk.iterdir()}
    assert app.sh(cmd["migrate"]).returncode == 0 and app.sh(cmd["backup"]).returncode == 0      # 재실행
    assert {p: p.read_bytes() for p in kept} == kept                                            # 기존 백업 보존


def test_process_environment_wins_over_dotenv_like_the_app(app):
    app.dotenv(f"AUTO_BUY_US_RT_JOURNAL_PATH={app.data}/file.sqlite3", f"SCANNER_ORDER_JOURNAL_PATH={app.s01}")
    env = {"AUTO_BUY_US_RT_JOURNAL_PATH": str(app.data / "process.sqlite3")}
    r = app.sh(_doc_commands()["check"], **env)
    assert r.returncode == 0 and _journal(r) == app.app_journal(**env) == env["AUTO_BUY_US_RT_JOURNAL_PATH"]


@pytest.mark.parametrize("case,code", [("no_s01", 2), ("s01_itself", 2), ("no_folder", 2), ("bad_config", 2),
                                       ("migration_error", 3), ("verify_error", 4)])
def test_documented_commands_return_the_real_exit_code(app, case, code):
    """화면의 exit 값과 셸이 돌려받는 종료 코드가 같다 (배포 스크립트·SSH 가 실패를 성공으로 보지 않는다)."""
    journal = {"s01_itself": app.s01, "no_folder": app.data / "none" / "buy.sqlite3"}.get(case, app.data / "buy.sqlite3")
    lines = [f"AUTO_BUY_US_RT_JOURNAL_PATH={journal}"]
    if case != "no_s01":
        lines.append(f"SCANNER_ORDER_JOURNAL_PATH={app.s01}")
    if case == "bad_config":
        lines.append(f"MA_PERIOD={SECRET}")                # 앱도 시작하지 못하는 설정: 값을 화면에 남기지 않는다
    app.dotenv(*lines)
    if code > 2:                                           # 실제 명령에 실패를 주입한다 (파이썬 시작 때 읽는 모듈)
        hook = app.root / "hook"
        hook.mkdir()
        exc = "RuntimeError" if code == 3 else "schema.PostCommitVerifyFailed"
        (hook / "sitecustomize.py").write_text(
            "import sys; sys.path.insert(0, '.')\nfrom trading.auto_buy_us import schema\n"
            f"def fail(*a, **k): raise {exc}('injected')\nschema.upgrade_journal = fail\n")
    env = {"PYTHONPATH": str(app.root / "hook")} if code > 2 else {}
    cmd = _doc_commands()
    for key in ("check", "migrate") if code == 2 else ("migrate",):
        r = app.sh(cmd[key], **env)
        assert r.returncode == code and f"exit={code}" in r.stdout, (key, r.stdout, r.stderr)
    assert list(app.data.iterdir()) == []
    if code == 2:
        assert app.sh(cmd["backup"]).returncode == 2 and not app.bk.exists()


def test_deploy_document_never_runs_dotenv_in_a_shell():
    for doc in (DOC, ROOT / "docs" / "auto_buy_us_shadow.md"):
        assert not re.search(r"(^|[\s;(])(\.|source)\s+\S*\.env\b", doc.read_text(encoding="utf-8"), re.M), doc.name
