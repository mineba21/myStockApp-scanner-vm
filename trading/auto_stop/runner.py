"""스케줄러 진입점과 실 브로커 조립.

이 tick 은 모드가 OFF여도 실행한다: 과거 LIVE/SHADOW 주문의 대조와 종료 판정은 모드와 무관하다.
신규 감시·주문은 engine 이 mode 와 실거래 스위치를 보고 결정한다.
"""
from __future__ import annotations

import contextvars
import logging
import os
import threading
import time

from trading.auto_stop import settings as S
from trading.auto_stop.brokers import LiveStopSellBroker, ShadowBroker
from trading.auto_stop.engine import Engine, new_owner
from trading.auto_stop.schema import schema_status
from trading.auto_stop.store import EVENT_OPEN_STATES, UNRESOLVED, AutoStopStore
from trading import kiwoom_call_gate
from trading.kiwoom_call_gate import P1, SHADOW_GUARD_SEC, priority
from trading.kiwoom_readonly import KiwoomError

log = logging.getLogger(__name__)
_OWNER = new_owner()          # 프로세스당 하나 (lease 소유자)
_LOCK = threading.Lock()


class ReadAccessBlocked(KiwoomError):
    """조회 조건이 꺼져 있어 증권사에 접근하지 않음."""


def store_or_none(*, allow_compatible=False):
    """스키마가 준비된 저널의 store. 스키마가 없거나 다르면 None (DDL·파일 생성 없음)."""
    path = S.Settings.from_env().journal_path
    if not path:
        return None
    st = schema_status(path)
    if st["schema_ready"] or (allow_compatible and st["reconcile_compatible"]):
        return AutoStopStore(path)
    return None


_SCHEMA_NOTICES: dict = {}


def _schema_notice(key, severity, text, notify=None):
    """스키마 문제 알림 (outbox 테이블을 쓸 수 없으므로 직접 전송, 프로세스·하루 단위 중복 방지)."""
    day = time.strftime("%Y-%m-%d")
    if _SCHEMA_NOTICES.get(key) == day:
        return
    _SCHEMA_NOTICES[key] = day
    log.warning("[자동손절] %s", text)
    try:
        (notify or notifier)(severity, text)
    except Exception:
        log.warning("[자동손절] 스키마 알림 전송 실패", exc_info=True)


MANUAL_CHECK = ("키움 앱 account1 미국 주문내역에서 미체결 매도를 직접 확인하고 필요하면 앱에서 취소하세요. "
                "복구: docs/auto_stop_sell.md '저널 스키마와 Migration'.")


def schema_gate(settings, notify=None):
    """(진행 여부, schema_block, 상태). 스키마가 없으면 OFF 는 조용히 건너뛰고 SHADOW·LIVE 는 차단 알림."""
    st = schema_status(settings.journal_path)
    if st["schema_ready"]:
        return True, None, st
    live_open = st["live_unresolved_orders"] or 0
    if st["reconcile_compatible"]:
        block = f"자동 손절 스키마 불일치로 신규 주문 차단 ({st['schema_error']})"
        if settings.mode != "OFF" or live_open:
            _schema_notice(f"compat:{st['schema_version']}", "URGENT" if live_open or settings.mode == "LIVE"
                           else "WARN", f"[자동손절] {block}. 기존 주문 대조는 계속합니다."
                           + (f" LIVE 미확정 주문 {live_open}건." if live_open else ""), notify)
        return True, block, st
    if st["auto_stop_objects"] or live_open:
        # 자동 손절 기록이 있는데 구조를 신뢰할 수 없다: 대조 불가 → 증권사 직접 확인
        _schema_notice(f"broken:{st['schema_version']}:{st['auto_stop_objects']}", "URGENT",
                       f"[자동손절 URGENT] 저널 스키마 문제로 주문 대조를 할 수 없습니다 ({st['schema_error']}). "
                       + MANUAL_CHECK, notify)
    elif settings.mode != "OFF":
        _schema_notice(f"missing:{settings.mode}", "URGENT" if settings.mode == "LIVE" else "WARN",
                       f"[자동손절] {settings.mode} 모드지만 저널 스키마가 없어 감시·주문을 하지 않습니다 "
                       f"({st['schema_error']}). 배포 작업 'python -m scripts.auto_stop_journal_migrate'가 필요합니다.",
                       notify)
    return False, None, st


