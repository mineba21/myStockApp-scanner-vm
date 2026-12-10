#!/usr/bin/env python3
"""UST20001_SELL 1주 실매도 검증 (일회성). 실제 주문은 별도 사용자 승인 후에만 실행한다.

저널은 환경변수 SCANNER_ORDER_JOURNAL_PATH 의 운영 저널만 쓴다 (경로 인자 없음). 모든 기록은 그 저널의 auto_stop_runtime
'verify:*' 키와 <저널>.ust20001_verify/ 증거 디렉터리에 남는다 (docs/auto_stop_sell.md "1주 실매도 검증 스크립트").

일회성: 실거래 전송 권한은 한 번만 선점한다. 선점 기록은 저널과 별도로 고정 위치
~/.mystockapp/ust20001_verify_send_claimed.json 에도 남아(경로 인자·환경변수로 바꿀 수 없음), 결과(체결·거부·취소·
응답 불명·검증 실패)와 무관하게, 새 승인·저널 삭제·초기화·경로 변경·재시작으로도 다시 매도하지 않는다.

절차:
  0) python -m scripts.auto_stop_ust20001_verify init
       최초 1회. 검증 식별자와 증거 디렉터리(0700)를 만든다. 기존 식별자·검증 기록·증거 파일이 있으면 거부한다.
       주문·조회 없음. 실행(execute)과 분리된 단계다.
  1) python -m scripts.auto_stop_ust20001_verify preflight --ticker XYZ
       증권사 조회 전용 점검(주문 없음) 후 지정가와 **일회용** 승인 문자열(SELL:XYZ:1@P:account1:J<저널>:N<번호>)을 발급한다.
       발급한 승인은 운영 저널(verify:issued:<번호>)에 기록한다.
       전송 허용 시각: KST 날짜 = 미국 거래일인 구간(정규장 시작 ~ KST 자정 2분 전)만. 그 밖에는 거부한다.
  2) 사용자가 종목·수량(1)·가격·계좌를 확인하고 승인 문자열을 그대로 돌려준다.
  3) python -m scripts.auto_stop_ust20001_verify execute --ticker XYZ --price P --confirm "<승인 문자열>"
       사전 점검을 다시 하고, 운영 저널 선점 트랜잭션에서 모든 안전 조건을 재확인해 전송 권한을 선점한다. 선점 뒤 브로커
       호출 직전에 긴급 중지·권한·시각·승인·관측·시세 조건을 다시 확인하고, 통과할 때만 ust20001 을 정확히 한 번 보낸다
       (거부되면 NOT_SENT, 전송 0회). 재시도·재실행하지 않는다. 이후 execute 는 항상 거부된다.
  4) python -m scripts.auto_stop_ust20001_verify reconcile
       주문내역·잔고로 접수·체결·잔고 변화를 대조하고 증거 JSON 을 저장한다 (주문·취소 없음). 결과는 MATCHED(증거
       일치 — 최종 검증 확정 아님), 대기(미반영·미체결·잔고 미반영: 상태 그대로, 다시 대조), REVIEW(그 밖 전부) 중 하나.
       어느 결과든 종목 잠금은 유지된다. 운영자가 키움 주문내역·잔고와 증거를 확인한 뒤 별도 승인 절차로 최종 검증
       확정·잠금 해제·검증 플래그 변경을 처리한다.
  5) python -m scripts.auto_stop_ust20001_verify status

검증 플래그(AUTO_STOP_US_VERIFIED_CONTRACTS)는 이 스크립트가 바꾸지 않는다.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import config  # noqa: F401  (.env 로드)
from trading.auto_stop import settings as S
from trading.auto_stop import sell_verify as V


# 전송 선점 파일: 저널 경로와 무관한 고정 위치 (인자·환경변수로 바꾸지 않는다).
SEND_MARKER = Path.home() / ".mystockapp" / "ust20001_verify_send_claimed.json"


def _journal(require_identity=True):
    path = S.Settings.from_env().journal_path
    return V.VerifyJournal(path, expected_path=path, send_marker=SEND_MARKER, require_identity=require_identity)


def _broker(allow_orders):
    from trading.auto_stop.runner import live_reader
    return live_reader(allow_orders=allow_orders)


def _print(obj):
    print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init")
    sp = sub.add_parser("preflight")
    sp.add_argument("--ticker", required=True)
    se = sub.add_parser("execute")
    se.add_argument("--ticker", required=True)
    se.add_argument("--price", required=True)
    se.add_argument("--confirm", required=True)
    sub.add_parser("reconcile")
    sub.add_parser("status")
    args = p.parse_args(argv)
    settings = S.Settings.from_env()
    try:
        if args.cmd == "init":
            journal = _journal(require_identity=False)
            _print(journal.init(time.time()))
            print("\n검증 식별자를 만들었습니다. 주문은 보내지 않았습니다.")
            return 0
        if args.cmd == "status":
            _print(V.status(_journal(require_identity=False)))
            return 0
        journal = _journal()
        if args.cmd in ("preflight", "execute"):
            # 토큰 발급·브로커 생성 전에 거부할 수 있는 조건을 먼저 본다 (형식·제외 종목, 식별·이력, 긴급 중지, 잠금,
            # 미종결·완료 기록, 자동손절·Scanner 경합, 승인 문자열 발급·사용 여부, 주문 스위치)
            ticker = V.check_ticker(args.ticker)
            journal.gate(ticker)
            if args.cmd == "execute":
                price = V._price(args.price)
                parsed = V.parse_approval(args.confirm, ticker, price)
                problem = journal.approval_problem(args.confirm, parsed, time.time())
                if problem:
                    raise V.VerifyRefused(problem)
                reason = V.order_switch_block_reason()
                if reason:
                    raise V.VerifyRefused(reason)
        if args.cmd == "preflight":
            plan = V.preflight(broker=_broker(False), journal=journal, settings=settings,
                               ticker=args.ticker, now=time.time)
            approval = journal.issue(plan, time.time())
            _print({**plan, "approval": approval})
            print(f"\n승인 문자열(일회용, {V.APPROVAL_MAX_AGE_SEC}초·같은 정규장 세션): {approval}\n"
                  "주문은 보내지 않았습니다. 실행은 별도 승인 후 execute 로 합니다.")
        elif args.cmd == "execute":
            attempt = V.execute(broker=_broker(True), journal=journal, settings=settings,
                                ticker=args.ticker, price=args.price, approval=args.confirm, now=time.time)
            _print(attempt)
            print(f"\n결과: {attempt['state']}. 일회성 도구라 다시 보내지 않습니다 (NOT_SENT 포함). reconcile 로 증거를 모으세요.")
        elif args.cmd == "reconcile":
            _print(V.reconcile(broker=_broker(False), journal=journal, now=time.time))
    except V.VerifyRefused as exc:
        print(f"거부: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
