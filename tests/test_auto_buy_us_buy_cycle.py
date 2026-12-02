"""매수 상태 머신 (작업 7, 단순화 설계 7장·8.1·8.2·8.3, C5·C6·C11).

개장 30분 안에 시작, 개장 60분(10:30 ET)까지 5분 간격 재주문 최대 3회, 7%·손절가·위험 종료, 취소 미확정 보류.
기존 엔진 테스트의 Env(S=100, K=92, L0=101.00)를 쓴다. 가짜 시계·가짜 시장·임시 저널, 실주문·운영 DB 없음.
executor 체결 보고는 주문 누적 수량이다(대본도 누적으로 쓴다).
"""
import dataclasses
from datetime import date
from decimal import ROUND_FLOOR, Decimal

import pytest

from tests.auto_buy_us_fakes import FakeMarket, ScriptedExecutor, make_engine
from tests.test_auto_buy_us_engine import FRI, TUE, WED, Env, at
from trading.auto_buy_us.executor import CancelResult, Observation
from trading.auto_buy_us.limiter import CallBudget
from trading.auto_buy_us.worker import WorkerLock

D = Decimal


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    yield e
    e.lock.close()
    e.session.close()
    e.eng.dispose()


# ── 보조 ────────────────────────────────────────────────────────────
def buys(env, strategy="B00", ticker="AAA"):
    return env.orders(strategy=strategy, ticker=ticker, side="BUY")


def decision(env, strategy="B00", ticker="AAA"):
    return env.q("SELECT * FROM abu_decisions WHERE strategy=? AND ticker=? AND verdict='PLANNED'",
                 strategy, ticker)[0]


def uc(price) -> Decimal:
    from trading.auto_buy_us import ledger
    from trading.auto_buy_us.sizing import unit_cost
    return ledger._per_unit(unit_cost, D(str(price)))


def cents(x: Decimal) -> Decimal:
    from trading.auto_buy_us import ledger
    return ledger._cents(x)


def risk_cap(dec, limit, filled_qty=0, filled_risk=D(0)) -> int:
    """8.2-5: min(목표 − 누적 체결, floor((계획 위험 − 체결분 위험)/(L − K)))."""
    L, K = D(limit), D(dec["stop_price"])
    cap = int(((D(str(dec["planned_risk"])) - filled_risk) / (L - K)).to_integral_value(ROUND_FLOOR))
    return min(dec["qty"] - filled_qty, cap)


def run_sec(env, day, start, end, step_sec=30):
    """start~end((hh,mm,ss)) 를 step_sec 초 간격으로 tick."""
    t, last = at(day, *start), at(day, *end)
    while t <= last:
        env.tick(t)
        t += step_sec


def quote_calls(env, ticker="AAA"):
    return [c for c in env.market.calls if c[1] == "quote" and c[2] == ticker]


def cash_available(env, strategy="B00", **kw):
    from trading.auto_buy_us import ledger
    with env.store.read() as db:
        return ledger.cash_available(db, strategy, **kw)


def sleeve_cash(env, strategy="B00") -> Decimal:
    return D(env.q("SELECT cash FROM abu_sleeves WHERE strategy=?", strategy)[0]["cash"])


# ── 시작 (8.1) ──────────────────────────────────────────────────────
def test_first_order_at_scanner_plus_1pct(env):
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 103)
    env.tick(at(TUE, 9, 31))
    orders = env.orders(side="BUY")
    assert len(orders) == 3
    assert {(o["kind"], o["state"], o["limit_price"]) for o in orders} == {("ENTRY", "WORKING", "101.00")}
    assert D(decision(env)["decision_price"]) == 100 and D(decision(env)["stop_price"]) == 92


def test_chase_at_start_skips_permanently(env):
    env.plan_monday(("AAA",))
    env.market.set_preopen("AAA", 100)                  # 장전 통과 (rev4 H2), 정규장 첫 시세에서 7%
    env.market.set_price("AAA", 107)                    # = S×1.07: 7% 도달
    env.tick(at(TUE, 9, 31))
    orders = env.orders(side="BUY")
    assert {(o["state"], o["end_reason"]) for o in orders} == {("SKIPPED_OPEN", "CHASE_7PCT")}
    env.market.set_price("AAA", 100)                    # 내려와도 다시 열리지 않는다
    env.tick(at(TUE, 9, 40))
    env.tick(at(TUE, 9, 50))
    assert env.orders(side="BUY") == orders


def test_chase_cap_boundary_allows_start_just_below(env):
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", "106.99")               # < S×1.07 이면 시작한다 (R 밴드 안)
    env.tick(at(TUE, 9, 31))
    assert {o["state"] for o in env.orders(side="BUY")} == {"WORKING"}


