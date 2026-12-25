"""단일 승인 권한(루프백 포트 점유)과 허가·동시 1건·사용자 양보·쿨다운의 장애 시험. 실제 키움 호출 없음.

P1 재현은 test_kiwoom_gate_p1, S01 LIVE 2단계 도중의 장애는 test_kiwoom_gate_faults."""
from __future__ import annotations

import errno
import json
import os
import signal
import socket
import threading
import time

import pytest
import requests
from requests.adapters import HTTPAdapter

from tests.test_kiwoom_call_gate import (HEAD, T0, Config, allow, child, clock, env, gate, refused, response,  # noqa: F401
                                         send, state_file)
from trading import kiwoom_call_gate as G


def notice(gate, **m):
    """다른 프로세스가 보낸 것처럼 알림을 보낸다. 돌아왔을 때는 반영돼 있다."""
    raw = m.pop("raw", None) or json.dumps({"k": gate.key, "pid": 1, "prog": "other.py", **m}).encode()
    heard, real = threading.Event(), gate._heard

    def hear(data):
        out = real(data)
        heard.set()
        return out
    gate._heard = hear
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.sendto(raw, ("127.0.0.1", G._port(gate.key)))
            assert heard.wait(5)
    finally:
        gate._heard = real


def ok(gate):
    gate.admit_shadow("usa20101")
    gate.release_shadow()


# ── 권한은 하나 ───────────────────────────────────────────────
def test_only_one_process_can_hold_the_authority(env):
    procs = [child(HEAD + "print(g.claim(), flush=True); time.sleep(3)") for _ in range(5)]
    assert sorted(p.stdout.readline().strip() for p in procs) == ["False"] * 4 + ["True"]
    assert not G.gate_for(Config()).claim()
    assert set(G.shadow_blockers(Config())) == {"authority"}
    [p.wait(20) for p in procs]
    assert G.gate_for(Config()).claim() and G.shadow_blockers(Config()) == {}


def test_authority_does_not_depend_on_the_directory(env, monkeypatch, tmp_path):
    """폴더 설정이 다른 프로세스가 떠도 권한은 하나다 (파일 방식에서는 둘이 됐다)."""
    assert G.gate_for(Config()).claim()
    monkeypatch.setenv("KIWOOM_CALL_GATE_DIR", str(tmp_path / "elsewhere"))
    p = child(HEAD + "print(g.claim())")
    assert p.communicate(timeout=30)[0].strip() == "False"


@pytest.mark.parametrize("sig", [signal.SIGKILL, signal.SIGTERM])
def test_grant_and_slot_die_with_the_process(env, sig):
    p = child(HEAD + "g.grant_shadow(time.time()+50); g.admit_shadow('usa20101'); print('in', flush=True); time.sleep(60)")
    assert p.stdout.readline().strip() == "in"
    p.send_signal(sig)
    p.wait(10)
    g = G.gate_for(Config())
    assert g.claim()
    assert "허가" in str(refused(g))                       # 앞선 세대의 허가는 파일에도 없다
    assert b"grant" not in state_file(env).read_bytes()


def test_new_authority_waits_because_the_last_request_is_unknown(env, clock, monkeypatch):
    """앞선 프로세스가 보낸 SHADOW 요청의 끝을 확인할 수 없다: 허가가 있어도 보류한다."""
    monkeypatch.setattr(G, "START_HOLD_SEC", 60.0)
    g = G.gate_for(Config())
    allow(g, clock)
    assert "직후" in str(refused(g))
    clock.t += 59
    allow(g, clock)
    refused(g)
    clock.t += 2
    allow(g, clock)
    ok(g)


def test_forked_child_inherits_nothing_and_blocks_a_successor(env):
    """fork 로 생긴 자식은 허가도 자리도 쓰지 못한다. 부모가 죽어도 자식이 부모의 연결을 쥐고 있는 동안 새 권한은 생기지 않는다."""
    p = child(HEAD + """
import os
g.grant_shadow(time.time() + 50)
time.sleep(1.1)
pid = os.fork()
if pid == 0:
    out = []
    for gate in (g, G.gate_for(SimpleNamespace(app_key='key-a', mode='real'))):
        try:
            gate.admit_shadow('usa20101'); out.append('won')
        except G.ShadowRefused:
            out.append('refused')
    print('child', *out, gate.claim(), flush=True)
    time.sleep(3)
    os._exit(0)
time.sleep(0.5)
g.admit_shadow('usa20101')
print('parent won', flush=True)
os.kill(os.getpid(), 9)
""")
    lines = [p.stdout.readline().strip() for _ in range(2)]
    p.wait(10)
    assert sorted(lines) == ["child refused refused False", "parent won"]
    assert not G.gate_for(Config()).claim()
    deadline = time.time() + 10
    while not G.gate_for(Config()).claim():
        assert time.time() < deadline
        time.sleep(0.2)


