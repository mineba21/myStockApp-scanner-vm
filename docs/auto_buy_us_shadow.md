# account1 미국 자동매수 LIVE-Oriented SHADOW (RT1)

2026-11-29 작성. 설계: `docs/superpowers/specs/2026-11-28-kiwoom-live-oriented-shadow-design.md`. 사용자 승인 범위는 **개발**이다.
VM 배포, 저널 Migration 실행, SHADOW 활성화는 **하지 않았고** 각각 별도 승인이 필요하다. LIVE는 구현하지 않았다.

## 무엇을 하나

- 스캐너가 만든 신호(정규 스케줄 스캔, Strict 통과)로 B00 / B00N / B01 세 전략이 **가상 매수**를 낸다. 전략별 가상 자금(sleeve)은 서로 독립이다.
- 가상 주문은 D+1 정규장 개장 후 첫 유효 시세로 만들고, 이후 유효 시세가 지정가 이하가 되면 가상 체결한다 (체결 모델 `CUR_V1`, 체결가 = 지정가).
- 체결 시 Scanner 손절가를 포지션 `initial_stop`으로 고정하고, 유효 시세가 손절가 이하이면 가상 매도(청산)한다.
- 결과는 전용 SQLite 저널에만 쌓고, 일일 운영 보고와 마일스톤을 만든다. 목적은 실주문 없이 LIVE 전환 전에 체결 가능성·관측 공백·호출 부하를 재는 것이다.

### 하지 않는 것

- **기본 OFF.** `AUTO_BUY_US_RT_MODE`의 기본값은 `OFF`다. 허용 값은 `OFF`, `SHADOW`뿐이다.
- **LIVE 거부.** `LIVE`를 포함한 그 밖의 값은 OFF로 처리하고 경고를 낸다. LiveExecutor는 구성 자체를 거부한다.
- **주문 TR 미호출.** `ust20000`, `ust20001`, `ust20003` 등 주문·취소 TR을 부르지 않고 `trading.kiwoom_orders`를 import하지 않는다. 조회(`usa20101`, 거래소 확정, 일 1회 계좌 참고 스냅샷)만 한다.
- S01(`trading/auto_stop`), 스캐너, 기존 수동·스캐너 매수 경로를 수정하지 않는다. S01 세션·429 계수도 건드리지 않는다.
- 실계좌 보유·현금을 판단에 쓰지 않는다 (가상 자금 기준). 실계좌 값은 참고 스냅샷일 뿐이다.
- 부분 체결, 호가 기반 체결, WebSocket, 화면·API에서의 조작.
- **기간·건수 충족은 LIVE 승인이 아니다.** 판정(verdict)은 `NOT_RECOMMENDED`, B01은 `NEED_MORE_DATA`로 고정이며 자동으로 바뀌지 않는다 (아래 "운영 검증 일정").

## 구성

| 파일 | 역할 |
|---|---|
| `trading/auto_buy_us/settings.py` | 환경변수(모드·저널·킬스위치·추가 휴장일)와 상수. LIVE 값 거부, S01 저널과 같은 경로면 OFF |
| `trading/auto_buy_us/signals.py` | 운영 DB 읽기 전용. 정규 스캔 완료 확인 후 신호 스냅샷을 저널에 기록, 최초 통과 판정 |
| `trading/auto_buy_us/strategy.py` | B00/B01 적격·등급 순위 (순수 함수) |
| `trading/auto_buy_us/sizing.py` | 수량, Entry Heat, Current Heat, 섹터 (순수 함수) |
| `trading/auto_buy_us/decision.py` | 진입 계획, 개장 검사, 손절 판정, 청산 지정가 (순수 함수) |
| `trading/auto_buy_us/market.py` | 조회 전용 어댑터. 시세·거래소 확정·계좌 스냅샷. S01 브로커를 `allow_orders=False`로 재사용하되 전용 클라이언트·세션 |
| `trading/auto_buy_us/limiter.py` | SHADOW 호출 예산(`CallBudget`)과 `ThrottledSession` |
| `trading/auto_buy_us/fill_model.py` | `CUR_V1` 체결 근거, 관측 공백(`has_gap`) |
| `trading/auto_buy_us/executor.py` | `ShadowExecutor`(브로커 호출 없음). LIVE는 생성 거부 |
| `trading/auto_buy_us/ledger.py` | 원자적 원장 함수(체결·손절·청산·이월) |
| `trading/auto_buy_us/store.py` | 저널 SQLite 접근(DDL 없음, `mode=rw`), 트랜잭션, lease, 이벤트 |
| `trading/auto_buy_us/schema.py` | 런타임 스키마 검증(읽기 전용), Migration 진입점 |
| `trading/auto_buy_us/journal_migrations/` | 저널 전용 Alembic (`abu0001`, 버전 표 `abu_alembic_version`) |
| `scripts/auto_buy_us_journal_migrate.py` | 배포 작업: 백업·사전 점검·upgrade·사후 검증 |
| `trading/auto_buy_us/engine.py` | tick 오케스트레이션 (단일 작업자) |
| `trading/auto_buy_us/report.py` | 일 마감 성과, 지표, 마일스톤, 일일 운영 보고 |
| `trading/auto_buy_us/runner.py` | 스케줄러 진입점: 프로세스 잠금·스키마 확인·Engine 조립·알림 |
| `scheduler.py` | `auto_buy_us_rt_tick` 30초 `IntervalTrigger` 작업 1개 (`max_instances=1`, coalesce) |

- 테이블(`abu_` 접두사)은 저널에 **저널 전용 Migration으로만** 만든다. 런타임은 DDL을 실행하지 않는다. 운영 DB와 운영 Alembic(`alembic/`), S01 저널은 변경하지 않는다.
- 저널을 삭제·초기화하거나 과거 사본으로 덮어쓰지 않는다. 가상 자금 기준(`initial_cash`)이 사라지고 중복 방지가 깨진다.

## tick (30초, 뉴욕 시각 기준)

