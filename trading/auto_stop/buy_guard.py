"""자동손절 청산 기간의 신규 매수 차단 (교차 시스템 실거래 선점 규칙, docs/auto_stop_sell.md "반대 방향 경쟁").

같은 SCANNER_ORDER_JOURNAL_PATH SQLite 를 쓰는 매수 경로(현재 Scanner 매수)가 자기 선점(PREPARED→SENDING)을
커밋하기 직전, **이미 BEGIN IMMEDIATE 쓰기 잠금을 쥔 같은 연결**로 호출한다. 자동손절의 선점·트리거도 같은 저널에서
BEGIN IMMEDIATE 로 커밋하므로, 두 쪽 중 먼저 커밋한 쪽을 나중 쪽이 반드시 보고 거부한다. 이 함수는 새 연결·중첩
트랜잭션·DDL 을 만들지 않고 읽기만 한다.

차단 범위 (B안, 2026-12-05 사용자 결정): 손절 트리거부터 청산 완료·미확정 해소까지.
  1. LIVE 미해결 자동손절 주문 (매도 SENDING·SUBMITTED·PARTIAL_FILLED·UNKNOWN, 취소 CANCEL_*) — 이벤트·포지션 상태와 무관
  2. LIVE 청산 이벤트 OPEN·CARRY_OVER·NEEDS_REVIEW
  3. LIVE 포지션 EXITING
  0. UST20001 1주 검증 매도 잠금(auto_stop_runtime 'verify:lock:account1')이 같은 종목 — SHADOW·LIVE 무관 (실주문)
  4. 닫히지 않은 재주문·매도 대기 기록(auto_stop_runtime 의 replace_waiting:/order_block:, status ≠ closed).
     해제된 기록(JSON null)은 제외한다 (AutoStopStore.runtime_keys 와 같은 규칙). 해석할 수 없는 기록은 거부한다.
SHADOW 행(가상 주문)은 실제 매수를 막지 않는다. 자동손절 스키마는 account1 미국 전용이다(CHECK 제약).

스키마 판단 (fail closed):
  - 필요한 표가 모두 없고 자동손절 객체도 전혀 없으면 Migration 이전 저널이다. 자동손절 LIVE 가 꺼져 있을 때만 "진행 중
    없음"으로 본다. LIVE 가 켜져 있으면 거부한다.
  - 일부만 있거나, 표가 아닌 객체이거나, TEMP 에만 있거나, 조회가 실패하면 AutoStopJournalUnreadable 로 거부한다.
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict, dataclass

from trading.auto_stop.store import UNRESOLVED, _in
from trading.auto_stop.verify_lock import VerifyLockUnreadable, verify_lock_db

ACCOUNT_PROFILE = "account1"
REQUIRED_TABLES = ("auto_stop_positions", "auto_stop_exit_events", "auto_stop_orders", "auto_stop_runtime")
BLOCKING_EVENT_STATES = ("OPEN", "CARRY_OVER", "NEEDS_REVIEW")
WAIT_RECORD_PREFIXES = ("replace_waiting:", "order_block:")


class AutoStopJournalUnreadable(Exception):
    """자동손절 저널 상태를 확인할 수 없음. '진행 중 없음'으로 보지 않고 매수를 막는다."""


@dataclass(frozen=True)
class BuyBlock:
    reason: str
    account_profile: str
    ticker: str
    event_id: int | None = None
    event_state: str | None = None
    position_id: int | None = None
    position_state: str | None = None
    order_id: int | None = None
    order_state: str | None = None
    detail: str | None = None

    def as_dict(self) -> dict:
        return {k: v for k, v in asdict(self).items() if v is not None}

    def message(self) -> str:
        head = (f"자동손절 저널을 확인할 수 없어 매수하지 않았습니다 (fail closed)"
                if self.reason.startswith("auto_stop_journal_unreadable")
                else "UST20001 1주 검증 매도가 진행 중이라 매수하지 않았습니다"
                if self.reason == "ust20001_verify_in_flight"
                else "자동손절 청산이 진행 중이라 매수하지 않았습니다")
        parts = [f"계좌 {self.account_profile}", f"종목 {self.ticker}"]
        if self.event_id is not None:
            parts.append(f"청산 이벤트 {self.event_id} ({self.event_state})")
        if self.position_id is not None:
            parts.append(f"포지션 {self.position_id} ({self.position_state})")
        if self.order_id is not None:
            parts.append(f"자동손절 주문 {self.order_id} ({self.order_state})")
        parts.append(f"사유 {self.reason}" + (f": {self.detail}" if self.detail else ""))
        return f"{head} — " + " · ".join(parts) + ". 키움 앱과 자동손절 화면에서 청산 상태를 확인하세요."


def _schema_present(db, live_enabled: bool) -> bool:
    """필요한 표가 모두 있으면 True, Migration 이전(전부 없음)이면 False. 그 밖은 AutoStopJournalUnreadable."""
    try:
        names = ",".join(f"'{t}'" for t in REQUIRED_TABLES)
        rows = db.execute(f"SELECT type, lower(name) FROM main.sqlite_master "
                          f"WHERE lower(name) IN ({names})").fetchall()
        temp = db.execute(f"SELECT 1 FROM temp.sqlite_master WHERE lower(name) IN ({names}) LIMIT 1").fetchone()
        other = db.execute("SELECT 1 FROM main.sqlite_master WHERE lower(name) LIKE 'auto\\_stop\\_%' ESCAPE '\\' "
                           "LIMIT 1").fetchone()
    except sqlite3.Error as exc:
        raise AutoStopJournalUnreadable(f"메타데이터 조회 실패: {exc}") from exc
    if temp:
        raise AutoStopJournalUnreadable("TEMP 스키마에 자동손절 객체 이름이 있습니다")
    found: dict[str, set] = {}
    for kind, name in rows:
        found.setdefault(name, set()).add(kind)
    if not found:
        if other:
            raise AutoStopJournalUnreadable("자동손절 객체 일부만 있습니다 (필수 표 없음)")
        if live_enabled:
            raise AutoStopJournalUnreadable("자동손절 LIVE 가 켜져 있는데 저널에 자동손절 표가 없습니다")
        return False
    missing = [t for t in REQUIRED_TABLES if t not in found]
    if missing:
        raise AutoStopJournalUnreadable("자동손절 필수 표 없음: " + ", ".join(missing))
    bad = {n: sorted(k) for n, k in found.items() if k != {"table"}}
    if bad:
        raise AutoStopJournalUnreadable(f"자동손절 객체 유형이 표가 아닙니다: {bad}")
    return True


_ORDER_SQL = (
    "SELECT o.id, o.state, e.id AS event_id, e.state AS event_state, p.id AS position_id, p.state AS position_state "
    "FROM main.auto_stop_orders o "
    "LEFT JOIN main.auto_stop_exit_events e ON e.id = o.exit_event_id "
    "LEFT JOIN main.auto_stop_positions p ON p.id = e.position_id "
    f"WHERE 'LIVE' IN (o.mode, e.mode, p.mode) AND upper(trim(o.ticker)) = ? AND o.state IN {_in(UNRESOLVED)} "
    "ORDER BY o.id LIMIT 1")
_EVENT_SQL = (
    "SELECT e.id AS event_id, e.state AS event_state, p.id AS position_id, p.state AS position_state "
    "FROM main.auto_stop_exit_events e JOIN main.auto_stop_positions p ON p.id = e.position_id "
    f"WHERE 'LIVE' IN (e.mode, p.mode) AND upper(trim(p.ticker)) = ? AND e.state IN {_in(BLOCKING_EVENT_STATES)} "
    "ORDER BY e.id DESC LIMIT 1")
_EXITING_SQL = (
    "SELECT p.id AS position_id, p.state AS position_state, "
    "(SELECT e.id FROM main.auto_stop_exit_events e WHERE e.position_id = p.id ORDER BY e.id DESC LIMIT 1) AS event_id, "
    "(SELECT e.state FROM main.auto_stop_exit_events e WHERE e.position_id = p.id ORDER BY e.id DESC LIMIT 1) "
    "AS event_state "
    "FROM main.auto_stop_positions p WHERE p.mode = 'LIVE' AND upper(trim(p.ticker)) = ? AND p.state = 'EXITING' "
    "ORDER BY p.id LIMIT 1")
_WAIT_SQL = (
    "SELECT r.key, r.value, e.id AS event_id, e.state AS event_state, p.id AS position_id, p.state AS position_state "
    "FROM main.auto_stop_runtime r "
    "JOIN main.auto_stop_exit_events e ON e.id = CAST(substr(r.key, instr(r.key, ':') + 1) AS INTEGER) "
    "JOIN main.auto_stop_positions p ON p.id = e.position_id "
    "WHERE (substr(r.key, 1, 16) = 'replace_waiting:' OR substr(r.key, 1, 12) = 'order_block:') "
    # 해제된 기록은 JSON null 로 보존된다. AutoStopStore.runtime_keys() 와 같은 규칙으로 제외한다.
    "AND r.value IS NOT NULL AND r.value != 'null' "
    "AND 'LIVE' IN (e.mode, p.mode) AND upper(trim(p.ticker)) = ? ORDER BY r.key")


def auto_stop_buy_block_db(db, *, account_profile: str, ticker: str, live_enabled: bool) -> BuyBlock | None:
    """현재 쓰기 트랜잭션의 db 로 같은 account1·종목의 자동손절 청산 진행 여부를 확인한다.

    None = 매수 가능. BuyBlock = 차단(사유·이벤트·상태). 확인 불가는 AutoStopJournalUnreadable.
    account1 이 아닌 계좌는 자동손절 대상이 아니므로 저널을 읽지 않고 None 이다."""
    if account_profile != ACCOUNT_PROFILE:
        return None
    ticker = str(ticker or "").strip().upper()
    if not _schema_present(db, live_enabled):
        return None
    # UST20001 1주 검증 매도 영속 선점 (verify_lock): 같은 종목이면 차단, 기록 해석 불가는 fail closed.
    try:
        lock = verify_lock_db(db)
    except VerifyLockUnreadable as exc:
        raise AutoStopJournalUnreadable(str(exc)) from exc
    if lock and str(lock["ticker"]).strip().upper() == ticker:
        return BuyBlock("ust20001_verify_in_flight", account_profile, ticker,
                        detail=f"검증 시도 #{lock.get('attempt')} {lock.get('state')}")
    try:
        r = db.execute(_ORDER_SQL, (ticker,)).fetchone()
        if r is not None:
            return BuyBlock("auto_stop_order_unresolved", account_profile, ticker, event_id=r[2], event_state=r[3],
                            position_id=r[4], position_state=r[5], order_id=r[0], order_state=r[1])
        r = db.execute(_EVENT_SQL, (ticker,)).fetchone()
        if r is not None:
            return BuyBlock("auto_stop_exit_event_open", account_profile, ticker, event_id=r[0], event_state=r[1],
                            position_id=r[2], position_state=r[3])
        r = db.execute(_EXITING_SQL, (ticker,)).fetchone()
        if r is not None:
            return BuyBlock("auto_stop_position_exiting", account_profile, ticker, event_id=r[2], event_state=r[3],
                            position_id=r[0], position_state=r[1])
        waits = db.execute(_WAIT_SQL, (ticker,)).fetchall()
    except sqlite3.Error as exc:
        raise AutoStopJournalUnreadable(f"자동손절 상태 조회 실패: {exc}") from exc
    for key, value, eid, estate, pid, pstate in waits:
        try:
            record = json.loads(value)
        except (TypeError, ValueError) as exc:
            raise AutoStopJournalUnreadable(f"대기 기록 {key} 를 해석할 수 없습니다") from exc
        if record is None:
            continue                                    # 해제된 기록 (runtime_get 이 None 으로 읽는 값)
        if not isinstance(record, dict):
            raise AutoStopJournalUnreadable(f"대기 기록 {key} 형식이 객체가 아닙니다")
        status = record.get("status")
        if status != "closed":
            return BuyBlock(f"auto_stop_wait_record:{key.split(':', 1)[0]}", account_profile, ticker,
                            event_id=eid, event_state=estate, position_id=pid, position_state=pstate,
                            detail=f"{key} status={status or 'waiting'}")
    return None


def unreadable_block(account_profile: str, ticker: str, exc: Exception) -> BuyBlock:
    return BuyBlock("auto_stop_journal_unreadable", account_profile, str(ticker or "").strip().upper(),
                    detail=str(exc))
