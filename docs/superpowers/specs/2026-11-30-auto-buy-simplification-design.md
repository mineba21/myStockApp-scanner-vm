# 자동매수 SHADOW 단순화 설계 (Scanner → 매수 관리 → S01)

- 작성: 2026-11-30, PR #16 계속 (브랜치 `ccr-c4e498f2-e6cfic`, 기준 head `7ea0fdc`)
- 개정: **rev3** (2026-11-30). 사용자가 전체 방향과 1~7항을 확정했다(0.1장). rev2 변경은 0장에 있다.
- 상태: **구현 완료(작업 1~11), 테스트 교체 목록은 부록 A.** 운영 VM 반영·Migration·SHADOW 활성화는 별도 승인이다.
- 이전 설계: `2026-11-28-kiwoom-live-oriented-shadow-design.md`. 이 문서와 충돌하는 부분은 이 문서를 따른다.
- API 우선권: `2026-11-30-kiwoom-api-priority-design.md`. 결론은 그대로다. 공통 승인기가 있어야 SHADOW를 활성화할 수 있다.

## 0. rev2 변경 요약 (Codex 재검토용)

| # | 검토 의견 / 사용자 결정 | rev1 | rev2 | 반영 위치 |
|---|---|---|---|---|
| R1 | 매수 가격 | 재주문 지정가는 설계자가 정했다. 7% 검사는 시작·재주문 검사에만 있었다 | 최초 지정가 = `floor_cent(S×1.01)`. 재주문 지정가 = `min(floor_cent(P×1.01), cap7)`. 최초 주문이든 재주문이든 `P ≥ S×1.07`을 한 번이라도 관측하면 **그 신호는 영구 종료**한다. 사이클 상태는 주문 행에서 계산하므로 다시 열릴 수 없다 | 7.3, 7.4, 8.1, 8.2 |
| R2 | 재주문 | 최대 3회. 확인할 수 없으면 `UNKNOWN`으로 두고 계속 확인한다 | 최초 1회 + 재주문 최대 3회(사이클당 BUY 최대 4건). 마지막 주문은 10:30 ET까지 유지한다. 취소·체결 결과가 불명확하면 재주문하지 않고 **현금·위험 예약을 유지**한다. 취소 확인과 재주문은 **한 트랜잭션**에서 처리한다 | 7.1, 7.2, 7.5 |
| R3 | 가상 손절 | `시세 × (1−10bp)`에 `unit_proceeds`를 다시 적용해 **슬리피지가 이중으로 적용**됐다. 재확인 시 기준 시세가 정해져 있지 않았다 | 체결가 = 기준 시세. 10bp는 `unit_proceeds`에서 **한 번만** 적용한다. 급변 재확인에 성공하면 **두 번째 유효 시세**가 기준이다 | 9.1 |
| R4 | 부분체결 중 손절 | 정의 없음 | 잔량은 즉시 취소를 요청하고, 사이클을 종료해 이후 매수를 막는다. 늦게 확인된 체결은 새 로트로 기록하고 따로 손절한다. 청산이 확정된 포지션은 트리거로 **변경을 금지**한다 | 9.2, 11 |
| R5 | 단일 Worker | tick마다 flock을 잡았다 풀었다 | flock은 **프로세스가 살아 있는 동안 유지**한다. tick 단위 API 진행 표지(`api_phase`)를 영속한다. 재시작 뒤에는 복구 점검을 통과하고 잠금 획득 후 60초가 지나야 HTTP를 보낸다 | 10.1, 10.3 |
| R6 | Migration | abu0002, 검사 이동 | 위에 더해 **거부 조건**이 생겼다: 미종료 SELL 주문, `EXITING` 포지션, 구 매도 이력이 남은 미종료 포지션, `WORKING` BUY, 마감 미완료. 완료된 거래와 손익은 이관 전후 해시로 **보존을 검증**한다 | 11 |

## 0.1 rev3 확정 사항 (2026-11-30 사용자 승인)

**사용자 확정 (변경 없이 확정)**

| # | 사용자 확정 문구 | 설계 위치 |
|---|---|---|
| 1 | 최초 주문은 Scanner 가격 +1%. 재주문은 `min(현재가 +1%, 7% 미만 상한)`. 최초 주문이든 재주문이든 7% 이상 오르면 그 신호의 추가 매수를 종료한다 | D4, 7.4, 8.1-4, 8.2 |
| 2 | 최초 주문 1회 + 재주문 최대 3회. 마지막 주문은 10:30 ET까지 유지한다 | D5, 7.3, 7.4 |
| 3 | 가상 손절 10bp 슬리피지는 한 번만 적용한다. 급변 재확인에 성공하면 두 번째 유효 시세를 쓴다 | D10, 9.1 |
| 4 | 부분체결 중 손절이 나면 잔량을 취소하고 추가 매수를 막는다. 늦게 확인된 체결도 빠짐없이 반영해 손절한다 | D11, 9.2 |
| 5 | flock은 프로세스가 살아 있는 동안 유지한다(단일 작업자). 재시작이나 429 기록 실패 때도 호출을 안전하게 제한한다 | D6, D7, 10.1, 10.3 |
| 6 | abu0002를 적용한다. 호환되지 않는 미종료 주문이나 포지션이 있으면 Migration을 중단한다 | D8, 11 |
| 7 | 17장의 나머지 제안(설계자 결정 1~10)에 동의한다 | 17 |

기존 PR #16을 유지하고, 불필요한 복잡성은 더하지 않는다.

**구현 계획을 쓰면서 정한 세부 사항** (정책 변경 없음, 구현 방법만 확정)

| # | 내용 | 이유 | 위치 |
|---|---|---|---|
| C1 | Migration 연결은 `PRAGMA foreign_keys=OFF`로 연다(저널 전용 Alembic `env.py`). 각 리비전은 커밋 전에 `PRAGMA foreign_key_check`가 비어 있는지 직접 확인한다 | 트랜잭션 안에서 `defer_foreign_keys=ON`으로 재작성하면 커밋할 때 FK 오류가 난다. 프로젝트 환경(Python 3.11.18, SQLite 3.45.1)에서 확인했다 | 11 |
| C2 | abu0002의 기대 구조는 v1 DDL과 v2 문장을 메모리 DB에 차례로 적용해서 만든다. 손으로 쓴 SQL과 비교하지 않는다 | `ALTER TABLE … RENAME` 뒤에 SQLite가 테이블 이름을 따옴표로 감싸 저장하기 때문이다 | 11 |
| C3 | 잠금과 복구 점검은 새 모듈 `worker.py`에 둔다. runtime 키 `worker`(PID·잠금 획득 시각)와 `recovery_hold`를 추가한다. heartbeat는 지금처럼 시각 숫자로 둔다 | 기존 heartbeat 형식을 유지하면서 잠금 보유자를 기록하기 위해서다 | 10.1, 10.2 |
| C4 | 복구 점검 실패는 두 가지로 나눈다. DB 잠금 대기 초과는 다음 tick에 다시 점검한다(HTTP 0). 무결성·정합성 실패는 `recovery_hold`로 영속 보류한다(사람이 지울 때까지) | 일시적인 잠금 대기로 사람의 개입을 요구하지 않기 위해서다 | 10.1 |
| C5 | SHADOW executor는 로컬 계산이라서, 한 종목 트랜잭션 안에서 주문별 SAVEPOINT로 "취소 요청 → 취소 확인 → REPLACE"를 이어서 처리할 수 있다. executor가 `PENDING`을 답하면 `CANCEL_REQUESTED`만 커밋된다 | 지금의 종목 단위 트랜잭션 구조를 그대로 써서 복잡성을 늘리지 않는다. 확인과 REPLACE가 한 SAVEPOINT 안에 있으므로 원자성은 같다 | 7.2 |
| C6 | 10:30 종료 판정은 시작 기한처럼 `max(쓰기 시각, 시세 수신 시각)`으로 한다 | 응답이 늦게 와도 10:30 이후에 REPLACE가 생기지 않게 하기 위해서다 | 7.4, 8.2 |
| C7 | 다음 거래일 개장 뒤에 늦게 만든 일일 보고는 "지연 생성"으로 표시하고 `abu_daily_perf.status=INCOMPLETE`로 기록한다 | 현금·평가는 생성 시점 원장 기준이라 그날 값이 아니기 때문이다. MDD 계산에서 빠진다 | 10.5 |
| C8 | 보고 지표(진입 수·청산 수·PF·R)는 매수 사이클(`decision_id`) 단위로 묶어 계산한다 | 늦은 체결 로트 때문에 `entries_40`·`closed_40`이 부풀지 않게 하기 위해서다 | 9.2, 10.5 |
| C9 | abu0002는 더 이상 쓰지 않는 runtime 키(`lease`, `lease_seq`, `api_budget`, `notify_inflight`, `closed_day`)를 지운다(`close_failed`가 있으면 거부 조건) | 이전 구조의 상태가 새 코드에서 오해되지 않게 하기 위해서다 | 10.2, 11 |
| C10 | 테스트에서만 재시작 쿨다운을 끌 수 있게 `startup_cooldown_sec`(기본 60)를 설정 필드로 둔다. 환경변수로는 받지 않는다 | 기존 엔진 테스트가 첫 tick에서 HTTP를 쓰기 때문이다. 운영 값은 늘 60이다 | 10.1 |
| C11 | 재주문 검사(8.2)는 현금·계획 위험에 더해 **종목 15%·섹터 35%·Entry Heat 4% 한도**도 다시 확인한다. 각 한도 안에 들어가도록 수량을 줄이고, 0이 되면 `RISK_LIMIT`이다. 기준은 이 주문의 예약을 뺀 슬리브 상태(`sleeve_state`)다 | 구현 승인 때 사용자가 명시한 안전 조건이다(2026-11-30). 지정가가 최대 7%까지 오르므로 계획 시점 비중을 넘을 수 있다 | 8.2 |
| C12 | Migration은 커밋 전에 `PRAGMA foreign_key_check`와 `PRAGMA integrity_check`를 모두 수행한다(`quick_check` 대신) | 구현 승인 때 사용자가 명시한 안전 조건이다 | 11 |
| C13 | 일일 보고서에 MDD 계산에서 뺀 거래일 수와 데이터 누락(미평가) 건수를 표시한다. 데이터가 부족하면 성과를 정상 확정하지 않는다(`NOT_RECOMMENDED`, B01 `NEED_MORE_DATA`, `live_approval=False` 유지) | 구현 승인 때 사용자가 명시한 안전 조건이다 | 10.5 |

