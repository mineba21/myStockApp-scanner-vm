"""독립 리뷰(2026-12-26, cbf83f3)의 P1 3건과 C4 재현. 같은 파일을 cbf83f3 에서 돌리면 실패한다. 실제 키움 호출 없음.

승인기의 내부 구조를 보지 않고 공개 동작만 본다: 다른 프로세스(B)가 A 의 허가·자리와 어긋나게 승인을 얻는지, 디스크가 느리거나
고장 났을 때 S01 스레드가 기다리는지.
"""
from __future__ import annotations

import errno
import io
import json
import logging
import os
import shutil
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

from trading import kiwoom_call_gate as G

ROOT = Path(__file__).resolve().parent.parent
DISK = ("open", "pread", "read", "pwrite", "write", "stat", "lstat", "fstat", "fsync", "replace", "rename", "mkdir", "ftruncate")
SLOW_SEC, LIMIT_SEC = 0.09, 0.05          # 리뷰의 재현 값과 사전 기준 C6


class Config:
    app_key, app_secret, mode = "p1-key", "p1-secret", "real"


CHILD = """
import sys, time
from types import SimpleNamespace
from trading import kiwoom_call_gate as G
G._port = lambda key: {port}
G.START_HOLD_SEC = G.USER_ABSENT_SEC = 0
g = G.gate_for(SimpleNamespace(app_key='p1-key', mode='real'))
"""


@pytest.fixture
def gate(tmp_path, monkeypatch):
    monkeypatch.setenv("KIWOOM_CALL_GATE", "ON")
    monkeypatch.setenv("KIWOOM_CALL_GATE_DIR", str(tmp_path / "gate"))
    monkeypatch.setenv("KIWOOM_GATE_EXCLUSIVE_KEY", G.fingerprint(Config.app_key))
    # 시작 직후의 보류와 화면 사용자 규칙은 따로 시험한다. 이 값들이 없는 cbf83f3 에서는 아무 영향이 없다
    monkeypatch.setattr(G, "START_HOLD_SEC", 0, raising=False)
    monkeypatch.setattr(G, "USER_ABSENT_SEC", 0, raising=False)
    g = G.gate_for(Config())
    yield g
    getattr(g, "close", lambda: None)()


def other_process(code):
    """독립 프로세스 B. 승인을 얻으면 won, 거부되면 refused 를 출력한다."""
    port = G._port(f"real-{G.fingerprint(Config.app_key)}") if hasattr(G, "_port") else 0
    return subprocess.Popen([sys.executable, "-c", CHILD.format(port=port) + textwrap.dedent(code)], cwd=ROOT, text=True,
                            stdout=subprocess.PIPE, env={**os.environ, "PYTHONPATH": str(ROOT)})


TRY = """
try:
    g.admit_shadow('usa20101'); print('won')
except G.ShadowRefused as exc:
    print('refused', exc)
"""


def admitted(gate):
    try:
        gate.admit_shadow("usa20101")
        return True
    except G.ShadowRefused:
        return False


# ── P1-1: S01 이 승인기의 디스크를 기다린다 ──────────────────────────
class Disk:
    """이 프로세스의 파일 접근을 느리게 하거나 실패시키고, 어느 스레드가 불렀는지 남긴다."""

    def __init__(self, monkeypatch, *, delay=0.0, fail=(), only=DISK):
        self.calls, me = [], self
        for name in only:
            real = getattr(os, name)

            def wrapped(*a, _name=name, _real=real, **kw):
                me.calls.append((threading.get_ident(), _name))
                time.sleep(delay)
                if _name in fail:
                    raise OSError(errno.EIO, "disk")
                return _real(*a, **kw)
            monkeypatch.setattr(os, name, wrapped)
        real_open = io.open

        def slow_open(*a, **kw):
            me.calls.append((threading.get_ident(), "io.open"))
            time.sleep(delay)
            return real_open(*a, **kw)
        monkeypatch.setattr(io, "open", slow_open)

    def mine(self):
        return [n for t, n in self.calls if t == threading.get_ident()]


@pytest.mark.parametrize("only", [DISK, *((n,) for n in ("open", "pread", "pwrite", "fstat"))],
                         ids=lambda v: "all" if len(v) > 1 else v[0])
@pytest.mark.parametrize("level", [G.P0, G.P1])
def test_s01_send_never_waits_for_a_slow_disk(gate, monkeypatch, level, only):
    gate.grant_shadow(time.time() + 20)
    disk = Disk(monkeypatch, delay=SLOW_SEC, only=only)
    worst = 0.0
    for status in (200, 429, None, 200):
        t = time.perf_counter()
        gate.after_send(gate.before_send(level, "usa20101"), status, "120")
        worst = max(worst, time.perf_counter() - t)
    monkeypatch.undo()
    assert worst <= LIMIT_SEC and disk.mine() == []