def test_frozen_authority_never_delays_others_and_loses_its_grant(env):
    """권한을 가진 프로세스가 멎었다(SIGSTOP): 다른 프로세스의 S01 은 0.05초, 조회는 1초 안에 나가고 다시 움직여도 앞선 S01 호출을 본다."""
    p = child(HEAD + """
g.grant_shadow(time.time() + 50); print('ready', flush=True); sys.stdin.readline()
try:
    g.admit_shadow('usa20101'); print('won')
except G.ShadowRefused as e:
    print(e)
""", stdin=-1)
    assert p.stdout.readline().strip() == "ready"
    os.kill(p.pid, signal.SIGSTOP)
    g = G.gate_for(Config())
    try:
        t = time.perf_counter()
        g.before_send(G.P0, "ust20001")
        assert time.perf_counter() - t < 0.05
        for limit in (1.0, 0.05):                          # 한 번 답이 없으면 한동안 묻지 않는다
            t = time.perf_counter()
            g.before_send(G.P2, "ust21110")
            assert time.perf_counter() - t < limit
        g._silent_until, waits = 0.0, []

        def read():
            t = time.perf_counter()
            g.before_send(G.P2, "ust21110")
            waits.append(time.perf_counter() - t)
        ths = [threading.Thread(target=read) for _ in range(16)]      # 한꺼번에 물어도 차례로 기다리느라 1초를 넘지 않는다
        [x.start() for x in ths]
        [x.join(20) for x in ths]
        assert len(waits) == 16 and max(waits) < 0.5
    finally:
        os.kill(p.pid, signal.SIGCONT)
    time.sleep(1.2)
    assert "다른 프로세스가 S01" in p.communicate("go\n", timeout=20)[0]


# ── S01 tick 과 최종 승인의 경합 ──────────────────────────────────
def race(monkeypatch):
    """S01 tick 시작과 SHADOW 승인을 쉬지 않고 겹친다. tick 이 시작된 뒤에 시작한 승인은 한 건도 통과하지 못한다."""
    monkeypatch.setattr(G, "WINDOW_SEC", 0.0)
    g = G.gate_for(Config())
    monkeypatch.setattr(g, "_save", lambda: None)          # 경합 횟수를 늘리려고 디스크만 뺀다
    assert g.claim()
    stop, bad, won = threading.Event(), [], []

    def shadow():
        while not stop.is_set():
            before = (G._S01.epoch, G._S01.running)
            try:
                g.admit_shadow("usa20101")
            except G.ShadowRefused:
                continue
            won.append(1)
            if before[1] and before == (G._S01.epoch, G._S01.running):      # 같은 tick 이 도는 동안 시작해서 통과했다
                bad.append(before)
            g.release_shadow()
    ths = [threading.Thread(target=shadow) for _ in range(3)]
    [t.start() for t in ths]
    try:
        end = time.time() + 4
        while time.time() < end:
            epoch = G.s01_started()
            time.sleep(0.0005)
            G.s01_finished()
            with g._mem:
                now = time.time()
                g._grant = (epoch, now, now + 5, time.monotonic() + 5)
            time.sleep(0.0005)
    finally:
        stop.set()
        [t.join(10) for t in ths]
    return won, bad


def test_no_admission_after_a_tick_has_started(env, monkeypatch):
    won, bad = race(monkeypatch)
    assert len(won) > 100 and bad == []


def test_the_race_above_would_catch_a_missing_check(env, monkeypatch):
    """위 시험이 실제로 경합을 잡아내는지: tick 상태를 보지 않는 승인기라면 위반이 나온다."""
    monkeypatch.setattr(G.CallGate, "_grant_alive", lambda self: self._grant is not None)
    assert race(monkeypatch)[1]