1. 모드 확인. `OFF`/`mode_block`이면 저널을 열지 않고 종료한다 (`mode_block`은 같은 내용을 하루 한 번 경고). 저널 경로 없음은 `NO_JOURNAL`, 스키마 미준비는 `SCHEMA_NOT_READY` (하루 한 번 경고).
2. lease 획득(`BEGIN IMMEDIATE`). 실패하면 `LEASE_BUSY`. 성공하면 단조 증가 fencing token을 받고, 이 tick의 **모든 쓰기 트랜잭션**이 시작 직후와 커밋 직전에 lease owner·token·만료를 확인한다(아래 "Lease fencing"). 킬스위치가 켜져 있으면 `KILLED`로 heartbeat를 남기고, 키움 호출 없이 DB 만료 처리만 한다 (기한이 지난 PLANNED → `BLOCKED(KILLED)`, WORKING BUY 마감 만료).
3. 직전 마감 세션이 있으면 미체결 BUY 만료를 하고, SELL 이월·일 마감 보고·마감 완료 기록을 **한 트랜잭션**으로 처리한다. 이월이 하나라도 실패하면 전부 되돌리고 마감 완료를 기록하지 않는다(`URGENT CLOSE_FAILED`, runtime `close_failed`). 그 상태로 정규장이면 시세 조회·체결을 하지 않고 `CLOSE_HOLD`로 끝낸다. 다음 tick에 처음부터 다시 한다.
4. 정규장이면 먼저 개장 30분 기한이 지난 PLANNED를 `NOT_STARTED`로 끝낸다(재시작·늦은 tick에도 기한 뒤 시작 없음). PLANNED→WORKING 전환 직전에도 `max(쓰기 시각, 시세 수신 시각)`으로 기한을 다시 본다(09:59:59에 보낸 조회가 10:00:01에 돌아오면 시작하지 않음). 이미 개시된 WORKING 매수의 체결 허용 기간(만료 시각까지)은 이와 별개다. 이전 거래일 SELL은 체결·재가격하지 않는다(`STALE_SELL_ORDER`). 그다음 시세 조회 대상(열린 주문 종목 ∪ 보유 종목(`NEEDS_REVIEW` 포함) ∪ 첫 시세 대기 종목, 중복 제거)을 우선순위 순으로 예산만큼 조회하고, 개장 검사 → 체결 판정 → 손절 판정을 한다. 종목마다 조회 전에 마감 시각을 다시 확인해 지났으면 멈춘다. 연속 오류 보류(`ERROR_HOLD`) 중이면 회복 조회 1건만 한다.
5. 정규장 밖(마감 후)에는 신호 수집, 진입 계획(BUY `PLANNED`), 신규 종목 거래소 확정, 계좌 참고 스냅샷, 가상 자금 초기화(`SLEEVE_INIT_PENDING`이면 재시도)를 한다.
6. lease를 다시 확인한다(잃었으면 `LEASE_LOST`로 아래 쓰기와 해제를 모두 건너뛴다). 오류 이벤트 기록, heartbeat, 알림 outbox 전송(`WARN`/`URGENT`/`DAILY_REPORT`), lease 해제(자기 token일 때만).

키움 호출은 모두 트랜잭션 밖에서 하고 결과를 받은 뒤 짧은 트랜잭션에 쓴다. lease는 호출 전후에 갱신하고 상실하면(`LEASE_LOST`) 이후 쓰기를 멈춘다.

### Lease fencing (Codex P1-1, 2026-11-30)

- `acquire_lease`는 runtime `lease_seq`를 1 올려 fencing token으로 준다. 해제해도 줄지 않는다. 같은 owner 문자열로 다시 얻어도 새 token이다.
- 엔진은 tick 동안 `Store.set_fence(owner, token)`을 건다.
  - 모든 `tx()`는 `BEGIN IMMEDIATE` 직후와 `COMMIT` 직전에 lease를 확인하고, 다르면 `ROLLBACK` 후 `LeaseLost`를 낸다.
  - 쓰기 잠금을 쥔 채 확인하므로 그 사이에 인수될 수 없다.
- `renew_lease`·`release_lease`도 token을 확인한다. 이전 작업자는 새 lease를 연장하거나 지우지 못한다.
- `read()`는 `query_only` 연결이다.
- lease 보호 밖의 쓰기는 두 가지뿐이다.
  - lease 자체(획득·갱신·해제).
  - 429 쿨다운 연장(`api_budget.cooldown_until`). 늘리기만 하는 안전 방향이다.
- Migration 스크립트는 앱을 멈춘 상태에서 쓰는 별도 관리 경로다.

### 알림 전송 (정확히 한 번이 아님)

- 알림은 쓰기 트랜잭션 밖에서 보낸다.
- 보내기 전에 fenced tx로 `notify_inflight[event_id]`를 기록하고, 보낸 뒤 같은 방식으로 `notified=1`로 표시하고 inflight를 지운다.
- 이벤트마다 보내기 전에 lease를 갱신한다. 잃으면 멈추고, 남은 이벤트는 다음 작업자가 보낸다.
- 이전 작업자가 inflight로 남긴 이벤트는 실제로 갔는지 모른다. 그래서 `[#id 중복 가능: 이전 전송 결과 미확인]`을 붙여 다시 보낸다.
- **외부 알림(Slack)은 최소 한 번 전송이며 중복될 수 있다.** 원장 안전성(fencing)과는 별개 문제다.

- **예외 (LIVE 선행 조건):** 지금은 `executor.submit`/`observe`를 종목별 쓰기 트랜잭션 **안에서** 부른다. `ShadowExecutor`는 브로커를 부르지 않으므로 SHADOW에서는 문제가 없지만, LIVE Executor를 만들기 전에 이 호출을 트랜잭션 밖으로 옮기고 `SENDING`/`UNKNOWN` 같은 중간 상태를 두어야 한다.

### 항목 단위 오류 격리

- 종목·주문 단위 원장 처리는 SAVEPOINT 안에서 하고, 실패하면 그 항목만 되돌린다.
- 되돌린 단계마다 `URGENT` `LEDGER_ERROR` 이벤트(`step`, 오류, 컨텍스트)를 남기고 **나머지 항목은 계속 처리한다.** 같은 tick에서 재시도하지 않는다.
- 알림 중복 억제 키는 `(step, 오류 종류 + 메시지 앞 200자)`다. 키마다 마지막 기록 시각을 `abu_runtime`의 `error_dedupe`에 두고 1시간(3600초) 안의 같은 키는 다시 기록하지 않는다. 1시간이 지난 키는 정리한다. 같은 step에서 서로 다른 오류가 반복돼도 각각 1시간에 한 번만 알린다.
- 예상 밖 tick 오류는 `URGENT` `TICK_ERROR`(같은 중복 억제)로 남기고 lease를 해제한다.
- account1 조회 스위치가 꺼져 있으면(`read_access_block_reason`) 원장 오류가 아니라 `WARN` `READ_BLOCKED`(같은 중복 억제)로 남긴다.