def test_buy_tickers_quoted_every_tick_until_manage_end(env):
    env.use(ScriptedExecutor(never_fill=True))
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 103)
    run_sec(env, TUE, (9, 31, 0), (9, 33, 0))
    assert len(quote_calls(env)) == 5                   # 30초 tick 마다 (포지션 전용 60초 간격과 다르다)
    env.tick(at(TUE, 10, 30))                           # 10:30: 시세 없이 WINDOW_END 로 끝낸다
    n = len(quote_calls(env))
    env.tick(at(TUE, 10, 31))
    env.tick(at(TUE, 10, 32))
    assert len(quote_calls(env)) == n == 5              # 열린 매수·포지션이 없으면 조회하지 않는다


# ── 재주문 (8.2) ────────────────────────────────────────────────────
def test_reprice_every_5min_max_3_then_hold_until_1030(env):
    env.use(ScriptedExecutor(never_fill=True), reprice=True)
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 103)
    run_sec(env, TUE, (9, 31, 0), (10, 29, 30))
    orders = buys(env)
    assert [o["kind"] for o in orders] == ["ENTRY", "REPLACE", "REPLACE", "REPLACE"]
    assert [o["created_at"] for o in orders] == [at(TUE, 9, 31), at(TUE, 9, 36), at(TUE, 9, 41), at(TUE, 9, 46)]
    assert [(o["state"], o["end_reason"]) for o in orders[:3]] == [("CANCELLED", "REPRICE")] * 3
    assert [o["ended_at"] for o in orders[:3]] == [o["created_at"] for o in orders[1:]]   # 확인 = 재주문 같은 tx
    assert orders[3]["state"] == "WORKING"              # 3회 소진: 마지막 주문을 10:30 까지 유지
    dec = decision(env)
    for o in orders[1:]:
        assert o["limit_price"] == "104.03"             # min(floor(103×1.01), cap7=106.99)
        assert o["qty"] == risk_cap(dec, "104.03")      # 위험 재계산: 계획 위험 / (L − K)
        assert o["qty"] < dec["qty"]
    env.tick(at(TUE, 10, 30))
    orders = buys(env)
    assert len(orders) == 4
    assert (orders[3]["state"], orders[3]["end_reason"]) == ("CANCELLED", "WINDOW_END")
    env.tick(at(TUE, 10, 35))
    assert len(buys(env)) == 4
    assert all(len(buys(env, s)) == 4 for s in ("B00", "B00N", "B01"))


def test_reprice_creates_replace_only_after_cancel_confirmed(env):
    ex = env.use(ScriptedExecutor(never_fill=True), reprice=True)
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 103)
    env.tick(at(TUE, 9, 31))
    entry = buys(env)[0]
    reserved = cash_available(env)
    assert reserved == sleeve_cash(env) - cents(entry["qty"] * uc("101.00"))
    ex.cancel_script[entry["id"]] = [CancelResult("PENDING")]
    for t in (at(TUE, 9, 36), at(TUE, 9, 37), at(TUE, 9, 40)):
        env.tick(t)
        orders = buys(env)
        assert [(o["state"], o["end_reason"]) for o in orders] == [("CANCEL_REQUESTED", "REPRICE")]
        assert cash_available(env) == reserved           # 예약 유지
    assert ex.calls.count(("cancel", entry["id"])) >= 3  # 매 tick 다시 확인한다
    assert len(buys(env, "B00N")) == 2                   # 대본 없는 전략은 바로 확인 → REPLACE
    ex.cancel_script[entry["id"]] = [CancelResult("CANCELLED")]
    env.tick(at(TUE, 9, 41))
    orders = buys(env)
    assert [(o["kind"], o["state"]) for o in orders] == [("ENTRY", "CANCELLED"), ("REPLACE", "WORKING")]
    assert orders[0]["ended_at"] == orders[1]["created_at"] == at(TUE, 9, 41)


def test_chase_after_reprice_ends_cycle_permanently(env):
    env.use(ScriptedExecutor(never_fill=True), reprice=True)
    env.plan_monday(("AAA",))
    marks = [(at(TUE, 9, 50), D(101)), (at(TUE, 9, 43), D(107)), (at(TUE, 9, 41), D(106)),
             (at(TUE, 9, 36), D(104)), (0, D(103))]
    env.market.set_price("AAA", lambda t: next(p for since, p in marks if t >= since))
    for hh, mm in ((9, 31), (9, 36), (9, 41), (9, 43), (9, 50), (9, 56)):
        env.tick(at(TUE, hh, mm))
    orders = buys(env)
    assert [(o["kind"], o["limit_price"], o["state"], o["end_reason"]) for o in orders] == [
        ("ENTRY", "101.00", "CANCELLED", "REPRICE"),
        ("REPLACE", "105.04", "CANCELLED", "REPRICE"),
        ("REPLACE", "106.99", "CANCELLED", "CHASE_7PCT"),   # 106.99 = cap7 (7% 미만 최대 센트)
    ]


