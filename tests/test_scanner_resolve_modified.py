"""일회성 정정 주문 정리 도구 테스트. 키움은 가짜 주문내역(ust21150 원본 행)으로만 대신한다."""
import json
import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

import scripts.scanner_resolve_modified as tool
from scripts.scanner_resolve_modified import ResolveRefused, apply, read_row, verify
from trading.kiwoom_readonly import KiwoomError
from trading.scanner_buy_orders import ScannerBuyOrders

KST = ZoneInfo("Asia/Seoul")
DAY = "20261029"
PREV = "20261028"
SENT_AT = datetime(2026, 10, 29, 22, 30, 54, tzinfo=KST).timestamp()
CINF_ID = "97123c2ce38f4088921af5cc48fc6ee0"
ELV_ID = "4d935110c3f844df8a877c96dc6e6fa6"


def raw(no, *, qty=5, filled=0, remaining=0, cancelled=0, modified=0, price="182.2200", fill_price=None,
        time_="22:30:54", cntr_time=None, status="무효주문", side="매수", ticker="CINF", channel="REST API"):
    # Consistent fill evidence by default: a fill has a price and time, no fill has neither.
    if fill_price is None:
        fill_price = price if filled else "0.0000"
    if cntr_time is None:
        cntr_time = time_ if filled else ""
    return {"ord_no": no, "stk_cd": ticker, "slby_tp_nm": side, "crnc_code": "USD",
            "ord_qty": f"{qty:012d}", "cntr_qty": f"{filled:012d}", "ord_remnq": f"{remaining:012d}",
            "cncl_qty": f"{cancelled:012d}", "mdfy_qty": f"{modified:012d}", "ord_uv": price,
            "cntr_uv": fill_price, "ord_time": time_, "cntr_time": cntr_time, "ord_stat_nm": status,
            "comm_ord_tp_nm": channel, "inpt_chnl_tp": channel, "frgn_trde_tp": "지정가", "acnt_no": "SECRET"}


def original(**kw):
    base = dict(modified=5)
    base.update(kw)
    return raw("0000926", **base)


def replacement(no="0000715", **kw):
    base = dict(filled=5, price="183.4800", fill_price="183.4500", time_="22:51:38", cntr_time="22:51:39",
                status="체결완료", channel="영웅문Global")
    base.update(kw)
    return raw(no, **base)


class FakeEvidence:
    def __init__(self, days, error=None):
        self.days, self.error, self.calls = days, error, []

    def rows(self, api_id, payload):
        assert api_id == "ust21150"
        self.calls.append(payload["ord_dt"])
        if self.error:
            raise self.error
        return [dict(r) for r in self.days.get(payload["ord_dt"], [])]


def ok_days(*extra):
    return {DAY: [original(), replacement(), *extra]}


@pytest.fixture
def path(tmp_path):
    p = tmp_path / "journal.sqlite3"
    s = ScannerBuyOrders(p, lambda market: pytest.fail("no broker"))
    with s.db() as db:
        for oid, ticker, no, qty in ((CINF_ID, "CINF", "0000926", 5), (ELV_ID, "ELV", "0000066", 22),
                                     ("dva", "DVA", "0000183", 10)):
            db.execute("""INSERT INTO scanner_buy_orders (id, account_profile, market, currency, ticker, exchange,
                quantity, price, state, order_number, broker_state, created_at, expires_at, sent_at, updated_at,
                details) VALUES (?, 'account1', 'US', 'USD', ?, 'ND', ?, '182.22', 'SUBMITTED', ?, 'OPEN',
                ?, ?, ?, ?, ?)""",
                       (oid, ticker, qty, no, SENT_AT - 6, SENT_AT + 114, SENT_AT, SENT_AT + 4,
                        json.dumps({"filled_quantity": 0, "remaining_quantity": qty, "keep": "me"})))
        db.execute("CREATE TABLE auto_stop_positions (id INTEGER PRIMARY KEY, ticker TEXT, stop_price TEXT,"
                   " remaining_managed_qty INTEGER)")
        db.execute("INSERT INTO auto_stop_positions VALUES (1, 'CINF', '157.61', 5)")
    return p