def test_late_grant_of_a_finished_tick_is_void(gate, clock):
    """뒤쪽 스레드가 늦어 다음 tick 이 시작된 뒤에 허가를 주려 한다."""
    epoch = G.s01_started()
    G.s01_finished()
    G.s01_started()
    assert not gate.grant_shadow(clock() + 20, epoch)
    refused(gate)
    G.s01_finished()
    refused(gate)
    assert gate.grant_shadow(clock() + 20)
    ok(gate)


# ── 다른 프로세스의 알림 ─────────────────────────────────────────
@pytest.mark.parametrize("level", [G.P0, G.P1])
def test_s01_in_another_process_ends_the_grant(gate, clock, level):
    allow(gate, clock)
    notice(gate, op="send", lv=level)
    clock.t += 5
    allow(gate, clock)
    assert "다른 프로세스가 S01" in str(refused(gate))
    clock.t += G.FOREIGN_S01_SEC
    allow(gate, clock)
    ok(gate)


def test_notice_that_just_arrived_is_read_before_the_final_decision(env, clock, monkeypatch):
    """받는 스레드가 아직 깨어나지 않았어도, 커널에 도착해 있는 S01 알림을 승인 직전에 읽는다."""
    monkeypatch.setattr(G.CallGate, "_listen", lambda self: None)
    g = G.gate_for(Config())
    allow(g, clock)
    saved = g._save

    def save_then_notice():                                # 마지막 순간: 첫 확인과 저장이 끝난 뒤에 도착했다
        saved()
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.sendto(json.dumps({"k": g.key, "op": "send", "lv": 0, "pid": 1, "prog": "x"}).encode(),
                     ("127.0.0.1", G._port(g.key)))
        assert G._readable(g._sock, 5)                     # macOS 의 루프백 전달은 sendto 가 끝난 직후가 아닐 수 있다
    monkeypatch.setattr(g, "_save", save_then_notice)
    assert "다른 프로세스가 S01" in str(refused(g))


def test_429_seen_by_another_process_blocks_and_survives_restart(gate, clock, env):
    notice(gate, op="429", until=clock() + 300)
    allow(gate, clock)
    assert "429" in str(refused(gate))
    assert gate.keep()
    gate.close()
    g = G.gate_for(Config())
    clock.t += 200
    allow(g, clock)
    assert "429" in str(refused(g))


@pytest.mark.parametrize("raw", [b"", b"\xff\x00", b"[]", b'{"k":"other","op":"send"}', b'{"op":"grant"}'])
def test_unreadable_notice_blocks_shadow_for_a_while(gate, clock, raw):
    if raw == b"":
        raw = b" "
    allow(gate, clock)
    notice(gate, raw=raw)
    assert "알림" in str(refused(gate))


@pytest.mark.parametrize("op", ["grant", "clear_damage", "release"])
def test_no_notice_can_loosen_anything(gate, clock, op):
    send(gate, status=429)
    notice(gate, op=op, until=clock() + 1000)
    clock.t += 30
    refused(gate)
    assert gate.status()["cooldown_until"] > clock()


def test_user_read_of_another_process_waits_for_shadow_too(env):
    """다른 프로세스의 화면 조회 묶음도 SHADOW 1건이 창에서 빠질 때까지만 (최대 1초) 기다린다 (C10)."""
    g = G.gate_for(Config())
    g.grant_shadow(time.time() + 40)
    p = child(HEAD + """
print('ready', flush=True); sys.stdin.readline()
out = []
for api in ['ust21110'] * 6 + ['ust20001', 'oauth']:
    t = time.perf_counter(); g.after_send(g.before_send(G.P2, api), 200); out.append(round(time.perf_counter() - t, 3))
print(*out)
""", stdin=-1)
    assert p.stdout.readline().strip() == "ready"
    g.admit_shadow("usa20101")
    g.release_shadow()
    waits = [float(x) for x in p.communicate("go\n", timeout=20)[0].split()]
    assert 0.5 < max(waits[:6]) <= 1.05 and max(waits[6:]) < 0.05
    assert g.status()["sent"] == {"P3": 1, "P2": 8}


