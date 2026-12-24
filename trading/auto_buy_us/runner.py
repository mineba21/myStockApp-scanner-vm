"""스케줄러 진입점: 프로세스 잠금·스키마 확인·Engine 조립. 오류는 로그 후 {"status": "ERROR"}.

같은 프로세스 안에서는 `_LOCK`(비차단)으로 tick 이 겹치지 않게 하고, 프로세스 사이에서는 저널 경로별 `WorkerLock`
(수명 flock)을 엔진이 첫 SHADOW tick 에서 잡는다. 한 번 잡으면 프로세스가 끝날 때까지 놓지 않는다(모드가 OFF 로
바뀌어도 놓지 않는다, 설계자 결정 5).
"""
from __future__ import annotations

import logging
import threading
import time

from trading.auto_buy_us import report
from trading.auto_buy_us.engine import Engine
from trading.auto_buy_us.limiter import CallBudget
from trading.auto_buy_us.market import build_market_data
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


def notifier(severity, text):
    from notifications.slack import send_slack_message
    from notifications.telegram import send_telegram_message
    prefix = {"URGENT": "🚨 ", "WARN": "⚠️ ", "INFO": ""}.get(severity, "")
    msg = f"{prefix}{PREFIX}{text}"
    sent = False
    for fn in (lambda: send_slack_message(msg), lambda: send_telegram_message(msg, parse_mode="")):
        try:
            sent = bool(fn()) or sent
        except Exception:
            log.warning("%s알림 전송 실패", PREFIX, exc_info=True)
    return sent


def _schema_notice(key, severity, text):
    """저널 테이블을 쓸 수 없으므로 직접 전송. 프로세스·하루 단위 중복 방지."""
    day = time.strftime("%Y-%m-%d")
    if _SCHEMA_NOTICES.get(key) == day:
        return
    _SCHEMA_NOTICES[key] = day
    log.warning("%s%s", PREFIX, text)
    try:
        notifier(severity, text)
    except Exception:
        log.warning("%s스키마 알림 전송 실패", PREFIX, exc_info=True)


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
