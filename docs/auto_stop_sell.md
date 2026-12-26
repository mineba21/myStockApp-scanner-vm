# account1 미국 S01 자동 손절 매도

2026-11-24 작성. 사용자 승인 범위는 **개발**이며, 실계좌 자동 매도(LIVE) 활성화는 별도 결정이다.

## 무엇을 하나

- 사용자가 자유투자(account1) 미국 보유종목을 스캐너 신호(Strict 통과, `stop_loss` 있음)와 연결해 등록한다.
- 등록 시점의 Scanner 손절가(S01)를 고정한다. 이후 재스캔으로 바뀌지 않는다.
- 정규장에서 유효한 당일 시세가 손절가 이하이면, 사람 확인 없이 지정가로 매도한다.
  - 기준가: 최신 현재가
  - 지정가: 기준가 × (1 − 0.5%), 센트 내림
- 미체결이면 다음 순서로 잔여 수량만 다시 주문한다. 이 동작은 LIVE에서는 `AUTO_STOP_US_REPLACE_ENABLED`, SHADOW(가상)에서는 `AUTO_STOP_US_SHADOW_REPLACE_ENABLED`를 켰을 때만 한다.
  1. 5분 뒤 취소를 요청한다.
  2. 취소 확정과 최종 체결 수량을 확인한다.
  3. 잔고와 매도가능수량을 다시 조회한다.
  4. 최신 시세로 잔여 수량만 다시 주문한다.

### 하지 않는 것

- 자동매수, Breakout 실패 매도, 트레일링, 부분 익절
- 국내주식, 다른 계좌
- 새 주문 유형. `ust20001` 지정가(`trde_tp=00`)와 `ust20003` 취소만 쓴다.
- 화면에서 주문을 직접 보내는 기능. 전송은 스케줄러 tick만 한다.
- 일반 상태 초기화 API

## 구성

| 파일 | 역할 |
|---|---|
| `trading/auto_stop/settings.py` | 환경변수, 실거래 게이트(`live_order_block_reason`, `live_cancel_block_reason`) |
| `trading/auto_stop/us_calendar.py` | 규칙 기반 NYSE 캘린더: 휴장일, 13:00 조기폐장, 서머타임, env 임시휴장. 2020~2040 밖이면 닫힘 |
| `trading/auto_stop/quotes.py` | 시세 검증(`validate_detail`: 일반 감시·회복 조회·주문 직전 공용), 기준가와 지정가 계산(Decimal) |
| `trading/auto_stop/quote_health.py` | 시세 오류 분류(SYSTEM/SYMBOL/UNKNOWN), 민감정보 제거, 종목별 장애 상태 머신, 감시 슬롯 (순수 함수) |
| `trading/auto_stop/store.py` | `SCANNER_ORDER_JOURNAL_PATH` SQLite 접근(DDL 없음, `mode=rw`), 조건부 전이, 선점, fill ledger, lease, 알림 outbox |
| `trading/auto_stop/schema.py` | 런타임 스키마 검증(읽기 전용), 저널 전용 Migration 진입점 |
| `trading/auto_stop/buy_guard.py` | 청산 기간 신규 매수 차단 판정(읽기 전용, 호출자 트랜잭션 사용). Scanner 매수 최종 선점이 사용 |
| `trading/auto_stop/journal_migrations/` | 저널 전용 Alembic 환경 (`as0001`, 버전 표 `auto_stop_alembic_version`) |
| `scripts/auto_stop_journal_migrate.py` | 배포 작업: 백업·사전 점검·upgrade·사후 검증 |
| `trading/auto_stop/engine.py` | 상태 머신(tick) |
| `trading/auto_stop/brokers.py` | `LiveStopSellBroker`(account1 실계좌 전용), `ShadowBroker`(가상 주문) |
| `trading/auto_stop/service.py` | 등록, 일시중지, 해제, LIVE 전환, UNKNOWN 증거 해제, 헬스 |
| `trading/auto_stop/runner.py` | 스케줄러 진입점, 실 브로커 조립, Slack/Telegram 알림. 공통 호출 승인기가 켜져 있으면 tick 시작을 메모리에 표시하고, 끝난 뒤 뒤쪽 스레드에 SHADOW 허가를 맡긴다(기다리지 않음, 실패해도 S01에 영향 없음, `docs/kiwoom_call_gate.md`) |
| `web/auto_stop_api.py` | `/api/auto-stop/*` (`SITES_API_KEY` 인증) |
| `scheduler.py` | 30초 `IntervalTrigger` 작업 1개(`auto_stop_us_tick`, `max_instances=1`, coalesce) |

- 테이블은 저널 SQLite에 **저널 전용 Migration으로만** 만든다 (아래 "저널 스키마와 Migration"). 런타임은 DDL을 실행하지 않는다.
  - 테이블: `auto_stop_positions`, `auto_stop_exit_events`, `auto_stop_orders`, `auto_stop_fill_ledger`, `auto_stop_runtime`, `auto_stop_alerts`, `auto_stop_daily_stats`, `auto_stop_audit`
  - 운영 DB와 운영 Alembic(`alembic/`)은 변경하지 않는다.
  - 저널을 삭제·초기화하거나 과거 사본으로 덮어쓰지 않는다. 덮어쓰면 중복 전송 방지가 깨진다.

## tick (30초)

1. lease를 획득한다. 실패하면 종료한다.
2. 잔여 SENDING은 UNKNOWN으로, CANCEL_SENDING은 CANCEL_UNKNOWN으로 바꾼다. 재전송하지 않는다.
3. 미확정 주문 전체를 대조한다. 이 단계는 **모든 모드에서, 주문 행의 mode 기준으로** 한다.
   - LIVE 주문은 OFF나 SHADOW 모드에서도 실계좌 주문내역으로 대조한다.
   - SHADOW 주문은 가상 브로커로만 대조한다.
4. 세션을 이월한다. 이월 횟수는 현재 모드의 이벤트에만 센다.
5. SHADOW/LIVE 모드이고 정규장 시간이면 아래를 실행한다 (상세: "시세 장애 격리와 복구").
   - 전체 보류 사유를 계산한다 (잔고·주문상태·주문내역 연속 오류, 시세 공통 오류, 광범위 조회 실패).
   - 잔고 동기화 (잔고 보류 중이면 잔고 회복 조회만)
   - 시세 감시: 종목마다 예정 시각에 조회한다. 정상 종목은 일반 감시(트리거 가능), 장애 종목과 전체 보류 중인 종목은
     회복 조회(같은 검증, 트리거·주문 없음). 한 종목의 예외는 다음 종목 조회를 막지 않는다.
   - 청산 진행(신규 주문, 취소, 재주문): 전체 보류가 없을 때만. 시세 장애 종목은 주문·취소하지 않는다.
6. 종료를 판정한다. 관리 잔여가 0이고 미확정 주문이 없으면 SOLD로 바꾼다. NEEDS_REVIEW 상태에서도 같다.
7. 장 종료 후 마감 요약을 보내고, heartbeat를 기록하고, 알림 outbox를 전송한 뒤 lease를 해제한다.

내부 주기는 다음과 같다.

| 작업 | 주기 |
|---|---|
| 시세 | 60초 (종목별 예정 시각 슬롯. 실패하면 같은 슬롯에서 다음 tick 1회 재시도) |
| 시세 회복 조회 | 60초 (종목별. 429 반복 시 120·240초) |
| 주문 상태 | 30초 |
| 재주문 판단 | 주문 후 300초 |
| 잔고 | 300초, 그리고 매 전송 직전 |

## 상태 머신

### 포지션

```
ACTIVE ──(유효 시세 ≤ 손절가)──> EXITING ──(관리 잔여 0, 미확정 0)──> SOLD
ACTIVE ──(보유 0, 미확정 0)──> EXTERNAL_CLOSED   (재매수해도 복구 안 함)
ACTIVE/EXITING ──(원인 불명 수량 감소, 분할 의심, 급변 미확인)──> NEEDS_REVIEW
ACTIVE/EXITING/NEEDS_REVIEW ──(사용자 해제, 미확정 0)──> DISABLED
NEEDS_REVIEW ──(관리 잔여 0, 미확정 0)──> SOLD
```

- `auto_paused=1`은 상태와 별개다. 트리거, 신규 매도, 취소, 재주문만 멈추고 대조와 체결 반영은 계속한다.
- 이미 접수된 증권사 주문은 취소하지 않는다. 취소가 필요하면 키움 앱에서 한다.

### 청산 이벤트 (포지션당 열린 이벤트 1개)

```
트리거(cutoff 전) → OPEN                 트리거(cutoff 후) → CARRY_OVER
OPEN ──(장 종료, 모든 주문 종료·체결 확정)──> CARRY_OVER
OPEN ──(장 종료, 주문 미확정)──> OPEN 유지 (추적 계속)
CARRY_OVER/OPEN ──(다음 정규장, carry_over_count+1 ≤ 한도)──> OPEN (session_replace_count=0)
    · 미확정 주문이 남아 있으면: 새 주문 없이 추적만 (overnight 알림)
    · 주문 이력 없음 → 다음 주문 ORIGINAL, 이력 있음 → CARRY_OVER
    · 주문 이력 없는 ORIGINAL 은 최초 매도 직전 손절 재확인 (아래 "다음 정규장 최초 매도 전 손절 재확인"):
      시세 > 손절가 → DONE (포지션 DISABLED + 같은 등록값의 새 ACTIVE 포지션), 시세 실패·무효 → 보류·알림
carry_over_count 초과 / 재주문 한도 / 신규 거부 / 취소 거부 후 미체결 / 상한 초과 / 외부 미체결 주문
    / 매도가능 0 / 체결 수량 이상 / 외부 취소 / $1 미만 → NEEDS_REVIEW (신규 전송 중단, 대조 계속)
관리 잔여 0 + 미확정 0 → DONE
```

### 주문 (이벤트당 미확정 1개: DB 부분 유니크 인덱스)

```
claim(트랜잭션: lease, 스위치 재검증, 이벤트 OPEN, 직전 주문 FILLED/CANCELLED, 같은 (mode,ticker) 미확정 없음,
      주문 종류 일치, 재주문 한도) → SENDING
SENDING ─접수→ SUBMITTED ─조회→ PARTIAL_FILLED ─→ FILLED
SENDING ─OrderRejected→ REJECTED (이벤트 NEEDS_REVIEW)
SENDING ─OrderUnknown/예외/재시작→ UNKNOWN (재전송 없음, URGENT)
SENDING ─입력검증 실패(증권사 미전송)→ NOT_SENT (NEEDS_REVIEW)
SUBMITTED/PARTIAL ─(300초, cutoff 전, 재주문 스위치, 한도 남음)→ claim_cancel → CANCEL_SENDING
CANCEL_SENDING ─접수→ CANCEL_PENDING ─조회 CANCELLED(잔여 0)→ CANCELLED → 다음 주문 REPLACE
CANCEL_SENDING ─OrderRejected→ 원상태 복원 + cancel_rejected=1 → 즉시 재조회:
                 FILLED면 진행, 여전히 미체결이면 NEEDS_REVIEW (같은 주문 자동 취소 다시 안 함)
CANCEL_SENDING ─OrderUnknown/재시작→ CANCEL_UNKNOWN (재시도 없음, URGENT) ─조회 CANCELLED/FILLED→ 종료
UNKNOWN ─(주문번호 있음, 주문내역 대조 OPEN/PARTIAL)→ SUBMITTED/PARTIAL_FILLED (자동)
UNKNOWN/CANCEL_UNKNOWN ─(주문번호 없음)→ 사람이 주문번호를 입력해 증거 대조(resolve) → 이벤트 NEEDS_REVIEW
외부에서 취소된 주문: 장중이면 NEEDS_REVIEW, 주문 세션 마감 후면 '소멸'로 보고 이월 규칙 적용 (WARN 알림)
```

### 다음 정규장 최초 매도 전 손절 재확인 (2026-12-06 사용자 결정)

마감 cutoff 이후 트리거(또는 당일 차단돼 이월된 트리거)를 다음 정규장에 가격이 회복됐는데도 매도하지 않기 위한 규칙이다.

- 대상: 청산 이벤트에 주문 행이 하나도 없고(`auto_stop_orders` 0건, 거부·불명·미전송 포함), 다음 주문이 `ORIGINAL`이며, 트리거 거래일(`triggered_at`, 뉴욕 날짜)이 지금 정규장보다 앞선 경우. 모드(SHADOW·LIVE) 공통.
- 비교 시점: `_send`가 최초 매도 직전에 얻는 주문 근거 시세(`_confirmed_quote`: 종목·거래소 일치, 양수, 당일 정규장, 개장 이후, 120초 이내, 급변 재조회)를 **등록 손절가**(`auto_stop_positions.stop_price`, 이벤트 사본과 같아야 함)와 비교한다. 손절가는 바꾸지 않는다.

| 재확인 결과 | 처리 |
|---|---|
| 현재가 ≤ 손절가 | 기존 안전 조건(실거래 게이트, Scanner 미확정, 잔고·매도가능, 외부 미체결, 수량·금액 상한, LIVE 수량 제한, 선점 게이트)을 그대로 거쳐 최초 매도. 주문 `details.first_sell_recheck`에 비교 근거 기록 |
| 현재가 > 손절가 | 매도하지 않는다. 한 트랜잭션(`store.revert_trigger`)에서 이벤트 → `DONE`(사유 기록), 기존 포지션 `EXITING` → `DISABLED`, 같은 손절가·관리 잔여·신호·등록 기준값의 새 `ACTIVE` 포지션 생성(`details.resumed_from`), 감사 `trigger_reverted`, WARN 알림 |
| 시세 실패·무효·종목 시세 장애 | 매도 보류. 이벤트·포지션 유지, WARN 알림(`carry_recheck_hold`, 시간당 1회). 유효 시세가 오면 다시 비교 |
| 급변 미확인 등 기존 review 사유 | 기존대로 NEEDS_REVIEW |

- 되돌림 조건(트랜잭션 안에서 재확인, 하나라도 어긋나면 아무것도 쓰지 않음): lease 소유, 이벤트 OPEN·CARRY_OVER, 이벤트 주문 0건, 포지션 EXITING·일시중지 아님·체결 0·잔여 ≥ 1, 이벤트·포지션 손절가 동일. 증권사 호출 없음.
- 새 포지션을 만드는 이유: 포지션의 최초 감시 종료 시각(`watch_ended_at`)은 영구 기록이고 일일 보고는 "트리거 뒤 ACTIVE 로 돌아가는 경로 없음"을 전제로 귀속한다. 같은 행을 되살리면 다음 날부터 감시 통계가 그 포지션에 귀속되지 않는다. 새 position_id 는 재개 시각부터 감시 구간이 시작되고(같은 티커 재등록과 같은 규칙), 이전 포지션의 종료 이벤트는 `exit_followups`로 보인다.
- 재트리거: 새 포지션은 일반 감시 대상이므로 손절가 이하가 다시 관측되면 새 청산 이벤트가 생긴다. 같은 날 트리거면 재확인 대상이 아니다 (당일 트리거는 기존대로 바로 매도).
- 적용하지 않는 경우: 주문을 한 번이라도 보낸 이벤트(이월·재주문, 부분체결, 미확정, 거부·불명). 기존 중복 매도 방지·NEEDS_REVIEW·`POST_CLOSE_EXPIRY` 정책을 그대로 따른다.
- 테스트: `tests/test_auto_stop_first_sell_recheck.py`.

#### 손절가 불일치 방어 (2026-12-07 Codex 통합 리뷰 반영)

청산 이벤트의 손절가(트리거 시점에 복사)와 포지션의 손절가가 다르면 무결성 오류로 본다. 정상 UI에서는 생기기 어렵지만 잘못된 매도로 이어질 수 있다.

- 판단에 쓸 손절가를 하나로 고르지 않는다. 어느 쪽 값도 고치지 않는다.
- **매도도, 감시 복귀(후속 포지션 생성)도 하지 않는다.**
- **엔진 사전 검사**(`_send` 시작): 최신 이벤트와 포지션을 다시 읽어 수치로 비교한다(`store.stops_match`, `45`와 `45.00`은 같음). 다르면 이벤트와 포지션을 NEEDS_REVIEW로 바꾸고 알린다.
- **선점 시 재확인**: `claim_sell`이 모든 주문 종류에서 같은 쓰기 트랜잭션 안에서 다시 비교한다. 다르면 `stop_mismatch`로 거부하고, 다음 tick의 사전 검사가 NEEDS_REVIEW로 넘긴다. `revert_trigger`도 같은 함수로 거부한다.
- 후속 포지션 중복 생성 방지(되돌림 1회, 이벤트 DONE)는 그대로다.
- 테스트: `tests/test_auto_stop_stop_mismatch.py`

### 주문 종류와 카운터

| 종류 | 언제 | 재주문 카운터 |
|---|---|---|
| ORIGINAL | 이벤트 첫 주문, `attempt_no=0` | 증가 없음 |
| REPLACE | 같은 세션에서 취소 확정 후, 또는 FILLED인데 관리 잔여가 남은 경우 | `session_replace_count`, `event_replace_count` +1 |
| CARRY_OVER | 다음 정규장의 첫 주문 | 증가 없음 (`carry_over_count`는 세션 진입 때 +1) |

- `event_replace_count`는 재시작이나 거래일 변경으로 초기화하지 않는다.
- 모든 한도 검사는 선점 트랜잭션 안에서 한다.

## 시세 규칙

- `usa20101` 현재가를 쓴다. 시각은 `dt`+`bid_tm`(분 단위, ET)이다. 다음 조건을 모두 통과해야 한다.
  - 당일 정규장 거래일
  - 개장 이후 시각
  - 120초 이내
  - 양수
- 시각이 없는 응답은 쓰지 않는다. `usa20100` 대체 응답이 여기에 해당한다.
- 직전 유효값 대비 ±25% 이상 변했으면 즉시 재조회한다. 두 값이 2% 이내로 일치하는지 확인하고 잔고를 다시 확인한다.
  - 일치하면 손절을 진행한다.
  - 불일치, 재조회 실패, 분할 의심이면 NEEDS_REVIEW로 바꾼다.
- `bid_tm` 갱신만으로 실시간이나 거래 가능 여부를 확정하지 않는다.
- 1호가 필드는 미검증이다.
  - `KIWOOM_US_ORDERBOOK_BID_FIELD`와 `KIWOOM_US_ORDERBOOK_ASK_FIELD`(account2와 공용 env)를 함께 설정하면 `min(현재가, 매수1호가)`를 쓴다.
  - **LIVE에서는** 추가로 `AUTO_STOP_US_VERIFIED_CONTRACTS`에 `USA20101_BID`가 있어야 매수1호가를 쓴다. 없으면 env가 설정돼 있어도 현재가만 쓴다. SHADOW는 env만으로 사용한다.
  - 응답이 비정상이면 주문하지 않는다.
- 기준가가 $1 미만이면 NEEDS_REVIEW로 바꾼다. 주문 클라이언트가 센트 단위만 지원하기 때문이다.

## 동시성과 중복 방지

- lease
  - `auto_stop_runtime.lease`에 owner와 만료 시각을 두고 `BEGIN IMMEDIATE`로 처리한다. 만료는 90초다.
  - 모든 증권사 호출 전후에 갱신한다.
  - 갱신에 실패하면 heartbeat와 알림을 포함한 이후 모든 쓰기를 멈춘다.
- 선점
  - 주문·취소 직전에 한 트랜잭션에서 lease 소유와 실거래 스위치를 다시 확인하고 SENDING/CANCEL_SENDING을 기록한다.
- 재시작
  - tick 시작 시 남아 있는 SENDING/CANCEL_SENDING은 이전 작업자의 것으로 보고 UNKNOWN 계열로 바꾼다.
- 늦은 응답
  - 다른 작업자가 이미 UNKNOWN으로 바꿨으면 상태를 바꾸지 않는다. `details.late_response`에 증거만 남긴다.
- 주문번호 유니크
  - 범위는 `(mode, account_profile, exchange, order_date(NY), order_number)`다.
- 체결 반영
  - 증권사 누적 체결과의 차이만 반영한다. ledger PK는 `(order_id, cum_filled_qty)`다.
  - 누적값이 감소하면 이상으로 보고 NEEDS_REVIEW로 바꾼다.
- 다른 주문과 충돌 방지
  - 같은 SQLite의 `scanner_buy_orders`에 account1 같은 종목의 미확정·미체결 매수가 있으면 LIVE 매도를 보류한다.
  - 반대 방향: 같은 account1 종목의 LIVE 청산이 진행 중(트리거~청산 완료·미확정 해소)이면 Scanner 매수를 거부한다 (아래 "반대 방향 경쟁").
  - 같은 종목에 우리 것이 아닌 미체결 주문(수동 주문 포함)이 주문내역에 있으면 NEEDS_REVIEW로 바꾼다.
- 단일 uvicorn 프로세스를 가정한다. 다중 프로세스에서도 lease와 유니크 인덱스로 이중 전송을 막는다.

## 등록 검증 (`POST /api/auto-stop/positions`)

- `holding_id`는 `kiwoom:account1:US:{ticker}`여야 하고, 확인 티커를 다시 입력해야 한다.
- 스캔 결과(DB 값)는 다음 조건을 모두 충족해야 한다.
  - `market=US`이고 티커가 일치한다.
  - `strict_filter_passed is True`
  - `stop_loss > 0`
- 신호가 30일보다 오래됐으면 `acknowledge_stale=true`가 필요하다.
- 등록 모드는 현재 `AUTO_STOP_US_MODE`와 같아야 한다. LIVE로 등록하려면 실거래 게이트가 모두 켜져 있어야 한다.
- 잔고는 완전 조회(`complete=True`)여야 하고, 같은 종목 행은 하나여야 한다.
- 관리 수량은 보유 수량 이하여야 한다. 추가매수분은 관리하지 않는다.
- 세 거래소(ND/NY/NA) 중 정확히 하나에서만 시세가 일치해야 한다.
  - 장중에는 시세 검증을 통과해야 한다.
  - 현재가가 손절가보다 높아야 한다. 이미 이탈한 종목은 등록하지 않는다.
- 다음 조건이면 등록하지 않는다.
  - 1회 주문 상한(수량, 금액) 초과
  - 등록 종목 수 한도 초과
  - 같은 모드·종목의 ACTIVE/EXITING/NEEDS_REVIEW 포지션이 이미 있음
  - 같은 종목에 미확정 주문이 있음
- 신호 스냅샷(JSON)을 보존한다.

## 환경변수

| 변수 | 기본 | 설명 |
|---|---|---|
| `AUTO_STOP_US_MODE` | `OFF` | `OFF` / `SHADOW` / `LIVE` |
| `AUTO_STOP_US_REPLACE_ENABLED` | `false` | **LIVE 전용** 미체결 자동 취소·재주문. 꺼져 있으면 알림만 보낸다. SHADOW에는 영향 없음 |
| `AUTO_STOP_US_SHADOW_REPLACE_ENABLED` | `false` | **SHADOW 전용** 가상 취소·재주문. LIVE에는 영향 없음. SHADOW 브로커는 주문 클라이언트가 없어 어떤 조합에서도 실주문·실취소가 나가지 않는다 |
| `AUTO_STOP_US_TICK_SEC` | 30 | 스케줄러 주기. 재시작해야 반영된다 |
| `AUTO_STOP_US_PRICE_INTERVAL_SEC` / `_STATUS_INTERVAL_SEC` / `_REPLACE_AFTER_SEC` / `_BALANCE_SYNC_SEC` | 60 / 30 / 300 / 300 | 내부 주기 |
| `AUTO_STOP_US_MAX_REPLACES_PER_SESSION` / `_PER_EVENT` | 3 / 6 | |
| `AUTO_STOP_US_MAX_CARRY_OVER_SESSIONS` | 1 | |
| `AUTO_STOP_US_SLIP_BPS` | 50 | 지정가 = 기준가 × (1 − bps) |
| `AUTO_STOP_US_SESSION_START_OFFSET_MIN` / `_CUTOFF_MIN` | 0 / 5 | |
| `AUTO_STOP_US_QUOTE_MAX_AGE_SEC` / `_QUOTE_JUMP_PCT` | 120 / 25 | |
| `AUTO_STOP_US_AUTH_COOLDOWN_SEC` | 60 | 토큰 발급(최초·강제)이 실패하거나 재발급 후 재조회로 인증 복구를 확인하지 못하면(인증 오류·timeout·429·5xx 등) 이 시간 동안 다시 발급하지 않는다. 키움 공식 호출 제한이 아니라 반복 발급 방지용 내부 정책 (30~3600) |
| `AUTO_STOP_US_READ_BUDGET_SEC` | 20 | 읽기 조회 하나(시세·잔고·주문 상태·주문내역)의 총 시간 예산. HTTP 요청·토큰 재발급·429 백오프·인증 재조회가 함께 쓴다. 실제 적용값은 lease 의 1/3 이하 (10~60) |
| `AUTO_STOP_US_MAX_CONSECUTIVE_ERRORS` | 5 | 연속 오류 임계값. 잔고/주문상태/주문내역/시세 공통 카운터는 도달하면 전체 신규 진입 보류, 종목별 시세 카운터는 도달하면 그 종목만 장애(FAULT) |
| `AUTO_STOP_US_LEASE_SEC` | 90 | |
| `AUTO_STOP_US_MAX_ORDER_QTY` / `_MAX_ORDER_NOTIONAL_USD` | 1000 / 20000 | 초과하면 NEEDS_REVIEW |
| `AUTO_STOP_US_MAX_ACTIVE_POSITIONS` | 20 | |
| `AUTO_STOP_US_STALE_SIGNAL_DAYS` | 30 | |
| `AUTO_STOP_US_EXTRA_CLOSED_DATES` / `_EXTRA_EARLY_CLOSE_DATES` | 없음 | `YYYY-MM-DD,...` 임시 휴장, 조기폐장 |
| `AUTO_STOP_US_SHADOW_FILL_MODEL` | `NEXT_QUOTE` | `IMMEDIATE` / `NEXT_QUOTE` / `STRESS`. SHADOW 가상 체결 방식 |
| `AUTO_STOP_US_VERIFIED_CONTRACTS` | 없음 | 운영자가 검증을 마친 API 계약 이름 목록(쉼표). 아래 "API 계약 게이트" |
| `AUTO_STOP_US_SELL_ALTERNATIVE` | 빈 값(비활성) | 별도 승인 범위 `CINF_EVRG_20261218`만 인식. 직접 검증과 독립적이며 오타·충돌 시 LIVE 신규 전송 차단 |
| `AUTO_STOP_US_REPLACE_ALTERNATIVE` | 빈 값(비활성) | 위 두 포지션의 취소·잔여 재주문 추가 승인 `CINF_EVRG_REPLACE_20261224`만 인식. `AUTO_STOP_US_REPLACE_ENABLED=true`와 같은 재시작에서 적용한다. 아래 "2026-12-24 LIVE 2단계" |
| `KIWOOM_TIMEOUT_SECONDS` | 15 | 기존 키움 HTTP timeout. 자동 손절 주문 브로커는 30초를 넘으면 생성을 거부한다 (lease 90초 안에 응답 판정) |

LIVE 전송은 다음을 **모두** 충족해야 한다. 주문·취소 직전마다 다시 확인한다.

- `AUTO_STOP_US_MODE=LIVE`
- `KIWOOM_WEB_ENABLED=true`
- `KIWOOM_TRADING_ENABLED=true`
- `ACCOUNT1_ORDER_ENABLED=true` (이 값만으로 Scanner 미국 수동 매수는 열리지 않는다. 수동 매수에는 별도 `SCANNER_US_BUY_ENABLED`가 필요하다: docs/scanner_buy_orders.md)
- `SCANNER_ORDER_JOURNAL_PATH` 설정
- account1 프로필이 `mode=real`이고 `REAL_BASE_URL`
- 전체 긴급 중지가 꺼져 있음
- `AUTO_STOP_US_VERIFIED_CONTRACTS`에 `USA20101_QUOTE_TIME`, `UST21070_SELLABLE`, `UST21150_STATUS`가 모두 있음

