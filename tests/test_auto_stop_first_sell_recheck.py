"""다음 정규장 최초 매도 전 손절 재확인 (FakeBroker + 가짜 시계 + 임시 SQLite). 실계좌 주문 없음.

주문을 한 번도 보내지 않은 청산 이벤트는 다음 정규장 최초 매도 직전에 최신 유효 시세와 등록 손절가를 다시 비교한다.
  - 손절가 이하 → 기존 안전 조건대로 최초 매도
  - 손절가 초과 → 매도하지 않고 이벤트 종료, 같은 손절가·수량의 새 ACTIVE 포지션으로 감시 재개
  - 시세 실패·무효 → 매도 보류 + 알림 (이벤트·포지션 유지)
주문 이력이 있는 이벤트는 대상이 아니다.
"""
import json
from decimal import Decimal

import pytest

from tests.auto_stop_fakes import Harness, NoOrderReader, ts
from trading.auto_stop.quotes import QuoteUnavailable
from trading.auto_stop.service import daily_report
from trading.auto_stop.settings import CONTRACTS
from trading.auto_stop.store import ClaimRefused, LeaseLost


@pytest.fixture
def h(tmp_path, monkeypatch):
    return Harness(tmp_path, monkeypatch)


AFTER_CUTOFF = ts(2026, 11, 23, 15, 56)     # 월 cutoff(15:55) 이후
NEXT_OPEN = ts(2026, 11, 24, 9, 31)         # 화 정규장


def late_trigger(h, price="44.00"):
    h.clock.set(AFTER_CUTOFF)
    h.broker.price = Decimal(price)
    h.tick()


def positions(h, ticker="T"):
    return [p for p in h.store.positions() if p["ticker"] == ticker]


def audits(h, action):
    return h.store.audits(action, 0, 1e18)


# ── 손절가 초과: 매도 없이 감시 재개 ─────────────────────────────
def test_recovered_next_session_reverts_without_sell(h):
    pid = h.add(qty=10, stop="45.00")
    late_trigger(h)
    ev = h.event(pid)
    assert ev["state"] == "CARRY_OVER" and h.pos(pid)["state"] == "EXITING" and h.broker.sells == []

    h.broker.price = Decimal("46.00")
    h.clock.set(NEXT_OPEN); h.tick()

    assert h.broker.sells == [] and h.orders() == []
    old_ev = h.store.event(ev["id"])
    assert old_ev["state"] == "DONE" and "손절 재확인" in old_ev["review_reason"]
    old = h.pos(pid)
    assert old["state"] == "DISABLED" and old["remaining_managed_qty"] == 10
    new = [p for p in positions(h) if p["id"] != pid]
    assert len(new) == 1
    n = new[0]
    assert n["state"] == "ACTIVE" and n["auto_paused"] == 0
    assert n["stop_price"] == old["stop_price"] == "45.00"                       # 손절가 유지
    assert n["initial_managed_qty"] == n["remaining_managed_qty"] == 10          # 관리 수량 유지
    assert n["scan_result_id"] == old["scan_result_id"] and n["source"] == old["source"]
    assert n["broker_qty_at_register"] == old["broker_qty_at_register"]
    d = json.loads(n["details"])
    assert d["resumed_from"] == pid and d["resumed_event_id"] == ev["id"] and "watch_ended_at" not in d
    a = audits(h, "trigger_reverted")
    assert len(a) == 1 and a[0]["details"]["new_position_id"] == n["id"]
    assert f"event:{ev['id']}:trigger_reverted" in h.alert_keys()
    sent = [(sev, t) for sev, t in h.sent_alerts if "손절 재확인" in t]
    assert len(sent) == 1 and sent[0][0] == "WARN" and f"새 포지션 #{n['id']}" in sent[0][1]


def test_after_revert_retrigger_in_session_sells_once(h):
    pid = h.add(qty=10, stop="45.00")
    late_trigger(h)
    h.broker.price = Decimal("46.00")
    h.clock.set(NEXT_OPEN); h.tick()
    new_id = [p["id"] for p in positions(h) if p["id"] != pid][0]

    h.broker.price = Decimal("46.50")
    h.clock.advance(60); h.tick()
    assert h.broker.sells == [] and h.pos(new_id)["state"] == "ACTIVE"            # 손절가 위: 감시만

    h.broker.price = Decimal("44.50")
    h.clock.advance(60); h.tick()                                                 # 재트리거 (cutoff 전, 같은 날)
    ev2 = h.event(new_id)
    assert ev2["state"] == "OPEN" and h.pos(new_id)["state"] == "EXITING"
    assert len(h.broker.sells) == 1 and h.broker.sells[0]["qty"] == 10
    o = h.orders()[0]
    assert o["kind"] == "ORIGINAL" and o["exit_event_id"] == ev2["id"]
    assert "first_sell_recheck" not in json.loads(o["details"])                  # 당일 트리거는 재확인 대상 아님
    h.clock.advance(60); h.tick(3)
    assert len(h.broker.sells) == 1                                               # 미확정 주문 있으면 신규 없음
    assert h.pos(pid)["state"] == "DISABLED"                                      # 이전 포지션은 되살아나지 않음


