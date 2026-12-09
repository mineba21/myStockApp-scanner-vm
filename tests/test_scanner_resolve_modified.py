"""일회성 정정 주문 정리 도구 테스트. 키움은 가짜 주문내역(ust21150 원본 행)으로만 대신한다."""
import json
import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from scripts.scanner_resolve_modified import ResolveRefused, apply, verify
from trading.kiwoom_execution_evidence import ExecutionEvidence
from trading.kiwoom_readonly import KiwoomError
from trading.scanner_buy_orders import ScannerBuyBlocked, ScannerBuyOrders

KST = ZoneInfo("Asia/Seoul")
DAY = "20261029"
SENT_AT = datetime(2026, 10, 29, 22, 30, 54, tzinfo=KST).timestamp()


def raw(no, *, qty=5, filled=0, remaining=0, cancelled=0, modified=0, price="182.2200", fill_price="0.0000",
        time_="22:30:54", status="무효주문", side="매수", ticker="CINF", channel="REST API"):
    return {"ord_no": no, "stk_cd": ticker, "slby_tp_nm": side, "crnc_code": "USD",
            "ord_qty": f"{qty:012d}", "cntr_qty": f"{filled:012d}", "ord_remnq": f"{remaining:012d}",
            "cncl_qty": f"{cancelled:012d}", "mdfy_qty": f"{modified:012d}", "ord_uv": price,
            "cntr_uv": fill_price, "ord_time": time_, "cntr_time": "", "ord_stat_nm": status,
            "comm_ord_tp_nm": channel, "inpt_chnl_tp": channel, "frgn_trde_tp": "지정가", "acnt_no": "SECRET"}


def original(**kw):
    return raw("0000926", modified=5, **kw)


def replacement(**kw):
    base = dict(filled=5, price="183.4800", fill_price="183.4500", time_="22:51:38", status="체결완료",
                channel="영웅문Global")
    base.update(kw)
    return raw("0000715", **base)


class FakeEvidence(ExecutionEvidence):
    def __init__(self, days, error=None):
        self.days, self.error, self.calls = days, error, []
        self.account = "account1"

    def rows(self, api_id, payload):
        assert api_id == "ust21150"
        self.calls.append(payload["ord_dt"])
        if self.error:
            raise self.error
        return [dict(r) for r in self.days.get(payload["ord_dt"], [])]


@pytest.fixture
def store(tmp_path):
    s = ScannerBuyOrders(tmp_path / "journal.sqlite3", lambda market: pytest.fail("no broker"))
    with s.db() as db:
        db.execute("""INSERT INTO scanner_buy_orders (id, account_profile, market, currency, ticker, exchange,
            quantity, price, state, order_number, broker_state, created_at, expires_at, sent_at, updated_at,
            details) VALUES ('cinf', 'account1', 'US', 'USD', 'CINF', 'ND', 5, '182.22', 'SUBMITTED',
            '0000926', 'OPEN', ?, ?, ?, ?, ?)""",
                   (SENT_AT - 6, SENT_AT + 114, SENT_AT, SENT_AT + 4,
                    json.dumps({"filled_quantity": 0, "remaining_quantity": 5, "keep": "me"})))
        db.execute("CREATE TABLE auto_stop_positions (id INTEGER PRIMARY KEY, ticker TEXT, stop_price TEXT,"
                   " remaining_managed_qty INTEGER)")
        db.execute("INSERT INTO auto_stop_positions VALUES (1, 'CINF', '157.61', 5)")
    return s


def snapshot(s):
    with s.db() as db:
        return ([tuple(r) for r in db.execute("SELECT * FROM scanner_buy_orders ORDER BY id")],
                [tuple(r) for r in db.execute("SELECT * FROM auto_stop_positions")])


def test_check_matches_without_writing(store):
    before = snapshot(store)
    proof = verify(store, FakeEvidence({DAY: [original(), replacement()]}), "cinf", "715")
    assert proof["original_state"] == "MODIFIED"
    assert proof["replacement_order"] == "*715" and proof["original_order"] == "*926"
    assert proof["replacement_fill_price"] == "183.4500" and proof["filled_total"] == 5
    assert "acnt_no" not in proof["raw_original"]
    assert snapshot(store) == before


def test_apply_resolves_only_that_row_and_keeps_positions(store, tmp_path):
    with store.db() as db:
        db.execute("""INSERT INTO scanner_buy_orders (id, account_profile, market, currency, ticker, exchange,
            quantity, price, state, order_number, broker_state, created_at, expires_at, sent_at, updated_at,
            details) SELECT 'other', account_profile, market, currency, 'ELV', exchange, quantity, price, state,
            '0000066', broker_state, created_at, expires_at, sent_at, updated_at, details
            FROM scanner_buy_orders WHERE id='cinf'""")
    rows_before, positions_before = snapshot(store)
    out = apply(store, FakeEvidence({DAY: [original(), replacement()]}), "cinf", "715", "cinf",
                "영웅문 정정 체결 확인", tmp_path / "records", clock=lambda: 2000.0)
    after = store.status("cinf")
    assert after["state"] == "RESOLVED_MANUAL" and after["broker_state"] == "MODIFIED"
    assert after["details"]["keep"] == "me"
    assert after["details"]["resolved_from"] == "SUBMITTED"
    assert after["details"]["modified_replacement"]["replacement_order"] == "*715"
    assert after["details"]["remaining_quantity"] == 0
    rows_after, positions_after = snapshot(store)
    assert positions_after == positions_before
    assert [r for r in rows_after if r[0] == "other"] == [r for r in rows_before if r[0] == "other"]
    record = json.loads(open(out["record"], encoding="utf-8").read())
    assert record["before"]["state"] == "SUBMITTED" and record["after"]["state"] == "RESOLVED_MANUAL"
    assert "SECRET" not in open(out["record"], encoding="utf-8").read()
    # Not in-flight any more under the auto-stop definition.
    from trading.auto_stop.store import SCANNER_IN_FLIGHT_SQL
    db = sqlite3.connect(store.path)
    assert db.execute(SCANNER_IN_FLIGHT_SQL.replace("main.", ""), ("CINF",)).fetchone() is None