def test_cli_status_of_a_running_app_comes_from_the_authority(env):
    p = child(HEAD + "g.claim(); g.before_send(G.P1, 'usa20101'); print('up', flush=True); time.sleep(30)")
    assert p.stdout.readline().strip() == "up"
    try:
        st = G.gate_for(Config()).status()
        assert st["authority"].startswith(f"{p.pid}-") and st["sent"] == {"P1": 1}
    finally:
        p.kill()
        p.wait(10)


# ── 디스크 ───────────────────────────────────────────────────
@pytest.mark.parametrize("name", ["open", "pread", "pwrite", "fstat"])
def test_any_failing_file_call_blocks_shadow_only(gate, clock, monkeypatch, name):
    allow(gate, clock)
    clock.t += 2

    def fail(*a, **k):
        raise OSError(errno.EIO, "disk")
    with monkeypatch.context() as m:
        m.setattr(os, name, fail)
        send(gate, G.P0)
        clock.t += 2
        assert "기록" in str(refused(gate))
        assert not gate.keep()                             # 정기 저장이 실패하면 허가도 거둔다
    refused(gate)
    allow(gate, clock)
    ok(gate)


def test_background_work_never_piles_up_while_the_disk_hangs(monkeypatch):
    monkeypatch.setattr(G, "_JOBS", G.queue.SimpleQueue())
    monkeypatch.setattr(G, "_WORKER", None)
    release, done = threading.Event(), []
    t = time.perf_counter()
    accepted = [G.in_background(lambda: release.wait(20)), *(G.in_background(lambda: done.append(1)) for _ in range(500))]
    assert time.perf_counter() - t < 0.5 and G._JOBS_MAX <= sum(accepted) <= G._JOBS_MAX + 2
    release.set()
    deadline = time.time() + 5
    while len(done) < sum(accepted) - 1 and time.time() < deadline:
        time.sleep(0.01)
    assert len(done) == sum(accepted) - 1


def test_moved_state_file_withdraws_the_grant_but_not_the_cooldown_or_damage(gate, clock, env):
    allow(gate, clock)
    send(gate, status=429, retry_after="500")
    assert gate.keep()
    state_file(env).rename(env / "gone")
    clock.t += 100
    allow(gate, clock)
    assert "429" in str(refused(gate))
    gate._damaged = {"at": 0, "why": "x"}
    assert gate.keep()
    state_file(env).unlink()
    assert gate.keep() and gate.status()["damaged"]        # 파일을 지우는 것은 해제가 아니다


def test_operator_can_clear_damage_from_another_process(gate, clock, env):
    allow(gate, clock)
    state_file(env).write_bytes(b"x")
    assert "손상" in str(refused(gate))
    assert gate.keep()
    p = child(HEAD + "g.clear_damage(); print(g.status()['damaged'])")
    p.communicate(timeout=30)
    clock.t += 2
    allow(gate, clock)
    ok(gate)


# ── 시계 ─────────────────────────────────────────────────────
@pytest.mark.parametrize("jump", [-3600, 3600])
def test_wall_clock_jump_never_opens_shadow(env, monkeypatch, jump):
    """NTP 보정 등으로 벽시계가 뛰어도 쿨다운이 짧아지거나 끝난 허가가 살아나지 않는다."""
    wall, mono = [T0], [500.0]
    monkeypatch.setattr(G, "_now", lambda: wall[0])
    monkeypatch.setattr(G, "_mono", lambda: mono[0])
    g = G.gate_for(Config())
    g.grant_shadow(wall[0] + 20)
    wall[0] += jump
    refused(g)
    g.after_send(g.before_send(G.P1, "x"), 429, "120")
    wall[0] -= jump
    for _ in range(11):
        wall[0] += 10
        mono[0] += 10
        g.grant_shadow(wall[0] + 5)
        assert "429" in str(refused(g))
    wall[0] = T0 + 10_000
    mono[0] += 12
    g.grant_shadow(wall[0] + 20)
    if jump < 0:
        ok(g)
    wall[0] -= 100                                         # 허가를 준 시각보다 앞으로 갔다
    refused(g)


# ── 화면을 쓰는 사람 ───────────────────────────────────────────
@pytest.fixture
def users(monkeypatch, gate, clock):
    monkeypatch.setattr(G, "USER_ABSENT_SEC", 120.0)
    return gate


def burst(gate, clock):
    for _ in range(6):
        send(gate, G.P2, "ust21110")
        clock.t += 0.3


