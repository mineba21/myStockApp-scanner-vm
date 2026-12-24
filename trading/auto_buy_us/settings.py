"""자동매수 RT1 SHADOW 설정. env 는 모드·저널·킬스위치·추가 휴장일·검증 토큰만 받고 나머지는 상수."""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import date, time
from decimal import Decimal
from pathlib import Path

from trading.auto_buy_us.paths import journal_conflict

STRATEGY_VERSION = "RT1"
FILL_MODEL = "CUR_V1"
OPEN_CHECK_BASIS = "FIRST_QUOTE"
ACCOUNT_PROFILE = "account1"

STRATEGIES = {
    "B00": {"pool": "B00", "topn": None},
    "B00N": {"pool": "B00", "topn": 2},
    "B01": {"pool": "B01", "topn": 2},
}
RISK = {"RISK_PCT": 0.75, "MAX_TOTAL_HEAT_PCT": 4.0, "MAX_POSITION_PCT": 15.0,
        "MIN_R_PCT": 3.0, "MAX_R_PCT": 15.0}
SECTOR_CAP_PCT = 35.0
SLEEVE_PCT = Decimal("0.30")
LIMIT_PCT = Decimal("0.01")
CHASE_PCT = Decimal("0.07")
COSTS = {"buy_commission": 0.0025, "sell_commission": 0.0025, "sell_tax": 0.0000278, "slippage_bp": 10}

MODES = ("OFF", "SHADOW")

# 장전 프리마켓 검사 (rev4 1.3, H2). 모두 미국 동부시간(ET) 벽시계 시각이다.
PREOPEN_START = time(9, 25)          # 장전 창 시작 (포함)
PREOPEN_END = time(9, 29, 30)        # 장전 창 끝 (제외). 이 시각 이후 첫 tick 에서 미응답 종목을 보류한다
PREMARKET_START = time(4, 0)         # 미국 프리마켓 시작. 이보다 이른 시세 시각은 프리마켓 관측이 아니다

# 실제 VM 조회로 응답 계약을 확인한 뒤에만 켜는 검증 토큰 (rev4 1.2). 기본은 빈 집합.
PREOPEN_TOKEN = "USA20101_PREOPEN"       # usa20101 이 개장 전에 당일 프리마켓 가격·시각을 준다
HIGH_TOKEN = "USA20101_HIGH_SCOPE"       # usa20101 high_pric 가 정규장 고가(또는 프리마켓 포함 당일 고가)다
VERIFIED_TOKENS = frozenset({PREOPEN_TOKEN, HIGH_TOKEN})

log = logging.getLogger(__name__)


def _flag(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in ("1", "true", "yes", "on")


def _dates(name: str) -> tuple[frozenset, str | None]:
    out, bad = set(), []
    for part in os.getenv(name, "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            out.add(date.fromisoformat(part).isoformat())
        except ValueError:
            bad.append(part)
    reason = f"{name}에 잘못된 날짜가 있습니다: {', '.join(bad)}" if bad else None
    return frozenset(out), reason


def _verified(name: str) -> frozenset:
    """쉼표 구분 검증 토큰. 모르는 토큰은 무시하고 경고만 남긴다 (모드를 끄지 않는다: 토큰이 없으면 그 시세를 쓰지 않을 뿐)."""
    out, unknown = set(), []
    for part in os.getenv(name, "").split(","):
        token = part.strip().upper()
        if not token:
            continue
        if token in VERIFIED_TOKENS:
            out.add(token)
        else:
            unknown.append(part.strip())
    if unknown:
        log.warning("[자동매수 SHADOW] %s 에 모르는 검증 토큰이 있어 무시합니다: %s", name, ", ".join(unknown))
    return frozenset(out)


def _path_block(journal: str, s01: str) -> str | None:
    """저널 경로 때문에 OFF 로 두는 사유. 예외를 내지 않는다 (내면 스케줄러 시작을 막는다)."""
    try:
        if s01 and Path(journal).expanduser().resolve() == Path(s01).expanduser().resolve():
            return "RT 저널 경로가 S01 주문 저널(SCANNER_ORDER_JOURNAL_PATH)과 같아 OFF 로 처리합니다."
        conflict = journal_conflict(journal)
    except (OSError, RuntimeError, ValueError):
        return "저널 경로를 해석할 수 없어 OFF 로 처리합니다 (AUTO_BUY_US_RT_JOURNAL_PATH 확인)."
    return f"{conflict}. OFF 로 처리합니다." if conflict else None


@dataclass(frozen=True)
class Settings:
    mode: str
    mode_block: str | None
    journal_path: str
    kill: bool
    tick_sec: int = 30
    quote_interval_sec: int = 60
    quote_max_age_sec: int = 120
    signal_cutoff_et: str = "22:00"
    open_check_wait_min: int = 30
    buy_manage_min: int = 60           # 매수 주문 관리 창: 개장 후 분 (10:30 ET, 조기폐장일도 같다). env 로 받지 않는다
    gap_max_sec: int = 300
    replace_after_sec: int = 300
    max_replaces_per_session: int = 0
    session_start_offset_min: int = 0
    session_cutoff_min: int = 5        # S01 market_clock 이 읽는다 (자동매수는 컷오프를 쓰지 않는다)
    quote_jump_pct: int = 25
    quote_confirm_tolerance_pct: int = 2
    calls_per_sec: float = 1.0
    per_tr_per_sec: float = 1.0
    max_calls_per_tick: int = 20
    max_watch: int = 40
    cooldown_429_sec: int = 60
    max_consecutive_errors: int = 5
    startup_cooldown_sec: int = 60     # 잠금 획득 뒤 첫 HTTP 까지 최소 대기 (설계 10.1-5). env 로 받지 않는다 (C10)
    extra_closed_dates: frozenset = frozenset()
    extra_early_close_dates: frozenset = frozenset()
    verified_contracts: frozenset = frozenset()   # AUTO_BUY_US_RT_VERIFIED_CONTRACTS (rev4 1.2). 기본 빈 집합

    @classmethod
    def from_env(cls) -> "Settings":
        raw = os.getenv("AUTO_BUY_US_RT_MODE", "OFF").strip().upper() or "OFF"
        journal = os.getenv("AUTO_BUY_US_RT_JOURNAL_PATH", "").strip()
        s01 = os.getenv("SCANNER_ORDER_JOURNAL_PATH", "").strip()
        closed, r1 = _dates("AUTO_BUY_US_RT_EXTRA_CLOSED_DATES")
        early, r2 = _dates("AUTO_BUY_US_RT_EXTRA_EARLY_CLOSE_DATES")

        mode, block = raw, None
        if raw not in MODES:
            mode = "OFF"
            block = (f"AUTO_BUY_US_RT_MODE={raw} 는 허용되지 않습니다 (LIVE 포함). OFF 로 처리합니다."
                     if raw == "LIVE" else f"알 수 없는 AUTO_BUY_US_RT_MODE={raw}. OFF 로 처리합니다.")
        elif journal and (reason := _path_block(journal, s01)):
            mode, block = "OFF", reason
        elif r1 or r2:
            mode, block = "OFF", r1 or r2
        return cls(mode=mode, mode_block=block, journal_path=journal,
                   kill=_flag("AUTO_BUY_US_RT_KILL"),
                   extra_closed_dates=closed, extra_early_close_dates=early,
                   verified_contracts=_verified("AUTO_BUY_US_RT_VERIFIED_CONTRACTS"))