def snapshot(p):
    db = sqlite3.connect(p)
    try:
        return ([tuple(r) for r in db.execute("SELECT * FROM scanner_buy_orders ORDER BY id")],
                [tuple(r) for r in db.execute("SELECT * FROM auto_stop_positions")])
    finally:
        db.close()


def run(p, days, tmp_path, *, suffix="715", price="183.45", ticker="CINF", note="정정 체결 확인", oid=CINF_ID,
        clock=lambda: 2000.0, fp=None):
    if fp is None:
        # The fingerprint the operator approved from `check` on the same evidence.
        try:
            fp = verify(read_row(p, oid), FakeEvidence(days), suffix)["fingerprint"]
        except Exception:
            fp = "unavailable"
    return apply(p, FakeEvidence(days), oid, suffix, price, ticker, note, tmp_path / "records", clock=clock,
                 expected_fingerprint=fp)


def test_check_matches_without_writing(path):
    before = snapshot(path)
    ev = FakeEvidence(ok_days())
    proof = verify(read_row(path, CINF_ID), ev, "715")
    assert proof["original_state"] == "MODIFIED"
    assert proof["replacement_order"] == "*715" and proof["original_order"] == "*926"
    assert proof["replacement_fill_price"] == "183.4500" and proof["filled_total"] == 5
    assert proof["replacement_gap_seconds"] == 20 * 60 + 44
    assert "acnt_no" not in proof["raw_original"]
    assert sorted(ev.calls) == [PREV, DAY]
    assert snapshot(path) == before


def test_check_does_not_create_schema(tmp_path):
    bare = tmp_path / "other.sqlite3"
    sqlite3.connect(bare).close()
    with pytest.raises(ResolveRefused, match="읽을 수 없습니다"):
        read_row(bare, CINF_ID)
    db = sqlite3.connect(bare)
    assert db.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0] == 0


def test_apply_resolves_only_that_row_and_keeps_positions(path, tmp_path):
    rows_before, positions_before = snapshot(path)
    out = run(path, ok_days(), tmp_path)
    after = read_row(path, CINF_ID)
    details = json.loads(after["details"])
    assert after["state"] == "RESOLVED_MANUAL" and after["broker_state"] == "MODIFIED"
    assert details["keep"] == "me" and details["resolved_from"] == "SUBMITTED"
    assert details["modified_replacement"]["replacement_order"] == "*715"
    assert details["remaining_quantity"] == 0
    rows_after, positions_after = snapshot(path)
    assert positions_after == positions_before
    assert [r for r in rows_after if r[0] != CINF_ID] == [r for r in rows_before if r[0] != CINF_ID]
    before_rec, after_rec = (json.loads(open(f, encoding="utf-8").read()) for f in out["records"])
    assert before_rec["before"]["state"] == "SUBMITTED" and before_rec["evidence"]["replacement_order"] == "*715"
    assert after_rec["after"]["state"] == "RESOLVED_MANUAL"
    for f in out["records"]:
        assert "SECRET" not in open(f, encoding="utf-8").read()
    from trading.auto_stop.store import SCANNER_IN_FLIGHT_SQL
    db = sqlite3.connect(path)
    assert db.execute(SCANNER_IN_FLIGHT_SQL.replace("main.", ""), ("CINF",)).fetchone() is None
    assert db.execute(SCANNER_IN_FLIGHT_SQL.replace("main.", ""), ("ELV",)).fetchone() is not None


OTHER_TICKER_SELL = dict(side="매도", ticker="ZZZZ")


