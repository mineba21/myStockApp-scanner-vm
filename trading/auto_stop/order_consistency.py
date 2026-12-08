"""주문내역 행의 상태·수량 일관성 판정 (자동손절 엔진 외부 주문 판정과 UST20001 검증 매도가 공통으로 쓴다).

2026-12-07 Codex 재리뷰(6d7b83e) P1: 무효주문·취소완료로 정규화된 행이라도 잔여 수량이 남아 있으면 종결이 아니다.
ExecutionEvidence.normalize 의 상태 이름만 믿지 않고 주문·체결·잔여 수량과 함께 판단한다. 정규화 자체(account2
리밸런싱도 쓰는 공용 코드)는 바꾸지 않는다.

classify(row) → (kind, reason)
  live          OPEN(체결 0·잔여=주문) / PARTIAL(0<체결<주문·잔여=주문-체결): 증권사에 살아 있는 주문
  closed        FILLED(체결=주문·잔여 0) / CANCELLED(잔여 0·체결<주문) / REJECTED(체결 0·잔여 0) / MODIFIED(잔여 0)
  unresolved    UNKNOWN, 또는 잔여가 남은 MODIFIED: 종결 여부를 확정할 수 없음
  contradiction 상태와 수량이 모순되거나 수량을 해석할 수 없음 (예: 무효주문·취소완료인데 잔여 1)
closed 만 '증권사에 살아 있는 주문이 없음'으로 인정한다. 호출하는 쪽은 contradiction 을 fail closed(매도 보류·알림)로 다룬다.

canonical_order_number(value) — 주문번호 비교 키 (2026-12-08 Codex 재리뷰 89c7744 P1). 주문 클라이언트는 접수 번호를 받은
그대로('1000') 저널에 남기고, 주문내역 조회(ExecutionEvidence.normalize)는 9자리('000001000')로 정규화한다. 비교는 항상 이
함수로 같은 규칙(kiwoom_execution_evidence.order_number)을 적용한 값끼리 한다. 저장된 원본 번호는 고치지 않는다(증거 보존).
해석할 수 없으면 None — 호출하는 쪽은 귀속 불명으로 막는다.
"""
from __future__ import annotations

from trading.kiwoom_execution_evidence import order_number as _broker_order_number
from trading.kiwoom_readonly import KiwoomError

LIVE, CLOSED, UNRESOLVED, CONTRADICTION = "live", "closed", "unresolved", "contradiction"


def _count(value):
    """정수(bool 제외) 또는 숫자만으로 된 문자열. 그 밖(None·소수·부호·빈 값)은 해석 불가."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isascii() and value.strip().isdigit():
        return int(value.strip())
    return None


def quantities(row):
    """(주문, 체결, 잔여). 하나라도 해석할 수 없거나 범위를 벗어나면 None."""
    qty, filled, remaining = (_count(row.get(k)) for k in ("quantity", "filled_quantity", "remaining_quantity"))
    if qty is None or filled is None or remaining is None:
        return None
    if qty <= 0 or not 0 <= filled <= qty or not 0 <= remaining <= qty or filled + remaining > qty:
        return None
    return qty, filled, remaining


def classify(row) -> tuple[str, str]:
    state = str(row.get("state") or "").upper()
    q = quantities(row)
    if q is None:
        return CONTRADICTION, f"주문·체결·잔여 수량을 해석할 수 없거나 범위를 벗어납니다 (상태 {state or '없음'})"
    qty, filled, remaining = q
    detail = f"{state} 주문 {qty}·체결 {filled}·잔여 {remaining}"
    if state == "OPEN":
        return (LIVE, detail) if filled == 0 and remaining == qty else (CONTRADICTION, f"수량 모순: {detail}")
    if state == "PARTIAL":
        ok = 0 < filled < qty and remaining == qty - filled
        return (LIVE, detail) if ok else (CONTRADICTION, f"수량 모순: {detail}")
    if state == "FILLED":
        return (CLOSED, detail) if filled == qty and remaining == 0 else (CONTRADICTION, f"수량 모순: {detail}")
    if state == "CANCELLED":
        return (CLOSED, detail) if remaining == 0 and filled < qty else (CONTRADICTION, f"수량 모순: {detail}")
    if state == "REJECTED":
        return (CLOSED, detail) if filled == 0 and remaining == 0 else (CONTRADICTION, f"수량 모순: {detail}")
    if state == "MODIFIED":
        return (CLOSED, detail) if remaining == 0 else (UNRESOLVED, detail)
    if state == "UNKNOWN":
        return UNRESOLVED, detail
    return CONTRADICTION, f"해석할 수 없는 주문 상태: {detail}"


def canonical_order_number(value):
    """1000 / '1000' / ' 000001000 ' → '000001000'. bool·빈 값·0·숫자 아님·10자리 이상 → None (귀속 불명)."""
    if type(value) not in (str, int):
        return None
    try:
        return _broker_order_number(value)
    except KiwoomError:
        return None
