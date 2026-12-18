"""2026-12-18 대체 승인. 가짜 시계·브로커·임시 저널 전용, 실제 지문과 계좌 사용 금지."""
from decimal import Decimal
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from tests.auto_stop_fakes import Harness, ts
from trading.auto_stop import alternative as alt, service, settings as S
from trading.auto_stop.sell_verify import order_switch_block_reason
from trading.kiwoom_orders import OrderUnknown, OrderRejected


@pytest.fixture
def h(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, sell_alternative=alt.SCOPE, replace_enabled=False,
                verified_contracts=frozenset(S.LIVE_REQUIRED))
    h.ids = {}
    for ticker, qty, price, stop in (("CINF", 5, "165", "157.61"), ("EVRG", 48, "80", "76.47")):
        h.broker.holding[ticker] = dict(qty=qty, sellable=qty, avg_cost=Decimal(price))
        h.broker.prices[ticker] = Decimal(price)
        sid = h.add(mode="SHADOW", ticker=ticker, qty=qty, broker_qty=qty, stop=stop, avg_cost=price)
        h.ids[ticker] = sid
        row = h.pos(sid)
        assert not alt.approved_shadow(row)
        cap, expected, _ = alt.APPROVED[ticker]
        monkeypatch.setitem(alt.APPROVED, ticker, (cap, expected, alt.fingerprint(row)))
    return h


def promote(h, ticker="CINF", pid=None):
    return service.promote(h.store, h.broker, pid or h.ids[ticker], confirmation_ticker=ticker,
                           settings=h.st, now=h.clock())


def trigger(h):
    h.broker.prices.update(CINF=Decimal("157.60"), EVRG=Decimal("76.46"))
    h.tick()


def test_separate_default_off_no_g9_or_direct_flag(h, monkeypatch):
    monkeypatch.setenv("AUTO_STOP_US_VERIFIED_CONTRACTS", ",".join(S.LIVE_REQUIRED))
    monkeypatch.setenv("AUTO_STOP_US_REPLACE_ENABLED", "false")
    assert not S.Settings.from_env().sell_alternative
    assert S.Settings.from_env().live_qty_cap() == 1
    monkeypatch.setenv("AUTO_STOP_US_SELL_ALTERNATIVE", alt.SCOPE)
    st = S.Settings.from_env()
    assert st.live_qty_cap("CINF") == 5 and st.live_qty_cap("EVRG") == 48
    assert st.live_qty_cap("T") == 0 and st.max_consecutive_errors == 5
    assert order_switch_block_reason() and S.live_cancel_block_reason(st)
    health = service.health(h.store, settings=st, now=h.clock())
    assert health["sell_alternative"] and not health["direct_sell_verified"]
    assert "UST20001_SELL" not in health["verified_contracts"]


@pytest.mark.parametrize("override", [
    dict(sell_alternative="true"), dict(sell_alternative=""), dict(replace_enabled=True),
    dict(max_consecutive_errors=1), dict(quote_max_age_sec=121), dict(max_order_qty=4),
    dict(verified_contracts=frozenset()), dict(verified_contracts={*S.LIVE_REQUIRED, "POST_CLOSE_EXPIRY"}),
    dict(verified_contracts={*S.LIVE_REQUIRED, "UST20001_SELL"}),
])
def test_wrong_scope_and_existing_gates(h, override):
    h.set(**override)
    with pytest.raises(service.Refused):
        promote(h)
    assert h.pos(h.ids["CINF"])["state"] == "ACTIVE"
    assert not h.store.positions(mode="LIVE")


def test_no_direct_registration_or_other_shadow(h):
    with pytest.raises(service.Refused, match="대체 검증"):
        service.register(h.store, h.broker, scan=dict(ticker="CINF", market="US", strict_filter_passed=True,
                         stop_loss="157.61", signal_date="2026-11-23"), holding_id="kiwoom:account1:US:CINF",
                         managed_qty=1, mode="LIVE", confirmation_ticker="CINF", settings=h.st, now=h.clock())
    with pytest.raises(service.Refused, match="대체 검증"):
        promote(h, "T", h.add(mode="SHADOW", qty=1))
    h.store.update_position(h.ids["CINF"], h.clock(), state="DISABLED")
    replacement = h.add(mode="SHADOW", ticker="CINF", qty=5, broker_qty=5, stop="157.61")
    with pytest.raises(service.Refused, match="대체 검증"):
        promote(h, pid=replacement)


