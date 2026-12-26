"""키움 API 공통 호출 승인기 (설계 2026-12-25). 실제 키움 호출 없음: 임시 폴더의 상태 파일과 가짜 전송만 쓴다."""
from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest
import requests
from requests.adapters import HTTPAdapter
from requests.structures import CaseInsensitiveDict

from trading import kiwoom_call_gate as G

ROOT = Path(__file__).resolve().parent.parent
T0 = 1_795_446_000.0


class Config:
    def __init__(self, app_key="key-a", mode="real"):
        self.app_key, self.mode = app_key, mode


class Clock:
    def __init__(self, t=T0):
        self.t = t

    def __call__(self):
        return self.t

    def sleep(self, sec):
        self.t += sec


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("KIWOOM_CALL_GATE", "ON")
    monkeypatch.setenv("KIWOOM_CALL_GATE_DIR", str(tmp_path / "gate"))
    monkeypatch.setenv("KIWOOM_GATE_EXCLUSIVE_KEY", G.fingerprint("key-a"))
    # 권한을 얻은 직후의 보류와 화면 사용자 규칙은 아래에서 따로 시험한다
    monkeypatch.setattr(G, "START_HOLD_SEC", 0.0)
    monkeypatch.setattr(G, "USER_ABSENT_SEC", 0.0)
    yield tmp_path / "gate"
    for g in list(G._GATES.values()):
        g.close()


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(G, "_now", c)
    monkeypatch.setattr(G, "_mono", c)
    monkeypatch.setattr(G, "_sleep", c.sleep)
    return c


@pytest.fixture
def gate(env, clock):
    g = G.gate_for(Config())
    assert g.claim()                                       # 앱에서는 S01 tick 이 끝난 뒤 뒤쪽 스레드가 한다
    return g


@pytest.fixture
def paced(monkeypatch):
    monkeypatch.setenv("KIWOOM_GATE_P2_PACING", "ON")


def allow(gate, clock, sec=28):
    gate.grant_shadow(clock() + sec)


def refused(gate, api="usa20101"):
    with pytest.raises(G.ShadowRefused) as info:
        gate.admit_shadow(api)
    return info.value


def send(gate, level=G.P1, api="usa20101", status=200, retry_after=None):
    t = gate.before_send(level, api)
    gate.after_send(t, status, retry_after)
    return t


# ── App Key 단위 집계 ─────────────────────────────────────────
def test_state_is_shared_per_app_key_and_mode(gate, clock):
    send(gate, G.P0)
    assert G.gate_for(Config()).status()["sent"] == {"P0": 1}
    assert G.gate_for(Config("key-b")).status()["sent"] == {}
    assert G.gate_for(Config(mode="mock")).status()["sent"] == {}


def test_no_secret_in_state_files_or_status(env, clock, monkeypatch):
    key = "SECRET-APP-KEY-123456"
    monkeypatch.setattr(sys, "argv", ["/x/tool.py", "--token", "SECRET-ARG"])
    g = G.gate_for(Config(key))
    send(g, G.P2)
    assert g.keep()
    text = "".join(p.read_text() + p.name for p in env.iterdir()) + str(g.status())
    assert "SECRET" not in text and "tool.py" in text


def test_metrics_count_calls_and_latency(gate, clock):
    t = gate.before_send(G.P1, "usa20101")
    clock.t += 0.4
    gate.after_send(t, 200)
    m = gate.metrics()["P1"]
    assert m["calls"] == 1 and m["latency"]["max"] == pytest.approx(0.4)


# ── 등급별 대기 ───────────────────────────────────────────────
@pytest.mark.parametrize("level", [G.P0, G.P1])
def test_s01_never_waits_even_when_window_is_full(gate, clock, level):
    for _ in range(30):
        send(gate, G.P2)
    for _ in range(30):
        send(gate, level)
    assert clock.t == T0