def test_chase_at_confirm_recheck_ends_cycle(env):
    ex = env.use(ScriptedExecutor(never_fill=True), reprice=True)
    env.plan_monday(("AAA",))
    price = {"v": D(103)}
    env.market.set_price("AAA", lambda t: price["v"])
    env.tick(at(TUE, 9, 31))
    entry = buys(env)[0]
    ex.cancel_script[entry["id"]] = [CancelResult("PENDING"), CancelResult("CANCELLED")]
    env.tick(at(TUE, 9, 36))                            # REPRICE 요청 (검사 통과), 확인 대기
    price["v"] = D(107)
    env.tick(at(TUE, 9, 37))                            # 확인 직전 재검사에서 7% → 재주문 없이 종료
    assert [(o["state"], o["end_reason"]) for o in buys(env)] == [("CANCELLED", "CHASE_7PCT")]
    price["v"] = D(101)
    env.tick(at(TUE, 9, 45))
    assert len(buys(env)) == 1


def test_cancel_confirmed_without_quote_waits(env):
    ex = env.use(ScriptedExecutor(never_fill=True), reprice=True)
    env.plan_monday(("AAA",))
    price = {"v": D(103)}
    env.market.set_price("AAA", lambda t: price["v"])
    env.tick(at(TUE, 9, 31))
    entry = buys(env)[0]
    ex.cancel_script[entry["id"]] = [CancelResult("PENDING"), CancelResult("CANCELLED")]
    env.tick(at(TUE, 9, 36))
    assert buys(env)[0]["state"] == "CANCEL_REQUESTED"
    price["v"] = None                                   # 확인 tick 에 유효 시세 없음
    env.tick(at(TUE, 9, 37))
    assert [(o["state"], o["end_reason"]) for o in buys(env)] == [("CANCEL_REQUESTED", "REPRICE")]
    price["v"] = D(103)
    env.tick(at(TUE, 9, 38))
    orders = buys(env)
    assert [(o["kind"], o["state"]) for o in orders] == [("ENTRY", "CANCELLED"), ("REPLACE", "WORKING")]
    last_quote = env.q("SELECT id FROM abu_quotes WHERE ticker='AAA' AND valid=1 ORDER BY id DESC LIMIT 1")[0]
    assert orders[1]["created_quote_id"] == last_quote["id"]   # 같은 tick 의 유효 시세로 다시 검사해 만든다


# ── 재주문 0회 기본값 (rev4) ────────────────────────────────────────
def _reprice_events(env):
    return env.q("SELECT id FROM abu_orders WHERE end_reason='REPRICE' OR kind='REPLACE'")


def test_default_no_reprice(env):
    """기본 설정(max_replaces_per_session=0): 5분이 지나도 REPRICE 0건, 10:30 에 WINDOW_END 로 종료된다."""
    assert env.settings.max_replaces_per_session == 0
    env.use(ScriptedExecutor(never_fill=True))
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 103)
    run_sec(env, TUE, (9, 31, 0), (10, 29, 30))
    orders = buys(env)
    assert [(o["kind"], o["state"]) for o in orders] == [("ENTRY", "WORKING")]
    assert _reprice_events(env) == []
    env.tick(at(TUE, 10, 30))
    orders = buys(env)
    assert [(o["kind"], o["state"], o["end_reason"]) for o in orders] == [("ENTRY", "CANCELLED", "WINDOW_END")]
    assert all(len(buys(env, s)) == 1 for s in ("B00", "B00N", "B01"))   # 사이클당 BUY 주문 1건


def test_leftover_reprice_confirms_without_replace(env):
    """기존 저널에 남은 CANCEL_REQUESTED(REPRICE): 새 프로세스(max=0)는 시세 없이도 REPLACE_LIMIT 으로 확정한다."""
    ex = ScriptedExecutor(never_fill=True)
    eng3 = env.new_engine("old", settings=dataclasses.replace(env.settings, max_replaces_per_session=3), executor=ex)
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 103)
    env.tick(at(TUE, 9, 31), eng3)
    entry = buys(env)[0]
    ex.cancel_script[entry["id"]] = [CancelResult("PENDING")]
    env.tick(at(TUE, 9, 36), eng3)
    assert [(o["state"], o["end_reason"]) for o in buys(env)] == [("CANCEL_REQUESTED", "REPRICE")]
    ex2 = ScriptedExecutor(never_fill=True)
    eng, market = _restart(env, env.settings, ex2)            # 기본 max=0, 새 WorkerLock
    env.market.set_price("AAA", None)
    market.prices = env.market.prices
    env.tick(at(TUE, 9, 37), eng)                              # 시세 무효 tick
    assert [(o["kind"], o["state"], o["end_reason"]) for o in buys(env)] == [("ENTRY", "CANCELLED", "REPLACE_LIMIT")]
    assert [o for o in buys(env) if o["kind"] == "REPLACE"] == []
    assert env.events("LEDGER_ERROR") == []