## 1. 목적

자동매수는 **Scanner와 S01을 잇는 단순한 매수 주문 관리 시스템**이다.

| 시스템 | 역할 |
|---|---|
| Scanner | 무엇을 살지 판단한다 (하루 한 번 정규 스캔) |
| 자동매수 | 다음 거래일에 지정가로 매수한다. 미체결이면 취소를 확인한 뒤 잔량만 재주문한다 |
| S01 | 매수가 끝난 포지션을 손절한다 (LIVE 연계는 이번 범위 밖) |

PR #16 리뷰를 반복하면서 결함의 주된 원인은 세 가지 장치로 좁혀졌다.
- 다중 작업자 인수와 fencing
- 저널에 전송 간격을 예약하는 방식
- S01을 흉내 낸 가상 매도 주문(재가격·이월·마감 트랜잭션)

목적에 필요한 것만 남기고, 기존 모듈은 최대한 재사용한다.

**원칙: 불확실하면 자동매수를 보류한다.** 복잡한 장애 복구나 다중 작업자 구조로 해결하려 하지 않는다.

## 2. 목표·비목표·실패 기준

**목표**
- Scanner 후보로 다음 거래일 매수 계획을 세운다. B00·B00-N·B01 정책은 그대로다.
- 개장 30분 안에 지정가 매수를 시작한다. 개장 60분까지 5분 간격으로 최대 3회 재주문한다.
- Scanner 가격 +7% 미만으로만 산다. 7%에 한 번이라도 닿으면 그 신호의 매수를 영구 종료한다.
- 취소가 확인된 뒤에만, 남은 수량만 재주문한다.
- 중복 주문을 막고 위험·자금 한도를 지킨다.
- 재시작 뒤 주문 상태를 복구한다. 복구가 불확실하면 보류한다.
- 실제 주문은 하지 않는다(SHADOW). S01 운영에 영향을 주지 않는다.
- 전략별 성과 검증에 필요한 최소한의 가상 손절만 둔다.

**비목표**
- 새 전략, 장중 신규 후보 탐색, 추가 기술적 분석, 이익 보호
- 실제 자동매도, LIVE 주문, S01 실제 등록
- Full SHADOW, P7-OPS 재현
- 공통 API 승인기 구현 (별도 프로젝트)
- 다중 작업자 고가용성, 자동 장애 조치

**실패 기준** (테스트를 통과해도 아래 중 하나가 일어나면 실패다)
- 7% 이상 가격에 주문이 만들어진다.
- 7%에 닿은 신호에서 새 주문이 만들어진다.
- 취소가 확인되기 전에 새 주문이 생긴다.
- 취소·체결 결과가 불명확한데 재주문하거나 예약을 푼다.
- 부분체결 뒤 전체 수량을 다시 주문한다.
- 같은 신호로 매수 사이클이 반복된다.
- 청산이 확정된 기록이 바뀐다.
- 슬리피지가 두 번 적용된다.
- 금지 시간이나 429 쿨다운 중에 HTTP를 보낸다. 재시작 뒤 60초 안에 HTTP를 보낸다.
- 두 작업자가 동시에 쓴다.
- 실제 주문 TR을 부르거나, S01 저널·계좌를 건드린다.
- 위험 한도나 Heat를 완화한다.
- Migration이 완료 거래나 손익을 바꾼다.

## 3. 유지하는 정책 (변경 없음)

- **전략:** B00(적격 전부), B00-N(상위 2), B01(상위 2). 후보 선정·순위 규칙 그대로.
- **자금:** 전략별로 독립된 가상 계좌. account1 USD 순자산 × 30%.
- **위험:**
  - 종목당 위험 0.75%, Entry Heat 4%
  - Scanner가 처음 정한 고정 손절가
  - 종목 15%·섹터 35%, R 밴드 3~15%, 현금 한도
- **비용:** `unit_cost`(매수: 슬리피지 10bp + 수수료), `unit_proceeds`(매도: 슬리피지 10bp + 수수료·세금). 수식은 그대로 쓴다.
- **보고:** Heat 제한 건수를 기록하고, `entries_40`과 `closed_40`을 구분한다.
- **판정:** `NOT_RECOMMENDED`, B01 `NEED_MORE_DATA`, `live_approval=False`.
- **호출 제한:**
  - 전체·TR별 초당 1회, tick당 20회
  - KST 09:00~10:00에는 전송 0
  - 429를 받으면 즉시 멈추고 최소 60초 쿨다운
  - 불확실하면 전송 보류
- **운영 스위치:** 기본 OFF. OFF/SHADOW만 허용하고 주문 TR은 부르지 않는다.

## 4. 사용자 결정 사항

| # | 결정 (2026-11-30) |
|---|---|
| D1 | 방안 1: PR #16을 유지하고 구조를 단순화한다 |
| D2 | 가상 손절은 **손절가 이하 첫 유효 시세**를 기준으로 한다. 실제 S01 체결과 차이가 있음을 보고서에 적는다 |
| D3 | 매수는 개장 후 30분 안에 시작하고, 개장 후 60분까지 재주문한다 |
| D4 | 최초 지정가는 Scanner 가격 +1%. 재주문 지정가는 `min(현재가 +1%, Scanner 가격 대비 7% 미만 상한)`. 최초 주문이든 재주문이든 현재가가 7% 이상이면 그 신호의 추가 매수를 영구 종료한다 |
| D5 | 최초 주문 1회 + 5분 간격 재주문 최대 3회. 마지막 주문은 10:30 ET까지 유지한다 |
| D6 | 단일 작업자. flock은 프로세스가 살아 있는 동안 유지한다. Lease·fencing은 없앤다 |
| D7 | 미확정 전송 상태를 영속한다. 재시작 뒤 안전한 복구와 최소 60초 쿨다운이 확인되기 전에는 호출하지 않는다 |
| D8 | 스키마는 abu0002를 추가한다. 미종료 매도 주문이나 호환되지 않는 포지션이 있으면 Migration을 거부한다. 완료 거래와 과거 손익은 보존한다 |
| D9 | 취소·체결 결과가 불명확하면 재주문하지 않고 현금·위험 예약을 유지한다 |
| D10 | 가상 손절 슬리피지 10bp는 한 번만 적용한다. 급변 재확인에 성공하면 두 번째 유효 시세를 기준으로 한다 |
| D11 | 부분체결 중 손절이 나면 잔량을 즉시 취소 요청하고 이후 매수를 막는다. 늦게 확인된 체결도 빠짐없이 반영해 따로 손절한다. 확정된 청산 기록은 바꾸지 않는다 |

## 5. 방안 (선택 기록)

1. **채택: PR #16 위에서 단순화.**
   - 신호·전략·수량·시세·호출 제한·Migration은 재사용한다.
   - 실행 구조(Lease·예약)와 가상 매도는 걷어낸다.
   - 매수 상태 머신을 새로 넣는다.
2. **기각: 현재 구조를 유지하고 덧붙이기.** 단기 비용은 가장 적다. 그러나 결함을 만든 구조가 남아 리뷰가 반복된다.
3. **기각: 새 패키지.** 비용이 크고 모든 것을 다시 검증해야 한다.

## 6. 전체 흐름

```
[장 마감 후, 뉴욕 16:00 이후]
  Scanner 정규 스캔 결과 수집(abu_signals) → 전략별 계획(abu_decisions, PLANNED 매수 주문)
  (signals/strategy/sizing/decision 그대로. 같은 스캔·종목 중복 등록 금지 = 기존 UNIQUE)
  (이전 거래일의 열린 BUY가 하나라도 있으면 계획 전체 보류: 10.6)

[다음 거래일 09:30~10:00]  매수 시작 창 (D3)
  첫 유효 시세 → 시작 검사 → WORKING (지정가 L0 = floor_cent(S×1.01))

[09:30~10:30]  주문 관리 창 (D3·D5)
  30초 tick마다 시세 → 체결 판정 → 종료 조건(7%·손절가·위험) → 5분 미체결이면 재주문 요청
  취소 확인 + 잔량 재주문 = 한 트랜잭션 (최대 3회, 7% 미만, 위험 재계산)
  10:30 → 남은 주문 취소 요청 → 확인되면 사이클 종료

[정규장 내내]  보유 포지션 가상 손절 (D2·D10)
  60초마다 시세(매수 관리 중인 종목은 30초 시세 공유) → 손절가 이하 첫 유효 시세(급변이면 재확인) → 가상 청산

[장 마감 후]  남은 WORKING 매수 주문 만료, 일일 보고 (빠진 날도 재생성)
```

- **15:45 중단 시각은 두지 않는다.** 매수 활동이 10:30에 끝나기 때문이다. 조기폐장일(13:00)도 마찬가지다.
- **매수 주문은 다음 날로 이월하지 않는다.**

S는 Scanner 가격(`abu_decisions.decision_price`), P는 현재 유효 시세, K는 Scanner 최초 손절가(`stop_price`)다.

## 7. 매수 주문 상태 머신

### 7.1 상태

| 상태 | 의미 | 열린 주문 | 현금·위험 예약 |
|---|---|---|---|
| `PLANNED` | 계획됨, 시작 전 | 예 | 예 (계획 수량) |
| `WORKING` | 지정가 주문이 살아 있음 | 예 | 예 (잔량) |
| `CANCEL_REQUESTED` (신규) | 취소를 요청했고 결과를 기다림 | 예 | **예 (잔량, 그대로 유지)** |
| `UNKNOWN` (신규) | executor가 주문 상태를 확정할 수 없다고 답함 | 예 | **예 (잔량, 그대로 유지)** |
| `FILLED` | 그 주문의 수량이 전부 체결됨 | 아니오 | 체결분이 포지션으로 옮겨감 |
| `CANCELLED` | 취소 확인됨 (체결된 부분은 체결 기록에 남음) | 아니오 | 해제 |
| `NOT_STARTED` / `SKIPPED_OPEN` / `BLOCKED` / `EXPIRED` / `EXPIRED_UNOBSERVED` | 기존 의미 그대로 | 아니오 | 해제 |