@pytest.mark.parametrize("value", [None, "", "OFF", "yes"])
def test_user_read_never_waits_by_default(gate, clock, monkeypatch, value):
    """P2 를 늦추면 S01 의 429 는 줄지만 S01 의 주문 시각이 바뀐 사례가 나와(사전 기준 C1~C3 위반) 기본은 늦추지 않는다."""
    monkeypatch.delenv("KIWOOM_GATE_P2_PACING", raising=False)
    if value is not None:
        monkeypatch.setenv("KIWOOM_GATE_P2_PACING", value)
    for _ in range(10):
        send(gate, G.P0)
        send(gate, G.P2)
    assert clock.t == T0 and gate.status()["sent"]["P2"] == 10


def test_user_burst_right_after_a_shadow_call_waits_for_it_to_leave_the_window(gate, clock):
    """SHADOW 1건 때문에 화면 조회 묶음이 429 를 받지 않게, 그 1건이 1초 창에서 빠질 때까지만 기다린다 (P2 대기 스위치와 무관)."""
    allow(gate, clock)
    clock.t += 1.1
    gate.admit_shadow("usa20101")
    gate.release_shadow()
    began = clock.t
    for _ in range(3):
        send(gate, G.P2, "ust21110")
    assert clock.t == began                                # 창에 여유가 있으면 기다리지 않는다
    send(gate, G.P2, "ust21110")
    assert 0.99 <= clock.t - began <= 1.06
    for _ in range(10):
        send(gate, G.P2, "ust21110")
    assert clock.t - began <= 1.06                         # SHADOW 가 빠진 뒤에는 기존 동작 그대로
    send(gate, G.P0)
    assert clock.t - began <= 1.06


@pytest.mark.parametrize("value", [None, "", "OFF", "yes"])
def test_gate_is_off_unless_switched_on(env, clock, monkeypatch, value):
    """병합만으로 LIVE S01 의 전송 경로가 바뀌지 않는다. 꺼져 있으면 SHADOW 는 막힌다."""
    monkeypatch.delenv("KIWOOM_CALL_GATE")
    if value is not None:
        monkeypatch.setenv("KIWOOM_CALL_GATE", value)
    assert G.gate_for(Config()) is None
    refused(G.shadow_gate(Config()))
    assert not env.exists()


def test_user_read_is_not_paced_without_s01_or_shadow(gate, clock, paced):
    for _ in range(12):
        send(gate, G.P2, "ust21110")
    assert clock.t == T0                                   # 자동매수 OFF·S01 쉬는 중: 기존 동작 그대로


def test_user_read_yields_to_s01_but_is_never_refused(gate, clock, paced):
    for _ in range(3):
        send(gate, G.P0)
    send(gate, G.P2, "ust21110")
    assert 0 < clock.t - T0 <= G.P2_MAX_WAIT_SEC + 0.06


def test_user_read_wait_is_bounded_under_constant_s01_traffic(gate, clock, monkeypatch, paced):
    real_sleep = clock.sleep

    def busy(sec):
        real_sleep(sec)
        for _ in range(3):
            gate.before_send(G.P0, "usa20101")
    monkeypatch.setattr(G, "_sleep", busy)
    send(gate, G.P0)
    send(gate, G.P0)
    send(gate, G.P2, "ust21110")
    assert clock.t - T0 <= G.P2_MAX_WAIT_SEC + 0.06
    assert gate.metrics()["P2"]["overrun"] == 1


@pytest.mark.parametrize("api", ["ust20000", "ust20001", "ust20003", "kt10000", "kt10003", "oauth"])
def test_orders_cancels_and_tokens_never_wait(gate, clock, api):
    for _ in range(5):
        send(gate, G.P0)
    send(gate, G.P2, api)
    assert clock.t == T0


# ── SHADOW 승인 조건 ──────────────────────────────────────────
def test_shadow_needs_a_grant(gate, clock):
    assert "허가" in str(refused(gate))
    allow(gate, clock)
    gate.admit_shadow("usa20101")
    gate.release_shadow()


def test_grant_expires_by_itself(gate, clock):
    allow(gate, clock, 10)
    clock.t += 10
    refused(gate)


def test_grant_can_be_revoked_and_is_not_valid_before_it_was_given(gate, clock):
    allow(gate, clock)
    gate.revoke_shadow()
    refused(gate)
    allow(gate, clock)
    clock.t -= 5                                           # 시계가 뒤로 갔다
    refused(gate)


