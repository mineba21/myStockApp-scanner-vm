"""자동손절 LIVE 외부 주문 판정 (Codex 통합 리뷰 LIVE_BLOCKER, 2026-12-07). FakeBroker·임시 SQLite, 실주문 없음.

- 외부 매도 주문이 UNKNOWN 이거나 MODIFIED 인데 잔여가 있으면 신규 자동손절 매도를 막는다.
- 같은 주문번호라도 거래일이 다르면 별도 주문이다 (과거 내부 주문번호로 외부 미체결을 가리지 않는다).
- 내부 주문 귀속은 거래일·주문번호·종목·방향으로 확인하고, 모순이면 막는다.
- 실제로 종료된 외부 주문(FILLED·CANCELLED·REJECTED, 잔여 0 MODIFIED)은 정상 매도를 막지 않는다.
"""
from decimal import Decimal

import pytest

from tests.auto_stop_fakes import Harness


@pytest.fixture
def h(tmp_path, monkeypatch):
    return Harness(tmp_path, monkeypatch)


def trigger(h, price="44.00"):
    h.broker.price = Decimal(price)
    h.tick()


def row(number, state, *, side="SELL", qty=5, filled=0, remaining=None, day="20261123", ticker="T"):
    remaining = (qty - filled) if remaining is None else remaining
    return {"order_number": number, "ticker": ticker, "side": side, "quantity": qty, "filled_quantity": filled,
            "remaining_quantity": remaining, "state": state, "order_date": day, "price": "44.00",
            "ordered_at": h_now()}


def h_now():
    from tests.auto_stop_fakes import MON_10
    return MON_10


def blocked(h, pid):
    return h.broker.sells == [] and h.event(pid)["state"] == "NEEDS_REVIEW"


@pytest.mark.parametrize("ext", [
    row("777", "UNKNOWN", remaining=5),                    # 상태 불명 + 잔여
    row("777", "UNKNOWN", remaining=0),                    # 상태 불명 (잔여 0 이어도 상태를 확정할 수 없음)
    row("778", "MODIFIED", remaining=3),                   # 정정 후 잔여 있음
    row("779", "OPEN"),
    row("780", "PARTIAL", filled=2),
])
def test_uncertain_or_live_external_sell_blocks_new_sell(h, ext):
    pid = h.add()
    h.broker.external = [ext]
    trigger(h)
    assert blocked(h, pid)


def test_external_sell_with_missing_side_fails_closed(h):
    pid = h.add()
    ext = row("781", "UNKNOWN")
    del ext["side"]
    h.broker.external = [ext]
    trigger(h)
    assert blocked(h, pid)


@pytest.mark.parametrize("ext", [
    row("790", "FILLED", filled=5, remaining=0),
    row("791", "CANCELLED", remaining=0),
    row("792", "REJECTED", remaining=0),
    row("793", "MODIFIED", remaining=0),                   # 정정으로 원주문 잔여 0 (새 주문번호는 별도 행)
    row("794", "UNKNOWN", side="BUY", remaining=0),        # 매수 방향 상태 불명은 초과 매도 위험이 아님 (기존 기준 유지)
])
def test_closed_external_orders_do_not_block(h, ext):
    pid = h.add()
    h.broker.external = [ext]
    trigger(h)
    assert len(h.broker.sells) == 1 and h.event(pid)["state"] == "OPEN"


def test_same_order_number_on_previous_day_is_a_different_order(h):
    """어제 우리 주문번호 1000 이 오늘 외부 미체결 매도 1000 을 가리면 안 된다."""
    pid = h.add()
    trigger(h)                                             # 오늘(11-23) 주문 1000 접수
    h.broker.fill("1000", 10)
    h.tick()
    assert h.pos(pid)["state"] == "SOLD"
    # 다음 거래일: 새 포지션, 같은 번호의 외부 미체결 매도
    h.clock.advance(24 * 3600)
    h.broker.holding["T"] = {"qty": 10, "sellable": 10, "avg_cost": Decimal("60")}
    pid2 = h.add()
    h.broker.external = [row("1000", "OPEN", day="20261124")]
    trigger(h, "40.00")
    assert len(h.broker.sells) == 1 and h.event(pid2)["state"] == "NEEDS_REVIEW"