def test_revert_does_not_repeat_or_touch_new_position(h):
    pid = h.add()
    late_trigger(h)
    h.broker.price = Decimal("46.00")
    h.clock.set(NEXT_OPEN); h.tick()
    h.clock.advance(60); h.tick(3)
    assert len(audits(h, "trigger_reverted")) == 1 and len(positions(h)) == 2
    assert len([p for p in positions(h) if p["state"] == "ACTIVE"]) == 1


# ── 손절가 이하: 기존 안전 조건대로 최초 매도 ────────────────────
def test_still_below_stop_next_session_sells_original_with_evidence(h):
    pid = h.add(qty=10, stop="45.00")
    late_trigger(h)
    h.broker.price = Decimal("44.80")
    h.clock.set(NEXT_OPEN); h.tick()
    assert len(h.broker.sells) == 1 and h.broker.sells[0]["price"] == Decimal("44.57")   # 44.80 × 0.995 내림
    o = h.orders()[0]
    assert o["kind"] == "ORIGINAL" and o["state"] == "SUBMITTED"
    ev = json.loads(o["details"])["first_sell_recheck"][0]
    assert ev["price"] == "44.80" and ev["stop"] == "45.00"
    assert audits(h, "trigger_reverted") == [] and len(positions(h)) == 1


def test_equal_to_stop_counts_as_below(h):
    h.add(stop="45.00")
    late_trigger(h)
    h.broker.price = Decimal("45.00")
    h.clock.set(NEXT_OPEN); h.tick()
    assert len(h.broker.sells) == 1 and audits(h, "trigger_reverted") == []


# ── 시세 실패·무효: 보류 + 알림 ─────────────────────────────────
def test_stale_quote_next_session_holds_and_alerts(h):
    pid = h.add()
    late_trigger(h)
    ev = h.event(pid)
    h.broker.price = Decimal("46.00")
    h.broker.quote_age = 300                                                      # 120초 초과
    h.clock.set(NEXT_OPEN); h.tick()
    assert h.broker.sells == [] and audits(h, "trigger_reverted") == []
    assert h.store.event(ev["id"])["state"] == "OPEN" and h.pos(pid)["state"] == "EXITING"
    assert any(k.startswith(f"event:{ev['id']}:carry_recheck_hold:") for k in h.alert_keys())

    h.broker.quote_age = 30                                                       # 유효 시세 회복
    h.clock.advance(60); h.tick()
    assert h.broker.sells == [] and len(audits(h, "trigger_reverted")) == 1


def test_quote_error_next_session_holds_and_alerts(h):
    pid = h.add()
    late_trigger(h)
    ev = h.event(pid)
    h.broker.quote_exc = QuoteUnavailable("T: 시세 조회 실패", info={"category": "http_5xx", "http_status": 503})
    h.clock.set(NEXT_OPEN); h.tick()
    assert h.broker.sells == [] and audits(h, "trigger_reverted") == []
    assert h.store.event(ev["id"])["state"] == "OPEN" and h.pos(pid)["state"] == "EXITING"
    assert any(":carry_recheck_hold:" in k for k in h.alert_keys())


# ── 당일 차단 후 이월된 트리거도 같은 규칙 ───────────────────────
def test_blocked_same_day_then_carried_is_rechecked(h, monkeypatch):
    monkeypatch.setenv("ACCOUNT1_ORDER_ENABLED", "false")
    pid = h.add()
    h.broker.price = Decimal("44.00")
    h.tick()                                                                      # 월 10:00 트리거, LIVE 차단
    ev = h.event(pid)
    assert ev["state"] == "OPEN" and h.broker.sells == []
    h.clock.set(ts(2026, 11, 23, 16, 5)); h.tick()
    assert h.store.event(ev["id"])["state"] == "CARRY_OVER"
    monkeypatch.setenv("ACCOUNT1_ORDER_ENABLED", "true")
    h.broker.price = Decimal("47.00")
    h.clock.set(NEXT_OPEN); h.tick()
    assert h.broker.sells == [] and h.store.event(ev["id"])["state"] == "DONE"
    assert len(audits(h, "trigger_reverted")) == 1


