"""UST20001 1주 검증 매도의 영속 선점 (운영 저널 auto_stop_runtime, docs/auto_stop_sell.md "1주 실매도 검증 스크립트").

같은 SCANNER_ORDER_JOURNAL_PATH SQLite 를 쓰는 세 주문 경로가 같은 규칙을 공유한다.
  - 1주 검증 스크립트: 선점 트랜잭션(BEGIN IMMEDIATE)에서 이 키가 비어 있어야 시도를 만들고, 같은 트랜잭션에서 키를 쓴다.
  - 자동손절 엔진: 매도 사전 검사와 최종 선점 게이트(같은 트랜잭션)에서 같은 종목 잠금이면 매도하지 않는다.
  - Scanner 매수: 선점(PREPARED→SENDING) 트랜잭션의 buy_guard 에서 같은 종목 잠금이면 매수하지 않는다.
세 경로 모두 같은 파일의 BEGIN IMMEDIATE 로 직렬화되므로, 먼저 커밋한 쪽을 나중 쪽이 반드시 본다 (프로세스 무관).

잠금은 검증이 VERIFIED 로 확정되기 전까지 모든 상태(SENDING·SUBMITTED·UNKNOWN·REJECTED·NOT_SENT·REVIEW)에서 유지된다
(2026-12-08 일회성 단순화: 실패·취소·응답 불명 후 자동 해제 없음, 사람 확인). 시간 경과·프로세스 종료·재시작으로 풀리지
않는다. VERIFIED 로 바뀌는 같은 트랜잭션에서만 JSON null 로 해제한다 (검증 스크립트의 재전송 금지 기록은 별도로 남는다).
해석할 수 없는 값은 잠금으로 본다 (fail closed).
"""
from __future__ import annotations

import json
import sqlite3

VERIFY_LOCK_KEY = "verify:lock:account1"


class VerifyLockUnreadable(Exception):
    """검증 잠금 기록을 해석할 수 없음. '잠금 없음'으로 보지 않는다."""


def verify_lock_db(db) -> dict | None:
    """현재 트랜잭션의 db 로 검증 잠금을 읽는다. None = 잠금 없음. dict = {attempt, ticker, state, ...}."""
    try:
        r = db.execute("SELECT value FROM main.auto_stop_runtime WHERE key=?", (VERIFY_LOCK_KEY,)).fetchone()
    except sqlite3.Error as exc:
        raise VerifyLockUnreadable(f"검증 잠금 조회 실패: {exc}") from exc
    if r is None or r[0] is None:
        return None
    try:
        value = json.loads(r[0])
    except (TypeError, ValueError) as exc:
        raise VerifyLockUnreadable("검증 잠금 기록을 해석할 수 없습니다") from exc
    if value is None:
        return None
    if not isinstance(value, dict) or not str(value.get("ticker") or "").strip():
        raise VerifyLockUnreadable("검증 잠금 기록 형식이 올바르지 않습니다")
    return value


def verify_block_db(db, ticker) -> str | None:
    """같은 계좌·종목 검증 매도 진행 중이면 차단 사유. 잠금 기록 해석 불가도 차단 (모든 종목)."""
    try:
        lock = verify_lock_db(db)
    except VerifyLockUnreadable as exc:
        return f"verify_lock_unreadable: {exc}"
    if lock and str(lock["ticker"]).strip().upper() == str(ticker or "").strip().upper():
        return (f"verify_in_flight: UST20001 1주 검증 시도 #{lock.get('attempt')} ({lock.get('state')}) 가 "
                f"같은 계좌·종목에서 진행 중")
    return None
