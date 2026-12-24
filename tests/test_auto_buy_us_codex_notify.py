"""Codex 리뷰(1a17bf1) P2 알림 2건: 채널별 결과·재시도 분리, 실패 알림이 긴급 알림과 감시를 막지 않는다."""
from __future__ import annotations

import threading
import time

import pytest

from tests.test_auto_buy_us_engine import MON, env, make_engine  # noqa: F401  (픽스처)
from tests.test_auto_buy_us_review2 import TUE, _open_position, at
from trading.auto_buy_us.store import Store


class Channels:
    """runner.notifier 대역: channels() 로 채널별 전송 함수를 준다."""

    def __init__(self, **ok):
        self.ok, self.sent, self.tried = ok, {k: [] for k in ok}, {k: [] for k in ok}

    def channels(self):
        return {name: (lambda lv, text, name=name: self._send(name, text)) for name in self.ok}

    def _send(self, name, text):
        self.tried[name].append(text.split()[0])
        rule = self.ok[name]
        ok = rule(text) if callable(rule) else rule
        if ok:
            self.sent[name].append(text.split()[0])
        return ok


def _engine(env, notifier):  # noqa: F811
    return make_engine(env.store, env.settings, env.clock, env.market, env.budget, env.factory, lock=env.lock,
                       notifier=notifier)


def _event(env, level, kind):  # noqa: F811
    with env.store.tx() as db:
        Store.event(db, level, kind, env.clock())


def _pending(env):  # noqa: F811
    return [r["kind"] for r in env.q("SELECT kind FROM abu_system_events WHERE notified=0 ORDER BY id")]


def _pump(env, eng, n=1, step=30):  # noqa: F811
    for _ in range(n):
        env.clock.t += step
        eng._notify()


def test_failed_channel_is_retried_without_repeating_the_other(env):  # noqa: F811
    ch = Channels(slack=False, telegram=True)
    eng = _engine(env, ch)
    _event(env, "URGENT", "U1")
    _pump(env, eng)
    assert ch.sent == {"slack": [], "telegram": ["U1"]} and _pending(env) == ["U1"]
    ch.ok["slack"] = True
    _pump(env, _engine(env, ch))                               # 재시작한 엔진도 이미 보낸 채널을 기억한다
    assert ch.sent == {"slack": ["U1"], "telegram": ["U1"]} and _pending(env) == []


def test_old_failures_do_not_block_new_urgent(env):  # noqa: F811
    ch = Channels(slack=lambda text: text.startswith("NEW"))
    eng = _engine(env, ch)
    for i in range(25):
        _event(env, "URGENT" if i % 2 else "WARN", f"OLD{i}")
    _pump(env, eng, 5)
    _event(env, "URGENT", "NEW_URGENT")
    _pump(env, eng)
    assert ch.sent["slack"] == ["NEW_URGENT"]


def test_rejected_message_does_not_block_later_messages(env):  # noqa: F811
    ch = Channels(slack=lambda text: not text.startswith("BAD"))
    eng = _engine(env, ch)
    _event(env, "WARN", "BAD")
    for i in range(3):
        _event(env, "WARN", f"W{i}")
    _pump(env, eng, 40)
    assert ch.sent["slack"] == ["W0", "W1", "W2"] and _pending(env) == ["BAD"]


def test_outage_backs_off_and_recovers(env):  # noqa: F811
    ch = Channels(slack=False)
    eng = _engine(env, ch)
    for i in range(10):
        _event(env, "WARN", f"W{i}")
    _pump(env, eng, 120)                                       # 한 시간 장애
    assert len(ch.tried["slack"]) <= 15
    ch.ok["slack"] = True
    _pump(env, eng, 25)                                        # 최대 간격(10분) 안에 모두 나간다
    assert sorted(ch.sent["slack"]) == [f"W{i}" for i in range(10)] and _pending(env) == []


def test_partial_delivery_gives_up_after_a_day(env):  # noqa: F811
    """한 채널에는 전달됐고 다른 채널이 하루 넘게 실패하면 더 붙잡지 않는다 (상태가 끝없이 쌓이지 않는다)."""
    ch = Channels(slack=True, telegram=False)
    eng = _engine(env, ch)
    _event(env, "WARN", "W")
    _pump(env, eng)
    assert _pending(env) == ["W"]
    env.clock.t += 86400
    _pump(env, eng)
    assert _pending(env) == [] and env.q("SELECT value FROM abu_runtime WHERE key='notify_partial'")[0]["value"] == "{}"


def test_never_delivered_event_is_kept(env):  # noqa: F811
    ch = Channels(slack=False, telegram=False)
    eng = _engine(env, ch)
    _event(env, "URGENT", "U")
    _pump(env, eng, 3)
    env.clock.t += 3 * 86400
    _pump(env, eng)
    assert _pending(env) == ["U"]