def test_same_day_trigger_is_not_rechecked(h, monkeypatch):
    """당일 차단 후 같은 날 해제되면 기존대로 매도한다 (재확인은 다음 정규장 최초 매도에만 적용)."""
    monkeypatch.setenv("ACCOUNT1_ORDER_ENABLED", "false")
    h.add()
    h.broker.price = Decimal("44.00")
    h.tick()
    monkeypatch.setenv("ACCOUNT1_ORDER_ENABLED", "true")
    h.broker.price = Decimal("46.00")
    h.clock.advance(60); h.tick()
    assert len(h.broker.sells) == 1 and audits(h, "trigger_reverted") == []


# ── 주문 이력이 있는 이벤트: 규칙 미적용 ─────────────────────────
def test_event_with_prior_order_is_not_rechecked_carry_over_order(h):
    pid = h.add()
    h.set(replace_enabled=False)
    h.clock.set(ts(2026, 11, 23, 15, 40))
    h.broker.price = Decimal("44.00"); h.tick()
    h.clock.set(ts(2026, 11, 23, 16, 5))
    h.broker.fill("1000", 2, state="CANCELLED"); h.tick()                         # 마감 후 소멸
    h.broker.price = Decimal("50.00")                                             # 다음 날 회복
    h.clock.set(NEXT_OPEN); h.tick()
    assert audits(h, "trigger_reverted") == []
    assert len(h.broker.sells) == 2 and h.orders()[1]["kind"] == "CARRY_OVER"     # 기존 이월 정책 그대로


def test_event_with_prior_order_live_without_post_close_contract_goes_review(h):
    pid = h.add()
    h.set(replace_enabled=False, verified_contracts=frozenset(CONTRACTS) - {"POST_CLOSE_EXPIRY"})
    h.clock.set(ts(2026, 11, 23, 15, 40))
    h.broker.price = Decimal("44.00"); h.tick()
    h.clock.set(ts(2026, 11, 23, 16, 5))
    h.broker.fill("1000", 0, state="CANCELLED"); h.tick()
    h.broker.price = Decimal("50.00")
    h.clock.set(NEXT_OPEN); h.tick()
    assert h.event(pid)["state"] == "NEEDS_REVIEW" and len(h.broker.sells) == 1
    assert audits(h, "trigger_reverted") == [] and len(positions(h)) == 1


def test_unresolved_order_overnight_not_rechecked(h):
    pid = h.add()
    h.set(replace_enabled=False)
    h.clock.set(ts(2026, 11, 23, 15, 40))
    h.broker.price = Decimal("44.00"); h.tick()
    h.clock.set(ts(2026, 11, 23, 16, 5)); h.tick()
    h.broker.price = Decimal("50.00")
    h.clock.set(NEXT_OPEN); h.tick()
    assert len(h.broker.sells) == 1 and audits(h, "trigger_reverted") == []
    assert h.event(pid)["state"] == "OPEN" and h.orders()[0]["state"] == "SUBMITTED"


def test_rejected_original_stays_review_not_reverted(h):
    from trading.kiwoom_orders import OrderRejected
    pid = h.add()
    late_trigger(h)
    h.broker.sell_exc = OrderRejected("거절")
    h.broker.price = Decimal("44.00")
    h.clock.set(NEXT_OPEN); h.tick()
    assert h.event(pid)["state"] == "NEEDS_REVIEW"
    h.broker.sell_exc = None
    h.broker.price = Decimal("50.00")
    h.clock.advance(60); h.tick(2)
    assert audits(h, "trigger_reverted") == [] and h.pos(pid)["state"] == "NEEDS_REVIEW"


# ── SHADOW 도 같은 상태 머신 ─────────────────────────────────────
def test_shadow_revert_uses_no_order_path(tmp_path, monkeypatch):
    env = {"KIWOOM_WEB_ENABLED": "true", "AUTO_STOP_US_MODE": "SHADOW"}
    hh = Harness(tmp_path, monkeypatch, env=env, mode="SHADOW")
    reader = NoOrderReader(hh.clock)
    from trading.auto_stop.brokers import ShadowBroker
    shadow = ShadowBroker(reader, "NEXT_QUOTE")
    hh.factory = lambda mode: shadow
    hh.engine = hh.new_engine("w1")
    pid = hh.add(mode="SHADOW")
    hh.clock.set(AFTER_CUTOFF)
    reader.price = Decimal("44.00"); hh.tick()
    assert hh.event(pid)["state"] == "CARRY_OVER"
    reader.price = Decimal("46.00")
    hh.clock.set(NEXT_OPEN); hh.tick()
    assert hh.store.orders() == [] and len(audits(hh, "trigger_reverted")) == 1
    new = [p for p in hh.store.positions() if p["id"] != pid][0]
    assert new["mode"] == "SHADOW" and new["state"] == "ACTIVE"