def test_no_carry_over_next_day(env):
    """미체결 주문은 다음 거래일에 남지 않는다: 10:30 에 닫히고 다음 날 새 주문이 생기지 않는다."""
    env.use(ScriptedExecutor(never_fill=True))
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 103)
    run_sec(env, TUE, (9, 31, 0), (10, 31, 0))
    assert [(o["state"], o["end_reason"]) for o in buys(env)] == [("CANCELLED", "WINDOW_END")]
    for hh, mm in ((9, 31), (9, 45), (10, 15), (10, 30)):
        env.tick(at(WED, hh, mm))
    assert [(o["state"], o["end_reason"]) for o in buys(env)] == [("CANCELLED", "WINDOW_END")]
    assert not any(o["state"] in ("WORKING", "CANCEL_REQUESTED", "UNKNOWN") for o in buys(env))


# ── 불명확 (7.5) ────────────────────────────────────────────────────
def test_unknown_keeps_reservation_no_replace_and_urgent(env):
    ex = env.use(ScriptedExecutor(never_fill=True), reprice=True)
    env.plan_monday(("AAA", "BBB"))
    env.market.set_price("AAA", 103)
    env.market.set_price("BBB", 103)
    env.tick(at(TUE, 9, 31))
    aaa = buys(env)[0]
    ex.cancel_script[aaa["id"]] = [CancelResult("UNKNOWN")]
    env.tick(at(TUE, 9, 36))
    assert [(o["state"], o["end_reason"]) for o in buys(env)] == [("UNKNOWN", "REPRICE")]
    assert env.events("ORDER_UNKNOWN") and env.events("ORDER_UNKNOWN")[0]["level"] == "WARN"
    bbb_open = [o for o in buys(env, ticker="BBB") if o["state"] == "WORKING"][0]
    held = cents(aaa["qty"] * uc("101.00"))
    assert cash_available(env, exclude_order_id=bbb_open["id"]) == sleeve_cash(env) - held   # 다른 계획 기준 감소
    run_sec(env, TUE, (9, 41, 0), (10, 29, 0), step_sec=180)
    assert [o["state"] for o in buys(env)] == ["UNKNOWN"]   # 재주문 없음
    assert env.events("ORDER_UNRESOLVED") == []
    env.tick(at(TUE, 10, 30))
    env.tick(at(TUE, 10, 31))
    env.tick(at(TUE, 10, 32))
    ev = env.events("ORDER_UNRESOLVED")
    assert len(ev) == 1 and ev[0]["level"] == "URGENT"   # 1시간 중복 억제
    assert any(sev == "URGENT" and "ORDER_UNRESOLVED" in text for sev, text in env.notes)
    env.tick(at(TUE, 16, 1))
    assert [o["state"] for o in buys(env)] == ["UNKNOWN"]   # 장 마감 뒤에도 만료하지 않는다
    assert cash_available(env, exclude_order_id=None) <= sleeve_cash(env) - held


def test_unknown_resolved_as_fill_is_recorded(env):
    ex = env.use(ScriptedExecutor(never_fill=True), reprice=True)
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 103)
    env.tick(at(TUE, 9, 31))
    b00, b00n = buys(env)[0], buys(env, "B00N")[0]
    ex.cancel_script[b00["id"]] = [CancelResult("UNKNOWN"), CancelResult("UNKNOWN"),
                                   CancelResult("CANCELLED", 4, D("101.00"))]
    ex.cancel_script[b00n["id"]] = [CancelResult("UNKNOWN"), CancelResult("UNKNOWN", b00n["qty"], D("101.00"))]
    env.tick(at(TUE, 9, 36))
    env.tick(at(TUE, 9, 37))
    env.tick(at(TUE, 9, 38))
    # 부분 체결로 확정: 체결 4 기록, 취소 확정, REPLACE 없음
    assert [(o["state"], o["end_reason"]) for o in buys(env)] == [("CANCELLED", "REPRICE")]
    fills = env.q("SELECT * FROM abu_fills WHERE order_id=?", b00["id"])
    assert [(f["qty"], f["cum_qty"], f["price"]) for f in fills] == [(4, 4, "101.00")]
    pos = env.q("SELECT * FROM abu_positions WHERE strategy='B00' AND ticker='AAA'")
    assert [p["qty"] for p in pos] == [4] and fills[0]["position_id"] == pos[0]["id"]
    assert sleeve_cash(env) == D("30000.00") - cents(4 * uc("101.00"))
    # 전량 체결로 확정: FILLED
    assert [o["state"] for o in buys(env, "B00N")] == ["FILLED"]
    assert env.q("SELECT qty FROM abu_positions WHERE strategy='B00N'")[0]["qty"] == b00n["qty"]


