"""AUTO BUY MONITOR API (docs/auto_buy_us_shadow.md). 조회 전용 GET 하나뿐이다.

주문·취소·설정 변경·상태 초기화 엔드포인트는 없다. 증권사를 부르지 않고 저널만 읽는다.
/api/* 인증은 web/app.py 의 SITES_API_KEY 를 따른다. 동기 함수라 FastAPI 스레드풀에서 실행된다.
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException, Response

from trading.auto_buy_us import monitor

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/auto-buy-us", tags=["auto-buy-us"])


@router.get("/monitor")
def get_monitor(response: Response):
    response.headers["Cache-Control"] = "no-store"
    try:
        return monitor.snapshot()
    except Exception as exc:
        logger.warning("자동매수 SHADOW 조회 실패: %s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="자동매수 SHADOW 기록을 읽지 못했습니다.") from exc