def test_grant_is_capped(gate, clock):
    """잘못된 값이 들어와도 허가 하나가 tick 을 여러 번 넘기지 않는다."""
    allow(gate, clock, 10_000)
    clock.t += G.GRANT_MAX_SEC + 1
    refused(gate)


@pytest.mark.parametrize("level", [G.P0, G.P1, G.P2])
def test_shadow_waits_for_a_quiet_second(gate, clock, level):
    allow(gate, clock)
    send(gate, level)
    exc = refused(gate)
    assert 0 < exc.retry_in <= 1.0
    clock.t += exc.retry_in
    gate.admit_shadow("usa20101")
    gate.release_shadow()


def test_only_one_shadow_request_in_flight(gate, clock):
    allow(gate, clock)
    gate.admit_shadow("usa20101")
    clock.t += 20                                          # 응답이 5초를 한참 넘겨도 자리는 풀리지 않는다
    assert "1건" in str(refused(gate))
    gate.release_shadow()
    gate.admit_shadow("usa20101")
    gate.release_shadow()


@pytest.mark.parametrize("value", ["", "wrong"])
def test_shadow_needs_exclusive_key_confirmation(gate, clock, monkeypatch, value):
    allow(gate, clock)
    monkeypatch.setenv("KIWOOM_GATE_EXCLUSIVE_KEY", value)
    assert "KIWOOM_GATE_EXCLUSIVE_KEY" in str(refused(gate))


def test_gate_off_passes_everyone_but_shadow(env, clock, monkeypatch):
    monkeypatch.setenv("KIWOOM_CALL_GATE", "OFF")
    assert G.gate_for(Config()) is None
    with pytest.raises(G.ShadowRefused):
        G.shadow_gate(Config()).admit_shadow("usa20101")
    assert not env.exists()


# ── 429 ──────────────────────────────────────────────────────
@pytest.mark.parametrize("level", [G.P0, G.P1, G.P2, G.P3])
@pytest.mark.parametrize("retry_after,block", [(None, 60), ("5", 60), ("300", 300), ("abc", 60), ("-3", 60), ("nan", 60),
                                               ("999999999", 86400),
                                               ("Mon, 23 Nov 2026 15:10:00 GMT", 600)])
def test_any_429_on_the_key_blocks_shadow(gate, clock, level, retry_after, block):
    send(gate, level, status=429, retry_after=retry_after)
    clock.t = T0 + block - 1
    allow(gate, clock)
    assert "429" in str(refused(gate))
    clock.t = T0 + block + 1
    allow(gate, clock)
    gate.admit_shadow("usa20101")
    gate.release_shadow()


def test_429_never_delays_s01_or_users(gate, clock):
    send(gate, G.P1, status=429, retry_after="300")
    send(gate, G.P1)
    clock.t += 2
    send(gate, G.P2)
    assert clock.t == T0 + 2


def test_shorter_retry_after_does_not_shorten_cooldown(gate, clock):
    send(gate, G.P1, status=429, retry_after="300")
    send(gate, G.P1, status=429)
    clock.t += 200
    allow(gate, clock)
    refused(gate)


def test_429_with_little_local_traffic_is_reported_as_unexplained(gate, clock):
    send(gate, G.P1, status=429)
    clock.t += 5
    for _ in range(6):
        send(gate, G.P1)
    send(gate, G.P1, status=429)
    st = gate.status()
    assert st["http_429"] == 2 and st["unexplained_429"] == 1


# ── 장애 격리 ─────────────────────────────────────────────────
def state_file(env):
    return next(p for p in env.iterdir() if p.suffix == ".json")


