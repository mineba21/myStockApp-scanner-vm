"""2026-12-18 대체 근거 승인. account1 직접 체결 검증과 별개이며 자동 승격하지 않는다."""
from __future__ import annotations

import hashlib

SCOPE = "CINF_EVRG_20261218"
PREFIX = "alternative:20261218:shadow:"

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


def _matches(row):
    rule = APPROVED.get(row["ticker"])
    return (rule is not None and row["account_profile"] == "account1" and row["market"] == "US"
            and row["exchange"] == "ND" and row["initial_managed_qty"] == row["remaining_managed_qty"] == rule[0]
            and row["total_filled_qty"] == 0 and row["stop_price"] == rule[1] and not row["auto_paused"])


def approved_shadow(row, state="ACTIVE"):
    return (row is not None and row["mode"] == "SHADOW" and row["source"] == "MANUAL_LINK"
            and row["state"] == state and _matches(row) and fingerprint(row) == APPROVED[row["ticker"]][2])


def order_block(settings, pos, kind):
    """설정이 해제돼도 이미 전환한 포지션은 일반 주문 경로로 넘어가지 않는다."""
    if not settings.sell_alternative and not tagged(pos):
        return None
    if (settings.sell_alternative != SCOPE or not tagged(pos) or kind != "ORIGINAL"
            or pos["mode"] != "LIVE" or pos["source"] != "PROMOTED" or not _matches(pos)):
        return "대체 검증은 승인된 포지션의 최초 매도만 허용합니다."
    return None


def claim_block(db, settings, pos, kind, qty):
    """쓰기 잠금 안에서 원본과 전체 주문 이력을 재확인한다. 주문 전 감시 재개는 source_ref를 유지한다."""
    reason = settings.alternative_block_reason() or order_block(settings, pos, kind)
    if reason:
        return reason
    if type(qty) is not int or not 1 <= qty <= settings.live_qty_cap(pos["ticker"]):
        return "대체 검증 주문 수량 상한 위반"
    ref = pos["source_ref"]
    src = db.execute("SELECT * FROM auto_stop_positions WHERE id=?", (ref[len(PREFIX):],)).fetchone()
    if (not approved_shadow(src, "DISABLED") or ref != f"{PREFIX}{src['id']}"
            or src["ticker"] != pos["ticker"] or src["scan_result_id"] != pos["scan_result_id"]):
        return "대체 검증 원본이 일치하지 않습니다."
    if db.execute(
        """SELECT 1 FROM auto_stop_orders o
           JOIN auto_stop_exit_events e ON e.id=o.exit_event_id
           JOIN auto_stop_positions p ON p.id=e.position_id
           WHERE p.source_ref=? LIMIT 1""", (ref,)
    ).fetchone():
        return "이미 최초 매도 시도 기록이 있습니다."
    return None
