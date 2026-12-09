# Scanner 매수 ↔ 자동손절 청산 기간 상호 배제 (짧은 설계)

작성 2026-12-05. 운영 규칙의 정본은 `docs/auto_stop_sell.md` "반대 방향 경쟁"이고, 이 문서는 결정 근거와 접근 방식을 남긴다.

## 의도
Codex가 배포 커밋 `71a14a3`을 격리 재생한 결과, 자동손절 매도가 먼저 선점한 경우에도 같은 account1·종목의 Scanner 매수가 전송됐다(2/18 FAIL). 이 상호 배제는 자동손절 LIVE 전환을 막는 조건 가운데 하나다.

## 목표 / 비목표 / 실패 기준
- 목표: 손절 트리거 발생부터 청산 완료·미확정 해소까지, 같은 account1·종목의 Scanner 매수 브로커 호출을 0회로 만든다. 선점 순서와 관계없이 매수와 매도가 함께 전송되지 않게 한다.
- 비목표: LIVE 전환, 운영 배포, 자동손절 정방향 로직 변경, account4·국내 정책 변경, AUTO BUY 프로젝트 구현.
- 실패 기준: 동작은 하더라도 아래 중 하나에 해당하면 실패다.
  - 확인할 수 없는 상태를 "진행 중 없음"으로 본다.
  - 브로커 호출이 DB 트랜잭션 안에서 이루어진다.
  - SHADOW 가상 주문이 실제 매수를 막는다.
  - Migration 이전 저널에서 Scanner 매수가 전부 막힌다(자동손절 LIVE 가 아닌 경우).

## 검토한 접근 방식
| 안 | 내용 | 장단점 | 결정 |
|---|---|---|---|
| A | 살아 있는 자동손절 주문·취소·재주문 대기만 차단 | 문서의 기존 제안과 같다. 트리거 후 주문 전, CARRY_OVER 밤사이, NEEDS_REVIEW 구간에는 매수가 통과한다 | 채택 안 함 |
| **B** | A + LIVE 이벤트 OPEN/CARRY_OVER/NEEDS_REVIEW + 포지션 EXITING + 열린 대기 기록 | 청산 중인 종목을 다시 사는 경우를 막는다. 사람이 검토를 끝낼 때까지 매수가 묶인다 | **사용자 선택** |

구현 위치를 두고 검토한 대안도 있다. Scanner 쪽 사전 확인만 두는 방식은 잠금 밖에서 확인하므로 경쟁 구간이 남아 제외했다. 별도 잠금 표나 advisory lock 방식은 같은 SQLite의 `BEGIN IMMEDIATE`로 충분하고 새 스키마(DDL)가 필요해 제외했다. 최종 선점 트랜잭션 안에서 확인하는 방식을 택했다.

## 사용자가 정한 사항
B안이다. `BEGIN IMMEDIATE`를 쓰고, 확인과 PREPARED→SENDING을 같은 트랜잭션에서 커밋한다. 브로커 호출은 트랜잭션 밖에서 한다. SHADOW는 제외한다. account4는 영향이 없어야 한다. 표가 있는데 조회에 실패하면 fail closed로 거부한다. 표가 없을 때의 허용은 LIVE가 꺼져 있을 때로 한정한다. 청산이 완료됐어도 미확정 주문·대기 기록이 남아 있으면 차단을 유지한다. 사유·계좌·종목·이벤트 ID·상태를 로그와 API에 표시한다.

## 구현자 판단으로 정한 사항
- 판정 함수는 `trading/auto_stop/buy_guard.py`에 둔다. 자동손절 스키마를 아는 쪽이 판정을 소유하고, 호출자는 트랜잭션만 제공한다. 같은 저널을 쓰는 다른 매수 경로도 재사용할 수 있다.
- 차단되면 미리보기를 같은 트랜잭션에서 `BLOCKED`로 바꾸고 `details.auto_stop_block`을 남긴다. 기존의 "전송 전 수량 감소 → BLOCKED"와 같은 패턴이다. 잠금 오류는 선점 전 실패이므로 `PREPARED`를 유지한다.
- mode가 일치하지 않으면 막는 쪽을 택한다. 주문·이벤트·포지션 중 하나라도 LIVE이면 LIVE로 본다.
- `prepare()`에도 읽기 스냅샷 확인을 넣어 화면에서 사유를 미리 보여 준다. 최종 판단은 `execute()`에서 한다.
- 화면(index.html)은 바꾸지 않는다. 기존 409 문구와 `details.error` 표시를 그대로 쓴다.

## AUTO BUY 프로젝트 적용 검토 (이번 PR 범위 밖)
같은 실거래 선점 규칙을 적용하려면 다음이 필요하다.
1. 같은 `SCANNER_ORDER_JOURNAL_PATH` 저널을 써야 한다. 다른 DB를 쓰면 SQLite 잠금으로 상호 배제할 수 없어 별도 설계가 필요하다.
2. 자기 선점 커밋을 `BEGIN IMMEDIATE` 안에서 하고, 같은 연결로 `auto_stop_buy_block_db(db, account_profile=..., ticker=..., live_enabled=...)`를 호출해야 한다.
3. 정방향도 필요하다. 자동손절 `claim_sell`·`claim_cancel`이 AUTO BUY의 미확정 매수도 보도록 `SCANNER_IN_FLIGHT_SQL`에 해당하는 확인을 추가해야 한다. 지금은 `scanner_buy_orders`만 본다.
4. 회귀 테스트는 이 PR의 `tests/test_scanner_auto_stop_exclusion.py` 구성(순서 강제, 동시 시작, 상태 행렬, fail closed)을 그대로 따른다.
