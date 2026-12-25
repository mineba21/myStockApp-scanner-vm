"""2026-12-18 대체 근거 승인. account1 직접 체결 검증과 별개이며 자동 승격하지 않는다."""
from __future__ import annotations

import hashlib
import json

from trading.auto_stop.us_calendar import ny_date

SCOPE = "CINF_EVRG_20261218"
PREFIX = "alternative:20261218:shadow:"
# 2단계(2026-12-24): 같은 두 포지션의 미체결 취소와 취소 확정 후 잔여 재주문만 추가로 허용하는 별도 승인 범위.
REPLACE_SCOPE = "CINF_EVRG_REPLACE_20261224"
REPLACE_KINDS = ("REPLACE", "CANCEL_FOR_REPLACE")

# 승인 당시의 원본 SHADOW 행만 허용한다. 같은 종목을 재등록해도 승인을 물려받지 않는다.
# (관리 수량, 손절가, 원본 식별 지문). 테스트에서는 모의 저널의 지문으로만 대체한다.
APPROVED = {
    "CINF": (5, "157.61", "ad5b4bfc25980e52a52c3884992bd87f850bdf632d7d1ee3292c2bb9ba3669a8"),
    "EVRG": (48, "76.47", "175d64e599b8c43f7edddbc73714466916ff1ef3ddb141c97ebcb9e63e95656b"),
}


def fingerprint(row):
    identity = f"{row['id']}:{row['created_at']}:{row['scan_result_id']}:{row['ticker']}"
    return hashlib.sha256(identity.encode()).hexdigest()


def tagged(pos):
    return str(pos["source_ref"] or "").startswith(PREFIX)


def _matches(row, progressed=False):
    """승인 조건 대조. progressed: 최초 매도 이후(재주문·취소)라 관리 잔여가 확인된 체결만큼 줄어 있을 수 있다."""
    rule = APPROVED.get(row["ticker"])
    if rule is None:
        return False
    remaining, filled = row["remaining_managed_qty"], row["total_filled_qty"]
    quantity_ok = (filled >= 0 < remaining and remaining + filled == rule[0]) if progressed else (
        remaining == rule[0] and filled == 0)
    return (row["account_profile"] == "account1" and row["market"] == "US"
            and row["exchange"] == "ND" and row["initial_managed_qty"] == rule[0] and quantity_ok
            and row["stop_price"] == rule[1] and not row["auto_paused"])


def approved_shadow(row, state="ACTIVE"):
    return (row is not None and row["mode"] == "SHADOW" and row["source"] == "MANUAL_LINK"
            and row["state"] == state and _matches(row) and fingerprint(row) == APPROVED[row["ticker"]][2])


def order_block(settings, pos, kind):
    """설정이 해제돼도 이미 전환한 포지션은 일반 주문 경로로 넘어가지 않는다."""
    if not settings.sell_alternative and not tagged(pos):
        return None
    if settings.sell_alternative == SCOPE and tagged(pos) and pos["mode"] == "LIVE" and pos["source"] == "PROMOTED":
        if kind == "ORIGINAL" and _matches(pos):
            return None
        if kind in REPLACE_KINDS and _matches(pos, progressed=True):
            return settings.alternative_replace_block_reason()
    return "대체 검증은 승인된 포지션의 최초 매도(별도 승인 시 취소 확정 후 잔여 재주문)만 허용합니다."


def cancel_proof(row):
    """주문내역 한 행이 '체결 + 취소 = 주문, 잔여 0' 을 모두 보일 때만 취소 확정 증거를 만든다. 아니면 None.

    체결 반영이 취소 표시보다 늦은 행(체결 0·취소 3·잔여 0 / 주문 5 등)으로 재주문하면 초과 매도가 된다."""
    qty, filled, cancelled, remaining = (row.get(k) for k in (
        "quantity", "filled_quantity", "cancelled_quantity", "remaining_quantity"))
    named = row.get("state") == "CANCELLED" or (row.get("state") == "REJECTED" and row.get("void_cancel") is True)
    if (any(type(v) is not int for v in (qty, filled, cancelled, remaining)) or not named
            or remaining != 0 or cancelled <= 0 or filled < 0 or filled + cancelled != qty):
        return None
    return {"quantity": qty, "filled": filled, "cancelled": cancelled}


def own_cancel_row(o, pos, row):
    """승인 포지션에서 우리가 취소를 보낸 주문의 행이 취소 확정 증거를 갖추면 상태 이름을 CANCELLED 로 읽는다.
    그 밖의 행은 그대로. 설정이 아니라 포지션 출처로 판단하므로 설정을 꺼도 이미 보낸 취소는 같은 기준으로 대조한다."""
    if (tagged(pos) and o["mode"] == "LIVE" and o["cancel_sent_at"] and not o["cancel_rejected"]
            and o["state"] in ("CANCEL_PENDING", "CANCEL_UNKNOWN", "CANCELLED") and cancel_proof(row)):
        return {**row, "state": "CANCELLED"}
    return row


def cancel_unproven(o, pos, row):
    """승인 포지션의 주문이 종결처럼 보이지만(무효주문·취소) 늦은 체결이 더 올 수 있는 행인지.

    우리가 취소를 보낸 주문은 확정 증거가 없으면 모두 해당한다. 그 밖(앱에서 직접 취소 등)은 체결+취소가 주문 수량과
    다르면 해당한다. 체결도 취소도 0인 무효주문만 실제 거부와 구분할 수 없어 기존대로 종결한다."""
    if not tagged(pos) or o["mode"] != "LIVE" or row.get("state") not in ("REJECTED", "CANCELLED"):
        return False
    if o["cancel_sent_at"] and o["state"] in ("CANCEL_PENDING", "CANCEL_UNKNOWN"):
        return cancel_proof(row) is None
    accounted = row["filled_quantity"] + (row.get("cancelled_quantity") or 0)
    if row["state"] == "REJECTED" and accounted == 0:
        return False
    return accounted != row["quantity"]