# ── 부분체결 (8.3) ──────────────────────────────────────────────────
def test_partial_fill_reorders_only_remaining_with_risk_recalc(env):
    ex = env.use(ScriptedExecutor(never_fill=True), reprice=True)
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 103)
    env.tick(at(TUE, 9, 31))
    entry = buys(env)[0]
    ex.observe_script[entry["id"]] = [Observation("PARTIAL", D("101.00"), "SCRIPTED:partial", 4)]
    env.tick(at(TUE, 9, 33))
    env.tick(at(TUE, 9, 36))
    orders = buys(env)
    assert [(o["kind"], o["state"]) for o in orders] == [("ENTRY", "CANCELLED"), ("REPLACE", "WORKING")]
    dec = decision(env)
    expect = risk_cap(dec, "104.03", filled_qty=4, filled_risk=4 * (D("101.00") - D(dec["stop_price"])))
    assert orders[1]["qty"] == expect
    assert expect < dec["qty"] - 4                      # 위험 상한이 잔량보다 작다
    assert [f["qty"] for f in env.q("SELECT qty FROM abu_fills")] == [4]


def test_cumulative_fill_report_is_applied_once(env):
    """executor 가 같은 누적 부분체결(4)을 연속 tick 에 보고해도 4주만 한 번 반영한다 (늦은 부분체결 중복 방지)."""
    ex = env.use(ScriptedExecutor(never_fill=True))
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 103)
    env.tick(at(TUE, 9, 31))
    entry = buys(env)[0]
    part = Observation("PARTIAL", D("101.00"), "SCRIPTED:partial", 4)
    ex.observe_script[entry["id"]] = [part, part, part]
    for s in (32, 33, 34):
        env.tick(at(TUE, 9, s))
    fills = env.q("SELECT * FROM abu_fills WHERE order_id=?", entry["id"])
    assert [(f["qty"], f["cum_qty"]) for f in fills] == [(4, 4)]
    lot = env.q("SELECT * FROM abu_positions WHERE strategy='B00'")
    assert [p["qty"] for p in lot] == [4] == [sum(f["qty"] for f in fills)]
    assert sleeve_cash(env) == D("30000.00") - cents(4 * uc("101.00"))
    ex.observe_script[entry["id"]] = [Observation("FILLED", D("101.00"), "SCRIPTED:filled", entry["qty"])]
    env.tick(at(TUE, 9, 35))
    fills = env.q("SELECT * FROM abu_fills WHERE order_id=? ORDER BY cum_qty", entry["id"])
    assert [(f["qty"], f["cum_qty"]) for f in fills] == [(4, 4), (entry["qty"] - 4, entry["qty"])]
    assert buys(env)[0]["state"] == "FILLED"
    assert env.q("SELECT qty FROM abu_positions WHERE strategy='B00'")[0]["qty"] == entry["qty"]
    assert sleeve_cash(env) == (D("30000.00") - cents(4 * uc("101.00"))
                                - cents((entry["qty"] - 4) * uc("101.00")))


def test_fill_report_above_order_qty_is_rejected(env):
    ex = env.use(ScriptedExecutor(never_fill=True))
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 103)
    env.tick(at(TUE, 9, 31))
    entry = buys(env)[0]
    ex.observe_script[entry["id"]] = [Observation("PARTIAL", D("101.00"), "SCRIPTED:over", entry["qty"] + 1)]
    env.tick(at(TUE, 9, 33))
    assert env.q("SELECT * FROM abu_fills") == []        # 주문 수량을 넘는 누적 보고는 원장이 거부한다
    assert buys(env)[0]["state"] == "WORKING"
    ev = env.events("LEDGER_ERROR")
    assert ev and ev[0]["level"] == "URGENT"
    assert sleeve_cash(env) == D("30000.00")