@pytest.mark.parametrize("days, reason", [
    ({DAY: [replacement()]}, "정확히 1건"),                                            # original missing
    ({DAY: [original(), replacement()], PREV: [original(time_="23:00:00")]}, "정확히 1건"),  # both days
    ({DAY: [original(**OTHER_TICKER_SELL), replacement()]}, "종목·방향"),               # identity changed
    ({DAY: [original(side="매도"), replacement()]}, "종목·방향"),
    ({DAY: [original(price="182.2300"), replacement()]}, "종목·방향"),
    ({DAY: [original(time_="22:40:00"), replacement()]}, "종목·방향"),                  # outside sent window
    ({DAY: [original(channel="영웅문Global"), replacement()]}, "종목·방향"),
    ({DAY: [original(status="체결완료"), replacement()]}, "무효주문이 아닙니다"),          # contradictory status
    ({DAY: [original(modified=0), replacement()]}, "무효주문이 아닙니다"),                # plain 무효 → REJECTED
    ({DAY: [original(modified=3), replacement()]}, "무효주문이 아닙니다"),                # partial modify
    ({DAY: [original(cancelled=1), replacement()]}, "무효주문이 아닙니다"),
    ({DAY: [original(fill_price="182.2200"), replacement()]}, "서로 맞지 않습니다"),
    ({DAY: [original(cntr_time="22:31:00"), replacement()]}, "서로 맞지 않습니다"),
    ({DAY: [original()]}, "정확히 1건"),                                               # no replacement
    # real replacement with different qty + independent same-qty buy → 2 later buys
    ({DAY: [original(), replacement(qty=6, filled=6),
            raw("0000800", filled=5, time_="23:30:00", cntr_time="23:30:01", status="체결완료",
                fill_price="182.0000")]}, "정확히 1건"),
    ({DAY: [original(), replacement(qty=6, filled=6)]}, "수량·접수 시각·채널"),           # qty differs
    ({DAY: [original(), replacement(channel="REST API")]}, "수량·접수 시각·채널"),         # not HTS
    ({DAY: [original(), replacement(time_="23:40:00", cntr_time="23:40:01")]}, "수량·접수 시각·채널"),  # gap
    ({DAY: [original(), replacement(filled=3, remaining=2, status="접수")]}, "잔여"),      # still open
    ({DAY: [original(), replacement(filled=0, cancelled=5, status="취소완료")]}, "전량 체결|서로 맞지 않습니다"),
    ({DAY: [original(), replacement(cntr_time="")]}, "서로 맞지 않습니다"),
    ({DAY: [original(), replacement(cntr_time="invalid")]}, "시각 형식"),
    ({DAY: [original(), replacement(cntr_time="22:50:00")]}, "체결 시각|주문과 모순"),            # fill before order
    ({DAY: [original(), replacement(cntr_time="23:40:00")]}, "체결 시각"),            # fill > 1h after original
    ({DAY: [original(), replacement(fill_price="999.0000")]}, "지정가보다 높습니다|주문과 모순"),
    ({DAY: [original(), replacement(), raw("0000903", side="매도", filled=1, time_="23:50:00", cntr_time="23:50:01",
                                           price="190.0000")]}, "모순"),               # 무효주문 with a fill
    ({DAY: [original(), replacement(), raw("0000904", side="매도", modified=5, time_="23:55:00",
                                           price="190.0000")]}, "모순"),               # another modified row
    ({DAY: [original(), replacement(), raw("0000905", side="매도", cancelled=1, time_="23:56:00",
                                           status="체결완료", price="190.0000")]}, "모순"),  # 체결완료 but 0 filled
    ({DAY: [original(), replacement(), raw("0000906", side="매도", filled=4, cancelled=1, time_="23:57:00",
                                           cntr_time="23:57:01", status="체결완료", price="190.0000")]}, "모순"),
    ({DAY: [original(), replacement(), raw("0000907", side="매도", cancelled=2, time_="23:58:00",
                                           status="취소완료", price="190.0000")]}, "모순"),  # partial cancel
    ({DAY: [original(), replacement(), raw("0000908", side="매도", cancelled=5, time_="23:58:30",
                                           status="취소완료", price="190.0000")]}, None),   # clean full cancel
    ({DAY: [original(), replacement(), raw("0000909", side="매도", time_="23:59:00",
                                           price="190.0000")]}, None),                    # clean reject
    ({DAY: [original(), replacement(), raw("0000911", side="매도", cancelled=5, time_="23:59:10", status="취소완료",
                                           fill_price="190.0000", cntr_time="23:59:11", price="190.0000")]},
     "서로 맞지 않습니다"),                                                           # cancelled but fill evidence
    ({DAY: [original(), replacement(fill_price="0.0000")]}, "서로 맞지 않습니다|가격"),
    ({DAY: [original(), replacement(fill_price="0.0000")]}, "서로 맞지 않습니다"),
    ({DAY: [original(), replacement(time_="22:00:00")]}, "정확히 1건"),                 # earlier order
    ({DAY: [original(), replacement(), raw("0000901", qty=1, remaining=1, time_="23:10:00", status="접수",
                                           price="190.0000")]}, "잔여"),               # other open order
    ({DAY: [original(), replacement(), raw("0000902", side="매도", filled=5, time_="23:50:00",
                                           cntr_time="23:50:01", status="체결완료", price="190.0000")]},
     None),                                                                             # later sell is not a buy
])
def test_refuses_without_writing(path, tmp_path, days, reason):
    before = snapshot(path)
    if reason is None:
        run(path, days, tmp_path)
        assert read_row(path, CINF_ID)["state"] == "RESOLVED_MANUAL"
        return
    with pytest.raises(ResolveRefused, match=reason):
        run(path, days, tmp_path)
    assert snapshot(path) == before


