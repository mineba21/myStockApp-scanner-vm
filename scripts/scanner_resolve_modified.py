"""일회성 도구: 영웅문에서 정정되어 정정 주문으로 전량 체결된 Scanner 매수 행을 정리한다.

2026-12 운영 저널의 CINF·ELV 두 건(account1, `state=SUBMITTED`)만을 위한 도구다(`APPROVED_ROWS`).
원주문은 키움에서 `무효주문`(정정 수량 = 주문 수량, 체결 0, 잔여 0)으로 남고, 같은 미국 거래일에
영웅문Global 정정 주문이 전량 체결됐다. 표준 refresh는 `broker_state=MODIFIED`만 기록해
미확정(`scanner_in_flight`)이 풀리지 않는다.

범용 정정 추적·자동 복구·재시도를 하지 않는다. 주문·취소 API를 부르지 않는다. 포지션 테이블은 건드리지 않는다.

- `check`: 저널을 읽기 전용으로 열고 키움 주문내역(ust21150)을 조회해 증거만 출력한다.
- `apply`: 같은 조회·대조를 한 번 더 하고 모두 일치할 때만 지정한 행 하나를
  `SUBMITTED → RESOLVED_MANUAL`로 바꾼다. UPDATE는 검증에 쓴 행 내용(상태·broker_state·details·updated_at)이
  그대로일 때만 적용된다. 변경 전 증거와 변경 후 기록을 각각 새 파일로 남긴다(덮어쓰지 않는다).

조회 실패·불완전 응답·HTTP 429·상태 불일치는 모두 변경 없이 종료한다(fail closed, 재시도 없음).
주문번호는 끝 3자리만 출력한다.

    ( set -a; . ./.env; set +a; .venv/bin/python -m scripts.scanner_resolve_modified check \
        --order-id <journal id> --replacement-suffix <정정 주문번호 끝 3자리> )
    ( set -a; . ./.env; set +a; .venv/bin/python -m scripts.scanner_resolve_modified apply \
        --order-id <journal id> --replacement-suffix <끝 3자리> --replacement-fill-price <check의 체결가> \
        --confirm-ticker <종목> --note "<사유>" )
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo

from trading.kiwoom_execution_evidence import ExecutionEvidence, amount, order_number, quantity
from trading.kiwoom_readonly import KiwoomError

KST = ZoneInfo("Asia/Seoul")
# 승인된 두 건만 처리한다: 저널 id → (종목, 원주문번호 끝 3자리, 수량).
APPROVED_ROWS = {
    "97123c2ce38f4088921af5cc48fc6ee0": ("CINF", "926", 5),
    "4d935110c3f844df8a877c96dc6e6fa6": ("ELV", "066", 22),
}
# 정정 주문은 원주문 이후 이 시간 안에 영웅문에서 접수돼야 한다.
MAX_REPLACEMENT_GAP_SECONDS = 3600
REPLACEMENT_CHANNEL = "영웅문Global"
ORIGINAL_CHANNEL = "REST API"
RAW_KEYS = ("stk_cd", "slby_tp_nm", "crnc_code", "ord_qty", "cntr_qty", "ord_remnq", "cncl_qty",
            "mdfy_qty", "ord_uv", "cntr_uv", "ord_time", "cntr_time", "ord_stat_nm", "comm_ord_tp_nm",
            "inpt_chnl_tp", "frgn_trde_tp")
DEFAULT_RECORD_DIR = Path.home() / ".mystockapp" / "scanner_resolve_modified"


class ResolveRefused(Exception):
    """증거가 하나라도 맞지 않는다. 저널은 바뀌지 않았다."""


class RecordIncomplete(Exception):
    """저널 변경은 커밋됐지만 변경 후 기록을 남기지 못했다. 변경 전 증거 파일은 남아 있다."""


def _mask(number) -> str:
    return "*" + str(number)[-3:]


def _raw(row) -> dict:
    return {k: row.get(k) for k in RAW_KEYS}


def _price(value) -> Decimal:
    try:
        result = Decimal(str(value).strip())
    except (InvalidOperation, AttributeError) as exc:
        raise ResolveRefused("가격 형식이 올바르지 않습니다.") from exc
    if not result.is_finite() or result <= 0:
        raise ResolveRefused("가격은 0보다 커야 합니다.")
    return result


def read_row(path, order_id) -> dict:
    """저널을 읽기 전용으로 연다. 테이블·인덱스를 만들지 않는다."""
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        row = db.execute("SELECT * FROM scanner_buy_orders WHERE id=?", (order_id,)).fetchone()
    except sqlite3.Error as exc:
        raise ResolveRefused("Scanner 매수 저널을 읽을 수 없습니다.") from exc
    finally:
        db.close()
    if row is None:
        raise ResolveRefused("주문 기록을 찾을 수 없습니다.")
    return dict(row)


_ABSENT = object()
QTY_FIELDS = ("ord_qty", "cntr_qty", "ord_remnq", "cncl_qty", "mdfy_qty")
_QTY_RE = re.compile(r"[0-9]{1,15}")
_PRICE_RE = re.compile(r"[0-9]{1,9}(\.[0-9]{1,6})?")
_TIME_RE = re.compile(r"[0-9]{2}:[0-9]{2}:[0-9]{2}")
TEXT_FIELDS = ("ord_no", "stk_cd", "slby_tp_nm", "crnc_code", "ord_stat_nm", "comm_ord_tp_nm", "ord_time", "cntr_time",
               "frgn_trde_tp")
_ORD_NO_RE = re.compile(r"[0-9]{1,10}")
_TICKER_RE = re.compile(r"[A-Z0-9.]{1,12}")


def _strict_row(raw) -> None:
    """원본 수량·가격 문자열 형식을 변환 전에 검사한다. 쉼표·부호·공백·소수 수량은 손상된 응답이다."""
    for key in QTY_FIELDS:
        value = raw.get(key)
        if not isinstance(value, str) or not _QTY_RE.fullmatch(value):
            raise ResolveRefused(f"주문 수량 필드 형식이 올바르지 않습니다 ({key}).")
    for key in ("ord_uv", "cntr_uv"):
        value = raw.get(key)
        if not isinstance(value, str) or not _PRICE_RE.fullmatch(value):
            raise ResolveRefused(f"주문 가격 필드 형식이 올바르지 않습니다 ({key}).")
    # 필드 누락·잘못된 타입은 "값 없음"으로 보지 않는다.
    for key in TEXT_FIELDS:
        if key not in raw or not isinstance(raw[key], str):
            raise ResolveRefused(f"주문 필드가 없거나 형식이 올바르지 않습니다 ({key}).")
    if not _TIME_RE.fullmatch(raw["ord_time"]) or not (raw["cntr_time"] == "" or _TIME_RE.fullmatch(raw["cntr_time"])):
        raise ResolveRefused("주문·체결 시각 형식이 올바르지 않습니다.")
    _clock(raw["ord_time"])
    if raw["cntr_time"]:
        _clock(raw["cntr_time"])
    # 어느 종목·주문인지 판별할 수 없는 행은 "다른 종목"으로 보지 않는다.
    if not _ORD_NO_RE.fullmatch(raw["ord_no"]) or not _TICKER_RE.fullmatch(raw["stk_cd"]):
        raise ResolveRefused("주문번호·종목코드 형식이 올바르지 않습니다.")


def fingerprint(order_id, day, same_ticker_raw) -> str:
    """승인 대상 증거의 지문: 저널 id, 거래일, 같은 종목 원본 행 전체. 계좌번호는 출력하지 않지만 지문에는 포함한다."""
    rows = sorted((dict(raw) for raw in same_ticker_raw), key=lambda r: r["ord_no"])
    payload = json.dumps({"id": order_id, "day": day, "rows": rows}, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:20]


def _fill_evidence_consistent(raw) -> bool:
    """체결 수량과 체결가·체결 시각이 서로 맞는지: 체결 0이면 체결가 0·시각 없음, 체결 있으면 둘 다 있음."""
    if int(raw["cntr_qty"]) == 0:
        return Decimal(raw["cntr_uv"]) == 0 and raw["cntr_time"] == ""
    return Decimal(raw["cntr_uv"]) > 0 and raw["cntr_time"] != ""


def _clock(value) -> str:
    try:
        return datetime.strptime(str(value or "").strip(), "%H:%M:%S").strftime("%H:%M:%S")
    except ValueError as exc:
        raise ResolveRefused("주문·체결 시각 형식이 올바르지 않습니다.") from exc


def _absolute_time(day, ord_time) -> float:
    """ord_dt는 미국 거래일, ord_time은 KST다. 미국 정규장(KST 22:30~06:00)의 KST 자정 이후 행은
    ord_dt 다음 날짜다. 같은 거래일의 행을 같은 기준으로 비교하려고 KST 정오 이전 시각은 하루 뒤로 본다."""
    try:
        at = datetime.strptime(day + " " + ord_time, "%Y%m%d %H:%M:%S").replace(tzinfo=KST)
    except (ValueError, TypeError) as exc:
        raise KiwoomError("주문 시각을 확인할 수 없습니다.") from exc
    if at.hour < 12:
        at += timedelta(days=1)
    return at.timestamp()


def _day_rows(evidence, day):
    raw_rows = evidence.rows("ust21150", {"ord_dt": day, "query_tp": "1", "slby_tp": "0", "stex_tp": "",
                                          "stk_cd": "", "oppo_trde_tp": "%", "fr_ord_no": ""})
    # 그날의 모든 행을 정규화한다. 하나라도 해석할 수 없으면 조회 실패다.
    rows = []
    for raw in raw_rows:
        _strict_row(raw)
        # 행이 거래일을 명시하면 조회일과 같아야 한다.
        if "ord_dt" in raw and raw["ord_dt"] != day:
            raise ResolveRefused("주문 행의 거래일이 조회일과 다릅니다.")
        n = ExecutionEvidence.normalize(raw, day)
        rows.append((raw, {**n, "at": _absolute_time(day, raw.get("ord_time"))}))
    numbers = [n["order_number"] for _, n in rows]
    if len(numbers) != len(set(numbers)):
        raise ResolveRefused("주문번호가 중복되어 고유 대조할 수 없습니다.")
    return rows


def verify(row: dict, evidence, replacement_suffix: str, replacement_fill_price=None) -> dict:
    """키움 주문내역을 새로 조회해 원주문 → 정정 주문 → 전량 체결을 한 응답 안에서 확인한다. 쓰지 않는다."""
    suffix = str(replacement_suffix or "").strip()
    if len(suffix) != 3 or not suffix.isdigit():
        raise ResolveRefused("정정 주문번호 끝 3자리를 숫자로 지정하세요.")
    if (row["account_profile"] != "account1" or row["market"] != "US" or row["state"] != "SUBMITTED"
            or not row["order_number"]):
        raise ResolveRefused("account1 미국 SUBMITTED 주문만 정리할 수 있습니다.")
    details = _details(row)
    if (row["currency"] != "USD" or not isinstance(row["sent_at"], (int, float)) or not isinstance(row["price"], str)
            or not _PRICE_RE.fullmatch(row["price"]) or Decimal(row["price"]) <= 0
            or row["broker_state"] not in (None, "OPEN", "MODIFIED")
            or details.get("filled_quantity") not in (None, 0)):
        raise ResolveRefused("저널 행의 통화·전송 시각·가격·기존 체결 증거가 정리 조건과 다릅니다.")
    original_number = order_number(row["order_number"])
    qty = row["quantity"]
    if type(qty) is not int or APPROVED_ROWS.get(row["id"]) != (row["ticker"], original_number[-3:], qty):
        raise ResolveRefused("승인된 정리 대상(CINF·ELV 두 건)이 아닙니다.")
    sent_at = row["sent_at"]
    sent_kst = datetime.fromtimestamp(sent_at, KST)
    days = {(sent_kst - timedelta(days=offset)).strftime("%Y%m%d") for offset in (0, 1)}
    found = []
    for day in sorted(days):
        rows = _day_rows(evidence, day)
        found += [(day, rows, raw, n) for raw, n in rows if n["order_number"] == original_number]
    if len(found) != 1:
        raise ResolveRefused(f"원주문이 조회일 전체에서 정확히 1건이 아닙니다 ({len(found)}건).")
    day, rows, o_raw, o = found[0]
    # 원주문 신원: 이 응답 안에서 종목·방향·수량·지정가·시각·채널·원본 상태를 모두 대조한다.
    if not (o["ticker"] == row["ticker"] and o["side"] == "BUY" and o["quantity"] == qty
            and amount(o["price"]) == amount(row["price"]) and sent_at - 1 <= o["at"] <= sent_at + 120
            and o_raw.get("comm_ord_tp_nm") == ORIGINAL_CHANNEL and o_raw.get("inpt_chnl_tp") == ORIGINAL_CHANNEL):
        raise ResolveRefused("원주문의 종목·방향·수량·지정가·시각·채널이 저널과 다릅니다.")
    if not (o_raw.get("ord_stat_nm") == "무효주문" and o["state"] == "MODIFIED"
            and quantity(o_raw.get("ord_qty")) == qty and quantity(o_raw.get("mdfy_qty")) == qty
            and quantity(o_raw.get("cntr_qty")) == 0 and quantity(o_raw.get("ord_remnq")) == 0
            and quantity(o_raw.get("cncl_qty")) == 0):
        raise ResolveRefused("원주문이 정정 수량 전량·체결 0·잔여 0·취소 0의 무효주문이 아닙니다.")
    same_ticker_raw = [raw for raw, n in rows if n["ticker"] == row["ticker"]]
    # 같은 종목의 모든 행(원주문·정정 주문 포함)은 체결 수량과 체결가·체결 시각이 서로 맞아야 한다.
    if not all(_fill_evidence_consistent(raw) for raw in same_ticker_raw):
        raise ResolveRefused("같은 종목 주문의 체결 수량과 체결가·체결 시각이 서로 맞지 않습니다.")
    same_ticker = [(raw, n) for raw, n in rows if n["ticker"] == row["ticker"]]
    # 운영 ust21150 응답에는 계좌 필드가 없다(계좌는 account1 토큰·요청으로 정해진다). 어느 행에든 계좌 필드가
    # 있으면 모든 행에 비어 있지 않은 같은 문자열이어야 한다.
    accounts = {raw.get("acnt_no", _ABSENT) for raw, _ in same_ticker}
    if accounts != {_ABSENT} and (len(accounts) != 1
                                  or any(not isinstance(a, str) or not a.strip() for a in accounts)):
        raise ResolveRefused("같은 종목 주문의 계좌 식별값이 서로 다릅니다.")
    for raw, n in same_ticker:
        if raw["frgn_trde_tp"] != "지정가" or Decimal(raw["ord_uv"]) <= 0:
            raise ResolveRefused("같은 종목에 지정가가 아니거나 지정가가 0인 주문이 있습니다.")
        if n["filled_quantity"]:
            filled = _absolute_time(day, raw["cntr_time"])
            price, limit = Decimal(raw["cntr_uv"]), Decimal(raw["ord_uv"])
            if filled < n["at"] or (price > limit if n["side"] == "BUY" else price < limit):
                raise ResolveRefused("같은 종목 체결의 시각·가격이 주문과 모순됩니다.")
    if any(n["remaining_quantity"] > 0 or n["state"] in ("OPEN", "PARTIAL", "UNKNOWN") for _, n in same_ticker):
        raise ResolveRefused("같은 거래일 같은 종목에 잔여·미확정 주문이 있습니다.")
    # 원주문 밖의 같은 종목 행은 모순 없이 끝난 상태여야 한다: 전량 체결, 또는 체결 0인 취소·거부.
    for raw, n in same_ticker:
        if n["order_number"] == original_number:
            continue
        q, f, rem, c, m = (quantity(raw.get(k)) for k in ("ord_qty", "cntr_qty", "ord_remnq", "cncl_qty", "mdfy_qty"))
        status = raw.get("ord_stat_nm")
        # 원본 상태명과 체결·잔여·취소·정정 수량을 함께 대조한다. 정규화 결과만 보지 않는다.
        clean = rem == 0 and m == 0 and (
            (status == "체결완료" and f == q and c == 0)              # 전량 체결
            or (status in ("취소완료", "무효주문") and f == 0 and c == q)  # 전량 취소
            or (status == "무효주문" and f == 0 and c == 0))           # 체결 없는 거부
        if not clean:
            raise ResolveRefused("같은 거래일 같은 종목에 상태와 수량이 모순되는 주문이 있습니다.")
    # 원주문 이후 같은 종목 매수는 수량과 상관없이 모두 후보다. 정확히 1건이어야 한다.
    later_buys = [(raw, n) for raw, n in same_ticker
                  if n["order_number"] != original_number and n["side"] == "BUY" and n["at"] >= o["at"]]
    if len(later_buys) != 1:
        raise ResolveRefused(f"원주문 이후 같은 종목 매수가 정확히 1건이 아닙니다 ({len(later_buys)}건).")
    r_raw, r = later_buys[0]
    if r["order_number"][-3:] != suffix:
        raise ResolveRefused("지정한 정정 주문번호 끝자리가 키움 주문내역과 다릅니다.")
    if not (r["quantity"] == qty and r["at"] - o["at"] <= MAX_REPLACEMENT_GAP_SECONDS
            and r_raw.get("comm_ord_tp_nm") == REPLACEMENT_CHANNEL and r_raw.get("inpt_chnl_tp") == REPLACEMENT_CHANNEL):
        raise ResolveRefused("정정 주문의 수량·접수 시각·채널이 정정 조건과 다릅니다.")
    fill_price = _price(r_raw.get("cntr_uv"))
    if not (r_raw.get("ord_stat_nm") == "체결완료" and r["state"] == "FILLED" and r["filled_quantity"] == qty
            and r["remaining_quantity"] == 0 and quantity(r_raw.get("mdfy_qty")) == 0
            and quantity(r_raw.get("cncl_qty")) == 0):
        raise ResolveRefused("정정 주문이 전량 체결·잔여 0으로 끝나지 않았습니다.")
    filled_at = _absolute_time(day, _clock(r_raw.get("cntr_time")))
    if not r["at"] <= filled_at <= o["at"] + MAX_REPLACEMENT_GAP_SECONDS:
        raise ResolveRefused("정정 주문 체결 시각이 접수 시각 이후·원주문 1시간 이내가 아닙니다.")
    if fill_price > amount(r["price"]):
        raise ResolveRefused("매수 체결가가 정정 주문 지정가보다 높습니다.")
    if replacement_fill_price is not None and fill_price != _price(replacement_fill_price):
        raise ResolveRefused("정정 주문 체결가가 승인 때 확인한 값과 다릅니다.")
    if o["filled_quantity"] + r["filled_quantity"] != qty:
        raise ResolveRefused("원주문과 정정 주문의 체결 합계가 저널 수량과 다릅니다.")
    return {
        "fingerprint": fingerprint(row["id"], day, [raw for raw, _ in same_ticker]),
        "same_ticker_raw": [{**_raw(raw), "ord_no": _mask(raw["ord_no"])} for raw, _ in same_ticker],
        "journal_id": row["id"], "ticker": row["ticker"], "quantity": qty, "journal_price": row["price"],
        "order_date": day, "original_order": _mask(original_number), "original_state": o["state"],
        "replacement_order": _mask(r["order_number"]), "replacement_state": r["state"],
        "replacement_filled_quantity": r["filled_quantity"], "replacement_order_price": r["price"],
        "replacement_fill_price": str(fill_price), "replacement_channel": r_raw.get("comm_ord_tp_nm"),
        "replacement_gap_seconds": int(r["at"] - o["at"]), "replacement_filled_at": filled_at, "filled_total": o["filled_quantity"] + r["filled_quantity"],
        "same_ticker_rows": len(same_ticker), "raw_original": _raw(o_raw), "raw_replacement": _raw(r_raw),
    }


def _details(row) -> dict:
    try:
        details = json.loads(row["details"])
    except (TypeError, ValueError) as exc:
        raise ResolveRefused("저널 details를 해석할 수 없습니다.") from exc
    if not isinstance(details, dict):
        raise ResolveRefused("저널 details가 객체가 아닙니다.")
    return details


def _write_new(path: Path, payload) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    # 새 파일 이름이 디렉터리에 기록됐는지도 디스크에 반영한다.
    dir_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def apply(path, evidence, order_id: str, replacement_suffix: str, replacement_fill_price, confirm_ticker: str,
          note: str, record_dir: Path, clock=time.time, *, expected_fingerprint=None) -> dict:
    before = read_row(path, order_id)
    if str(confirm_ticker or "").strip().upper() != before["ticker"]:
        raise ResolveRefused("확인용 종목코드가 일치하지 않습니다.")
    if not str(note or "").strip():
        raise ResolveRefused("정리 사유(note)를 적어야 합니다.")
    if replacement_fill_price is None:
        raise ResolveRefused("check에서 확인한 정정 주문 체결가를 지정해야 합니다.")
    proof = verify(before, evidence, replacement_suffix, replacement_fill_price)
    if proof["fingerprint"] != str(expected_fingerprint or "").strip():
        raise ResolveRefused("키움 주문내역이 check(승인) 때와 다릅니다 (지문 불일치).")
    checked_at = clock()
    record_dir = Path(record_dir)
    record_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    stem = f"{order_id}-{int(checked_at * 1000)}"
    before_record = record_dir / f"{stem}-before.json"
    _write_new(before_record, {"action": "resolve_modified", "checked_at": checked_at,
                               "note": str(note)[:200], "before": before, "evidence": proof})
    details = {**_details(before),
               "resolved_from": "SUBMITTED", "resolved_note": str(note)[:200],
               "resolved_by": "scripts.scanner_resolve_modified", "resolved_at": checked_at,
               "filled_quantity": 0, "remaining_quantity": 0, "checked_at": checked_at,
               "modified_replacement": {k: proof[k] for k in (
                   "order_date", "replacement_order", "replacement_state", "replacement_filled_quantity",
                   "replacement_order_price", "replacement_fill_price", "replacement_channel")},
               "resolve_record": str(before_record)}
    db = sqlite3.connect(f"file:{path}?mode=rw", uri=True, timeout=15)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA synchronous=FULL")
        # 검증에 쓴 행의 모든 열이 그대로일 때만 바꾼다. 어느 열이든 바뀌었으면 0행이다.
        columns = [c for c in before if c != "id"]
        cursor = db.execute(
            "UPDATE scanner_buy_orders SET state='RESOLVED_MANUAL', broker_state='MODIFIED', updated_at=?, details=? "
            "WHERE id=? AND " + " AND ".join(f'"{c}" IS ?' for c in columns),
            (checked_at, json.dumps(details, ensure_ascii=False), order_id, *[before[c] for c in columns]))
        if cursor.rowcount != 1:
            db.rollback()
            raise ResolveRefused("검증 뒤 주문 기록이 바뀌었습니다. 저널은 바뀌지 않았습니다.")
        db.commit()
    finally:
        db.close()
    # 여기부터는 저널 변경이 이미 커밋된 상태다. 기록 실패는 "변경 안 됨"으로 보고하지 않는다.
    after_record = record_dir / f"{stem}-after.json"
    try:
        after = read_row(path, order_id)
        _write_new(after_record, {"action": "resolve_modified", "checked_at": checked_at,
                                  "before_record": str(before_record), "after": after})
    except Exception as exc:
        raise RecordIncomplete(f"저널 변경은 커밋됐지만 변경 후 기록을 남기지 못했습니다: {type(exc).__name__}. "
                               f"변경 전 증거: {before_record}") from exc
    return {"before": before, "after": after, "evidence": proof,
            "records": [str(before_record), str(after_record)]}


def _summary(row) -> dict:
    try:
        d = json.loads(row["details"])
    except (TypeError, ValueError):
        d = {}
    d = d if isinstance(d, dict) else {}
    return {"state": row["state"], "broker_state": row["broker_state"],
            "filled": d.get("filled_quantity"), "remaining": d.get("remaining_quantity")}


def _evidence_client():
    from scripts.auto_stop_readonly_probe import _client
    client, token = _client("account1")
    # 일회성 도구: HTTP 429도 재시도하지 않고 실패로 끝낸다.
    return ExecutionEvidence(client, token, account="account1", rate_limit_delays=())


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("check", "apply"):
        p = sub.add_parser(name)
        p.add_argument("--order-id", required=True)
        p.add_argument("--replacement-suffix", required=True)
        if name == "apply":
            p.add_argument("--replacement-fill-price", required=True)
            p.add_argument("--evidence-fingerprint", required=True)
            p.add_argument("--confirm-ticker", required=True)
            p.add_argument("--note", required=True)
            p.add_argument("--record-dir", default=str(DEFAULT_RECORD_DIR))
    args = parser.parse_args(argv)
    path = os.environ.get("SCANNER_ORDER_JOURNAL_PATH")
    if not path or not Path(path).is_file():
        print("SCANNER_ORDER_JOURNAL_PATH 저널 파일이 없습니다.", file=sys.stderr)
        return 2
    committed = False
    try:
        row = read_row(path, args.order_id)
        evidence = _evidence_client()
        if args.cmd == "check":
            proof = verify(row, evidence, args.replacement_suffix)
            print(json.dumps({"result": "MATCHED", "journal": _summary(row), "evidence": proof},
                             ensure_ascii=False, indent=2))
        else:
            out = apply(path, evidence, args.order_id, args.replacement_suffix, args.replacement_fill_price,
                        args.confirm_ticker, args.note, Path(args.record_dir),
                        expected_fingerprint=args.evidence_fingerprint)
            committed = True
            print(json.dumps({"result": "RESOLVED", "before": _summary(out["before"]),
                              "after": _summary(out["after"]), "evidence": out["evidence"],
                              "records": out["records"]}, ensure_ascii=False, indent=2))
            sys.stdout.flush()
    except RecordIncomplete as exc:
        print(json.dumps({"result": "RESOLVED_RECORD_INCOMPLETE", "reason": str(exc), "journal_changed": True},
                         ensure_ascii=False), file=sys.stderr)
        return 3
    except Exception as exc:
        if committed:  # 커밋 뒤 출력 실패: 변경 없음으로 보고하지 않는다.
            print(json.dumps({"result": "RESOLVED_RECORD_INCOMPLETE", "reason": f"{type(exc).__name__}: {exc}",
                              "journal_changed": True}, ensure_ascii=False), file=sys.stderr)
            return 3
        # 커밋 전 단계의 모든 실패(조회·DB 잠금·파일 생성 포함): 저널은 바뀌지 않았다.
        print(json.dumps({"result": "REFUSED", "reason": f"{type(exc).__name__}: {exc}", "journal_changed": False},
                         ensure_ascii=False), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
