"""일회성 도구: 영웅문에서 정정되어 정정 주문으로 전량 체결된 Scanner 매수 행 하나를 정리한다.

2026-12 운영 저널의 CINF·ELV 두 건(account1, `state=SUBMITTED`)을 위한 도구다. 원주문은 키움에서
`무효주문`(정정 수량 = 주문 수량, 체결 0, 잔여 0)으로 남고, 같은 날 정정 주문이 전량 체결됐다. 표준
refresh는 `broker_state=MODIFIED`만 기록하고 미확정(`scanner_in_flight`)이 풀리지 않는다.

이 도구는 범용 정정 추적·자동 복구·재시도를 하지 않는다. 주문·취소 API를 부르지 않는다.

- `check`: 키움 주문내역(ust21150)을 다시 조회해 증거만 출력한다. 저널에 쓰지 않는다.
- `apply`: `check`와 같은 조회·대조를 다시 하고 모두 일치할 때만 지정한 행 하나를
  `SUBMITTED → RESOLVED_MANUAL`로 조건부 UPDATE한다. 증거와 변경 전후 기록을 파일로 남긴다.

조회 실패·불완전 응답·상태 불일치는 모두 변경 없이 종료한다(fail closed). 포지션 테이블은 건드리지 않는다.
주문번호는 끝 3자리만 출력한다.

    ( set -a; . ./.env; set +a; .venv/bin/python -m scripts.scanner_resolve_modified check \
        --order-id <journal id> --replacement-suffix <정정 주문번호 끝 3자리> )
    ( set -a; . ./.env; set +a; .venv/bin/python -m scripts.scanner_resolve_modified apply \
        --order-id <journal id> --replacement-suffix <끝 3자리> --confirm-ticker <종목> --note "<사유>" )
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

from trading.kiwoom_execution_evidence import ExecutionEvidence, order_number, quantity
from trading.kiwoom_readonly import KiwoomError
from trading.scanner_buy_orders import ScannerBuyBlocked, ScannerBuyOrders

RAW_KEYS = ("stk_cd", "slby_tp_nm", "crnc_code", "ord_qty", "cntr_qty", "ord_remnq", "cncl_qty",
            "mdfy_qty", "ord_uv", "cntr_uv", "ord_time", "cntr_time", "ord_stat_nm", "comm_ord_tp_nm",
            "inpt_chnl_tp", "frgn_trde_tp")
DEFAULT_RECORD_DIR = Path.home() / ".mystockapp" / "scanner_resolve_modified"


class ResolveRefused(Exception):
    """증거가 하나라도 맞지 않는다. 저널은 바뀌지 않았다."""


def _mask(number) -> str:
    return "*" + str(number)[-3:]


def _no_broker(_market):
    raise ScannerBuyBlocked("이 도구는 주문 어댑터를 사용하지 않습니다.")


def _raw(row) -> dict:
    return {k: row.get(k) for k in RAW_KEYS}


def verify(store: ScannerBuyOrders, evidence: ExecutionEvidence, order_id: str, replacement_suffix: str) -> dict:
    """키움 주문내역을 새로 조회해 원주문 → 정정 주문 → 전량 체결을 확인한다. 쓰지 않는다."""
    suffix = str(replacement_suffix or "").strip()
    if len(suffix) != 3 or not suffix.isdigit():
        raise ResolveRefused("정정 주문번호 끝 3자리를 숫자로 지정하세요.")
    row = store.status(order_id)
    if (row["account_profile"] != "account1" or row["market"] != "US" or row["state"] != "SUBMITTED"
            or not row["order_number"]):
        raise ResolveRefused("account1 미국 SUBMITTED 주문만 정리할 수 있습니다.")
    intent = {"id": row["id"], "order_number": row["order_number"], "ticker": row["ticker"], "side": "BUY",
              "quantity": row["quantity"], "price": row["price"], "created_at": row["created_at"],
              "sent_at": row["sent_at"]}
    # lookup은 그날 전체 주문내역을 정규화·중복 검사하고 원주문의 종목·방향·수량·지정가·시각을 대조한다.
    original = evidence.lookup(intent)
    if original is None:
        raise ResolveRefused("키움 주문내역에서 원주문을 고유하게 찾지 못했습니다.")
    if (original["state"] != "MODIFIED" or original["filled_quantity"] != 0
            or original["remaining_quantity"] != 0):
        raise ResolveRefused(f"원주문이 체결 0·잔여 0의 정정 상태가 아닙니다 ({original['state']}).")
    day = original["order_date"]
    raw_rows = evidence.rows("ust21150", {"ord_dt": day, "query_tp": "1", "slby_tp": "0", "stex_tp": "",
                                          "stk_cd": "", "oppo_trde_tp": "%", "fr_ord_no": ""})
    # 그날의 모든 행을 다시 정규화한다. 하나라도 해석할 수 없으면 조회 실패다.
    rows = [(raw, ExecutionEvidence.normalize(raw, day)) for raw in raw_rows]
    numbers = [n["order_number"] for _, n in rows]
    if len(numbers) != len(set(numbers)):
        raise ResolveRefused("주문번호가 중복되어 고유 대조할 수 없습니다.")
    original_number = order_number(row["order_number"])
    original_raw = [raw for raw, n in rows if n["order_number"] == original_number]
    if len(original_raw) != 1:
        raise ResolveRefused("원주문 원본 행이 정확히 1건이 아닙니다.")
    o = original_raw[0]
    qty = row["quantity"]
    if not (quantity(o.get("ord_qty")) == qty and quantity(o.get("mdfy_qty")) == qty
            and quantity(o.get("cntr_qty")) == 0 and quantity(o.get("ord_remnq")) == 0
            and quantity(o.get("cncl_qty")) == 0):
        raise ResolveRefused("원주문의 정정 수량이 주문 수량 전체가 아니거나 체결·잔여·취소 수량이 있습니다.")
    original_at = next(n["ordered_at"] for _, n in rows if n["order_number"] == original_number)
    same_ticker = [(raw, n) for raw, n in rows if n["ticker"] == row["ticker"]]
    open_rows = [n for _, n in same_ticker if n["remaining_quantity"] > 0
                 or n["state"] in ("OPEN", "PARTIAL", "UNKNOWN")]
    if open_rows:
        raise ResolveRefused("같은 날 같은 종목에 잔여·미확정 주문이 있습니다.")
    candidates = [(raw, n) for raw, n in same_ticker
                  if n["order_number"] != original_number and n["side"] == "BUY"
                  and n["quantity"] == qty and n["ordered_at"] >= original_at]
    if len(candidates) != 1:
        raise ResolveRefused(f"정정 주문 후보가 정확히 1건이 아닙니다 ({len(candidates)}건).")
    r_raw, replacement = candidates[0]
    if replacement["order_number"][-3:] != suffix:
        raise ResolveRefused("지정한 정정 주문번호 끝자리가 키움 주문내역과 다릅니다.")
    if not (replacement["state"] == "FILLED" and replacement["filled_quantity"] == qty
            and replacement["remaining_quantity"] == 0 and quantity(r_raw.get("mdfy_qty")) == 0
            and quantity(r_raw.get("cncl_qty")) == 0):
        raise ResolveRefused("정정 주문이 전량 체결·잔여 0으로 끝나지 않았습니다.")
    filled_total = sum(n["filled_quantity"] for _, n in same_ticker if n["side"] == "BUY"
                       and n["order_number"] in (original_number, replacement["order_number"]))
    if filled_total != qty:
        raise ResolveRefused("원주문과 정정 주문의 체결 합계가 저널 수량과 다릅니다.")
    return {
        "journal_id": row["id"], "ticker": row["ticker"], "quantity": qty, "journal_price": row["price"],
        "order_date": day, "original_order": _mask(original_number), "original_state": original["state"],
        "replacement_order": _mask(replacement["order_number"]), "replacement_state": replacement["state"],
        "replacement_filled_quantity": replacement["filled_quantity"],
        "replacement_order_price": replacement["price"], "replacement_fill_price": r_raw.get("cntr_uv"),
        "replacement_channel": r_raw.get("comm_ord_tp_nm"), "filled_total": filled_total,
        "same_ticker_rows": len(same_ticker), "raw_original": _raw(o), "raw_replacement": _raw(r_raw),
    }


def apply(store: ScannerBuyOrders, evidence: ExecutionEvidence, order_id: str, replacement_suffix: str,
          confirm_ticker: str, note: str, record_dir: Path, clock=time.time) -> dict:
    before = store.status(order_id)
    if str(confirm_ticker or "").strip().upper() != before["ticker"]:
        raise ResolveRefused("확인용 종목코드가 일치하지 않습니다.")
    if not str(note or "").strip():
        raise ResolveRefused("정리 사유(note)를 적어야 합니다.")
    proof = verify(store, evidence, order_id, replacement_suffix)
    checked_at = clock()
    record_dir = Path(record_dir)
    record_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    record = record_dir / f"{order_id}-{int(checked_at)}.json"
    payload = {"action": "resolve_modified", "checked_at": checked_at, "note": str(note)[:200],
               "before": before, "evidence": proof}
    fd = os.open(record, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    details = {"resolved_from": "SUBMITTED", "resolved_note": str(note)[:200],
               "resolved_by": "scripts.scanner_resolve_modified", "resolved_at": checked_at,
               "filled_quantity": 0, "remaining_quantity": 0, "checked_at": checked_at,
               "modified_replacement": {k: proof[k] for k in (
                   "order_date", "replacement_order", "replacement_state", "replacement_filled_quantity",
                   "replacement_order_price", "replacement_fill_price", "replacement_channel")},
               "resolve_record": str(record)}
    if not store._set_state(order_id, "RESOLVED_MANUAL", expected="SUBMITTED", broker_state="MODIFIED",
                            details=details):
        raise ResolveRefused("주문 상태가 그새 바뀌었습니다. 저널은 바뀌지 않았습니다.")
    after = store.status(order_id)
    payload["after"] = after
    with open(record, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    return {"before": before, "after": after, "evidence": proof, "record": str(record)}


def _summary(row) -> dict:
    d = row["details"]
    return {"state": row["state"], "broker_state": row["broker_state"],
            "filled": d.get("filled_quantity"), "remaining": d.get("remaining_quantity")}


def _evidence_client():
    from scripts.auto_stop_readonly_probe import _client
    client, token = _client("account1")
    return ExecutionEvidence(client, token, account="account1")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("check", "apply"):
        p = sub.add_parser(name)
        p.add_argument("--order-id", required=True)
        p.add_argument("--replacement-suffix", required=True)
        if name == "apply":
            p.add_argument("--confirm-ticker", required=True)
            p.add_argument("--note", required=True)
            p.add_argument("--record-dir", default=str(DEFAULT_RECORD_DIR))
    args = parser.parse_args(argv)
    path = os.environ.get("SCANNER_ORDER_JOURNAL_PATH")
    if not path or not Path(path).is_file():
        print("SCANNER_ORDER_JOURNAL_PATH 저널 파일이 없습니다.", file=sys.stderr)
        return 2
    store = ScannerBuyOrders(path, _no_broker)
    try:
        evidence = _evidence_client()
        if args.cmd == "check":
            proof = verify(store, evidence, args.order_id, args.replacement_suffix)
            print(json.dumps({"result": "MATCHED", "journal": _summary(store.status(args.order_id)),
                              "evidence": proof}, ensure_ascii=False, indent=2))
        else:
            out = apply(store, evidence, args.order_id, args.replacement_suffix, args.confirm_ticker,
                        args.note, Path(args.record_dir))
            print(json.dumps({"result": "RESOLVED", "before": _summary(out["before"]),
                              "after": _summary(out["after"]), "evidence": out["evidence"],
                              "record": out["record"]}, ensure_ascii=False, indent=2))
    except (ResolveRefused, ScannerBuyBlocked, KiwoomError) as exc:
        print(json.dumps({"result": "REFUSED", "reason": str(exc), "journal_changed": False},
                         ensure_ascii=False), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