def test_kst_midnight_ordering_uses_us_trading_day(path, tmp_path):
    # Original at KST 23:50 on DAY; HTS replacement after KST midnight is still on ord_dt=DAY.
    sent = datetime(2026, 10, 29, 23, 50, 0, tzinfo=KST).timestamp()
    db = sqlite3.connect(path)
    db.execute("UPDATE scanner_buy_orders SET sent_at=? WHERE id=?", (sent, CINF_ID))
    db.commit()
    db.close()
    days = {DAY: [original(time_="23:50:00"), replacement(time_="00:20:00", cntr_time="00:20:01")]}
    proof = verify(read_row(path, CINF_ID), FakeEvidence(days), "715")
    assert proof["replacement_gap_seconds"] == 30 * 60
    # A buy at KST 23:40 the same evening is earlier than the original, not a candidate.
    days[DAY].append(raw("0000800", filled=5, time_="23:40:00", cntr_time="23:40:01", status="체결완료"))
    assert verify(read_row(path, CINF_ID), FakeEvidence(days), "715")["replacement_order"] == "*715"
    # Post-midnight original (ord_dt = previous US date) with an evening buy of the same day is refused.
    sent2 = datetime(2026, 10, 30, 0, 30, 0, tzinfo=KST).timestamp()
    db = sqlite3.connect(path)
    db.execute("UPDATE scanner_buy_orders SET sent_at=? WHERE id=?", (sent2, CINF_ID))
    db.commit()
    db.close()
    days2 = {DAY: [original(time_="00:30:00"),
                   raw("0000800", filled=5, time_="23:50:00", cntr_time="23:50:01", status="체결완료",
                       channel="영웅문Global")]}
    with pytest.raises(ResolveRefused, match="정확히 1건"):
        verify(read_row(path, CINF_ID), FakeEvidence(days2), "800")


def test_wrong_suffix_fill_price_and_format(path, tmp_path):
    before = snapshot(path)
    with pytest.raises(ResolveRefused, match="끝자리"):
        run(path, ok_days(), tmp_path, suffix="716")
    with pytest.raises(ResolveRefused, match="체결가"):
        run(path, ok_days(), tmp_path, price="183.46")
    with pytest.raises(ResolveRefused, match="끝 3자리"):
        run(path, ok_days(), tmp_path, suffix="71")
    with pytest.raises(ResolveRefused, match="체결가를 지정"):
        apply(path, FakeEvidence(ok_days()), CINF_ID, "715", None, "CINF", "n", tmp_path / "r")
    assert snapshot(path) == before


