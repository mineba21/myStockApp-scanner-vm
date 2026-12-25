"""스케줄러 진입점: 프로세스 잠금·스키마 확인·Engine 조립. 오류는 로그 후 {"status": "ERROR"}.

같은 프로세스 안에서는 `_LOCK`(비차단)으로 tick 이 겹치지 않게 하고, 프로세스 사이에서는 저널 경로별 `WorkerLock`
(수명 flock)을 엔진이 첫 SHADOW tick 에서 잡는다. 한 번 잡으면 프로세스가 끝날 때까지 놓지 않는다(모드가 OFF 로
바뀌어도 놓지 않는다, 설계자 결정 5).
"""
from __future__ import annotations

import logging
import threading
import time

from trading.auto_buy_us import notify, report
from trading.auto_buy_us.engine import Engine
from trading.auto_buy_us.limiter import CallBudget
from trading.auto_buy_us.market import build_market_data, gate_blockers
from trading.auto_buy_us.s01_guard import s01_tick_active
from trading.auto_buy_us.schema import schema_status
from trading.auto_buy_us.settings import Settings
from trading.auto_buy_us.store import Store
from trading.auto_buy_us.worker import WorkerLock

log = logging.getLogger(__name__)
PREFIX = "[자동매수 SHADOW] "
_LOCK = threading.Lock()
_BUDGET: CallBudget | None = None      # 프로세스당 하나: 429 쿨다운·호출 간격·재시작 쿨다운이 tick 을 넘어 유지된다 (R9)
_LOCKS: dict[str, WorkerLock] = {}     # 저널 경로별 수명 잠금 (프로세스 전역, 놓지 않는다)
_SCHEMA_NOTICES: dict = {}


def _budget(settings) -> CallBudget:
    global _BUDGET
    if _BUDGET is None:
        _BUDGET = CallBudget(settings, s01_active=s01_tick_active)
    return _BUDGET


def _worker_lock(journal_path: str) -> WorkerLock:
    lock = _LOCKS.get(journal_path)
    if lock is None:
        lock = _LOCKS[journal_path] = WorkerLock(journal_path)
    return lock


def _channels() -> dict:
    """설정된 알림 채널만. 설정되지 않은 채널을 실패로 세면 알림이 끝나지 않는다."""
    from notifications import slack, telegram

    def fmt(severity, text):
        return {"URGENT": "🚨 ", "WARN": "⚠️ ", "INFO": ""}.get(severity, "") + PREFIX + text
    out = {}
    if (slack.SLACK_WEBHOOK_URL or "").strip():
        out["slack"] = lambda severity, text: slack.send_slack_message(fmt(severity, text))
    if telegram.TELEGRAM_BOT_TOKEN and telegram.TELEGRAM_CHAT_ID:
        out["telegram"] = lambda severity, text: telegram.send_telegram_message(fmt(severity, text), parse_mode="")
    return out


class _Notifier:
    channels = staticmethod(_channels)


notifier = _Notifier()       # 채널별 전송·재시도는 trading.auto_buy_us.notify 가 맡는다


def _schema_notice(key, severity, text):
    """저널 테이블을 쓸 수 없으므로 직접 전송. 채널마다 하루 한 번(프로세스 메모리), 실패한 채널만 다음 tick 에 다시 보낸다."""
    day = time.strftime("%Y-%m-%d")
    try:
        channels = notify.channels_of(notifier)
        todo = [name for name in channels if _SCHEMA_NOTICES.get((key, name)) != day]
        if _SCHEMA_NOTICES.get(key) != day:
            _SCHEMA_NOTICES[key] = day
            log.warning("%s%s", PREFIX, text)
        d, now = notify.dispatcher("runner"), time.time()
        results = d.collect(now)
        for name in todo:
            if (name, ("direct", key), True) not in results:
                d.queue_direct(name, notify.Item(("direct", key), severity, text))
        for name, item, ok in results + d.send(channels, {}, now):
            if ok:
                _SCHEMA_NOTICES[(item[1], name)] = day
    except Exception:
        log.warning("%s스키마 알림 전송 실패", PREFIX, exc_info=True)


def _gate_notice() -> None:
    """공통 승인기가 운영자 조치 전까지 SHADOW 를 막는 사유를 하루 한 번 알린다. 실패해도 tick 에 영향이 없다."""
    try:
        for key, text in gate_blockers().items():
            _schema_notice(f"gate:{key}", "WARN", f"키움 호출 승인기가 SHADOW 조회를 막고 있습니다: {text}")
    except Exception:
        log.warning("%s승인기 상태 확인 실패", PREFIX, exc_info=True)


def auto_buy_us_tick() -> dict:
    """APScheduler 작업. 같은 프로세스의 중복 실행은 `_LOCK` 으로, 프로세스 간은 수명 flock(WorkerLock)으로 막는다."""
    if not _LOCK.acquire(blocking=False):
        return {"status": "BUSY"}
    try:
        settings = Settings.from_env()
        if settings.mode_block:
            _schema_notice("mode_block", "WARN", settings.mode_block)
            return {"status": "OFF", "reason": settings.mode_block}
        if settings.mode != "SHADOW":
            return {"status": "OFF"}
        if not settings.journal_path:
            return {"status": "NO_JOURNAL"}
        st = schema_status(settings.journal_path)
        if not st["schema_ready"]:
            _schema_notice(f"schema:{st['schema_version']}", "WARN",
                           f"저널 스키마가 준비되지 않아 SHADOW 를 건너뜁니다 ({st['schema_error']}). "
                           "배포 작업 'python -m scripts.auto_buy_us_journal_migrate' 가 필요합니다.")
            return {"status": "SCHEMA_NOT_READY", "schema_error": st["schema_error"]}
        _gate_notice()
        from database.models import SessionLocal
        out = Engine(Store(settings.journal_path),
                     lambda budget, force: build_market_data(settings, budget, force_token=force),
                     settings, session_factory=SessionLocal, budget=_budget(settings),
                     lock=_worker_lock(settings.journal_path),
                     notifier=notifier, reporter=report.session_reporter).tick()
        if out.get("status") == "LOCK_REFUSED":
            _schema_notice("lock", "URGENT",
                           f"잠금 파일 이상으로 SHADOW 의 API 호출과 주문 처리를 멈췄습니다: {out.get('reason')}. "
                           "잠금 파일을 확인한 뒤 프로세스를 다시 시작해야 합니다.")
        return out
    except Exception:
        log.error("%stick 실패", PREFIX, exc_info=True)
        return {"status": "ERROR"}
    finally:
        _LOCK.release()