def test_own_order_row_is_recognized_by_date_and_number(h):
    pid = h.add()
    trigger(h)
    o = h.orders()[0]
    h.broker.fill(o["order_number"], 10)
    h.tick()
    assert h.pos(pid)["state"] == "SOLD"
    # 같은 날 새 포지션: 우리 이전 주문 행(체결 완료)이 주문내역에 보여도 외부로 보지 않는다
    h.broker.holding["T"] = {"qty": 10, "sellable": 10, "avg_cost": Decimal("60")}
    pid2 = h.add()
    h.broker.external = [row(o["order_number"], "FILLED", qty=10, filled=10, remaining=0)]
    trigger(h, "40.00")
    assert len(h.broker.sells) == 2 and h.event(pid2)["state"] == "OPEN"


def test_own_order_number_with_contradicting_identity_fails_closed(h):
    """우리 (거래일, 주문번호) 인데 방향이 다르면 귀속을 확정할 수 없다 → 차단."""
    pid = h.add()
    trigger(h)
    o = h.orders()[0]
    h.broker.fill(o["order_number"], 10)
    h.tick()
    h.broker.holding["T"] = {"qty": 10, "sellable": 10, "avg_cost": Decimal("60")}
    pid2 = h.add()
    h.broker.external = [row(o["order_number"], "FILLED", side="BUY", qty=10, filled=10, remaining=0)]
    trigger(h, "40.00")
    assert len(h.broker.sells) == 1 and h.event(pid2)["state"] == "NEEDS_REVIEW"


def test_order_history_failure_blocks_without_review(h):
    pid = h.add()

    def boom(ticker):
        raise RuntimeError("timeout")
    h.broker.day_orders = boom
    trigger(h)
    assert h.broker.sells == [] and h.event(pid)["state"] == "OPEN"     # 다음 tick 재확인 (fail closed)


def test_replace_precheck_also_blocks_uncertain_external_sell(h):
    pid = h.add()
    trigger(h, "44.00")
    h.broker.fill("1000", 3)
    h.tick()
    h.broker.external = [row("888", "UNKNOWN", remaining=2)]
    h.clock.advance(301)
    h.tick()
    assert h.broker.cancels == [] and len(h.broker.sells) == 1


# ── 상태·수량 일관성 (Codex 재리뷰 6d7b83e P1, repro_s01.test_external_remaining 편입) ──────────
def _normalized(label, *, side="매도", qty="1", filled="0", remaining="1", cancelled="0"):
    from trading.kiwoom_execution_evidence import ExecutionEvidence
    row = ExecutionEvidence.normalize(dict(ord_no="777", stk_cd="T", slby_tp_nm=side, crnc_code="USD", ord_qty=qty,
                                           cntr_qty=filled, ord_remnq=remaining, cncl_qty=cancelled, mdfy_qty="0",
                                           ord_uv="49.75", ord_time="00:00:00", ord_stat_nm=label), "20261123")
    return dict(row, account="account1")


@pytest.mark.parametrize("label,state", [("무효주문", "REJECTED"), ("취소완료", "CANCELLED")])
@pytest.mark.parametrize("side", ["매도", "매수"])
def test_terminal_label_with_remaining_quantity_blocks_sell(h, label, state, side):
    """수정 전: 실제 normalize 가 잔여 1 행을 REJECTED·CANCELLED 로 바꾸자 일반 손절이 10주를 전송했다."""
    ext = _normalized(label, side=side)
    assert (ext["state"], ext["remaining_quantity"]) == (state, 1)
    pid = h.add()
    h.broker.external = [ext]
    trigger(h)
    assert h.broker.sells == [] and h.event(pid)["state"] == "NEEDS_REVIEW"
    assert any("external_contradiction" in a["text"] for a in h.store.recent_alerts(50))   # 모순 사유 알림