## 신호·주문 시점 정책

| 항목 | 정책 |
|---|---|
| 결정 스캔 | 거래일 D의 `ScanLog(market='US', triggered_by='scheduler', status='DONE')` 중 신호 마감(D 22:00 ET)까지 끝난 첫 스캔. 수동 스캔은 쓰지 않는다 |
| 신호 행 | 해당 스캔 구간에 저장된 US 행, `strict_filter_passed is True` |
| 수집 실패 | 수집 전에 다른 US 스캔이 시작됐으면 그날 `MISSED`. 마감까지 결정 스캔이 없으면 `NO_SIGNAL_SCAN`. 둘 다 D+1 신규 매수 없음. 수집 상태를 기록하는 트랜잭션에서 `WARN` 이벤트(`SIGNAL_DAY_MISSED` / `NO_SIGNAL_SCAN`)를 하루 한 번 남긴다 |
| 신호 유효기간 | D+1 정규장 1회 |
| 판단가·지정가 | 판단가 = 스캔 `price`(D 종가). 지정가 = 판단가 × 1.01, 센트 내림 |
| 수량 | D 저녁 계획 시점에 전략 가상 자금과 판단가로 계산. 주문 시작 직전에 `슬리브 현금 − 같은 전략의 다른 WORKING BUY 예약분(qty×unit_cost(지정가))`이 이 주문의 `qty×unit_cost(지정가)`보다 적으면 `BLOCKED(INSUFFICIENT_CASH)` |
| 주문 생성 | D+1 개장 후 **첫 유효 시세**(시각 ≥ 개장, 120초 이내) 수신 시. 개장 검사: `price ≤ stop`이면 `SKIPPED_OPEN`(`OPEN_BELOW_STOP`), `(price−stop)/price < 3%`이면 `SKIPPED_OPEN`(`OPEN_R_TOO_SMALL`) |
| 개장 검사 시세 부재 | 개장 후 30분 안에 유효 시세가 없으면 `NOT_STARTED`(관측 불명). 이 만료는 시세 조회보다 먼저 돌므로 재시작·늦은 tick이어도 기한 뒤에는 시작하지 않는다 |
| 체결 근거 | 시세 `as_of`가 주문 생성 시각의 분보다 엄격히 이후이고 수신 시각도 이후인 것만. 주문 생성에 쓴 시세는 체결 근거가 아니다 |
| 마감 이후 시세 | `as_of` 또는 수신 시각이 그날 정규장 마감 이후이면 `invalid_reason=AFTER_CLOSE`로 기록만 하고 체결·손절·마지막 가격에 쓰지 않는다 (연속 오류로 세지 않음) |
| 만료 | D+1 정규장 마감(조기폐장 반영). 관측 공백 여부로 `EXPIRED` / `EXPIRED_UNOBSERVED` 구분 |
| 손절가 | 체결 시 Scanner `stop_loss`를 `initial_stop`으로 고정, 이후 바꾸지 않는다 |
| 전략 간 중복 | 같은 종목을 여러 전략이 각자 가상 보유할 수 있다. 같은 전략 안에서는 보유 중 종목 재진입 없음 (`HELD`) |
| 섹터 | 상한 35%. 섹터를 알 수 없으면 매수 계획 차단 (`SECTOR_UNKNOWN`) |
| Current Heat | 보고일에 유효 시세가 없는 포지션이 있으면 값을 내지 않고 `UNPRICED`. 표시·경고 전용이며 매수를 막지 않는다 |
| 최초 통과 판정 | 이전 세션에 Strict 통과 기록이 있으면 `ALREADY_PASSED`. 알 수 없으면 `FIRST_PASS_UNKNOWN` (아래 규칙) |

### 컨트롤러 판정으로 계획과 달라진 동작

| 항목 | 동작 |
|---|---|
| 컷오프 뒤 손절 | 마감 5분 전 컷오프 **이후**에 손절 조건이 충족되면 가상 매도를 내지 않고 포지션을 `EXITING`으로 두며(`STOP_AFTER_CUTOFF` 이벤트), **다음 세션 첫 유효 시세에서 `CARRY_OVER` 가상 매도**를 낸다. S01과 같다. 이 보류는 `carry_over_count`를 올리지 않으므로, 다음 세션의 `CARRY_OVER` 매도가 다시 1회 이월될 수 있어 실질적으로 최대 2세션까지 이어진다 |
| 한 스캔의 중복 티커 | 같은 티커 행이 여러 개이면 Strict 통과 행을 남기고 `DUPLICATE_TICKER_ROWS` 경고 이벤트를 남긴다 |
| 수집 공백과 최초 통과 | 최초 탐지일을 **포함해** 전일까지 중 수집(`CAPTURED`)되지 않은 거래일이 하나라도 있으면(`CAPTURE_GAP`) 최초 통과 여부는 **불명**(`first_strict_pass=NULL`)이다. 수집 시작 이전 탐지(`BEFORE_COLLECTION`), 결정일 이후 탐지(`DETECTED_AFTER_DAY`)도 불명. 불명은 `FIRST_PASS_UNKNOWN`으로 B00·B01 모두 적격에서 제외한다 |
| 원장 단계 오류 | 위 "항목 단위 오류 격리": `URGENT` `LEDGER_ERROR` 후 계속 |
| 호출 예산 | SHADOW 전용 예산 하나를 **프로세스 전체가 공유**한다(`runner._budget`). tick마다 새로 만들지 않아 429 쿨다운과 호출 간격이 tick을 넘어 유지된다 |

## 상태 머신

### 매수 주문 (SHADOW)