@pytest.mark.parametrize("days, suffix, reason", [
    ({DAY: [replacement()]}, "715", "원주문"),                                         # original missing
    ({DAY: [raw("0000926"), replacement()]}, "715", "정정 상태"),                       # plain 무효 → REJECTED
    ({DAY: [raw("0000926", modified=3), replacement()]}, "715", "정정 수량"),            # partial modify
    ({DAY: [original(cancelled=1), replacement()]}, "715", "정정 수량"),
    ({DAY: [original()]}, "715", "후보가 정확히 1건"),                                  # no replacement
    ({DAY: [original(), replacement(), raw("0000800", filled=5, time_="23:00:00", status="체결완료")]},
     "715", "후보가 정확히 1건"),                                                      # ambiguous
    ({DAY: [original(), replacement()]}, "716", "끝자리"),                              # wrong suffix
    ({DAY: [original(), replacement(filled=3, remaining=2, status="접수")]}, "715", "잔여"),  # still open
    ({DAY: [original(), replacement(filled=0, cancelled=5, status="취소완료")]}, "715", "전량 체결"),
    ({DAY: [original(), replacement(time_="22:00:00")]}, "715", "후보가 정확히 1건"),   # earlier order
    ({DAY: [original(), replacement(qty=6, filled=6)]}, "715", "후보가 정확히 1건"),     # qty differs
    ({DAY: [original(), replacement(), raw("0000901", qty=1, remaining=1, time_="23:10:00", status="접수",
                                           price="190.0000")]}, "715", "잔여"),        # other open order
    ({DAY: [original(), replacement()]}, "71", "끝 3자리"),
])
def test_refuses_without_writing(store, tmp_path, days, suffix, reason):
    before = snapshot(store)
    with pytest.raises(ResolveRefused, match=reason):
        apply(store, FakeEvidence(days), "cinf", suffix, "CINF", "note", tmp_path / "r")
    assert snapshot(store) == before


def test_lookup_failure_and_bad_rows_do_not_write(store, tmp_path):
    before = snapshot(store)
    with pytest.raises(KiwoomError):
        apply(store, FakeEvidence({}, error=KiwoomError("연속조회 응답이 불완전")), "cinf", "715", "CINF", "n",
              tmp_path / "r")
    bad = replacement()
    bad["crnc_code"] = "KRW"
    with pytest.raises(KiwoomError):
        apply(store, FakeEvidence({DAY: [original(), bad]}), "cinf", "715", "CINF", "n", tmp_path / "r")
    assert snapshot(store) == before


def test_requires_confirmation_note_and_submitted_state(store, tmp_path):
    ev = FakeEvidence({DAY: [original(), replacement()]})
    with pytest.raises(ResolveRefused, match="종목코드"):
        apply(store, ev, "cinf", "715", "ELV", "n", tmp_path / "r")
    with pytest.raises(ResolveRefused, match="사유"):
        apply(store, ev, "cinf", "715", "CINF", " ", tmp_path / "r")
    with pytest.raises(ScannerBuyBlocked):
        verify(store, ev, "missing", "715")
    apply(store, ev, "cinf", "715", "CINF", "n", tmp_path / "r", clock=lambda: 1.0)
    with pytest.raises(ResolveRefused, match="SUBMITTED"):
        apply(store, ev, "cinf", "715", "CINF", "n", tmp_path / "r", clock=lambda: 2.0)


def test_concurrent_state_change_is_not_overwritten(store, tmp_path):
    ev = FakeEvidence({DAY: [original(), replacement()]})
    real_set_state = store._set_state

    def race(order_id, state, *, expected, **fields):
        with store.db() as db:
            db.execute("UPDATE scanner_buy_orders SET state='UNKNOWN' WHERE id=?", (order_id,))
        return real_set_state(order_id, state, expected=expected, **fields)

    store._set_state = race
    with pytest.raises(ResolveRefused, match="바뀌었습니다"):
        apply(store, ev, "cinf", "715", "CINF", "n", tmp_path / "r")
    assert store.status("cinf")["state"] == "UNKNOWN"


def test_tool_never_calls_order_apis():
    source = open("scripts/scanner_resolve_modified.py", encoding="utf-8").read()
    for forbidden in ("KiwoomOrderClient", "buy_us_limit", "sell_us_limit", "cancel", "ust20000",
                      "ust20001", "ust20003", "auto_stop_positions"):
        assert forbidden not in source
