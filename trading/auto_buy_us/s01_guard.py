"""S01 자동손절 tick 진행 여부 (읽기 전용, 2026-12-24 통합).

S01 runner 는 tick 동안 프로세스 잠금 `_LOCK` 을 쥔다. 여기서는 잠겨 있는지만 본다: 잠금을 잡지도, S01 저널을 열지도 않는다.
같은 프로세스에서만 유효하다 (운영은 uvicorn worker 1개). 이미 나간 SHADOW 요청 1건과의 겹침은 막지 못한다 —
App Key 전체의 우선권 보장은 공통 승인기(S01 변경, 별도 승인)가 필요하다.
"""
from __future__ import annotations


def s01_tick_active() -> bool:
    from trading.auto_stop import runner
    return runner._LOCK.locked()


def s01_watching(now: float) -> bool:
    """S01 이 SHADOW/LIVE 모드이고 지금 정규장인가 (토큰 발급을 S01 에 맡길 시간). 거래 달력은 S01 설정을 쓴다."""
    from trading.auto_stop.settings import Settings
    from trading.auto_stop.us_calendar import market_clock
    s = Settings.from_env()
    return s.mode != "OFF" and market_clock(now, s).is_open


def s01_issue_cooldown_sec() -> int:
    """S01 의 발급 실패 cooldown. 이 시간에는 S01 이 토큰이 필요해도 발급을 시도하지 않는다."""
    from trading.auto_stop.settings import Settings
    return Settings.from_env().auth_cooldown_sec
