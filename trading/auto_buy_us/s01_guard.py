"""S01 자동손절 tick 진행 여부 (읽기 전용, 2026-12-24 통합).

S01 runner 는 tick 동안 프로세스 잠금 `_LOCK` 을 쥔다. 여기서는 잠겨 있는지만 본다: 잠금을 잡지도, S01 저널을 열지도 않는다.
같은 프로세스에서만 유효하다 (운영은 uvicorn worker 1개). App Key 전체의 우선권은 공통 승인기(trading/kiwoom_call_gate)가 맡고,
여기서는 그보다 먼저 싸게 확인한다.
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