def test_only_approved_rows(path, tmp_path):
    before = snapshot(path)
    with pytest.raises(ResolveRefused, match="승인된 정리 대상"):
        run(path, ok_days(), tmp_path, oid="dva", ticker="DVA")
    # Same ticker, suffix and quantity under a different journal id is not approved.
    db = sqlite3.connect(path)
    db.execute("INSERT INTO scanner_buy_orders SELECT 'clone', account_profile, market, currency, scan_result_id,"
               " ticker, name, exchange, quantity, price, state, order_number, broker_state, created_at,"
               " expires_at, sent_at, updated_at, details FROM scanner_buy_orders WHERE id=?", (CINF_ID,))
    db.commit()
    db.close()
    with pytest.raises(ResolveRefused, match="승인된 정리 대상"):
        run(path, ok_days(), tmp_path, oid="clone")
    row = read_row(path, CINF_ID)
    row["quantity"] = 5.5
    with pytest.raises(ResolveRefused, match="승인된 정리 대상"):
        verify(row, FakeEvidence(ok_days()), "715")
    snap = snapshot(path)
    assert [r for r in snap[0] if r[0] != "clone"] == before[0] and snap[1] == before[1]


def test_record_failure_after_commit_is_reported_as_changed(path, tmp_path, monkeypatch):
    real = tool._write_new
    calls = []

    def flaky(p, payload):
        calls.append(p)
        if str(p).endswith("-after.json"):
            raise OSError("disk full")
        return real(p, payload)

    monkeypatch.setattr(tool, "_write_new", flaky)
    with pytest.raises(tool.RecordIncomplete, match="커밋됐지만"):
        run(path, ok_days(), tmp_path)
    assert read_row(path, CINF_ID)["state"] == "RESOLVED_MANUAL"
    assert str(calls[0]).endswith("-before.json") and calls[0].exists()


@pytest.mark.parametrize("field, value", [
    ("cntr_qty", "0,5"), ("cntr_qty", "5.0"), ("cntr_qty", " 5"), ("cntr_qty", "-5"), ("cntr_qty", 5),
    ("ord_qty", "5,"), ("ord_remnq", ""), ("cntr_uv", "183,45"), ("ord_uv", "1.2.3"),
])
def test_malformed_numbers_in_any_row_are_refused(path, tmp_path, field, value):
    before = snapshot(path)
    bad = replacement()
    bad[field] = value
    with pytest.raises(ResolveRefused, match="형식"):
        run(path, {DAY: [original(), bad]}, tmp_path)
    other = raw("0000910", ticker="ZZZZ", side="매도", time_="23:00:00")
    other[field] = value
    with pytest.raises(ResolveRefused, match="형식"):
        run(path, {DAY: [original(), replacement(), other]}, tmp_path)
    assert snapshot(path) == before


@pytest.mark.parametrize("mutate", [
    lambda r: r.pop("cntr_time"), lambda r: r.update(cntr_time=False), lambda r: r.update(cntr_time=None),
    lambda r: r.pop("ord_stat_nm"), lambda r: r.update(comm_ord_tp_nm=1), lambda r: r.update(ord_time="22:30"),
    lambda r: r.update(cntr_qty="\uff15"), lambda r: r.update(ord_uv="18\u0662.2200"),
])
def test_missing_wrong_type_or_non_ascii_fields_are_refused(path, tmp_path, mutate):
    before = snapshot(path)
    for target in ("original", "replacement"):
        o, r = original(), replacement()
        mutate(o if target == "original" else r)
        with pytest.raises(ResolveRefused, match="형식"):
            run(path, {DAY: [o, r]}, tmp_path)
    assert snapshot(path) == before


def test_lookup_failure_and_bad_rows_do_not_write(path, tmp_path):
    before = snapshot(path)
    with pytest.raises(KiwoomError):
        apply(path, FakeEvidence({}, error=KiwoomError("연속조회 응답이 불완전")), CINF_ID, "715", "183.45",
              "CINF", "n", tmp_path / "r")
    bad = replacement()
    bad["crnc_code"] = "KRW"
    with pytest.raises(KiwoomError):
        run(path, {DAY: [original(), bad]}, tmp_path)
    dup = {DAY: [original(), replacement(), replacement()]}
    with pytest.raises(ResolveRefused, match="중복"):
        run(path, dup, tmp_path)
    assert snapshot(path) == before