**예약 계산:** `sleeve_state`의 `open_buys`에 `CANCEL_REQUESTED`·`UNKNOWN`도 넣는다.
- 예약 현금 = 잔량 × `unit_cost(지정가)`
- 예약 위험 = 잔량 × (지정가 − K)
- 체결분 위험은 포지션의 Entry Heat로 이미 잡혀 있다.

**열린 주문 규칙**
- (전략, 종목, BUY)마다 열린 주문은 하나다. 기존 UNIQUE 인덱스 범위를 넓힌다(11장).
- 그래서 `CANCEL_REQUESTED`·`UNKNOWN`이 남아 있으면 구조적으로 새 주문을 만들 수 없다.

### 7.2 전이

```
PLANNED ─(10:00 전 첫 유효 시세, 시작 검사 통과)──────────→ WORKING (kind=ENTRY, L0)
PLANNED ─(P ≥ S×1.07)──────────────────────────────────→ SKIPPED_OPEN (CHASE_7PCT)
PLANNED ─(다른 시작 검사 실패)───────────────────────────→ SKIPPED_OPEN / BLOCKED (사유)
PLANNED ─(10:00까지 유효 시세 없음)──────────────────────→ NOT_STARTED (NO_VALID_QUOTE_30M)

WORKING ─(유효 시세 ≤ 지정가, 생성 다음 분 이후)────────────→ FILLED
WORKING ─(종료 조건, 7.4)────────────────────────────────→ CANCEL_REQUESTED (사유)
WORKING ─(5분 미체결, 재주문 < 3, 10:30 전, 재주문 검사 통과)→ CANCEL_REQUESTED (REPRICE)

CANCEL_REQUESTED ─(취소 확인)──→ 한 트랜잭션에서:
    CANCELLED 기록
    + 사유가 REPRICE이고, 같은 tick의 유효 시세로 재주문 검사(8.2)를 다시 통과하고, now < 10:30이면
      → 새 WORKING (kind=REPLACE, 잔량, 새 지정가)
    + 재검사에서 종료 조건이 나오면 → 그 사유를 end_reason으로 기록하고 사이클 종료
CANCEL_REQUESTED ─(취소 확인은 됐으나 같은 tick 유효 시세 없음)→ 상태 유지, 다음 tick에 확인부터 다시 (예약 유지)
CANCEL_REQUESTED ─(취소 전 체결 보고)──────→ 체결 반영 (9.2·8.3), 잔량이 남으면 상태 유지
CANCEL_REQUESTED ─(executor가 확정 불가로 답함)→ UNKNOWN
UNKNOWN ─(확정 상태 보고)──────────────────→ FILLED / CANCELLED (그 뒤 규칙은 같다. 단, REPLACE는 만들지 않는다)
```

- **같은 tick에서는 체결 판정을 먼저 한다.** 그다음 종료 조건, 그다음 재주문 요청 순서다.
- 종목마다 짧은 트랜잭션 하나를 쓰고, 주문·포지션마다 SAVEPOINT로 격리한다(주문 상태 + 이벤트 + 체결 + 현금 + 포지션). 한 항목이 실패하면 그 항목만 되돌린다.
- 키움 호출은 트랜잭션 밖에서 한다. SHADOW executor는 로컬 계산이라 SAVEPOINT 안에서 불러도 된다(C5). LIVE executor는 범위 밖이며, 만들 때는 트랜잭션 밖 호출로 바꿔야 한다.
- **취소 확인과 재주문을 한 트랜잭션으로 묶는다.** 그래서 "취소는 됐는데 재주문 여부는 미정"인 중간 상태가 저장되지 않는다. 사이클 상태를 주문 행만으로 계산할 수 있다(7.3).
- SHADOW executor는 취소 요청을 받으면 즉시 확인한다. `UNKNOWN`과 늦은 체결은 테스트 대역 executor에서만 생긴다(LIVE 대비).
- 프로세스가 중간에 죽으면, 재시작 뒤 복구 점검(10.1)이 남은 `CANCEL_REQUESTED`의 확인부터 다시 한다.

### 7.3 매수 사이클 = 계획 1건

- 계획(결정) 하나에서 나온 BUY 주문들이 한 사이클이다. ENTRY 1건 + REPLACE 최대 3건이고, `decision_id`로 묶는다.
- 재주문 횟수는 그 계획의 REPLACE 주문 수다.
- **사이클 상태는 주문 행에서 계산한다.** 별도 플래그는 두지 않는다. `abu_decisions`는 불변이기 때문이다.
  - 열린 주문이 있으면 → 진행 중
  - 주문이 하나 이상 있고 열린 주문이 없으면 → **종료** (영구)
- 새 BUY는 두 경우에만 만들어진다.
  - `PLANNED` → `WORKING` 전이
  - 7.2의 "취소 확인 + REPLACE" 트랜잭션
- 그래서 종료된 사이클은 다시 열릴 수 없다. 7%에 닿은 뒤 가격이 내려와도 마찬가지다.
- 같은 Scanner 신호는 다음 날 다시 계획되지 않는다. 기존 `first_strict_pass`(`ALREADY_PASSED`) 규칙이 막는다.

### 7.4 종료 조건과 종료 사유 (`end_reason`)

매 tick 체결 판정 뒤에 확인한다. 위에서부터 먼저 걸리는 것을 적용한다.

| 조건 | 처리 | 사유 |
|---|---|---|
| 목표 수량 전부 체결 | 종료 | (마지막 주문 `FILLED`) |
| P ≤ K | 잔량 취소 요청. 체결분 포지션은 9장의 가상 손절로 처리 | `STOP_REACHED` |
| P ≥ S × 1.07 | 잔량 취소 요청. **영구 종료** | `CHASE_7PCT` |
| now ≥ 10:30 | 남은 주문 취소 요청 | `WINDOW_END` |
| 재주문 검사에서 위험·R 밴드·현금 실패 | 잔량 취소 요청 | `RISK_LIMIT` / `INSUFFICIENT_CASH` |
| 재주문 3회를 다 썼는데 미체결 | **10:30까지 유지**한 뒤 위의 `WINDOW_END` | `WINDOW_END` |
| 장 마감 (재시작 지연 등으로 10:30 처리를 못 한 `WORKING`) | 만료 | `EXPIRED` / `EXPIRED_UNOBSERVED` |
| 취소·체결 결과 불명확 (`CANCEL_REQUESTED` 확인 대기, `UNKNOWN`) | **종료하지 않는다.** 재주문 없이 예약을 유지하고 계속 확인한다 | — |

- 이미 체결된 수량은 정상 포지션이다(취소 대상이 아니다).
- 매수 쪽 `P ≤ K` 판정에는 급변 재확인을 하지 않는다. 매수를 멈추는 것은 보수적인 방향이기 때문이다(설계자 결정 1). 포지션 청산은 9장 규칙(재확인 포함)을 따른다.
- "신호 무효화"는 장중 재스캔이 없으므로 이렇게 판단한다.
  - 계획 시점: 기존 적격 판정(`INELIGIBLE`)
  - 장중: 위의 7%·손절가·위험 조건

### 7.5 불명확한 결과 처리 (D9)

| 상황 | 처리 |
|---|---|
| 취소를 요청했는데 확인이 없음 | `CANCEL_REQUESTED` 유지. 다음 tick에 다시 확인. 재주문·예약 해제 없음 |
| executor가 상태를 확정할 수 없다고 답함 | `UNKNOWN`. 재주문 없음, 예약 유지, `WARN` 이벤트 |
| 10:30이 지나도 미확정 | 상태와 예약을 유지하고 계속 확인. `URGENT` 알림 |
| 장 마감 뒤에도 미확정 | 만료 처리하지 않는다. **다음 계획 전체 보류**(10.6), `URGENT` |
| 미확정 주문이 나중에 체결로 확정됨 | 체결을 그대로 반영한다. 손절로 이미 사이클이 끝났으면 9.2 늦은 체결 규칙을 따른다 |

## 8. 가격·수량 규칙

### 8.1 시작 검사 (PLANNED → WORKING)

모두 만족해야 시작한다.
1. 시세 시각과 쓰기 시각이 모두 `개장 + 30분` 이전이다. 이미 구현된 재검사(`max(쓰기 시각, 수신 시각)`)를 그대로 쓴다.
2. 유효한 시세다. 기존 `validate`를 쓰고, 마감 이후 시세는 무효로 본다.
3. P > K이고 (P − K)/P ≥ 3%다. 기존 `open_check`다.
4. **P < S × 1.07이다.** 이 조건을 못 맞추면 시작하지 않고 `SKIPPED_OPEN(CHASE_7PCT)`로 영구 종료한다.
5. 가상 계좌 현금이 충분하다. 기존 `buy_cash_short`다(예약 범위 확장, 7.1).
6. 오류 보류(`ERROR_HOLD`)나 인증 장애 중이 아니고, 복구 점검(10.1)을 통과했다.

- 지정가 `L0 = floor_cent(S × 1.01)`. 기존 `sizing.limit_price`와 같다.
- 수량은 계획 수량이다. 계획 시점에 위험·Heat·비중 한도를 이미 지켰다.

### 8.2 재주문 검사 (5분 미체결 → REPRICE)

취소를 요청하기 전에 한 번 확인하고, 취소 확인 트랜잭션 직전에 같은 tick의 유효 시세로 다시 확인한다.

1. `P ≥ S × 1.07`이면 재주문하지 않고 `CHASE_7PCT`로 영구 종료한다.
2. `P ≤ K`이면 `STOP_REACHED`로 종료한다.
3. 새 지정가 `L = min(floor_cent(P × 1.01), cap7)`. 여기서 `cap7 = ceil_cent(S × 1.07) − $0.01`이다.
   - `cap7`은 `S × 1.07`보다 **작은** 가장 큰 센트 가격이다.
   - 예: S=$100이면 cap7=$106.99. P=$106.50이면 L=$106.99, P=$105.00이면 L=$106.05.
   - S × 1.07이 센트로 떨어지지 않는 경우: S=$100.005이면 S×1.07=$107.00535, cap7=$107.00 (< $107.00535).
   - 계산은 모두 `Decimal`로 하고, 비교는 반올림 전 값으로 한다.
   - 그래서 7% 이상 가격의 주문은 구조적으로 만들어지지 않는다.