```
PLANNED ──(첫 유효 시세, 개장 검사 실패)──────────> SKIPPED_OPEN
PLANNED ──(개장 후 30분 유효 시세 없음)───────────> NOT_STARTED(NO_VALID_QUOTE_30M)  (관측 불명)
PLANNED ──(마감까지 남은 PLANNED)─────────────────> NOT_STARTED(NO_VALID_QUOTE)
PLANNED ──(오류 보류 중 유효 시세)────────────────> BLOCKED(ERROR_HOLD)
PLANNED ──(킬스위치 중 30분 기한·마감 도래)───────> BLOCKED(KILLED)
PLANNED ──(개장 검사 통과, 가상 현금 부족)────────> BLOCKED(INSUFFICIENT_CASH)
PLANNED ──(executor 거부)─────────────────────────> BLOCKED(SUBMIT_<상태>)
PLANNED ──(첫 유효 시세, 개장 검사 통과)──────────> WORKING            (가상 주문 생성 시각 기록)
WORKING ──(체결 근거 시세: price ≤ limit)────────> FILLED             (전량, 체결가 = 지정가)
WORKING ──(마감, 관측 공백 없음)──────────────────> EXPIRED            (정상 미체결)
WORKING ──(마감, 관측 공백 있음)──────────────────> EXPIRED_UNOBSERVED (체결 불명)
```

- 관측 공백: WORKING 동안 그 종목의 유효 시세 간격이 5분(`gap_max_sec=300`)을 넘은 구간이 하나라도 있으면. 그 구간의 지정가 이하 거래를 알 수 없으므로 정상 미체결로 세지 않는다.
- 종료 상태는 바뀌지 않는다 (트리거로 UPDATE/DELETE 거부). 정정은 새 `abu_system_events` 기록으로만 한다.
- 진입 판단(`abu_decisions.verdict`)은 `PLANNED`, `INELIGIBLE`, `HELD`, `RANK_CUT`, `SIZE_ZERO`, `EXCHANGE_UNRESOLVED` 등으로 남는다.

### 포지션과 가상 손절·청산

```
OPEN ──(유효 시세 ≤ initial_stop, 급변이면 재조회 일치)──> EXITING + SELL WORKING (kind=ORIGINAL)
OPEN ──(컷오프 이후 손절 조건)──────────────────────────> EXITING (STOP_AFTER_CUTOFF)
EXITING ──(다음 세션 첫 유효 시세)──────────────────────> SELL WORKING (kind=CARRY_OVER)
SELL WORKING ──(새 시각 유효 시세 ≥ 지정가)────────────> FILLED → CLOSED(STOP)
SELL WORKING ──(300초 미체결)───────────────────────────> 같은 세션 재가격 (kind=REPLACE, 최대 3회)
SELL WORKING ──(마감 미체결)────────────────────────────> 다음 세션 이월 1회 → 초과 시 NEEDS_REVIEW
급변 불일치·재조회 실패·이월 초과 ───────────────────────> NEEDS_REVIEW (가상 매도 중단, 가격만 감시)
```

- 청산 지정가 = 기준가 × (1 − 50bp), 센트 내림 (S01 `quotes.limit_price`).
- 갭 하락으로 첫 시세가 이미 손절가 아래여도 체결은 다음 새 시세 기준이다. 손절가로 체결됐다고 가정하지 않는다.
- 재가격은 기존 SELL을 `CANCELLED`(`REPRICE`)로 끝낸 뒤 새 WORKING SELL을 같은 트랜잭션에서 넣는다.
- 숫자(50bp, 300초, 3회, 이월 1회)는 S01 기본값과 같되 새 시스템 상수이며 S01 env를 읽지 않는다.

### NEEDS_REVIEW 운영 절차

- `NEEDS_REVIEW` 포지션은 감시 우선순위 ②(보유)에 포함된다. 유효 시세를 받으면 `last_valid_price`/`last_valid_at`만 갱신하고 손절 판정·가상 매도는 하지 않는다. 그래서 그 전략의 일 성과는 평가되고(`COMPLETE` 가능) 보고에 계속 나온다.
- **자동 해소는 없다. 어떤 경로도 이 포지션을 자동으로 청산하지 않는다.** 포지션은 Entry Heat와 섹터 한도를 계속 차지한다.
- 운영자는 `POSITION_NEEDS_REVIEW` 이벤트(사유: 급변 불일치, 이월 초과 등)를 확인하고 원인을 기록한다. 해당 전략의 지표(손실 청산 누락, Heat 점유)를 해석할 때 이 포지션을 감안한다.
- 해소(가상 청산·정정)는 향후 별도 수동 절차로 설계한다. 지금은 저널을 손으로 고치지 않는다(종료 상태·삽입 전용 표는 트리거로 막혀 있다).

## 호출 예산 (`limiter.py`)

account1 App Key 단위 조회 한도(초당 5회, 피크 3회)를 S01·주문·화면 조회와 공유하므로 SHADOW는 스스로 낮게 제한한다.

| 규칙 | 값 |
|---|---|
| SHADOW 전체 | 초당 1회 이하 (`calls_per_sec=1.0`) |
| TR별 | 각 TR 초당 1회 이하 (`per_tr_per_sec=1.0`, 개별 한도 확인 전 보수값) |
| tick 당 상한 | 20회 (`max_calls_per_tick`) |
| 감시 종목 상한 | 40종목 (`max_watch`). 초과분은 우선순위 낮은 것부터 그 주기 건너뜀 |
| 종목별 조회 간격 | 60초 (`quote_interval_sec`) |
| 피크 시간 | KST 09:00~10:00에는 SHADOW 조회 0 |
| 429 | 즉시 그 tick 조회 중단, 60초 쿨다운(**저널 `api_budget`에 영속**: 재시작·새 CallBudget·lease 인수 뒤에도 유지), `abu_api_calls`에 집계. 재시도 루프 없음 |
| 전송 직전 재검사 | 간격 대기 **뒤에** 피크·쿨다운·tick 상한·간격을 다시 본다 (08:59:59 대기 → 09:00:00 전송 없음) |
| 작업자 간 간격 | 직전 전송 시각(전체·TR별)도 `api_budget`에 영속 → 다른 프로세스·새 작업자도 1초 간격을 지킨다 |
| 영속 상태 불명 | 운영 예산(`require_state`)은 저널 상태를 붙이지 못하거나 읽지 못하면 보내지 않는다 |
| 리다이렉트·재시도 | 따라가지 않음(3xx는 오류, 본문 미사용), 어댑터 재시도 0. 요청 1건 = 전송 1건 |
| 계측 | 실제 전송 `sent`, 미전송 `budget_skip`, 결과 `ok`/`err`/`http_429`/`timeout` (`abu_api_calls`) |
| 오류·timeout | 연속 5회 오류면 신규 판단 보류(`ERROR_HOLD`), 회복 조회만 |
| 캐시 | 같은 tick 안에서 종목별 시세 1회, 결과를 전략들이 공유 |
| 예산 공유 | 프로세스당 `CallBudget` 하나 (tick·전략 공통) |

