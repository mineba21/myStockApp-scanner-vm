"""승인기 운영 확인: 우회 경로 정적 검사, 상태 CLI, 모니터, 알림. 실제 키움 호출 없음."""
from __future__ import annotations

import ast
import json
import re
import subprocess
from pathlib import Path

import pytest

from trading import kiwoom_call_gate as G

ROOT = Path(__file__).resolve().parent.parent


class Config:
    app_key, app_secret, mode = "app-key-value", "app-secret-value", "real"


@pytest.fixture
def gate(tmp_path, monkeypatch):
    from trading.kiwoom_readonly import KiwoomConfig
    monkeypatch.setenv("KIWOOM_CALL_GATE", "ON")
    monkeypatch.setenv("KIWOOM_CALL_GATE_DIR", str(tmp_path / "gate"))
    monkeypatch.setenv("KIWOOM_GATE_EXCLUSIVE_KEY", G.fingerprint(Config.app_key))
    monkeypatch.setattr(KiwoomConfig, "from_profile", classmethod(lambda cls, p: Config()))
    g = G.gate_for(Config())
    yield g
    g.close()


def damage(gate):
    assert gate.keep()
    gate._state.write_bytes(b"x" * 100)


# ── 우회 경로 ─────────────────────────────────────────────────
def product_files():
    out = subprocess.run(["git", "ls-files", "-co", "--exclude-standard", "*.py"], cwd=ROOT, capture_output=True, text=True,
                         check=True).stdout.split()
    return [p for p in out if not p.startswith("tests/")]


def test_kiwoom_host_and_http_session_are_only_used_where_the_gate_is():
    """키움 주소를 아는 파일과, 클라이언트에 다른 세션을 넣는 파일이 늘면 이 시험이 알려 준다 (승인기 우회 후보)."""
    hosts, injected = set(), set()
    for path in product_files():
        text = (ROOT / path).read_text(encoding="utf-8")
        if "kiwoom.com" in text:
            hosts.add(path)
        for node in ast.walk(ast.parse(text)):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "attr", getattr(node.func, "id", ""))
            if name.endswith("Client") and (any(k.arg == "session" for k in node.keywords) or
                                            ("Kiwoom" in name and len(node.args) > 1)):
                injected.add((path, ast.unparse(node)))
    assert hosts == {"trading/kiwoom_readonly.py"}
    # 넣는 세션은 SHADOW 전용(승인 필수)이거나, 이미 승인기를 거치는 다른 키움 클라이언트의 세션이어야 한다
    odd = {(p, code) for p, code in injected
           if not (p == "trading/auto_buy_us/market.py" and code.endswith("session=ThrottledSession(budget))"))
           and not re.search(r"\b(session=)?(self\.client|client|readonly|reader)\.session\)$", code)}
    assert injected and not odd, odd


# ── CLI ──────────────────────────────────────────────────────
def test_cli_status_fingerprint_and_clear_damage(gate, capsys):
    gate.after_send(gate.before_send(G.P1, "usa20101"), 200)
    assert G.main(["fingerprint", "account1"]) == 0
    assert capsys.readouterr().out.strip() == G.fingerprint(Config.app_key)
    damage(gate)
    assert G.main(["status", "account1"]) == 0
    text = capsys.readouterr().out
    assert json.loads(text)["damaged"] and Config.app_key not in text and Config.app_secret not in text
    assert G.main(["status", "account1"]) == 0 and json.loads(capsys.readouterr().out)["damaged"]     # 조회는 지우지 않는다
    assert G.main(["clear-damage", "account1"]) == 0
    assert json.loads(capsys.readouterr().out)["damaged"] is None


def test_cli_status_does_not_create_state(gate, tmp_path, capsys):
    assert G.main(["status", "account1"]) == 0
    assert not (tmp_path / "gate").exists()


# ── 운영자가 풀어야 하는 차단 사유 ─────────────────────────────────
def test_blockers_name_what_an_operator_must_fix(gate, monkeypatch):
    assert gate.keep()
    assert G.shadow_blockers(Config()) == {}
    monkeypatch.setenv("KIWOOM_GATE_EXCLUSIVE_KEY", "")
    assert set(G.shadow_blockers(Config())) == {"exclusive"}
    damage(gate)
    assert set(G.shadow_blockers(Config())) == {"exclusive", "damaged"}
    monkeypatch.setenv("KIWOOM_CALL_GATE", "OFF")
    assert set(G.shadow_blockers(Config())) == {"off"}


def test_unreadable_state_is_a_blocker(gate, monkeypatch):
    assert gate.keep()
    monkeypatch.setattr(G.CallGate, "_read_raw", lambda self: (_ for _ in ()).throw(PermissionError(13, "x")))
    assert set(G.shadow_blockers(Config())) == {"unreadable"}


# ── 모니터 ────────────────────────────────────────────────────
def test_monitor_shows_gate_without_secrets(gate, monkeypatch, tmp_path):
    from trading.auto_buy_us import monitor
    monkeypatch.setenv("AUTO_BUY_US_RT_MODE", "SHADOW")
    monkeypatch.setenv("AUTO_BUY_US_RT_JOURNAL_PATH", str(tmp_path / "none.sqlite"))
    monkeypatch.setattr("trading.auto_stop.settings.read_access_block_reason", lambda: None)
    damage(gate)
    out = monitor.snapshot()
    assert set(out["call_gate"]["blockers"]) == {"damaged"} and out["call_gate"]["damaged"]
    assert Config.app_key not in json.dumps(out)


def test_monitor_reads_no_profile_when_off(gate, monkeypatch):
    from trading.auto_buy_us import monitor
    from trading.kiwoom_readonly import KiwoomConfig
    monkeypatch.setenv("AUTO_BUY_US_RT_MODE", "OFF")
    monkeypatch.setattr(KiwoomConfig, "from_profile", classmethod(lambda cls, p: pytest.fail("프로필 조회")))
    assert monitor.snapshot()["call_gate"] is None


# ── 알림 ─────────────────────────────────────────────────────
def test_blockers_are_notified_once_a_day(gate, monkeypatch):
    from trading.auto_buy_us import runner
    notes = []
    monkeypatch.setattr(runner, "_schema_notice", lambda key, sev, text: notes.append((key, sev, text)))
    monkeypatch.setattr("trading.auto_stop.settings.read_access_block_reason", lambda: None)
    assert gate.keep()
    runner._gate_notice()
    assert notes == []
    monkeypatch.setenv("KIWOOM_GATE_EXCLUSIVE_KEY", "")
    damage(gate)
    runner._gate_notice()
    assert {k for k, *_ in notes} == {"gate:exclusive", "gate:damaged"}      # 하루 한 번은 _schema_notice 가 지킨다
    assert all(sev == "WARN" and "SHADOW" in text for _, sev, text in notes)


def test_gate_notice_never_breaks_the_tick(gate, monkeypatch):
    from trading.auto_buy_us import runner
    monkeypatch.setattr("trading.auto_stop.settings.read_access_block_reason", lambda: None)
    monkeypatch.setattr(G, "shadow_blockers", lambda c: 1 / 0)
    runner._gate_notice()