자동 취소는 위 조건에 더해 `AUTO_STOP_US_REPLACE_ENABLED=true`와 `UST20003_PARTIAL_CANCEL` 검증이 필요하다. 대체 승인 포지션(CINF·EVRG)은 이 검증 대신 `AUTO_STOP_US_REPLACE_ALTERNATIVE` 승인을 쓴다.

## API 계약 게이트 (`AUTO_STOP_US_VERIFIED_CONTRACTS`)

검증되지 않은 증권사 응답 해석에 기대는 LIVE 기능은 코드에서 막는다. 운영자가 아래 절차로 확인한 이름만 env에 적는다. 이름이 틀리면 무시된다.

| 이름 | 확인 방법 | 없을 때 LIVE 동작 |
|---|---|---|
| `USA20101_QUOTE_TIME` | 조회 전용 스크립트 `quote` | LIVE 신규 매도 차단 |
| `UST21070_SELLABLE` | 조회 전용 스크립트 `balance` | LIVE 신규 매도 차단 |
| `UST21150_STATUS` | 조회 전용 스크립트 `orders` (과거 수동 주문 내역으로) | LIVE 신규 매도 차단 |
| `USA20101_BID` | 조회 전용 스크립트 `quote` + 앱 호가 비교 | 매수1호가 미사용(현재가 기준) |
| `UST20001_SELL` | account1 직접 실매도·체결 대조 | 기본 LIVE 1주·1종목 제한. 별도 대체 승인 적용 중에는 아래 두 원본의 최초 매도만 허용 |
| `UST20003_PARTIAL_CANCEL` | 실주문 필요: 부분체결 후 취소 | 자동 취소·재주문 차단 (알림만) |
| `POST_CLOSE_EXPIRY` | 실주문 필요: 마감까지 미체결 주문 관찰 | 전날 주문이 있던 이벤트의 이월 재주문 대신 NEEDS_REVIEW |

`GET /api/auto-stop/health`의 `missing_live_contracts`, `live_qty_cap`, `live_cancel_block_reason`에서 현재 상태를 본다.

## SHADOW 가상 체결 모델

SHADOW는 LIVE와 같은 상태 머신을 쓰고 브로커만 `ShadowBroker`로 바꾼다. `ShadowBroker`는 주문 클라이언트를 갖지 않으며 실계좌 시세·잔고 조회만 한다.

| 모델 | 체결 판정 |
|---|---|
| `NEXT_QUOTE` (기본) | 주문을 만든 시세보다 **뒤의** 시세(`as_of`가 더 큼)에서 현재가 ≥ 지정가면 전량 체결. 같은 시세로는 체결하지 않는다 |
| `IMMEDIATE` | 주문 시점 시세로 바로 판정 (낙관적, 테스트용) |
| `STRESS` | 원주문은 60초 뒤 절반만 체결, 취소는 요청 90초 뒤에 확정, 재주문은 `NEXT_QUOTE`. 부분체결·취소 지연·재주문 경로를 SHADOW에서 돌려 보기 위한 모델 |

- 가상 체결가는 지정가로 기록한다. 실제 체결가가 아니다.
- **가상 체결 결과는 실제 체결률이나 실현손익으로 보고하지 않는다.** 일일 보고와 화면에 이 문구가 함께 표시된다.
- 가상 주문마다 만든 시점의 `fill_model`과 `shadow_replace_enabled`를 기록한다(`details.shadow`). 운영 중 모델을 바꿔도 기존 주문은 만든 모델로 판정·집계한다.
- 모델·SHADOW 재주문 스위치가 바뀌면 첫 tick에서 감사 기록(`auto_stop_audit`, action `shadow_config`)과 WARN 알림을 남긴다.
- **NEXT_QUOTE와 STRESS 결과를 합쳐 성과로 평가하지 않는다.** 일일 보고는 모델별로 따로 집계한다.

### STRESS 검증 절차 (선택, NEXT_QUOTE 5거래일 운영과 분리)

1. NEXT_QUOTE 5거래일 보고를 먼저 확정한다.
2. 장 시작 전에 `AUTO_STOP_US_SHADOW_FILL_MODEL=STRESS`, `AUTO_STOP_US_SHADOW_REPLACE_ENABLED=true`로 재시작한다. `AUTO_STOP_US_REPLACE_ENABLED`(LIVE)는 `false` 그대로 둔다.
3. 그날 보고의 `[STRESS]` 행에서 부분체결 → 가상 취소(90초 지연) → 재주문 → 종료 흐름을 확인한다.
4. 장 마감 후 `NEXT_QUOTE`, `SHADOW_REPLACE_ENABLED=false`로 되돌린다.
5. STRESS로 진행된 SHADOW 포지션은 손절 진행·종료 상태라 LIVE로 전환할 수 없다(ACTIVE만 전환 가능). 전환하더라도 Shadow 주문·이벤트는 복사하지 않는다.

## 전체 긴급 중지 (kill switch)

- 화면의 `전체 긴급 중지` 또는 `POST /api/auto-stop/kill-switch {enabled, confirmation, reason}`.
  - 설정: 확인 문구 `STOP` + 사유 필수. 해제: `RESUME`.
  - 저널 SQLite(`auto_stop_runtime.kill_switch`)에 저장돼 **서버 재시작 후에도 유지**된다. env 변경·재시작 없이 즉시 반영된다.
  - 설정·해제는 감사 기록(`auto_stop_audit`, 요청자 IP 포함)과 URGENT 알림을 남긴다.
- 켜져 있으면:
  - 신규 매도, 자동 취소, 재주문을 하지 않는다. 주문·취소 선점 트랜잭션 안에서 확인하므로 판단 직후 켜져도 전송되지 않는다.
  - 주문 상태 대조와 잔고 동기화는 계속한다.
  - **이미 접수된 주문은 자동으로 취소하지 않는다.** 필요하면 키움 앱에서 취소한다.
- **긴급 중지는 이미 전송 중이거나 증권사에 접수된 주문의 취소를 보장하지 않는다.** 선점 트랜잭션을 지나 HTTP 요청이 나간 주문(SENDING)과 접수된 주문(SUBMITTED·PARTIAL_FILLED·CANCEL_*)은 그대로 체결될 수 있다. 긴급 중지 직후 화면의 진행 중 주문과 키움 앱 주문내역을 확인하고, 멈춰야 할 주문은 앱에서 직접 취소한다.
- 기존 env 스위치와 종목별 `일시중지`는 그대로 동작한다.

## 저널 스키마와 Migration

- 자동 손절 테이블·인덱스는 `SCANNER_ORDER_JOURNAL_PATH` SQLite에만 있고, **저널 전용 Alembic**(`trading/auto_stop/journal_migrations`, 리비전 `as0001`, 버전 표 `auto_stop_alembic_version`)으로만 만든다. 운영 DB의 `alembic/`, `alembic_version`, `init_db()`와 설정·이력을 공유하지 않는다.
- **런타임(스케줄러 tick, 웹 API, `AutoStopStore` 생성자)은 DDL을 실행하지 않는다.** 스키마 확인은 저널을 `mode=ro`로 열어 버전·객체만 보고, 저널 파일이 없으면 만들지 않는다. store 연결은 `mode=rw`라 파일이 없으면 실패한다.
- Migration은 앱 시작·스케줄러·API에서 자동 실행하지 않는다. 배포 작업으로만 실행한다.

| 스키마 상태 | OFF | SHADOW | LIVE |
|---|---|---|---|
| 준비됨 (`as0001`) | 기존 주문 대조·잔고 동기화 | 정상 | 정상 (다른 LIVE 조건 충족 시) |
| 없음 (자동 손절 객체 0) | 건너뜀, health에 Migration 필요. Scanner 정상 | 감시·가상 주문 없음, WARN 알림 (하루 1회) | 모든 신규 매도·취소·재주문 없음, URGENT 알림 |
| 버전 불일치·버전 없음, 구조는 대조 가능 | 기존 주문 대조만, 신규 주문 없음 (LIVE 미확정 주문이 있으면 URGENT) | 대조만, WARN | 대조만, URGENT |
| 구조 손상 (대조 불가) | URGENT: 키움 앱에서 직접 확인 | 같음 | 같음 |

LIVE 전송 조건(`live_order_block_reason`)에도 스키마 확인이 들어 있어, 주문·취소 선점 직전에 다시 검사한다.

### Migration 실행 (배포 작업, 앱 정지 상태)

```bash
python -m scripts.auto_stop_journal_migrate --backup-dir /var/backups/mystockapp --check   # 사전 점검만 (변경 없음)
python -m scripts.auto_stop_journal_migrate --backup-dir /var/backups/mystockapp           # 실행
```

- 사전: 대상 경로 확인(파일이 없으면 중단, 새 저널은 `--allow-create`일 때만), 무결성 검사, 테이블별 건수·내용 해시, 미확정 주문(`scanner_buy_orders` SENDING/UNKNOWN, 자동 손절 미확정) 확인, 기존 스키마 기록. 미확정 주문이 있으면 증권사 주문내역을 확인한 뒤 `--allow-unresolved`로만 진행한다.
- 백업: `scripts/auto_stop_journal_backup`으로 읽기 전용 원본에서 사본을 만들고 무결성을 검사한다 (권한 600).
- upgrade: 전체가 `BEGIN IMMEDIATE` 트랜잭션 하나다. 실패하면 DDL과 버전 기록이 함께 롤백되고 원본은 그대로다.
  - 자동 손절 객체가 없으면 v1 DDL을 실행한다.
  - 이전 자체 DDL 방식으로 이미 만들어진 저널은 객체 목록·정의(`sqlite_master`)가 v1과 정확히 같고 무결성·외래키 검사를 통과할 때만 버전을 기록한다. 하나라도 다르면 중단한다. 구조 검증 없는 `alembic stamp`는 하지 않는다.
  - 재실행은 아무것도 바꾸지 않는다. downgrade는 지원하지 않는다 (주문 기록 삭제가 되므로).
- 사후: 버전 `as0001`, 무결성, 기존 테이블 건수·해시·정의 불변, 신규 테이블·인덱스 구조, `scanner_buy_orders` 읽기, 런타임 `schema_status` 준비 확인. 보고서 JSON(권한 600)을 백업 폴더에 남긴다 (행 내용 없음).
- 종료 코드: 0 성공, 2 사전 점검 실패, 3 Migration 실패(롤백), 4 사후 검증 실패. 0이 아니면 운영 배포·SHADOW 전환을 하지 않는다.
- **실패해도 백업으로 자동 복원하지 않는다.** 실제 주문 기록이 있을 수 있는 저널을 과거 사본으로 덮지 않는다. 원인을 확인하고 사람이 판단한다.
- 기존 `scanner_buy_orders` 테이블은 이전과 같이 Scanner 매수 모듈이 처음 쓸 때 스스로 만든다 (이번 변경 범위 밖, 정의 불변).

## 시세 장애 격리와 복구 (2026-11-26)

### 배경: 2026-11-25 SHADOW 첫날 FAIL

- 미국 정규장 tick 780/780(최대 간격 30.8초)은 정상이었지만 유효 시세 감시는 73/734회였다 (CINF 53/390, EVRG 20/344). 일반 감시 시세 실패 6회 뒤 00:46:57 KST부터 전체 신규 손절 진입이 보류됐고 장 종료까지 풀리지 않았다 (회복 확인 실패 246회). 자동 손절 주문·이벤트는 0건.
- 재현된 코드 문제 (배포 커밋 `6f196f5`):
  1. 시세 연속 오류 카운터가 종목 공통이었다. 두 종목의 실패가 합쳐져 임계값에 도달했다.
  2. 회복 확인(`_probe`)이 ID 기준 첫 포지션(CINF)만 반복 조회했다. CINF가 계속 실패하면 EVRG의 정상화를 확인할 방법이 없었다.
  3. 회복 확인은 `broker.quote()` 반환만으로 카운터를 0으로 만들었다 (시각·나이·종목 검증 없음).
  4. 시세 감시 다음 시각이 '마지막 성공 완료 시각 + 60초'라 30초 tick·응답 지연과 겹치면 간격이 약 90초로 늘었다.
  5. `QuoteUnavailable` 로그에 예외 이름만 남아 최초 원인을 알 수 없었다. 예외로 끝난 호출의 HTTP 429 는 집계되지 않을 수 있었다. 회복 확인 실패는 일일 보고에 들어가지 않아 장애 규모가 작게 보였다.
- **최초 키움 API 장애의 원인은 아직 확인되지 않았다.** 그래서 모든 오류를 종목별 장애로 보지 않는다.
  - 코드 경로로 좁힌 범위 (원인 확정 아님): 기록된 예외 이름이 `QuoteUnavailable` 이므로 `LiveStopSellBroker.quote()` 안에서 났다. 키움 HTTP 오류·응답 코드 오류·JSON 오류를 감싼 '시세 조회 실패'이거나, 응답 해석 실패(종목·거래소 불일치, 현재가, 1호가 필드)다. 당시 코드에서 requests 네트워크 예외와 브로커 생성(토큰 발급) 실패는 다른 예외 이름으로 남으므로 해당하지 않는다.
  - 후보 중 하나: 자동 손절 조회 경로(`runner.live_reader`)는 응답 코드 8005(토큰 무효)를 받아도 캐시 토큰을 강제 재발급하지 않는다 (보유 화면 경로 `web/kiwoom_holdings` 는 재발급한다). 이번 수정은 8005 를 `auth`(SYSTEM)로 분류·기록만 하고 재발급 동작은 바꾸지 않았다. SHADOW 재검증의 `return_code` 기록으로 확인한 뒤 별도로 결정한다.

### 오류 범위 분류 (`quote_health.classify`)

| 범위 | 분류(category) | 종목 카운터 | 전체(공통) 카운터 |
|---|---|---|---|
| SYSTEM | `auth`(HTTP 401/403, 키움 응답 코드 8005 '토큰 무효'), `rate_limit`(429 재시도 소진), `http_5xx`, `network`, `timeout`, `response_format`(JSON 아님·형식 오류), `broker_init`(토큰 발급 등 브로커 생성 실패) | +1 | +1 |
| UNKNOWN | `kiwoom_api_error`(return_code≠0, 코드 기록), `http_error`(그 밖의 HTTP 상태), `quote_unavailable`(원인 정보 없음), `unexpected` | +1 | +1 (범위 미확정) |
| SYMBOL | `symbol_mismatch`, `exchange_mismatch`, `price_parse`, `orderbook_field`, 검증 실패 `price_invalid`·`no_quote_time`·`not_trading_day`·`not_today`·`pre_open`·`future_time`·`stale` | +1 | 0, 응답이 왔으므로 공통 카운터를 0으로 (보류 중 제외) |

- 공통 카운터는 기존 `auto_stop_runtime.api_errors.quote` 를 그대로 쓴다. 유효 시세나 종목 단위 응답(검증 실패 포함)이 오면 0이 되므로, 다른 종목이 정상 응답하는 동안의 한 종목 반복 실패는 전체 장애로 번지지 않는다. 연속 5회면 전체 시세 보류(`quote_global_hold`)에 들어간다.
- 실제 응답에 없는 정보는 만들지 않는다. 키움 오류의 HTTP 상태·응답 코드는 `KiwoomError` 속성(`kind`, `http_status`, `return_code`)으로 전달된다 (메시지 형식은 기존과 같다).

### 전체 보류 (Global Safety Gate)

다음 중 하나면 모든 종목의 신규 손절 진입·주문·취소·재주문을 보류한다. 기존 주문 대조, 잔고 동기화(잔고 보류가 아니면), 모든 종목의 회복 조회는 계속한다. Kill Switch·API 계약 게이트·LIVE 차단은 이와 별개로 그대로 동작한다.

| 사유 | 조건 | 해제 |
|---|---|---|
| `balance` / `status` / `orders` | 잔고·주문 상태·주문내역 연속 오류 5회 | 해당 조회 성공 (잔고·주문내역은 주기 60초 회복 조회, 주문내역은 종목 순환) |
| `quote_system` | 시세 공통 카운터 5회 (SYSTEM/UNKNOWN) | 아래 "시세 장애(incident) 해제 조건" |
| `quote_broad` | 감시 종목(일시중지 제외) 중 장애(FAULT·RECOVERING) 종목이 2개 이상이면서 절반 이상 | 아래 "시세 장애(incident) 해제 조건" (종목 추가로 비율이 낮아져도 해제하지 않음) |

보류 구간은 감사 기록(`global_hold`)으로 남기고 일일 보고에서 합계 시간을 보여 준다.

### 시세 장애(incident) 보존과 해제 조건 (2026-11-27 Codex 리뷰 P1 반영)

- 시세 보류는 `auto_stop_runtime.quote_global_hold` 에 **원인(`triggers`, `reason`)·영향 범위(`affected`)·대상별 복구 증거**와 함께 보존한다. tick 사이, 프로세스 재시작 사이에 유지된다. 카운터·streak·incident 갱신은 한 트랜잭션(`AutoStopStore.runtime_txn`)으로 한다.
- 영향 대상
  - `quote_system`: 임계값에 도달한 연속 오류 구간(`quote_error_streak`)에서 SYSTEM/UNKNOWN 오류를 낸 포지션 전부. 보류 중 새로 SYSTEM/UNKNOWN 오류를 낸 포지션도 추가되고, 이미 대상이면 증거를 처음부터 다시 모은다(백오프가 끝난 뒤 다시 실패한 경우 포함).
  - `quote_broad`: 발생 시점의 장애(FAULT·RECOVERING) 종목. 이후 정상 종목이 추가돼 비율이 낮아져도 대상은 빠지지 않는다.
  - 기존 카운터 이행(`legacy_common_counter`): 이행 시점에 감시 중이던 모든 포지션.
  - 종목 추가·일시중지·관리 종료(DISABLED·SOLD·EXTERNAL_CLOSED·NEEDS_REVIEW)는 대상을 빼지 않는다.
- 대상별 복구 증거 (조회하지 않은 tick 은 증거가 아니다)

| 대상 원인 | 필요한 증거 |
|---|---|
| `system` (SYSTEM/UNKNOWN 오류, legacy) | 요청한 종목·거래소와 일치하고 시세 시각이 전진하는 **유효 시세를 서로 다른 tick 에서 2회**. 그 사이 그 대상에서 SYSTEM/UNKNOWN 오류가 나면 처음부터 |
| `broad` (관리 중 ACTIVE·EXITING) | 위 유효 시세 2회 + 그 종목의 회복 상태 OK |
| `broad` (관리 종료) | 위 유효 시세 2회 |

- 2026-11-27 2차 리뷰 반영: 응답 수신·유효 시세 회복·전체 장애 해제를 따로 센다 (`affected.*.responses`, 통계 `incident_response` / `affected.*.evidence_ticks`, 통계 `incident_evidence` / 통계 `incident_release`). 종목 단위(SYMBOL) 응답 — 오래된 시세, 같은 시세 시각 반복, 종목·거래소 불일치, 무효 가격, 시세 시각 누락, 당일 정규장이 아닌 시세 — 은 **응답 수신으로만** 기록하고 복구 증거로 쓰지 않는다.
- 새 SYSTEM 또는 UNKNOWN 오류가 나면 같은 트랜잭션에서 그 대상의 증거 초기화, 공통 정상 라운드 초기화(`rounds_ok=0`), 원인·발생 시각 갱신(`last_error`, `last_system_error_at`)을 한다.

- 해제 = **모든 영향 대상의 증거 충족** + **공통 시세 경로 2회 연속 정상 라운드**(서로 다른 tick, 각 tick 에 새 유효 시세 1건 이상, SYSTEM·UNKNOWN 오류 0건. 실패만 있는 tick 은 처음부터, 같은 시세 반복만 있는 tick 은 중립). 특정 종목의 정상 응답만으로, 또는 다른 종목의 정상 조회만으로 해제하지 않는다.
- 같은 tick 에 정상 응답과 SYSTEM 또는 UNKNOWN 오류가 섞이면 그 tick 은 정상 라운드가 아니다.
- 조회 상태 구분 (종목 레코드 `last_observation`, 대상 `last_status`): `ok`(정상 조회), `failed`(조회 실패·검증 실패), `skipped_backoff`(429 백오프로 조회하지 않음), `skipped_budget`(tick 시간 예산 초과로 조회하지 않음), `paused`(종목 일시중지), `recovering`(복구 확인 중), `recovered`(복구 완료). `skipped_*`·`paused` 는 증거가 아니다. 시간 예산으로 미룬 종목은 다음 tick 에 예정 시각 순으로 먼저 조회한다.
- 일반 감시 대상이 아닌 영향 대상(일시중지, 관리 종료, 다른 모드)은 **읽기 전용 대체 확인 경로**(`_incident_probe`)로 계속 조회한다. 일반 감시와 같은 `validate_detail`(종목·거래소 일치, 양수 가격, 시세 시각 존재, 당일 정규장, 개장 이후, 120초 이내)을 쓰고, 증거 규칙도 같다(시각 전진 유효 시세, 서로 다른 tick 2회). 트리거·주문은 없다. 일시중지 종목은 종목 회복 상태도 함께 갱신한다 (일시중지는 트리거·주문만 멈춘다).
- 검증 범위 차이: 주문·취소 근거 시세(`_confirmed_quote`)는 위 검증에 더해 직전 유효가 대비 ±25% 급변 시 재조회·잔고 확인을 한다. 읽기 전용 대체 경로는 거래에 쓰지 않으므로 급변 재조회·잔고 확인을 하지 않는다 (복구 증거로만 쓰며, 그 종목이 다시 거래 판단에 들어갈 때는 일반 감시의 전체 검증을 거친다).
- **운영자 조치 절차 (증거를 얻을 수 없는 경우)**: 영향 대상 종목이 상장폐지 등으로 더 이상 시세를 낼 수 없으면 incident 는 해제되지 않는다(안전 쪽). 운영자 조치만으로 미검증 장애를 정상으로 보지 않으며, 이 기능에는 수동 해제 API 가 없다.
  1. health 의 `quote_incident_unresolved` 와 `recent_quote_errors`(category·http_status·return_code)로 원인을 확인하고 기록한다.
  2. 조회 전용 스크립트(`scripts/auto_stop_readonly_probe.py quote`)로 해당 종목과 다른 보유 종목의 시세를 확인한다 (주문 없음).
  3. 자동 손절 보호가 필요하면 키움 앱에서 직접 관리하고, 자동 손절은 `AUTO_STOP_US_MODE=OFF` 로 끈다 (기존 주문 대조는 계속).
  4. 저널의 `quote_global_hold` 를 손으로 지우거나 고치지 않는다. 코드로 해제 조건을 바꿔야 하면 별도 리뷰를 거친다.

### 종목별 상태 머신 (`auto_stop_runtime.quote_health:{mode}`, 포지션 ID 기준)

```
OK ──(이 종목 연속 오류 5회)──> FAULT ──(유효 시세 1회)──> RECOVERING ──(더 새로운 시세 시각의 유효 시세)──> OK
RECOVERING ──(오류)──> FAULT          RECOVERING ──(같은·더 오래된 시세 시각)──> RECOVERING (복구 근거 아님)
```

- 일반 감시·회복 조회·주문 직전 시세는 모두 `_confirmed_quote` 하나로 검증한다: 종목·거래소 일치, 양수 가격, 당일 정규장, 개장 이후, 120초 이내, 급변(±25%) 재조회·잔고 확인. `bid_tm` 갱신만으로 거래 가능을 확정하지 않는다 (거래정지 필드 미확인 → 시세 나이로 감지).
- 시세를 얻지 못했거나 검증에 실패한 tick 에서는 임계값 전이라도 그 종목 시세를 트리거·주문에 쓰지 않는다.
- FAULT·RECOVERING 종목: 트리거, 신규 주문, 자동 취소(재주문 목적)를 하지 않는다. 이미 걸린 주문은 대조만 한다 (취소하면 재주문 근거 시세가 없어 보호를 잃는다).
- 저장된 종목 상태 OK 는 주문·취소의 필요조건일 뿐이다. 주문 직전과 재주문 목적 취소 직전에는 새 시세를 같은 `_confirmed_quote` 로 검증한다 (아래 "재주문 목적 취소 전 검증").

### 공통 실행 게이트 (2026-11-27 Codex 2차 리뷰 P1 반영)

신규 매도·재주문(`claim_sell`)과 재주문 목적 취소(`claim_cancel`)는 같은 불변 조건을 지킨다.

| 불변 조건 | 확인 위치 |
|---|---|
| 마감 cutoff 이후 신규 매도·재주문 목적 취소 금지 (정규장 종료 포함) | 선점 트랜잭션 게이트 |
| 유효하지 않은 lease 로 선점 금지 (만료, 다른 작업자 보유) | 선점 트랜잭션 (`_check_lease`, 잠금 획득 후 시각) |
| 일시중지 종목의 신규 매도·자동 취소 금지 | 게이트 (`auto_paused`) |
| 미확정 주문이 있으면 중복 매도 금지 | `claim_sell` (같은 모드·종목 미확정, 직전 주문 상태) |
| 사전 검증 이후 주문·체결·관리 수량이 바뀌면 그 검증을 쓰지 않음 | 게이트 스냅샷 비교 |
| 유효하지 않은·유효기간이 지난 시세를 주문 근거로 쓰지 않음 | `_confirmed_quote` + 게이트 시세 신선도 |
| 재주문 불가능이 사전에 확인된 주문은 취소하지 않음 | 취소 전 검증 + 게이트(재주문 스위치·한도) |
| 확인되지 않은 시스템 장애를 자동 해제하지 않음 | incident 해제 조건 |
| 결과 불명이면 자동 재전송하지 않음 | 기존 UNKNOWN / CANCEL_UNKNOWN 정책 |

- 게이트는 SQLite 쓰기 잠금(BEGIN IMMEDIATE)을 얻은 **뒤** 주입된 시계(`Engine.clock`, 테스트는 FakeClock)로 현재 시각을 다시 읽어 판단한다. 사전 검증 때 얻은 `now`·market clock 을 재사용하지 않는다. 잠금 대기 동안 흐른 시간도 반영된다.
- 같은 트랜잭션에서 다시 확인하는 것: lease 소유·만료, 정규장·거래일·cutoff, 현재 운영 모드, 긴급 중지, 전체 보류(잔고·주문상태·주문내역·시세 연속 오류, 시세 incident), 종목 시세 상태, 실거래·SHADOW 재주문 스위치와 API 계약(`guard`), 포지션 상태·`auto_paused`, 청산 이벤트 상태, 사전 검증 스냅샷과 최신 DB 일치(포지션 관리 잔여·누적 체결·최초 수량, 이벤트 상태·다음 주문 종류·재주문 횟수, 취소면 주문 상태·누적 체결·미체결 잔량·주문 수량·주문번호·취소 거부 이력), 사전 검증 시세의 당일 정규장 여부와 신선도(120초), 취소면 재주문 한도.
- 스냅샷이 하나라도 다르면 선점을 거부하고 기존 주문 상태를 유지한다 (같은 PARTIAL_FILLED 여도 누적 체결·잔량이 바뀌면 거부). 다음 tick 에 주문 대조부터 다시 하고 새로 검증한다.
- 트랜잭션 안에서는 네트워크 호출을 하지 않는다 (DB 읽기·쓰기와 env 재확인만).

### 주문 종류별 안전 조건 매트릭스 (2026-11-27 Codex 3차 리뷰 반영)

주문 종류: `ORIGINAL`(첫 매도), `REPLACE`(취소 확정 후 잔여 재주문), `CARRY_OVER`(다음 정규장 첫 매도), `CANCEL_FOR_REPLACE`(재주문 목적 취소). 게이트는 호출부의 주문 종류와 이벤트의 실제 다음 주문 종류가 같은지 확인하고(취소 제외), 알 수 없는 종류·최신 설정 조회 실패는 거부한다(fail closed). 최신 설정은 선점 트랜잭션 안에서 **한 번** 읽고, `claim_*` 의 재주문 한도·lease 판단도 같은 설정 객체를 쓴다.

