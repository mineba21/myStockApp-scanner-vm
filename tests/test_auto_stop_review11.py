"""잔여 P1 (2026-11-29): 이전 버전 수동 UNKNOWN 해제가 미해결 상태(SUBMITTED·PARTIAL_FILLED)만 커밋하고 NEEDS_REVIEW
저장 전에 중단된 경우, 재시작 후 재주문 목적 자동 취소·자동 매도가 나가지 않아야 한다 (이전 부분 저장 가드 범위 확장).
실주문·실취소 없음 (모의 브로커, 임시 SQLite)."""
import pytest

from tests.auto_stop_fakes import ts
from tests.test_auto_stop_review4 import sh
from tests.test_auto_stop_review7 import open_order_23
from tests.test_auto_stop_review8 import row, unknown_23
from tests.test_auto_stop_review10 import NEXT_DAY, R_IN, SAME_DAY, after_ticks, restart

AT = ts(2026, 11, 23, 10, 30)


def legacy_unresolved(h, *, state, filled, ledger, audit_state=None, audit_target=None):
    """이전 버전 resolve_unknown 이 체결 반영·상태 전이만 커밋하고 NEEDS_REVIEW 전에 중단된 상태 (테스트 저널에서만 구성)."""
    pid, o = unknown_23(h)
    if ledger:
        assert h.store.apply_fill(o["id"], AT, filled, {"source": "manual_resolve"}) == "APPLIED"
    broker_state = "PARTIAL" if filled else "OPEN"
    assert h.store.transition(o["id"], AT, frm="UNKNOWN", to=state, broker_state=broker_state, order_number="5000",
                              order_date="2026-11-23")
    if audit_state:
        h.store.audit(AT, "web", "resolve_unknown", audit_target or o["id"],
                      {"order_number": "5000", "broker_state": audit_state})
    row(h, broker_state, filled)
    assert h.event(pid)["state"] == "OPEN"
    return pid, h.store.order(o["id"])


def ledger_sum(h, oid):
    return sum(r["applied_delta"] for r in h.store.fill_ledger([oid]))


CASES = {
    "partial_ledger": dict(state="PARTIAL_FILLED", filled=4, ledger=True),
    "submitted_audit_open": dict(state="SUBMITTED", filled=0, ledger=False, audit_state="OPEN"),
    # 감사 기록은 접수(OPEN) 해제였지만, 그 뒤 체결이 반영돼 현재는 부분체결인 주문 (정확한 상태 일치로 판정하지 않는다)
    "audit_open_then_partial": dict(state="PARTIAL_FILLED", filled=4, ledger=False, audit_state="OPEN"),
}


@pytest.mark.parametrize("case", list(CASES))
def test_guard_blocks_unresolved_manual(tmp_path, monkeypatch, case):
    h = sh(tmp_path, monkeypatch)
    pid, o = legacy_unresolved(h, **CASES[case])
    if case == "audit_open_then_partial":             # 체결은 엔진 대조가 반영한 것으로 구성 (원장 출처 status)
        assert h.store.apply_fill(o["id"], AT, 4, {"source": "status"}) == "APPLIED"
    restart(h)
    assert after_ticks(h, SAME_DAY[R_IN] + NEXT_DAY) == (0, 0)          # 재주문 목적 취소·자동 매도 없음
    ev = h.event(pid)
    assert ev["state"] == "NEEDS_REVIEW" and "사람 확인 기록 누락" in ev["review_reason"]
    assert h.pos(pid)["state"] == "EXITING" and [x["id"] for x in h.orders()] == [o["id"]]
    # 기존 주문 체결 대조는 계속된다
    h.broker.fill("5000", 7)
    h.clock.advance(60); h.tick()
    assert ledger_sum(h, o["id"]) == 7 and h.pos(pid)["remaining_managed_qty"] == 3
    assert h.event(pid)["state"] == "NEEDS_REVIEW" and len(h.broker.cancels) == 0
    h.broker.fill("5000", 10)
    h.clock.advance(60); h.tick()
    assert h.pos(pid)["state"] == "SOLD" and h.event(pid)["state"] == "DONE"     # 기존 종료 정책
    assert ledger_sum(h, o["id"]) == 10 and len(h.broker.sells) == 0


def _plain_partial(h):
    pid, o = open_order_23(h)
    h.broker.fill(o["order_number"], 4)
    h.clock.set(ts(2026, 11, 23, 11, 0)); h.tick()
    assert h.store.order(o["id"])["state"] == "PARTIAL_FILLED"
    return pid, o


def test_guard_keeps_replace_for_plain_partial(tmp_path, monkeypatch):
    """증거 없는 일반 부분체결 주문은 기존 재주문 정책 그대로 (재주문 목적 취소 1건)."""
    h = sh(tmp_path, monkeypatch)
    pid, o = _plain_partial(h)
    _, cancels = after_ticks(h, [ts(2026, 11, 23, 11, 1)])
    assert cancels == 1 and h.event(pid)["state"] == "OPEN"


def test_guard_ignores_unrelated_unresolved_evidence(tmp_path, monkeypatch):
    """원장 출처 status 와 다른 주문을 가리키는 감사 기록은 수동 해제 증거가 아니다."""
    h = sh(tmp_path, monkeypatch)
    pid, o = _plain_partial(h)
    h.store.audit(AT, "web", "resolve_unknown", 999, {"order_number": "1", "broker_state": "OPEN"})
    _, cancels = after_ticks(h, [ts(2026, 11, 23, 11, 1)])
    assert cancels == 1 and h.event(pid)["state"] == "OPEN"