우선순위: ① 가상 매도 진행 중 종목 ② 보유 종목(손절 감시, `NEEDS_REVIEW`는 가격만) ③ WORKING 매수 ④ 첫 시세 대기 PLANNED. 예산 소진(`BudgetExhausted`)과 429(`RateLimited`)는 `KiwoomError`가 아니므로 S01의 429 재시도 경로를 타지 않는다. 최신 S01 `LiveStopSellBroker.quote`는 모든 예외를 `QuoteUnavailable`로 감싸므로, `market.KiwoomMarketData`가 원인 사슬에서 두 예외를 꺼내 다시 올려 그 tick 조회를 멈춘다(invalid 시세 근거로 남기지 않음).

### 최신 S01(PR #15, main 71a14a3) 호환과 API 경합 (2026-11-29)

SHADOW 쪽에서 맞춘 것 (S01 코드는 바꾸지 않음):

| 항목 | 처리 |
|---|---|
| 시세 예외 감싸기 | S01 `quote`가 `RateLimited`·`BudgetExhausted`도 `QuoteUnavailable`로 감싼다 → 원인 사슬에서 꺼내 다시 올린다(`market._budget_cause`). 거래소 확정(`probe_exchange`)도 같다 |
| 토큰 발급 | `web.kiwoom_holdings.get_token_entry`(프로세스 공용 발급 잠금·세대)를 `reason="auto_buy_us_tick"`으로 부른다. 발급 기록은 S01 저널 `auth_token_events`에도 쌓이므로 이 사유로 구분한다 |
| 강제 재발급 | 직전 tick에서 8005를 보면 다음 tick에 SHADOW가 **실제로 쓴 토큰 세대**를 `stale_gen`으로 넘긴다. S01이 이미 새 세대를 발급했으면 발급하지 않고 그 토큰을 쓴다. 재시작 직후(쓴 세대를 모름)에는 강제하지 않는다 |
| 보내지 않은 발급 | `BudgetExhausted.not_sent=True`: 피크·쿨다운·tick 상한으로 보내지 않은 발급은 발급 시도·실패로 기록되지 않는다(같은 잠금을 기다리던 S01 발급이 `peer_failed`로 끝나지 않게) |
| 인증·장애 상태 | SHADOW 조회 대역에는 S01 `AuthRecovery`·조회 시간 예산·`quote_health`를 붙이지 않는다. SHADOW는 S01 저널(`auth_state`·종목 장애·감시 슬롯)을 읽거나 쓰지 않는다. HTTP 집계(`HttpMeter`)는 SHADOW 전용 세션에만 붙는다 |

| 인증 실패 (Codex P2, 2026-11-30) | 최신 main 분류 계약(8005·HTTP 401, 토큰 발급 실패)만 인증 실패로 본다. 403·1903·5xx는 아니다. 시세·잔고·거래소 확정에서 감지하면 `AuthFailed`로 tick을 멈추고 `auth_state`(open, count, next_retry_at)·연속 오류 +1·`URGENT AUTH_FAILED`, 상태 `AUTH_ERROR`. 시장 어댑터(토큰 발급) 재시도는 60초에 1회. 실제 응답(유효 시세·완전한 스냅샷)을 받으면 `INFO AUTH_RECOVERED`. 거래소 확정은 원인을 보존하는 `reader.quote`로 직접 판단한다(S01 `probe_exchange`는 원인을 버림) |
| 토큰 재발급 계약 | 같은 App Key 재발급은 기존 토큰을 그대로 돌려주고 이전 토큰도 유효하다(운영 실측, `web/kiwoom_holdings.py`). SHADOW 강제 재발급이 S01 토큰을 무효화하지 않는다 |

**구분: SHADOW 단독 호출 제한 준수 ≠ 전체 시스템 API 안정성.** SHADOW는 자기 호출을 초당 1회·tick 20회·피크 0회로 제한하고 429에 즉시 멈추지만, 이것이 account1 App Key 전체(S01·화면 조회·수동 주문 합산)의 한도 준수나 S01 우선권을 보장하지는 않는다. 아래는 **SHADOW 활성화 선행 조건**으로 남긴다. 공통 호출 관리기나 S01 변경이 필요한 항목이라 이번 범위에서는 구현하지 않았고, 별도 설계로 다룬다.

1. 공통 호출 관리 없음: S01은 자체 호출 간격 제한이 없고 SHADOW와 같은 스케줄러 스레드 풀에서 동시에 돈다(둘 다 30초 tick). 키움 429는 App Key 단위이므로 SHADOW 호출이 겹친 순간 S01이 429를 받아 종목별 시세 장애·감시 슬롯 누락으로 기록될 수 있다.
2. 발급 잠금 경합: 캐시 토큰이 없거나 만료돼 SHADOW가 발급 중이면, S01은 조회 시간 예산 안에서만 잠금을 기다리고 넘으면 발급을 건너뛴다(`TokenIssueSkipped`, 그 tick 감시 지연).
3. S01 발급 cooldown 미적용: S01의 발급 실패 cooldown은 S01 저널에 있어 SHADOW는 모른다. SHADOW는 cooldown 중에도 발급할 수 있다(SHADOW tick당 최대 1회, 예산 안). 실제로 보낸 SHADOW 발급이 실패하면 그 순간 같은 잠금을 기다리던 S01 발급은 S01 설계대로 `peer_failed`로 끝난다.
4. 발급 기록 공유: SHADOW 발급 기록도 S01 저널 `auth_token_events`(최근 50건)에 들어가 S01 기록을 밀어낼 수 있다(발급은 드물다).
5. S01 우선권 미보장: SHADOW는 S01의 감시 상태·장애 상태를 보지 않으므로 S01이 바쁜 순간을 피하지 못한다.

설계 비교와 권장안: `docs/superpowers/specs/2026-11-30-kiwoom-api-priority-design.md`.
- 결론: S01을 바꾸지 않고는 S01 우선권을 입증할 수 없다(격리 모의 검증 `tests/test_auto_buy_us_api_priority_sim.py`).
- **App Key 단위 공통 호출 승인기(B)를 SHADOW 활성화 선행 조건으로 제안한다.** 이것은 S01 변경이라 별도 승인이 필요하다.

