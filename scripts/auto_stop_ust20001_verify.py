#!/usr/bin/env python3
"""UST20001_SELL 1주 실매도 검증 (일회성). 실제 주문은 별도 사용자 승인 후에만 실행한다.

절차 (docs/auto_stop_sell.md "UST20001 1주 실매도 검증"):
  1) python -m scripts.auto_stop_ust20001_verify preflight --ticker XYZ
       읽기 전용. 관리·미확정·잔고·매도가능·외부 미체결·정규장·시세를 확인하고 지정가와 승인 문자열을 출력한다.
  2) 사용자가 종목·수량(1)·가격·계좌를 확인하고 승인 문자열을 그대로 돌려준다.
  3) python -m scripts.auto_stop_ust20001_verify execute --ticker XYZ --price 12.34 --confirm "SELL:XYZ:1@12.34:account1"
       사전 점검을 다시 하고, 검증 저널에 기록한 뒤 ust20001 을 정확히 한 번 보낸다. 재시도하지 않는다.
  4) python -m scripts.auto_stop_ust20001_verify reconcile
       주문내역·잔고로 접수·체결·잔고 변화를 대조하고 증거 JSON 을 저장한다 (반복 실행 가능, 주문·취소 없음).
  5) python -m scripts.auto_stop_ust20001_verify status

검증 플래그(AUTO_STOP_US_VERIFIED_CONTRACTS)는 이 스크립트가 바꾸지 않는다.
"""
from __future__ import annotations

import argparse
import json
import sys
import time

import config  # noqa: F401  (.env 로드)
from trading.auto_stop import settings as S
from trading.auto_stop import sell_verify as V


def _store_and_journal(args):
    from trading.auto_stop.schema import schema_block_reason
    from trading.auto_stop.store import AutoStopStore
    path = S.Settings.from_env().journal_path
    if not path:
        raise V.VerifyRefused("SCANNER_ORDER_JOURNAL_PATH가 설정되지 않았습니다.")
    reason = schema_block_reason(path)
    if reason:
        raise V.VerifyRefused("운영 저널 스키마 미준비: " + reason)
    journal = V.VerifyJournal(args.journal or V.default_journal_path(path), operational_path=path)
    return AutoStopStore(path), journal


def _broker(allow_orders):
    from trading.auto_stop.runner import live_reader
    return live_reader(allow_orders=allow_orders)


def _print(obj):
    print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--journal", help="검증 저널 경로 (기본: 운영 저널 옆 auto_stop_ust20001_verify.sqlite3)")
    sub = p.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("preflight")
    sp.add_argument("--ticker", required=True)
    se = sub.add_parser("execute")
    se.add_argument("--ticker", required=True)
    se.add_argument("--price", required=True)
    se.add_argument("--confirm", required=True)
    sr = sub.add_parser("reconcile")
    sr.add_argument("--attempt", type=int)
    sub.add_parser("status")
    args = p.parse_args(argv)
    settings = S.Settings.from_env()
    try:
        store, journal = _store_and_journal(args)
        if args.cmd == "status":
            _print({"journal": str(journal.path), "attempts": journal.attempts(),
                    "block_reason": V.VerifyJournal.block_reason(journal.attempts())})
        elif args.cmd in ("preflight", "execute"):
            # 토큰 발급·조회 전에 거부할 수 있는 조건을 먼저 본다 (제외 종목·형식, 미종결·완료 기록)
            V.check_ticker(args.ticker)
            reason = V.VerifyJournal.block_reason(journal.attempts())
            if reason:
                raise V.VerifyRefused(reason)
            if args.cmd == "execute" and args.confirm != V.approval_text(V.check_ticker(args.ticker), args.price):
                raise V.VerifyRefused("승인 문자열이 일치하지 않습니다. preflight 가 출력한 문자열을 그대로 쓰세요.")
        if args.cmd == "preflight":
            plan = V.preflight(broker=_broker(False), store=store, journal=journal, settings=settings,
                               ticker=args.ticker, now=time.time)
            _print(plan)
            print(f"\n승인 문자열: {plan['approval']}\n주문은 보내지 않았습니다. 실행은 별도 승인 후 execute 로 합니다.")
        elif args.cmd == "execute":
            attempt = V.execute(broker=_broker(True), store=store, journal=journal, settings=settings,
                                ticker=args.ticker, price=args.price, approval=args.confirm, now=time.time)
            _print(attempt)
            print(f"\n결과: {attempt['state']}. 재시도하지 않습니다. reconcile 로 접수·체결·잔고를 대조하세요.")
        elif args.cmd == "reconcile":
            _print(V.reconcile(broker=_broker(False), journal=journal, now=time.time, attempt_id=args.attempt))
    except V.VerifyRefused as exc:
        print(f"거부: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