def test_confirm_and_replace_failure_rolls_back_both(env, monkeypatch):
    """취소 확인 + REPLACE 는 한 SAVEPOINT: 중간 실패를 주입하면 CANCELLED 도 REPLACE 도 남지 않는다 (16.1)."""
    from trading.auto_buy_us import ledger
    env.use(ScriptedExecutor(never_fill=True), reprice=True)
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 103)
    env.tick(at(TUE, 9, 31))
    real = ledger._insert_order
    flag = {"on": True}

    def boom(db, now, **c):
        if flag["on"] and c.get("kind") == "REPLACE":
            raise RuntimeError("injected REPLACE insert failure")
        return real(db, now, **c)
    monkeypatch.setattr(ledger, "_insert_order", boom)
    env.tick(at(TUE, 9, 36))
    assert [(o["kind"], o["state"], o["end_reason"]) for o in buys(env)] == [("ENTRY", "WORKING", None)]
    assert env.q("SELECT COUNT(*) n FROM abu_order_events WHERE to_state IN ('CANCEL_REQUESTED','CANCELLED')")[0]["n"] == 0
    assert env.events("LEDGER_ERROR")[0]["level"] == "URGENT"
    flag["on"] = False
    env.tick(at(TUE, 9, 37))
    assert [(o["kind"], o["state"]) for o in buys(env)] == [("ENTRY", "CANCELLED"), ("REPLACE", "WORKING")]


# ── 10:30 과 늦은 응답 (C6) ─────────────────────────────────────────
def test_late_response_after_manage_end_never_replaces(env):
    ex = env.use(ScriptedExecutor(never_fill=True), reprice=True)
    env.plan_monday(("AAA", "BBB"))
    price = {"AAA": D(103), "BBB": D(103)}
    late = {"on": False}

    def spec(ticker):
        def f(received):
            if late["on"]:
                env.clock.set(at(TUE, 10, 29, 55))      # 쓰기 시각은 10:30 전, 시세 수신은 10:30:01
            return price[ticker]
        return f
    env.market.set_price("AAA", spec("AAA"))
    env.market.set_price("BBB", spec("BBB"))
    env.tick(at(TUE, 9, 31))
    for o in env.orders(ticker="AAA", side="BUY"):
        ex.cancel_script[o["id"]] = [CancelResult("PENDING"), CancelResult("CANCELLED")]
    price["BBB"] = None
    env.tick(at(TUE, 10, 29, 20))                       # AAA: REPRICE 요청 → 확인 대기, BBB: 무효 시세
    assert {o["state"] for o in env.orders(ticker="AAA", side="BUY")} == {"CANCEL_REQUESTED"}
    assert {o["state"] for o in env.orders(ticker="BBB", side="BUY")} == {"WORKING"}
    price["BBB"] = D(103)
    late["on"] = True
    env.market.hook = lambda kind, ticker: env.clock.set(at(TUE, 10, 30, 1))
    env.tick(at(TUE, 10, 29, 50))
    orders = env.orders(side="BUY")
    assert len(orders) == 6                             # REPLACE 0
    assert {(o["kind"], o["state"], o["end_reason"]) for o in orders} == {("ENTRY", "CANCELLED", "WINDOW_END")}


def _move_cash_to_other_position(env, strategy, left: Decimal):
    """슬리브 현금을 left 로 줄이고 그 차액만큼의 다른 종목(ZZZ, 거래소 미상 → 조회 안 함) 포지션을 연다."""
    with env.store.tx() as db:
        cash = D(db.execute("SELECT cash FROM abu_sleeves WHERE strategy=?", (strategy,)).fetchone()["cash"])
        price = cash - left
        db.execute("UPDATE abu_sleeves SET cash=? WHERE strategy=?", (str(left), strategy))
        db.execute("INSERT INTO abu_positions(strategy,ticker,exchange,qty,entry_price,initial_stop,state,opened_at,"
                   "opened_day,last_valid_price,last_valid_at) VALUES(?,?,?,?,?,?,'OPEN',?,?,?,?)",
                   (strategy, "ZZZ", None, 1, str(price), str(price - 1), env.clock(), "2026-11-24", str(price),
                    env.clock()))