def test_requires_confirmation_note_and_submitted_state(path, tmp_path):
    with pytest.raises(ResolveRefused, match="종목코드"):
        run(path, ok_days(), tmp_path, ticker="ELV")
    with pytest.raises(ResolveRefused, match="사유"):
        run(path, ok_days(), tmp_path, note=" ")
    with pytest.raises(ResolveRefused, match="찾을 수 없습니다"):
        read_row(path, "missing")
    run(path, ok_days(), tmp_path, clock=lambda: 1.0)
    with pytest.raises(ResolveRefused, match="SUBMITTED"):
        run(path, ok_days(), tmp_path, clock=lambda: 2.0)


@pytest.mark.parametrize("change", [
    "state='UNKNOWN'",
    "broker_state='MODIFIED'",                       # concurrent refresh, state still SUBMITTED
    "details='{\"filled_quantity\": 0, \"remaining_quantity\": 0}'",
    "updated_at=updated_at+1",
])
def test_concurrent_change_after_verify_is_not_overwritten(path, tmp_path, monkeypatch, change):
    real_verify = tool.verify

    def racing_verify(row, evidence, suffix, fill_price=None):
        proof = real_verify(row, evidence, suffix, fill_price)
        db = sqlite3.connect(path)
        db.execute(f"UPDATE scanner_buy_orders SET {change} WHERE id=?", (CINF_ID,))
        db.commit()
        db.close()
        return proof

    monkeypatch.setattr(tool, "verify", racing_verify)
    with pytest.raises(ResolveRefused, match="바뀌었습니다"):
        run(path, ok_days(), tmp_path)
    assert read_row(path, CINF_ID)["state"] != "RESOLVED_MANUAL"


def test_records_are_never_overwritten(path, tmp_path):
    rec = tmp_path / "records"
    rec.mkdir()
    (rec / f"{CINF_ID}-2000000-before.json").write_text("keep", encoding="utf-8")
    with pytest.raises(FileExistsError):
        run(path, ok_days(), tmp_path)
    assert (rec / f"{CINF_ID}-2000000-before.json").read_text(encoding="utf-8") == "keep"
    assert read_row(path, CINF_ID)["state"] == "SUBMITTED"


def test_no_retry_and_no_order_apis():
    source = open("scripts/scanner_resolve_modified.py", encoding="utf-8").read()
    assert "rate_limit_delays=()" in source
    for forbidden in ("KiwoomOrderClient", "buy_us_limit", "sell_us_limit", "cancel", "ust20000",
                      "ust20001", "ust20003", "auto_stop_positions", "ScannerBuyOrders"):
        assert forbidden not in source


def test_fingerprint_binds_apply_to_the_approved_evidence(path, tmp_path):
    before = snapshot(path)
    approved = verify(read_row(path, CINF_ID), FakeEvidence(ok_days()), "715")["fingerprint"]
    # Replacement order number changed (same last 3 digits and price) between check and apply.
    changed = {DAY: [original(), replacement(no="0001715")]}
    with pytest.raises(ResolveRefused, match="지문"):
        run(path, changed, tmp_path, fp=approved)
    # Another same-ticker row appeared.
    extra = ok_days(raw("0000920", side="매도", cancelled=5, time_="23:59:20", status="취소완료", price="190.0000"))
    with pytest.raises(ResolveRefused, match="지문"):
        run(path, extra, tmp_path, fp=approved)
    with pytest.raises(ResolveRefused, match="지문"):
        run(path, ok_days(), tmp_path, fp="")
    assert snapshot(path) == before
    run(path, ok_days(), tmp_path, fp=approved)
    assert read_row(path, CINF_ID)["state"] == "RESOLVED_MANUAL"


@pytest.mark.parametrize("sql", [
    "currency='KRW'", "sent_at=NULL", "price='182,22'", "broker_state='FILLED'",
    "details='{\"filled_quantity\": 5}'", "details='[]'", "details='not json'",
])
def test_contradictory_journal_row_is_refused(path, tmp_path, sql):
    db = sqlite3.connect(path)
    db.execute(f"UPDATE scanner_buy_orders SET {sql} WHERE id=?", (CINF_ID,))
    db.commit()
    db.close()
    before = snapshot(path)
    with pytest.raises(ResolveRefused):
        apply(path, FakeEvidence(ok_days()), CINF_ID, "715", "183.45", "CINF", "n", tmp_path / "r",
              expected_fingerprint="x")
    assert snapshot(path) == before