4. R 밴드: `3% ≤ (L − K)/L ≤ 15%`. 벗어나면 `RISK_LIMIT`.
5. **위험 재계산 (부분체결 포함):**
   - 체결분 위험 = Σ 체결 수량 × (체결가 − K)
   - 잔량 상한 = floor((계획 위험 − 체결분 위험) / (L − K))
   - 새 수량 = min(목표 − 누적 체결, 잔량 상한)
   - 0 이하면 `RISK_LIMIT`. 계획 위험(`planned_risk`, 0.75% 기준)을 넘지 않으므로 Heat도 넘지 않는다.
5-1. **종목·섹터·Heat 한도 (C11):** 이 주문의 예약을 뺀 슬리브 상태로 다시 확인한다. 한도 안에 들어가도록 수량을 줄이고, 0이 되면 `RISK_LIMIT`.
   - 종목: (이 사이클 체결분 평가액 + 새 수량 × `unit_cost(L)`) ≤ 15% × equity
   - 섹터: (섹터 평가액·예약 + 새 수량 × `unit_cost(L)`) ≤ 35% × equity
   - Heat: (Entry Heat + 새 수량 × (L − K)) ≤ 4% × equity
6. 현금: 새 수량 × `unit_cost(L)`이 (가상 현금 − 다른 열린 BUY의 예약)을 넘으면 수량을 줄인다. 0이면 `INSUFFICIENT_CASH`.
   - 이 주문 자신의 예약은 취소 확인과 같은 트랜잭션에서 풀리므로 계산에 포함한다.
7. REPLACE 수 < 3이고 `now < 개장 + 60분`이다. 조기폐장일도 같은 기준이다.

**7% 조건과 기존 조건의 관계**
- 최초 주문: +1% 지정가가 7%보다 엄격하다(실질 상한 +1%). 다만 시작 시점 현재가 7% 검사는 따로 한다(8.1-4).
- 재주문: 7%, R ≤ 15%, 계획 위험 가운데 **가장 엄격한 것**이 실제 상한이다. 가격이 오를수록 위험 재계산이 먼저 수량을 줄이는 경우가 많다.
- B01은 이미 Scanner 추격 경고(피벗·현재가 +5% 초과)와 손절 15% 초과를 제외한다. 7%는 이와 별개인 추가 상한이다.

### 8.3 부분체결

- SHADOW 체결 모델(CUR_V1: 다음 분 이후 유효 시세 ≤ 지정가면 지정가로 전량 체결)은 **전량 체결만 만든다.** 부분체결 경로는 LIVE 대비용이고, 테스트 대역 executor로만 검증한다.
- 체결은 `abu_fills(order_id, cum_qty, qty, price, position_id)`에 누적 기록한다. `position_id`는 abu0002에서 추가하는 열이다(11장).
- 사이클의 첫 체결 때 포지션을 연다(`OPEN`, 손절가 = K). 이후 체결은 같은 `OPEN` 포지션에 수량을 더한다.
  - 표시용 진입가는 가중평균이다.
  - 손익은 체결별 `unit_cost` 합으로 계산하므로 평균의 반올림이 손익에 영향을 주지 않는다.
- 부분체결 수량도 체결 즉시 가상 손절 대상이다.
- 재주문 수량 = 목표 − 누적 체결. 8.2-5의 상한을 적용한다.

## 9. 가상 손절 (D2·D10·D11)

### 9.1 기본 규칙

- **대상:** `OPEN` 포지션.
- **시세:** 60초마다 본다. 매수 관리 중인 종목은 30초 시세를 함께 쓴다.
- **판정:**
  1. 유효 시세 `Q1 ≤ K`이고 급변이 아니면(직전 대비 25% 미만) → 기준 시세 = `Q1`.
  2. `Q1 ≤ K`인데 급변이면 → 같은 tick에서 한 번 더 조회해 `Q2`를 얻는다(기존 `stop_check`·`confirm_stop`).
     - `Q1`과 `Q2`가 일치(허용 오차 이내)하고 `Q2 ≤ K` → **기준 시세 = `Q2`**
     - 일치하고 `Q2 > K` → 청산하지 않는다
     - 불일치 → `NEEDS_REVIEW`. 가격만 감시하고 자동 해소하지 않으며, 성과 확정에서 뺀다
- **체결가 = 기준 시세(가공하지 않은 값).** `abu_fills.price`와 `exit_price`에 그대로 기록한다.
- **매도 대금 = 수량 × `unit_proceeds(기준 시세)`.** 슬리피지 10bp와 수수료·세금은 **여기서 한 번만** 적용한다.
  - rev1의 `시세 × (1 − 10bp)` 체결가는 쓰지 않는다. 이중 적용이었다.
- 갭다운이면 기준 시세(손절가보다 낮을 수 있음)로 청산한다.
- **기록:** 한 트랜잭션에서 SELL 주문(신규 kind `STOP_EXIT`, 생성과 동시에 `FILLED`) + 체결 + 현금·실현손익 + 포지션 `CLOSED(exit_reason=STOP)`를 쓴다.
- **없애는 것:** 가상 매도 주문의 50bp 지정가, 300초 재가격, 세션 3회 제한, 이월, 15:55 이후 다음 세션 이월, 마감 시점 처리.
- **보고서 고정 문구:** "가상 손절은 손절가 이하 첫 유효 시세(급변 시 재확인 시세)로 즉시 청산된다고 가정한다. 실제 S01은 지정가 매도·재가격·미체결·이월이 있어 체결 가격과 시점이 다를 수 있다."

### 9.2 부분체결 중 손절

같은 tick에서 아래 순서로, 단계마다 따로 커밋한다.

1. 진행 중인 BUY 주문 → `CANCEL_REQUESTED(STOP_REACHED)`. 사이클은 이 시점에 종료가 정해진다. 7.2에서 REPLACE는 REPRICE 사유에만 생기기 때문이다.
2. 포지션(지금까지 체결된 수량) → 9.1 규칙으로 `STOP_EXIT` 청산, `CLOSED`.
3. executor 취소 → `CANCELLED`, 또는 미확정이면 `CANCEL_REQUESTED`/`UNKNOWN` 유지(예약 유지).

**늦게 확인된 체결** (취소 확인 전 체결 보고, 또는 `UNKNOWN`이 체결로 확정된 경우)
- 체결을 빠짐없이 `abu_fills`에 기록한다(`cum_qty` 누적).
- 닫힌 포지션은 건드리지 않고 **새 로트**로 연다: 새 `abu_positions` 행(`OPEN`, 같은 K), `abu_fills.position_id` = 새 로트.
  - `abu_position_live` 유일성은 닫힌 행을 제외하므로 새 로트를 만들 수 있다.
- 새 로트는 **체결을 반영한 뒤 받은 첫 유효 시세**에서 가격과 관계없이 `STOP_EXIT`로 청산한다(`exit_reason=STOP_LATE_FILL`).
  - 사이클이 손절로 끝났기 때문에 보유를 이어 가지 않는다(설계자 결정 4).
  - 급변 재확인 규칙과 10bp 1회 적용은 9.1과 같다.
- **확정된 청산 기록은 바꾸지 않는다.** abu0002가 `CLOSED` 포지션의 UPDATE·DELETE를 막는 트리거를 추가한다. `STOP_EXIT` 주문과 체결은 기존 트리거로 이미 불변이다.
- 보고서는 같은 사이클의 로트들을 `decision_id`(주문 경유)로 묶어 함께 보여 준다.

## 10. 실행 구조 단순화

### 10.1 단일 작업자와 재시작 복구 (D6·D7)

**잠금**
- 같은 프로세스 안: 기존 `runner._LOCK`(비차단)으로 tick이 겹치지 않게 한다.
- 프로세스 사이: `<저널 경로>.lock`에 `fcntl.flock(LOCK_EX | LOCK_NB)`를 건다.
  - **잡으면 프로세스가 끝날 때까지 쥐고 있다.** tick마다 풀지 않는다. 프로세스가 죽으면 OS가 푼다.
  - 첫 SHADOW tick에서 획득을 시도한다. 실패하면 그 tick은 `BUSY`로 끝나고 다음 tick에 다시 시도한다. 그래서 기존 작업자가 죽으면 다음 프로세스가 이어받는다.
  - 잠금 파일: 0600, `O_NOFOLLOW | O_CLOEXEC`, 심볼릭 링크 거부.
  - 모드가 OFF로 바뀌어도 잠금은 놓지 않는다(단순화). OFF에서는 tick이 아무것도 하지 않는다.
- **없애는 것:** Lease(`acquire/renew/release`), fencing token(`lease_seq`, `set_fence`), 갱신 호출, Lease 상실 처리 경로 전부.
- **근거:** 살아 있는 프로세스는 flock을 잃지 않는다. 그래서 "인수된 뒤 이전 작업자가 계속 쓰는" 상황이 생기지 않는다. fencing은 그 상황을 막으려던 장치였다.
- **남는 위험:** 멈춘(hang) 프로세스는 잠금을 계속 쥔다. 그동안 자동매수는 멈춘다. "불확실하면 보류" 원칙에 맞으므로 받아들인다.
  - tick마다 남기는 heartbeat에 잠금 보유 PID·획득 시각을 넣는다.
  - 운영 문서의 외부 heartbeat 점검으로 발견한다.

**잠금 획득 직후 복구 점검 (HTTP 전송 없음)**
1. 저널 스키마가 `abu0002`이고 `PRAGMA quick_check`가 `ok`다.
2. runtime의 `api_cooldown_until`과 `api_phase`(10.3)를 읽는다. 읽지 못하면 보류한다.
3. 정합성 점검:
   - `OPEN` 포지션마다 수량 = 그 로트 BUY 체결 합 (`abu_fills.position_id` 기준. abu0001 시절 로트는 진입 주문 체결 수량과 비교).
   - 열린 BUY 주문은 (전략, 종목)마다 하나.
   - `CANCEL_REQUESTED`/`UNKNOWN` 목록을 확보한다.
4. 남은 `CANCEL_REQUESTED`의 취소 확인을 다시 실행한다. SHADOW executor는 저널만으로 판단하므로 HTTP가 필요 없다.
5. **쿨다운:** `now ≥ max(잠금 획득 시각 + 60초, api_cooldown_until)`이 될 때까지 HTTP를 보내지 않는다.
   - 기준을 프로세스 시작이 아니라 **잠금 획득 시각**으로 잡는다. 이전 작업자가 429를 받고 기록하기 전에 죽었어도 60초가 지켜진다.