✓ = 적용(사전 검증 후 바뀌면 거부), – = 해당 없음, 정책 = 기존 정책 유지. 매개변수화 테스트: `tests/test_auto_stop_gate_matrix.py`.

| 조건 | ORIGINAL S/L | REPLACE S/L | CARRY_OVER S/L | CANCEL_FOR_REPLACE S/L |
|---|---|---|---|---|
| lease·현재 시각 (잠금 획득 후 시각) | ✓/✓ | ✓/✓ | ✓/✓ | ✓/✓ |
| 정규장·cutoff | ✓/✓ | ✓/✓ | ✓/✓ | ✓/✓ |
| 운영 모드 = 주문 모드 | ✓/✓ | ✓/✓ | ✓/✓ | ✓/✓ |
| Kill Switch | ✓/✓ | ✓/✓ | ✓/✓ | ✓/✓ |
| 주문 활성화 스위치 (KIWOOM_TRADING_ENABLED·ACCOUNT1_ORDER_ENABLED 등) | –/✓ | –/✓ | –/✓ | –/✓ |
| 재주문 스위치 (LIVE `REPLACE_ENABLED` / SHADOW `SHADOW_REPLACE_ENABLED`) | –/– | ✓/✓ | –/– | ✓/✓ |
| 세션·이벤트 재주문 한도 | –/– | ✓/✓ | –/– | ✓/✓ |
| 이월 정책 (이월 횟수 한도, 오늘 세션 이월, LIVE `POST_CLOSE_EXPIRY`) | –/– | –/– | 정책/정책 | –/– |
| API Contract Gate (`LIVE_REQUIRED`, 취소는 `UST20003_PARTIAL_CANCEL` 추가) | –/✓ | –/✓ | –/✓ | –/✓ |
| 전체·종목 장애 보류 | ✓/✓ | ✓/✓ | ✓/✓ | ✓/✓ |
| 포지션·이벤트 상태 | ✓/✓ | ✓/✓ | ✓/✓ | ✓/✓ |
| 일시중지 | ✓/✓ | ✓/✓ | ✓/✓ | ✓/✓ |
| 주문·체결·잔량·관리 수량 변경 (스냅샷) | ✓/✓ | ✓/✓ | ✓/✓ | ✓/✓ |
| 최신 주문 수량·금액 상한, LIVE 수량 제한 (취소는 계획된 재주문 기준) | ✓/✓ | ✓/✓ | ✓/✓ | ✓/✓ |
| 시세 유효성 (당일 정규장, 120초) | ✓/✓ | ✓/✓ | ✓/✓ | ✓/✓ |
| Scanner 미확정 매수 (같은 account1·종목) | –/✓ | –/✓ | –/✓ | –/✓ |

해당 없음의 이유
- 주문 활성화 스위치·API Contract Gate·Scanner 미확정 매수 (SHADOW): SHADOW 는 실계좌 주문 클라이언트가 없고(가상 주문만), 실계좌 주문 상태와 충돌하지 않는다. 기존 SHADOW 정책과 같다.
- 재주문 스위치·재주문 한도 (ORIGINAL, CARRY_OVER): 재주문이 아니다. 재주문 카운터를 올리지 않는 기존 정책(주문 종류와 카운터 표)과 같다.
- 이월 정책 (CARRY_OVER 외): 이월 주문에만 해당한다. `_rollover` 가 이월 시 확인하는 조건(이월 횟수, LIVE `POST_CLOSE_EXPIRY`)을 선점 때 다시 확인한다. 이월 주문의 적용 조건: 직전 정규장에 이벤트의 모든 주문이 종료·체결 확정되어 CARRY_OVER 대기였고, 다음 정규장에 이월 횟수가 한도 이내이며, 이전 주문 이력이 있을 것 (없으면 ORIGINAL).

### 외부 주문 판정 (2026-12-07 Codex 통합 리뷰 LIVE_BLOCKER 반영)

LIVE 최초·이월 매도 전(`_send`)과 재주문 목적 취소 전(`_replace_precheck`)에 같은 함수 `Engine._external_blockers`로 같은 종목의 당일·전일 주문내역을 판정한다.

- **내부 주문 귀속**: `(거래일, 정규화 주문번호)`로 찾는다. 저널 `order_date`(뉴욕 거래일)와 주문내역 `ord_dt`를 숫자만 남겨 비교한다. 취소 주문번호도 같은 거래일로 귀속한다.
  - **주문번호 정규화 (2026-12-08 Codex 재리뷰 89c7744 P1)**: 주문 클라이언트는 접수 번호를 받은 그대로(`1000`) 저널에 남기고, 주문내역 조회는 9자리(`000001000`)로 정규화한다. 수정 전에는 문자열 그대로 비교해, 저널 FILLED 10주와 브로커 CANCELLED·체결 0주의 충돌이 '다른 외부 종결 주문'으로 분류되고 새 10주 매도가 전송됐다. 이제 저널·주문내역의 원주문·취소 번호를 모두 `order_consistency.canonical_order_number`(= `kiwoom_execution_evidence.order_number` 규칙, UST20001 검증 스크립트와 공통)로 정규화한 값으로만 비교한다. 저장된 원본 번호는 고치지 않는다(증거 보존, 기존 운영 저널도 비교 시점에만 정규화).
  - 번호를 해석할 수 없으면 귀속 불명으로 막는다: 브로커 행 `attribution_unknown`, 저널 LIVE 주문 `journal_number_unparseable`(모든 종목). 저널의 여러 주문(또는 원주문·취소 번호)이 정규화 후 같은 키면 그 키의 행을 `attribution_conflict`로 막는다.
  - 같은 주문번호라도 거래일이 다르면 별도 주문이다. 과거 내부 주문번호로 외부 미체결을 가리지 않는다.
  - 귀속된 행인데 종목·방향(SELL)·계좌(account1, 값이 있을 때)가 다르면 귀속을 확정할 수 없으므로 막는다(`attribution_conflict`).
  - **자기 주문도 상태·수량 검사를 거친다 (2026-12-08 Codex 재리뷰 d1908a4 P1)**: 수정 전에는 자기 주문으로 귀속되면 바로 건너뛰어, 저널 FILLED(포지션 SOLD)인 앞선 매도가 브로커에서 OPEN·잔여 10 또는 REJECTED·잔여 1로 보여도 새 매도를 보냈다.
    - 원 주문번호·취소 주문번호 행 모두: contradiction이면 막는다(`own_contradiction`).
    - 원 주문번호 행은 저널 기록과 비교한다(`Engine._own_order_conflict`). 브로커 주문 수량 ≠ 저널 요청 수량, 저널이 확정(FILLED·CANCELLED·REJECTED)인데 브로커가 같은 이름의 closed가 아니거나 체결 수량이 다름, 저널 NOT_SENT인데 브로커 행이 있음 → 막는다(`own_state_conflict`).
    - 저널이 미확정(SUBMITTED·PARTIAL_FILLED·CANCEL_*·UNKNOWN)이면 브로커가 live·closed·unresolved 어느 쪽이든 주문 대조가 따라잡으므로 막지 않는다(정상 추적·취소 흐름 유지).
    - 막을 때 저널 상태를 고치거나 잠금을 풀지 않는다. 신규 브로커 매도 0회, NEEDS_REVIEW·URGENT 알림.
- **상태·수량 공통 판정** (`trading/auto_stop/order_consistency.classify`, 2026-12-07 Codex 재리뷰 6d7b83e P1): 상태 이름만 믿지 않고 주문·체결·잔여 수량과 함께 본다. UST20001 검증 매도도 같은 함수를 쓴다. `ExecutionEvidence.normalize`(account2 공용)는 바꾸지 않는다.

  | 판정 | 조건 |
  |---|---|
  | live | OPEN(체결 0·잔여=주문), PARTIAL(0<체결<주문·잔여=주문−체결) |
  | closed | FILLED(체결=주문·잔여 0), CANCELLED(잔여 0·체결<주문), REJECTED(체결 0·잔여 0), MODIFIED(잔여 0) |
  | unresolved | UNKNOWN, 잔여가 남은 MODIFIED |
  | contradiction | 그 밖의 상태·수량 조합, 수량 해석 불가·범위 밖, 알 수 없는 상태. 예: `무효주문`·`취소완료`로 정규화됐지만 잔여 1 |

- **외부 주문이 막는 경우**:
  - 방향과 무관하게 live (기존 기준)
  - 방향과 무관하게 contradiction (`external_contradiction`, fail closed)
  - 매도 또는 방향 불명이고 unresolved (`external_unknown`·`external_modified_remaining`)
- **막지 않는 경우**: closed 행만. 정정으로 새로 생긴 주문은 별도 행으로 판정한다. 매수 방향의 unresolved는 초과 매도 위험이 아니라 기존 기준대로 막지 않는다.
- **처리**:
  - 매도 전 판정에서 막히면 이벤트와 포지션을 NEEDS_REVIEW로 바꾸고 알린다(기존 경로).
  - 취소 전 판정에서 막히면 취소를 보내지 않는다.
  - 주문내역 조회에 실패하면 이번 tick은 보류한다(fail closed, API 오류 집계·연속 오류 알림).
- 테스트: `tests/test_auto_stop_external_orders.py`

### Scanner 미확정 매수 확인

- Scanner 매수의 미확정 정의(`trading/scanner_buy_orders.py`, `store.SCANNER_IN_FLIGHT_SQL`): SENDING, UNKNOWN, 그리고 SUBMITTED 이면서 브로커 최종 상태(FILLED·CANCELLED·REJECTED)가 확인되지 않은 주문(미체결 OPEN·부분체결 PARTIAL·미조회 포함). PREPARED(미전송)·BLOCKED·REJECTED·ABANDONED·RESOLVED_MANUAL 은 증권사에 살아 있는 주문이 아니다.
- LIVE `claim_sell`·`claim_cancel` 의 선점 트랜잭션 안에서 같은 `db` 객체로 확인한다 (`AutoStopStore.scanner_buy_in_flight_db`, 새 연결·중첩 트랜잭션 없음). 사전 검사(`_send`, 취소 전 검증)도 같은 SQL 을 쓴다.
- **객체 판정 (2026-11-27 Codex 4차 리뷰 P1 반영)** — 선점 트랜잭션과 같은 `db` 로 확인하며 스키마를 바꾸지 않는다.
  - 이름은 대소문자 구분 없이 찾는다 (`main.sqlite_master` 에서 `name = 'scanner_buy_orders' COLLATE NOCASE`, SQLite 식별자 규칙과 동일). 유형으로 미리 거르지 않는다.
  - `main` 스키마를 명시한다. 미확정 조회도 `main.scanner_buy_orders` 로 하므로 같은 연결의 TEMP 객체가 실제 표를 가릴 수 없다.
  - `main` 에 그 이름의 객체가 **하나도 없을 때만** "실제 부재 = 미확정 없음"이다. Scanner 매수 모듈은 첫 사용 때 같은 저널에 표를 만들므로, 없다는 것은 그 저널에서 Scanner 매수가 한 번도 준비되지 않았다는 뜻이다. 선점 트랜잭션이 쓰기 잠금을 쥐고 있는 동안 다른 연결은 표를 만들거나 행을 넣을 수 없다.
  - `main` 에 객체가 없는데 TEMP 에만 있으면 신뢰하지 않고 거부한다.
  - 객체 유형이 표 하나가 아니면(VIEW, 같은 이름의 INDEX·TRIGGER 등) 거부한다.
  - 메타데이터 조회 실패, 표가 있는데 미확정 조회 실패(열 누락 등 스키마 불일치, SQLite 오류)는 "부재"로 보지 않고 거부한다.
  - 거부는 모두 `ScannerJournalUnreadable` 이며 LIVE ORIGINAL·REPLACE·CARRY_OVER 매도와 CANCEL_FOR_REPLACE 취소의 선점을 막는다 (sell/cancel 전송 0회). SHADOW 는 증권사로 보내지 않으므로 이 확인을 하지 않는다.
- **읽기 실패 후속 처리 (2026-11-28 Codex 5차 리뷰 P1 반영)** — `ScannerJournalUnreadable` 은 엔진 치명 오류가 아니라 예상 가능한 주문 안전 차단 사유다.
  - 사전 검사(`_send`, `_replace_precheck`)와 최종 선점 게이트가 같은 함수(`Engine.scanner_block_db`)와 같은 사유 문구를 쓴다: `scanner_buy_in_flight: …` / `scanner_journal_unreadable: …`. "미확정 없음(False)"으로 바꾸지 않는다.
  - 이 함수는 `ScannerJournalUnreadable` 만 잡는다. LeaseLost, 저널 자체 손상 등 다른 예외는 기존 정책대로 올라간다 (포괄 `except Exception` 없음). 전송 결과 불명은 기존 UNKNOWN·CANCEL_UNKNOWN 정책 그대로다.
  - 최초·이월 매도 전: 전송하지 않고 이벤트·트리거·잔여를 유지하며 `auto_stop_runtime.order_block:{event_id}`(대기 시작 시각·종류·사유)를 남긴다. 저널 읽기 실패면 URGENT (시간당 1회), Scanner 미확정 매수면 기존 WARN (하루 1회).
  - 재주문 목적 취소 전: cancel 을 보내지 않고 기존 매도 주문을 유지한다. 사전 검사 실패와 최종 선점 거부 모두 `cancel_held` WARN 알림(시간당 1회)과 통계를 남긴다. 기존 주문 대조는 tick 시작의 `_reconcile_all` 이 계속한다.
  - 원주문 취소 확정 후: 대체 매도를 보내지 않고 이벤트·트리거·잔여를 유지하며 `replace_waiting:{event_id}` 에 **실제 사유**를 남기고 URGENT 알림(시간당 1회, 기존 억제 정책)을 보낸다. 반복 tick·재시작에서도 대기 시작 시각(`since`)을 유지한다.
  - 한 이벤트의 차단은 그 이벤트만 건너뛴다. 다른 이벤트의 주문 대조·종료 판정·마감 처리는 계속된다. 저널 읽기 실패는 저널 공통 장애이므로 각 이벤트가 자기 검사에서 똑같이 차단된다 (신규 주문 0).
  - 저널이 정상화되면 다음 tick 에 모든 안전 조건(사전 검사 + 최종 게이트)을 다시 확인해 같은 이벤트로 재주문한다. 장애 상태 수동 초기화나 새 손절 이벤트 생성은 없다.
- **재주문 결과 판정**: 주문 행 생성 ≠ 접수. `_send` 는 (blocked, 사유) 또는 (order, 주문 id) 를 돌려주고, 대기 기록은 실제 주문 상태로 처리한다. 주문 상태 머신의 의미는 바꾸지 않았다.
- **대기 기록 정합성 (2026-11-28 Codex 6차 리뷰 P2 반영)** — `service.reconcile_wait_records`
  - 청산 이벤트가 OPEN 인지와 무관하게 모든 `replace_waiting:*`·`order_block:*` 기록을 실제 주문·이벤트·포지션 상태와 맞춘다. 실행 지점: 매 tick 의 주문 대조 직후(긴급 중지·보류 여부와 무관), `_send` 직후, `resolve_unknown()` 직후.
  - 판정 대상 주문 = 같은 청산 이벤트에서 대기 시작(`since`) 이후 생긴 가장 최근 주문. 기록에 남은 `order_id` 가 다른 이벤트의 주문이거나 더 새 주문으로 대체됐으면 쓰지 않는다 (과거 주문 때문에 현재 대기 기록을 지우지 않는다).
  - **이전 형식 호환 (2026-11-28 Codex 7차 리뷰 P2 반영)**: 이전 버전은 첫 재주문 대기 기록의 `since` 를 주문 생성 뒤 시각으로 저장했다. 기록의 `order_id` 가 아래를 모두 만족하면 `created_at < since` 여도 그 대기 구간의 주문으로 판정 대상에 넣는다 (`_linked_order`). 시간 조건을 모든 주문에서 없애거나 가장 최근 주문을 무조건 고르지 않는다.
    - 주문이 있고, 같은 청산 이벤트·모드·계좌·티커다.
    - 기록 종류와 주문 종류가 맞다: `replace_waiting` → REPLACE, `order_block` → ORIGINAL·CARRY_OVER (기록의 `kind` 와 같음).
    - 그 주문 이후 대기 시작 전까지 같은 이벤트의 다른 주문이 없다. 그 뒤 생긴 주문은 `created_at >= since` 로 따로 조회되므로 더 새 주문이 있으면 그 주문이 판정 대상이다.
    - 하나라도 어긋나면 그 `order_id` 를 쓰지 않고 `link_issue`(order_missing / order_other_event / order_mismatch / order_kind_mismatch / order_superseded)만 기록한다. 확정 결과(rejected·filled 등)를 만들지 않는다.
  - 키마다 한 쓰기 트랜잭션에서 읽고 판정하고, 바뀐 것이 있을 때만 쓴다. 기록을 닫을 때는 같은 트랜잭션에서 `wait_record_closed` 감사 기록을 남긴다 → 반복 실행·중간 재시작에도 결과가 같다.
  - 읽기·정합성 처리일 뿐이다. 주문을 만들거나 주문·이벤트 상태를 바꾸지 않는다 (NEEDS_REVIEW → OPEN 자동 전환 없음, 수동 해제 정책 유지).

  | 판정 대상 주문 상태 | 대기 기록 처리 |
  |---|---|
  | SENDING / UNKNOWN | 유지 (`status=result_unknown`). 자동 재전송 없음, 긴급 알림은 기존 UNKNOWN 알림 |
  | SUBMITTED / PARTIAL_FILLED / CANCEL_* | 접수 확인 → 닫음. 주문 대조는 계속, 실제 잔여는 포지션 기록 |
  | FILLED | 닫음 (이벤트가 DONE 이 돼도 오래된 unknown 기록을 남기지 않음) |
  | REJECTED / NOT_SENT | 이벤트가 OPEN·CARRY_OVER·NEEDS_REVIEW 이면 확인된 최종 결과로 바꿔 유지 (`status=closed`, `outcome`, 실제 잔여). 자동 재주문 없음. 이벤트가 끝나면 닫음 |
  | CANCELLED | 대체 주문이 접수 후 취소됨 → 이 대기 구간을 닫음 (매도 완료로 보지 않음). 잔여 재주문이 필요하면 다음 진행에서 새 대기 구간으로 기록 |
  | 주문 없음 | 이벤트 OPEN·CARRY_OVER·EXITING·잔여>0 이면 유지 (실제 잔여로 갱신). NEEDS_REVIEW·잔여>0 이면 `status=closed`, `replacement_needed=true`. 그 밖(이벤트 종료·잔여 0)은 닫음 |

  - `resolve_unknown()` 감사 기록에 이벤트 상태·실제 잔여·`replacement_needed`(취소 확정인데 잔여가 남음)를 함께 남긴다.