@pytest.mark.parametrize("change", [dict(stop_price="157.62"), dict(initial_managed_qty=6, remaining_managed_qty=6),
                                     dict(remaining_managed_qty=4), dict(exchange="NY"), dict(auto_paused=1),
                                     dict(scan_result_id=77), dict(created_at=1)])
def test_shadow_changed_during_broker_read(h, change):
    holdings = h.broker.holdings

    def change_during_read():
        h.store.update_position(h.ids["CINF"], h.clock(), **change)
        return holdings()

    h.broker.holdings = change_during_read
    with pytest.raises(service.Refused):
        promote(h)
    assert not h.store.positions(mode="LIVE")
    assert h.pos(h.ids["CINF"])["state"] == "ACTIVE"


def test_concurrent_promotion(h):
    barrier = Barrier(2)
    original = h.broker.holdings

    def wait():
        barrier.wait(timeout=5)
        return original()

    def attempt(_):
        try:
            return promote(h)["id"]
        except service.Refused:
            return None

    h.broker.holdings = wait
    with ThreadPoolExecutor(2) as pool:
        assert sum(bool(p) for p in pool.map(attempt, range(2))) == 1
    assert len(h.store.positions(mode="LIVE")) == 1
    assert h.pos(h.ids["CINF"])["state"] == "DISABLED"


def test_both_full_positions_fill_does_not_unlock(h):
    for t in h.ids:
        p = promote(h, t)
        assert p["stop_price"] == alt.APPROVED[t][1] and p["state"] == "ACTIVE"
    trigger(h)
    assert {s["ticker"]: s["qty"] for s in h.broker.sells} == {"CINF": 5, "EVRG": 48}
    for s in h.broker.sells:
        h.broker.fill(s["number"], s["qty"])
    h.tick(2)
    assert [o["state"] for o in h.orders()] == ["FILLED", "FILLED"]
    assert not h.st.verified("UST20001_SELL") and h.st.live_qty_cap("CINF") == 5
    new_id = h.add(mode="SHADOW", ticker="CINF", qty=5, broker_qty=5, stop="157.61")
    with pytest.raises(service.Refused, match="대체 검증"):
        promote(h, pid=new_id)
    assert len(h.broker.sells) == 2 and not h.broker.cancels


@pytest.mark.parametrize("case", ["partial", "unknown", "rejected", "smaller", "open"])
def test_attempt_is_consumed_even_across_restart_and_next_session(h, case):
    promote(h, "EVRG")
    calls = []
    original = h.broker.sell

    def sell(*args):
        calls.append(args)
        return original(*args)

    h.broker.sell = sell
    if case == "smaller":
        h.broker.holding["EVRG"]["sellable"] = 17
    if case in ("unknown", "rejected"):
        h.broker.sell_exc = OrderUnknown("lost") if case == "unknown" else OrderRejected("reject")
    trigger(h)
    if case == "partial":
        h.broker.fill("1000", 13)
    if case == "smaller":
        h.broker.fill("1000", 17)
    h.broker.sell_exc = None
    h.clock.advance(400)
    h.engine = h.new_engine("restart")
    h.tick(2)
    h.clock.set(ts(2026, 11, 24, 10, 0))
    h.tick(2)
    assert [a[2] for a in calls] == [17 if case == "smaller" else 48]
    assert len(h.orders()) == 1 and not h.broker.cancels
    if case == "unknown":
        assert h.orders()[0]["state"] == "UNKNOWN" and any(k.endswith(":unknown") for k in h.alert_keys())