- 1~3 중 무결성·정합성이 실패하면 runtime `recovery_hold`를 남긴다(`ERROR_HOLD`). 자동매수 전체를 보류하고 `URGENT`를 보낸다. 사람이 확인하고 키를 지우기 전에는 풀지 않는다(자동 해소 없음).
- DB 잠금 대기 초과로 읽지 못한 경우는 영속 보류하지 않는다. 그 tick은 HTTP 없이 끝나고 다음 tick에 다시 점검한다(C4).
- 점검을 통과하면 정상 tick이 시작된다. 쿨다운이 끝나기 전 tick은 로컬 처리만 한다.

**운영 VM 확인 항목**
- 실제 앱 systemd 유닛과 uvicorn worker 수. 저장소의 `main.py`는 단일 프로세스다.
- worker가 2개 이상이어도 flock 때문에 하나만 작업자가 된다.
- 저널은 로컬 디스크에 있어야 한다. NFS에서는 flock을 믿을 수 없다.

### 10.2 SQLite

- 쓰기는 짧은 `BEGIN IMMEDIATE` 트랜잭션만 쓴다. 대상: 주문·체결·현금·포지션·이벤트·runtime.
- `busy_timeout`을 30초에서 **2초**로 줄인다.
  - 넘으면 그 항목은 이번 tick에서 건너뛰고 `LEDGER_BUSY`로 집계한 뒤 다음 tick에 처리한다.
  - 단일 작업자이므로 다른 쓰기 주체는 Migration·수동 조회뿐이다.
- 트랜잭션 밖에서 하는 것: 키움 호출, 시세 검증, 판단 계산, 알림 전송, 보고서 문장 생성.
- `read()`의 query_only는 그대로 둔다.
- **runtime 키:**
  - 남김: `consecutive_errors`, `heartbeat`, `token_invalid`, `exchanges`, `sleeve_pending_day`, `error_dedupe`, `auth_state`, `last_report_day`
  - 신규: `api_cooldown_until`, `api_phase`, `worker`(PID·잠금 획득 시각), `recovery_hold`
  - 제거: `lease`, `lease_seq`, `api_budget`, `notify_inflight`, `closed_day`, `close_failed` (abu0002가 지운다, C9)

### 10.3 호출 제한과 미확정 전송 표지 (D7)

**간격·상한:** 전송 간격(전체·TR별 1초)과 tick 상한은 **메모리**에서만 관리한다. 단일 작업자라 충분하다. 저널 예약(`JournalBudgetState.reserve`)은 없앤다.

**`api_phase` (미확정 전송 표지)**
- tick에서 첫 HTTP를 보내기 전에 runtime `api_phase = {pid, lock_acquired_at, started_at}`를 기록한다(짧은 tx).
- tick의 모든 응답을 받거나 tick이 정상 종료되면 지운다.
- 기록에 실패하면 그 tick은 HTTP를 보내지 않는다.
- 재시작 뒤 `api_phase`가 남아 있으면 "직전 작업자가 응답을 다 받지 못했다"는 뜻이다.
  - `API_PHASE_UNCLOSED`(WARN) 이벤트를 남긴다.
  - 10.1-5의 60초 쿨다운을 적용한다. 원래 항상 적용하므로 표지는 감사와 보고용이다.
  - 표지는 새 작업자의 첫 tick이 정상 종료될 때 지운다.
- 전송 하나하나가 아니라 tick 단위로 쓴다. 그래서 각 전송 직전에는 DB 접근이 없다(설계자 결정 6).

**전송 직전 검사 순서 (메모리만)**
- 피크 시간 → 쿨다운 → tick 상한 → 간격 대기 → **대기 뒤 같은 검사를 다시** → 전송.
- `api_phase` 기록은 tick 첫 검사보다 앞에서 끝난다. 그래서 DB 대기 때문에 검사와 전송 사이가 벌어지는 일이 없다.

**429**
- 메모리 쿨다운을 건다. 같은 tick의 남은 전송을 모두 중단한다.
- 저널 `api_cooldown_until`에 기록한다(짧은 tx).
- 기록에 실패해도 이 프로세스는 메모리 쿨다운으로 지킨다. `URGENT`를 보낸다.
- 다음 작업자는 10.1-5로 지킨다.

리다이렉트 불추종, 어댑터 재시도 0, `sent`/`budget_skip` 계측은 그대로 둔다.

### 10.4 인증

- 기존 분류(8005·401·발급 실패)와 `AuthFailed` 처리를 그대로 쓴다.
- **재시도 시각 = 실패를 확인한 시각 + 60초.** tick 종료 시각이 아니다(Codex 7ea0fdc 지적).
- 토큰 세대 재사용과 "보내지 않은 발급은 기록하지 않음"도 그대로 둔다.

### 10.5 알림·보고

- **알림:** 기존 outbox(`abu_system_events`)에서 보내고, 보낸 뒤 `notified=1`로 표시한다(최소 한 번 전송).
  - 전송과 표시 사이에 죽으면 재시작 뒤 한 번 더 보낼 수 있다. 이 한계를 문서에 적는다.
  - inflight 상태는 없앤다.
- **일일 보고:** 원장에서 계산한다.
  - `last_report_day` 다음 날부터 마지막 마감 세션까지 빠진 날을 차례로 만든다.
  - 같은 날 중복은 `DAILY_REPORT` 이벤트로 막는다.
  - 그날의 다음 거래일 개장 뒤에 만든 보고는 첫 줄에 "지연 생성"을 표시하고 `INCOMPLETE`로 기록한다(C7).
  - `last_report_day`가 없으면(첫 실행·이관 직후) 마지막 마감 세션 하루만 만든다. 그 이전 날은 되돌아가 만들지 않는다.
  - 보고 실패는 다른 처리를 막지 않는다. 다음 tick에 다시 시도한다.
- **보고 항목 추가:**
  - 매수 사이클 요약: 시작 수, 재주문 수, 종료 사유별 건수, 7% 종료 건수
  - 미확정 주문 수, 늦은 체결 로트 수
  - 가상 손절 가정 문구(9.1)
- 기존 I9 지표는 그대로 둔다.

### 10.6 마감 처리와 계획 보류

- 마감 뒤 하는 일은 두 가지뿐이다: 그날 남은 `WORKING` 매수 주문 만료, 일일 보고.
  - `CANCEL_REQUESTED`/`UNKNOWN`은 만료하지 않는다(7.5).
- 매도 이월이 없으므로 "마감 트랜잭션", `CLOSE_HOLD`, `STALE_SELL`이 없어진다.
- **불변 조건:** 이전 거래일의 열린 BUY(어떤 상태든)가 남아 있거나 `ERROR_HOLD`이면 **다음 계획을 전체 보류**한다. 만료나 확인부터 다시 시도한다.
  - Codex 지적 "마감 실패 뒤 신규 계획"을 이것으로 막는다.
  - 전략 하나의 문제라도 모든 전략을 보류한다(설계자 결정 3).

## 11. 스키마 abu0002 (D8)

abu0001은 그대로 두고 새 리비전 abu0002를 추가한다.

**변경**

| 변경 | 방법 | 이유 |
|---|---|---|
| `abu_orders.state`에 `CANCEL_REQUESTED`, `UNKNOWN` 추가 | 테이블 재작성 | 7장 상태 머신 |
| `abu_orders.kind`에 `STOP_EXIT` 추가 | 테이블 재작성 | 9장 가상 청산 기록 |
| 열린 주문 UNIQUE 인덱스 범위: `PLANNED, WORKING, CANCEL_REQUESTED, UNKNOWN` | 재작성 때 다시 만듦 | 확인 전 새 주문 금지 |
| 종료 상태 불변 트리거의 "열린 상태" 목록을 같은 범위로 | 재작성 때 다시 만듦 | 위와 일치 |
| `abu_fills.position_id INTEGER REFERENCES abu_positions(id)` (NULL 허용) | `ALTER TABLE ADD COLUMN` | 로트별 체결 연결(8.3·9.2). 기존 행은 NULL |
| `abu_positions_closed_no_update` / `_no_delete` 트리거 (`OLD.state='CLOSED'`) | `CREATE TRIGGER` | 확정된 청산 기록 불변(9.2) |

**거부 조건** (`upgrade_journal` 안에서 같은 `BEGIN IMMEDIATE` 시작 직후 검사. 하나라도 걸리면 아무것도 바꾸지 않고 종료 코드와 사유를 출력)

| 조건 | 사유 코드 |
|---|---|
| `side='SELL'`이고 `state IN ('PLANNED','WORKING')`인 주문 | `OPEN_SELL_ORDERS` |
| `abu_positions.state='EXITING'` | `INCOMPATIBLE_POSITION_EXITING` |
| `CLOSED`가 아닌데 `session_replace_count > 0` 또는 `carry_over_count > 0`인 포지션 | `INCOMPATIBLE_POSITION_SELL_HISTORY` |
| `side='BUY'`이고 `state='WORKING'`인 주문 (구 모델로 진행 중) | `OPEN_BUY_WORKING` |
| runtime `close_failed`가 있음 (구 마감 미완료) | `CLOSE_INCOMPLETE` |

- `PLANNED` BUY는 허용한다. 계획 규칙이 같아서 새 상태 머신이 그대로 시작할 수 있다(설계자 결정 7).
- `OPEN`·`NEEDS_REVIEW` 포지션도 허용한다. 새 가상 손절이 그대로 이어받는다.
- 운영 절차: 모드 OFF 상태, 장 마감 처리가 끝난 뒤 실행한다. 거부되면 원인을 해소하고 다시 실행한다. 강제 옵션은 두지 않는다.

**재작성 절차** (SQLite 표준 12단계)
1. `PRAGMA foreign_keys=OFF`. SQLite는 트랜잭션 안에서 이 값을 바꿀 수 없으므로, 저널 전용 Alembic `env.py`가 연결을 열 때 설정한다(C1).
2. `BEGIN IMMEDIATE`, 거부 조건 검사, 쓰지 않는 runtime 키 삭제(C9).
3. 보존 해시 계산 (아래).
4. 새 `abu_orders` 생성 → 모든 행을 **id 그대로** 복사 → 기존 테이블 삭제 → 이름 변경 → 인덱스·트리거 재생성.
5. `abu_fills` 열 추가, 포지션 트리거 생성.
6. `PRAGMA foreign_key_check`가 비어 있고 `PRAGMA integrity_check`가 `ok`여야 한다(C12).
7. 보존 해시 재계산, 일치 확인.
8. 버전을 `abu0002`로 기록하고 `COMMIT`. 어느 단계든 실패하면 `ROLLBACK`.
9. 연결을 닫는다. 런타임 연결(`Store.connect`)은 늘 `foreign_keys=ON`으로 연다.