def test_hanging_channel_does_not_delay_stop_watch(env, monkeypatch):  # noqa: F811
    """장애 주입: 두 채널 모두 응답이 없어도 tick 은 제한 시간 안에 끝나고 가상 손절은 그대로 실행된다."""
    from trading.auto_buy_us import notify
    monkeypatch.setattr(notify, "NOTIFY_WAIT_SEC", 0.2)
    _open_position(env)
    gate, started = threading.Event(), []

    def hang(level, text):
        started.append(threading.current_thread().name)
        gate.wait(20)
        return False

    class Hanging:
        def channels(self):
            return {"slack": hang, "telegram": hang}
    env.engine.notifier = Hanging()
    for i in range(20):
        _event(env, "URGENT", f"OLD{i}")
    try:
        t0 = time.monotonic()
        env.tick(at(TUE, 10, 0))
        first = time.monotonic() - t0
        env.market.set_price("AAA", 85)
        t0 = time.monotonic()
        env.run(TUE, (10, 1), (10, 5), step=1)
        rest = time.monotonic() - t0
        assert first < 2 and rest < 5
        assert not env.q("SELECT id FROM abu_positions WHERE state='OPEN'")
        assert len(started) == 2                               # 채널마다 동시에 1건만, 스레드가 쌓이지 않는다
    finally:
        gate.set()


def test_late_result_is_collected_next_tick(env, monkeypatch):  # noqa: F811
    from trading.auto_buy_us import notify
    monkeypatch.setattr(notify, "NOTIFY_WAIT_SEC", 0.05)
    gate, sent = threading.Event(), []

    def slow(level, text):
        gate.wait(10)
        sent.append(text)
        return True
    eng = _engine(env, slow)
    _event(env, "URGENT", "U")
    eng._notify()
    assert _pending(env) == ["U"]
    gate.set()
    for _ in range(100):
        if sent and not notify.dispatcher(env.path).busy("default"):
            break
        time.sleep(0.01)
    eng._notify()
    assert len(sent) == 1 and _pending(env) == []


@pytest.mark.parametrize("slack,telegram,want", [("https://hooks.slack.com/services/x", "", ["slack"]),
                                                 ("", "t", ["telegram"]), ("", "", [])])
def test_runner_uses_only_configured_channels(monkeypatch, slack, telegram, want):
    from notifications import slack as sl, telegram as tg
    from trading.auto_buy_us import notify, runner
    monkeypatch.setattr(sl, "SLACK_WEBHOOK_URL", slack)
    monkeypatch.setattr(tg, "TELEGRAM_BOT_TOKEN", telegram)
    monkeypatch.setattr(tg, "TELEGRAM_CHAT_ID", telegram)
    assert list(notify.channels_of(runner.notifier)) == want


def test_runner_notice_retries_only_failed_channel(monkeypatch):
    """OFF 전환·스키마·잠금 알림도 전송에 실패한 채널만 다시 보낸다 (이전: 보내기 전에 완료로 기록)."""
    from trading.auto_buy_us import runner
    ch = Channels(slack=False, telegram=True)
    monkeypatch.setattr(runner, "notifier", ch)
    monkeypatch.setenv("AUTO_BUY_US_RT_MODE", "LIVE")
    runner._SCHEMA_NOTICES.clear()
    runner.auto_buy_us_tick()
    ch.ok["slack"] = True
    runner.auto_buy_us_tick()
    runner.auto_buy_us_tick()
    assert {k: len(v) for k, v in ch.sent.items()} == {"slack": 1, "telegram": 1}


def test_direct_urgent_is_tracked_per_channel(env, monkeypatch):  # noqa: F811
    import sqlite3
    real = Store.set_runtime

    def fake(db, k, value):
        if k == "error_dedupe":
            raise sqlite3.OperationalError("disk I/O error")
        return real(db, k, value)
    monkeypatch.setattr(Store, "set_runtime", staticmethod(fake))
    env.engine._after_close = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("bug"))
    ch = env.engine.notifier = Channels(slack=False, telegram=True)
    env.tick(at(MON, 17))
    ch.ok["slack"] = True
    env.tick(at(MON, 17, 0, 30))
    env.tick(at(MON, 17, 1))
    assert ch.sent["telegram"].count("TICK_ERROR") == 1 and ch.sent["slack"].count("TICK_ERROR") == 1


def test_rejected_urgent_does_not_block_reports(env):  # noqa: F811
    """계속 거절되는 긴급 알림 여러 건이 있어도 일반 알림이 나가고, 새 긴급 알림은 여전히 먼저다."""
    ch = Channels(slack=lambda text: not text.startswith("BAD"))
    eng = _engine(env, ch)
    for i in range(3):
        _event(env, "URGENT", f"BAD{i}")
    for i in range(3):
        _event(env, "WARN", f"W{i}")
    _pump(env, eng, 240)                                       # 두 시간
    assert ch.sent["slack"] == ["W0", "W1", "W2"]
    _event(env, "URGENT", "NEW")
    _pump(env, eng)
    assert ch.sent["slack"][-1] == "NEW" and _pending(env) == ["BAD0", "BAD1", "BAD2"]