def _closed(o):
    """직전 주문이 더 체결될 수 없음이 저널 증거로 확정됐는지."""
    if o["state"] == "FILLED":
        return o["filled_qty"] == o["requested_qty"]
    # 취소 접수 번호가 없는 주문(취소 응답 불명·외부 취소)은 재주문 근거로 쓰지 않는다.
    proofs = json.loads(o["details"] or "{}").get("cancel_proof") or []
    return (o["state"] == "CANCELLED" and bool(o["cancel_order_number"]) and bool(proofs)
            and proofs[-1] == {"quantity": o["requested_qty"], "filled": o["filled_qty"],
                               "cancelled": o["requested_qty"] - o["filled_qty"]})


def _source_block(db, pos):
    ref = pos["source_ref"]
    src = db.execute("SELECT * FROM auto_stop_positions WHERE id=?", (ref[len(PREFIX):],)).fetchone()
    if (not approved_shadow(src, "DISABLED") or ref != f"{PREFIX}{src['id']}"
            or src["ticker"] != pos["ticker"] or src["scan_result_id"] != pos["scan_result_id"]):
        return "대체 검증 원본이 일치하지 않습니다."
    return None


def _history(db, ref):
    return db.execute(
        """SELECT o.* FROM auto_stop_orders o
           JOIN auto_stop_exit_events e ON e.id=o.exit_event_id
           JOIN auto_stop_positions p ON p.id=e.position_id
           WHERE p.source_ref=? ORDER BY o.id""", (ref,)).fetchall()


def _chain_block(orders, pos, ev, now, open_order_id=None):
    """승인 원본의 전체 주문 이력이 '오늘 한 이벤트의 최초 매도 → 재주문…' 한 줄이고, 진행 중인 취소 대상 주문을 뺀
    모든 주문이 종결 확정이며, 주문별 체결 합이 관리 체결과 같은지 확인한다."""
    today = ny_date(now).isoformat()
    if not orders or ev["session_date"] != today:
        return "재주문 근거가 될 당일 최초 매도 기록이 없습니다."
    for i, o in enumerate(orders):
        if (o["exit_event_id"] != ev["id"] or o["mode"] != "LIVE" or o["ticker"] != pos["ticker"]
                or o["attempt_no"] != i or o["kind"] != ("REPLACE" if i else "ORIGINAL") or o["order_date"] != today):
            return "주문 이력이 당일 한 이벤트의 최초 매도·재주문 순서와 다릅니다."
        if o["id"] == open_order_id and i == len(orders) - 1:
            continue
        if not _closed(o):
            return f"직전 주문 {o['id']}의 종결 증거(체결+취소=주문, 취소 접수 번호)가 없습니다."
    if open_order_id is not None and orders[-1]["id"] != open_order_id:
        return "취소 대상이 마지막 주문이 아닙니다."
    if sum(o["filled_qty"] for o in orders) != pos["total_filled_qty"]:
        return "주문별 체결 합과 관리 체결 수량이 다릅니다."
    return None


def holding_block(orders, pos, holding, open_remaining=0):
    """취소·재주문 직전 실잔고 대조. 최초 매도 전 보유 - 확인된 체결 = 현재 보유여야 하고, 잔여 전량을 팔 수 있어야 한다.

    보유가 다르면 반영되지 않은 체결이나 외부 매매가 있다는 뜻이므로 보내지 않고 기다린다."""
    try:
        held = json.loads(orders[0]["details"])["claim"][0]["held"]
        expected = int(held) - pos["total_filled_qty"]
    except (IndexError, KeyError, TypeError, ValueError):
        return "holding_unproven: 최초 매도 전 보유 기록 없음"
    if int(holding["qty"]) != expected:
        return f"holding_mismatch: 보유 {holding['qty']}주 ≠ 최초 보유 {held} - 체결 {pos['total_filled_qty']}"
    if min(int(holding["qty"]), int(holding["sellable"]) + open_remaining) < pos["remaining_managed_qty"]:
        return f"sellable_wait: 매도가능 {holding['sellable']}주 < 관리 잔여 {pos['remaining_managed_qty']}주"
    return None


def claim_block(db, settings, pos, kind, qty, ev, now):
    """쓰기 잠금 안에서 원본과 전체 주문 이력을 재확인한다. 주문 전 감시 재개는 source_ref를 유지한다."""
    reason = settings.alternative_block_reason() or order_block(settings, pos, kind)
    if reason:
        return reason
    if type(qty) is not int or not 1 <= qty <= settings.live_qty_cap(pos["ticker"]):
        return "대체 검증 주문 수량 상한 위반"
    reason = _source_block(db, pos)
    if reason:
        return reason
    orders = _history(db, pos["source_ref"])
    if kind == "ORIGINAL":
        return "이미 최초 매도 시도 기록이 있습니다." if orders else None
    if qty != pos["remaining_managed_qty"]:
        return "재주문 수량이 관리 잔여와 다릅니다."
    return _chain_block(orders, pos, ev, now)


def cancel_block(db, settings, pos, ev, order_id, now):
    """쓰기 잠금 안에서 재주문 목적 취소 대상이 승인 원본의 마지막 당일 주문인지 재확인한다."""
    if settings is None:
        return "대체 검증 실행 게이트 없음"
    return (settings.alternative_block_reason() or order_block(settings, pos, "CANCEL_FOR_REPLACE")
            or _source_block(db, pos)
            or _chain_block(_history(db, pos["source_ref"]), pos, ev, now, open_order_id=order_id))