@pytest.mark.parametrize("mode", ["OFF", "SHADOW"])
def test_s01_tick_adds_no_disk_access_of_the_gate(gate, monkeypatch, tmp_path, mode):
    """tick 전체: 엔진을 빈 함수로 바꾸면 남는 것은 승인기가 더한 일뿐이다 (허가 회수·부여, 프로필 읽기, 저널 확인)."""
    from trading.auto_stop import runner
    from trading.auto_stop.settings import Settings
    profiles = tmp_path / "profiles.json"
    profiles.write_text(json.dumps({"mode": "real", "profiles": {"account1": {"app_key": Config.app_key,
                                                                              "app_secret": Config.app_secret}}}))
    profiles.chmod(0o600)
    for k, v in {"KIWOOM_PROFILES_FILE": str(profiles), "KIWOOM_WEB_ENABLED": "true", "AUTO_BUY_US_RT_MODE": mode,
                 "SCANNER_ORDER_JOURNAL_PATH": str(tmp_path / "none.sqlite")}.items():
        monkeypatch.setenv(k, v)
    settings = Settings.from_env()

    def clear():
        os.stat(tmp_path)                                  # 저널에서 미확정 주문을 찾는 자리
        return True
    monkeypatch.setattr(runner, "_tick", lambda: ({"status": "OK"}, settings, clear))
    with monkeypatch.context() as m:
        disk = Disk(m, delay=SLOW_SEC)
        t = time.perf_counter()
        assert runner.auto_stop_us_tick() == {"status": "OK"}
        took = time.perf_counter() - t
        mine = disk.mine()
        time.sleep(0.1)
    assert took <= LIMIT_SEC and mine == []


# ── P1-2: 회수하지 못한 허가를 다른 프로세스가 쓴다 ─────────────────────
@pytest.mark.parametrize("fail", [("open",), ("pwrite",), ("pread",), DISK], ids=lambda v: "all" if len(v) > 1 else v[0])
def test_grant_that_could_not_be_revoked_on_disk_is_dead_everywhere(gate, monkeypatch, fail):
    gate.grant_shadow(time.time() + 40)
    with monkeypatch.context() as m:
        Disk(m, fail=fail)
        gate.revoke_shadow()                               # S01 tick 이 시작됐다. 디스크 기록은 실패한다
    time.sleep(1.1)
    out = [other_process(TRY).communicate(timeout=60)[0].split()[0] for _ in range(2)]
    assert out == ["refused", "refused"] and not admitted(gate)


# ── P1-3: 잠금 파일이 바뀌면 동시에 2건이 나간다 ─────────────────────────
def move_slot(d):
    for p in d.glob("*.shadow"):
        p.rename(p.with_suffix(".moved"))


def delete_locks(d):
    for p in (*d.glob("*.shadow"), *d.glob("*.lock")):
        p.unlink()


def replace_slot(d):
    for p in d.glob("*.shadow"):
        (d / "new").write_text("")
        os.replace(d / "new", p)                           # 장치는 같고 inode 만 다르다


def replace_directory(d):
    old = d.with_name("gate-old")
    d.rename(old)
    shutil.copytree(old, d)


@pytest.mark.parametrize("change", [move_slot, delete_locks, replace_slot, replace_directory])
def test_second_shadow_is_refused_even_if_files_are_swapped(gate, tmp_path, change):
    gate.grant_shadow(time.time() + 40)
    gate.admit_shadow("usa20101")                          # 응답이 아직 오지 않았다
    change(tmp_path / "gate")
    time.sleep(1.1)                                        # 조용한 1초 조건은 지났다: 막는 것은 동시 1건 규칙뿐이다
    outs = [other_process(TRY) for _ in range(3)]
    assert [p.communicate(timeout=60)[0].split()[0] for p in outs] == ["refused"] * 3
    assert not admitted(gate)
    gate.release_shadow()


# ── C4: SHADOW 가 화면 조회 시각을 밀어 429 를 늘린다 ──────────────────────
def test_seed_1024_user_reads_are_untouched_by_shadow(tmp_path):
    """기존 화면 조회 모델 그대로. SHADOW 가 나가더라도 화면 조회의 시각과 응답이 SHADOW 없을 때와 완전히 같아야 한다."""
    from tests.kiwoom_gate_sim import Sim
    logging.disable(logging.CRITICAL)
    try:
        base, s = (Sim(env, 1024, tmp_path).run(1800) for env in ("gate_off", "gate_shadow"))
    finally:
        logging.disable(logging.NOTSET)
    assert len(s.sent("SHADOW")) > 50                      # 보내지 않아서 통과하는 시험이 아니다
    assert s.result()["p2_429"] <= base.result()["p2_429"] and s.result()["s01_429"] <= base.result()["s01_429"]
    rows = lambda x, who: [(c.at, c.api, c.ticker, c.status) for c in x.sent(who)]
    assert rows(s, "P2") == rows(base, "P2") and rows(s, "S01") == rows(base, "S01")