@pytest.mark.parametrize("change", ["quantity=9", "price='182.23'", "order_number='0000927'", "sent_at=sent_at+1",
                                    "ticker='ELV'", "currency='KRW'"])
def test_any_column_change_after_verify_blocks_update(path, tmp_path, monkeypatch, change):
    real_verify = tool.verify

    def racing_verify(row, evidence, suffix, fill_price=None):
        proof = real_verify(row, evidence, suffix, fill_price)
        db = sqlite3.connect(path)
        db.execute(f"UPDATE scanner_buy_orders SET {change} WHERE id=?", (CINF_ID,))  # updated_at untouched
        db.commit()
        db.close()
        return proof

    fp = verify(read_row(path, CINF_ID), FakeEvidence(ok_days()), "715")["fingerprint"]
    monkeypatch.setattr(tool, "verify", racing_verify)
    with pytest.raises(ResolveRefused, match="바뀌었습니다"):
        run(path, ok_days(), tmp_path, fp=fp)
    assert read_row(path, CINF_ID)["state"] == "SUBMITTED"


@pytest.mark.parametrize("mutate, target", [
    (lambda r: r.update(ord_no=715), "replacement"), (lambda r: r.update(ord_no=" 0000715"), "replacement"),
    (lambda r: r.update(stk_cd="CI NF"), "other"), (lambda r: r.update(cntr_time="99:99:99"), "other"),
    (lambda r: r.update(frgn_trde_tp="시장가"), "replacement"),
])
def test_unidentifiable_or_impossible_rows_are_refused(path, tmp_path, mutate, target):
    o, r = original(), replacement()
    other = raw("0000930", side="매도", filled=5, time_="23:59:30", status="체결완료", price="190.0000")
    mutate({"replacement": r, "other": other}[target])
    before = snapshot(path)
    with pytest.raises(ResolveRefused):
        run(path, {DAY: [o, r, other]}, tmp_path)
    assert snapshot(path) == before


def test_same_ticker_fill_before_order_or_wrong_side_price_is_refused(path, tmp_path):
    late_sell_cheap = raw("0000931", side="매도", filled=5, time_="23:59:30", status="체결완료", price="190.0000",
                          fill_price="189.0000")
    with pytest.raises(ResolveRefused, match="주문과 모순"):
        run(path, ok_days(late_sell_cheap), tmp_path)
    fill_before = raw("0000932", side="매도", filled=5, time_="23:59:30", cntr_time="23:59:00", status="체결완료",
                      price="190.0000")
    with pytest.raises(ResolveRefused, match="주문과 모순"):
        run(path, ok_days(fill_before), tmp_path)


def test_cli_reports_pre_commit_failures_as_refused(path, monkeypatch, capsys):
    monkeypatch.setenv("SCANNER_ORDER_JOURNAL_PATH", str(path))
    monkeypatch.setattr(tool, "_evidence_client", lambda: (_ for _ in ()).throw(ConnectionError("no route")))
    assert tool.main(["check", "--order-id", CINF_ID, "--replacement-suffix", "715"]) == 1
    out = json.loads(capsys.readouterr().err)
    assert out["result"] == "REFUSED" and out["journal_changed"] is False


@pytest.mark.parametrize("mutate", [
    lambda o, r: r.update(acnt_no="OTHER"),
    lambda o, r: r.update(ord_dt=PREV),
    lambda o, r: r.update(inpt_chnl_tp="REST API"),
    lambda o, r: o.update(inpt_chnl_tp="영웅문Global"),
])
def test_round7_contradictions_are_refused(path, tmp_path, mutate):
    o, r = original(), replacement()
    mutate(o, r)
    before = snapshot(path)
    with pytest.raises(ResolveRefused):
        run(path, {DAY: [o, r]}, tmp_path)
    assert snapshot(path) == before


def test_account_change_after_approval_breaks_fingerprint(path, tmp_path):
    fp = verify(read_row(path, CINF_ID), FakeEvidence(ok_days()), "715")["fingerprint"]
    o, r = original(), replacement()
    o["acnt_no"] = r["acnt_no"] = "OTHER"
    with pytest.raises(ResolveRefused, match="지문"):
        run(path, {DAY: [o, r]}, tmp_path, fp=fp)