@pytest.mark.parametrize("damage", [b"", b"{}", b"garbage" * 50, None])
def test_damaged_state_blocks_shadow_until_cleared(gate, clock, env, damage):
    allow(gate, clock)
    p = state_file(env)
    raw = p.read_bytes()
    p.write_bytes(raw.replace(b"cooldown", b"cooldOwn") if damage is None else damage)
    assert "손상" in str(refused(gate))
    send(gate, G.P0)                                       # S01 은 그대로 보낸다
    allow(gate, clock)
    clock.t += 5
    allow(gate, clock)
    assert "손상" in str(refused(gate))                    # 새 기록·새 허가가 있어도 사람이 풀 때까지 막는다
    gate.clear_damage()
    allow(gate, clock)
    gate.admit_shadow("usa20101")
    gate.release_shadow()


def test_missing_state_blocks_shadow_until_s01_grants_again(gate, clock, env):
    allow(gate, clock)
    state_file(env).unlink()
    refused(gate)


@pytest.mark.parametrize("name", ["_mem", "_disk", "_rx"])
def test_stuck_lock_costs_s01_little_and_blocks_shadow(env, monkeypatch, name):
    """승인기의 잠금 하나를 다른 스레드가 쥔 채 멎었다. 실제 시간으로 잰다 (C6·C7). S01 은 어느 잠금도 얻지 않는다."""
    monkeypatch.setattr(G, "DISK_WAIT_SEC", 0.05)
    g = G.gate_for(Config())
    g.grant_shadow(time.time() + 20)
    time.sleep(1.05)
    out = []

    def shadow():
        try:
            g.admit_shadow("usa20101")
            out.append("won")
        except G.ShadowRefused as exc:
            out.append(str(exc))
    lock = getattr(g, name)
    lock.acquire()
    try:
        t = time.perf_counter()
        for _ in range(20):
            g.after_send(g.before_send(G.P0, "usa20101"), 429)
        G.s01_started()
        G.s01_finished()
        assert time.perf_counter() - t <= 0.1
        th = threading.Thread(target=shadow)
        th.start()
        th.join(0.5)
        assert out == [] or "won" not in out
    finally:
        lock.release()
    th.join(5)
    assert len(out) == 1 and out != ["won"]                # 잠금이 풀린 뒤에도 그 사이의 S01 tick 때문에 나가지 않는다


def test_unwritable_directory_passes_s01_and_blocks_shadow(env, clock, monkeypatch, tmp_path):
    (tmp_path / "file").write_text("x")
    monkeypatch.setenv("KIWOOM_CALL_GATE_DIR", str(tmp_path / "file" / "sub"))
    g = G.gate_for(Config())
    send(g, G.P0)
    send(g, G.P2)
    allow(g, clock)
    refused(g)


def test_unrecorded_calls_are_written_when_storage_returns(gate, clock, monkeypatch):
    allow(gate, clock)
    with monkeypatch.context() as m:
        m.setattr(gate, "_write_raw", lambda data: (_ for _ in ()).throw(OSError("disk")))
        send(gate, G.P1, status=429, retry_after="120")
        assert not gate.keep()
    clock.t += 31
    allow(gate, clock)
    assert "429" in str(refused(gate))                     # 기록하지 못했던 429 도 살아 있다
    assert gate.status()["http_429"] == 1
    gate.close()                                           # 재시작: 새 세대가 파일에서 이어받는다
    again = G.gate_for(Config())
    assert again is not gate
    allow(again, clock)
    assert "429" in str(refused(again))


def test_internal_error_never_reaches_s01(gate, clock, monkeypatch):
    allow(gate, clock)

    def boom(*a, **k):
        raise ZeroDivisionError
    for name in ("_fold", "_note_send", "_turn", "limited"):
        monkeypatch.setattr(gate, name, boom)
    for level, api in ((G.P0, "ust20001"), (G.P1, "usa20101"), (G.P2, "ust21110")):
        gate.after_send(gate.before_send(level, api), 429)
    refused(gate)


# ── 세션 연결 ─────────────────────────────────────────────────
def response(status=200, body=b"{}", headers=None):
    r = requests.Response()
    r.status_code, r._content, r.headers = status, body, CaseInsensitiveDict(headers or {})
    return r