@pytest.mark.parametrize("raw", [
    dict(label="무효주문", remaining="0"),                          # 정상 거부
    dict(label="취소완료", remaining="0", cancelled="1"),           # 정상 취소
    dict(label="무효주문", remaining="0", cancelled="1"),           # 모의계좌 취소 표기 (cncl_qty 전량)
    dict(label="체결완료", filled="1", remaining="0"),              # 정상 체결
])
def test_consistent_terminal_rows_still_allow_sell(h, raw):
    label = raw.pop("label")
    ext = _normalized(label, **raw)
    pid = h.add()
    h.broker.external = [ext]
    trigger(h)
    assert len(h.broker.sells) == 1 and h.event(pid)["state"] == "OPEN"


@pytest.mark.parametrize("ext", [
    row("795", "FILLED", filled=4, remaining=0),           # 전량 체결 표기인데 체결 4/5
    row("796", "OPEN", filled=2, remaining=3),             # OPEN 인데 체결 있음
    row("797", "PARTIAL", filled=2, remaining=1),          # 체결+잔여 ≠ 주문
    row("798", "CANCELLED", filled=5, remaining=0),        # 전량 체결 후 취소 표기
    row("799", "FILLED", side="BUY", filled=5, remaining=2),
    {**row("800", "CANCELLED", remaining=0), "quantity": None},
    {**row("801", "REJECTED", remaining=0), "filled_quantity": "x"},
    row("802", "WHATEVER", remaining=0),
])
def test_contradicting_or_unparsable_rows_fail_closed(h, ext):
    pid = h.add()
    h.broker.external = [ext]
    trigger(h)
    assert blocked(h, pid)


def test_classify_unit():
    from trading.auto_stop.order_consistency import CLOSED, CONTRADICTION, LIVE, UNRESOLVED, classify
    r = lambda state, qty=1, filled=0, rem=0: {"state": state, "quantity": qty, "filled_quantity": filled,
                                                "remaining_quantity": rem}
    assert classify(r("OPEN", rem=1))[0] == LIVE and classify(r("PARTIAL", 3, 1, 2))[0] == LIVE
    assert classify(r("FILLED", filled=1))[0] == CLOSED and classify(r("CANCELLED"))[0] == CLOSED
    assert classify(r("REJECTED"))[0] == CLOSED and classify(r("MODIFIED"))[0] == CLOSED
    assert classify(r("MODIFIED", rem=1))[0] == UNRESOLVED and classify(r("UNKNOWN"))[0] == UNRESOLVED
    for bad in (r("REJECTED", rem=1), r("CANCELLED", rem=1), r("FILLED"), r("OPEN"), r("CANCELLED", filled=1),
                r("PARTIAL", 2, 0, 2), r("OPEN", 0, 0, 0), r("FILLED", 1, 2, 0), r("OPEN", 1, 0, -1),
                {**r("FILLED", filled=1), "quantity": True}, {**r("FILLED", filled=1), "quantity": "1.0"}):
        assert classify(bad)[0] == CONTRADICTION, bad


# ── 2026-12-08 Codex 재리뷰(d1908a4) P1: 자기 주문으로 귀속돼도 상태·수량 검사를 건너뛰지 않는다 ─────────────
def _padded(h):
    """실어댑터처럼 9자리 주문번호를 돌려주는 모의 매도."""
    raw_sell = h.broker.sell

    def sell(*args):
        number = raw_sell(*args)["order_number"]
        padded = number.zfill(9)
        h.broker.rows[padded] = h.broker.rows.pop(number)
        h.broker.rows[padded]["order_number"] = padded
        return {"order_number": padded}
    h.broker.sell = sell


def _sold_then_new_position(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, replace_enabled=False)
    _padded(h)
    first = h.add()
    trigger(h)
    n = h.orders()[0]["order_number"]
    h.broker.fill(n, 10)
    h.tick()
    assert h.pos(first)["state"] == "SOLD" and h.orders()[0]["state"] == "FILLED"
    h.broker.holding["T"].update(qty=10, sellable=10)
    return h, n, h.add()


