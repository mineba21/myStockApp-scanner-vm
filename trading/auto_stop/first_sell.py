"""S01 최초 매도 사후 대조. 주문/포지션/계약은 읽기만 하고 알림 outbox에만 쓴다."""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from decimal import Decimal

from trading.auto_stop import settings
from trading.auto_stop.us_calendar import ny_date
from trading.kiwoom_execution_evidence import KST, ExecutionEvidence, order_number, quantity
from trading.kiwoom_readonly import KiwoomError

HEADER = "[S01 최초 매도 대조]"
_PRICE = re.compile(r"[0-9]{1,12}(?:\.[0-9]{1,12})?")
_TIME = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]")


def _price(value):
    if isinstance(value, str) and _PRICE.fullmatch(value) and Decimal(value) > 0:
        return value
    return None


class StopEvidence(ExecutionEvidence):
    """기존 ust21150 조회의 같은 행에서 체결단가·시각과 취소 수량을 보존한다 (자동손절 전용, 공용 정규화는 그대로).

    상태 이름은 바꾸지 않는다. 부분체결 뒤 취소된 원주문이 '무효주문'으로 와서 REJECTED 가 되더라도 체결+취소=주문·잔여 0·
    정정 0 이면 void_cancel 로 표시한다. 우리가 취소를 보낸 주문의 대조에서만 이 표시를 쓴다 (alternative.cancel_proof)."""

    @staticmethod
    def normalize(row, day):
        normalized = ExecutionEvidence.normalize(row, day)
        cancelled = quantity(row.get("cncl_qty"))
        normalized["cancelled_quantity"] = cancelled
        normalized["void_cancel"] = (
            normalized["state"] == "REJECTED" and row.get("ord_stat_nm") == "무효주문" and cancelled > 0
            and normalized["remaining_quantity"] == 0 and quantity(row.get("mdfy_qty")) == 0
            and normalized["filled_quantity"] + cancelled == normalized["quantity"])
        if normalized["filled_quantity"]:
            clock = row.get("cntr_time")
            normalized["cntr_time"] = clock if isinstance(clock, str) and _TIME.fullmatch(clock) else None
            normalized["cntr_uv"] = _price(row.get("cntr_uv"))
        return normalized


def _pending(store):
    # #30과 독립 배포 가능. 승인 포지션의 ORIGINAL만, 첫 부분체결과 최종 결과를 구별한다.
    with store.tx() as db:
        return [dict(r) for r in db.execute("""
            SELECT o.*, p.broker_qty_last, p.last_balance_at, p.remaining_managed_qty,
                   p.initial_managed_qty, p.total_filled_qty, p.state AS pos_state,
                   f.evidence, f.applied_at,
                   'first_sell:' || o.id || ':' || o.state AS alert_key
            FROM auto_stop_orders o
            JOIN auto_stop_exit_events e ON e.id=o.exit_event_id
            JOIN auto_stop_positions p ON p.id=e.position_id
            LEFT JOIN auto_stop_fill_ledger f ON f.order_id=o.id AND f.cum_filled_qty=o.filled_qty
            WHERE o.mode='LIVE' AND o.account_profile='account1' AND o.kind='ORIGINAL'
              AND o.attempt_no=0 AND o.parent_order_id IS NULL AND p.mode='LIVE' AND e.mode='LIVE'
              AND p.account_profile='account1' AND p.market='US' AND p.ticker=o.ticker
              AND p.source='PROMOTED' AND p.source_ref GLOB 'alternative:20261218:shadow:[0-9]*'
              AND o.ticker IN ('CINF','EVRG')
              AND o.state IN ('PARTIAL_FILLED','FILLED','CANCELLED','UNKNOWN','REJECTED')
              AND NOT EXISTS (SELECT 1 FROM auto_stop_alerts a
                              WHERE a.dedup_key='first_sell:' || o.id || ':' || o.state)
        """)]


def _time_matches(clock, ordered_at, observed):
    # 체결시각은 KST 시계만 제공한다. 자정을 넘긴 경우에만 다음 날짜로 읽는다.
    if not isinstance(clock, str) or not _TIME.fullmatch(clock):
        return False
    order = datetime.fromtimestamp(ordered_at, KST)
    fill = datetime.combine(order.date(), datetime.strptime(clock, "%H:%M:%S").time(), KST)
    if fill < order:
        fill += timedelta(days=1)
    return fill.timestamp() <= observed and ny_date(fill.timestamp()) == ny_date(ordered_at)