## 저널 스키마와 Migration

테이블 (모두 `abu_` 접두사, 버전 `abu0001`):

| 테이블 | 내용 | 쓰기 규칙 |
|---|---|---|
| `abu_signal_days` | 일별 수집 상태 `CAPTURED` / `NO_SIGNAL_SCAN` / `MISSED` | 한 번 기록 |
| `abu_signals` | 신호 스냅샷, `first_strict_pass` 포함 | 삽입만 |
| `abu_decisions` | 전략별 판단 (`PLANNED`/`REJECTED`/`RANK_CUT`/`SIZE_ZERO` 등) | 삽입만 |
| `abu_orders` | 가상 주문과 상태 | 상태 전이만, 종료 후 불변 |
| `abu_order_events`, `abu_fills` | 전이 이력, 가상 체결 | 삽입만 |
| `abu_positions` | 포지션 (`OPEN`/`EXITING`/`CLOSED`/`NEEDS_REVIEW`) | 상태 전이만 |
| `abu_sleeves` | 전략별 가상 자금, 현금, 실현손익 | 체결 트랜잭션에서만 |
| `abu_quotes` | 조회한 시세와 유효 여부 | 삽입만 |
| `abu_account_snapshots` | 실계좌 참고 스냅샷 (일 1회) | 삽입만 |
| `abu_daily_perf` | 일 마감 성과 `COMPLETE` / `INCOMPLETE` | 마감 후 1회, 재기록 없음 |
| `abu_system_events` | 이벤트·보고 | 삽입만 |
| `abu_api_calls` | 분·TR·결과별 호출 수 | 증가만 |
| `abu_runtime` | lease, 킬 플래그, 오류 보류, heartbeat | — |

- 매수 체결(체결 삽입 + 주문 FILLED + 이벤트 + 포지션 생성 + 현금 차감), 손절 발동, 청산 체결은 각각 한 트랜잭션이다. 전이는 `UPDATE … WHERE id=? AND state=?` 조건부이고 영향 행이 0이면 롤백한다.
- 삽입 전용 표와 종료된 주문에는 UPDATE/DELETE 거부 트리거가 있다. 포지션은 전략·종목당 열린 것 1개, 주문은 전략·종목·방향당 열린 것 1개만 허용한다.
- 가상 자금: 개시 시 account1 순자산(`ust21110`/`ust21120`) × 30%를 전략마다 같은 값으로 한 번 기록한다. 다시 계산하지 않는다.

### Migration 절차 (배포 작업, 앱을 멈춘 상태에서)

```bash
# 1) 사전 점검만 (백업·변경 없음)
python -m scripts.auto_buy_us_journal_migrate --journal "$AUTO_BUY_US_RT_JOURNAL_PATH" --backup-dir /var/backups/mystockapp --check
# 2) 새 저널이면 --allow-create, 기존 저널이면 생략
python -m scripts.auto_buy_us_journal_migrate --journal "$AUTO_BUY_US_RT_JOURNAL_PATH" --backup-dir /var/backups/mystockapp [--allow-create]
```

| 옵션 | 의미 |
|---|---|
| `--journal` | 저널 경로. 기본값은 `AUTO_BUY_US_RT_JOURNAL_PATH` |
| `--backup-dir` | 필수. 저널 폴더와 다른 백업 폴더 |
| `--allow-create` | 저널 파일이 없을 때 새로 만든다 (경로를 다시 확인할 것) |
| `--check` | 사전 점검만. 백업·변경 없음 |

순서: 대상 확인 → 백업(+무결성) → 기존 데이터 건수·해시 기록 → 저널 전용 Alembic upgrade → 버전·무결성·기존 데이터 보존·신규 객체 확인. 보고서에는 테이블 이름·건수·해시·스키마만 남기고 행 내용은 남기지 않는다.

| 종료 코드 | 의미 |
|---|---|
| 0 | 성공 (`--check`는 `CHECK_ONLY`) |
| 2 | 사전 점검 실패 (경로 없음, 저널 없음+`--allow-create` 없음, 무결성 실패, **외래키 위반**, 대상 거부, 백업 실패) |
| 3 | Migration 실패 (트랜잭션 롤백, 저널 원본 유지) |
| 4 | 사후 검증 실패 — 운영 배포를 진행하지 말 것 |

- 실패해도 백업으로 자동 복원하지 않는다. 복원은 운영자가 판단한다.
- 스케줄러·웹·store는 저널 스키마를 자동 생성하지 않는다. 준비되지 않으면 tick은 `SCHEMA_NOT_READY`로 건너뛴다.
- 저널 경로가 S01 `SCANNER_ORDER_JOURNAL_PATH`와 같으면 OFF로 처리한다. 두 저널은 반드시 다른 파일이다.
- Migration도 대상을 거부한다(종료 코드 2, `--check` 포함): 대상 경로가 `SCANNER_ORDER_JOURNAL_PATH`와 같거나, 기존 파일에 `abu_`로 시작하지 않는 사용자 테이블·인덱스·트리거·뷰가 있으면(`sqlite_*` 제외) 진행하지 않는다. `schema.upgrade_journal`도 같은 검사로 `ValueError`를 낸다.
- 무결성 (Codex P2, 2026-11-30):
  - `PRAGMA integrity_check`와 `PRAGMA foreign_key_check`를 둘 다 본다.
  - 기존 외래키 위반이 있으면 자동 수정하지 않고 종료 코드 2로 멈춘다. 이때 백업·변경은 없다.
  - `--check`는 읽기 전용(`mode=ro`) 연결이다.
  - 사후 검증에서도 위반 0건, 권한 0600을 확인한다.
- 파일 권한 (Codex P2):
  - 새 저널은 `O_CREAT|O_EXCL|O_NOFOLLOW` 0600으로 먼저 만들고, umask 077에서 upgrade한다.
  - 보조 파일(`-journal`/`-wal`/`-shm`)도 0600이다. SQLite는 보조 파일을 DB 파일 권한으로 만든다.
  - 실패로 남은 빈 새 파일은 지운다.
  - 백업 사본은 공용 백업 함수가 0600으로 만든다.
- 추가 거부 대상:
  - 심볼릭 링크 저널이나 심볼릭 링크 보조 파일.
  - 하드 링크가 둘 이상인 파일(공유 DB).
  - 다른 사용자 소유 파일.
  - 0600보다 넓은 기존 파일(`chmod 600` 후 다시 실행).
