"""장애 주입: S01 LIVE 2단계가 진행되는 도중의 장애 (실제 제품 코드 + 가짜 키움 서버 + 가상 시간).

다른 장애 시험: 응답 정체·취소 불명·429·토큰 만료는 test_kiwoom_gate_s01, 다중 프로세스·SIGKILL·잠금 정체(실제 시간)는
test_kiwoom_call_gate."""
from __future__ import annotations

import fcntl
import logging
import os
import threading
from unittest import mock

import pytest

from tests.kiwoom_gate_sim import APP_KEY, ORDER_APIS, START, Sim
from trading import kiwoom_call_gate as G


@pytest.fixture(autouse=True)
def quiet():
    logging.disable(logging.CRITICAL)
    yield
    logging.disable(logging.NOTSET)


class Config:
    app_key, mode = APP_KEY, "real"


def timeline(s):
    return [(round(c.at, 3), c.api, c.ticker, c.status) for c in s.sent("S01")]


def assert_safe(s):
    r = s.result()
    assert (r["oversold"], r["early_replace"], r["shadow_orders"]) == (0, 0, 0)
    assert {c.who for c in s.srv.calls if c.api in ORDER_APIS} <= {"S01"}
    return r


@pytest.mark.parametrize("seed", range(4))
def test_many_stops_at_once_while_shadow_is_in_flight(tmp_path, seed):
    """SHADOW 요청이 나가 있는 순간 4종목이 한꺼번에 하락한다."""
    def run(env):
        s = Sim(env, seed, tmp_path, triggers=4, p2=False)
        for t in s.triggered:
            s.srv.drop_at[t] = START + 107.1              # SHADOW tick(+105초) 진행 중
        return s.run()
    base, s = run("gate_off"), run("gate_shadow")
    assert [c for c in s.sent("SHADOW") if START + 105 <= c.at < START + 118]
    assert timeline(s) == timeline(base)
    assert len(s.srv.orders) == 8 and assert_safe(s)["s01_429"] == base.result()["s01_429"]


def test_fill_between_cancel_request_and_confirmation(tmp_path):
    """취소를 요청한 뒤 확정 전에 추가 체결된다: 확정된 잔량만 다시 판다."""
    s = Sim("gate_shadow", 5, tmp_path, triggers=1)
    s.srv.fill_plan = {0: [(50, 3), (335, 7)], 1: [(30, 10 ** 6)]}
    s.srv.confirm_delay = {0: 60}
    s.run()
    first, second = s.srv.orders
    assert (first.filled, first.cancelled, second.qty) == (7, 3, 3)
    assert first.at + 335 > s.sent("S01", "ust20003")[0].at        # 시험 전제: 취소 요청 뒤의 체결
    assert second.at > first.cancel_at and s.srv.hold["AAA"] == 0
    assert_safe(s)


def test_full_fill_wins_the_race_against_cancel(tmp_path):
    s = Sim("gate_shadow", 5, tmp_path, triggers=1)
    s.srv.fill_plan, s.srv.confirm_delay = {0: [(335, 10)]}, {0: 60}
    s.run()
    assert len(s.srv.orders) == 1 and s.srv.hold["AAA"] == 0
    assert_safe(s)


@pytest.mark.parametrize("when", [100, 330, 480])
def test_damaged_state_never_touches_s01_and_stops_shadow(tmp_path, when):
    base = Sim("gate_off", 3, tmp_path, p2=False).run()
    s = Sim("gate_shadow", 3, tmp_path, p2=False)
    hit = []

    def damage(s):
        if not hit and s.k.now() >= START + when:
            hit.append(s.k.now())
            G.gate_for(Config)._state.write_bytes(b"\0" * 4096)
    s.on_tick = damage
    s.run()
    assert timeline(s) == timeline(base)
    assert hit and not [c for c in s.sent("SHADOW") if c.at > hit[0]]
    assert_safe(s)