def test_channel_recovers_from_a_sender_that_never_returns(env, monkeypatch):  # noqa: F811
    from trading.auto_buy_us import notify
    monkeypatch.setattr(notify, "NOTIFY_WAIT_SEC", 0.05)
    monkeypatch.setattr(notify, "STUCK_SEC", 0.1, raising=False)
    monkeypatch.setattr(notify, "MAX_STUCK", 3, raising=False)
    gate, sent = threading.Event(), []

    def send(level, text):
        if text.startswith("HANG") and not gate.is_set():
            gate.wait(20)
            return False
        sent.append(text.split()[0])
        return True
    eng = _engine(env, send)
    try:
        _event(env, "URGENT", "FIRST")
        _event(env, "URGENT", "HANG")
        _pump(env, eng, 2)
        assert _pending(env) == ["HANG"]                       # 같은 묶음에서 먼저 끝난 결과는 바로 기록한다
        _event(env, "URGENT", "NEW")
        _pump(env, eng, 6)
        assert sent == ["FIRST", "NEW"]
        _pump(env, eng, 60)                                    # 계속 멈춰도 스레드가 무한히 쌓이지 않는다
        assert sum(t.name.startswith("auto-buy-notify") for t in threading.enumerate()) <= notify.MAX_STUCK + 1
    finally:
        gate.set()


def test_one_hanging_message_never_uses_up_the_channel(env, monkeypatch):  # noqa: F811
    """계속 멈추는 한 건은 돌아올 때까지 다시 보내지 않는다. 오래 지나도 새 알림은 나가고, 늦은 성공은 한 번으로 센다."""
    from trading.auto_buy_us import notify
    monkeypatch.setattr(notify, "NOTIFY_WAIT_SEC", 0.05)
    monkeypatch.setattr(notify, "STUCK_SEC", 0.1)
    gate, tried, sent = threading.Event(), [], []

    def send(level, text):
        tried.append(text.split()[0])
        if text.startswith("HANG"):
            gate.wait(20)
        sent.append(text.split()[0])
        return True
    eng = _engine(env, send)
    try:
        _event(env, "URGENT", "HANG")
        for _ in range(30):
            _pump(env, eng, step=600)
            time.sleep(0.02)
        assert tried == ["HANG"]
        _event(env, "URGENT", "NEW")
        _event(env, "WARN", "W")
        _pump(env, eng, 3)
        assert sent == ["NEW", "W"] and _pending(env) == ["HANG"]
    finally:
        gate.set()
    for _ in range(100):
        if "HANG" in sent:
            break
        time.sleep(0.01)
    time.sleep(0.05)
    _pump(env, eng)
    assert sent.count("HANG") == 1 and _pending(env) == []


@pytest.mark.parametrize("late_ok", [True, False])
def test_late_result_does_not_reset_a_newer_backoff(monkeypatch, late_ok):
    """멈췄던 알림이 늦게 끝나도, 그 뒤 다른 알림의 실패로 정해진 채널 대기는 그대로다."""
    from trading.auto_buy_us import notify
    monkeypatch.setattr(notify, "NOTIFY_WAIT_SEC", 0.05)
    monkeypatch.setattr(notify, "STUCK_SEC", 0.1)
    gate, d, tried = threading.Event(), notify.Dispatcher(), []

    def send(level, text):
        tried.append(text)
        if text == "OLD":
            gate.wait(20)
            return late_ok
        return False
    ch, old = {"slack": send}, notify.Item(1, "URGENT", "OLD")
    try:
        d.send(ch, {"slack": [old]}, 0)
        time.sleep(0.15)
        assert d.collect(1) == [("slack", 1, False)]
        for i in range(2, 5):
            assert d.send(ch, {"slack": [notify.Item(i, "URGENT", "NEW")]}, i) == [("slack", i, False)]
    finally:
        gate.set()
    for _ in range(200):
        if not any(t.name == "auto-buy-notify-slack" for t in threading.enumerate()):
            break
        time.sleep(0.01)
    assert d.collect(5) == ([("slack", 1, True)] if late_ok else [])       # 늦은 성공은 그 알림의 성공으로만 센다
    tried.clear()
    assert d.send(ch, {"slack": [notify.Item(4, "URGENT", "NEW")]}, 100) == [] and tried == []     # 184초까지 쉰다
    assert d.send(ch, {"slack": [notify.Item(4, "URGENT", "NEW")]}, 184) == [("slack", 4, False)]