- 리비전은 `abu0001` 그대로다(스키마 변경 없음, `abu0002` 불필요).

## 환경변수

| 이름 | 기본 | 설명 |
|---|---|---|
| `AUTO_BUY_US_RT_MODE` | `OFF` | `OFF` 또는 `SHADOW`. 그 밖의 값(`LIVE` 포함)은 OFF 처리 + 경고 |
| `AUTO_BUY_US_RT_JOURNAL_PATH` | 없음 | 전용 저널 SQLite 경로. S01 저널과 같으면 OFF |
| `AUTO_BUY_US_RT_KILL` | `false` | `1/true/yes/on`이면 tick은 heartbeat만 남기고 판단·조회를 하지 않는다 (`KILLED`) |
| `AUTO_BUY_US_RT_EXTRA_CLOSED_DATES` | 없음 | 쉼표 구분 `YYYY-MM-DD`. 임시 휴장일. 형식 오류면 OFF 처리 |
| `AUTO_BUY_US_RT_EXTRA_EARLY_CLOSE_DATES` | 없음 | 쉼표 구분 `YYYY-MM-DD`. 임시 조기폐장일. 형식 오류면 OFF 처리 |

위험 값(위험 0.75%, 총 Heat 4%, 종목 15%, R 밴드 3~15%, 섹터 35%), 지정가 1%, 슬리피지 50bp, 비용, 시세 유효 120초, 급변 25%, 호출 예산 등은 코드 상수(`settings.py`)이며 env로 바꾸지 않는다. 같은 세션의 손절 재주문·이월 한도도 상수다.

## 미검증 API 계약과 확인 전 운영 정책

새 TR 구현은 필요 없다. 필요한 것은 응답 계약 **확인**이며, 확인 전에는 아래 정책으로 운영한다.

| 항목 | 필요 이유 | 확인 전 정책 |
|---|---|---|
| `usa20101` 시세 시각 갱신 주기 | 시세 신선도·체결 근거 | 120초 이내 시각만 유효. SHADOW는 운영하되 신선도(p95)를 지표로 관찰. **LIVE 조건** |
| `usa20101` 시가 필드 | 개장 검사의 시가 기준 | 개장 후 첫 유효 시세로 대체, 모델에 `OPEN=FIRST_QUOTE` 표기 |
| `usa20101` 매수·매도 1호가 필드 | 호가 기반 체결 모델 | 현재가 모델 `CUR_V1`만 사용. 호가 모델은 검증 후 별도 버전 |
| TR별 개별 호출 한도 | 일부 TR 초당 1회 | 사용하는 모든 TR을 TR당 초당 1회 이하로 |
| 거래정지·서킷 | 정지 종목 체결 판단 | API 없음. 시세 시각이 120초 넘게 멈추면 그 종목 판단 보류, 관측 공백 기록 |
| account1 `ust21110` USD `fc_ord_alowa` | LIVE였다면 주문 가능 현금 표시 | 계좌 스냅샷 `complete`는 순자산 필드(USD `fc_entra` + USD `evlt_amt`)만으로 정한다. `fc_ord_alowa`가 없으면 `orderable_cash_usd=None`, `complete=True`로 두고 그날 계획에 `LIVE_ORDERABLE_CASH_UNKNOWN`을 표시한다. P6 조회 확인 항목 |
| `usa20101` 마감 직후 `as_of` 동작 | 마감 이후 시세 배제 | `as_of` 또는 수신 시각이 마감 이후면 `AFTER_CLOSE` 무효. P6 조회 확인 항목 |
| account1 `ust31490` | LIVE 매수 가능 수량 | 호출하지 않는다. 일 1회 `ust21110` 기준 'LIVE였다면 차단'(`LIVE_INSUFFICIENT_ORDERABLE_CASH`, `LIVE_ACCOUNT_SNAPSHOT_INCOMPLETE`) 표시만 |
| account1 `ust21150` 실응답 | LIVE 체결 대조 | LIVE 미구현. 호출하지 않는다 |
| account1 `ust20000`, 부분체결 후 `ust20003` (실주문) | LIVE 주문 | **실주문이 필요하므로 별도 승인.** LIVE 미구현, 호출하지 않는다 |
| 종목 거래소(ND/NY/NA) | `usa20101` 필수 입력 | 3거래소 중 정확히 1개 일치할 때만 확정. 실패 종목은 그날 판단 제외(`EXCHANGE_UNRESOLVED`) |

## 운영 검증 일정

| 기간 | 확인 |
|---|---|
| 첫 5거래일 | 중복 0, S01 429·지연 변화 없음, 호출량 예산 이내, tick 지연·누락, 알림 |
| 20거래일 | 재시작·네트워크 오류·토큰 만료 복구, 관측 누락률, 신호 수집 실패율 |
| 60거래일 | 중간 성과·체결률·불명 비율 검토 |
| 120거래일+ | 필요 시 연장. 전략별 진입 40건 이후 운영 재점검 (성과 검증 완료 아님) |

- 마일스톤은 거래일 5 / 20 / 60 / 120과 **전략별 진입 40건**이다. 보고는 청산 40건(`closed_40`)을 따로 표시한다.
- **진입 40건과 청산 40건은 다르다.** 진입 40건은 운영 마일스톤일 뿐 전략 성과 검증 완료를 뜻하지 않는다.
- 마일스톤 도달·건수 충족은 **LIVE 승인이 아니다.** 보고의 판정은 항상 `NOT_RECOMMENDED`, B01은 `NEED_MORE_DATA`, `live_approval=False`이며 코드가 자동으로 바꾸지 않는다. LIVE는 별도 설계·구현·승인이 필요하다.

## Heat 한도와 표본 한계 (I9 결정, 2026-11-29)

자동 청산은 Scanner 최초 손절가 고정 손절뿐이다. 수익 중인 포지션은 청산되지 않고 Entry Heat(체결가−손절가 기준)를 계속 차지하므로, 전략별 Entry Heat 4% 한도에 걸리면 신규 매수가 멈출 수 있다.