def test_shadow_waits_for_proof_that_nobody_uses_the_screen(users, clock):
    allow(users, clock)
    assert "화면" in str(refused(users))
    clock.t += 121
    allow(users, clock)
    ok(users)


def test_shadow_only_uses_the_first_half_of_the_shortest_quiet_time(users, clock):
    burst(users, clock)
    clock.t += 5
    allow(users, clock)
    assert "화면" in str(refused(users))                   # 간격을 아직 관측하지 못했다
    for gap in (70, 44, 90):
        clock.t += gap
        burst(users, clock)
    last = clock.t - 0.3
    clock.t = last + 1.1
    allow(users, clock)
    ok(users)
    clock.t = last + 21                                    # 가장 짧은 간격(44.3+5초쯤)의 절반 안
    allow(users, clock)
    ok(users)
    clock.t = last + 24.5
    allow(users, clock)
    assert "화면" in str(refused(users))
    clock.t = last + 121                                   # 자리를 비웠다
    allow(users, clock)
    ok(users)
    burst(users, clock)                                    # 돌아왔다: 앞선 간격은 더 이상 근거가 아니다
    clock.t += 2
    allow(users, clock)
    assert "화면" in str(refused(users))


# ── HTTP 200 본문의 한도 초과 ────────────────────────────────────
@pytest.mark.parametrize("body,hit", [
    ('{"return_code":5,"return_msg":"허용된 요청 개수를 초과하였습니다[1700:허용된 요청 개수를 초과하였습니다]"}', True),
    ('{"return_code":1700,"return_msg":"x"}', True),
    ('{"return_code":0,"cur_prc":"1700","return_msg":"정상"}', False),
    ('{"return_code":3,"return_msg":"인증에 실패했습니다[8005:Token이 유효하지 않습니다]"}', False), ("", False)])
def test_limit_reported_in_a_200_body_rests_shadow_and_nothing_else(gate, clock, monkeypatch, body, hit):
    monkeypatch.setattr(HTTPAdapter, "send", lambda self, request, **kw: response(200, body.encode()))
    with G.priority(G.P0):
        r = G.GatedSession(Config()).post("https://api.kiwoom.com/x", headers={"api-id": "ust20001"}, json={})
    assert r.status_code == 200 and r.text == body
    assert (gate.status()["cooldown_until"] is not None) == hit and gate.status()["sent"] == {"P0": 1}


def test_gate_off_does_not_look_at_bodies(env, monkeypatch):
    monkeypatch.setenv("KIWOOM_CALL_GATE", "OFF")
    monkeypatch.setattr(HTTPAdapter, "send", lambda self, request, **kw: response(200, b"[1700:x]"))
    monkeypatch.setattr(G, "limit_in_body", lambda r: pytest.fail("OFF 인데 본문을 봤다"))
    assert isinstance(G.GatedSession(Config()).post("https://api.kiwoom.com/x"), requests.Response)
    assert G._GATES == {} or all(g.directory != str(env) for g in G._GATES.values())


# ── S01 runner ───────────────────────────────────────────────
@pytest.mark.parametrize("where", ["s01_started", "in_background", "s01_finished", "enabled"])
def test_runner_always_releases_its_lock(monkeypatch, where):
    from trading.auto_stop import runner
    from trading.auto_stop.settings import Settings
    monkeypatch.setattr(runner, "_tick", lambda: ({"status": "OK"}, Settings.from_env(), lambda: False))

    def boom(*a, **k):
        raise RuntimeError(where)
    with monkeypatch.context() as m:
        m.setattr(G, where, boom)
        try:
            runner.auto_stop_us_tick()
        except RuntimeError:
            assert where == "s01_finished"
    assert not runner._LOCK.locked()
    G.s01_finished()
    assert runner.auto_stop_us_tick() == {"status": "OK"}


def test_runner_releases_its_lock_when_the_clock_fails(monkeypatch):
    from trading.auto_stop import runner
    monkeypatch.setattr(runner.time, "time", lambda: 1 / 0)
    try:
        out = runner.auto_stop_us_tick()
    except ZeroDivisionError:                              # 로그 기록도 같은 시계를 쓴다
        out = None
    monkeypatch.undo()
    assert out in (None, {"status": "ERROR"}) and not runner._LOCK.locked() and not G._S01.running