def test_zero_limit_sell_is_refused(path, tmp_path):
    zero = raw("0000940", side="매도", filled=5, time_="23:59:40", status="체결완료", price="0", fill_price="190.0000")
    with pytest.raises(ResolveRefused, match="지정가가 0"):
        run(path, ok_days(zero), tmp_path)


def test_row_after_standard_refresh_is_accepted(path, tmp_path):
    db = sqlite3.connect(path)
    db.execute("UPDATE scanner_buy_orders SET broker_state='MODIFIED', details=? WHERE id=?",
               (json.dumps({"filled_quantity": 0, "remaining_quantity": 0}), CINF_ID))
    db.commit()
    db.close()
    run(path, ok_days(), tmp_path)
    assert read_row(path, CINF_ID)["state"] == "RESOLVED_MANUAL"


def test_cli_output_failure_after_commit_reports_changed(path, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SCANNER_ORDER_JOURNAL_PATH", str(path))
    monkeypatch.setattr(tool, "_evidence_client", lambda: FakeEvidence(ok_days()))
    fp = verify(read_row(path, CINF_ID), FakeEvidence(ok_days()), "715")["fingerprint"]
    real_dumps = json.dumps

    def failing_dumps(obj, *a, **k):
        if isinstance(obj, dict) and obj.get("result") == "RESOLVED":
            raise OSError("stdout closed")
        return real_dumps(obj, *a, **k)

    monkeypatch.setattr(tool.json, "dumps", failing_dumps)
    code = tool.main(["apply", "--order-id", CINF_ID, "--replacement-suffix", "715", "--replacement-fill-price",
                      "183.45", "--evidence-fingerprint", fp, "--confirm-ticker", "CINF", "--note", "n",
                      "--record-dir", str(tmp_path / "rec")])
    monkeypatch.setattr(tool.json, "dumps", real_dumps)
    assert code == 3
    assert json.loads(capsys.readouterr().err)["journal_changed"] is True
    assert read_row(path, CINF_ID)["state"] == "RESOLVED_MANUAL"


def test_rows_without_account_field_like_production_are_accepted(path, tmp_path):
    # The production ust21150 rows carry no acnt_no field; the account comes from the account1 token.
    o, r = original(), replacement()
    o.pop("acnt_no")
    r.pop("acnt_no")
    run(path, {DAY: [o, r]}, tmp_path)
    assert read_row(path, CINF_ID)["state"] == "RESOLVED_MANUAL"


@pytest.mark.parametrize("values", [("", ""), ("  ", "  "), (False, 0), (None, "SECRET"), ("SECRET", "OTHER")])
def test_missing_or_invalid_account_ids_are_refused(path, tmp_path, values):
    o, r = original(), replacement()
    for row, value in zip((o, r), values):
        if value is None:
            row.pop("acnt_no")
        else:
            row["acnt_no"] = value
    with pytest.raises(ResolveRefused, match="계좌"):
        run(path, {DAY: [o, r]}, tmp_path)
    assert read_row(path, CINF_ID)["state"] == "SUBMITTED"


def test_flush_failure_after_commit_reports_changed(path, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SCANNER_ORDER_JOURNAL_PATH", str(path))
    monkeypatch.setattr(tool, "_evidence_client", lambda: FakeEvidence(ok_days()))
    fp = verify(read_row(path, CINF_ID), FakeEvidence(ok_days()), "715")["fingerprint"]

    class BrokenStdout:
        def write(self, text):
            return len(text)

        def flush(self):
            raise BrokenPipeError("pipe closed")

    monkeypatch.setattr(tool.sys, "stdout", BrokenStdout())
    code = tool.main(["apply", "--order-id", CINF_ID, "--replacement-suffix", "715", "--replacement-fill-price",
                      "183.45", "--evidence-fingerprint", fp, "--confirm-ticker", "CINF", "--note", "n",
                      "--record-dir", str(tmp_path / "rec")])
    assert code == 3
    assert json.loads(capsys.readouterr().err)["journal_changed"] is True