def test_confirm_recheck_uses_current_cash(env):
    ex = env.use(ScriptedExecutor(never_fill=True), reprice=True)
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 103)
    env.tick(at(TUE, 9, 31))
    b00, b00n = buys(env)[0], buys(env, "B00N")[0]
    for o in (b00, b00n):
        ex.cancel_script[o["id"]] = [CancelResult("PENDING"), CancelResult("PENDING"), CancelResult("CANCELLED")]
    env.tick(at(TUE, 9, 36))                            # 요청 시점 검사: 수량 = 위험 상한
    assert {o["state"] for o in env.orders(side="BUY", ticker="AAA")
            if o["strategy"] in ("B00", "B00N")} == {"CANCEL_REQUESTED"}
    # 요청과 확인 사이에 같은 전략의 다른 종목이 체결되어 현금이 포지션으로 옮겨 갔다 (equity 는 그대로).
    # SHADOW 에서는 예약된 주문이 지정가로 체결되므로 남은 현금이 줄지 않는다: 예약 밖 체결을 원장에 직접 만든다.
    _move_cash_to_other_position(env, "B00", cents(10 * uc("104.03")))
    _move_cash_to_other_position(env, "B00N", D("50.00"))
    env.tick(at(TUE, 9, 37))
    orders = buys(env)
    assert [(o["kind"], o["state"]) for o in orders] == [("ENTRY", "CANCELLED"), ("REPLACE", "WORKING")]
    assert orders[1]["qty"] == 10 < risk_cap(decision(env), "104.03")   # 확인 시점 현금으로 줄인다
    assert [(o["state"], o["end_reason"]) for o in buys(env, "B00N")] == [("CANCELLED", "INSUFFICIENT_CASH")]


def test_replace_grows_again_when_room_is_restored(env):
    """한도 여유로 줄어든 REPLACE 뒤에 여유가 돌아오면 다음 재주문은 직전 잔량보다 큰 수량으로 만든다 (오류 없음)."""
    ex = env.use(ScriptedExecutor(never_fill=True), reprice=True)
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 103)
    env.tick(at(TUE, 9, 31))
    entry = buys(env)[0]
    ex.cancel_script[entry["id"]] = [CancelResult("PENDING"), CancelResult("PENDING"), CancelResult("CANCELLED")]
    env.tick(at(TUE, 9, 36))
    _move_cash_to_other_position(env, "B00", cents(10 * uc("104.03")))
    env.tick(at(TUE, 9, 37))
    assert [o["qty"] for o in buys(env) if o["kind"] == "REPLACE"] == [10]
    with env.store.tx() as db:                       # 다른 활동이 끝나 현금이 돌아왔다
        db.execute("DELETE FROM abu_positions WHERE strategy='B00' AND ticker='ZZZ'")
        db.execute("UPDATE abu_sleeves SET cash='30000.00' WHERE strategy='B00'")
    env.tick(at(TUE, 9, 42, 30))
    orders = buys(env)
    cap = risk_cap(decision(env), "104.03")
    assert [(o["kind"], o["state"], o["qty"]) for o in orders] == [
        ("ENTRY", "CANCELLED", entry["qty"]), ("REPLACE", "CANCELLED", 10), ("REPLACE", "WORKING", cap)]
    assert cap > 10
    assert env.events("LEDGER_ERROR") == []


def test_sector_room_shrinks_replace_qty(env, monkeypatch):
    from trading.auto_buy_us import ledger
    env.use(ScriptedExecutor(never_fill=True), reprice=True)
    env.plan_monday(("AAA", "BBB"))                     # 같은 섹터(Tech)
    env.market.set_price("AAA", 103)
    env.market.set_price("BBB", 103)
    env.tick(at(TUE, 9, 31))
    monkeypatch.setattr(ledger, "SECTOR_CAP_PCT", 10.0)  # 섹터 여유: 10%×30000 − BBB 예약
    env.tick(at(TUE, 9, 36))
    bbb_entry = buys(env, ticker="BBB")[0]
    room = D("0.1") * D("30000") - D(repr(float(cents(bbb_entry["qty"] * uc("101.00")))))
    expect = int((room / uc("104.03")).to_integral_value(ROUND_FLOOR))
    replace = [o for o in buys(env) if o["kind"] == "REPLACE"]
    assert len(replace) == 1 and replace[0]["qty"] == expect == 4
    assert expect < risk_cap(decision(env), "104.03")


# ── 재시작 (10.1-4) ─────────────────────────────────────────────────
def _restart(env, settings, executor):
    env.lock.close()                                    # 이전 프로세스 종료 (OS 가 잠금을 푼다)
    env.lock = WorkerLock(env.path, env.clock)
    budget = CallBudget(settings, env.clock, env.clock.sleep)
    market = FakeMarket(env.clock, budget)
    market.prices, market.exchanges = env.market.prices, env.market.exchanges
    eng = make_engine(env.store, settings, env.clock, market, budget, env.factory, lock=env.lock,
                      notifier=lambda sev, text: env.notes.append((sev, text)) or True, executor=executor)
    return eng, market