def _alert_text(h):
    return " ".join(str(a) for a in h.store.recent_alerts(50))


@pytest.mark.parametrize("state,filled,remaining,block", [
    ("OPEN", 0, 10, "own_state_conflict"),          # 저널 FILLED / 브로커 OPEN·잔여 10
    ("REJECTED", 0, 1, "own_contradiction"),        # REJECTED 인데 잔여 1 (상태·수량 모순)
    ("REJECTED", 0, 0, "own_state_conflict"),       # 종결끼리라도 저널 FILLED ≠ 브로커 REJECTED
    ("CANCELLED", 0, 0, "own_state_conflict"),
    ("PARTIAL", 4, 6, "own_state_conflict"),
    ("UNKNOWN", 0, 10, "own_state_conflict"),
    ("FILLED", 9, 0, "own_contradiction"),          # FILLED 인데 체결 9/10
])
def test_own_terminal_order_conflicting_with_broker_blocks_new_sell(tmp_path, monkeypatch, state, filled,
                                                                      remaining, block):
    """수정 전: 앞선 내부 매도가 FILLED 로 종결된 뒤 같은 번호가 브로커에서 OPEN·잔여 10 또는 REJECTED·잔여 1 로
    보여도 내부 주문이라는 이유로 건너뛰고 새 10주 매도를 보냈다."""
    h, n, second = _sold_then_new_position(tmp_path, monkeypatch)
    h.broker.external = [row(n, state, qty=10, filled=filled, remaining=remaining)]
    trigger(h, "40.00")
    assert [s["qty"] for s in h.broker.sells] == [10], "충돌 시 신규 브로커 매도 0회"
    assert h.event(second)["state"] == "NEEDS_REVIEW"
    assert block in _alert_text(h)
    assert h.orders()[0]["state"] == "FILLED"           # 저널 상태를 임의로 고치지 않는다


def test_own_terminal_order_consistent_with_broker_allows_new_sell(tmp_path, monkeypatch):
    h, n, second = _sold_then_new_position(tmp_path, monkeypatch)
    h.broker.external = [row(n, "FILLED", qty=10, filled=10, remaining=0)]
    trigger(h, "40.00")
    assert [s["qty"] for s in h.broker.sells] == [10, 10]


def test_own_order_quantity_mismatch_blocks(tmp_path, monkeypatch):
    h, n, second = _sold_then_new_position(tmp_path, monkeypatch)
    h.broker.external = [row(n, "FILLED", qty=12, filled=12, remaining=0)]
    trigger(h, "40.00")
    assert [s["qty"] for s in h.broker.sells] == [10] and "own_state_conflict" in _alert_text(h)


def test_own_order_same_number_other_day_is_external(tmp_path, monkeypatch):
    """다른 거래일의 같은 번호는 자기 주문이 아니다: 외부 규칙(종결이면 통과, 살아 있으면 차단)으로 판정."""
    h, n, second = _sold_then_new_position(tmp_path, monkeypatch)
    h.broker.external = [row(n, "OPEN", qty=10, day="20261120")]
    trigger(h, "40.00")
    assert [s["qty"] for s in h.broker.sells] == [10] and "external_live" in _alert_text(h)


def test_own_conflict_unit():
    from trading.auto_stop.engine import Engine
    from trading.auto_stop import order_consistency as OC
    mine = {"state": "SUBMITTED", "requested_qty": 10, "filled_qty": 0}
    live = {"state": "OPEN", "quantity": 10, "filled_quantity": 0, "remaining_quantity": 10}
    assert Engine._own_order_conflict(mine, live, OC.classify(live)[0]) is None          # 정상 추적 중
    part = {"state": "PARTIAL", "quantity": 10, "filled_quantity": 3, "remaining_quantity": 7}
    assert Engine._own_order_conflict({**mine, "state": "CANCEL_PENDING"}, part, OC.classify(part)[0]) is None
    done = {"state": "CANCELLED", "quantity": 10, "filled_quantity": 3, "remaining_quantity": 0}
    ok = {"state": "CANCELLED", "requested_qty": 10, "filled_qty": 3}
    assert Engine._own_order_conflict(ok, done, OC.classify(done)[0]) is None             # 부분체결 후 취소 확정
    assert "체결 수량" in Engine._own_order_conflict({**ok, "filled_qty": 2}, done, OC.classify(done)[0])
    assert "NOT_SENT" in Engine._own_order_conflict({**ok, "state": "NOT_SENT"}, done, OC.classify(done)[0])