**반대 방향 경쟁 (자동손절 청산 진행 → Scanner 매수) — 교차 시스템 선점 (2026-12-05 구현, B안)**
- 이전 상태 (배포 커밋 `71a14a3` 기준): Scanner 매수 `execute()` 의 선점 갱신(PREPARED→SENDING)이 교차 확인 없이 진행했다. 2026-12-05 Codex 격리 재생에서 "자동손절 매도 먼저 접수 후 Scanner 실행"과 "자동손절 SENDING 커밋 후 브로커 응답 대기 중 Scanner 실행"이 매수·매도를 모두 전송해 FAIL 이었다.
- 사용자 결정 (B안): 살아 있는 매도 주문뿐 아니라 **손절 트리거 발생부터 청산 완료 및 미확정 상태 해소까지** 같은 account1·종목의 Scanner 매수를 막는다.
- 구현 (`trading/auto_stop/buy_guard.py` `auto_stop_buy_block_db`, `trading/scanner_buy_orders.py` `ScannerBuyOrders.execute`):
  1. Scanner 최종 선점은 `BEGIN IMMEDIATE` 로 쓰기 잠금을 먼저 얻고, 같은 연결·같은 트랜잭션에서 자동손절 상태를 확인한 뒤 PREPARED→SENDING 을 커밋한다. 차단이면 같은 트랜잭션에서 미리보기를 `BLOCKED` 로 바꾸고 `details.auto_stop_block`(사유·계좌·종목·청산 이벤트 ID·이벤트/포지션/주문 상태)을 남긴다. 브로커 호출(주문가능수량 재확인·매수)은 모두 커밋 뒤, 트랜잭션 밖에서 한다.
  2. 같은 저널·같은 잠금: 두 시스템 모두 `SCANNER_ORDER_JOURNAL_PATH` 하나를 쓰고, 자동손절의 트리거(`create_event`: ACTIVE→EXITING + 이벤트 OPEN)·주문 선점(`claim_sell`)·취소 선점(`claim_cancel`)도 `AutoStopStore.tx()` 의 `BEGIN IMMEDIATE` 로 커밋한다. 먼저 커밋한 쪽을 나중 쪽이 보고 거부한다.
  3. 범위: `account_profile='account1'`·미국·같은 ticker(공백 제거·대문자 비교). account4·국내·다른 종목은 자동손절 저널을 읽지 않거나 해당 행이 없어 영향이 없다.
  4. 차단 상태 (LIVE 만, 아래 중 하나라도 있으면 차단. SHADOW 행은 제외):
     - 미해결 자동손절 주문: `SENDING`·`SUBMITTED`·`PARTIAL_FILLED`·`UNKNOWN`·`CANCEL_SENDING`·`CANCEL_PENDING`·`CANCEL_UNKNOWN` — 이벤트·포지션이 완료(DONE·SOLD)여도 차단
     - 청산 이벤트 `OPEN`·`CARRY_OVER`·`NEEDS_REVIEW` (트리거 후 주문 전, 재주문 대기, 이월, 사람 확인 대기 포함)
     - 포지션 `EXITING`
     - 닫히지 않은 대기 기록 `auto_stop_runtime` 의 `replace_waiting:{event}`·`order_block:{event}` (`status` ≠ `closed`) — 청산 완료 후에도 남아 있으면 차단. 해제된 기록(값이 JSON `null`)은 `AutoStopStore.runtime_keys()` 와 같은 규칙으로 제외한다. 해석할 수 없거나 객체가 아닌 기록은 거부한다 (2026-12-05 PR #17 리뷰 P2).
     - 판정에 쓰는 mode 는 주문·이벤트·포지션 중 하나라도 LIVE 이면 LIVE 로 본다 (불일치 시 막는 쪽).
     - UST20001 1주 검증 매도 잠금 `auto_stop_runtime.verify:lock:account1` 이 같은 종목 (2026-12-07 Codex 통합 리뷰). 사유 `ust20001_verify_in_flight`. 해석할 수 없으면 fail closed. 아래 "1주 실매도 검증 스크립트" 참고.
  5. Fail closed:
     - 필수 표(`auto_stop_positions`·`auto_stop_exit_events`·`auto_stop_orders`·`auto_stop_runtime`)가 일부만 있거나, 표가 아닌 객체이거나, TEMP 에만 이름이 있거나, 조회가 실패하면 거부한다 (`auto_stop_journal_unreadable`).
     - 표가 **모두** 없고 `auto_stop_` 객체도 없으면 Migration 이전 저널이다. `AUTO_STOP_US_MODE` 가 LIVE 가 아닐 때만 허용하고, LIVE 이면 거부한다.
     - 저널 잠금 대기 초과(`DB_TIMEOUT_SECONDS`, 기본 15초)·I/O 오류는 선점 전 실패로 보고 주문하지 않는다 (미리보기 PREPARED 유지, 409).
  5-1. 미리보기 만료 판정은 쓰기 잠금을 얻고 자동손절 확인을 마친 뒤 **다시 읽은 시각**으로 한다. 잠금 전에 읽은 시각을 쓰면 잠금 대기 중 만료된 미리보기가 전송될 수 있다 (2026-12-05 PR #17 리뷰 P1, 기존 코드에도 있던 판정 방식).
  6. 미리보기(`prepare`)도 같은 판정을 읽기 스냅샷으로 먼저 해 화면에 사유를 보여 준다. 최종 판단은 항상 `execute()` 선점 트랜잭션이다.
  7. 표시: API 는 409 와 함께 사유·계좌·종목·청산 이벤트 ID·상태를 담은 문구를 돌려주고, 주문 상태 조회·최근 목록의 `details.auto_stop_block` 에 같은 정보가 남는다. 서버 로그에 `Scanner 매수 차단(자동손절)` WARN 을 남긴다.
- 검증 (`tests/test_scanner_auto_stop_exclusion.py`, 모의 브로커·임시 저널): 양방향 선점 순서 강제, 자동손절 SENDING 커밋 후 브로커 응답 대기 중 Scanner 실행, 스레드 동시 시작 120회·별도 프로세스 동시 시작 40회(차단된 쪽 브로커 호출 0회), 상태별 차단(트리거 후 주문 전·부분체결·취소 진행·재주문 대기·CARRY_OVER·NEEDS_REVIEW·EXITING·완료 후 미확정 주문·완료 후 열린 대기 기록), 정상 청산 완료 후 매수 허용, 대기 기록 생성→해제→전량 체결 후 재매수 허용, 잠금 대기 중 만료된 미리보기 미전송, SHADOW 전용·다른 계좌·다른 종목 무영향, Migration 이전·LIVE 표 없음·일부 표 없음·조회 오류·VIEW·잠금 오류, 재시작 후 유지, API 409·로그.
- 남은 범위: 위 검증은 모의 재생이다. 실제 키움 주문·체결과의 결합, 다중 호스트(저널 파일 공유)는 확인하지 않았다. LIVE 활성화는 독립 검증과 SHADOW 확인 후 운영자가 별도로 결정한다 (이 변경은 LIVE 를 켜지 않는다).
- 비대상 (사용자 결정 범위 밖): 트리거 전 `ACTIVE` 포지션, 이벤트 없이 `NEEDS_REVIEW` 인 포지션(등록 시점 손절가 이하 등)은 매수를 막지 않는다. 추가 매수분은 관리하지 않는다는 기존 정책과 같다.
- 두 시스템의 확인을 각각의 쓰기 트랜잭션 안에 두면 선점 시점의 상호 배제는 보장되지만, SQLite 트랜잭션과 증권사 API 를 원자적으로 묶을 수는 없다 (아래 "보장 범위").

**선점과 외부 전송의 보장 범위 (원자성의 한계)**
- SQLite 트랜잭션과 증권사 HTTP 요청은 하나로 묶을 수 없다. 선점 시점 = 위 조건을 모두 확인하고 SENDING / CANCEL_SENDING 을 커밋한 시점이다. 이 커밋에 `sent_at`(취소는 `cancel_sent_at`)과 근거 증거가 함께 들어가며, 커밋 직후 다른 DB·API 작업 없이 바로 요청을 보낸다.
- 선점 이후 전송 전 단계에서 증권사로 나가지 않았음이 확실한 실패(입력 검증 `KiwoomError`)는 기존대로 NOT_SENT(취소는 원상태 + `cancel_rejected`)로 처리한다.
- 전송 여부가 불확실하면(timeout, 응답 불명, 예외, 프로세스 중단) UNKNOWN / CANCEL_UNKNOWN 으로 두고 증권사 주문내역 증거로만 해제한다. 원래 상태로 되돌리거나 자동 재전송하지 않는다.
- 선점 커밋과 HTTP 요청 사이의 극히 짧은 구간에 cutoff 가 지나거나 긴급 중지가 켜지는 경우는 막지 못한다. 긴급 중지가 이미 전송된 주문의 취소를 보장하지 않는다는 기존 안내가 그대로 적용된다.

### 재주문 목적 취소 전 검증 (2026-11-27 Codex 리뷰 P1 반영)

미체결 주문을 취소하면 걸려 있던 매도 주문을 잃는다. 그래서 `claim_cancel` 과 실제 `cancel()` 전에 다음을 모두 확인하고, 하나라도 확인하지 못하면 취소하지 않는다 (기존 주문 유지, 체결·상태 대조 계속, WARN 알림, 통계 `replace_precheck_fail`).

1. 기존 조건: 주문 상태 SUBMITTED·PARTIAL_FILLED, 주문 후 300초, 마감 cutoff 전, 취소 거부 이력 없음, 취소 스위치·API 계약(`_cancel_guard`), 재주문 횟수 한도.
1-1. (2차 리뷰) 이 주문을 증권사 주문내역으로 **다시 대조**해 추가 체결을 반영한다(체결 증거). 조회에 실패하거나 주문이 아직 보이지 않으면 취소하지 않는다. 대조 결과로 주문·포지션·이벤트 스냅샷을 만든다.
2. 전체 긴급 중지, 전체 보류 사유, 종목 시세 상태(FAULT·RECOVERING 아님).
3. 미체결 잔량 > 0, 주문번호 있음. LIVE: 스캐너 매수 미확정 없음, 같은 종목 외부 미체결 없음(주문내역 조회 실패 시 취소 안 함).
4. 잔고 강제 조회 성공, 포지션 EXITING·일시중지 아님, 잔고에 종목 있음.
5. 보유수량 대조 (2차 리뷰): 체결 증거를 반영한 뒤에도 **브로커 보유 < 관리 잔여**이면 원인 불명으로 보고 취소하지 않는다. URGENT 알림(`position:{id}:holding_mismatch:*`)과 `auto_stop_runtime.holding_mismatch:{id}`(최초·잔여·누적 체결, 주문 미체결, 보유, 매도가능)를 남기고 기존 주문 대조는 계속한다. 보유 10·관리 잔여 10·매도가능 0(기존 매도가 전량 예약), 체결 증거로 설명되는 부분체결, 취소 도중 추가 체결은 정상으로 둔다.
5-1. 매도가능 수량: 취소 후 매도가능 추정 = min(보유, 매도가능 + 이 주문의 미체결 잔량). 이 추정식은 **사전 검토에만** 쓴다. 브로커 매도가능이 미체결 매도분을 이미 뺐는지는 미검증(`UST21070_SELLABLE`)이며, 미검증이면 LIVE 신규 매도는 계속 차단된다. 실제 재주문 수량은 취소 확정 뒤 `_send` 가 브로커의 최신 매도가능수량을 다시 조회해 정한다.
6. 새로 조회한 시세의 `_confirmed_quote` 검증 (종목·거래소, 가격, 당일 정규장, 개장 이후, 120초, 급변 재조회).
7. 재주문 가능 가격: 기준가 ≥ $1, 지정가 > 0, 1회 주문 수량·금액 상한, LIVE 1주 상한(`UST20001_SELL` 미검증 시).
8. 취소 선점은 위 "공통 실행 게이트"를 거친다 (잠금 획득 후 시각으로 cutoff·lease·모드·보류·스냅샷·시세 신선도 재검증). 검증 근거는 주문 `details.replace_precheck`, 선점 근거는 `details.cancel_claim` 에 남긴다.

취소 이후
- 취소 확정(CANCELLED, 잔여 0) 전에는 새 주문을 내지 않는다. 취소 응답 사이의 추가 체결은 누적 체결 증분으로 반영하고, 재주문 수량은 실제 관리 잔여로 다시 계산한다.
- 재주문(`_send`, REPLACE)은 종목 상태·잔고·매도가능·새 유효 시세·주문 안전 조건을 다시 확인한다.
- 취소 확정 뒤 시세 장애·전체 보류·Scanner 저널 읽기 실패 등으로 재주문하지 못하면 청산 이벤트와 트리거는 그대로 두고 `auto_stop_runtime.replace_waiting:{event_id}` 에 실제 대기 사유를 기록하고 URGENT 알림을 보낸다 (시간당 1회). 조건이 확인되면 최신 시세로 재주문하고, 증권사 접수가 확인되면 기록을 지운다 (위 "재주문 결과 판정").
- 취소 결과 불명(CANCEL_UNKNOWN)은 기존대로 자동 재시도·재주문하지 않고 증권사 주문내역 증거로만 해제한다.
- 사용자의 수동 취소(키움 앱)는 이 경로와 별개다. 외부 취소는 기존 규칙(장중 NEEDS_REVIEW, 마감 후 소멸·이월)을 따른다.
- 회복을 확정한 시세는 정상 감시 성공으로 세지 않고 손절 판단에도 쓰지 않는다. 다음 감시 슬롯부터 일반 감시로 판단한다.
- 감시 공백 동안의 과거 가격으로 소급 주문하지 않는다. 보류 중 손절가 이하 시세가 관측되면 `held_trigger` 로 세고 WARN 알림만 보낸 뒤, 보류가 풀리면 최신 시세로 다시 판단한다.
- 기존 손절 이벤트(OPEN/CARRY_OVER)는 장애·복구 과정에서 삭제하거나 초기화하지 않는다. EXITING 종목이 장애면 회복 조회만 하고, 회복 후 `_send` 가 최신 시세로 진행한다.
- 레코드는 프로세스 재시작 후에도 유지된다 (저널 SQLite).

### 사람 확인 상태 전이의 원자 처리 (2026-11-28 Codex 10차 리뷰 P1 반영)

사람 확인이 필요한 주문 결과는 주문 최종 상태와 NEEDS_REVIEW(신규 주문 차단)를 한 `BEGIN IMMEDIATE` 트랜잭션에 저장한다. 중간에 중단되면 전부 롤백되고, 커밋되면 둘이 함께 남는다. "주문은 최종 상태인데 이벤트는 OPEN·CARRY_OVER"인 부분 저장이 생기지 않는다. 이 부분 저장이 남으면 직전 주문이 CANCELLED이므로 같은 날 REPLACE, 다음 날 CARRY_OVER 매도가 나갈 수 있었다. 중첩 트랜잭션은 쓰지 않으며, 트랜잭션 안에서 증권사 API를 호출하지 않는다.

- **수동 UNKNOWN/CANCEL_UNKNOWN 해제** (`service.resolve_unknown` → `store.resolve_unknown_txn`)
  - 트랜잭션 밖: 사전 조회 스냅샷(`store.resolve_snapshot`), 확인 티커·주문번호 검증, 증권사 주문내역 조회와 상태 해석.
  - 쓰기 잠금 뒤 재검증: 스냅샷과 최신 기록을 같은 투영(`RESOLVE_VIEW`)으로 비교한다.
    - 비교 항목: 주문 ID·상태·주문번호·모드·계좌·티커·청산 이벤트·요청·누적 체결·잔량, 이벤트 상태, 포지션 상태·관리 잔여·누적 체결.
    - 하나라도 다르면 "다시 대조하세요"로 거부하고 아무것도 쓰지 않는다. 대조 시각(`last_checked_at`)처럼 대조만으로 바뀌는 값은 비교하지 않는다.
    - 연결 검사: 주문·이벤트·포지션의 모드, 주문·포지션의 티커·계좌가 맞아야 한다.
  - 한 트랜잭션: 체결 원장 증분과 관리 잔여 갱신(기존 중복 방지 그대로) → 주문번호·증권사 상태·조건부 상태 전이(최종이면 `details.final`, 출처 `manual_resolve`) → 이벤트 NEEDS_REVIEW와 사유 → `resolve_unknown` 감사 기록.
  - 다음 경우에는 전부 롤백되고 UNKNOWN/CANCEL_UNKNOWN이 유지된다: 체결 수량 이상, 주문번호 중복, 조건부 전이 실패, 저장 중 예외.
  - 포지션 상태는 바꾸지 않는다 (기존 정책: 이벤트만 사람 확인). 전량 체결로 잔여가 0이면 기존 `_finalize`가 SOLD/DONE으로 확정한다.
  - 대기 기록 정리는 커밋 뒤에 한다. 실패해도 경고만 남기고 다음 tick에서 다시 정리하며, 신규 주문은 이미 커밋된 NEEDS_REVIEW가 막는다.
  - 결과별 정책은 기존과 같다.
    - OPEN → SUBMITTED, PARTIAL → PARTIAL_FILLED: 최종 종료가 아니므로 `details.final`을 쓰지 않는다. 그 주문의 체결 대조는 계속된다.
    - FILLED·CANCELLED·REJECTED: 같은 이름의 최종 상태로 저장한다.
  - 사람 확인 중에는 신규·재·이월 매도와 재주문 목적 취소를 하지 않는다. NEEDS_REVIEW를 자동으로 OPEN·CARRY_OVER로 되돌리지 않는다. 해제와 재등록은 사람이 한다.
- **엔진의 사람 확인 경로** (`Engine._final_review` → `store.transition_review`): 주문 상태(+종료 증거), 이벤트·포지션 NEEDS_REVIEW, URGENT 알림 적재(기존 영속 알림 저널과 중복 방지 키)를 한 트랜잭션에 저장한다. 사유와 알림 문구는 기존과 같다.
  - 장중 외부 취소, 증권사 무효·거부, 전송 시점 명시적 거부, 입력 검증 실패 미전송.
  - 롤백되면 대조 경로는 다음 대조가 같은 판정을 다시 하고, 전송 경로는 SENDING이 재시작 복구로 UNKNOWN이 된다 (재전송 없음).
- **상황 구분** (기존 정책 그대로)

  | 상황 | 처리 |
  |---|---|
  | 우리 취소 요청의 확정 (재주문용) | 자동 재주문 정책 |
  | 주문 세션 마감 후 소멸 | 이월 규칙 (WARN 알림) |
  | 장중 외부 취소 | NEEDS_REVIEW |
  | 수동 UNKNOWN 해제 | NEEDS_REVIEW |
  | 증권사 거부 | NEEDS_REVIEW |
  | 확정 미전송 | NEEDS_REVIEW |

- **이전 버전 부분 저장 차단** (`Engine._guard_manual_resolved`, tick에서 주문 대조 직후·이월(`_rollover`) 전)
  - 대상: OPEN·CARRY_OVER 이벤트(잔여 > 0)의 FILLED·CANCELLED·REJECTED 주문 중, 그 주문 자체에 수동 해제 증거가 있는 것.
    - `details.final`의 `source=manual_resolve`(현재 상태와 같은 상태), target이 그 주문인 `resolve_unknown` 감사(증권사 상태가 현재 상태와 같음), 또는 그 주문의 체결 원장 증거 `source=manual_resolve`(9차 이전 버전도 남김).
    - 모드·티커·계좌가 이벤트·포지션과 맞지 않으면 대응을 입증하지 못하므로 증거 불충분으로 보고 역시 확인 필요로 둔다(사유에 "연결 불일치" 표시).
  - 미해결 주문(SUBMITTED·PARTIAL_FILLED, 2026-11-29 잔여 P1)
    - 이전 버전에서 접수·부분체결로 수동 해제하다 NEEDS_REVIEW 전에 중단되면 이벤트가 OPEN으로 남아 재주문 목적 자동 취소가 나갈 수 있었다.
    - 다음 증거 중 하나가 있으면 같은 방식으로 이벤트를 NEEDS_REVIEW로 바꾼다.
      - 그 주문의 체결 원장 `source=manual_resolve`
      - target이 그 주문인 비최종(OPEN·PARTIAL) `resolve_unknown` 감사. 접수 해제 뒤 체결로 상태가 바뀔 수 있으므로 정확한 상태 일치로 판정하지 않는다.
    - 차단 뒤에도 그 주문의 체결 대조는 계속되고, 잔여가 0이 되면 기존대로 SOLD/DONE이 된다.
    - 증거 없는 일반 미체결·부분체결은 기존 재주문 정책 그대로다.
  - 기존 정책상 사람 확인 완료의 명시 증거는 관리 해제(이벤트 DONE)뿐이므로, 위 대상은 확인 기록 누락으로 보고 기존 review 경로로 NEEDS_REVIEW로 바꾼다. 주문 상태는 바꾸지 않는다.
  - 증거 없는 일반 취소·소멸은 대상이 아니다. 잔여 0은 기존 종료 판정에 맡긴다.
  - 한계
    - 체결 0주로 접수(SUBMITTED) 해제하다 감사 기록 전에 중단된 경우도 증거가 없어 차단할 수 없다.
    - 9차 이전 버전에서 해제 중 중단된 주문 가운데 체결이 0주인 경우는 `details.final`·감사·체결 원장 증거가 모두 없어 일반 취소와 구분할 수 없다. 체결이 있었다면 체결 원장의 `manual_resolve` 증거로 차단한다.
    - 9차 버전의 외부 취소 부분 저장은 `details.final` 출처가 `status`라 우리 취소 확정이나 마감 소멸과 구분할 수 없다.
    - 이 경우들은 자동 판정하지 않는다. 운영 저널을 직접 조회·변경하지 않았다.

### 인증 오류 자동 복구와 토큰 기록 (2026-11-29, M1·M2)

배경: 11/25 첫날 시세 실패는 곧바로 돌아온 키움 오류(HTTP 오류 또는 업무 응답 코드)까지만 좁혀졌다. 재시작 없이 저절로 정상화됐고, 당시 자동 손절 경로는 토큰이 무효여도 다시 발급하지 않았다.

- **대상:** 읽기 전용 API만 대상이다. 주문(`ust20001`)·취소(`ust20003`)는 자동 재시도하지 않는다. 결과 불명은 기존 UNKNOWN/CANCEL_UNKNOWN 정책을 따른다.
  - 시세 `usa20101`: 일반 감시·회복 조회·주문 직전·취소 전 확인
  - 잔고 `ust21070`
  - 주문 상태 대조, 미체결·주문내역 `ust21150`
- **판정 (`auth_recovery.token_invalid`):** 키움 업무 응답 코드 8005, HTTP 401, 그리고 아래 운영 실측 형식만 토큰 무효로 본다.
  - 구조화 속성(`kind/http_status/return_code`)을 우선한다. 속성이 없는 기존 형식은 `(8005)`·`Token이 유효하지 않` 문구만 인정한다.
  - **운영 실측 형식 (2026-12-14 S01 G7 P1):** HTTP 200 + `return_code=3` + `return_msg` 안의 `8005:Token이 유효하지 않` (예: `인증에 실패했습니다[8005:Token이 유효하지 않습니다]`). 그날 시세 오류 172건이 이 형식이었는데 판정하지 못해 재발급·복구 경로에 들어가지 못했다 (정상 감시율 78.72%, 최대 공백 4,592.6초, 실주문·실취소 0건). 이제 위 세 조건이 모두 맞을 때만 인증 오류로 보고 기존 복구 경로(재발급 제한·cooldown·중복 발급 방지·재조회 검증)를 그대로 탄다. 다른 `return_code=3` 오류, 200 이외 상태, 독립 코드가 아닌 `8005`(예: `18005`, `주문번호 8005`), 8005 없는 토큰 문구는 인증 오류가 아니다. 시세 장애 분류(`quote_health`)도 같은 판정으로 `auth`가 되고, 재조회가 같은 형식이면 '응답 받음(복구)'으로 세지 않는다.
  - HTTP 403·그 밖의 권한 오류는 토큰 만료로 보지 않는다.
- **복구 순서:**
  1. 인증 오류를 기록한다.
  2. `web.kiwoom_holdings._get_token(force=True)`로 재발급한다.
  3. 브로커 토큰을 갱신한다. 시세·잔고(`self.token`), 주문내역·상태(`ExecutionEvidence.token`), 이후 신규 주문(호출마다 `self.token`)이 같은 토큰을 쓴다.
  4. 실패한 조회를 1회 다시 부른다.
  5. 실제 시세·잔고·주문내역이 돌아와야 복구로 기록한다. 시세는 이후 기존 검증(종목·가격·신선도·회복 확인 횟수)을 그대로 거친다.
  6. 토큰이 발급됐다는 사실만으로는 복구로 보지 않는다.
- **브로커는 다시 만들지 않는다.** HTTP 집계, 가상 체결 상태, 주문 추적이 유지되고, SHADOW(조회 전용 reader)에 주문 클라이언트가 생기지 않는다.
- **재발급 제한:**
  - 한 tick·한 인증 프로필(account1)당 강제 재발급은 1회다. LIVE·SHADOW 브로커는 tick 하나의 복구 상태를 공유한다.
  - 다른 경로(다른 모드 브로커·화면 조회)가 이미 캐시 토큰을 갱신했으면 새로 발급하지 않고 그 토큰으로 재시도한다. 갱신 여부는 토큰 문자열이 아니라 발급 세대로 판단한다 (아래 'API 안정성 보완').
  - 재발급 실패나 재발급 후 인증 오류 지속이면 `AUTO_STOP_US_AUTH_COOLDOWN_SEC`(기본 60초) 동안 재발급하지 않는다. 생략 횟수를 센다.
  - 같은 토큰이 재반환돼도 실제 조회 결과로만 복구를 판단한다.
  - 인증이 계속 실패하는 토큰은 장애가 열린 상태로 남는다. 정상으로 보지 않고, cooldown 이후 다시 재발급한다.
- **토큰 발급 잠금:** `_get_token`에 프로세스 안 발급 잠금(`_TOKEN_LOCK`)을 두어 자동 손절·화면 조회 경로 모두에 적용한다. 기존 계좌 조회 `_LOCK`은 계좌 조회 경로만 직렬화했다. 프로세스 간 토큰 공유는 만들지 않았다.
- **토큰 기록 (`_get_token`, 저널 runtime `auth_token_events` 최근 50건, 로그 `[키움 토큰]`):**
  - 기록 항목: 프로필, 일반/강제, 발급 사유, 요청 시각, 응답 시각, 응답 `expires_dt`, 캐시 만료 예정 시각, 남은 유효 시간, 직전 토큰과 같은지(메모리 비교 boolean), 실패 시 HTTP 상태·업무 응답 코드
  - 키움이 기존 토큰을 재반환해도 최초 발급 시각은 추정하지 않는다(응답 시각만 기록한다).
- **인증 장애 기록:**
  - 저널 runtime `auth_state:account1`: 열림 여부, 최초 오류 시각·내용, 오류 횟수, 강제 재발급 횟수, cooldown 종료 시각·생략 횟수, 마지막 결과, 실제 해제 시각, 직전 장애 요약(지속 시간 포함)
  - 저널 runtime `auth_events`: 최초 오류, 다른 경로 갱신, 발급 실패, 인증 지속, 다른 오류, 복구
  - 로그 `[자동손절 인증]`
  - `/api/auto-stop/health`의 `auth_state`
- **민감정보:** 토큰 원문, App Key, Secret, Authorization 헤더, 인증 응답 전문은 기록하지 않는다.
- **일별 통계 (`auto_stop_daily_stats`, 기존 표·DDL 없음):**

  | 지표 | 내용 |
  |---|---|
  | `http_requests` | 자동 손절 세션이 실제로 보낸 HTTP 요청 수 (api-id별, 토큰 발급은 `token`). 최초 발급·실패·timeout·429 포함, 캐시 사용 제외 |
  | `auth_error` | 최초 인증 오류 수 (재시도로 복구돼도 남는다) |
  | `token_issue` | 프로세스 토큰 발급 사건 수 (`auto_stop:normal:ok`·`other:force:fail` 등, 출처 구분). HTTP 합계에 더하지 않는다 |
  | `token_force` | 강제 재발급 수 |
  | `auth_recovery_ok` / `auth_recovery_fail` / `auth_issue_fail` | 인증 복구 성공, 재발급 후 인증 지속, 발급 실패 |
  | `read_retry` | 실제 조회 재시도 수 |
  | `auth_skip_cooldown` / `auth_skip_tick` | cooldown·tick 한도로 재발급을 생략한 수 |
  | `auth_outage_sec` | 최대 인증 장애 지속 시간 |
  | `pos_auth_recovered_{watch,recovery,order,...}` | 재발급·재시도 후 유효 시세로 성공한 슬롯 (기존 슬롯 정의상 정상이지만 오류 없던 성공과 구분) |
  | `http_429`, 호출 소요 초(시세 오류 기록의 `duration_sec`), `max_tick_gap_sec`, 최대 감시 공백 | 기존과 같다 |

### API 안정성 보완 (2026-11-29, Codex M1·M2 리뷰)

- **조회 시간 예산 (최우선):** 읽기 조회 하나(시세 1종목·잔고·주문 상태·주문내역)에 총 시간 예산(`AUTO_STOP_US_READ_BUDGET_SEC`, 기본 20초)을 둔다.
  - HTTP 요청, 429 백오프(2/4/8초), 토큰 재발급, 인증 재조회가 같은 예산을 쓴다.
  - 다음 재시도를 기다리면 예산을 넘거나 남은 예산이 요청 1건(최소 1초)에 못 미치면 더 보내지 않는다. 그 종목은 실패로 기록하고(`budget_exhausted`, 통계 `read_budget_exhausted`) 다음 종목으로 넘어간다. 후속 복구는 다음 tick 에서 한다.
  - 실제 전송 직전(`HttpMeter`)에 남은 예산을 검사한다. 남은 예산이 최소 요청 시간(1초)보다 짧으면 보내지도 세지도 않고 `ReadBudgetExhausted` 로 끝낸다. 시세·잔고·주문내역·연속조회 페이지·429 백오프 뒤 재요청·강제 재발급·인증 재조회·최초 발급 모두 같다. 중간에 끊긴 잔고·주문내역은 결과로 돌려주지 않는다(잔고 0·미체결 없음으로 보지 않는다).
  - 보낼 때 요청 timeout 은 남은 예산으로만 낮춘다. 예산이 넉넉하면 설정값(기본 15초) 그대로다. 주문·취소 요청은 읽기 조회 밖이라 영향이 없다.
  - 토큰 발급 잠금 대기도 예산에 넣는다: 잠금 대기를 남은 예산으로 제한하고, 잠금을 얻은 뒤 예산이 지났으면 발급 요청을 보내지 않는다(발급 실패·cooldown 으로 기록하지 않고 `auth_skip_budget`). 최초 브로커 생성의 발급도 lease 갱신 직후 같은 예산을 쓴다(`runner.ISSUE_BUDGET`).
  - 주문내역·상태 조회(`ExecutionEvidence`)의 429 백오프는 자동 손절 인스턴스에서만 예산을 아는 sleeper 를 쓴다. 다른 기능의 호출 동작은 바꾸지 않았다.
  - 한계: requests 의 timeout 은 연결·읽기 단위라 응답이 조금씩 늦게 오면 요청 하나의 전체 시간 상한이 아니다. 비동기 전환·HTTP 라이브러리 교체는 하지 않았다.
  - 근거: 15초 요청 1건이 온전히 들어가고, tick(30초) 하나를 넘지 않는다. 감시 시작 상한(tick 시작 + 45초)에 더해도 65초로 lease 90초 안이다. lease 는 조회 전후로 갱신한다. lease·HTTP timeout 은 바꾸지 않았다.
  - Codex 반례(첫 종목 429×3 → 401 → 재발급 → 429×4, 요청당 8초 = 92초, lease 만료, 두 번째 종목 0회): 일반 감시는 첫 429 에서 바로 실패하고(요청 1회, 8초) 두 번째 종목을 같은 tick 에 감시한다. 같은 응답을 주문 직전 시세로 받으면 백오프를 예산 안에서만 써서 18초에서 멈춘다.
  - 한계: API 가 실제로 응답하지 않으면 종목당 예산만큼 걸린다. 감시 시작 상한(45초)을 넘는 종목은 다음 tick 으로 미뤄지고(`slot_deferred`), 실패·지연은 그대로 기록한다. lease 를 잃으면 기존 정책대로 주문·상태 변경을 멈춘다.
- **토큰 발급 실패 대응 통일:**
  - 최초 발급(빈 캐시·만료 캐시)과 강제 재발급 실패를 모두 `auth_state` 에 남긴다: 원인(오류 종류·HTTP 상태·업무 코드), 발급 요청 시각, 실패 확인 시각.
  - 그 뒤 cooldown 을 건다. 재발급 뒤 재조회가 인증 오류·timeout·429·5xx·그 밖의 오류·예산 소진으로 끝나 인증 복구를 확인하지 못해도 같다.
  - cooldown 은 실패를 확인한 시각부터 계산하고 저널 runtime 에 있어 tick·재시작 뒤에도 유지된다.
  - cooldown 중에는 캐시에 유효 토큰이 없을 때의 최초 발급도 하지 않는다(`runner.ISSUE_GATE`, 통계 `auth_skip_cooldown`). 다른 경로가 확보한 유효 캐시 토큰은 그대로 쓴다.
  - 한 tick 안에서 브로커 생성(최초 발급) 실패는 다시 시도하지 않는다.
- **장애 해제와 cooldown 분리:**
  - 인증 오류를 받은 조회 대상을 `auth_state.failing` 에 따로 기록한다. 시세는 종목별(`quote:CINF`), 그 밖은 유형별(`balance`, `orders:종목`, `status:주문`)이다.
  - 그 대상의 실제 응답으로만 지운다. 발급 실패(`token_issue`)는 어떤 조회든 실제 응답이 오면 지운다.
  - 실패 대상이 모두 지워져야 장애를 해제하고 cooldown 을 푼다. 예: CINF 시세 401 이 이어지는 동안 EVRG 시세·잔고 성공은 장애를 해제하지 않는다.
  - 인증 해제와 유효 시세 판단은 별개다. 재조회 응답이 시세 내용 오류여도 인증은 복구로 보지만, 종목 장애 회복 조건은 `quote_health` 가 그대로 판단한다.
- **동일 프로필 중복 발급 방지 (`web.kiwoom_holdings.get_token_entry`):**
  - 발급 성공마다 세대를 올린다. 키움이 같은 문자열을 재반환해도 새 세대다.
  - 인증 오류를 받은 요청은 자기 토큰의 세대를 `stale_gen` 으로 넘긴다. 잠금을 얻은 뒤 캐시 세대가 이미 다르면 발급하지 않는다.
  - 잠금을 기다리는 동안 다른 호출의 발급이 끝났으면: 성공이면 그 토큰을 쓰고, 실패면 같은 실패로 끝낸다(`peer_failed`, 줄지은 재발급 방지).
  - 계좌 조회 화면·계좌 스냅숏 경로도 실패한 토큰의 세대를 넘긴다. 기존 계좌 조회 경로가 강제 발급 전에 캐시를 지우던 동작을 없앴다(다른 기능이 막 갱신한 토큰을 지우고 다시 발급하던 문제).
  - 프로필·모드·App Key별 캐시 구분은 그대로다. 프로세스 간 공유는 하지 않는다.
  - **별도 프로세스의 토큰 발급 금지 (2026-12-14 G7):** 토큰 캐시는 운영 프로세스 메모리에만 있고 프로세스 간 공유·발급 조정 구조가 없다. 같은 App Key로 다른 프로세스(검증 수집기, `scripts/auto_stop_readonly_probe.py` 등 `issue_token()`을 직접 부르는 스크립트)가 토큰을 발급하면 운영 토큰과 간섭할 수 있다 (G7 수집 시각과 운영 인증 장애 시각이 겹쳤다. 인과관계는 미확정). 운영 엔진이 SHADOW·LIVE로 동작하는 동안에는 이런 별도 발급 조회를 실행하지 않는다. 검증 자료는 운영 엔진의 기존 기록(저널 통계·`auth_events`·`auth_token_events`·시세 오류 로그)과 이미 보존된 응답을 쓴다. 꼭 별도 조회가 필요하면 운영 인증 간섭 가능성을 명시해 별도 승인을 받는다 (OFF 모드에서도 잔고 동기화 조회는 계속되므로 OFF만으로 간섭이 없어지지 않는다).
- **HTTP 집계:**
  - `runner.live_reader` 가 토큰 발급 전에 세션 계측(`HttpMeter`)을 붙인다. 최초 발급(실패 포함)부터 전송 직전에 센다.
  - 실패한 최초 발급의 요청 수는 예외에 실어 엔진이 집계한다.
  - lease 를 잃고 멈춘 tick 도 이미 보낸 요청 수를 일별 통계 가산으로만 남긴다. 주문·런타임 상태·lease 는 건드리지 않는다.
  - 한계: 프로세스 강제 종료 시 그 tick 의 미집계 수는 사라진다.
- **정상 종목 우선 감시와 장애 종목 회복 조회 제한 (2차):**
  - 처리 순서: 정상 감시 가능 종목(ACTIVE·일시중지 아님·전체 보류 없음·종목 정상·직전 실패 없음)을 먼저 본다. 이 묶음 안에서는 직전 tick 에 예산으로 밀린 종목 → 예정 시각 → 마지막 성공이 오래된 순이다. 실패 종목은 그 뒤에 첫 실패 → 반복 장애 순으로 보고, 같은 묶음은 마지막 시도가 오래된 순으로 순환한다.
  - 반복 장애(장애 상태이거나 2회 이상 연속 실패) 종목의 회복 조회는 정상 종목이 있는 동안 tick 당 1회다(`RECOVERY_QUOTA_PER_TICK`, 통계 `recovery_quota_deferred`). 첫 실패는 기존대로 다음 tick 에 다시 본다. 정상 종목이 없거나 전체 보류 중이면 제한하지 않는다(공통 장애 회복 증거 수집 속도 유지).
  - 일반 감시·회복 조회·장애 확인 시세는 429 를 한 조회 안에서 2/4/8초 기다리지 않는다. 요청 1회로 실패를 기록하고 다음 tick·예정 시각에 다시 본다. 주문 직전·취소 전 필수 시세와 잔고·주문 대조는 기존 백오프를 예산 안에서 그대로 쓴다.
  - 서로 다른 종목이 성공 없이 연달아 429 면 공통 호출 제한으로 보고 그 tick 의 남은 시세 조회를 멈춘다(`rate_limit_tick_stop`, `slot_rate_limit_deferred`). 밀린 종목은 다음 tick 에 먼저 본다.
  - 미해결 주문 대조 우선순위(tick 시작의 대조), 종목별·공통 장애 판정, global hold, 회복 증거 조건, 감시 분모·슬롯 정의는 그대로다. 전체 보류 중에는 정상 시세가 와도 주문하지 않는다.
  - 근거: 재현 시험(10종목, T0~T2 429 지속, 시세 HTTP 2초, 30초 고정 스케줄 30분)에서 수정 전 정상 7종목 188/210(T8·T9 21/30) → 수정 후 210/210, 최대 공백 60초.
- **토큰 문자열·세대 일관성 (2차):** `_get_token` 은 문자열 하위형 `TokenStr`(속성 `gen`)을 돌려준다. 캐시는 (만료, 토큰, 세대)를 한 항목으로 저장해 한 번에 읽는다. 계좌 조회 화면·계좌 스냅숏 경로는 요청에 실제로 쓴 토큰의 `gen` 을 `stale_gen` 으로 넘긴다(나중에 캐시를 다시 읽어 추정하지 않는다).
- **관리 종료 종목의 인증 장애 정리 (2차):** tick 마다 계속 조회하는 대상(감시 중 종목 시세, 시세 incident 영향 대상, 미해결 주문의 상태·주문내역)이 아닌 실패 대상을 `auth_state.failing` 에서 뺀다. 관측 종료(`ended_targets`, 통계 `auth_observation_ended`)로 기록하고 복구 통계를 올리지 않으며 cooldown 도 풀지 않는다. 남은 대상이 없으면 장애를 `closed_by=observation_ended`, `verified=false` 로 닫는다(인증 정상 확인이 아니다). 주문 대조·상태 머신은 바꾸지 않았다.
- **토큰 만료 표시:** `expires_dt` 가 없거나 해석할 수 없으면 캐시는 기존 폴백 TTL(30분)로 재사용한다. 이때 기록의 `remaining_sec`·`token_expires_at` 은 null, `expiry_known=false` 다. 캐시 재사용 예정 시각(`cache_until`)과 실제 토큰 유효시간을 구분한다.

### 감시 슬롯 (P2)

- 종목마다 `next_due_at` 을 둔다. 다음 예정 시각 = 현재 슬롯 시작 + 60초로, 조회 시작·완료 시각(응답 지연)과 분리한다. 30초 tick 에서 응답이 2~12초 걸려도 간격은 60초 근처로 유지된다.
- 일반 감시가 실패하면 같은 슬롯에서 다음 tick 에 한 번 더 시도한다 (tick 당 종목별 최대 1회). 놓친 슬롯은 만회하지 않는다: tick 이 늦게 오면 현재 슬롯 1회만 조회하고 다음은 미래 슬롯이다.
- 처리 순서는 예정 시각 순(가장 밀린 종목 먼저)이다. tick 처리 시간이 tick 주기의 1.5배를 넘으면 남은 종목은 다음 tick 으로 미룬다(`slot_deferred`). API timeout(주문 30초 상한), 429 백오프, lease(90초, 호출 전후 갱신) 정책은 그대로다.

### 오류 기록

- 일반·회복·주문 직전 시세 오류마다 다음을 구조화해 로그(JSON)와 `auto_stop_runtime.quote_errors_recent`(최근 50건), 종목 레코드 `last_error`·그날 `first_error` 에 남긴다: ticker, 요청·응답 거래소(응답 값이 있을 때), 목적(watch/recovery/order), 시작·완료 시각, 소요 시간, HTTP 상태, 키움 응답 코드, 민감정보를 지운 메시지·원인 메시지, 시세 시각·지연, 검증 실패 코드·필드, 시도·retry 횟수, 그 호출의 429 횟수.
- 원본 응답 전체, 토큰, 계좌 식별자는 남기지 않는다 (`quote_health.sanitize`: Bearer·긴 토큰·8자리 이상 숫자 제거, 200자 제한).
- HTTP 429 와 HTTP 요청 수는 브로커 세션 단계에서 세고 tick 종료 시 모든 브로커에서 거둔다. 예외로 끝난 호출의 429 도 빠지지 않는다. 호출별 `http_429_in_call` 은 기록용이며 합계에 다시 더하지 않는다.

### 저널 호환성과 기존 카운터 이행

- **스키마 변경 없음**: 새 상태는 기존 `auto_stop_runtime`(key/JSON), 통계는 `auto_stop_daily_stats`(metric/key), 장애·복구·보류 전이는 `auto_stop_audit` 행으로만 쓴다. 저널 Migration `as0001` 은 그대로이며 새 revision 이 필요 없다. 운영 DB·운영 Alembic 변경 없음, 런타임 DDL 없음.
- 첫 tick 에서 한 번 이행한다 (`quote_health_version=1`, 감사 기록 `quote_health_migrate`).
  - 카운터 보존·incident 생성·관련 종목 FAULT·완료 버전·감사 기록을 **한 SQLite 트랜잭션**(BEGIN IMMEDIATE)으로 쓴다. 도중에 실패하면 모두 롤백되어 부분 변환이 남지 않고, 다음 tick(재시작 후 포함)에 같은 변환을 다시 시도한다. 완료 후 반복 재시작에서는 아무것도 쓰지 않는다 (감사 기록 1건).
  - 기존 공통 카운터 `api_errors.quote`(첫날 운영 저널: 6)는 **0으로 바꾸지 않는다**. 임계값 이상이면 incident(`reason=legacy_common_counter`, `legacy_count`, 영향 대상 = 감시 중인 전 포지션)를 만들고, 위 incident 해제 조건을 통과할 때 0이 된다 (감사 기록 `quote_hold_off.counter_before`).
  - 어느 종목의 오류였는지 알 수 없으므로 감시 중인 모든 종목을 FAULT(`legacy_unattributed`)로 두고 종목별 회복 확인(서로 다른 시세 시각 2회)을 요구한다.
  - 포지션, 등록 손절가, 주문 이력, 감사 기록, 일일 통계는 건드리지 않는다.

### SHADOW 재검증 절차

1. 배포 전: `git log` 로 대상 커밋 확인, `.venv/bin/python -m pytest -q` 전체 통과, 저널 Migration 상태 `as0001` 그대로(새 Migration 없음), 운영 DB Alembic head 불변 확인.
2. 장외에 재시작한다. 첫 tick 뒤 `GET /api/auto-stop/health` 에서 `quote_global_hold.reason=legacy_common_counter`, `api_errors.quote=6`(유지), `quote_health` 의 CINF·EVRG 가 `FAULT`(legacy_unattributed)인지 본다. 감사 기록 `quote_health_migrate` 1건.
3. 다음 정규장 첫 2~3분: 두 종목 모두 회복 조회가 번갈아 일어나고(`recent_quote_errors` 또는 로그), 정상이면 `RECOVERING` → `OK`, `quote_global_hold=null`, `api_errors.quote=0` 이 되는지 확인한다. 실패하면 `first_error`·`recent_quote_errors` 의 category·http_status·return_code 를 기록한다 (최초 원인 확인용).
4. 장중: `global_hold.reasons` 가 비어 있고 종목별 `last_ok_at` 이 약 60초 간격으로 갱신되는지 본다.
5. 장 마감 후 일일 보고: 종목별 정상 감시율, 누락 분해(보류·실패·스케줄 지연), 회복 조회 시도·성공·실패, 전체 보류 시간, HTTP 요청·429, 오류 원인별 횟수를 확인한다. 스케줄 지연 누락이 0에 가깝고 tick 과 감시를 따로 평가한다.
6. 판정: 아래 "SHADOW 운영 통과 기준"을 모두 충족해야 그날을 통과로 본다. NEXT_QUOTE 5거래일 기준은 이 수정 배포일부터 다시 센다.

### SHADOW 운영 통과 기준 (2026-11-26 사용자 확정)

| 항목 | 기준 |
|---|---|
| 정상 감시율 | 목표 100%. 정상 거래일 최소 99% 이상 (종목별 `normal_rate_pct`, 합계 `watch.normal_rate_pct`) |
| 감시 누락 | 설명되지 않는 누락 0건. 누락은 모두 보류·감시 실패·스케줄 지연 중 하나로 분해되고, 각 원인이 오류 기록·감사 기록으로 설명돼야 한다 |
| 감시 공백 | 정상 상태(종목 OK, 전체 보류 없음)에서 같은 종목의 최대 연속 감시 공백 120초 이내 |
| 장애 격리·복구 | 한 종목 장애가 다른 정상 종목의 감시·손절 판단을 막지 않고, 장애 종목은 회복 기준(서로 다른 시세 시각 2회)으로 정상 복구 |
| 주문 | 실제 자동손절 주문·취소 0건 (SHADOW 가상 주문만) |

- 95% 같은 낮은 감시율만으로 PASS 또는 LIVE 전환 가능 상태로 판단하지 않는다. LIVE 전환은 이 기준 통과와 별개의 사용자 승인이 필요하다.
- **2026-12-06 사용자 결정**: 정상 감시율 99%는 LIVE 전환의 필수 조건에서 빼고 운영 모니터링 목표로 유지한다. 감시 누락·API 장애·인증 실패로 매도가 실행되지 않는 것은 알림을 받고 개선한다. LIVE 전환 필수 조건은 잘못된 매도 방지다 — 잘못된 손절 트리거, 잘못된 계좌·종목 매도, 중복 매도, 초과 수량 매도, 유효하지 않은 시세를 쓴 매도가 모두 0건이어야 한다. 단, 매도 실패·감시 장애 알림 전달과 외부 heartbeat는 LIVE 전에 실제 동작을 확인한다 (`docs/s01_live_prep_runbook.md` C).
- '최대 연속 감시 공백'은 현재 일일 보고에 별도 지표로 없다. 판정 시 종목별 정상 감시 시각(`last_price_check_at` 갱신 이력·로그)으로 확인하며, 보고서 지표 추가 여부는 리뷰 후 결정한다.
7. 실주문·실취소·LIVE 전환·운영 저널 수동 수정은 이 절차에 없다.

## 운영 절차

VM에서 실행하는 단계별 명령과 승인 지점은 `docs/vm_shadow_runbook.md`를 따른다.

1. **OFF 배포**
   - 기본값 그대로 배포한다 (`AUTO_STOP_US_MODE` 미설정 = OFF). 코드 배포만으로는 저널이 바뀌지 않는다: health는 `schema_ready=false`, `migration_required=true`이고 Scanner·계좌 기능은 그대로 동작한다.
   - 앱을 멈추고 저널 Migration을 실행한 뒤 다시 시작한다 (아래 "저널 스키마와 Migration").
   - `GET /api/auto-stop/health`에서 `mode=OFF`, `schema_ready=true`, `schema_version=as0001`, `kill_switch=null`을 확인한다.
   - OFF에서는 등록 폼이 보이지 않고 신규 감시·주문이 없다. 이미 등록된 포지션의 잔고 동기화와 기존 주문 대조는 계속한다.
   - 저널 백업 cron을 건다 (아래 "저널 백업").
2. **SHADOW 시작** (최소 5거래일)
   - `AUTO_STOP_US_MODE=SHADOW` (모델 기본 `NEXT_QUOTE`)로 재시작한다. 실거래 스위치는 건드리지 않는다.
   - 화면에서 account1 미국 보유종목 → Scanner 신호를 골라 등록한다.
   - 매일 미국 마감 후 "일일 운영 보고"를 확인한다 (알림 + 화면 `오늘 운영 보고` + `GET /api/auto-stop/report`).
   - 같은 기간에 조회 전용 계약 확인을 마친다 (아래 "검증 절차").
3. **LIVE 전환** — 별도 사용자 승인 후. 2026-12-18에 승인된 CINF·EVRG 대체 검증 적용 범위는 아래 구분을 따른다. 기존 1주 검증 절차는 직접 시험을 별도 승인한 경우에만 적용한다.
   - SHADOW 포지션은 화면의 `LIVE 전환…`으로 하나씩 새 LIVE 포지션으로 만든다. 확인 패널에서 수량·손절가를 보고 티커를 다시 입력한다. 서버가 보유 수량, 손절가, 시세를 다시 검증한다.
     - 이미 손절가를 이탈했으면 NEEDS_REVIEW로 등록된다. Shadow 주문과 체결은 복사하지 않는다.
   - `AUTO_STOP_US_REPLACE_ENABLED`는 부분체결 취소 계약을 확인한 뒤에 켠다.
   - **초기 LIVE 정책 (2026-12-06 사용자 결정)**: 최초 자동손절 매도만 활성화한다. 자동취소·잔여 재주문 OFF(`AUTO_STOP_US_REPLACE_ENABLED=false`), 이월 재주문 OFF(`POST_CLOSE_EXPIRY` 미기재), 결과 불명 재전송 금지(기존 UNKNOWN 정책). 부분체결·미체결·주문 실패는 알림 후 수동 대응한다. 필수 API 계약은 최초 매도 안전성에 필요한 범위로 검증하고, 미검증 계약을 env에 강제로 넣지 않는다. LIVE에 필요한 `KIWOOM_TRADING_ENABLED`·`ACCOUNT1_ORDER_ENABLED`가 다른 수동 주문 기능을 함께 여는지 확인한다 (`docs/s01_live_prep_runbook.md` C-3). 운영 VM 절차와 승인 지점은 그 runbook을 따른다.
4. **비상 중지와 복구**
   - 즉시 전체 중지: 화면 `전체 긴급 중지`(STOP + 사유). 재시작 불필요.
   - 종목별 중지: `일시중지`.
   - 완전 차단: `AUTO_STOP_US_MODE=OFF` 또는 `ACCOUNT1_ORDER_ENABLED=false` 후 재시작 (기존 주문 대조는 계속).
   - 이미 접수된 주문은 **키움 앱에서 직접 취소**한다. 이 기능에는 수동 취소 버튼이 없다.
   - UNKNOWN/CANCEL_UNKNOWN: 키움 앱 주문내역에서 주문번호를 찾아 화면의 `대조`로 증거 확인. 확인 후에도 이벤트는 NEEDS_REVIEW로 남고 자동으로 이어가지 않는다.
   - 복구: 원인 확인 → 증권사 주문·잔고와 화면 상태가 일치하는지 확인 → NEEDS_REVIEW 포지션은 `해제` 후 필요하면 재등록 → `RESUME`으로 긴급 중지 해제.
   - 저널 파일은 지우거나 백업으로 덮어쓰지 않는다.

## SHADOW 일일 운영 보고

미국 정규장 마감 후 첫 tick에서 알림으로 보내고(`session:{day}:{mode}:summary`), 화면과 `GET /api/auto-stop/report?day=YYYY-MM-DD&mode=SHADOW`로 다시 볼 수 있다. 손절이 없는 날에도 감시가 정상이었는지 보여 주는 것이 목적이다.

| 항목 | 내용 |
|---|---|
| 감시 | 종목 수, position_id 별 완료 슬롯 분류(정상·감시 실패·무효·보류·일시중지·스케줄 누락)와 진행 중 슬롯, 정상 감시율, 목적별 조회 시도·API 오류·검증 실패, 최대 시세 지연, 마지막 정상 감시, 데이터 품질 오류 |
| 감시 공백 | position_id 별 최대 연속 감시 공백, 정상 상태 최대 공백, 120초 초과 공백 수와 각 공백의 시작·종료·원인·상태 전이 |
| 회복 조회 | 종목별·합계 시도/성공/실패/무효/동일 시세 반복. 일반 감시와 따로 센다 |
| 장애·보류 | 종목별 장애 발생·복구 시각과 그날 최초 오류, 현재 시세 상태, 전체 보류 구간과 합계 시간, 보류 중 손절가 이하 관측 수 |
| tick | 기대 tick 수 대비 실제, 최대 tick 간격 (Scheduler heartbeat. 종목별 시세 감시와 따로 평가) |
| API | 오류 합계(일반 감시·회복 조회·주문 직전·잔고·주문상태 모두 포함)와 종류별 횟수, 시세 오류 원인별 횟수, 실제 HTTP 요청 수(api-id별), HTTP 429 횟수 |
| 손절·주문 | 트리거 수, 주문 수(원주문/재주문/이월), 체결·미체결·취소 |
| 가상 체결 | 체결가(지정가 기준) vs 손절가 % |
| 미해결 | 열린 이벤트, 미확정 주문, 확인 필요 |
| 알림·heartbeat | 알림 성공/실패/대기, heartbeat 정상 여부 |

SHADOW 보고에는 `shadow` 항목이 붙는다.

| 항목 | 내용 |
|---|---|
| `current` | 현재 `fill_model`, `shadow_replace_enabled` |
| `by_model` | 가상 체결 모델별 주문 수, 원주문/재주문/이월, 체결·취소·미체결, 가상 체결가 vs 손절가 |
| `config_changes` | 그날 모델·스위치 변경 시각과 값 |
| `mixed_models` | 하루에 모델이 둘 이상이면 true. 이 경우 합산 수치로 평가하지 않는다 |

누락·오류·회복 조회 실패·전체 보류·미해결이 있으면 WARN, 없으면 INFO로 보낸다. 휴장일은 `trading_day=false`.

감시 슬롯·조회 시도·HTTP 요청은 서로 다른 단위다. 슬롯은 감시 주기 1칸, 시도는 증권사 시세 조회 1회와 검증(목적별: 일반 감시·회복 조회·주문 전·취소 전·대체 확인), HTTP 요청은 실제 요청(429 재시도 포함)이다.

### 감시 슬롯 저장과 보고서 계산 (2026-11-27 Codex 2차 리뷰 P2 반영)

- 슬롯 식별자 = **거래일 + 모드 + position_id + 슬롯 시작 시각**. `auto_stop_daily_stats` 에 `metric='slot'`, `key='<position_id>:<시작 시각>'`, `value=분류 코드` 한 행으로 저장한다 (기존 표, 스키마 변경 없음). 같은 슬롯 재기록은 덮어써 중복 증가가 없다.
- 완료 슬롯의 최종 분류는 정확히 하나: `ok`(정상 감시) / `watch_fail`(일반 감시 API 오류) / `invalid`(무효 시세) / `held`(종목 장애·전체 보류) / `paused`(일시중지) / `missed`(스케줄 누락). 같은 슬롯에서 여러 일이 있으면 실제 관측 우선: 정상 > 감시 실패·무효 > 보류 > 일시중지 > 누락 (실패 후 일시중지되면 실패로 남는다).
- 같은 슬롯의 재시도는 슬롯이 아니라 목적별 시도 횟수(`pos_attempt_*`)로 센다.
- 슬롯은 다음 슬롯으로 넘어갈 때 확정한다. 처리되지 않고 지나간 슬롯은 직전 상태로 분류한다 (보류 중이면 held, 일시중지면 paused, 정상이면 missed). 손절 트리거·관리 종료·장 마감 후 첫 tick 에서는 진행 중이던 마지막 슬롯을 확정한다.
- 슬롯 격자 기준 시각은 그날 `metric='slot_anchor'` 로 남긴다. 보고서의 기대 슬롯 = 감시 구간 [max(개장, 등록), min(현재, 마감, 트리거, 관리 종료)) 안에서 끝난 격자 슬롯 + 트리거·관리 종료로 일찍 확정된 슬롯. 진행 중 슬롯은 `slots.in_progress` 로 따로 보이고 기대·정상에 넣지 않는다.
- 기대 슬롯마다 기록된 분류를 그대로 쓴다. 누락 합계를 맞추려 자르지 않는다. 기록이 없는 기대 슬롯은 스케줄 누락이며 `missed_unrecorded` 로 따로 보인다 (앱 중단 등). 구간 밖 슬롯 기록은 `data_quality` 오류로 표시한다.
- 정상 감시율 = 정상 슬롯 / 완료 기대 슬롯 (100% 초과 불가). 종목별(position_id별) 합 = 전체 합. 같은 티커 재등록은 position_id 가 달라 통계가 섞이지 않는다. 시도·오류·회복 통계도 `pos_*`(key=position_id)로 센다.
- 2026-11-25 등 이 변경 전의 보고서는 슬롯 기록이 없으므로 복원하거나 고치지 않는다.

### 최대 연속 감시 공백

- 일반 감시의 실제 성공 완료 시각을 `metric='watch_ok_at'`, `key='<position_id>:<시각>'` 로 영속 기록한다 (재시작 후에도 유지). 회복 조회·주문 전 조회는 넣지 않는다.
- 공백 = 감시 시작(등록 또는 개장) → 첫 성공, 성공 → 다음 성공, 마지막 성공 → 감시 종료(관리 종료·트리거·장 마감·현재). 그날 성공이 0회면 감시 구간 전체가 하나의 공백이다.
- 종목·position_id 별로 `gaps.max_sec`(최대 공백), `max_normal_sec`(종목 장애·전체 보류·일시중지가 없던 정상 상태 공백의 최대), `over_120`, `normal_over_120`, 120초 초과 공백마다 시작·종료·지속 시간·정상 상태 여부·원인(`cause`)·공백 안 슬롯 분류·상태 전이(`quote_fault`/`quote_recovered`/`pause`/`resume`/`global_hold_on|off`)를 보여 준다. 전체 합계는 `watch.gaps`.
- Scheduler tick 간격(`ticks.max_gap_sec`), 시세 신선도(`max_quote_age_sec`), 실제 감시 공백(`gaps`)은 서로 다른 지표다.

### 정상 상태 공백 판정 (2026-11-27 Codex 3차 리뷰 반영)

- 정상 여부를 슬롯 분류만으로 판단하지 않는다. 감사 기록 **전체 이력**으로 상태 구간을 복원해 공백과 겹치는지 본다 (장 시작 이전부터 이어진 상태 포함).
  - 일시중지: `pause`/`resume` (대상 position_id)
  - 종목 장애: `quote_fault`/`quote_recovered` (대상 `mode:ticker`, position_id) + 기존 카운터 이행 `quote_health_migrate`. 대체 조회 경로의 장애·복구도 감사 기록을 남긴다.
  - 전체 보류: `global_hold`
- 정상 상태 공백 = 공백 전 구간이 위 어떤 상태와도 겹치지 않고 보류·일시중지 슬롯도 없는 공백. 상태가 섞인 공백은 정상 상태가 아니다. 각 공백에 겹친 상태(`states`), 상태 전이, 원인(`global_hold`/`symbol_fault`/`paused`/`watch_fail`/`invalid`/`schedule_missed`/`interval`)을 붙이고, 감시 시작 시점의 상태(`state_at_start`)를 보인다.
- 감사 기록 없는 상태 변경 확인 (2026-11-27 Codex 4차 리뷰 P2 반영) — 조회 시각에 따라 과거 결과가 바뀌지 않게 한다.
  - **감시 종료 시점 근거 보존 (2026-11-28 Codex 5차 리뷰 P2 반영)**: 포지션의 감시가 끝나는 지점마다 전환 직전 상태(`auto_paused`, 종목 상태)를 감사 기록 복원 결과와 비교해 `metric='state_audit'`(key=position_id, 1=일치, 0=불일치)로 남긴다. 같은 날 여러 번 기록되면 작은 값(불일치)을 유지한다(`stat_min`). 기록 지점(보고서 조회 경로가 아님):
    - 관리 종료(`service.disable`), SHADOW→LIVE 전환(`promote`)
    - 손절 트리거(감시 구간 종료), 확인 필요 전환(`_review_position`, 포지션을 멈추는 `_review_event`), 외부 전량 매도(EXTERNAL_CLOSED)
    - 장 마감 처리: 장 마감까지 감시한 ACTIVE·EXITING 포지션. 끝에 `state_audit_done`(시각)을 남긴다.
  - `state_audit_done` 은 일자 처리 완료 표식일 뿐 개별 포지션 근거가 아니다. 포지션별 `state_audit` 이 없으면 완료 표식이 있어도 `state_evidence_missing` (정상 상태 판정 불가)이다.
  - 과거 날짜는 이 근거만 쓴다. 현재 시각·현재 포지션 상태·다음 날 감사 기록으로 판정을 바꾸지 않는다. `state_audit=0` 이면 `state_unaudited`.
  - 현재 상태로 확인하는 것은 **지금 감시 중인 포지션**(마감 처리 전 당일의 ACTIVE)뿐이다. 이미 감시가 끝난 포지션(관리 종료·트리거·확인 필요)의 상태를 현재 값으로 추정하지 않는다.
  - 감시 구간 끝: 손절 트리거 시각, 또는 ACTIVE·EXITING 이 아닌 포지션(NEEDS_REVIEW 포함, 감시 대상 아님)은 전환 시각. 이전에는 NEEDS_REVIEW 를 장 마감까지 감시한 것으로 계산했다.
  - 슬롯 분류와 복원 구간도 대조한다: 일시중지 구간 밖의 `paused` 슬롯, 장애·보류 구간 밖의 `held` 슬롯이 있으면 `state_unaudited`.
  - 판정 불가 포지션: `gaps.measurable=false`, `max_normal_sec=null`. 실제 전체 공백(`max_sec`, `over_120`)은 그대로 보인다.
- 지표: 전체 실제 최대 공백(`max_sec`), 정상 상태 공백의 최대(`max_normal_sec`), 120초 초과 전체 공백 수(`over_120`), 120초 초과 정상 상태 공백 수(`normal_over_120`).

### 보고서 데이터 형식 (LEGACY / SLOT_V2 / MIXED)

- 엔진은 그 거래일·모드에서 처음 tick 을 돌 때 `metric='slot_v2_since'` 에 시각을 남긴다 (장 전 tick 포함, 한 번만).
- 형식은 **포지션별**로 정한다 (2026-11-27 Codex 4차 리뷰 P2 반영). 집계 단위가 둘이다: 구버전 정상 횟수는 티커 단위(`quote_ok`, key=ticker), 신버전 슬롯은 position_id 단위.
  - `LEGACY`: 표식이 없거나 감시가 표식 전에 끝난 포지션 (예: 2026-11-25 전체). 기대 = 감시 구간 ÷ 감시 주기 내림.
  - `SLOT_V2`: 감시 시작이 표식 이후. 표식 직전 허용 오차(tick 주기 + 3초) 안에서 시작했더라도 아래 잔여가 0일 때만 SLOT_V2 다.
  - `MIXED`: 감시가 표식 전에 시작해 표식 이후까지 이어진 포지션 (장중 버전 전환), 또는 허용 오차 안 시작이지만 구버전 성공이 남아 있는 포지션. 기대 = 표식 전 구간 ÷ 주기 올림 + 표식 이후 슬롯 기대. 슬롯·공백은 표식 이후만 측정(`gaps.partial=true`, `measured_from`).
- 티커별 잔여 = `quote_ok`(티커) − 그 티커 SLOT_V2·MIXED 포지션의 신버전 성공(완료 슬롯 ok + 진행 중 슬롯 성공 1회. 신버전도 같은 `quote_ok` 를 슬롯당 1회 올리므로 빼야 중복이 없다).
  - 잔여를 받을 수 있는 포지션(LEGACY·MIXED)이 하나면 그 포지션에 준다 (MIXED 는 잔여 + 신버전 완료 슬롯 ok).
  - 둘 이상이면 나누지 않는다: 포지션 `ok_checks=null`, `legacy_ticker_shared`, `watch.legacy_ticker_totals` 에 티커 합계(정상·기대)로 한 번만 센다.
  - 잔여를 받을 포지션이 없는데 잔여가 남으면 `unattributed_legacy_ok` 로 보이고 어디에도 더하지 않는다.
  - 잔여 < 0(일계가 상세보다 작음)이면 0 으로 자르지 않고 `ok_checks=null`, `aggregate_mismatch`, 측정 불가로 센다.
  - 정상 > 기대이면 100% 로 자르지 않고 `missed=null`, 감시율 `null`, `aggregate_exceeds_expected`.
- 예: 같은 티커 구버전 2/2 후 관리 종료 → 신버전 재등록 3/3 = 전체 5/5, 누락 0, 100%. 허용 오차 안 전환인데 구버전 성공 1회가 있으면 MIXED 로 그 1회를 보존한다.
- 구버전 몫(일시중지·보류·감시 실패·무효 슬롯 수, 최대 공백)은 측정할 수 없으므로 `null` 이다.
- **귀속 불확실성 (2026-11-28 Codex 8차 리뷰 P2 반영)**: 같은 티커에 감시 구간 끝을 입증할 수 없는 구버전 기간 포지션(LEGACY·MIXED, `watch_end_unverified`)이 있으면, 그 포지션도 티커 일계에 기여했을 수 있으므로 나머지 구버전 포지션을 유일한 귀속 대상으로 보지 않는다. 해당 LEGACY·MIXED 포지션의 정상·누락·정상률·감시 실패·무효는 `null`(`legacy_attribution_uncertain`)이며 유효 소계에서 빠진다. 신버전 슬롯(SLOT_V2)의 position_id 별 성공은 그대로 유지된다. 보고일 시작 전 종료가 입증된 포지션은 기여 후보가 아니다.
- 원시 일계는 `ticker_daily_raw`(티커별 `quote_ok`·`quote_fail`·`quote_invalid`·신버전 포지션 성공·귀속 상태 single / shared / uncertain / position_slots_only)로 따로 보존하며 전체 평가 집계에 더하지 않는다. Slack·웹은 "티커 일계 정상 N회 귀속 불가"로 표시한다.

### 측정 불가·부분 측정 표시 (API · Slack · 웹 공통)

- `0` 은 실제로 측정한 0 이다. 측정할 수 없는 값은 `null` 이며 Slack·웹에는 "측정 불가"로 쓴다.
- 누락 원인 분해(보류·일시중지·감시 실패·스케줄 지연)는 측정 가능한 포지션 합만 보이고, 원인을 측정할 수 없는 누락은 `cause_unmeasured_missed` 로 따로 보인다. 모두 측정 불가면 "누락 661 (세부 원인 측정 불가)"처럼 쓰고 `= 0 + 0 + 0 + 0` 식의 가짜 분해를 쓰지 않는다.
- 커버리지: `ok_coverage`(정상 횟수), `gaps.coverage`(실제 공백), `gaps.normal_coverage`(정상 상태 공백) 각각 `full` / `partial` / `none`, 측정·부분 측정·미측정 포지션 수를 함께 보인다. 부분 측정이면 `max_sec`·`max_normal_sec` 은 측정된 포지션 기준의 하한이다. 측정 포지션이 하나도 없으면 `null`.
- **전체 기대·성공 집계 (2026-11-28 Codex 5차 리뷰 P2 반영)** — 기대와 성공의 측정 가능 여부를 따로 본다.
  - 기대(`watch.expected`): 모든 포지션의 확인된 기대를 합한다. 성공을 측정할 수 없다고 기대를 빼지 않는다.
  - 성공·누락·정상률·감시 실패·무효·시도: 측정 불가 포지션이 하나라도 있으면 전체는 `null`. 측정된 범위의 합은 `watch.measured_subtotal`(종목 수·기대·정상)로 따로 보이며 전체 통계가 아니다.
  - 상태 구분 `watch.ok_status`: `no_targets`(감시 대상 없음, 기대·정상 0 / 감시율 null) · `full`(모두 측정, 실제 성공 0 이면 정상 0) · `partial` · `unmeasured`. 포지션별 배분은 안 되지만 티커 합계가 확인된 LEGACY 동일 티커 포지션은 측정으로 보고 `ok_ticker_aggregated_positions` 로 보인다 (그룹 합계는 전체에 정확히 한 번).
  - 예: 유일한 MIXED 포지션 기대 8·정상 null → 전체 기대 8, 정상·누락·정상률 null, `ok_coverage=none`.
- **오류 통계 (LEGACY 복원)**:
  - 일반 감시 API 실패(`watch.api_errors`)·무효(`watch.invalid`): 신버전은 티커 일계(`quote_fail`/`quote_invalid`)와 포지션 상세(`pos_watch_fail`/`pos_watch_invalid`)를 같은 호출에서 함께 올린다 → 같은 범위·같은 의미. 티커 일계 − 신버전 상세 = 구버전 몫이며 정상 횟수와 같은 규칙으로 귀속한다(하나면 귀속, 여럿이면 티커 그룹, 음수면 `null`·`aggregate_mismatch`).
  - 구버전(6f196f5) `quote_fail` 은 일반 감시와 주문 직전 시세 조회 실패를 함께 셌다 (`quote_fail_source=ticker_daily`). 2026-11-25 는 주문이 없어 6회 모두 일반 감시 실패다.
  - 신버전에만 있는 지표 — 일반 감시 시도, 회복 조회, 주문 직전 조회, 보류 중 관측, 지연 처리, HTTP 요청·429, 오류 범주별 수, 잔고·주문 회복 조회 — 는 그 범위를 신버전이 전부 기록했을 때만 값이 있다. 구버전 기간이 섞이면 `null` 이다 (구버전 회복 조회 실패는 저널이 아니라 로그에만 있었으므로 추가하지 않는다).
  - 전체 API 오류(`api.errors`)는 구버전부터 있던 `api_error` 일계 그대로다.
  - 2026-11-25: 정상 73/734, 누락 661, 일반 감시 실패 6 (CINF 2, EVRG 4), 전체 API 오류 6, 일반 감시 시도·회복 조회·HTTP 요청·감시 공백 `null`.
- **개별 집계 무결성 (2026-11-28 Codex 6차 리뷰 P2 반영)** — 집계 순서: position 별 검증 → LEGACY 티커 그룹 검증 → 유효·불일치 구분 → 전체·유효 소계 → 품질 표시.
  - 포지션(`ok_integrity`)이나 티커 그룹(`integrity`)에서 정상 > 기대이면 `exceeds_expected`. 전체 합이 정상 범위여도 숨기지 않는다: 전체 정상·누락·정상률 `null`, `watch.ok_integrity=invalid`, `integrity_errors` 에 단위별 내역.
  - 원시 성공 기록은 `watch.ok_recorded` 로 보존한다 (정상 평가에 쓰지 않음). 유효 소계(`measured_subtotal`: 종목 수·기대·정상·누락·정상률)에는 유효한 포지션·그룹만 넣는다.
  - `ok_coverage` 의미(값이 있는 범위)는 그대로다. "값이 있음"과 "값이 유효함"은 `ok_integrity` 로 구분한다.
  - SLOT_V2 의 정상은 기대 슬롯 중 ok 로 기록된 슬롯이므로 구조적으로 기대를 넘지 않는다 (구간 밖 기록은 `slot_out_of_window`).
  - 예: CINF 391/390 + EVRG 20/344 → 기대 734, 원시 기록 411, 전체 누락·정상률 `null`, 유효 소계 EVRG 20/344(누락 324), CINF `aggregate_exceeds_expected`.
- **최초 영구 감시 종료 시각 (2026-11-28 Codex 7차 리뷰 P2 반영)**
  - 일반 감시(ACTIVE)가 끝나는 상태 전이와 **같은 UPDATE 문**에서 포지션 `details.watch_ended_at`(+`watch_end_reason`)을 한 번만 기록한다 (기존 `details` 열, DDL 없음). SET 식의 `state` 는 갱신 전 값이라 ACTIVE 에서 벗어날 때만 남는다. 전이가 실패하면(행 0) 함께 남지 않는다.
    - ACTIVE → EXITING (최초 손절 트리거, `create_event`), ACTIVE → NEEDS_REVIEW (`store.review`), ACTIVE → DISABLED·EXTERNAL_CLOSED (`update_position`: 관리 종료, SHADOW→LIVE 전환, 외부 전량 매도), NEEDS_REVIEW 로 등록(`insert_position`, 감시를 시작하지 않음).
  - 이후 NEEDS_REVIEW → DISABLED, 체결 반영, 사용자 해제·일시중지, 주문 대조, 알림·감사, 재시작은 이 값을 바꾸지 않는다. `updated_at`(마지막 수정 시각)은 종료 시각으로 쓰지 않는다.
  - 일일 마감·일시중지는 영구 종료가 아니다. `record_watch_end`(그날 상태 근거, `state_audit`)와 별개이며, ACTIVE 포지션은 다음 거래일에도 그대로 감시한다.
  - **정확한 시각과 상한 근거 구분 (2026-11-28 Codex 8차 리뷰 P2 반영)** — `_watch_end` → (정확한 시각, 상한, 근거)
    - 정확한 시각: `watch_ended_at`(recorded), 또는 이전 버전 포지션의 이력 중 ACTIVE 이탈을 입증하는 것 — 첫 손절 트리거, LIVE 전환 감사(ACTIVE 만 가능), 확인 필요·외부 매도 알림, 이전 상태가 ACTIVE 로 기록된 관리 해제 감사 (`watch_end_from_history`).
    - 상한(ended_by, "그 시각엔 이미 끝나 있었다"): `details.watch_ended_by`, 이전 상태가 ACTIVE 가 아닌 관리 해제 감사의 `prev_updated_at`, 이전 상태가 없는 구버전 관리 해제 감사 시각, 현재 `updated_at`. 후속 관리 해제 시각을 최초 종료 시각으로 쓰지 않는다.
    - ACTIVE 가 아닌 포지션 행을 갱신하는 모든 문장(상태 전이·일시중지·체결 반영 등)은 덮어쓰기 전 `updated_at` 을 같은 문장에서 `watch_ended_by` 로 보존한다 (처음 한 번). 갱신 전 `updated_at` 은 그 행의 마지막 변경 시각이고 그 뒤 상태가 바뀌지 않았으므로 그때 이미 ACTIVE 가 아니었다. 전이가 실패하면 남지 않는다.
    - `disable()` 감사에 `prev_state`·`prev_updated_at` 을 남긴다.
    - 정확한 시각이 없을 때: 상한이 보고일 감시 시작 시각 이하(같은 시각 포함)면 그날 감시 구간이 없으므로 제외(입증됨). 개장 시각의 실제 손절 트리거는 상한과 별개인 정확한 시각이며 기존 특수 처리(구간 길이 0, 당일 이벤트 근거)를 따른다. 아니면 감시 대상에 넣되 기대·정상·공백 `null`(`watch_end_unverified`). 존재하지 않았던 감시 구간을 만들지 않으며 과거 기록은 고치지 않는다.
- **보고일 감시 대상 선정 (2026-11-28 Codex 6차 리뷰 P2 반영)** — 그날 정규장 [개장, 마감·현재] 과 포지션의 실제 일반 감시 구간이 겹치는 포지션만 감시 대상이다.
  - 감시 시작 = max(개장, 등록). 감시 끝 = 첫 손절 트리거 / ACTIVE·EXITING 이 아닌 포지션은 최초 영구 감시 종료 시각 / 마감.
  - 일반 감시는 ACTIVE 만 하고 트리거 이후 ACTIVE 로 돌아가는 경로가 없으므로, 그날 감시 시작 전에 트리거된 포지션(전날 SOLD·DONE, 전날 이월 등)은 감시 대상이 아니다. 과거 청산 이벤트가 있다는 이유만으로 포함하지 않는다.
  - 구간 길이 0 은 그날 개장 시각 트리거처럼 당일 이벤트 근거가 있을 때만 포함한다 (기대 0).
  - 전 거래일 청산 이벤트의 당일 주문 대조·이월은 `exit_followups` 로 따로 보이며 감시 통계에 넣지 않는다. 주문 통계(`orders`)·청산 이벤트 이력은 그대로다.
  - **`exit_followups` 선정 근거 (2026-11-28 Codex 7차 리뷰 P2 반영)** — 현재 상태가 아니라 보고일(뉴욕 달력일)에 실제로 있었던 이력으로 고른다 (`_followup`). 주문별 `reasons`:
    - `created_on_day`: 보고일 생성 주문(이월·재주문)
    - `fill_applied_on_day`: 체결 원장 `auto_stop_fill_ledger.applied_at` 이 보고일인 증분 체결
    - `order_events_on_day:*`: 보고일 주문 알림(취소 확정·소멸·체결·미체결 경과·UNKNOWN 해제 등)
    - `unknown_resolved_on_day`: 보고일 `resolve_unknown` 감사
    - `unresolved_at_day_start`: 보고일 전 생성 + 지금도 미해결이거나 최종 종료 근거 시각이 보고일 시작 이후. 나중에 주문이 종료돼도 그날 미해결이었던 사실은 바뀌지 않는다 (`state_now` 만 최신 상태).
    - `resolution_time_unverified`: 종료 근거 시각을 찾지 못했는데 `updated_at`(종료 시각의 상한)이 보고일 이후 (근거 부족 표시)
    - `final_evidence_conflict`: 서로 다른 최종 상태를 입증하는 근거가 함께 있음 (가장 이른 시각을 고르지 않는다)
  - **최종 종료 증거 (2026-11-28 Codex 8·9차 리뷰 반영)** — 그 주문 자체의 종료를 입증하는 근거만 쓴다 (`_final_evidence_at`). 현재 상태에 따라 수집 대상을 고르지 않고, 이 주문의 유효한 종료 증거를 모두 모은 뒤 증거마다 입증하는 최종 상태를 분류한다.
    - `details.final`(상태·시스템 확인 시각·출처) → 그 상태
    - `resolve_unknown` 감사의 `broker_state` ∈ FILLED·CANCELLED·REJECTED → 그 상태. OPEN(접수 확인)·PARTIAL(부분체결)·누락(구버전 감사)·알 수 없음은 종료 증거가 아니다.
    - 전량 체결 원장 → FILLED, 우리 취소 확정·마감 소멸 알림(`order:{id}:cancelled|expired`) → CANCELLED, `details.reject` → REJECTED, `details.not_sent` → NOT_SENT (시각 = 전송 시각)
    - 취소 요청·대기·거부, 미체결 경과, 접수, 부분체결 기록은 종료 증거가 아니다. 이벤트 단위 확인 필요 알림과 다른 주문의 알림은 쓰지 않는다.
    - 현재 최종 상태와 다른 상태를 입증하는 증거가 하나라도 있으면 종료 시각을 확정하지 않고 `final_evidence_conflict` (원본 증거는 그대로). 모두 일치하면 가장 이른 시각.
    - 시각은 모두 시스템 확인·반영 시각이며 증권사 실제 체결 시각과 구분한다.
  - **최종 상태와 종료 증거의 원자 저장 (2026-11-28 Codex 9차 리뷰 P2 반영)** — `store.transition(..., evidence=[(key, value)])` 가 같은 `BEGIN IMMEDIATE` 쓰기 트랜잭션에서 현재 행의 `details` 를 읽어 기존 내용을 보존한 채 증거를 덧붙이고(같은 값은 다시 넣지 않음) 상태와 함께 한 UPDATE 로 쓴다. 조건부 전이가 실패하면 아무것도 쓰지 않고, 상태와 증거는 함께 커밋·롤백된다. 트랜잭션 안에서 외부 API 를 호출하지 않는다.
    - 증권사 대조 FILLED·CANCELLED·REJECTED: `details.final`(출처 `status`, 확인 체결 수량)
    - 전송 시점 거부: `details.reject` + `details.final`(출처 `send_reject`), 입력 검증 실패 미전송: `details.not_sent` + `details.final`(출처 `send_not_sent`)
    - `resolve_unknown()` 이 FILLED·CANCELLED·REJECTED 로 확정할 때: `details.final`(출처 `manual_resolve`). SUBMITTED·PARTIAL_FILLED 해제는 최종 종료가 아니므로 쓰지 않는다. 감사 기록·주문번호·체결 원장·NEEDS_REVIEW 는 10차부터 같은 트랜잭션에 함께 저장한다 (위 '사람 확인 상태 전이의 원자 처리').
    - 롤백되면 기존 미확정 상태가 유지되어 재시작 후 읽기 전용 대조로 다시 확정한다 (자동 재전송 없음, 전송 경로의 SENDING 은 기존 정책대로 UNKNOWN). 체결 원장이 먼저 커밋되고 상태 전이 전에 중단돼도 재대조에서 같은 누적 수량은 NOOP 이라 이중 차감이 없다.
    - 이벤트: 지금도 열림(`event_open`), 보고일 이벤트 알림(`event_alerts_on_day`)
  - 당일 활동이 없는 오래된 종료 이벤트는 제외한다. 최종 상태가 DONE·NEEDS_REVIEW 라는 이유로 보고일 이력을 빼지 않는다.
  - 시각·수량 구분: `fills_on_day[].applied_at` = 시스템이 체결을 확인·반영한 시각, `broker_fill_time` = 원장 증거에 증권사 체결 시각이 있을 때만 (없으면 `null`, 추정 없음). `cum_filled_now` = 현재 누적 체결, `fills_applied_qty_on_day` = 보고일 신규 반영 수량 (원장 PK 로 같은 체결은 한 번만). 합계 `exit_followup_fills_applied_qty` 는 일반 감시 횟수·당일 신규 주문 수와 별개다.
  - 감시 대상이 없는 날: `watched_positions=0`, 기대 0, `ok_status=no_targets`, `ok_coverage=none`, 정상률 `null`.
- 장 마감 요약 알림은 감시 대상이 있는데 정상 횟수 커버리지 또는 정상 상태 공백 커버리지가 `full` 이 아니거나, 집계 무결성 오류가 있거나, 누락이 `null` 이면 INFO 가 아니라 WARN 이다 (측정 품질이 불완전한 날을 정상으로 표시하지 않는다).
- 보고서 생성은 읽기 전용이다. 기존 저널·저장된 보고서를 바꾸지 않는다.

### 저장량과 보고서 성능 (측정)

- 감시 주기 60초·30초 tick 에서 종목·분당 약 2행(`slot` 1, `watch_ok_at` 1). 시험 측정: 10종목 1시간 1,190행, 저널 파일 증가 약 156KB(같은 시간의 다른 기록 포함), 보고서 계산 0.02초.
- 추정: 정규장 6.5시간 기준 종목당 하루 약 780행·약 100KB. 2종목이면 연(약 250거래일) 약 50MB, 최대 20종목이면 연 약 0.5GB. 보고서는 그날 행만 읽는다 (PK `day, mode, metric, key`).
- 저널은 자동 삭제하지 않는다 (AGENTS.md). 장기 보관 정책이 필요하면 별도 승인된 배포 작업으로 다룬다.

## 저널 백업

- `python -m scripts.auto_stop_journal_backup --dest /var/backups/mystockapp` (기본 30개 보관). SQLite backup API로 원본을 읽기 전용으로 열어 일관된 사본을 만들고 무결성 검사를 한다. 원본 폴더로는 백업하지 않는다.
- 권장: 하루 2회 cron (미국 개장 전, 마감 후).
- **백업을 원본 위치에 복원하지 않는다.** 과거 사본으로 덮으면 이미 보낸 주문 기록이 사라져 중복 전송 방지가 깨진다. 백업은 사고 조사용이다.

## 거래소 캘린더

- 자체 규칙 구현(`trading/auto_stop/us_calendar.py`, 2020–2040, 범위 밖은 닫힘)을 유지한다.
- 2026-11-24에 NYSE 공식 일정(nyse.com/markets/hours-calendars)과 2026–2028 휴장·조기폐장을 대조해 모두 일치했다 (`tests/test_us_calendar.py`).
- `exchange_calendars`와 비교: 장점은 커뮤니티 유지보수, 단점은 새 의존성(pandas 등)과 버전 업데이트 의존, 임시 휴장도 결국 사후 반영이라는 점. 공식 일정과 일치하고 의존성이 없으므로 교체하지 않는다.
- 임시 휴장(예: 2025-01-09 국가 애도일)은 어떤 라이브러리도 미리 알 수 없다. NYSE 공지를 보면 `AUTO_STOP_US_EXTRA_CLOSED_DATES` / `_EXTRA_EARLY_CLOSE_DATES`에 넣고 재시작한다.
- 매년 말 다음 해 공식 일정과 테스트 표를 갱신한다.

## 외부 heartbeat

- 알림이 오지 않는 장애에 대비해, 외부 업타임 모니터가 `GET /api/auto-stop/health`(Bearer `SITES_API_KEY`)를 주기적으로 확인하게 한다.
- 정규장 중 다음이면 경보를 보낸다.
  - `heartbeat_age_sec`가 120초 초과
  - `unknown_orders > 0`
  - `needs_review > 0`
- 장 시작 "감시 시작" 알림이 오지 않으면 감시가 멈춘 신호다.

권장 구성 (push 방식, API 키를 외부 서비스에 주지 않음):

1. Healthchecks.io 같은 push 모니터에 체크를 만든다 (주기 1분, 유예 5분). ping URL은 비밀값으로 다룬다.
2. VM crontab에 1분마다 로컬 health를 확인하고 정상일 때만 ping하는 줄을 넣는다. `SITES_API_KEY`와 ping URL은 권한 600 파일(예: `~/.config/mystockapp/heartbeat.env`)에서 읽는다.

   ```cron
   * * * * * . $HOME/.config/mystockapp/heartbeat.env && curl -fsS -m 10 -H "Authorization: Bearer $SITES_API_KEY" http://127.0.0.1:8000/api/auto-stop/health | jq -e '(.market_open | not) or (.heartbeat_age_sec != null and .heartbeat_age_sec < 120 and .unknown_orders == 0 and .needs_review == 0)' >/dev/null && curl -fsS -m 10 "$HC_PING_URL" >/dev/null
   ```

   - 앱이 죽었거나, 장중 heartbeat가 120초를 넘었거나, UNKNOWN·확인 필요가 생기면 ping이 끊겨 모니터가 경보를 보낸다.
   - 장외에는 앱이 살아 있기만 하면 ping한다.

## 미검증 API 계약과 검증 절차

| 항목 | 상태 | 현재 처리 | 검증 |
|---|---|---|---|
| `usa20101` 시세 시각(`dt`+`bid_tm`) 갱신 주기 | 미확인 | LIVE 차단 (`USA20101_QUOTE_TIME`) | 조회 전용 |
| `usa20101` 매수1호가 필드 | 미확정 | 현재가 기준 (`USA20101_BID`) | 조회 전용 |
| `ust21070` `sell_alowq`가 앱 매도가능수량과 같은지, 미체결 매도 차감 | account1 미확인 | LIVE 차단 (`UST21070_SELLABLE`) | 조회 전용 (차감 여부는 미체결 매도가 있을 때만 확인 가능) |
| `ust21150` 주문·체결·잔여·취소 수량과 상태명 | 정규화는 있음, account1 실응답 미대조 | LIVE 차단 (`UST21150_STATUS`) | 조회 전용 (과거 수동 주문 내역) |
| `ust21150` 체결 평균가 | 정규화에 필드 없음 | `avg_fill_price` NULL, 보고는 지정가 기준 | 조회 전용 (필드 존재 확인) |
| account1 실계좌 `ust20001` 매도 | 직접 미검증 | 기본 LIVE 1주 상한. 아래 대체 근거 적용 시에도 직접 검증은 미완료 | 최초 자연 손절 후 직접 대조 |
| `ust20003` 부분체결 후 취소 | 모의 전량 미체결 취소만 확인. 실계좌 취소 증거 없음 | 자동 취소 차단 (`UST20003_PARTIAL_CANCEL`). CINF·EVRG는 별도 승인 시 허용하되 취소 확정 증거가 완전할 때만 재주문 | **실주문 필요** (별도 시험 없이 최초 자연 발생 건으로 대조) |
| 장 마감 후 미체결 지정가 처리 | 미확인 | 전날 주문이 있던 이월은 NEEDS_REVIEW (`POST_CLOSE_EXPIRY`) | **실주문 필요** |
| 주문번호의 날짜별 재사용 | 미확인 | 유니크 키에 NY 주문일 포함 | 주문내역 장기 관찰 |
| 거래정지·서킷브레이커 신호 | API 필드 미확인 | 시세 나이로만 감지. 주문 거부 → NEEDS_REVIEW | 발생 시 관찰 |
| 키움 호출 한도 | 문서 없음 | 조회만 429 백오프(2/4/8초 재시도), 종목 수 상한 20, 회복 조회 429 반복 시 간격 2·4배, 일일 보고에 429·HTTP 요청 수 집계 (예외로 끝난 호출 포함) | SHADOW 관찰 |
| 2026-11-25 최초 `QuoteUnavailable` 원인 | **미확인** (당시 로그에 예외 이름만 남음) | 원인 정보를 `QuoteUnavailable.info`/`__cause__`로 보존하고 구조화 기록. 범위 미확정 오류는 전체 카운터에도 센다 | SHADOW 재검증 시 `first_error`·`recent_quote_errors` 확인 |

### 조회 전용 확인 (VM, 정규장 중, 주문 없음)

`scripts/auto_stop_readonly_probe.py`는 주문 모듈을 import하지 않는다 (테스트로 확인).

1. `python -m scripts.auto_stop_readonly_probe quote --ticker <보유종목> --exchange ND --samples 5 --interval 20`
   - `dt`/`bid_tm`이 분 단위로 갱신되고 `age`가 120초 이내, `cur_prc`가 키움 앱과 같으면 `USA20101_QUOTE_TIME`.
   - 필드 목록 중 앱의 매수1호가와 같은 값의 필드를 찾으면 `KIWOOM_US_ORDERBOOK_BID_FIELD`/`_ASK_FIELD`에 넣고 `USA20101_BID`.
2. `python -m scripts.auto_stop_readonly_probe balance --ticker <보유종목>`
   - 행이 정확히 1개이고 `sell_alowq`가 앱 매도가능수량과 같으면 `UST21070_SELLABLE`.
3. `python -m scripts.auto_stop_readonly_probe orders --date <과거 수동 주문이 있던 YYYYMMDD>`
   - 체결·부분체결·취소 주문 각각에서 `ord_qty`/`cntr_qty`/`ord_remnq`/`cncl_qty`/`ord_stat_nm`과 정규화 결과가 앱 주문내역과 같으면 `UST21150_STATUS`. 가격 후보 필드는 기록만 한다.
4. 결과를 이 문서에 날짜와 함께 기록하고 env에 이름을 추가한 뒤 재시작한다.

#### `USA20101_QUOTE_TIME` 일회성 원본 필드 기록 (G7, 2026-12-16 설계 승인)

위 1번 조회 스크립트는 별도 프로세스에서 토큰을 새로 발급한다 (`issue_token`). 운영 프로세스의 토큰과 간섭할 수 있어(G7, 인과 미확정) 이 계약에는 쓰지 않는다. 대신 자동 손절이 이미 받은 응답에서 필드 6개만 기록한다 (`trading/auto_stop/quote_capture.py`).

- 호출 지점: `LiveStopSellBroker._quote_once`가 usa20101 응답을 받은 뒤 한 번. 추가 증권사 호출·토큰 발급 0건. 등록 시 거래소 확정(`probe_exchange`)은 기록하지 않는다. 기존 자동손절 감시·시세 판단·주문 로직은 바꾸지 않는다.
- 기록 항목(허용 목록): 종목·거래소, `cur_prc`·`pred_pre_sig`·`pred_pre`·`base_pric`·`dt`·`bid_tm`(형식 검증을 통과한 응답 문자열 그대로, 가격 표현·부호 보존), 수신 시각(`received_at`, 원래 정밀도 + KST 표기), `parse_ok`, `unverified`(누락·형식 불일치 필드 이름). 형식이 틀린 값, dict·list 같은 복합값, 32자 초과 값은 문자열로 바꿔 저장하지 않고 `null` + `unverified`로만 남긴다. 호가 단계·토큰·계좌·헤더는 기록하지 않는다. 요청과 응답의 종목·거래소가 다르면 기록하지 않는다.
- `parse_ok=true`는 시세 해석(가격·종목·거래소) 성공만 뜻한다. 정규장 여부(개장 전 `pre_open`)와 120초 신선도는 판정 때 `dt`/`bid_tm`과 `received_at`으로 따로 검증한다.
- 켜기: `AUTO_STOP_US_QUOTE_CAPTURE_UNTIL`(ISO 시각, 오프셋 없으면 KST). 비어 있으면 꺼짐(기본). 그 시각이 지나면 재시작 없이 멈춘다. env 추가와 재시작은 별도 승인 대상이다.
- 양 제한: 종목별로 증권사 시각(`dt`, `bid_tm`)이 바뀌었거나 직전 기록 후 60초가 지났을 때 한 줄. 같은 시각 안에서는 (1) 최초 음수 현재가 표본, (2) 직전 기록이 불완전(필드 누락·해석 실패)했을 때 최초 완비 표본만 추가로 쓴다. 음수·상태 변화가 반복돼도 같은 시각의 모든 응답을 쓰지는 않는다. 파일 전체 5,000줄·2.56MB(줄당 512바이트) 상한이며, 재시작 후에도 파일에서 다시 센다(상한에 닿으면 계수 중단).
- 저장: 저널과 같은 폴더의 `g7_usa20101_capture.jsonl` (권한 600, Git 제외). 저널 SQLite·운영 DB·스키마는 건드리지 않는다. 수집 파일은 계약 검증 증거로 별도 보존한다.
- 파일 안전: `O_NOFOLLOW`·`O_NONBLOCK`으로 한 번 열고, 같은 fd의 `fstat`로 일반 파일·현재 사용자 소유·하드링크 1개·비정상 크기 아님을 확인한 뒤에만 권한 변경·줄 수 계수·append를 한다. 심볼릭 링크·FIFO·소켓·폴더·장치·다른 소유자 파일은 열지 못하거나 확인 단계에서 건너뛴다(대상 파일 내용·권한 불변). 경로를 다시 열지 않는다. 이 옵션을 못 쓰는 환경이면 기록하지 않는다.
- 실패 처리: 공통 잠금은 비차단으로 잡고, 못 잡으면 그 표본만 생략한다(다른 종목 시세 반환은 기다리지 않음). 권한 오류·디스크 부족·불완전 쓰기도 그 표본만 생략하고 실패로 처리한다(다음 유효 표본을 막지 않음). 불완전 쓰기 조각은 삭제·수정하지 않으며, 다음 기록은 줄바꿈으로 분리해 붙인다. 판정 때 JSON으로 읽히지 않는 줄은 불완전 기록(REVIEW)으로 제외한다. 일반 로컬 파일 쓰기는 동기식이며 `O_NONBLOCK`이 디스크 지연까지 없애지는 않는다 (격리 Mac 측정: 중앙값 약 0.06ms, 4,999줄 계수+추가 약 1.7ms — VM 상한 아님).
- 안전: 기록은 응답을 읽기만 하고 어떤 오류도 밖으로 내보내지 않는다. 시세 판단(신선도 120초, 개장 전 거부)·손절·매도 로직과 반환 `Quote`는 기록 여부와 같다 (`tests/test_auto_stop_quote_capture.py`).
- 판정 (오프라인): `|cur_prc| = base_pric ± pred_pre`, `pred_pre_sig`와 `cur_prc` 부호의 일치, 정규장 중 `dt`/`bid_tm`의 분 단위 갱신, `received_at`과의 차이 120초 이내. `base_pric`는 전일 종가, `cur_prc`는 같은 분의 독립 시세와 대조한다. `unverified`가 있는 줄, 비교할 수 없는 줄은 REVIEW로 둔다.
- 종료·제거: 기록이 끝나면 env를 지우고, 이 모듈과 `brokers.py` 호출 1곳을 제거하는 PR을 낸다. 수집 파일은 결과를 이 문서에 옮긴 뒤 별도 승인으로 정리한다. 문제가 생기면 직전 배포 커밋으로 코드만 되돌리고 재시작한다 (저널·설정 유지).

#### 조회 전용 확인 기록

계좌번호·토큰·원 응답 전문은 적지 않는다. 필드명, 값의 일치 여부, 확인 시각만 기록한다. "판정"이 `확인`인 계약만 `AUTO_STOP_US_VERIFIED_CONTRACTS`에 넣는다.

| 계약 | 확인일(ET) | 근거 (필드·비교 대상) | 판정 |
|---|---|---|---|
| `USA20101_QUOTE_TIME` | | `dt`/`bid_tm` 갱신 간격, 최대 age, `cur_prc` vs 앱 | 미확인 |
| `USA20101_BID` | | 앱 매수1호가와 같은 필드명 | 미확인 |
| `UST21070_SELLABLE` | | 행 수, `sell_alowq` vs 앱 매도가능수량 | 미확인 |
| `UST21150_STATUS` | 주문일 2026-11-19 (서버 원본 대조·운영자 앱 대조 완료, 기록 2026-12-16) | Codex 서버 `ust21150` 원본 대조: MMM 071 매도 10주 $181.30 전량 체결(`FILLED`), NVDA 073 원주문 20주 정정(`MODIFIED`), NVDA 075 매도 20주 $152.66 전량 체결(`FILLED`), ELV 066→072 기존 저널 증거와 일치. 운영자 영웅문Global 대조와도 같음 (아래 'UST21150_STATUS 검증 기록') | **최초 LIVE 범위 근거 충족** — 계약 기록이며, `AUTO_STOP_US_VERIFIED_CONTRACTS` 적용은 별도 승인 |
| 체결 평균가 필드 | | 가격 후보 필드명과 앱 체결가 일치 여부 (계약 이름 없음, 매핑은 별도 승인) | 미확인 |

#### UST21150_STATUS 검증 기록 (2026-12-16)

계좌번호·전체 주문번호·원 응답 전문은 적지 않는다.

| 종목 | 주문번호(끝) | 서버 `ust21150` 원본 (Codex 대조) | 운영자 앱 (영웅문Global, 2026-12-15) |
|---|---|---|---|
| MMM | 071 | 매도 10주, $181.30, 전량 체결 → `FILLED` | 같음 |
| NVDA | 073 | 원주문 20주 정정 → `MODIFIED` | 073 → 075 정정 |
| NVDA | 075 | 매도 20주, $152.66, 전량 체결 → `FILLED` | 같음 |
| ELV | 066 → 072 | 기존 저널 증거(A-3, 2026-12-09)와 일치 | — |

- 판정: 최초 LIVE 범위(매도 전량 체결, 정정 주문, 무효·정정 원주문)에서 `UST21150_STATUS`의 상태·수량 정규화 근거가 충족됐다. 운영자 앱 추가 확인은 요구하지 않는다.
- **계약 기록과 플래그 적용은 별개다.** 이 기록은 검증 근거의 승인이다. 운영 `AUTO_STOP_US_VERIFIED_CONTRACTS`에 `UST21150_STATUS`를 넣는 것은 별도 승인 후의 운영 작업이며, 이 기록만으로 env를 바꾸지 않는다.
- 아직 서버 원본으로 대조하지 않은 형태: 정상 부분체결 행, 순수 취소 행(`cncl_qty>0`). 이 형태들은 아래 기존 주문 상태 처리 로직이 다루므로, 최초 LIVE 필수 조건으로 두지 않는다. 실제로 나오면 그 주문의 원본 행을 기록에 추가한다.

주문 상태 처리 로직 (엔진 `_reconcile_one`, 운영 정책과 무관하게 항상 같다):
- 정상 부분체결 (`OPEN`·`PARTIAL`, 체결 > 0): 체결분을 반영하고 `PARTIAL_FILLED`로 계속 추적한다. 부분체결 자체는 NEEDS_REVIEW가 아니다.
- 순수 취소 (`CANCELLED`, 잔여 0)는 실제 분기에 따라 다르다.
  - 장중 외부 취소 (자기 취소 요청 없음, 주문 세션 마감 전): 취소를 확정하고 NEEDS_REVIEW + 알림.
  - 자체 취소 (`CANCEL_PENDING`·`CANCEL_UNKNOWN` 뒤의 취소 확정): 취소 확정 + INFO 알림. 대체 승인 포지션은 같은 행에서 `체결 + 취소 = 주문`, 잔여 0일 때만 확정하고, 어긋나면 계속 대조한다.
  - 장 종료 후 소멸 (주문 세션 마감 이후 취소 상태): 취소 확정 + WARN 알림. 잔여는 아래 이월 정책을 따른다.
  - 취소 응답의 잔여 수량이 0이 아니면 NEEDS_REVIEW.
- 무효·거부 (`REJECTED`): NEEDS_REVIEW. 자기 주문이 정정(`MODIFIED`) 등 그 밖의 상태로 보이면 '상태 해석 불가'로 NEEDS_REVIEW (엔진은 정정 주문을 보내지 않는다). 같은 종목의 외부 정정 주문은 #22 외부 주문 판정을 따른다.

최초 LIVE 운영 정책 (위 로직과 별개, 스위치·계약 게이트):
- 자동취소·잔여 재주문 OFF (`AUTO_STOP_US_REPLACE_ENABLED=false`): 재주문을 위한 취소를 보내지 않는다. 미체결 잔여가 있는 주문(`SUBMITTED`·`PARTIAL_FILLED`)은 취소하지 않고 그대로 추적한다. 주문이 잔여를 남기고 끝나 재주문이 필요해지면 보내지 않고 NEEDS_REVIEW로 넘긴다.
- 이월 재전송 OFF (`POST_CLOSE_EXPIRY` 미검증): 장 종료 후 소멸한 LIVE 잔여를 다음 정규장에 다시 보내지 않고 NEEDS_REVIEW로 넘긴다.
- 부분체결 자체로는 NEEDS_REVIEW가 생기지 않는다. 운영 정책 때문에 생기는 NEEDS_REVIEW는 잔여 처리에 정책상 꺼진 자동 동작(재주문·이월)이 필요해질 때다. 외부 취소·무효·해석 불가 상태로 생기는 NEEDS_REVIEW는 위 상태 처리 로직에서 온다.

### 2026-12-18 최초 매도 대체 검증 승인

- **직접 검증** — `UST20001_SELL`은 account1 실계좌의 지정가 매도 요청·접수·체결·잔고 감소를 대조한 근거를 뜻한다. **미검증, 플래그 미적용**이다.
- **대체 검증** — 운영자가 account2 VTV 매도 1주(2026-10-15, 지정가 $222.35, 주문번호 끝 975)의 실계좌 체결을 확인했다. ETF 저널 FILLED와 일치하며 S01과 미국 매도 함수가 같다. account1 매수 이력과 기존 매도 상태 대조, 격리 시험을 함께 근거로 인정한다. account1 매도 권한 및 실제 접수·체결은 직접 확인하지 못했다.
- **적용 범위** — 미국 account1 기존 SHADOW CINF 5주 $157.61, EVRG 48주 $76.47의 최초 손절 지정가 매도에 한정한다. 자동취소·재주문·이월 재전송 OFF, 연속 오류 5회 및 시세 120초 유지. 대체 검증으로 기존 직접 검증 플래그를 설정하지 않는다.
- **운영 미적용** — G7 결과 확인·계약 기록, 설정 변경, LIVE 활성화는 별도 절차다. 대체 검증은 검증 완료 목록과 분리한다. health의 `sell_alternative`는 범위 설정 여부, `direct_sell_verified`는 직접 검증 플래그 여부다. 실제 전송에는 다른 모든 안전 조건도 필요하다.
- **원본 제한** — 원본 ID·생성 시각·스캔 ID·티커의 SHA-256과 계좌·시장·거래소·수량·손절가를 확인한다. LIVE 직접 등록은 금지한다. 승격 시 원본 종료와 새 LIVE 생성은 한 트랜잭션이다. 같은 티커를 새로 등록해도 승계하지 않는다.
- **최초 1회** (2단계 승인이 없을 때) — 전송 선점 트랜잭션에서 원본과 같은 출처의 주문 이력을 재조회한다. 최초 시도 기록이 하나라도 있으면 거부·불명·부분체결·전량체결을 포함해 추가 전송을 거부한다. 매도가능수량이 적어 최초 주문 수량이 작아도 추가 주문은 없다. 한 번도 전송하지 않은 이벤트의 다음 장 손절 재확인과 감시 복귀는 기존 동작을 유지한다.
- **충돌 시 보류** — 직접 검증 플래그, 2단계 승인 없는 재주문 ON, `POST_CLOSE_EXPIRY` 기재, 오류 임계값 5회 이외, 120초 초과 신선도 설정은 대체 승인과 양립하지 않는다. 대체 승인 설정을 제거해도 대체 경로로 전환된 포지션은 일반 매도·취소로 넘어가지 않는다. 미확정 주문 대조는 유지한다.
- **최초 자연 손절** — 접수와 체결을 구분한다. 저널 요청·접수, 키움 주문내역, 전후 잔고의 귀속이 확정된 뒤에만 실제 관측 범위를 기록한다. 다른 거래가 섞이거나 체결 근거가 불완전하면 미확인으로 남긴다. 자동으로 검증 상태를 변경하지 않는다.

### 2026-12-24 LIVE 2단계: 미체결 취소와 잔여 재주문 (기본 비활성, 운영 미적용)

승인된 CINF 5주·EVRG 48주에만 기존 5분 미체결 취소·재주문 흐름(`_maybe_replace` → `_reconcile_one` → `_send`)을 연다. 새 주문 경로는 없다. 잘못된 매도·중복 매도·초과 매도 방지를 우선하고, 매도 실패와 미체결은 알림을 전제로 받아들인다.

**켜는 조건** — `AUTO_STOP_US_SELL_ALTERNATIVE=CINF_EVRG_20261218`, `AUTO_STOP_US_REPLACE_ALTERNATIVE=CINF_EVRG_REPLACE_20261224`, `AUTO_STOP_US_REPLACE_ENABLED=true`가 모두 필요하다. `AUTO_STOP_US_REPLACE_AFTER_SEC`는 300 이상, 한도는 세션 3회·이벤트 6회 이내여야 한다. 두 값 중 `REPLACE_ENABLED`만 켜면 최초 매도까지 차단되므로 같은 재시작에서 함께 적용한다. 끌 때도 함께 끈다. `UST20001_SELL`·`UST20003_PARTIAL_CANCEL`은 직접 검증이 아니므로 기재하지 않는다.

**취소 계약의 근거와 한계**

| 항목 | 근거 | 상태 |
|---|---|---|
| 취소 요청 | 공식 명세 `ust20003`: `orig_ord_no`·`stex_tp`·`stk_cd`. 취소 수량 필드 없음. 코드와 일치 | 확인 |
| 취소 접수 | 응답 `ord_no`는 원주문과 다른 취소 주문번호. 모의계좌 2026-09-15 SPY·QQQ에서 별도 번호 발급 확인 | 모의 확인 |
| 전량 미체결 취소의 원주문 행 | 모의: `무효주문`, `cncl_qty=ord_qty`, `ord_remnq=0`, 미체결 목록에서 소멸 | 모의 확인 |
| 부분체결 뒤 취소의 원주문 행 | 명세는 수량 필드만 정의한다. 실제 행을 본 적이 없다 | **미확인** |
| 실계좌 취소 | 저장소 기록은 정정·체결뿐이다 | **미확인** |
| 취소 직후 `sell_alowq` 복구 시점 | 명세에 없음 | **미확인** |

미확인 항목은 추정으로 메우지 않는다. 예상과 다른 응답이면 재주문하지 않고 알림을 보낸다.

**재주문 전 조건** (하나라도 어긋나면 보내지 않는다)
1. 취소 확정: 원주문 한 행이 `체결 + 취소 = 주문`, 잔여 0, 정정 0을 모두 보인다. 체결 반영이 늦은 행(예: 주문 5, 체결 0, 취소 3, 잔여 0)은 확정으로 보지 않고 계속 대조한다. 취소 처리 중에 온 `무효주문`도 이 조건을 채우기 전에는 종결하지 않는다. 취소 요청 후 300초가 지나도 확정되지 않으면 긴급 중지·전체 보류·장 종료와 무관하게 URGENT 알림(`cancel_stuck`)을 보낸다.
2. 취소 접수번호가 저널에 있다. 취소 응답을 받지 못한 주문은 `CANCEL_UNKNOWN`으로 두고 URGENT 알림을 보낸다. 나중에 취소가 확인돼도 재주문하지 않고 그때 NEEDS_REVIEW로 넘긴다. 화면의 수동 해제도 같은 취소 증거가 없거나 원주문이 아직 미체결이면 거부된다. 증거가 끝내 오지 않으면 잠금이 남으며, 시간이 지났다는 이유로 풀지 않는다. 외부 취소(키움 앱에서 직접 취소 등)는 `체결 + 취소`가 주문 수량과 다르면 종결하지 않고 즉시 NEEDS_REVIEW와 URGENT 알림을 낸 뒤 늦은 체결을 계속 대조한다. 이 처리는 2단계 설정과 무관하게 대체 승인 포지션에 적용한다. 수량이 맞으면 장중에는 NEEDS_REVIEW, 장 종료 후 확인되면 소멸로 보고 다음 거래일에 NEEDS_REVIEW로 넘긴다. 어느 쪽도 재주문하지 않는다.
3. 실잔고: 현재 보유 = 최초 매도 전 보유 − 확인된 누적 체결이고, 매도가능수량이 관리 잔여 이상이다. 매도가능수량이 모자라거나 보유가 예상보다 많으면 보내지 않고 기다린다(재주문 대기 URGENT). 보유가 관리 잔여보다 적으면 NEEDS_REVIEW로 멈춘다. 취소를 보내기 전에도 같은 대조를 한다.
4. 주문 이력: 선점 트랜잭션 안에서 승인 원본의 모든 주문이 당일 한 이벤트의 최초 매도 → 재주문 순서이고, 모두 종결 확정이며, 주문별 체결 합이 관리 체결과 같다. 재주문 수량은 관리 잔여와 같아야 한다. 따라서 누적 매도는 5주·48주를 넘지 않는다.
5. 긴급 중지, Scanner 미확정 매수, 외부 주문, 시세 신선도, 마감 5분 전 cutoff 등 기존 조건은 그대로 확인한다.

**관리 해제** — 미확정 주문 확인, 포지션 해제, 이벤트 종료를 한 트랜잭션으로 처리한다. 재주문이 먼저 선점됐으면 해제가 거부된다. 해제가 성공했으면 그 뒤 자동 매도는 나가지 않는다.

**유지되는 제한** — 이월 재전송 OFF(`POST_CLOSE_EXPIRY` 미기재, 지난 거래일 이력은 재주문 근거로 쓰지 않음). 주문을 한 번도 보내지 않은 이벤트는 재전송이 아니므로, 2026-12-18 승인대로 다음 정규장에 손절가를 다시 확인한 뒤 최초 매도를 할 수 있다. 주문·취소 결과 불명은 자동 재전송하지 않는다. 재주문은 청산이 확정된 이벤트를 이어가는 동작이라, 주가가 손절가 위로 회복해도 잔여를 최신 시세로 매도한다(기존 정책).

**`무효주문` 해석** — 대체 승인 포지션에서 우리가 취소를 보낸 주문에 한해 `무효주문`이면서 `체결 + 취소 = 주문`(취소 > 0), 잔여 0, 정정 0인 행을 취소 확정으로 읽는다. 그 밖의 주문은 기존 공용 정규화를 그대로 따른다(취소 수량 = 주문 수량이면 `CANCELLED`, 아니면 `REJECTED` → NEEDS_REVIEW). 체결과 취소 수량이 모두 0인 `무효주문`만 실제 거부와 구분할 수 없어 바로 종결한다. 그 뒤의 늦은 체결은 자동 추적하지 않으며 저널에 남지 않는다. 자동 매도는 다시 나가지 않고, 사람이 `docs/s01_live_prep_runbook.md` "무효주문 종결 뒤 늦은 체결 수동 대응"을 따른다. `취소완료`는 취소 수량이 0으로 와도 합이 맞을 때까지 종결하지 않는다. account2가 함께 쓰는 공용 정규화는 바꾸지 않았다.

**알림과 health** — 최초 매도 대조 보고(`[S01 최초 매도 대조]`)는 최초 주문이 취소되면 '전량 청산 미확정'으로 REVIEW를 한 번 보낸다. 재주문 체결은 기존 접수·체결 알림으로 온다. `[자동손절 확인 필요]` 알림은 주문번호가 있는 미확정 주문이 남아 있을 때만 "체결 추적은 계속합니다"라고 적는다. 종결됐거나 번호가 없으면 "자동으로 추적 중인 주문은 없습니다"라고 적고 앱 확인을 요구한다. health는 `replace_alternative`(승인 값), `alternative_replace_block_reason`(null이면 조건 충족), `direct_cancel_verified`(직접 검증 여부)를 보여 준다.

### 1주 실매도 검증 절차 (별도 사용자 승인 후, 사용자가 직접 수행)

아래 절차와 일회성 검증 스크립트는 대체 승인을 적용하지 않는 경우에만 사용한다.

1. 조회 전용 3개 계약이 검증돼 있고 kill switch가 꺼져 있는지 확인한다. `AUTO_STOP_US_REPLACE_ENABLED=false` 유지.
2. 검증 대상은 **포지션 1개, 주문당 1주**로 제한한다 (코드: `UST20001_SELL` 미검증이면 LIVE 포지션이 하나라도 있을 때 새 LIVE 등록·전환을 거부). 잃어도 되는 1주 보유 종목을 고른다. account1에 같은 종목의 수동·Scanner 미체결 주문이 없어야 한다.
3. `AUTO_STOP_US_MODE=LIVE`, `KIWOOM_TRADING_ENABLED=true`, `ACCOUNT1_ORDER_ENABLED=true`로 재시작한다. (`UST20001_SELL` 미검증이라 수량은 자동으로 1주 상한)
4. 그 종목을 관리 수량 1로 등록하되 손절가가 현재가 바로 아래인 실제 Scanner 신호를 쓴다. 손절가를 임의로 만들지 않는다. 적당한 신호가 없으면 자연 발생을 기다린다.
5. 트리거 후 확인: 원주문 SUBMITTED, 주문번호, 지정가 = 현재가 × 0.995 내림, 키움 앱 주문내역 일치, 체결 후 FILLED·SOLD, 잔고 0.
6. 문제가 있으면 즉시 `전체 긴급 중지`, 키움 앱에서 주문 취소.
7. 결과를 이 문서에 기록하고 `UST20001_SELL`을 추가한다. 부분체결 취소(`UST20003_PARTIAL_CANCEL`)와 마감 후 처리(`POST_CLOSE_EXPIRY`)는 같은 방식으로 별도 승인 후 확인한다.

### 1주 실매도 검증 스크립트 (2026-12-06 사용자 결정, 방식 b)

위의 자연 트리거 방식 대신 쓰는 **일회성 1주 매도 스크립트**다: `scripts/auto_stop_ust20001_verify.py` (로직 `trading/auto_stop/sell_verify.py`). 실제 실행과 검증 플래그 추가는 **각각 별도 사용자 승인** 후에만 한다. 검증만을 위해 아무 종목이나 팔지 않는다. 대상 종목은 사용자가 정한다.

- **같은 전송 경로**: `runner.live_reader(allow_orders=True)` → `LiveStopSellBroker.sell` → `KiwoomOrderClient.sell_us_limit` (`ust20001`, `trde_tp=00` 지정가). 지정가는 엔진과 같이 계산한다: `reference_price` 결과에 `AUTO_STOP_US_SLIP_BPS`를 적용하고 센트 단위로 내린다.
- **고정 조건**: account1 실계좌, 미국 지정가 매도, 수량 1주. 취소·정정·재주문 API는 부르지 않는다.
- **대상 제외**:
  - CINF·EVRG (코드에 고정).
  - 자동 손절 포지션이 ACTIVE·EXITING·NEEDS_REVIEW인 종목. SHADOW 포지션도 잔고 대조가 깨지므로 제외한다.
  - 자동 손절 미확정 주문·열린 청산 이벤트가 있는 종목.
  - Scanner 미확정·미체결 매수가 있는 종목. Scanner 저널을 읽지 못해도 거부한다.
- **전송 허용 시각 — 주문 귀속 (2026-12-08 Codex 재리뷰 d1908a4 P1)**: ust21150 `ord_dt`가 미국 거래일인지 KST 날짜인지 실데이터로 검증되지 않았다 (어댑터의 `day_orders`는 KST 날짜, `order_history`는 미국 거래일로 가정해 같은 API를 부른다). 두 날짜가 다르면 '미국 거래일 D의 ord_time T' 행이 현재 주문인지(미국 거래일 계약), 정확히 하루 전 같은 시각 주문인지(KST 계약) 주문번호·시각·종목·방향·가격·수량이 모두 같아도 구분할 수 없다. 그래서 **KST 날짜 = 미국 거래일인 구간(정규장 시작 ~ KST 자정 2분 전, 주문내역 시각 허용 범위 +120초 포함)에만 보낸다** (`attribution_window_problem`). EST는 09:30~09:58 ET, EDT는 09:30~10:58 ET. 사전 점검과 실행 선점(최종 확인 시각)에서 모두 확인한다. 이 구간에 보낸 주문은 어느 계약이든 같은 (날짜, 시각)으로 보여 귀속이 확정된다. 날짜 계약이 검증되면 이 제한을 다시 검토한다.
- **사전 점검** (`preflight`, `execute`에서 다시 실행. 최종 판단은 아래 실행 선점에서 다시 한다):
  - 정규장이고 cutoff 이전, 위 전송 허용 시각.
  - 잔고 조회가 `complete=True`이고 행이 하나이며, 보유수량 ≥ 1, 매도가능수량 ≥ 1, 매도가능수량 ≤ 보유수량.
  - 주문내역 조건(아래 "사전 점검 주문내역 조건").
  - 거래소 확정 시세와 재조회 시세가 모두 `validate_detail`을 통과하고 서로 일치함.
  - 기준가 ≥ $1, 주문 금액 상한 이하.
- **일회성 정책 (2026-12-08 Codex 재리뷰 89c7744, 재시도·자동 복구 제거)**: 최초 LIVE 적용을 위한 일회성 도구라 반복 사용·재실행 편의 기능을 두지 않는다.
  - 실거래 전송 권한은 **전체 수명에 한 번** 선점한다. 선점 뒤에는 결과(체결·거부·취소·응답 불명·미전송·검증 실패)와 무관하게, 새 승인 문자열이 있어도 다시 보내지 않는다.
  - 제거한 기능: 자동 재시도·재실행, 거부·취소·미전송 시 잠금 자동 해제, 이전 주문 취소를 근거로 새 승인을 받아 다시 매도하는 경로(최대 3회 시도, 이전 시도 종결 재확인), 그 경로를 위한 `CANCELLED`·`FILLED` 상태와 사전 점검 시도 이력 대조, 이미 `FILLED`인 시도의 부분 조회 재잠금·체결 근거 서명 대조, 페이지 단위 부분 결과 전달(`sink`).
  - 검증 실패로 추가 실매도가 필요하면 운영자가 증권사 주문내역·잔고를 직접 확인한 뒤 별도 승인 절차로 처리한다. 이 스크립트에는 재검증용 실거래 경로나 잠금 강제 해제 명령이 없다. 직접 SQL로 상태를 바꾸지 않는다.
- **자동화 범위 (2026-12-09 통합 1f0efa7 재리뷰 후 추가 단순화)**:
  - 자동화: 사전 안전성 검사, 명시 승인 확인, 영속 선점, 정확히 1주 지정가 매도 1회 전송, 주문 응답·주문번호 기록, 주문내역·잔고 조회, 원본 증거·불일치 기록.
  - 자동화하지 않음: 재시도, 재실행, 실패 후 새 승인으로 재전송, 미확정 주문 자동 복구, **검증 결과에 따른 종목 잠금 해제**, 검증 플래그 변경, 취소·재주문.
  - `reconcile`은 증거가 모두 일치해도 최종 검증을 확정하지 않고 잠금을 풀지 않는다(`MATCHED` = 증거 일치). 운영자가 키움 주문내역·잔고와 증거를 확인한 뒤 별도 승인 절차로 최종 검증 확정·종목 잠금 해제·검증 플래그 변경을 처리한다. 잠금을 해제해도 전송 선점 파일(재실행 금지)은 남는다.
  - 제거한 기능: `VERIFIED` 상태와 그 전이에서의 잠금 해제.
- **전송 선점 기록 두 곳 (재실행 방지)**:
  - 운영 저널의 시도 기록 `verify:attempt:1`.
  - **저널과 무관한 고정 위치 파일** `~/.mystockapp/ust20001_verify_send_claimed.json` (스크립트 상수, 인자·환경변수로 바꿀 수 없음). 실행 선점 트랜잭션 안에서 `O_EXCL`로 만들고(0600, fsync) 이미 있으면 거부한다. 쓰기 도중 실패해도 지우지 않는다(fail closed). `init`·`preflight`·`execute`는 이 파일이 있으면 거부한다.
  - 그래서 저널 삭제·초기화(verify 키 삭제)·경로 변경·손상·프로세스 재시작으로 다시 보낼 수 없다. 운영자가 종목 잠금을 해제한 뒤에도 이 기록은 남는다.
- **저장 위치**: 검증 기록은 **운영 저널**(`SCANNER_ORDER_JOURNAL_PATH`, 환경변수로만 지정)의 `auto_stop_runtime` 키에 둔다. DDL은 없고 저널 전용 Migration도 그대로다. 운영 저널 파일은 새로 만들지 않는다(`mode=rw`).

  | 키 | 의미 |
  |---|---|
  | `verify:journal_identity` | `init`이 한 번만 만드는 저널 식별자 `{id, path, created_at}` |
  | `verify:issued:<번호>` | `preflight`가 발급한 일회용 승인. 실행 선점 때 소진(JSON null) |
  | `verify:approval:<승인 문자열>` | 사용된 승인 |
  | `verify:attempt:1` | 유일한 시도 기록 |
  | `verify:lock:account1` | 종목 영속 선점 `{attempt, ticker, state}` (`trading/auto_stop/verify_lock.py`) |

- **증거 디렉터리**: `<운영 저널 파일명>.ust20001_verify/` (권한 700). `init`이 `identity.json`(저널 식별자 사본)을 쓴다. 시도 증거 `auto_stop_ust20001_verify_attempt1.json`(권한 600, 저널 식별자 포함, 토큰·계좌번호 없음).
- **저널 식별·이력 확인 (fail closed)**: `preflight`·`execute`·`reconcile`은 다음이 모두 맞아야 진행한다.
  - 운영 저널이 있고 설정 경로와 같으며, 저널 전용 스키마가 준비돼 있고, `PRAGMA quick_check`가 `ok`.
  - 식별자가 있고, 식별자의 경로가 현재 저널 경로와 같다(복사·이동된 저널 거부).
  - 증거 디렉터리 `identity.json`이 식별자와 같다(저널 삭제 후 재생성, 증거 디렉터리 삭제 거부).
  - 모든 증거 파일의 저널 식별자가 같고, 증거 파일의 시도가 저널에 있다.
  - 시도·잠금 기록을 해석할 수 있다.
- **`init` (실행과 분리된 최초 1회 단계)**: 전송 선점 파일이 있거나, 식별자가 이미 있거나, 식별자 없이 `verify:*` 기록이 있거나, 증거 디렉터리에 파일이 있으면 거부한다. 주문·조회를 하지 않는다.
- **승인**: `preflight`가 발급한 `SELL:<종목>:1@<가격>:account1:J<저널 식별자 앞 8자>:N<일회용 번호 8자>`이 정확히 일치해야 한다.
  - 발급 후 3600초 이내, 같은 정규장 세션, 미소진·미사용이어야 한다.
  - 승인 가격은 전송 직전 기준가 이하, 전송 직전 계산 지정가와 차이 1% 이내, **승인 가격 × 1주(실제 전송 가격·수량)가 주문 금액 상한 이하**여야 한다.
- **실행 선점**: 운영 저널 `BEGIN IMMEDIATE` 한 트랜잭션에서 다음을 모두 다시 확인한다. 통과하면 전송 선점 파일을 만들고 시도(`SENDING`)·사용 승인·잠금을 함께 커밋한다. 그 뒤 아래 "브로커 호출 직전 최종 확인"을 통과해야만 한 번 전송한다.
  - **최종 확인 시각 (2026-12-07 Codex 재리뷰 P1)**: 쓰기 잠금 대기와 전송 선점 파일·저널 식별·이력·증거 파일 검사(`gate_db`)를 **모두 끝낸 뒤** 현재 시각을 다시 읽는다. 아래 시각 의존 조건은 모두 이 시각으로 판단하고, 긴급 중지·주문 스위치도 이 시각 이후 다시 읽는다. 그 뒤에는 기록과 커밋만 한다.
  - 전송 선점 파일 없음, 시도 기록 없음, 검증 잠금 없음 (일회성).
  - 저널 식별·이력, 영속 긴급 중지(kill switch), 주문 스위치 `KIWOOM_WEB_ENABLED`·`KIWOOM_TRADING_ENABLED`·`ACCOUNT1_ORDER_ENABLED`.
  - 승인 발급·미사용·만료·세션.
  - 같은 종목 자동손절 포지션(ACTIVE·EXITING·NEEDS_REVIEW, 모든 모드), 미확정 주문(모든 모드), 열린 청산 이벤트, `buy_guard` LIVE 판정이 없음. Scanner 미확정 매수 없음(저널을 읽지 못해도 거부).
  - 정규장 cutoff 이전, 전송 허용 시각, 사전 점검과 같은 세션.
  - **관측 신선도**: 사전 점검은 잔고(`holdings`)·당일 주문(`day_orders`)·주문내역(`order_history:<날짜>`) 조회마다 **요청 시작 시각**을 `observed_at`에 기록한다. 최종 확인 시각 − 가장 오래된 관측 시각 ≤ 30초여야 한다. 관측 기록이 없으면 거부.
  - 시세 `validate_detail` 재통과(시세 나이 한도), 전송 가격·금액 상한, 보유·매도가능 1주 이상.
  - 시각 의존 조건(cutoff·전송 허용 시각·세션·승인 만료·관측 신선도·시세·가격·보유)은 순수 계산 함수 `_send_problem(t, …)` 하나로 판단한다.
- **브로커 호출 직전 최종 확인 (2026-12-09 통합 1f0efa7 재리뷰 P1)**: 선점 파일 기록(fsync)·저널 커밋이 지연되는 동안 전송 허용 시각이 지나도 매도가 나가던 문제(KST 23:45 검사 통과 → 00:05 전송)를 막는다. 커밋 뒤 `_final_check`가 영속 긴급 중지(저널 읽기)·주문 스위치를 확인하고, **마지막으로 현재 시각을 읽어** `_send_problem`을 다시 계산한다. 통과하면 다른 파일·DB·외부 작업 없이 바로 `broker.sell`을 부른다.
  - 실패하면 브로커 호출 0회, `SENDING` → `NOT_SENT`, 사유를 `details.final_check`에 기록한다. 선점 파일·시도 기록·잠금은 그대로라 새 승인으로도 다시 실행할 수 없다.
  - 전송 결과 전이에서 `sent_at` = 최종 확인 시각(대조의 주문 시각 귀속 기준), `claimed_at` = 선점 시각.
- **계좌·종목 단위 영속 선점 (Scanner 매수·일반 자동손절·검증 공통)**: 세 경로가 같은 운영 저널 파일의 `BEGIN IMMEDIATE`로 직렬화되어, 먼저 커밋한 쪽을 나중 쪽이 본다. 프로세스가 달라도 같다.
  - 검증 → 자동손절: `Engine.scanner_block_db`가 같은 종목 잠금이면 `verify_in_flight`로 차단하고 URGENT 알림을 낸다. 잠금 기록을 해석할 수 없으면 모든 종목에 대해 `verify_lock_unreadable`로 차단한다.
  - 검증 → Scanner 매수: `buy_guard.auto_stop_buy_block_db`가 같은 종목 잠금이면 `ust20001_verify_in_flight`로 차단한다. 해석 불가는 `auto_stop_journal_unreadable`(fail closed).
  - 자동손절·Scanner → 검증: 실행 선점이 같은 종목 포지션·미확정 주문·이벤트·Scanner 미확정을 보고 거부한다.
  - 차단된 경로는 브로커 호출 0회다.
  - **검증 스크립트는 잠금을 풀지 않는다.** `SENDING`·`SUBMITTED`·`UNKNOWN`·`REJECTED`·`NOT_SENT`·`REVIEW`·`MATCHED` 모두 잠금을 유지한다. 시간 경과·프로세스 종료·재시작으로 풀리지 않는다. 해제는 운영자의 별도 승인 절차다.
- **상태 (단순화 후)**:

  | 단계 | 전이 | 종목 잠금 |
  |---|---|---|
  | 실행 선점 | (없음) → `SENDING` | 유지 |
  | 최종 확인 | `SENDING` → `NOT_SENT`(브로커 호출 직전 최종 확인 거부, 전송 0회) | 유지 |
  | 전송 결과 | `SENDING` → `SUBMITTED`(주문번호 있음) · `UNKNOWN`(OrderUnknown·예외·주문번호 없음) · `REJECTED`(명시적 거부) · `NOT_SENT`(전송 전 입력 검증 실패) | 모두 유지 |
  | 대조 | `SUBMITTED` → `MATCHED`(증거 일치) · `REVIEW` · (대기: 그대로) | 모두 유지 |
  | 확정 | `UNKNOWN`·`REJECTED`·`NOT_SENT`·`REVIEW`·`MATCHED`는 다시 판정·전이하지 않음 | — |
  | 운영자 | 최종 검증 확정·잠금 해제·검증 플래그 추가 (별도 승인 절차, 스크립트 밖) | 운영자 결정 |

  1f0efa7 기준: `SUBMITTED` → `VERIFIED`에서 잠금 자동 해제. 그 이전(89c7744 이전): `FILLED`에서 잠금 해제, 새 승인으로 최대 3회 재시도.
- **결과 불명**: `OrderUnknown`, 예외, 주문번호 누락은 `UNKNOWN`으로 두고 잠금을 유지한다. 재전송하지 않는다. `reconcile`은 사전 점검 이후 새로 생긴 같은 종목 매도 후보만 기록하고 자동으로 채택하지 않는다.
- **사전 점검 주문내역 조건**: 당일·전일 주문내역과 주문내역(`order_history`, ust21150)에서 다음을 확인한다. 주문내역은 미국 거래일과, KST 날짜가 다르면 KST 날짜도 조회한다. 조회 실패(HTTP 오류·불완전 페이지·모순 응답·해석 불가 행)는 거부다.
  - 같은 종목의 모든 행(매수·매도 무관)이 `order_consistency.classify` 기준 **종결(closed)** 이어야 한다 (`trading/auto_stop/order_consistency.py`, 자동손절 외부 주문 판정과 같은 규칙).
  - 같은 종목 매도(또는 방향 불명) 이력이 없어야 한다. 주문번호를 해석할 수 없는 행이 있어도 거부한다.
  - 그 시점에 있던 주문은 `preexisting_orders`에 **(날짜, 정규화 주문번호, 서명)** 으로 기록한다. 서명 = 종목·방향·계좌·상태·(주문, 체결, 잔여) 수량. 같은 주문이 조회마다 다른 서명이면 거부한다.
- **주문번호 정규화 (2026-12-08 Codex 재리뷰 89c7744)**: 주문 클라이언트는 접수 번호를 받은 그대로(`1000`) 저널에 남기고, 주문내역 조회는 9자리(`000001000`)로 정규화한다. 비교는 항상 `order_consistency.canonical_order_number`(= `kiwoom_execution_evidence.order_number` 규칙)로 정규화한 값끼리 한다. 저장된 원본 번호는 고치지 않는다(증거 보존). 해석할 수 없는 번호는 귀속 불명(`REVIEW`·거부).
- **대조** (`reconcile`): 증권사에는 조회만 한다(주문·취소 없음). `SUBMITTED`만 판정하며 결과는 셋뿐이다.
  - **`REVIEW`** (잠금 유지, 사람 확인) — 다음 중 하나라도:
    - 주문내역·당일 주문·잔고 조회 실패. HTTP 오류, 불완전·누락 페이지, 응답 코드와 실제 행의 모순, 한 행이라도 정규화할 수 없는 응답을 모두 포함한다. **부분 결과로 판정하지 않으므로 행 순서와 무관하다.**
    - 날짜 경계 구간 전송 기록, 저널·주문내역 주문번호 해석 불가.
    - 귀속 불명: 사전 점검 때 이미 있던 키, 같은 키 행 여럿, 같은 번호의 다른 거래일 행, 미국 거래일 내역에 없는 번호가 다른 조회에만 보임.
    - 같은 키 관측의 식별(종목·방향·수량 1·승인 가격·account1·전송 −1~+120초, 정규화 시각 차이만 보정) 불일치, 또는 관측끼리 서명(상태·수량·가격 수치·계좌·접수 시각) 불일치.
    - 전량 체결이 아닌 종결·모순·불명(취소·거부·MODIFIED·UNKNOWN·상태 수량 모순).
    - 대조일이 전송과 다른 미국 거래일 (기간 경과로 잠금 해제·재실행 허용 없음).
    - 사전 점검 이후 같은 종목의 다른 주문.
    - **기존 주문 변화 (2026-12-09 통합 1f0efa7 재리뷰 P1)**: 사전 점검 때 있던 거래일·주문번호의 행이 기록한 서명과 다르거나 종결이 아님 (예: `CANCELLED` 매수가 `OPEN`·잔여 1로 보임, 방향·종목·계좌·수량 변화). 기존 주문이라는 이유로 검사를 건너뛰지 않는다. 첫 조회와 잔고 확인 뒤 재조회 모두 검사한다. 원인을 추정하거나 보정하지 않는다.
    - **기존 주문 누락 (2026-12-09 통합 11015cd 재리뷰 P2)**: 사전 점검 때 있던 주문 중 이번 대조에서 거래일 전체를 다시 조회한 날짜의 주문이, 그 날짜 내역에 같은 거래일·주문번호·서명으로 보이지 않음 (첫 조회·재조회 어느 한쪽만 누락돼도 해당). 거래일을 확인할 수 없는 기존 주문도 귀속 불명으로 같다. 반환된 행만 비교하지 않는다. 누락 원인·상태를 추정하거나 복구하지 않는다. 다시 조회하지 않은 날짜(예: 전일 KST `day_orders`에서만 본 주문)는 요구하지 않는다.
    - 잔고 조회 실패·불완전 (종목을 식별할 수 없는 행, 수량 해석 불가·음수 포함 — 아래 "잔고 조회 응답 검증"), 또는 잔고가 사전 보유 − 1도 사전 보유 그대로도 아님.
    - 잔고 확인 뒤 재조회 실패, 재조회에서 원주문 관측이 달라짐(사라짐·상태·가격·계좌·시각), 같은 종목 내역 변화, 대조 중 미국 거래일·조회 기간 변화.
  - **대기** (상태·잠금 그대로, 다시 대조) — 조회는 완전하고 충돌이 없지만 아직 진행 중일 때만: 주문내역에 아직 안 보임(`unmatched`, 빈 응답·반영 지연은 종결 증거가 아님), 미체결(`open`, 취소하지 않음), 체결은 보이지만 잔고가 사전 보유 그대로(`balance_pending`).
  - **`MATCHED`** (증거 일치. 최종 검증 확정이 아니다 — 종목 잠금 유지, 운영자 확인 대기) — 같은 미국 거래일에: 원주문 귀속·식별·관측 일치, 전량 체결, 사전 점검 이후 같은 종목 다른 주문 없음, 기존 주문 서명 불변·다시 조회한 거래일의 기존 주문 모두 관측, 잔고 = 사전 보유 − 1(완전한 조회), 잔고 확인 뒤 재조회에서 원주문 관측·같은 종목 내역·기존 주문이 그대로, 마지막 조회 시각 기준 거래일·조회 기간 불변. 판정 기준은 이전 `VERIFIED`와 같다(정확성 검증을 줄이지 않았다).
  - **조회 기간**: 전송 시각과 대조 시각 각각의 미국 거래일·KST 날짜 전체.
  - **상태 전이는 한 번, 조건부로**: 판정 끝에 `frm=SUBMITTED`로 한 번만 전이한다. 전이가 실패하면(다른 대조가 먼저 바꿈) 최신 저널 상태를 다시 읽고 verdict `concurrent_change`(의도한 판정은 `intended`)를 반환·기록한다. 저널이 `MATCHED`가 아니면 verdict `matched`를 반환하지 않는다. 반환값의 `attempt`, 운영 저널, 증거 파일은 같은 상태다.
- **긴급 중지와 상태 조회**: `status`는 전송 선점 여부(`send_claimed`)와 시도의 `broker_sent`를 표시한다(전송됨·전송 거부·미전송·전송 여부 불명). 긴급 중지 중에는 새 시도를 만들지 않고, 이미 전송된 시도의 `reconcile`(조회)만 계속한다.
- **스위치**: `KIWOOM_WEB_ENABLED`, `KIWOOM_TRADING_ENABLED`, `ACCOUNT1_ORDER_ENABLED`가 켜져 있어야 한다. 다른 주문 경로와 같은 기준이다. `AUTO_STOP_US_MODE`와 검증 플래그는 보지도 바꾸지도 않는다. 이 스위치들이 다른 주문 경로도 함께 연다는 점은 runbook `C-3` 표로 확인한다.
- **CLI**: `init` / `preflight` / `execute` / `reconcile` / `status`. 저널 경로·시도 번호 인자는 없다. 잠금 해제 명령도 없다. 다음 조건은 토큰 발급·브로커 생성 전에 거부한다: 제외 종목·형식, 전송 선점 파일, 저널 식별·이력, 긴급 중지, 잠금, 시도 기록, 자동손절·Scanner 경합, 승인 형식·발급·사용 여부, 주문 스위치.
- **완료 후**: `MATCHED`(또는 `REVIEW`) 증거와 키움 앱 주문내역·잔고를 운영자가 직접 확인한다. 최종 검증 확정, 종목 잠금 해제, `AUTO_STOP_US_VERIFIED_CONTRACTS`에 `UST20001_SELL` 추가는 각각 별도 승인 절차로 한다 (runbook F-5~F-7). 이 스크립트는 셋 다 하지 않는다.

### 주문 조회 응답 검증 (공용 `ExecutionEvidence.rows`, 2026-12-08 Codex 재리뷰 89c7744 P1)

자동손절(`day_orders`·`order_history`·주문 상태 대조), 검증 스크립트, Scanner 미국 매수 대조, account2 리밸런싱이 함께 쓰는 조회 함수다. 결과는 둘(정상 조회: 주문 있음·없음)이거나 예외다. 조회 실패·불완전 조회·모순 응답을 빈 정상 목록으로 바꾸지 않는다.

| 응답 | 결과 |
|---|---|
| HTTP 200, 코드 0, `result_list` 목록, 연속 없음 | 정상 조회 (행 있음·없음) |
| HTTP 200, 코드 20 + API별 무자료 문구, 첫 페이지, 연속 없음, `result_list` 없음 또는 `[]` | 정상 조회 · 주문 없음 |
| HTTP 오류(4xx·5xx·429 재시도 소진)·200 이외 상태 — 본문의 무자료 코드와 무관 | 조회 실패 (예외) |
| JSON 아님·객체 아님·성공 코드 없음·목록 아님 | 조회 실패 (예외) |
| 코드 20인데 `result_list`에 행이 있음 | 모순 응답 (예외) |
| 연속조회 중 무자료·`next-key` 누락·반복·잘못된 `cont-yn`·페이지 한도 초과·중간 페이지 오류 | 불완전 조회 (예외) |
| 한 행이라도 정규화 실패(통화·방향·수량·시각·주문번호) | 조회 실패 (예외, 행 순서 무관) |

예외를 받은 호출자는 모두 신규 주문을 하지 않는다 (코드 확인): 자동손절 엔진은 `day_orders` 실패를 `orders_unavailable`로 매도 보류하고 주문 상태 대조(`status`) 실패는 상태를 바꾸지 않는다. 검증 스크립트는 사전 점검 거부·대조 `REVIEW`. Scanner 매수 대조는 `ScannerBuyBlocked`(미확정 유지). account2는 `cash_check`·`lookup` 예외가 그대로 올라가 그 단계를 멈춘다.

### 잔고 조회 응답 검증 (`LiveStopSellBroker.holdings`, 2026-12-09 통합 1f0efa7 재리뷰 P1)

자동손절 엔진(잔고 동기화·회복 조회), 등록 서비스·API, 검증 스크립트가 함께 쓰는 자동손절 어댑터다. 결과는 완전한 잔고(종목별 행) 또는 예외(`BalanceUnavailable`)다.

어댑터는 공용 조회 클라이언트의 `complete`를 그대로 믿는다. 그래서 `complete=True`의 기준을 공용 클라이언트에서 엄격하게 정한다 (2026-12-09 통합 11015cd 재리뷰 P1, `get_overseas_account_balance`·`get_account_balance` 공통 — account2·account4·화면 조회도 같은 기준). 완전하다는 증거가 있을 때만 `True`다:

| 페이지 응답 | `complete` |
|---|---|
| 모든 페이지 HTTP 200 + 명시적 성공 코드(`return_code` 0) + 목록, 마지막 페이지 `cont-yn` 없음·빈 값·`N` | `True` (행이 없으면 완전한 빈 잔고) |
| 연속조회 `Y` + `next-key` → 다음 페이지도 위 조건 충족 후 종료 | `True` |
| HTTP 206 등 200 이외 상태(2xx 포함), 성공 코드 누락·`None`·bool | `False` |
| 알 수 없는 `cont-yn`(`?`, 소문자 `y`·`n` 등), `Y`인데 `next-key` 없음, 반복 `next-key`, 페이지 한도 소진 | `False` |
| 4xx·5xx·JSON 아님·실패 코드 | 예외 (기존과 같음) |

종료 값 집합(없음·빈 값·`N`)은 엄격 주문 조회(`ExecutionEvidence.rows`)와 같다. 실서버가 마지막 페이지에 어떤 `cont-yn`을 주는지는 실데이터로 확인하지 않았다. 다른 값이면 잔고 조회 실패로 매도를 보류한다 (fail closed). `complete=False`를 받은 호출자는 모두 정상 잔고로 쓰지 않는다 (코드 확인): 자동손절 어댑터는 `BalanceUnavailable`, account2 실브로커(`kiwoom_allocation_live_broker`)와 리밸런싱(`allocation_rebalance`)은 그 단계를 멈추고, 화면 조회(`web/kiwoom_holdings`)는 그 원장 평가금액을 쓰지 않는다.

| 응답 | 결과 |
|---|---|
| `complete=True`, 행 없음 | 정상 · 보유 없음 (행이 없는 종목 = 0주) |
| `complete=True`, 모든 행의 종목·수량 해석 가능, 종목 중복 없음 | 정상 |
| `complete=False` (페이지 누락·연속조회 미완·행 형식 오류·200 이외 상태·성공 코드 누락·알 수 없는 `cont-yn`) | 조회 실패 |
| 종목코드가 비었거나 공백·문자열 아님·공백 포함 행이 **하나라도** 있음 | 조회 실패 (그 행을 건너뛰지 않는다 — 건너뛰면 실제 보유 종목이 0주로 보인다) |
| 같은 종목 행 여러 개, 보유·매도가능 수량 해석 불가·소수·음수 | 조회 실패 |

예외를 받은 호출자는 신규 주문을 하지 않는다: 엔진 잔고 동기화는 `_api_error`로 보류(매도 판단 없음), 검증 사전 점검은 거부, 검증 대조는 `REVIEW`.

## 백테스트와 실거래 차이

- 백테스트 S01은 일봉 저가가 손절가 이하이면 손절가에 체결된다고 가정한다(갭이면 시가, slippage 10bp).
- 실거래는 다르게 동작한다.
  - 1분 현재가로 감시한다.
  - 현재가 −0.5% 지정가로 주문한다.
  - 미체결이면 재주문하고, 이월은 1회까지다.
- 그래서 실현가는 백테스트보다 불리할 수 있다. 50bp 민감도 결과(`backtest/exit_strategy` 보고서)를 참고한다.
- 분봉 기반 체결률 검증은 표본이 부족해 만들지 않았다. SHADOW 기록(트리거 시세, 가상 지정가)으로 관찰한다.

## 최초 실매도 사후 대조 (VM Scanner, 2026-12-18)

별도 배포 후 기존 LIVE tick이 주문 처리와 종료 판정을 마친 뒤 실행한다. 대상은 account1의
`alternative:20261218:shadow:` 전환 포지션 CINF·EVRG의 첫 ORIGINAL 주문이다. Mac이나 별도 타이머가 필요 없다.

- 주문 직전 저널의 보유·매도가능 수량 및 지정가를 체결 원장과 대조한다.
  [ust21150](https://openapi.kiwoom.com/m/guide/apiguide/32/ust21150)의 동일 주문 행에서
  `ord_uv`(지정가), `cntr_qty`(누적 체결 수량), `cntr_uv`(체결단가), `cntr_time`(체결시각)을 구분한다.
  여러 번 나뉘어 체결된 주문의 표시 단가를 가중 평균이나 개별 체결 목록으로 해석하지 않는다.
- 체결 반영 후의 정상 잔고 동기화 값이 있으면 재사용한다. 없으면 해당 tick의 기존 LIVE 브로커와 토큰으로
  ust21070을 최대 한 번 보충 조회한다(연속 페이지 포함, 두 종목 공유, HTTP 시간 예산 3초).
  토큰 발급·인증 복구·재시도는 이 조회에서 호출하지 않는다. 완전한 잔고만 사용한다.
  체결 반영 후 300초가 지난 과거 기록은 현재 잔고로 소급 확인하지 않는다.
- `MATCHED`는 해당 주문의 귀속·가격·전체 관리 수량 체결과 실제 보유 감소량이 일치한 경우다.
  `REVIEW`는 부분 체결, 불명·거절·취소, 증거 부족, 잔고 반영 지연, 불일치 등이다. 키움 앱에서 직접 대조한다.
  지연만으로 한 번 보낸 REVIEW를 같은 상태에서 자동 번복하지 않는다. 이후 전량 체결은 별도 보고한다.
- 기존 알림 저널이 주문별·상태별 보고를 한 번 적재한다. Slack 실패 시 기존 outbox에서 최대 5회 시도한다.
  전송 재시도는 저장된 문구만 사용한다. `MATCHED`도 account1 직접 검증 확정이나 주문 제한 해제 권한을 주지 않는다.
  배포 전 체결로 단가 증거가 남지 않은 경우에는 지정가로 대체하지 않는다.