@pytest.mark.parametrize("seed", [3, 4, 5])
def test_stuck_lock_adds_almost_nothing_to_s01(tmp_path, monkeypatch, seed):
    """다른 프로세스가 승인기 잠금을 쥔 채 멎었다. 승인기 때문에 기다린 시간은 tick 마다 0.1초 이하(C7), 호출마다 0.05초 이하(C6)이고
    SHADOW 는 멈춘다. (0.04초 차이로 30초 간격 판정이 달라져 조회가 이웃 tick 으로 옮겨갈 수 있어 호출 순서는 비교하지 않는다.)"""
    base = Sim("gate_off", seed, tmp_path, p2=False).run()
    s = Sim("gate_shadow", seed, tmp_path, p2=False)
    held, waits, real = [], [], G.CallGate.before_send

    def measured(gate, level, api):
        ticket = real(gate, level, api)
        waits.append((s.k.now(), ticket.waited))
        return ticket
    monkeypatch.setattr(G.CallGate, "before_send", measured)

    def hold(s):
        if not held and s.k.now() >= START + 60:
            fd = os.open(G.gate_for(Config)._lock_path, os.O_RDWR)
            fcntl.flock(fd, fcntl.LOCK_EX)
            held.append((fd, s.k.now()))
    s.on_tick = hold
    try:
        s.run()
    finally:
        os.close(held[0][0])
    assert 0 < max(w for _, w in waits) <= 0.05
    assert max(sum(w for t, w in waits if b <= t <= e) for b, e, _ in s.ticks) <= 0.1
    at, was = s.result()["at"], base.result()["at"]
    assert at.keys() == was.keys() and max(at[k] - was[k] for k in at) < 1
    assert not [c for c in s.sent("SHADOW") if c.at > held[0][1]]
    assert_safe(s)


class Killed(BaseException):
    pass


class Restarting(Sim):
    """S01 프로세스가 지정한 순간 죽고 40초 뒤 새 프로세스로 다시 뜬다 (메모리 상태를 모두 버리고 저널·승인기 파일만 남는다)."""

    def _s01(self):
        from trading.auto_stop import runner
        from trading.auto_stop.engine import new_owner
        try:
            super()._s01()
        except Killed:
            self.killed_at = self.k.now()
            self.k.sleep(40)
            with mock.patch.object(runner, "_LOCK", threading.Lock()), mock.patch.object(runner, "_OWNER", new_owner()), \
                    mock.patch.object(G, "_GATES", {}):
                super()._s01()

    def kill_when(self, api, phase):
        """phase=before: 서버에 닿기 전 / after: 서버가 처리했지만 응답을 받기 전."""
        send = self.srv.send

        def wrapped(adapter, request, **kw):
            hit = not hasattr(self, "killed_at") and request.headers.get("api-id") == api and self.k.me() == "S01"
            if hit and phase == "before":
                raise Killed
            out = send(adapter, request, **kw)
            if hit:
                raise Killed
            return out
        self.srv.send = wrapped


@pytest.mark.parametrize("api", ["ust20001", "ust20003"])
@pytest.mark.parametrize("phase", ["before", "after"])
def test_kill_in_the_middle_of_an_order_is_never_resent(tmp_path, api, phase):
    """매도·취소 전송 도중 강제 종료 → 재시작: 전송 여부를 모르므로 기존 정책대로 UNKNOWN 이고, 다시 보내지 않는다."""
    s = Restarting("gate_shadow", 5, tmp_path, triggers=1)
    s.srv.fill_plan, s.srv.confirm_delay = {}, {0: 1e9}
    s.kill_when(api, phase)
    s.run(1000)
    assert len(s.sent("S01", api)) == (phase == "after")
    assert s.orders[0]["state"] == ("UNKNOWN" if api == "ust20001" else "CANCEL_UNKNOWN")
    assert [t for t in s.ticks if t[0] > s.killed_at + 120]            # 재시작 뒤 실제로 돌았다
    assert not [c for c in s.sent("SHADOW") if c.at >= s.killed_at]
    assert_safe(s)


def test_shadow_resumes_only_after_restarted_s01_grants_again(tmp_path):
    s = Restarting("gate_shadow", 5, tmp_path, triggers=0, p2=False)
    normal = s.srv.send
    s.kill_when("usa20101", "before")
    armed = s.srv.send
    s.srv.send = lambda *a, **k: (armed if s.k.now() > START + 119 else normal)(*a, **k)
    s.run(600)
    shadow = [c.at for c in s.sent("SHADOW")]
    first_tick_done = next(e for b, e, o in s.ticks if b > s.killed_at and o["status"] == "OK")
    assert [t for t in shadow if t < s.killed_at] and [t for t in shadow if t > first_tick_done]
    assert not [t for t in shadow if s.killed_at < t < first_tick_done]
