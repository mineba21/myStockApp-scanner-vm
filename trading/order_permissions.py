"""주문 경로별 전송 권한 (환경변수 스위치). docs/scanner_buy_orders.md "전송 스위치".

- `KIWOOM_TRADING_ENABLED`: 모든 실주문 경로의 공통 안전장치 (그대로 유지).
- `ACCOUNT1_ORDER_ENABLED` / `ACCOUNT4_ORDER_ENABLED`: 계좌 단위 전송 스위치.
- `SCANNER_US_BUY_ENABLED`: Scanner 미국(account1) **수동 매수 전용** 스위치 (2026-12-06 추가, 기본 false).
  S01 자동손절 LIVE 는 KIWOOM_TRADING_ENABLED·ACCOUNT1_ORDER_ENABLED 를 켜야 하지만, 그것만으로 수동 Scanner 매수
  권한이 함께 열리지 않게 분리한다. 자동손절 매도 경로(trading/auto_stop)는 이 스위치를 보지 않는다.

UI 표시(web/scanner_order_api)와 실제 전송 직전(Account1LiveBroker.buy)이 같은 함수를 쓴다.
"""
from __future__ import annotations

import os

SCANNER_US_BUY_FLAG = "SCANNER_US_BUY_ENABLED"

# 시장별 Scanner 매수 전송에 모두 true 여야 하는 스위치 (순서는 안내 문구 순서)
SCANNER_BUY_REQUIRED = {
    "US": ("KIWOOM_WEB_ENABLED", "KIWOOM_TRADING_ENABLED", "ACCOUNT1_ORDER_ENABLED", SCANNER_US_BUY_FLAG),
    "KR": ("KIWOOM_WEB_ENABLED", "KIWOOM_TRADING_ENABLED", "ACCOUNT4_ORDER_ENABLED"),
}


class OrderPermissionDenied(Exception):
    """전송 권한이 없어 증권사로 요청을 보내지 않았다 (네트워크 호출 이전에 발생)."""


def _flag(name: str) -> bool:
    return os.getenv(name, "false").strip().lower() == "true"


def scanner_buy_missing(market: str) -> list[str]:
    """꺼져 있는 스위치·설정 이름. 빈 목록이면 전송 가능. 알 수 없는 시장은 거부한다."""
    required = SCANNER_BUY_REQUIRED.get(str(market or "").upper())
    if required is None:
        return [f"unknown_market:{market}"]
    missing = [name for name in required if not _flag(name)]
    if not os.getenv("SCANNER_ORDER_JOURNAL_PATH", "").strip():
        missing.append("SCANNER_ORDER_JOURNAL_PATH")
    return missing


def scanner_buy_block_reason(market: str, label: str = "") -> str | None:
    """Scanner 매수 전송이 막혀 있으면 사유 문구, 아니면 None. 호출 시점에 환경변수를 다시 읽는다."""
    missing = scanner_buy_missing(market)
    if not missing:
        return None
    required = SCANNER_BUY_REQUIRED.get(str(market or "").upper(), ())
    prefix = f"{label} " if label else ""
    flags = "와 ".join(n for n in required if n != "KIWOOM_WEB_ENABLED")
    return (f"{prefix}주문 전송이 꺼져 있습니다. {flags}가 모두 true이고 "
            f"SCANNER_ORDER_JOURNAL_PATH가 설정되어야 합니다. (꺼짐: {', '.join(missing)})")


def require_scanner_buy(market: str, label: str = "") -> None:
    reason = scanner_buy_block_reason(market, label)
    if reason:
        raise OrderPermissionDenied(reason)