- **기존 정책을 유지한다.** 종목당 위험 0.75%, Entry Heat 4%, 고정 손절, 종목·섹터 비중 한도를 그대로 쓴다.
- 거래 표본을 늘리려고 Heat를 완화하거나 수익 중인 포지션을 강제로 청산하지 않는다.
- Heat 한도로 신규 매수가 막히는 것은 **정상적인 정책 결과**로 기록한다. 판단은 `abu_decisions`에 `SIZE_ZERO`(`HEAT_LIMIT_EXCEEDED`)로 남고, 일일 보고의 "계획 근거"에 `Heat 한도 제한 N건 (정상 정책 결과)`로 표시된다.
- **한계:** SHADOW 기간을 연장해도 신규 진입이 부족해 진입 40건이나 청산 40건에 도달하지 못할 수 있다. 이것은 결함이 아니라 현재 정책의 결과이며, 보고서 해석 시 감안한다.
- 이익 보호, 손절가 상향, 추세 이탈 매도 같은 청산 규칙은 **별도 투자 전략 검토 대상**이다. 이 SHADOW 구현 범위에 넣지 않는다.

## 일일 보고 읽는 법

마감 후 `DAILY_REPORT` 이벤트가 Slack/Telegram으로 전송되고 저널에도 남는다.

- 첫 줄이 `⚠ 미완료 데이터 포함`이면 `INCOMPLETE`인 날, 시세 없는 포지션(`UNPRICED`), 미관측 매수(`EXPIRED_UNOBSERVED`, `NOT_STARTED`), 또는 그 뉴욕 날짜의 `URGENT` 이벤트가 있다는 뜻이다. 해당 지표는 '불명 포함' 범위로 읽는다.
- 직전 보고일과 이 날 사이에 일 성과가 없는 세션일이 있으면 `보고 누락: …`으로 나열한다 (기본 거래 달력 기준이라 `AUTO_BUY_US_RT_EXTRA_CLOSED_DATES` 임시 휴장일도 누락으로 보일 수 있다).
- 섹션: 계획 근거(신호일 수집 상태 `CAPTURED`/`MISSED`/`NO_SIGNAL_SCAN`/`기록 없음`, 전략별 판단 verdict 건수), 감시(종목·정상/무효 시세·최대 지연), 주문(방향·상태별 건수), 포지션·손절, API(TR·결과별 호출, 429), 오류·이벤트(레벨·종류별), 전략별 지표.
- "평가됨"의 정의는 하나다: 포지션은 보고일(뉴욕 날짜)에 유효 시세(`last_valid_at`)가 있을 때만 그날 평가된 것이다. 일 평가, 평균 R(미청산 포함), Current Heat가 모두 이 정의를 쓴다. 전일 가격이나 체결가는 평가로 치지 않는다.
- 전략별: 일 평가(`COMPLETE`/`INCOMPLETE`, 자산, 미평가 수), 누적수익률·MDD(고점은 `initial_cash`에서 시작, 불완전일 있으면 `INCOMPLETE_DAYS:n` 표시), PF(청산), 평균 R(청산만 / 미청산 포함, 시세 없음 제외 수), 진입·청산·체결률·미관측·관측공백률, Entry/Current Heat(미평가 포지션이 있으면 `불명`), 시세 무효율·신선도 p95, 마일스톤.
- `DAILY_REPORT`는 날마다 한 건이다 (같은 날을 다시 마감해도 새로 넣지 않는다).
- 값이 없으면 0이나 전일값으로 채우지 않고 `불명`으로 표시한다.
- 이벤트 종류와 의미:

| 레벨 | 종류 | 의미 / 대응 |
|---|---|---|
| URGENT | `TICK_ERROR` | tick 예기치 않은 오류. 로그 확인 (같은 오류는 1시간에 한 번) |
| URGENT | `LEDGER_ERROR` | 원장 단계 오류(`step`). 그 항목만 되돌리고 계속. 원인 확인 |
| WARN | `POSITION_NEEDS_REVIEW` | 포지션 검토 필요(급변 불일치, 이월 초과 등) |
| WARN | `SLEEVE_INIT_PENDING` | 가상 자금 초기화 대기(계좌 스냅샷 불완전). 재시도 중 |
| WARN | `DUPLICATE_TICKER_ROWS` | 한 스캔의 중복 티커 행. Strict 통과 행을 사용 |
| WARN | `SIGNAL_DAY_MISSED` | 결정 스캔 수집 전에 다른 US 스캔이 시작됨. 다음 세션 신규 매수 없음 |
| WARN | `NO_SIGNAL_SCAN` | 신호 마감까지 결정 스캔 없음. 다음 세션 신규 매수 없음 |
| WARN | `READ_BLOCKED` | account1 조회 스위치 꺼짐(`KIWOOM_WEB_ENABLED` 등). 설정 확인 |
| INFO | `STOP_AFTER_CUTOFF` | 컷오프 뒤 손절. 다음 세션 이월 예정 |
| INFO | `DAILY_REPORT` | 일일 운영 보고 |

tick 상태 값: `OK`, `OFF`, `NO_JOURNAL`, `SCHEMA_NOT_READY`, `LEASE_BUSY`, `LEASE_LOST`, `KILLED`, `ERROR_HOLD`, `BUSY`, `ERROR`.

## PR #14 와의 관계

- PR #14의 자동매수 SHADOW 구현은 **동결**한다. 이 패키지는 깨끗한 `main` 기반의 새 구현이며 PR #14 코드를 가져오지 않는다.
- 재사용한 것은 **순수 규칙**(B00/B01 적격·등급 순위, 위험·수량·Heat 산식, 섹터 정규화)뿐이고, 새 패키지에 테스트와 함께 다시 작성했다. 저널·상태·호출 경로는 모두 새로 만들었다.
- 판정과 B01 평가 기준(`NOT_RECOMMENDED`, `NEED_MORE_DATA`)은 그대로 둔다.

## 운영 시 지킬 것

- 이 문서의 구현은 **개발 완료**일 뿐이다. VM 배포, 저널 Migration 실행, SHADOW 활성화는 각각 별도 승인 후에 한다. 배포 성공을 실제 주문 기능 완성으로 보고하지 않는다.
- 문제가 생기면 `AUTO_BUY_US_RT_KILL=true` 또는 `AUTO_BUY_US_RT_MODE=OFF`로 멈춘다. 저널은 지우지 않는다.
- 조회 전용 계약 확인(`usa20101` 시각 주기·시가·1호가, TR별 한도, account1 `ust31490`)은 별도 승인 후 운영자가 한다.
- S01 공통 호출 관리기, LIVE Executor, S01 자동 등록은 이번 범위 밖이다.
