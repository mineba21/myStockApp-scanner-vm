"""2026-12-24 LIVE 2단계: CINF·EVRG 미체결 취소와 취소 확정 후 잔여 재주문. 가짜 시계·브로커·임시 저널 전용."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from decimal import Decimal

import pytest

from tests.auto_stop_fakes import Harness, ts
from trading.auto_stop import alternative as alt, service, settings as S
from trading.auto_stop.first_sell import StopEvidence
from trading.kiwoom_execution_evidence import ExecutionEvidence
from trading.kiwoom_orders import OrderRejected, OrderUnknown

CAPS = {"CINF": 5, "EVRG": 48}


@pytest.fixture
def h(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, sell_alternative=alt.SCOPE, replace_alternative=alt.REPLACE_SCOPE,
                replace_enabled=True, verified_contracts=frozenset(S.LIVE_REQUIRED))
    h.ids, h.live = {}, {}
    for ticker, qty, price, stop in (("CINF", 5, "165", "157.61"), ("EVRG", 48, "80", "76.47")):
        h.broker.holding[ticker] = dict(qty=qty, sellable=qty, avg_cost=Decimal(price))
        h.broker.prices[ticker] = Decimal(price)
        sid = h.add(mode="SHADOW", ticker=ticker, qty=qty, broker_qty=qty, stop=stop, avg_cost=price)
        h.ids[ticker] = sid
        monkeypatch.setitem(alt.APPROVED, ticker, (qty, stop, alt.fingerprint(h.pos(sid))))
    return h


def start(h, ticker="CINF"):
    """승격 → 손절 도달 → 최초 매도 접수. 최초 주문번호를 돌려준다."""
    h.live[ticker] = service.promote(h.store, h.broker, h.ids[ticker], confirmation_ticker=ticker,
                                     settings=h.st, now=h.clock())["id"]
    h.broker.prices[ticker] = Decimal("157.60") if ticker == "CINF" else Decimal("76.46")
    h.tick()
    assert [s["qty"] for s in h.broker.sells if s["ticker"] == ticker] == [CAPS[ticker]]
    return h.broker.sells[-1]["number"]


def cancel_requested(h, ticker="CINF", filled=0):
    n = start(h, ticker)
    if filled:
        h.broker.fill(n, filled)
        h.tick()
    h.clock.advance(300)
    h.tick()
    assert h.broker.cancels == [n] and h.orders()[0]["state"] == "CANCEL_PENDING"
    return n


def oversold(h):
    """한 번에 살아 있을 수 있는 매도와 누적 체결의 합이 승인 수량을 넘었는지."""
    for t, cap in CAPS.items():
        rows = [r for r in h.broker.rows.values() if r["ticker"] == t]
        if sum(r["filled_quantity"] + r["remaining_quantity"] for r in rows) > cap:
            return True
    return False


# ── 정상 흐름 ───────────────────────────────────────────────
@pytest.mark.parametrize("ticker,before,late", [("CINF", 0, 0), ("CINF", 2, 0), ("CINF", 2, 1), ("EVRG", 13, 20)])
def test_cancel_then_replace_only_confirmed_remainder(h, ticker, before, late):
    n = cancel_requested(h, ticker, before)
    if late:                                         # 취소 대기 중 추가 체결
        h.broker.fill(n, before + late)
        h.tick()
        assert h.orders()[0]["state"] == "CANCEL_PENDING"
    h.tick(3)
    assert len(h.broker.sells) == 1                   # 취소 확정 전 재주문 없음
    h.broker.fill(n, before + late, state="CANCELLED")
    h.broker.prices[ticker] -= Decimal("1")
    h.tick()
    left = CAPS[ticker] - before - late
    assert [s["qty"] for s in h.broker.sells] == [CAPS[ticker], left] and not oversold(h)
    assert h.broker.sells[1]["price"] < h.broker.sells[0]["price"]
    h.broker.fill(h.broker.sells[1]["number"], left)
    h.tick(2)
    pos = h.pos(h.live[ticker])
    assert pos["state"] == "SOLD" and pos["total_filled_qty"] == CAPS[ticker]
    assert h.broker.cancels == [n]


def test_not_before_300_seconds(h):
    start(h)
    h.clock.advance(299)
    h.tick()
    assert not h.broker.cancels


def test_filled_while_cancel_pending_ends_without_replace(h):
    n = cancel_requested(h, filled=2)
    h.broker.fill(n, 5)
    h.tick(3)
    assert h.pos(h.live["CINF"])["state"] == "SOLD" and len(h.broker.sells) == 1


def test_session_limit_stops_after_three_replacements(h):
    start(h)
    for _ in range(3):
        n = h.broker.sells[-1]["number"]
        h.clock.advance(300)
        h.tick()
        h.broker.fill(n, 0, state="CANCELLED")
        h.tick()
    assert len(h.broker.sells) == 4
    h.clock.advance(300)
    h.tick(3)
    assert len(h.broker.sells) == 4 and len(h.broker.cancels) == 3 and not oversold(h)
    assert h.event(h.live["CINF"])["state"] == "NEEDS_REVIEW"


# ── 취소 확정 증거 ──────────────────────────────────────────
@pytest.mark.parametrize("over", [
    dict(cancelled_quantity=3),                       # 체결 2 가 아직 반영되지 않은 행
    dict(cancelled_quantity=0), dict(cancelled_quantity=None),
    dict(cancelled_quantity=5, filled_quantity=2),    # 체결+취소 > 주문
])
def test_incomplete_cancel_row_keeps_waiting(h, over):
    n = cancel_requested(h)
    h.broker.rows[n].update({"state": "CANCELLED", "remaining_quantity": 0, "filled_quantity": 0, **over})
    h.tick(3)
    assert h.orders()[0]["state"] == "CANCEL_PENDING" and len(h.broker.sells) == 1
    h.clock.advance(300)
    h.tick(2)
    assert len(h.broker.sells) == 1 and any(k.endswith(":cancel_stuck") for k in h.alert_keys())


def test_late_fill_after_unproven_row_reduces_replacement(h):
    n = cancel_requested(h)
    h.broker.rows[n].update(state="CANCELLED", remaining_quantity=0, cancelled_quantity=3)
    h.tick()
    assert len(h.broker.sells) == 1
    h.broker.fill(n, 2, state="CANCELLED")
    h.tick()
    assert [s["qty"] for s in h.broker.sells] == [5, 3] and not oversold(h)


RAW = dict(crnc_code="USD", slby_tp_nm="매도", stk_cd="CINF", ord_no="000001000", ord_qty="5", cntr_qty="2",
           ord_remnq="0", cncl_qty="3", mdfy_qty="0", ord_uv="157.00", ord_time="23:40:00", ord_stat_nm="무효주문",
           cntr_uv="157.10", cntr_time="23:41:00")


@pytest.mark.parametrize("over,state,proven", [
    ({}, "REJECTED", True), (dict(ord_stat_nm="취소완료"), "CANCELLED", True),
    (dict(cntr_qty="0", cncl_qty="5"), "CANCELLED", True),
    (dict(cntr_qty="0", cncl_qty="3"), "REJECTED", False), (dict(ord_remnq="1"), "REJECTED", False),
    (dict(cntr_qty="0", cncl_qty="0"), "REJECTED", False), (dict(mdfy_qty="3"), "MODIFIED", False),
])
def test_partial_cancel_row_shapes(over, state, proven):
    row = {**RAW, **over}
    got, shared = StopEvidence.normalize(row, "20261223"), ExecutionEvidence.normalize(row, "20261223")
    assert got["state"] == shared["state"] == state   # 상태 이름은 공용 정규화와 항상 같다
    assert bool(alt.cancel_proof(got)) == proven


def raw(h, n, **over):
    """증권사 원본 행을 실제 정규화로 바꿔 주문 상태와 주문내역 양쪽에 돌려준다."""
    row = StopEvidence.normalize({**RAW, "ord_no": n.zfill(9), **over}, "20261123")
    h.broker.rows[n] = {**row, "account": "account1"}
    h.broker.external = [h.broker.rows[n]]


def test_raw_void_row_with_late_fill_end_to_end(h):
    """취소 3·체결 0 인 무효주문(체결 반영 전) → 체결 2 반영 → 잔여 3주만 재주문."""
    n = cancel_requested(h)
    raw(h, n, cntr_qty="0", cncl_qty="3")
    h.tick(3)
    o = h.orders()[0]
    assert (o["state"], o["broker_state"]) == ("CANCEL_PENDING", "CANCEL_UNPROVEN") and len(h.broker.sells) == 1
    h.broker.holding["CINF"].update(qty=3, sellable=3)
    raw(h, n)
    h.tick()
    assert h.orders()[0]["state"] == "CANCELLED" and h.pos(h.live["CINF"])["total_filled_qty"] == 2
    assert [s["qty"] for s in h.broker.sells] == [5, 3]


@pytest.mark.parametrize("scope", [alt.REPLACE_SCOPE, ""])
def test_void_partial_cancel_not_ours_stays_rejected(h, scope):
    """우리가 취소를 보내지 않은 주문의 판정은 2단계 설정과 무관하게 이전과 같다."""
    h.set(replace_alternative=scope, replace_enabled=bool(scope))
    n = start(h)
    h.broker.holding["CINF"].update(qty=3, sellable=3)
    raw(h, n)
    h.tick(2)
    assert h.orders()[0]["state"] == "REJECTED" and h.orders()[0]["filled_qty"] == 2
    assert h.event(h.live["CINF"])["state"] == "NEEDS_REVIEW" and len(h.broker.sells) == 1


@pytest.mark.parametrize("scope", [alt.REPLACE_SCOPE, ""])
@pytest.mark.parametrize("label,final", [("무효주문", "REJECTED"), ("취소완료", "CANCELLED")])
@pytest.mark.parametrize("closed", [False, True])
@pytest.mark.parametrize("filled,cancelled", [(0, 3), (1, 0), (0, 0)])
def test_external_cancel_keeps_tracking_late_fill(h, scope, label, final, closed, filled, cancelled):
    """앱에서 직접 취소: 체결이 빠진 행으로 종결하지 않고, 바로 알리고, 늦은 체결을 반영한 뒤 재주문 없이 끝낸다."""
    if label == "무효주문" and filled == cancelled == 0:
        pytest.skip("실제 거부와 구분할 수 없는 행 — test_plain_rejection_still_closes_at_once")
    h.set(replace_alternative=scope, replace_enabled=bool(scope))
    n, pid = start(h), h.live["CINF"]
    if closed:
        h.clock.set(ts(2026, 11, 23, 16, 5))
    raw(h, n, ord_stat_nm=label, cntr_qty=str(filled), cncl_qty=str(cancelled))
    h.tick(3)
    o = h.orders()[0]
    assert o["broker_state"] == "CANCEL_UNPROVEN" and o["state"] in ("SUBMITTED", "PARTIAL_FILLED")
    assert h.event(pid)["state"] == "NEEDS_REVIEW"
    assert len([k for k in h.alert_keys() if k == f"event:{h.event(pid)['id']}:review"]) == 1
    with pytest.raises(service.Refused):              # 늦은 체결을 기다리는 동안 관리 해제 불가
        service.disable(h.store, pid, now=h.clock())
    h.broker.holding["CINF"].update(qty=3, sellable=3)
    raw(h, n, ord_stat_nm=label)
    h.clock.advance(400)
    h.tick(3)
    assert h.orders()[0]["state"] == final and h.orders()[0]["filled_qty"] == 2
    assert h.pos(pid)["total_filled_qty"] == 2 and h.pos(pid)["remaining_managed_qty"] == 3
    assert h.event(pid)["state"] == "NEEDS_REVIEW" and len(h.broker.sells) == 1 and not h.broker.cancels


@pytest.mark.parametrize("label,filled", [("취소완료", "0"), ("무효주문", "1")])
def test_manual_resolve_refuses_incomplete_external_cancel(h, label, filled):
    """전송 결과 불명 주문도 취소 수량이 비어 있는 취소 행으로는 수동 종결할 수 없다."""
    n = start(h)
    o = h.orders()[0]
    h.store.transition(o["id"], h.clock(), frm=("SUBMITTED",), to="UNKNOWN")
    raw(h, n, ord_stat_nm=label, cntr_qty=filled, cncl_qty="0")
    with pytest.raises(service.Refused, match="합이 주문 수량과 맞지 않습니다"):
        service.resolve_unknown(h.store, h.broker, o["id"], order_number=n, confirmation_ticker="CINF", now=h.clock())
    assert h.orders()[0]["state"] == "UNKNOWN"


def review_text(h, pid):
    key = f"event:{h.event(pid)['id']}:review"
    with h.store.tx() as db:
        return db.execute("SELECT text FROM auto_stop_alerts WHERE dedup_key=?", (key,)).fetchone()["text"]


TRACKING, UNTRACKED = "추적은 계속합니다", "추적 중인 주문은 없습니다"


@pytest.mark.parametrize("over,tracked", [
    (dict(cntr_qty="0", cncl_qty="0"), False),                              # 무효주문 종결
    (dict(), False),                                                        # 외부 취소, 수량 일치 → 종결
    (dict(ord_stat_nm="취소완료"), False),
    (dict(cntr_qty="0", cncl_qty="3"), True),                               # 수량 불일치 → 계속 대조
])
def test_review_alert_says_whether_fills_are_still_tracked(h, over, tracked):
    n, pid = start(h), h.live["CINF"]
    raw(h, n, **over)
    h.tick()
    assert (h.orders()[0]["state"] in ("SUBMITTED", "PARTIAL_FILLED")) == tracked
    text = review_text(h, pid)
    assert (TRACKING in text) == tracked and (UNTRACKED in text) != tracked


def test_review_alert_when_order_was_never_accepted(h):
    h.broker.sell_exc = OrderRejected("rejected")
    pid = h.live["CINF"] = service.promote(h.store, h.broker, h.ids["CINF"], confirmation_ticker="CINF",
                                           settings=h.st, now=h.clock())["id"]
    h.broker.prices["CINF"] = Decimal("157.60")
    h.tick()
    assert h.orders()[0]["state"] == "REJECTED" and UNTRACKED in review_text(h, pid)


def test_review_alert_does_not_promise_tracking_for_numberless_unknown(h):
    start(h)
    pid, o = h.live["CINF"], h.orders()[0]
    h.store.transition(o["id"], h.clock(), frm=("SUBMITTED",), to="UNKNOWN", order_number=None)
    h.engine._review_event(h.event(pid), "테스트")
    assert UNTRACKED in review_text(h, pid)


def test_late_fill_after_void_close_is_not_booked_and_never_resold(h):
    """무효주문(체결 0·취소 0) 종결 뒤 늦은 체결: 저널에는 남지 않지만 어떤 tick 에서도 추가 매도가 없다."""
    n, pid = start(h), h.live["CINF"]
    raw(h, n, cntr_qty="0", cncl_qty="0")
    h.tick()
    raw(h, n)
    h.broker.holding["CINF"].update(qty=3, sellable=3)
    for day in (23, 24, 25):
        h.clock.set(ts(2026, 11, day, 11, 0))
        h.broker.prices["CINF"] -= Decimal("1")
        h.tick(3)
    assert h.pos(pid)["total_filled_qty"] == 0 and h.pos(pid)["state"] == "NEEDS_REVIEW"
    assert len(h.broker.sells) == 1 and not h.broker.cancels
    with pytest.raises(service.Refused):
        service.promote(h.store, h.broker, h.ids["CINF"], confirmation_ticker="CINF", settings=h.st, now=h.clock())


def test_numberless_unknown_tells_operator_to_retry_and_then_books_late_fill(h):
    """주문번호 없는 UNKNOWN 은 자동 대조되지 않는다: 거부 안내가 재시도를 요구하고, 재시도하면 늦은 체결이 반영된다."""
    n, pid = start(h), h.live["CINF"]
    o = h.orders()[0]
    h.store.transition(o["id"], h.clock(), frm=("SUBMITTED",), to="UNKNOWN", order_number=None)
    resolve = lambda: service.resolve_unknown(h.store, h.broker, o["id"], order_number=n,
                                              confirmation_ticker="CINF", now=h.clock())
    raw(h, n, ord_stat_nm="취소완료", cntr_qty="0", cncl_qty="0")
    with pytest.raises(service.Refused, match="자동으로 대조되지 않습니다.*다시 해제하세요"):
        resolve()
    assert h.orders()[0]["state"] == "UNKNOWN" and h.orders()[0]["order_number"] is None
    with pytest.raises(service.Refused):              # 잠금 유지
        service.disable(h.store, pid, now=h.clock())
    raw(h, n, ord_stat_nm="취소완료")                 # 체결 2 · 취소 3 반영
    resolve()
    assert h.orders()[0]["state"] == "CANCELLED" and h.pos(pid)["total_filled_qty"] == 2
    assert h.event(pid)["state"] == "NEEDS_REVIEW" and len(h.broker.sells) == 1


def test_plain_rejection_still_closes_at_once(h):
    n = start(h)
    raw(h, n, cntr_qty="0", cncl_qty="0")
    h.tick()
    assert h.orders()[0]["state"] == "REJECTED" and h.event(h.live["CINF"])["state"] == "NEEDS_REVIEW"


@pytest.mark.parametrize("block", ["kill", "hold", "closed"])
def test_stuck_cancel_alert_even_when_advance_is_skipped(h, block):
    cancel_requested(h)
    h.set(replace_after_sec=600)
    if block == "kill":
        h.store.set_kill_switch(h.clock(), True, actor="t", reason="test")
    elif block == "hold":
        h.store.runtime_set("api_errors", {"orders": 5}, h.clock())
    h.clock.set(ts(2026, 11, 23, 16, 5)) if block == "closed" else h.clock.advance(300)
    h.tick()
    assert any(k.endswith(":cancel_stuck") for k in h.alert_keys())


def test_each_waiting_period_alerts(h):
    n = cancel_requested(h)
    good = dict(h.broker.holding["CINF"])
    for i in range(2):
        h.broker.fill(n, 0, state="CANCELLED")
        h.broker.holding["CINF"].update(sellable=0)
        h.tick()
        assert len([k for k in h.alert_keys() if ":replace_waiting:" in k]) == i + 1
        h.broker.holding["CINF"] = dict(good)
        h.tick()
        n = h.broker.sells[-1]["number"]
        h.clock.advance(300)
        h.tick()


def unknown_cancel(h):
    n = start(h)
    h.broker.cancel_exc = OrderUnknown("lost")
    h.clock.advance(300)
    h.tick()
    h.broker.cancel_exc = None
    return n


@pytest.mark.parametrize("filled", [0, 1])
def test_manual_resolve_keeps_unknown_while_order_is_open(h, filled):
    n = unknown_cancel(h)
    if filled:
        h.broker.fill(n, filled)
    with pytest.raises(service.Refused, match="아직 미체결"):
        service.resolve_unknown(h.store, h.broker, h.orders()[0]["id"], order_number=n, confirmation_ticker="CINF",
                                now=h.clock())
    raw(h, n, cntr_qty=str(filled), cncl_qty="3")      # 늦은 체결이 빠진 취소 행
    h.tick(2)
    assert h.orders()[0]["state"] == "CANCEL_UNKNOWN"
    h.broker.holding["CINF"].update(qty=3, sellable=3)
    raw(h, n)
    h.tick(2)
    assert h.orders()[0]["state"] == "CANCELLED" and h.pos(h.live["CINF"])["total_filled_qty"] == 2
    assert h.event(h.live["CINF"])["state"] == "NEEDS_REVIEW" and len(h.broker.sells) == 1


@pytest.mark.parametrize("label", ["무효주문", "취소완료"])
def test_manual_resolve_needs_same_cancel_proof(h, label):
    n = unknown_cancel(h)
    oid = h.orders()[0]["id"]

    def resolve():
        return service.resolve_unknown(h.store, h.broker, oid, order_number=n, confirmation_ticker="CINF", now=h.clock())
    raw(h, n, ord_stat_nm=label, cntr_qty="0", cncl_qty="3")
    with pytest.raises(service.Refused, match="합이 주문 수량과 맞지 않습니다"):
        resolve()
    assert h.orders()[0]["state"] == "CANCEL_UNKNOWN"
    h.broker.holding["CINF"].update(qty=3, sellable=3)
    raw(h, n, ord_stat_nm=label)
    assert resolve()["state"] == "CANCELLED"
    h.tick(3)
    assert h.pos(h.live["CINF"])["total_filled_qty"] == 2 and len(h.broker.sells) == 1
    assert h.event(h.live["CINF"])["state"] == "NEEDS_REVIEW"


@pytest.mark.parametrize("over,filled", [({}, 2), (dict(cntr_qty="0"), 0)])
def test_other_live_positions_keep_previous_cancel_handling(tmp_path, monkeypatch, over, filled):
    """대체 승인 출처가 아닌 LIVE 주문의 취소 대조는 이전 판정(REJECTED → 확인 필요) 그대로다."""
    h = Harness(tmp_path, monkeypatch)
    pid = h.add(ticker="T", qty=5, broker_qty=5)
    h.broker.holding["T"].update(qty=5, sellable=5)
    h.broker.price = Decimal("44")
    h.tick()
    h.clock.advance(300)
    h.tick()
    n = h.broker.sells[0]["number"]
    assert h.orders()[0]["state"] == "CANCEL_PENDING"
    h.clock.advance(300)
    h.tick()
    assert not any("cancel_stuck" in k for k in h.alert_keys())
    h.broker.rows[n] = StopEvidence.normalize({**RAW, "stk_cd": "T", "ord_no": n.zfill(9), **over}, "20261123")
    h.broker.holding["T"].update(qty=5 - filled, sellable=5 - filled)
    h.tick()
    assert h.orders()[0]["state"] == "REJECTED" and h.event(pid)["state"] == "NEEDS_REVIEW"


def test_holding_shortage_stops_even_between_balance_syncs(h):
    n = cancel_requested(h, filled=2)
    h.set(balance_sync_sec=3600)
    h.store.runtime_set("last_balance_at:LIVE", h.clock(), h.clock())
    h.broker.fill(n, 2, state="CANCELLED")
    h.broker.holding["CINF"].update(qty=2, sellable=2)
    h.tick()
    assert h.event(h.live["CINF"])["state"] == "NEEDS_REVIEW" and len(h.broker.sells) == 1


# ── 상태 저장과 알림·관리 해제 경합 ─────────────────────────
@pytest.mark.parametrize("which", ["event", "position"])
def test_review_and_alert_commit_together(h, monkeypatch, which):
    start(h)
    pos, ev = h.pos(h.live["CINF"]), h.event(h.live["CINF"])

    def crash(*a, **kw):
        raise KeyboardInterrupt
    monkeypatch.setattr(h.store, "_enqueue_alert_db", crash)
    monkeypatch.setattr(h.store, "enqueue_alert", crash)
    with pytest.raises(KeyboardInterrupt):
        h.engine._review_event(ev, "x") if which == "event" else h.engine._review_position(pos, "x")
    assert h.event(pos["id"])["state"] == "OPEN" and h.pos(pos["id"])["state"] == "EXITING"


def test_disable_loses_to_claimed_replacement(h, monkeypatch):
    """해제의 사전 검사 뒤에 재주문이 선점되면 해제를 거부한다 (해제 성공 후 실매도 금지)."""
    n = cancel_requested(h, filled=1)
    h.broker.fill(n, 1, state="CANCELLED")
    good = dict(h.broker.holding["CINF"])
    h.broker.holding["CINF"].update(sellable=0)
    h.tick()                                          # 취소 확정, 매도가능수량 반영 대기
    assert h.orders()[0]["state"] == "CANCELLED" and len(h.broker.sells) == 1
    h.broker.holding["CINF"] = good
    original = service.record_watch_end
    fired = []

    def engine_wins(*a, **kw):
        if not fired:
            fired.append(1)
            h.tick()
        return original(*a, **kw)
    monkeypatch.setattr(service, "record_watch_end", engine_wins)
    with pytest.raises(service.Refused, match="해제하지 못했습니다"):
        service.disable(h.store, h.live["CINF"], now=h.clock())
    assert len(h.broker.sells) == 2 and h.pos(h.live["CINF"])["state"] == "EXITING"
    assert h.event(h.live["CINF"])["state"] == "OPEN"


def test_disable_before_claim_stops_replacement(h):
    n = cancel_requested(h, filled=1)
    h.broker.fill(n, 1, state="CANCELLED")
    original = h.store.claim_sell

    def intercept(*a, **kw):
        service.disable(h.store, h.live["CINF"], now=h.clock())
        return original(*a, **kw)
    h.store.claim_sell = intercept
    h.tick(2)
    assert len(h.broker.sells) == 1 and h.pos(h.live["CINF"])["state"] == "DISABLED"
    assert h.event(h.live["CINF"])["state"] == "DONE"


# ── 결과 불명·거부·재시작 ───────────────────────────────────
@pytest.mark.parametrize("exc", [OrderUnknown("lost"), TimeoutError()])
def test_unknown_cancel_never_resends(h, exc):
    n = start(h)
    h.broker.cancel_exc = exc
    calls = []
    original = h.broker.cancel
    h.broker.cancel = lambda *a: calls.append(a) or original(*a)
    h.clock.advance(300)
    h.tick()
    assert h.orders()[0]["state"] == "CANCEL_UNKNOWN"
    h.broker.cancel_exc = None
    h.clock.advance(900)
    h.engine = h.new_engine("restart")
    h.tick(3)
    h.broker.fill(n, 1, state="CANCELLED")            # 나중에 취소가 확인돼도 자동 재주문하지 않는다
    h.tick(3)
    assert len(calls) == 1 and len(h.broker.sells) == 1
    assert h.orders()[0]["state"] == "CANCELLED" and h.orders()[0]["filled_qty"] == 1
    assert h.event(h.live["CINF"])["state"] == "NEEDS_REVIEW"


def test_rejected_cancel_no_retry(h):
    start(h)
    h.broker.cancel_exc = OrderRejected("no")
    h.clock.advance(300)
    h.tick()
    h.broker.cancel_exc = None
    h.clock.advance(900)
    h.tick(3)
    assert not h.broker.cancels and len(h.broker.sells) == 1
    assert h.event(h.live["CINF"])["state"] == "NEEDS_REVIEW"


def test_unknown_replacement_is_not_resent(h):
    n = cancel_requested(h, filled=2)
    h.broker.fill(n, 2, state="CANCELLED")
    h.broker.sell_exc = OrderUnknown("lost")
    h.tick()
    h.broker.sell_exc = None
    h.clock.advance(900)
    h.engine = h.new_engine("restart")
    h.tick(3)
    assert [o["state"] for o in h.orders()] == ["CANCELLED", "UNKNOWN"] and len(h.broker.sells) == 1


def test_missing_cancel_number_blocks_replace(h):
    n = start(h)
    h.broker.cancel = lambda *a: h.broker.cancels.append(a[2]) or {}
    h.clock.advance(300)
    h.tick()
    h.broker.fill(n, 0, state="CANCELLED")
    h.tick(3)
    assert h.broker.cancels == [n] and len(h.broker.sells) == 1


@pytest.mark.parametrize("state,expected", [("CANCEL_SENDING", "CANCEL_UNKNOWN"), ("CANCEL_PENDING", "CANCEL_PENDING")])
def test_restart_during_cancel(h, state, expected):
    n = cancel_requested(h, filled=1)
    if state == "CANCEL_SENDING":
        h.store.transition(h.orders()[0]["id"], h.clock(), frm="CANCEL_PENDING", to=state, cancel_order_number=None)
    h.engine = h.new_engine("restart")
    h.clock.advance(100)
    h.tick()
    assert h.orders()[0]["state"] == expected and h.broker.cancels == [n]
    h.broker.fill(n, 1, state="CANCELLED")
    h.tick(2)
    assert [s["qty"] for s in h.broker.sells] == ([5, 4] if state == "CANCEL_PENDING" else [5])


def test_external_cancel_is_not_replaced(h):
    n = start(h)
    h.broker.fill(n, 1, state="CANCELLED")
    h.tick(3)
    assert len(h.broker.sells) == 1 and h.event(h.live["CINF"])["state"] == "NEEDS_REVIEW"


# ── 잔고·외부 주문·설정 변화 ────────────────────────────────
@pytest.mark.parametrize("change", ["sold_outside", "bought_outside", "sellable_lag"])
def test_balance_must_explain_fills_before_replace(h, change):
    n = cancel_requested(h, filled=2)
    h.broker.fill(n, 2, state="CANCELLED")
    good = dict(h.broker.holding["CINF"])
    h.broker.holding["CINF"].update({"sold_outside": dict(qty=2, sellable=2), "bought_outside": dict(qty=8, sellable=8),
                                     "sellable_lag": dict(qty=3, sellable=0)}[change])
    h.tick(2)
    assert len(h.broker.sells) == 1
    if change == "sellable_lag":                      # 매도가능 갱신이 늦으면 기다렸다가 잔여만 보낸다
        assert any("replace_waiting" in k for k in h.alert_keys())
        h.broker.holding["CINF"] = good
        h.tick()
        assert [s["qty"] for s in h.broker.sells] == [5, 3]


@pytest.mark.parametrize("held", [3, 8])                   # 체결 0 인데 잔고가 줄었거나, 외부 매수로 늘었거나
def test_unexplained_balance_blocks_cancel(h, held):
    start(h)
    h.broker.holding["CINF"].update(qty=held, sellable=max(0, held - 5))
    h.clock.advance(300)
    h.tick(2)
    assert not h.broker.cancels and any(":cancel_held:" in k for k in h.alert_keys())


OFF = [dict(replace_alternative=""), dict(replace_alternative="CINF_EVRG_20261218"), dict(replace_enabled=False),
       dict(sell_alternative=""), dict(replace_after_sec=299), dict(max_replaces_per_session=4),
       dict(max_replaces_per_event=7), dict(verified_contracts=frozenset({*S.LIVE_REQUIRED, "POST_CLOSE_EXPIRY"})),
       dict(verified_contracts=frozenset(S.CONTRACTS)), dict(mode="OFF")]


@pytest.mark.parametrize("over", OFF)
def test_scope_required_for_cancel(h, over):
    start(h)
    h.set(**over)
    h.clock.advance(301)
    h.tick(2)
    assert not h.broker.cancels and len(h.broker.sells) == 1


@pytest.mark.parametrize("over", OFF)
def test_scope_revoked_after_cancel_never_replaces(h, over):
    n = cancel_requested(h, filled=1)
    h.set(**over)
    h.broker.fill(n, 1, state="CANCELLED")
    h.tick(3)
    assert len(h.broker.sells) == 1


@pytest.mark.parametrize("point", ["claim_cancel", "claim_sell"])
@pytest.mark.parametrize("change", ["scope", "kill", "stop", "ref", "source", "filled"])
def test_change_inside_claim_window(h, point, change):
    n = start(h) if point == "claim_cancel" else cancel_requested(h, filled=1)
    pid, original = h.live["CINF"], getattr(h.store, point)

    def intercept(*a, **kw):
        now = h.clock()
        if change == "scope":
            h.set(replace_alternative="")
        elif change == "kill":
            h.store.set_kill_switch(now, True, actor="t", reason="test")
        elif change == "stop":
            h.store.update_position(pid, now, stop_price="158.00")
        elif change == "ref":
            h.store.update_position(pid, now, source_ref=f"{alt.PREFIX}{h.ids['EVRG']}")
        elif change == "source":
            h.store.update_position(h.ids["CINF"], now, stop_price="158.00")
        else:
            h.store.update_position(pid, now, total_filled_qty=2, remaining_managed_qty=3)
        return original(*a, **kw)

    setattr(h.store, point, intercept)
    if point == "claim_cancel":
        h.clock.advance(300)
    else:
        h.broker.fill(n, 1, state="CANCELLED")
    h.tick()
    assert len(h.broker.sells) == 1 and len(h.broker.cancels) == (point == "claim_sell")


@pytest.mark.parametrize("change", ["qty", "proof", "ledger", "sum", "other_day", "kind"])
def test_history_must_prove_remainder(h, change):
    n = cancel_requested(h, filled=1)
    original = h.store.claim_sell

    def intercept(*a, **kw):
        with h.store.tx() as db:
            if change == "qty":
                kw["qty"] = 3
            elif change == "proof":
                db.execute("UPDATE auto_stop_orders SET details=json_remove(details,'$.cancel_proof')")
            elif change == "ledger":
                db.execute("UPDATE auto_stop_orders SET filled_qty=0")
            elif change == "sum":                     # 증거와 주문은 서로 맞지만 관리 체결과 다르다
                db.execute("UPDATE auto_stop_orders SET filled_qty=0, details=json_set(details,'$.cancel_proof',"
                           "json('[{\"quantity\":5,\"filled\":0,\"cancelled\":5}]'))")
            elif change == "other_day":
                db.execute("UPDATE auto_stop_orders SET order_date='2026-11-20'")
            else:
                db.execute("UPDATE auto_stop_orders SET kind='CARRY_OVER'")
        return original(*a, **kw)

    h.store.claim_sell = intercept
    h.broker.fill(n, 1, state="CANCELLED")
    h.tick()
    assert len(h.broker.sells) == 1 and len(h.orders()) == 1


def test_kill_switch_holds_cancel_and_replace(h):
    n = start(h)
    h.store.set_kill_switch(h.clock(), True, actor="t", reason="test")
    h.clock.advance(300)
    h.tick(2)
    assert not h.broker.cancels
    h.store.set_kill_switch(h.clock(), False, actor="t", reason="test")
    h.tick()
    assert h.broker.cancels == [n]
    h.store.set_kill_switch(h.clock(), True, actor="t", reason="test")
    h.broker.fill(n, 1, state="CANCELLED")
    h.tick(2)
    assert h.orders()[0]["state"] == "CANCELLED" and len(h.broker.sells) == 1      # 대조는 계속, 전송은 없음


def test_external_order_blocks_replace(h):
    n = cancel_requested(h, filled=1)
    h.broker.fill(n, 1, state="CANCELLED")
    h.broker.external = [dict(ticker="CINF", side="SELL", order_number="777", state="OPEN", quantity=1,
                              filled_quantity=0, remaining_quantity=1)]
    h.tick(2)
    assert len(h.broker.sells) == 1 and h.event(h.live["CINF"])["state"] == "NEEDS_REVIEW"


# ── 이월·미승인 종목·동시성 ─────────────────────────────────
@pytest.mark.parametrize("cancelled", [False, True])
def test_no_resend_next_session(h, cancelled):
    n = cancel_requested(h, filled=1)
    h.clock.set(ts(2026, 11, 23, 15, 59))
    if cancelled:
        h.broker.fill(n, 1, state="CANCELLED")
        h.tick(2)                                     # cutoff 이후: 재주문하지 않고 긴급 알림 한 번
        assert len([k for k in h.alert_keys() if ":replace_cutoff:" in k]) == 1
    h.clock.set(ts(2026, 11, 24, 10, 0))
    if not cancelled:
        h.broker.fill(n, 1, state="CANCELLED")
    h.tick(3)
    assert len(h.broker.sells) == 1 and h.event(h.live["CINF"])["state"] == "NEEDS_REVIEW"


def test_unapproved_positions_never_sell_or_cancel(h):
    h.add(ticker="T", qty=1)
    h.add(ticker="CINF", qty=1, stop="157.61", broker_qty=5)
    h.broker.price, h.broker.prices["CINF"] = Decimal("44"), Decimal("157")
    h.tick()
    h.clock.advance(400)
    h.tick(2)
    assert not h.orders() and not h.broker.sells and not h.broker.cancels


def test_one_claim_wins(h):
    n = cancel_requested(h, filled=1)
    h.broker.fill(n, 1, state="CANCELLED")
    original, results = h.store.claim_sell, []

    def twice(*a, **kw):
        def attempt(_):
            try:
                return original(*a, **kw)
            except Exception as exc:
                return exc
        with ThreadPoolExecutor(2) as pool:
            results.extend(pool.map(attempt, range(2)))
        won = [r for r in results if isinstance(r, dict)]
        assert len(won) == 1
        return won[0]

    h.store.claim_sell = twice
    h.tick()
    assert len(h.orders()) == 2 and [s["qty"] for s in h.broker.sells] == [5, 4]


def test_both_positions_are_independent(h):
    a, b = start(h), start(h, "EVRG")
    h.broker.fill(b, 10)
    h.clock.advance(300)
    h.tick()
    assert sorted(h.broker.cancels) == sorted([a, b])
    h.broker.fill(b, 11, state="CANCELLED")
    h.tick(2)
    assert [(s["ticker"], s["qty"]) for s in h.broker.sells] == [("CINF", 5), ("EVRG", 48), ("EVRG", 37)]
    assert not oversold(h)


def test_replace_scope_needs_both_values(h):
    for over in (dict(sell_alternative=""), dict(replace_alternative=""), dict(replace_enabled=False)):
        assert replace(h.st, **over).alternative_replace_block_reason()
    assert h.st.alternative_replace_block_reason() is None


def test_env_and_health(h, monkeypatch):
    monkeypatch.setenv("AUTO_STOP_US_VERIFIED_CONTRACTS", ",".join(S.LIVE_REQUIRED))
    monkeypatch.setenv("AUTO_STOP_US_SELL_ALTERNATIVE", alt.SCOPE)
    assert S.Settings.from_env().live_qty_cap("CINF") == 0        # REPLACE_ENABLED 만 켜면 최초 매도까지 차단
    assert S.live_order_block_reason(S.Settings.from_env())
    monkeypatch.setenv("AUTO_STOP_US_REPLACE_ALTERNATIVE", alt.REPLACE_SCOPE)
    st = S.Settings.from_env()
    assert S.live_order_block_reason(st) is None and S.live_cancel_block_reason(st) is None
    out = service.health(h.store, settings=st, now=h.clock())
    assert out["replace_alternative"] and out["alternative_replace_block_reason"] is None
    assert not out["direct_cancel_verified"]