def test_restart_with_cancel_requested_resumes_confirmation(env):
    ex = env.use(ScriptedExecutor(never_fill=True), reprice=True)
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 103)
    env.tick(at(TUE, 9, 31))
    entry = buys(env)[0]
    ex.cancel_script[entry["id"]] = [CancelResult("PENDING")]
    env.tick(at(TUE, 9, 36))
    assert buys(env)[0]["state"] == "CANCEL_REQUESTED"
    ex2 = ScriptedExecutor(never_fill=True)             # 새 프로세스: SHADOW 취소는 바로 확인된다
    eng, market = _restart(env, dataclasses.replace(env.settings, startup_cooldown_sec=60), ex2)
    env.tick(at(TUE, 9, 37), eng)
    assert ex2.calls and ex2.calls[0] == ("cancel", entry["id"])   # 첫 tick 에 확인부터 (HTTP 없이)
    assert market.calls == []                           # 재시작 쿨다운: 조회 0
    assert [o["state"] for o in buys(env)] == ["CANCEL_REQUESTED"]   # REPRICE 는 같은 tick 유효 시세가 있어야 한다
    env.tick(at(TUE, 9, 38, 1), eng)
    assert [(o["kind"], o["state"]) for o in buys(env)] == [("ENTRY", "CANCELLED"), ("REPLACE", "WORKING")]


def test_restart_after_manage_end_confirms_cancel_without_http(env):
    ex = env.use(ScriptedExecutor(never_fill=True))
    env.plan_monday(("AAA",))
    env.market.set_price("AAA", 103)
    env.tick(at(TUE, 9, 31))
    entry = buys(env)[0]
    ex.cancel_script[entry["id"]] = [CancelResult("PENDING")]
    env.tick(at(TUE, 9, 36))
    eng, market = _restart(env, dataclasses.replace(env.settings, startup_cooldown_sec=60),
                           ScriptedExecutor(never_fill=True))
    env.tick(at(TUE, 10, 40), eng)
    assert market.calls == []
    assert [(o["state"], o["end_reason"]) for o in buys(env)] == [("CANCELLED", "WINDOW_END")]
    assert env.events("ORDER_UNRESOLVED") == []


# ── 조기폐장·DST: 개장 시각 기준 +30/+60분 ──────────────────────────
@pytest.mark.parametrize("plan_day,trade_day", [
    (WED, FRI),                                         # 2026-11-27 조기폐장(13:00)
    (date(2026, 10, 30), date(2026, 11, 2)),            # DST 종료 다음 거래일 (EST)
    (date(2026, 3, 6), date(2026, 3, 9)),               # DST 시작 다음 거래일 (EDT)
])
def test_manage_window_on_early_close_and_dst_days(env, plan_day, trade_day):
    env.use(ScriptedExecutor(never_fill=True), reprice=True)
    env.scan(plan_day, ["AAA", "BBB", "CCC"], signal_date=plan_day.isoformat())
    for t in ("AAA", "BBB", "CCC"):
        env.market.exchanges[t] = "NAS"
    env.tick(at(plan_day, 17))
    assert {o["session_day"] for o in env.orders()} == {trade_day.isoformat()}
    env.market.set_price("AAA", 103)
    env.market.set_price("CCC", lambda t: D(103) if t >= at(trade_day, 9, 59, 50) else None)
    env.market.set_price("BBB", lambda t: D(103) if t >= at(trade_day, 10) else None)
    for t in ("BBB", "CCC"):
        env.market.set_preopen(t, 103)                  # 장전 통과 (rev4 H2). 정규장 시세 공백만 시험한다
    env.tick(at(trade_day, 9, 31))
    env.tick(at(trade_day, 9, 59, 50))                  # 개장 + 29분 50초: 아직 시작 가능
    assert {o["state"] for o in buys(env, ticker="CCC")} == {"WORKING"}
    env.tick(at(trade_day, 10, 0))                      # 개장 + 30분: 시작 창 끝
    assert {(o["state"], o["end_reason"]) for o in buys(env, ticker="BBB")} == {("NOT_STARTED", "NO_VALID_QUOTE_30M")}
    t_late = at(trade_day, 10, 29, 30)
    env.tick(t_late)                                    # 개장 + 59분 30초: 재주문 가능
    late = [o for o in env.orders(side="BUY") if t_late <= o["created_at"] < t_late + 1]   # 1ms 간격 대기 포함
    assert {o["kind"] for o in late} == {"REPLACE"} and {o["ticker"] for o in late} == {"AAA", "CCC"}
    env.tick(at(trade_day, 10, 30))                     # 개장 + 60분: 남은 주문 WINDOW_END
    open_ = [o for o in env.orders(side="BUY") if o["state"] in ("WORKING", "CANCEL_REQUESTED", "UNKNOWN")]
    assert open_ == []
    assert {(o["state"], o["end_reason"]) for o in env.orders(side="BUY")
            if t_late <= o["created_at"] < t_late + 1} == {("CANCELLED", "WINDOW_END")}