**보존 검증 (완료 거래·과거 손익)**
- 대상: `abu_orders` 전체 행(모든 열), `abu_fills`(기존 열), `abu_positions`, `abu_sleeves`(`cash`, `realized_pnl`), `abu_daily_perf`, `abu_order_events`.
- 이관 전후 테이블별 행 수와 정렬된 행 내용의 SHA-256이 같아야 한다.
- 다르면 롤백한다.
- 복사는 INSERT라서 기존 UPDATE 불변 트리거에 걸리지 않는다. 이관 뒤 같은 트리거를 다시 만든다.

**그 밖에**
- 런타임이 기대하는 버전은 `abu0002`다. abu0001 저널은 `SCHEMA_NOT_READY`로 건너뛰고 Migration을 요구한다.
- Migration 스크립트의 검사(FK·무결성·권한·링크·공유 DB 거부)를 **`upgrade_journal` 안으로 옮긴다.** 직접 호출해도 같은 검사를 거친다(Codex 지적).
- 더 쓰지 않는 열·값(`positions.session_replace_count`, `carry_over_count`, 상태 `EXITING`, kind `ORIGINAL`/`CARRY_OVER`)은 과거 기록 보존을 위해 CHECK에 남긴다. 새 코드는 쓰지 않는다.

## 12. 모듈별 변경

| 모듈 | 처리 |
|---|---|
| `signals.py`, `strategy.py`, `settings.py`(RISK·STRATEGIES·COSTS) | 그대로 |
| `sizing.py` | `sleeve_state` 예약 범위에 `CANCEL_REQUESTED`/`UNKNOWN` 포함. 나머지 그대로 |
| `market.py` (시세·스냅샷·거래소·인증 감지) | 그대로 |
| `fill_model.py` | `buy_fill` 그대로, `sell_fill` 제거 |
| `decision.py` | `cap7`, `reprice_limit`, `reprice_qty`(위험·현금 재계산), `chase_hit` 추가. `exit_limit` 제거. `stop_check`/`confirm_stop`은 기준 시세를 돌려주게 정리 |
| `executor.py` | `submit`/`observe`에 `cancel(order) → CANCELLED / PENDING / UNKNOWN / FILLED(qty)` 추가. SHADOW는 즉시 CANCELLED |
| `ledger.py` | `request_cancel`, `confirm_cancel_and_replace`(한 tx), 부분체결 누적·로트 연결, `stop_exit`(10bp 1회), 늦은 체결 로트 추가. `trigger_stop`·`defer_stop`·`reprice_sell`·`record_sell_fill`·`carry_over`·`_new_sell` 제거 |
| `engine.py` | 매수 상태 머신(시작 30분·관리 60분), 불명확 결과 처리, 가상 손절 단순화, 마감 처리 축소, 계획 보류 조건, Lease·fencing 제거, 보고 재생성 |
| `worker.py` (신규) | 수명 단위 flock(`WorkerLock`), 복구 점검의 정합성 검사(`consistency_problems`) |
| `store.py` | `busy_timeout` 2초. Lease·fence 제거 |
| `limiter.py` | 메모리 간격만, `api_cooldown_until` 영속, 잠금 획득 후 60초 대기. `JournalBudgetState` 제거 |
| `runner.py` | 잠금 획득·보유, 복구 점검 호출, 예산 생성 방식 정리 |
| `report.py` | 매수 사이클 요약, 미확정·늦은 체결, 가상 손절 가정 문구, 빠진 날 재생성 |
| `schema.py`·`journal_migrations` | abu0002(거부 조건·보존 검증 포함), 검사를 `upgrade_journal`로 이동 |
| `scheduler.py` | 변경 없음 |
| S01·Scanner·키움 공통 모듈 | **변경 없음** |

규모 추정: 제품 코드 약 700~900줄 변경(삭제가 더 많음). 테스트 318개 가운데 약 2/3 유지, 약 1/3 교체·삭제, 신규 약 55개.

## 13. 예상 API 호출량 (예: 매수 5종목, 가상 포지션 10개)

| 구분 | 현재 | 단순화 후 |
|---|---|---|
| 매수 종목 | 미체결이면 마감까지 60초마다: 약 1,950회/일 | 개장~10:30 동안 30초마다: 약 600회/일 |
| 가상 손절 | 60초마다: 약 3,900회/일 | 같음 (급변 재확인은 드묾) |
| 장 마감 후 | 스냅샷 3회 + 새 종목 거래소 확정 3회/종목 | 같음 |
| 합계 | 약 5,850회/일 | **약 4,500회/일 (−23%)**, tick당 최대 약 10회 |

- 매수가 끝난 종목은 바로 조회 대상에서 빠진다. 미확정 주문은 SHADOW에서 조회를 늘리지 않는다(executor 로컬).
- 같은 종목을 여러 전략이 가져도 tick당 시세는 1회다(기존 공유 유지).
- KST 09:00~10:00은 뉴욕 19:00~20:00(서머타임 20:00~21:00)이라 장중이 아니다. 피크 금지는 장 마감 후 계획 호출에만 영향을 준다.

## 14. S01과의 관계

- SHADOW는 S01 저널·계좌·코드를 쓰지 않는다. S01 모듈은 import만 한다: 시세 검증, 달력, 조회 브로커(`allow_orders=False`).
- **LIVE 연계 (범위 밖, 지금은 설계 메모만):**
  - S01에 등록하는 정보: 체결 수량·체결가·Scanner 최초 손절가·신호 ID·주문 ID. 신호 ID로 중복 등록을 막는다.
  - 부분체결은 첫 체결 때 등록하고, 잔량이 체결되면 수량을 갱신한다.
  - 손절 뒤 늦은 체결(9.2)은 S01에 즉시 매도로 넘겨야 한다.
  - 모두 별도 승인이 필요하다.
- **API 경합은 그대로 남는다.** 공통 승인기 없이는 S01 우선권을 입증할 수 없으므로 SHADOW 활성화는 보류한다.

## 15. Codex 7ea0fdc 발견 사항 처리

| 발견 사항 | 분류 | 처리 | 입증 테스트 |
|---|---|---|---|
| SQLite 잠금 대기 뒤 금지 시간 전송 | 2 | 전송 경로에서 DB 예약을 없앤다. `api_phase`는 tick 첫 검사 전에 기록한다. 간격 대기 뒤 금지 시간을 다시 검사한다 | 08:59:59 대기 → 09:00 전송 없음 / 개별 전송 경로에 DB 호출 없음 |
| 전송 간격 위반 | 2 | 메모리 간격(단일 작업자) + 잠금 획득 후 60초 대기 | 연속 전송 간격 1초 이상 / 작업자 교대 직후 전송 없음 |
| 429 기록 실패 뒤 작업자 교대 | 2 + 1 | 수명 단위 잠금이라 살아 있는 작업자는 교대되지 않는다. 기록에 실패하면 메모리 쿨다운 + URGENT. 새 작업자는 획득 후 60초 대기 | 기록 실패 주입 → 60초 안 전송 0 / 새 프로세스 → 획득 후 60초 안 전송 0 |
| 만료된 Lease 갱신 | 2 | Lease를 없애고 수명 단위 flock으로 바꾼다 | 다른 프로세스가 잠금을 쥐면 BUSY / 쥔 프로세스가 죽으면 다음 프로세스가 획득 / tick 사이에 잠금이 풀리지 않음 |
| 마감 실패 뒤 신규 매수 계획 | 2 + 1 | 매도 이월을 없애고 "이전 거래일 열린 BUY 또는 ERROR_HOLD이면 계획 전체 보류" | 만료 실패 주입 → 다음 계획 없음, 재시도 뒤 계획 / 미확정 주문이 남으면 계획 없음 |
| 보고서 누락 복구 | 1 (단순화) | 원장 기반. `last_report_day`부터 빠진 날을 다시 만든다 | 보고 실패·다운타임 뒤 빠진 날 모두 생성, 중복 없음 |
| 인증 재시도 시각 | 1 | 실패 확인 시각 + 60초 | 늦게 끝난 tick에서도 재시도 시각이 실패 시각 기준 |
| Migration 직접 호출 시 검증 우회 | 1 | 검사를 `upgrade_journal` 안으로 옮긴다 | `upgrade_journal`을 직접 불러도 FK 위반·권한·링크·거부 조건에서 거부 |

분류: 1 = 단순화 구조에서도 수정, 2 = 구조를 바꿔 원인 제거, 3 = 기능 제거.
- 분류 2는 원인 장치를 없앤 뒤 **같은 안전 요구사항**을 별도 테스트로 입증한다.
- 157ffad 재현 테스트(`test_auto_buy_us_review2.py`) 가운데 Lease·fencing·가상 매도 이월 전용 테스트는 같은 요구사항을 확인하는 flock·단순 손절 테스트로 바꾼다. 어떤 테스트를 무엇으로 바꿨는지 목록을 남긴다.

## 16. 테스트 범위

1. **매수 상태 머신**
   - 시작 30분 경계: 지연 응답, DST, 조기폐장
   - 5분 재주문, REPLACE 최대 3회, 마지막 주문 10:30까지 유지, 10:30 종료
   - 취소 확인 전에 새 주문 없음
   - 취소 확인 + REPLACE가 한 트랜잭션 (중간 실패를 주입하면 둘 다 없음)
   - 취소는 확인됐는데 같은 tick 시세가 없으면 `CANCEL_REQUESTED` 유지
   - `CANCEL_REQUESTED`/`UNKNOWN` 상태에서 재시작
2. **불명확 결과 (D9)**
   - 미확정 상태에서 재주문 없음, 예약 현금·위험 유지(다른 계획의 수량이 줄어듦)
   - 10:30·장 마감 이후에도 유지, URGENT
   - 다음 계획 전체 보류
   - 나중에 체결로 확정되면 반영