def test_default_clients_use_the_gate_and_send_once(env, monkeypatch):
    from trading.kiwoom_orders import KiwoomOrderClient
    from trading.kiwoom_readonly import KiwoomConfig, KiwoomReadOnlyClient
    sent = []

    def fake(self, request, **kw):
        sent.append(request.headers.get("api-id"))
        return response(429, headers={"Retry-After": "90"})
    monkeypatch.setattr(HTTPAdapter, "send", fake)
    config = KiwoomConfig("key-a", "s", "real")
    from trading.kiwoom_orders import OrderUnknown
    with pytest.raises(OrderUnknown):
        KiwoomOrderClient(config).sell_us_limit("t", exchange="ND", ticker="AAPL", quantity=1, price=10)
    with pytest.raises(Exception):
        KiwoomReadOnlyClient(config).issue_token()
    assert sent == ["ust20001", None]                      # 공통 재시도 없음
    st = G.gate_for(config).status()
    assert st["sent"] == {"P2": 2} and st["http_429"] == 2 and st["cooldown_until"] > time.time() + 80


@pytest.mark.parametrize("exc", [requests.ConnectionError("x"), requests.Timeout("y")])
def test_transport_errors_pass_through_unchanged(env, monkeypatch, exc):
    def fake(self, request, **kw):
        raise exc
    monkeypatch.setattr(HTTPAdapter, "send", fake)
    with pytest.raises(type(exc)) as info:
        G.GatedSession(Config()).post("https://api.kiwoom.com/x", headers={"api-id": "ust20001"}, json={})
    assert info.value is exc


def test_priority_follows_the_flow_not_the_tr(env, monkeypatch):
    monkeypatch.setattr(HTTPAdapter, "send", lambda self, request, **kw: response())
    s = G.GatedSession(Config())

    def quote():
        s.post("https://api.kiwoom.com/x", headers={"api-id": "usa20101"}, json={})
    quote()
    with G.priority(G.P1):
        quote()
        with G.priority(G.P0):
            quote()
        quote()
    quote()
    assert G.gate_for(Config()).status()["sent"] == {"P0": 1, "P1": 2, "P2": 2}


def test_gate_lock_is_not_held_during_http(env, monkeypatch):
    """응답이 멎은 요청이 있어도 다른 호출의 기록이 기다리지 않는다."""
    entered, release = threading.Event(), threading.Event()

    def fake(self, request, **kw):
        if request.headers["api-id"] == "slow":
            entered.set()
            release.wait(10)
        return response()
    monkeypatch.setattr(HTTPAdapter, "send", fake)
    s = G.GatedSession(Config())
    th = threading.Thread(target=lambda: s.post("https://api.kiwoom.com/x", headers={"api-id": "slow"}, json={}))
    th.start()
    try:
        assert entered.wait(5)
        with G.priority(G.P0):
            t = time.perf_counter()
            G.GatedSession(Config()).post("https://api.kiwoom.com/x", headers={"api-id": "usa20101"}, json={})
            assert time.perf_counter() - t < 0.5
    finally:
        release.set()
        th.join(5)


# ── 여러 프로세스 ─────────────────────────────────────────────
def child(code, **kw):
    return subprocess.Popen([sys.executable, "-c", textwrap.dedent(code)], cwd=ROOT, stdout=subprocess.PIPE,
                            text=True, env={**os.environ, "PYTHONPATH": str(ROOT)}, **kw)


HEAD = f"""
import sys, time
from types import SimpleNamespace
from trading import kiwoom_call_gate as G
G._port = lambda key: {G._port('real-' + G.fingerprint('key-a'))}
G.START_HOLD_SEC = G.USER_ABSENT_SEC = 0.0
g = G.gate_for(SimpleNamespace(app_key='key-a', mode='real'))
"""


def test_processes_never_lose_updates(env):
    G.gate_for(Config()).claim()
    procs = [child(HEAD + "for _ in range(200): g.after_send(g.before_send(G.P1, 'usa20101'), 200); time.sleep(0.003)")
             for _ in range(4)]
    assert [p.wait(60) for p in procs] == [0] * 4
    assert G.gate_for(Config()).status()["sent"] == {"P1": 800}


