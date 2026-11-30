"""스케줄러 진입점: 프로세스 잠금·스키마 확인·Engine 조립. 오류는 로그 후 {"status": "ERROR"}."""
from __future__ import annotations

import logging
import os
import socket
import threading
import time
import uuid

from trading.auto_buy_us import report
from trading.auto_buy_us.engine import Engine
from trading.auto_buy_us.limiter import CallBudget
from trading.auto_buy_us.market import build_market_data
from trading.auto_buy_us.schema import schema_status
from trading.auto_buy_us.settings import Settings
from trading.auto_buy_us.store import Store

log = logging.getLogger(__name__)
PREFIX = "[자동매수 SHADOW] "
_OWNER = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"   # 프로세스당 하나 (lease 소유자)
_LOCK = threading.Lock()
_BUDGET: CallBudget | None = None      # 프로세스당 하나: 429 쿨다운·호출 간격이 tick 을 넘어 유지된다 (R9)
_SCHEMA_NOTICES: dict = {}


def _budget(settings) -> CallBudget:
    global _BUDGET
    if _BUDGET is None:
        _BUDGET = CallBudget(settings, require_state=True)   # 저널 영속 상태 없이는 보내지 않는다
    return _BUDGET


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
    """APScheduler 작업. 같은 프로세스의 중복 실행은 잠금으로, 프로세스 간은 lease 로 막는다."""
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
        return Engine(Store(settings.journal_path),
                      lambda budget, force: build_market_data(settings, budget, force_token=force),
                      settings, session_factory=SessionLocal, budget=_budget(settings), owner=_OWNER,
                      notifier=notifier, reporter=report.session_reporter).tick()
    except Exception:
        log.error("%stick 실패", PREFIX, exc_info=True)
        return {"status": "ERROR"}
    finally:
        _LOCK.release()