def _summary(o, after, observed):
    """MATCHED는 관측한 수치의 일치만 뜻한다. 체결단가를 평균가나 개별 체결 목록으로 추정하지 않는다."""
    qty, filled = o["requested_qty"], o["filled_qty"]
    limit = _price(o["limit_price"])
    before = price = clock = number = None
    issues = []
    if o["state"] != "FILLED" or o["pos_state"] != "SOLD":
        issues.append("전량 청산 미확정")
    try:
        claim, = json.loads(o["details"])["claim"]
        if type(claim["held"]) is int:
            before = claim["held"]
        if (type(claim["sellable"]) is not int or type(claim["qty"]) is not int
                or not limit or claim["limit"] != limit or claim["qty"] != qty
                or not 0 < qty <= claim["sellable"] <= before):
            issues.append("전송 전 증거 불일치")
        number = order_number(o["order_number"])
        proof = json.loads(o["evidence"])
        row = proof["row"]
        session = ny_date(o["sent_at"])
        dates = {session.strftime("%Y%m%d"), datetime.fromtimestamp(o["sent_at"], KST).strftime("%Y%m%d")}
        if (proof["source"] != "status" or row["matched_intent_id"] != o["id"]
                or row["account"] != "account1" or row["side"] != "SELL" or row["ticker"] != o["ticker"]
                or order_number(row["order_number"]) != number or row["quantity"] != qty
                or not _price(row["price"]) or Decimal(row["price"]) != Decimal(limit)
                or not o["sent_at"] - 1 <= row["ordered_at"] <= o["sent_at"] + 120
                or row["order_date"] not in dates or session.isoformat() != o["order_date"]):
            issues.append("주문 귀속 불일치")
        else:
            price = _price(row.get("cntr_uv"))
            clock = row.get("cntr_time")
            if not _time_matches(clock, row["ordered_at"], observed):
                clock = None
                issues.append("체결시각 미확인")
            if not price or Decimal(price) < Decimal(limit):
                issues.append("체결단가 미확인 또는 지정가 미만")
            if (row["filled_quantity"] != filled or row["remaining_quantity"] != qty - filled
                    or row["state"] != ("FILLED" if filled == qty else "PARTIAL")
                    or not 0 < filled <= qty or o["remaining_order_qty"] != qty - filled
                    or o["total_filled_qty"] != filled or o["remaining_managed_qty"] != o["initial_managed_qty"] - filled
                    or (o["state"] == "FILLED" and not filled == qty == o["initial_managed_qty"])):
                issues.append("체결·관리 수량 대조 필요")
    except (KiwoomError, KeyError, ValueError, TypeError, ArithmeticError, OSError):
        issues.append("주문·체결 증거 부족")
    if type(after) is not int or after < 0 or before is None or before - after != filled:
        issues.append("체결 후 잔고 미확인 또는 감소량 불일치")
    decision = "REVIEW" if issues else "MATCHED"
    text = (f"{HEADER} {decision} · account1 {o['ticker']} · 주문 {number or '미확인'} ({o['state']})\n"
            f"주문 {qty}주 / 누적 체결 {filled}주 · 지정가 {limit or '미확인'} USD / "
            f"체결단가 {price or '미확인'} USD ({clock or '시각 미확인'})\n"
            f"실잔고 {before if before is not None else '?'} → {after if after is not None else '?'}주 · "
            + (" / ".join(issues) + " — 키움 앱 확인 필요" if issues else "주문·체결·잔고 일치")
            + " · 직접 검증/주문 제한 변경 없음")
    return ("URGENT" if issues else "INFO"), text


def report(store, broker, now, renew):
    """기존 tick이 만든 브로커만 사용한다. 같은 tick의 두 종목은 보충 잔고 조회 한 번을 공유한다."""
    snapshot = None
    for o in _pending(store):
        after = None
        applied = o["applied_at"]
        if applied and 0 <= now() - applied <= 300:
            if applied < (o["last_balance_at"] or 0) <= now():
                after = o["broker_qty_last"]
            elif broker is not None and not settings.read_access_block_reason():
                if snapshot is None:
                    renew()
                    try:
                        snapshot = broker.report_holdings()
                    except Exception:
                        snapshot = False
                if isinstance(snapshot, dict):
                    after = snapshot.get(o["ticker"], {"qty": 0})["qty"]
        severity, text = _summary(o, after, now())
        renew()
        store.enqueue_alert(now(), o["alert_key"], severity, text)