def test_flood_that_may_have_lost_notices_blocks_shadow(env, clock):
    """받는 쪽이 멎은 동안 알림이 쏟아지면 커널 버퍼가 넘쳐 일부가 사라질 수 있다: 셀 수 없으면 SHADOW 를 막는다."""
    g = G.gate_for(Config())
    g._rx.acquire()                                        # 받는 스레드가 멎었다
    try:
        g.claim()
        p = child(HEAD + "for _ in range(3000): g.before_send(G.P2, 'oauth')")
        assert p.wait(60) == 0
    finally:
        g._rx.release()
    while G._readable(g._sock, 0.2):                       # 밀린 알림을 다 읽은 뒤에 시계를 돌린다
        g._receive()
    allow(g, clock)
    clock.t += 5
    assert "알림" in str(refused(g))
    clock.t += G.UNKNOWN_HOLD_SEC
    allow(g, clock)
    g.admit_shadow("usa20101")
    g.release_shadow()


def test_shadow_slot_is_exclusive_across_processes_and_freed_by_kill(env):
    g = G.gate_for(Config())
    p = child(HEAD + "g.grant_shadow(time.time() + 25); g.admit_shadow('usa20101'); print('in', flush=True); time.sleep(60)")
    try:
        assert p.stdout.readline().strip() == "in"
        time.sleep(1.1)
        assert not g.grant_shadow(time.time() + 25)        # 권한은 하나뿐이라 두 번째 프로세스는 허가조차 만들지 못한다
        assert "승인 권한" in str(refused(g))
        with G.priority(G.P0):
            t = time.perf_counter()
            g.before_send(G.P0, "usa20101")                # S01 은 SHADOW 자리도 상대의 답도 기다리지 않는다
            assert time.perf_counter() - t < 0.05
    finally:
        p.kill()
        p.wait(10)
    assert "허가" in str(refused(g)) or "승인 권한" in str(refused(g))      # 죽은 프로세스의 허가는 남지 않는다
    assert g.grant_shadow(time.time() + 25)                # 강제 종료되면 커널이 권한을 푼다
    time.sleep(1.1)
    g.admit_shadow("usa20101")
    g.release_shadow()


def test_only_one_thread_wins_a_simultaneous_shadow_send(env):
    g = G.gate_for(Config())
    g.grant_shadow(time.time() + 25)
    go, out = threading.Barrier(8), []

    def attempt():
        go.wait()
        try:
            g.admit_shadow("usa20101")
            out.append("won")
        except G.ShadowRefused:
            out.append("refused")
    ths = [threading.Thread(target=attempt) for _ in range(8)]
    [t.start() for t in ths]
    [t.join(10) for t in ths]
    assert sorted(out) == ["refused"] * 7 + ["won"]


def test_other_processes_never_win_even_with_a_live_grant(env):
    G.gate_for(Config()).grant_shadow(time.time() + 25)
    start = time.time() + 1.5
    procs = [child(HEAD + f"""
time.sleep(max(0, {start} - time.time()))
try:
    g.admit_shadow('usa20101'); print('won'); g.release_shadow()
except G.ShadowRefused:
    print('refused')
""") for _ in range(6)]
    out = [p.communicate(timeout=60)[0].strip() for p in procs]
    assert out == ["refused"] * 6                          # 승인 권한이 없는 프로세스는 허가가 살아 있어도 보내지 못한다


def test_killed_writers_never_damage_state(env):
    g = G.gate_for(Config())
    for _ in range(6):
        p = child(HEAD + "print('go', flush=True)\nwhile True: g.after_send(g.before_send(G.P1, 'x'), 200); g.keep()")
        p.stdout.readline()
        time.sleep(0.05)
        p.kill()
        p.wait(10)
    st = g.status()
    assert st["damaged"] is None and st["sent"]["P1"] > 0


def test_status_lists_processes_using_the_key(env):
    G.gate_for(Config()).claim()
    p = child(HEAD + "g.before_send(G.P2, 'usa20101')")
    assert p.wait(30) == 0
    G.gate_for(Config()).before_send(G.P2, "usa20101")
    assert {row["pid"] for row in G.gate_for(Config()).status()["processes"]} == {p.pid, os.getpid()}