3. **7% (D4)**
   - S=$100: $106.99 허용, $107·$108이면 종료
   - S×1.07이 센트로 안 떨어지는 경우의 cap7
   - 최초 시작에서 P ≥ 1.07S → `SKIPPED_OPEN(CHASE_7PCT)`
   - 진행 중·재주문 검사·취소 확인 직전 재검사에서 7% → 영구 종료
   - 7% 뒤 가격이 내려와도 재개하지 않음 (사이클 계산이 종료)
   - 이미 체결된 수량은 유지
4. **부분체결 (대역 executor)**
   - 잔량만 재주문
   - 위험 재계산으로 수량 축소, 0이면 종료
   - 가중평균 진입가, 손익은 체결별 원가 합
5. **가상 손절 (D10)**
   - 첫 유효 시세 ≤ K에서 청산
   - 체결가 = 기준 시세, 대금 = `unit_proceeds` (10bp가 한 번만 적용됐는지 금액으로 검증)
   - 급변 재확인 성공 → 기준 = 두 번째 시세 / Q2 > K → 청산 없음 / 불일치 → `NEEDS_REVIEW`
   - 갭다운 시 시세 가격
6. **부분체결 중 손절 (D11)**
   - 잔량 취소 요청 + 사이클 종료 + 체결분 청산
   - 취소 확인 전 늦은 체결 → 새 로트, `STOP_LATE_FILL` 청산
   - `UNKNOWN` → 체결 확정 → 새 로트 청산
   - `CLOSED` 포지션 UPDATE·DELETE는 트리거가 거부
   - 체결 누락 없음 (Σ 체결 = Σ 로트 수량)
7. **단일 작업자 (D6·D7)**
   - 다른 프로세스(subprocess)가 잠금을 쥐면 BUSY
   - 여러 tick 동안 잠금 유지
   - 쥔 프로세스가 죽으면 해제되고 다음 프로세스가 획득
   - 획득 후 60초 동안 HTTP 0, `api_cooldown_until`이 더 길면 그때까지
   - `api_phase`가 남은 채 재시작 → WARN + 쿨다운
   - 복구 점검 실패(정합성 불일치 주입) → `ERROR_HOLD`, HTTP 0
   - 같은 프로세스 중복 tick 방지
8. **호출 제한**
   - 피크 경계, 간격, tick 상한
   - 429 영속, 기록 실패
   - 리다이렉트·재시도 0, 개별 전송 경로에 DB 호출 없음
9. **인증:** 기존 테스트 + 재시도 시각 기준.
10. **Migration (D8)**
    - abu0001 → abu0002, 보존 해시 일치
    - 거부 조건 5종 각각 거부, 저널은 바뀌지 않음
    - `PLANNED` BUY·`OPEN`·`NEEDS_REVIEW`는 허용
    - CHECK·인덱스·트리거 재생성, FK 검사
    - 해시 불일치 주입 → 롤백
    - 직접 호출 검사, OFF면 파일 생성 안 함
11. **회귀**
    - 신호·전략·수량·I9 보고
    - SHADOW 주문 TR 미호출, OFF 격리
    - S01 테스트 전체(895)
    - 프로젝트 전체 pytest (Python 3.11.18, pandas 1.5.3)

## 17. 설계자 결정 (2026-11-30 사용자 승인)

요구사항에 정해져 있지 않아 설계자가 정했고, 사용자가 모두 승인했다(0.1장 7항).

1. **매수 쪽 `P ≤ K` 판정에는 급변 재확인을 하지 않는다.** 매수 중단은 보수적 방향이다. 포지션 청산에는 재확인을 한다.
2. **REPLACE는 취소 확인과 같은 tick의 유효 시세로 다시 검사해서 만든다.** 시세가 없으면 `CANCEL_REQUESTED`로 두고 다음 tick에 다시 한다.
3. **미확정 주문·이전 거래일 열린 BUY·`ERROR_HOLD`가 있으면 모든 전략의 다음 계획을 보류한다.** 전략별로 따로 보류하지 않는다.
4. **늦은 체결 로트는 가격과 관계없이 다음 첫 유효 시세에 청산한다**(`STOP_LATE_FILL`). 손절로 끝난 사이클은 보유를 이어 가지 않는다.
5. **잠금은 첫 SHADOW tick에서 잡고, 프로세스가 끝날 때까지 쥔다.** OFF로 바뀌어도 놓지 않는다. 60초 쿨다운은 잠금 획득 시각부터 센다.
6. **미확정 전송 표지(`api_phase`)는 tick 단위로 쓴다.** 전송 하나하나마다 쓰지 않는다. 그래서 각 전송 직전에는 DB 접근이 없다.
7. **Migration은 `WORKING` BUY도 거부하고, `PLANNED` BUY는 허용한다.**
8. **알림 inflight 상태를 없앤다.** 크래시 직후 중복 알림이 갈 수 있다는 점은 문서에 적는다.
9. **15:45 중단 시각은 두지 않는다**(매수 활동이 10:30에 끝남).
10. **쓰지 않게 된 열·값은 abu0002에서 지우지 않는다**(과거 기록 보존, 재작성 범위 최소화).

## 18. 작업 제한 (이번 단계)

- 설계는 확정됐고 구현 계획을 썼다. 제품 코드 수정과 Commit·Push는 구현 시작을 승인받은 뒤에 한다. 이 문서와 구현 계획은 첫 구현 커밋과 함께 커밋한다.
- 승인되지 않은 것:
  - main Merge
  - Force Push
  - PR #14 Close
  - S01·Scanner·키움 공통 모듈 수정
  - 공통 승인기 구현
  - 운영 VM 변경, 운영 Migration
  - 실제 키움 호출·주문
  - SHADOW 활성화, LIVE

## 부록 A. 테스트 교체 목록

구현(작업 1~11)에서 삭제·변경한 기존 테스트의 실제 결과다. 원칙: 안전성 테스트를 통과시키려고 삭제·완화하지 않는다. 대상 기능이 제거돼 무효가 된 테스트는 사유와 같은 안전 요구사항을 확인하는 대체 테스트를 적는다. Lease 테스트는 전부 flock 단독 소유(다중 프로세스 경쟁)와 프로세스 종료·복구 테스트로 대체했다. 출처는 작업별 보고서(`.superpowers/sdd/2026-11-30-auto-buy-simplification/task-N-report.md`).

### A.1 Lease·fencing·저널 호출 예약 (작업 3)

| 기존 테스트 | 처리 | 사유 | 대체 안전성 테스트 |
|---|---|---|---|
| store `test_lease_exclusive` | 삭제 | Lease API 제거 | worker `test_lock_held_across_calls_and_second_instance_busy`, `test_lock_multi_process_contention_single_winner`, restart `test_second_lock_same_process_is_busy` |
| store `test_renew_after_takeover_raises` | 삭제 | 갱신·인수 개념 없음(살아 있는 프로세스는 flock을 잃지 않음) | worker `test_lock_busy_across_processes_and_released_on_death`, restart `test_lock_kept_between_ticks_and_in_off_mode` |
| store `test_renew_expired_raises` | 삭제 | 만료 개념 없음 | worker `test_lock_released_when_holder_sigkilled_by_pid_and_fresh_process_acquires`, restart `test_sigkilled_worker_mid_tick_next_process_recovers` |
| store `test_release_only_owner` | 삭제 | 해제 API 없음(종료 시 OS가 해제) | worker `test_lock_busy_across_processes_and_released_on_death`, restart `test_sigkilled_…` |
| engine `test_two_engines_same_tick_no_duplicates` | 교체 | `LEASE_BUSY` → `BUSY` | restart `test_second_lock_same_process_is_busy` (BUY 중복 없음·WORKING 전이 중복 없음·`abu_fills == []`, tick 사이 잠금 유지) |
| engine `test_lease_lost_stops_writes`, `…_during_exchange_resolution_writes_nothing`, `…_before_finish_skips_finish_writes` | 삭제 | 살아 있는 작업자는 잠금을 잃지 않음. 잠금 파일 교체는 별도 차단 | restart `test_lock_file_replaced_after_acquire_is_refused` (HTTP 0·저널 sha256 불변), `test_lock_refused_symlink_makes_no_call_and_no_write` |
| engine `test_unexpected_exception_records_tick_error_and_releases_lease` | 이름 변경, lease 단언 삭제 | lease 없음 | `TICK_ERROR` URGENT·heartbeat 단언 유지 |
| engine `test_save_plans_integrity_error_…` | `lease is None` → `api_phase is None` | lease 없음 | 마무리 쓰기 완료를 `api_phase` 삭제로 확인 |
| engine `test_restart_gap_marks_unobserved` | lease 만료 흉내 → `lock.close()` + 새 `WorkerLock` | 재시작 표현 변경 | 원래 단언(EXPIRED_UNOBSERVED) 그대로 |
| engine `test_token_invalid_forces_next_build`, `test_read_access_block_is_warn_and_deduped` | `owner="A"` → `lock=env.lock` | 생성자 변경 | 단언 그대로 |
| review2 `test_p1_lease_takeover_between_renew_and_write_commits_nothing` | 삭제 | 갱신과 쓰기 사이 인수 불가(수명 flock) | worker `test_lock_busy_across_processes_and_released_on_death`, restart `test_lock_file_replaced_after_acquire_is_refused` |
| review2 `test_p1_fenced_tx_rejects_after_takeover_and_rolls_back`, `…_when_lease_expires_during_tx` | 삭제 | fencing·만료 제거 | 위와 같음 + `test_lock_multi_process_contention_single_winner` |
| review2 `test_p1_same_owner_name_old_incarnation_is_fenced` | 삭제 | 이전 인스턴스는 죽어야 잠금이 풀린다 | restart `test_sigkilled_…`, `test_new_process_after_unrecorded_429_waits_from_lock` |
| review2 `test_p1_fencing_token_monotonic_across_release`, `test_p1_fencing_under_concurrent_workers` | 삭제 | token 없음, 단일 승자 보장으로 대체 | worker `test_lock_multi_process_contention_single_winner` |
| review2 `test_p1_notify_stops_when_lease_lost_and_keeps_event_pending` | 삭제 | lease 상실 경로 없음 | engine `test_notifier_failure_keeps_event_pending`, 작업 10 `test_notify_marks_after_send_and_retries_on_failure` |
| review2 `test_p1_notify_inflight_resend_is_marked_possible_duplicate` | 삭제 | 알림 전송 중 표지 제거(설계자 결정 8) | 작업 10 `test_notify_marks_after_send_and_retries_on_failure`, `test_notify_send_ok_but_mark_fails_resends_next_tick` (최소 한 번 전송, 보낸 뒤에만 `notified=1`) |
| review2 `_journal_budget`, `test_p1_429_cooldown_survives_new_budget_and_process` | 삭제 | 저널 예약 제거 | restart `test_new_process_after_unrecorded_429_waits_from_lock`, `test_persisted_cooldown_longer_than_startup_wins`, `test_429_persist_failure_keeps_memory_cooldown_and_urgent` |
| review2 `test_p1_spacing_holds_across_workers` | 삭제 | 간격은 메모리(단일 작업자). 교대 직후는 60초 쿨다운이 더 강하게 막음 | restart `test_new_process_after_unrecorded_429_waits_from_lock`, `test_sigkilled_…`, `test_no_http_for_60s_after_lock` |
| review2 `test_p1_unreadable_persistent_state_holds_sending` | 삭제 | 전송 경로에 영속 상태 없음. 복구 점검을 못 읽으면 HTTP 0 | restart `test_recovery_unreadable_runtime_holds`(2건), `test_recovery_db_busy_retries_without_hold`, `test_api_phase_write_failure_sends_nothing` |
| review2 `test_p1_engine_persists_cooldown_after_429` | 변경 | `api_budget` → `api_cooldown_until`(=9:31+60초) | 같은 테스트(+ `api_budget` 미생성 단언) |
| report `test_engine_notify_sends_daily_report_once` | `acquire_lease` 줄 삭제 → 작업 10에서 실제 `session_reporter`+`_catch_up_reports` 경로로 재작성 | lease 없음 | DAILY_REPORT 생성·1회 전송·INFO 미전송 |