# ── 2026-12-08 Codex 재리뷰(89c7744) P1: 주문번호 표기 차이 ('1000' 저널 / '000001000' 주문내역) ─────────────
def _sold_raw_number(tmp_path, monkeypatch):
    """실제 주문 클라이언트처럼 접수 번호를 받은 그대로('1000') 저널에 남긴다 (_padded 없음)."""
    from trading.kiwoom_orders import KiwoomOrderClient
    h = Harness(tmp_path, monkeypatch, replace_enabled=False)
    first = h.add()
    trigger(h)
    n = h.orders()[0]["order_number"]
    assert n == KiwoomOrderClient._accepted_order_number({"ord_no": 1000}, action="주문") == "1000"
    h.broker.fill(n, 10)
    h.tick()
    assert h.pos(first)["state"] == "SOLD" and h.orders()[0]["state"] == "FILLED"
    h.broker.holding["T"].update(qty=10, sellable=10)
    return h, n, h.add()


def _real_rows(*raws):
    """실제 ExecutionEvidence 정규화 경로(ust21150 → 9자리 주문번호)."""
    from tests.test_kiwoom_execution_evidence import response, service
    return service(response(list(raws)), account="account1").history("20261123")


def _raw(number, *, stat, qty="10", filled="0", remaining="0", cancelled="0", side="매도", ticker="T"):
    """ust21150 응답 행 (ExecutionEvidence.normalize 입력)."""
    return dict(ord_no=str(number), crnc_code="USD", stk_cd=ticker, slby_tp_nm=side, ord_qty=qty, cntr_qty=filled,
                ord_remnq=remaining, cncl_qty=cancelled, mdfy_qty="0", ord_uv="44.0000", ord_time="23:45:00",
                ord_stat_nm=stat)


def test_codex_r4_normalized_number_conflict_blocks_new_sell(tmp_path, monkeypatch):
    """Codex 반례: 저널 FILLED 10주('1000') / 실제 조회 CANCELLED 체결 0('000001000'). 수정 전에는 다른 외부 종결 주문으로
    분류돼 새 포지션 10주 매도가 전송됐다. 이제 같은 주문으로 귀속해 충돌 차단, 신규 매도 0회, 저널 그대로."""
    h, n, second = _sold_raw_number(tmp_path, monkeypatch)
    h.broker.external = _real_rows(_raw(n, stat="취소완료", cancelled="10"))
    assert h.broker.external[0]["order_number"] == "000001000"
    trigger(h, "40.00")
    assert [s["qty"] for s in h.broker.sells] == [10], "충돌 시 신규 브로커 매도 0회"
    assert h.event(second)["state"] == "NEEDS_REVIEW" and "own_state_conflict" in _alert_text(h)
    assert h.orders()[0]["state"] == "FILLED" and h.orders()[0]["order_number"] == "1000"   # 원본 번호·상태 보존