# 엔진이 브로커를 만드는 동안만 설정하는 최초 발급 검사 (AuthRecovery.issue_gate: 발급 cooldown). 캐시에 유효 토큰이
# 있으면 부르지 않는다. 브로커 팩토리 시그니처(mode)는 그대로 둔다.
ISSUE_GATE: "contextvars.ContextVar" = contextvars.ContextVar("auto_stop_issue_gate", default=None)
# 최초 발급의 조회 시간 예산 (clock, deadline). 엔진이 lease 를 갱신한 직후 설정한다.
ISSUE_BUDGET: "contextvars.ContextVar" = contextvars.ContextVar("auto_stop_issue_budget", default=None)


def live_reader(*, allow_orders=False):
    reason = S.read_access_block_reason()
    if reason:
        raise ReadAccessBlocked(reason)
    from trading.auto_stop.brokers import http_meter
    from trading.kiwoom_readonly import KiwoomConfig, KiwoomReadOnlyClient
    from web.kiwoom_holdings import get_token_entry
    config = KiwoomConfig.from_profile(S.ACCOUNT_PROFILE)
    client = KiwoomReadOnlyClient(config)
    meter = http_meter(client)                 # 최초 토큰 발급 요청부터 실제 HTTP 전송을 센다
    budget, lock_timeout = ISSUE_BUDGET.get(), None
    if budget is not None and meter is not None:
        clock, deadline = budget
        meter.clock, meter.deadline = clock, deadline        # 잠금 대기 뒤 예산이 지났으면 발급 요청을 보내지 않는다
        lock_timeout = max(0.0, deadline - clock())
    try:
        entry = get_token_entry(S.ACCOUNT_PROFILE, config, client, reason="auto_stop_tick", gate=ISSUE_GATE.get(),
                                lock_timeout=lock_timeout)
    except Exception as exc:
        try:
            exc.http_counts = meter.pop() if meter is not None else {}   # 실패한 발급의 HTTP 도 엔진이 집계한다
        except Exception:
            pass
        raise
    finally:
        if meter is not None:
            meter.deadline = None
    return LiveStopSellBroker(config, client=client, token=entry.token, token_gen=entry.gen,
                              allow_orders=allow_orders)


def broker_factory(mode):
    if mode == "LIVE":
        # 주문 객체는 모든 실거래 스위치가 켜졌을 때만 만든다. 전송 직전 재검증은 store.claim_* 에서 다시 한다.
        return live_reader(allow_orders=S.live_order_block_reason() is None)
    if mode == "SHADOW":
        # SHADOW 는 조회 전용 어댑터만 쓴다. STRESS 를 포함한 모든 가상 모델은 실주문 객체가 없다.
        return ShadowBroker(live_reader(allow_orders=False), S.Settings.from_env().shadow_fill_model)
    raise ValueError(mode)


def notifier(severity, text):
    from notifications.slack import send_slack_message
    from notifications.telegram import send_telegram_message
    from trading.auto_stop.first_sell import HEADER
    prefix = {"URGENT": "🚨 ", "WARN": "⚠️ ", "INFO": ""}.get(severity, "")
    if text.startswith(HEADER):  # Slack 실패를 Telegram 성공으로 덮지 않는다.
        return send_slack_message(prefix + text)
    sent = False
    for fn in (lambda: send_slack_message(prefix + text),
               lambda: send_telegram_message(prefix + text, parse_mode="")):
        try:
            sent = bool(fn()) or sent
        except Exception:
            log.warning("[자동손절] 알림 전송 실패", exc_info=True)
    return sent