유지: `test_p1_read_connection_is_query_only`, `test_p1_peak_boundary_rechecked_after_spacing_wait`, 리다이렉트·재시도 0·`budget_skip` 테스트.

### A.2 가상 매도·이월·마감 (작업 8, 10)

| 기존 테스트 | 처리 | 사유 | 대체 안전성 테스트 |
|---|---|---|---|
| engine `test_cutoff_trigger_carries_to_next_session` | 삭제 | 컷오프 이월 제거 | `test_stop_exit_at_first_quote_below_stop`, `test_early_close_day_expires_at_1300` |
| engine `test_sell_reprice_after_replace_interval` | 삭제 | 매도 재가격 제거 | `test_stop_exit_at_first_quote_below_stop`, `test_no_sell_orders_except_stop_exit` |
| engine `test_full_day_fill_and_stop` | 단언 변경 | EXITING·90.54 → 즉시 CLOSED·91.00, SELL `STOP_EXIT` FILLED, 현금은 `unit_proceeds(91.00)`로 10bp 1회. 작업 7: 재주문 체결로 9:36·9:38 tick 추가, 체결 9건. 작업 10: 보고 `["2026-11-23","2026-11-24"]` | 현금 정확 일치, 이벤트 seq 연속 등 강화 |
| engine `test_gap_down_does_not_assume_stop_price` | 단언 변경 | 손절가 79.60 대신 갭다운 시세 80.00으로 그 tick 청산 | `test_gap_down_uses_quote_price` |
| engine `test_quote_jump_is_confirmed_in_same_tick` | 단언 변경 | 청산 기준 = 두 번째 시세 | `test_jump_confirm_success_uses_second_quote` |
| engine `test_early_close_day_expires_at_1300`, `test_quote_received_after_close_is_invalid_and_not_used` | 단언·시나리오 변경 | 컷오프 보류 제거. 후자는 마감 뒤 시세(K 아래)를 썼다면 STOP_EXIT가 생겼을 시나리오로 바꿔 SELL 0 확인 | 같은 테스트(`STOP_AFTER_CUTOFF` 0건) |
| ledger `test_sell_fill_closes_and_realizes` | 삭제 | `record_sell_fill` 제거 | 작업 6 `test_stop_exit_raw_price_and_single_slippage` |
| ledger `test_stop_trigger_and_fill_events_sequence` | 삭제 | `trigger_stop`/`reprice_sell` 제거 | `test_stop_exit_order_is_filled_and_immutable` |
| ledger `test_carry_over_limit_review`, `test_needs_review_cancels_working_sell` | 삭제 | 이월·SELL 취소 루프 제거 | `test_needs_review_open_only`, 작업 6 원장 테스트 |
| ledger `test_trigger_stop_kind_rules` | 삭제 | `trigger_stop` 제거 | `test_same_lot_cannot_be_exited_twice`, `test_double_exit_keeps_realized_pnl_and_cash` |
| decision `test_exit_limit` | 삭제 | `exit_limit` 제거(기능 제거) | 체결가는 `test_stop_exit_raw_price_and_single_slippage` |
| executor `test_sell_needs_newer_as_of` | 삭제 | `sell_fill` 제거 | `test_shadow_executor_never_observes_sell_orders` |
| executor `test_invalid_quote_never_fills`, `test_shadow_observe`, `test_shadow_cancel_and_partial_qty` | SELL 관찰 줄 삭제 | 매도 분기 제거, BUY 단언 유지 | 위와 같음 |
| review2 P1-2 전부(`_working_original_sell`, `test_p1_carry_over_failure_*`, `test_p1_close_retry_*`, `test_p1_prior_day_sell_*`, `test_p1_multi_day_downtime_*`, `test_p1_close_failure_holds_tick_*`, `test_p1_early_close_friday_*`) | 삭제 | 가상 매도·이월·마감 트랜잭션 제거 | 손절은 `test_auto_buy_us_stop.py`. "마감 실패 뒤 신규 계획 없음"은 작업 10 `test_expire_failure_then_retry_plans_once`, `test_plan_held_while_prior_buy_unresolved`, `test_plan_held_on_recovery_hold` |
| review2 `test_p2_jump_reconfirm_success_still_triggers_stop` | 단언 변경 | EXITING → CLOSED + STOP_EXIT FILLED(60) | 같은 테스트 |

### A.3 매수 상태 머신·원장·보고·스키마 (작업 1, 4, 5, 7, 9, 10)

| 기존 테스트 | 처리 | 사유 | 대체·유지되는 안전성 단언 |
|---|---|---|---|
| schema `test_constants`, `test_upgrade_creates_expected_tables`, `test_upgrade_rerun_idempotent` | 기대 버전 `abu0002`, `structure_diff(version=…)` | 리비전 추가 | 구조·멱등 단언 그대로 + `test_auto_buy_us_schema_v2.py` 25건 |
| schema `test_immutable_tables…`, `test_foreign_keys` | 위치 지정 INSERT → 열 이름 지정 | `abu_fills` 9열 | 단언 동일 |
| schema `test_migrate_script_verify_failure_exit4` | monkeypatch 시그니처(`version=`) | `expected_objects`가 버전 인자를 받음 | 종료 코드 4 단언 동일 |
| executor `test_shadow_submit_virtual_ref`, `test_shadow_cancel_returns_broker_ref` | `test_shadow_cancel_and_partial_qty`로 교체 | `cancel()`이 `CancelResult`를 돌려줌 | 취소 결과·누적 수량 단언. 작업 7에서 `qty==6`→`10`(누적) + `test_cumulative_fill_report_is_applied_once` |
| ledger `test_buy_fill_atomic` | `StaleState`로 기대 변경 | 다른 사이클의 열린 포지션을 유니크 인덱스 전에 거부 | 롤백 단언 그대로, `test_second_partial_fill_failure_after_writes_rolls_back_all` 추가 |
| ledger `test_buy_fill_negative_cash_rejected` | 체결 수량을 전체 수량으로 | 부분체결 가산 허용 뒤에도 현금 검사가 대상이 되도록 | 현금 부족 거부 단언 유지 |
| ledger `test_double_fill_rejected`, `test_cash_math`, `test_buy_order_events_sequence` | `record_buy_fill` 새 시그니처 | 시그니처 변경 | 단언 동일 |
| engine `test_expired_vs_unobserved` | never_fill 시나리오로 변경(10:30 `WINDOW_END`) | 미체결은 10:30에 끝난다 | 원래 "EXPIRED / EXPIRED_UNOBSERVED" 단언은 `test_missed_window_end_expires_by_observation_gap`로 이전 |
| engine `test_early_close_day_expires_at_1300`, `test_restart_gap_marks_unobserved`, `test_regular_loop_stops_at_close` | 시나리오 조정 | 관리 창 10:30, 마감 만료는 안전망 | 관측 공백→UNOBSERVED, "마감 중 조회 루프 중단" 단언 유지 |
| report `test_engine_notify_sends_daily_report_once` | 재작성 | 수동 이벤트 → 실제 보고 경로 | 1회 전송·INFO 미전송 |
| report `test_fill_rate_excludes_unobserved`, `test_entries_40_*` | 변경 없음 | 주문·포지션이 각각 별도 사이클이라 사이클 기준에서도 동일 | — |
| restart / Env 보고 대역 | `late` 인자 추가 | 보고 시그니처 | 동작 변경 없음 |
| engine `test_plan_held_on_recovery_hold_and_error_hold` | ERROR_HOLD 단언 제거 → 분리 | 연속 오류 보류는 계획 보류가 아님(교착 방지) | `test_plan_held_on_recovery_hold`, `test_consecutive_error_hold_does_not_hold_plan_and_clears_on_first_quote` |
| docs `test_doc_codex_157ffad_fixes` | `test_doc_simplified_structure`로 교체 | 제거된 메커니즘(Lease fencing·`CLOSE_FAILED`/`CLOSE_HOLD`·`STALE_SELL_ORDER`·`api_budget`·`require_state`·`carry_over_count` 문장)을 설명하는 needle 삭제, 이들은 부재 단언으로 반전 | 유효한 needle(`max(쓰기 시각, 시세 수신 시각)`, `08:59:59`, 리다이렉트, `sent`, `AuthFailed`, `AUTH_RECOVERED`, `foreign_key_check`, `O_NOFOLLOW`, 최소 한 번 전송, API 우선권 링크) 유지 + 새 구조 needle |

안전성 테스트를 완화한 곳은 없다. 삭제된 테스트의 요구사항(단일 소유, 프로세스 사망 복구, 마감 실패 뒤 계획 보류, 알림 재전송, 429·복구 호출 제한)은 위 대체 테스트가 직접 확인한다.