@pytest.mark.parametrize("change", ["off", "direct", "quantity", "stop", "ref", "paused", "cancel", "carry"])
def test_change_before_claim_never_sends(h, change):
    p = promote(h)
    original = h.store.claim_sell

    def intercept(*args, **kw):
        if change == "off":
            h.set(sell_alternative="")
        elif change == "direct":
            h.set(sell_alternative="", verified_contracts=frozenset(S.CONTRACTS))
        elif change == "quantity":
            kw["qty"] = 6
        elif change == "ref":
            h.store.update_position(p["id"], h.clock(), source_ref="shadow:1")
        elif change == "stop":
            h.store.update_position(h.ids["CINF"], h.clock(), stop_price="158.00")
        elif change == "paused":
            h.store.update_position(p["id"], h.clock(), auto_paused=1)
        elif change == "cancel":
            h.set(replace_enabled=True)
        else:
            h.set(verified_contracts={*S.LIVE_REQUIRED, "POST_CLOSE_EXPIRY"})
        return original(*args, **kw)

    h.store.claim_sell = intercept
    trigger(h)
    assert h.pos(p["id"])["state"] == "EXITING" and not h.orders() and not h.broker.sells


def test_ineligible_live_positions_even_if_small(h):
    h.add(ticker="CINF", qty=1, stop="157.61", broker_qty=5)
    h.add(ticker="T", qty=1)
    h.broker.price = Decimal("44")
    trigger(h)
    assert not h.orders() and not h.broker.sells


def test_trigger_reverted_before_first_attempt_keeps_approval(h):
    p = promote(h)
    h.clock.set(ts(2026, 11, 23, 15, 56))
    trigger(h)
    assert not h.orders()
    h.clock.set(ts(2026, 11, 24, 9, 31))
    h.broker.prices["CINF"] = Decimal("165")
    h.tick()
    assert h.pos(p["id"])["state"] == "DISABLED"
    trigger(h)
    assert [s["qty"] for s in h.broker.sells] == [5]


@pytest.mark.parametrize("kind", ["CARRY_OVER", "REPLACE", "CANCEL_FOR_REPLACE"])
def test_non_original_rejected_at_gate(h, kind):
    p = promote(h)
    assert alt.order_block(h.st, p, kind)
    assert not h.st.replace_enabled_for("LIVE")


def test_previous_attempt_on_same_origin_blocks_new_event(h):
    p = promote(h)
    h.broker.sell_exc = OrderRejected("reject")
    trigger(h)
    assert h.orders()[0]["state"] == "REJECTED"
    # 모의 저널에서 종결된 원본의 재활성화를 가정해 이벤트 단위 중복 검사 밖을 검증한다.
    h.store.update_position(p["id"], h.clock(), state="ACTIVE", auto_paused=0)
    h.broker.sell_exc = None
    h.clock.advance(60)
    h.tick()
    assert len(h.store.events()) == 2
    assert len(h.orders()) == 1 and not h.broker.sells
    assert any("alternative_block" in key for key in h.alert_keys())


@pytest.mark.parametrize("ticker,qty", [("CINF", 6), ("EVRG", 49)])
def test_excess_cannot_be_promoted_or_sent(h, ticker, qty):
    p = promote(h, ticker)
    h.store.update_position(p["id"], h.clock(), initial_managed_qty=qty, remaining_managed_qty=qty)
    h.broker.holding[ticker].update(qty=qty, sellable=qty)
    trigger(h)
    assert not h.orders() and not h.broker.sells


def test_removing_scope_never_enables_cancel_or_replace(h):
    promote(h)
    trigger(h)
    h.broker.fill("1000", 1)
    h.set(sell_alternative="", verified_contracts=frozenset(S.CONTRACTS), replace_enabled=True)
    h.clock.advance(400)
    h.tick(2)
    assert not h.broker.cancels
    h.broker.fill("1000", 1, state="CANCELLED")
    h.tick(2)
    h.clock.set(ts(2026, 11, 24, 10, 0))
    h.tick(2)
    assert len(h.broker.sells) == 1 and not h.broker.cancels


@pytest.mark.parametrize("problem", ["stale", "balance", "external"])
def test_existing_safety_gates(h, problem):
    promote(h)
    if problem == "stale":
        h.broker.age_by["CINF"] = 121
    elif problem == "balance":
        h.broker.holdings_exc = TimeoutError()
    else:
        h.broker.external = [dict(ticker="CINF", side="SELL", order_number="777", state="OPEN",
                                  quantity=1, filled_quantity=0, remaining_quantity=1)]
    trigger(h)
    assert not h.orders() and not h.broker.sells
