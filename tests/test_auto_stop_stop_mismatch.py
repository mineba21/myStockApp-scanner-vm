"""이벤트 손절가 ≠ 포지션 손절가 무결성 오류 방어 (Codex 통합 리뷰 PR #19, 2026-12-07). 실주문 없음.

불일치면 매도도, 감시 복귀(후속 포지션 생성)도 하지 않고 NEEDS_REVIEW + 알림. 어느 쪽 손절가도 고치지 않는다.
"""
import sqlite3
from decimal import Decimal

import pytest

from tests.auto_stop_fakes import Harness, ts
from trading.auto_stop.store import ClaimRefused


@pytest.fixture
def h(tmp_path, monkeypatch):
    return Harness(tmp_path, monkeypatch)


def set_pos_stop(h, pid, stop):
    db = sqlite3.connect(h.st.journal_path)
    db.execute("UPDATE auto_stop_positions SET stop_price=? WHERE id=?", (stop, pid))
    db.commit(); db.close()


def after_close_trigger(h, pid):
    """cutoff 이후 트리거 → 다음 정규장 첫 매도 직전 재확인 경로."""
    h.clock.set(ts(2026, 11, 23, 15, 57))
    h.broker.price = Decimal("44.00")
    h.tick()
    ev = h.event(pid)
    assert ev["state"] in ("OPEN", "CARRY_OVER") and h.broker.sells == []
    h.clock.set(ts(2026, 11, 24, 10, 0))
    return ev


def assert_review_no_side_effects(h, pid, stops):
    assert h.broker.sells == []
    assert h.event(pid)["state"] == "NEEDS_REVIEW" and h.pos(pid)["state"] == "NEEDS_REVIEW"
    assert len(h.store.positions()) == 1                              # 후속 포지션 없음
    assert (h.event(pid)["stop_price"], h.pos(pid)["stop_price"]) == stops   # 어느 쪽도 고치지 않음
    assert any("손절가 불일치" in t for _, t in h.sent_alerts) or \
        any("손절가 불일치" in (a["text"] or "") for a in h.store.recent_alerts(50))


def test_recheck_mismatch_lower_position_stop_no_revert_review(h):
    pid = h.add(stop="45.00")
    after_close_trigger(h, pid)
    set_pos_stop(h, pid, "40.00")
    h.broker.price = Decimal("42.00")          # 이벤트 45 이하, 포지션 40 초과 → 기존: 되돌림 시도(거부 반복)
    h.tick(2)
    assert_review_no_side_effects(h, pid, ("45.00", "40.00"))


def test_recheck_mismatch_higher_position_stop_no_sell_review(h):
    pid = h.add(stop="45.00")
    after_close_trigger(h, pid)
    set_pos_stop(h, pid, "50.00")
    h.broker.price = Decimal("47.00")          # 이벤트 45 초과, 포지션 50 이하 → 기존: 매도
    h.tick()
    assert_review_no_side_effects(h, pid, ("45.00", "50.00"))


def test_same_day_first_sell_with_mismatch_review(h):
    pid = h.add(stop="45.00")
    db = sqlite3.connect(h.st.journal_path)    # 트리거 직후·전송 전 불일치 (당일 경로)
    h.broker.price = Decimal("44.00")
    orig = h.engine._send

    def send(mc, ev, pos):
        set_pos_stop(h, pid, "43.00")
        return orig(mc, ev, pos)
    h.engine._send = send
    h.tick()
    db.close()
    assert_review_no_side_effects(h, pid, ("45.00", "43.00"))


def test_claim_rejects_mismatch_introduced_after_precheck(h):
    pid = h.add(stop="45.00")
    real = h.store.claim_sell

    def racing_claim(*a, **k):
        set_pos_stop(h, pid, "41.00")          # 사전 검사 통과 뒤 선점 직전 변경
        return real(*a, **k)
    h.store.claim_sell = racing_claim
    h.broker.price = Decimal("44.00")
    h.tick()
    assert h.broker.sells == []
    h.store.claim_sell = real
    h.tick()
    assert_review_no_side_effects(h, pid, ("45.00", "41.00"))


def test_store_claim_sell_refuses_stop_mismatch_directly(h):
    pid = h.add(stop="45.00")
    h.broker.price = Decimal("44.00")
    h.engine._send = lambda mc, ev, pos: ("blocked", "test")     # 트리거만 만들고 전송은 막는다
    h.tick()
    eid = h.event(pid)["id"]
    set_pos_stop(h, pid, "44.50")
    assert h.store.acquire_lease("w1", h.clock(), 90)
    with pytest.raises(ClaimRefused, match="stop_mismatch"):
        h.store.claim_sell(h.clock(), owner="w1", event_id=eid, kind="ORIGINAL", qty=1, ref_price=Decimal("44"),
                           ref_source="CUR", quote_as_of=h.clock(), limit_price=Decimal("43.78"),
                           settings=h.st, guard=lambda: None)
    assert h.store.orders() == []


def test_numerically_equal_stops_are_not_a_mismatch(h):
    pid = h.add(stop="45.00")
    after_close_trigger(h, pid)
    set_pos_stop(h, pid, "45")                 # 표기만 다름
    h.broker.price = Decimal("46.00")
    h.tick()
    assert h.broker.sells == [] and h.event(pid)["state"] == "DONE"
    assert len(h.store.positions(states=("ACTIVE",))) == 1          # 정상 되돌림 1건
    h.tick(3)
    assert len(h.store.positions()) == 2                             # 중복 생성 없음