def _offer_shadow(epoch, *, started, settings, clear, next_run_at=None):
    """tick 이 끝난 뒤 승인기의 뒤쪽 스레드에서 돈다: 승인 권한·기록을 유지하고, 자동매수 SHADOW 가 켜져 있으면 다음 S01 tick 전까지
    허가한다. 프로필·저널을 읽으므로 S01 스레드에서 부르지 않는다. S01 은 결과를 기다리지도 쓰지도 않으며, 실패하면 SHADOW 가 멈출 뿐이다."""
    from trading.kiwoom_readonly import KiwoomConfig
    if S.read_access_block_reason():
        return
    gate = kiwoom_call_gate.gate_for(KiwoomConfig.from_profile(S.ACCOUNT_PROFILE))
    if gate is None or not gate.keep() or os.getenv("AUTO_BUY_US_RT_MODE", "").strip().upper() != "SHADOW":
        return
    if clear():
        _grant(gate, epoch, started=started, tick_sec=settings.tick_sec, next_run_at=next_run_at)


def _grant(gate, epoch, *, started, tick_sec, next_run_at=None):
    """다음 S01 tick 예정 SHADOW_GUARD_SEC 전까지. 예정 시각은 이른 쪽을 쓴다 (늦게 시작한 tick 이 뒤로 늘리지 않게).
    epoch: 이 허가를 준 tick 의 세대. 다음 tick 이 시작되면 저절로 무효가 된다."""
    planned = next_run_at() if next_run_at else None
    gate.grant_shadow(min(started + tick_sec, planned or started + tick_sec) - SHADOW_GUARD_SEC, epoch)


def _nothing_to_do(store, out) -> bool:
    """S01 에 진행 중인 주문·청산·장애 보류·인증 장애가 없는지. LIVE 만 본다 (가상 주문은 주문 TR 을 쓰지 않는다)."""
    if out.get("status") != "OK" or out.get("hold") or out.get("schema_block"):
        return False
    if (store.runtime_get(f"auth_state:{S.ACCOUNT_PROFILE}") or {}).get("open"):
        return False
    return not (store.orders(states=UNRESOLVED, mode="LIVE") or store.events(states=EVENT_OPEN_STATES, mode="LIVE")
                or store.positions(mode="LIVE", states=("EXITING",)))


def auto_stop_us_tick(next_run_at=None):
    """APScheduler 작업. 같은 프로세스 안의 중복 실행은 잠금으로, 프로세스 간은 lease 로 막는다.
    next_run_at: 다음 실행 예정 시각을 주는 함수 (SHADOW 허가 시간 계산용, 없으면 tick 주기로 계산)."""
    if not _LOCK.acquire(blocking=False):
        return {"status": "BUSY"}
    try:
        epoch, started = kiwoom_call_gate.s01_started(), time.time()       # 앞선 SHADOW 허가는 여기서 모두 무효가 된다 (메모리)
        with priority(P1):
            out, settings, clear = _tick()
        if kiwoom_call_gate.enabled():
            kiwoom_call_gate.in_background(lambda: _offer_shadow(epoch, started=started, settings=settings, clear=clear,
                                                                 next_run_at=next_run_at))
        return out
    except Exception:
        log.error("[자동손절] tick 실패", exc_info=True)
        return {"status": "ERROR"}
    finally:
        try:
            kiwoom_call_gate.s01_finished()
        finally:
            _LOCK.release()


def _tick():
    """(결과, 설정, SHADOW 허가 조건을 확인하는 함수)."""
    settings = S.Settings.from_env()
    if not settings.journal_path:
        return {"status": "NO_JOURNAL"}, settings, lambda: False
    go, block, st = schema_gate(settings)
    if not go:
        unused = settings.mode == "OFF" and not st["auto_stop_objects"] and not st["live_unresolved_orders"]
        return ({"status": "SCHEMA_NOT_READY", "mode": settings.mode, "schema_error": st["schema_error"]}, settings,
                lambda: unused)
    store = AutoStopStore(settings.journal_path)
    out = Engine(store, broker_factory, owner=_OWNER, notifier=notifier, schema_block=block).tick()
    return out, settings, lambda: _nothing_to_do(store, out)