# ── 저장소 조건 (한 트랜잭션, 실패 시 아무것도 쓰지 않음) ──────────
def _late_event(h):
    pid = h.add()
    late_trigger(h)
    return pid, h.event(pid)


def _snapshot(h):
    return ([dict(p) for p in h.store.positions()], [dict(e) for e in h.store.events()],
            len(audits(h, "trigger_reverted")), len(h.alert_keys()))


def test_store_revert_requires_lease(h):
    pid, ev = _late_event(h)
    before = _snapshot(h)
    with pytest.raises(LeaseLost):
        h.store.revert_trigger(h.clock(), owner="other", event_id=ev["id"], quote_price=Decimal("46"),
                               quote_as_of=h.clock(), alert=("k", "WARN", "t"))
    assert _snapshot(h) == before


def test_store_revert_refuses_event_with_order(h):
    pid, ev = _late_event(h)
    h.clock.set(NEXT_OPEN)
    h.store.acquire_lease("w1", h.clock(), 90)
    h.store.update_event(ev["id"], h.clock(), state="OPEN", next_order_kind="ORIGINAL")
    h.store.claim_sell(h.clock(), owner="w1", event_id=ev["id"], kind="ORIGINAL", qty=10, ref_price=Decimal("44"),
                       ref_source="CUR", quote_as_of=h.clock(), limit_price=Decimal("43.78"), settings=h.st,
                       guard=lambda: None)
    before = _snapshot(h)
    with pytest.raises(ClaimRefused, match="recheck_has_orders"):
        h.store.revert_trigger(h.clock(), owner="w1", event_id=ev["id"], quote_price=Decimal("46"),
                               quote_as_of=h.clock(), alert=("k", "WARN", "t"))
    assert _snapshot(h) == before


def test_store_revert_refuses_paused_or_filled_or_mismatched_stop(h):
    pid, ev = _late_event(h)
    h.store.acquire_lease("w1", h.clock(), 90)
    for change, expect in ((dict(auto_paused=1), "recheck_position_state"),
                           (dict(total_filled_qty=1), "recheck_position_state"),
                           (dict(stop_price="44.00"), "recheck_stop_mismatch")):
        orig = {k: h.pos(pid)[k] for k in change}
        h.store.update_position(pid, h.clock(), **change)
        before = _snapshot(h)
        with pytest.raises(ClaimRefused, match=expect):
            h.store.revert_trigger(h.clock(), owner="w1", event_id=ev["id"], quote_price=Decimal("46"),
                                   quote_as_of=h.clock(), alert=("k", "WARN", "t"))
        assert _snapshot(h) == before
        h.store.update_position(pid, h.clock(), **orig)


def test_store_revert_refuses_closed_event(h):
    pid, ev = _late_event(h)
    h.store.acquire_lease("w1", h.clock(), 90)
    h.store.update_event(ev["id"], h.clock(), state="NEEDS_REVIEW")
    with pytest.raises(ClaimRefused, match="recheck_event_state"):
        h.store.revert_trigger(h.clock(), owner="w1", event_id=ev["id"], quote_price=Decimal("46"),
                               quote_as_of=h.clock(), alert=("k", "WARN", "t"))


# ── 일일 보고 귀속: 이전 포지션은 트리거 날까지, 새 포지션은 재개 시각부터 ─
def test_daily_report_attributes_watch_to_successor(h):
    pid = h.add()
    late_trigger(h)
    h.broker.price = Decimal("46.00")
    h.clock.set(NEXT_OPEN); h.tick()
    new_id = [p["id"] for p in positions(h) if p["id"] != pid][0]
    h.clock.advance(300); h.tick(3)
    rep = daily_report(h.store, "2026-11-24", "LIVE", settings=h.st, now=h.clock())
    watched = {p["id"]: p for p in rep["watch"]["positions"]}
    assert new_id in watched and pid not in watched                              # 이전 포지션은 이월 후속만
    w = watched[new_id]["window"]
    assert w["start"] == h.pos(new_id)["created_at"]                             # 감시 구간은 재개 시각부터
    assert any(f["position_id"] == pid for f in rep["exit_followups"])          # 종료된 이벤트는 후속 이력으로 보임