@pytest.mark.parametrize("journal_padded", [False, True])
@pytest.mark.parametrize("row_number", ["1000", "000001000", "01000"])
@pytest.mark.parametrize("state,filled,remaining,ok", [
    ("FILLED", 10, 0, True),                       # 저널과 일치 → 정상 매도
    ("CANCELLED", 0, 0, False),
    ("OPEN", 0, 10, False),
    ("REJECTED", 0, 1, False),
])
def test_codex_r4_order_number_notation_never_splits_one_order(tmp_path, monkeypatch, journal_padded, row_number,
                                                                state, filled, remaining, ok):
    if journal_padded:
        h, n, second = _sold_then_new_position(tmp_path, monkeypatch)
    else:
        h, n, second = _sold_raw_number(tmp_path, monkeypatch)
    h.broker.external = [row(row_number, state, qty=10, filled=filled, remaining=remaining)]
    trigger(h, "40.00")
    if ok:
        assert [s["qty"] for s in h.broker.sells] == [10, 10]
    else:
        assert [s["qty"] for s in h.broker.sells] == [10] and h.event(second)["state"] == "NEEDS_REVIEW"


@pytest.mark.parametrize("bad", ["", "abc", "0", None, "1234567890", True])
def test_codex_r4_unparseable_broker_number_fails_closed(tmp_path, monkeypatch, bad):
    h, n, second = _sold_raw_number(tmp_path, monkeypatch)
    h.broker.external = [row(bad, "FILLED", qty=10, filled=10, remaining=0)]
    trigger(h, "40.00")
    assert [s["qty"] for s in h.broker.sells] == [10] and "attribution_unknown" in _alert_text(h)


@pytest.mark.parametrize("change,block", [
    ({"ticker": "OTHER"}, None),                   # 다른 종목 행은 이 종목 조회에 섞이면 귀속 충돌
    ({"side": "BUY"}, "attribution_conflict"),
    ({"account": "account2"}, "attribution_conflict"),
])
def test_codex_r4_same_number_other_identity_is_not_merged(tmp_path, monkeypatch, change, block):
    h, n, second = _sold_raw_number(tmp_path, monkeypatch)
    h.broker.external = [{**row("000001000", "FILLED", qty=10, filled=10, remaining=0), **change}]
    trigger(h, "40.00")
    assert [s["qty"] for s in h.broker.sells] == [10]
    assert (block or "attribution_conflict") in _alert_text(h)


def test_codex_r4_same_number_other_day_other_notation_is_external(tmp_path, monkeypatch):
    h, n, second = _sold_raw_number(tmp_path, monkeypatch)
    h.broker.external = [row("000001000", "OPEN", qty=10, day="20261120")]
    trigger(h, "40.00")
    assert [s["qty"] for s in h.broker.sells] == [10] and "external_live" in _alert_text(h)


def test_codex_r4_unparseable_journal_number_fails_closed(tmp_path, monkeypatch):
    h, n, second = _sold_raw_number(tmp_path, monkeypatch)
    h.store.set_order_fields(h.orders()[0]["id"], h.clock(), order_number="A-1000")   # 테스트 저널만 (운영 저널 아님)
    h.broker.external = []
    trigger(h, "40.00")
    assert [s["qty"] for s in h.broker.sells] == [10] and "journal_number_unparseable" in _alert_text(h)


def test_codex_r4_journal_numbers_colliding_after_normalization_fail_closed(tmp_path, monkeypatch):
    h, n, second = _sold_raw_number(tmp_path, monkeypatch)
    first = h.orders()[0]
    h.store.set_order_fields(first["id"], h.clock(), cancel_order_number="000001000")    # 같은 키를 두 역할이 가리킴
    h.broker.external = [row("1000", "FILLED", qty=10, filled=10, remaining=0)]
    trigger(h, "40.00")
    assert [s["qty"] for s in h.broker.sells] == [10] and "attribution_conflict" in _alert_text(h)


def test_codex_r4_normal_new_sell_with_raw_number_still_works(tmp_path, monkeypatch):
    """정상 경로: 표기만 다른 자기 주문(저널 FILLED = 브로커 FILLED 10/10)은 새 포지션 매도를 막지 않는다."""
    h, n, second = _sold_raw_number(tmp_path, monkeypatch)
    h.broker.external = _real_rows(_raw(n, stat="체결완료", filled="10"))
    trigger(h, "40.00")
    assert [s["qty"] for s in h.broker.sells] == [10, 10]
