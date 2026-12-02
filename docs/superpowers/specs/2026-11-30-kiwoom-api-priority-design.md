# 키움 account1 API 호출 우선권 설계 (S01 우선, 자동매수 SHADOW 후순위)

- 작성: 2026-11-30, PR #16 (Codex 157ffad 리뷰 후속 Part B)
- 상태: **설계·격리 모의 검증만**. 기존 S01·Scanner·키움 공통 모듈은 바꾸지 않았다. 실제 구현은 별도 사용자 승인 뒤.
- 모의 검증: `tests/api_priority_sim.py`, `tests/test_auto_buy_us_api_priority_sim.py` (실제 키움 호출 없음)

## 1. 결론

- **S01을 바꾸지 않고는 S01 우선권을 입증할 수 없다.** S01은 자체 호출 간격 제한이 없다. 키움 한도는 App Key 단위로 공유된다. 그래서 SHADOW가 무엇을 하든 마지막 순간의 겹침(SHADOW 요청이 이미 나간 직후 S01 tick 시작)을 막을 수 없다.
- 권장안은 **B. App Key 단위 공통 호출 승인기**다. 모든 account1 전송이 전송 직전에 승인기를 거치고, 우선순위는 S01 매도·필수 조회 > S01 시세 감시 > 사용자 주문·화면 > SHADOW 순이다.
- **SHADOW 활성화 선행 조건으로 B를 제안한다.** 그 전까지는 이번 PR의 자체 제한(전송 단위·영속 쿨다운)만 보장되고, 전체 시스템 안정성은 보장되지 않는다.

## 2. 현재 호출 구조 (최신 main 71a14a3 + PR #16)

### 2.1 프로세스와 App Key

- 운영 프로세스는 하나다: FastAPI(`web/app.py`) + APScheduler(`scheduler.py`). 작업들은 스케줄러 스레드 풀에서 **동시에** 돈다.
- MCP 서버(`integrations/*`)는 별도 프로세스지만 키움을 직접 부르지 않는다. 앱 HTTP API를 읽는다(`scanner_mcp`는 `127.0.0.1:8000`).
- `scripts/*`의 조사·모의 주문 스크립트는 수동 실행 시 **별도 프로세스**가 되어 토큰 캐시를 공유하지 않는다.
- App Key는 계좌 프로필별로 따로 있다(`KiwoomConfig.from_profile`: account1/account2/account4).
- 이 문서는 **account1 App Key**를 공유하는 경로만 다룬다.

### 2.2 account1 호출 경로

| 경로 | 모듈 | 호출 | 주기·트리거 | 자체 간격 제한 | 내부 재시도 | 토큰 |
|---|---|---|---|---|---|---|
| S01 시세 감시 | `trading/auto_stop/engine.py`, `brokers.LiveStopSellBroker.quote` | `usa20101` | 30초 tick, 종목별 60초 슬롯 | 없음 (조회 시간 예산 20초만) | 429 2/4/8초(예산 안), 일반 감시는 429 즉시 실패 | `runner.live_reader` → `get_token_entry(reason=auto_stop_tick, gate, lock_timeout)` |
| S01 회복 조회 | `engine._incident_probe` | `usa20101` | 60초(429 반복 시 120·240초) | 없음 | 같음 | 같음 |
| S01 잔고·주문내역·상태 | `brokers.holdings/day_orders/status` | `ust21070`·`ust21150`·체결근거 | tick | 없음 | `_read_retry` 429 2/4/8초, `ExecutionEvidence` 2/4/8/16초 | 같음, 인증 오류 시 `AuthRecovery` 1회 재발급 |
| S01 매도·취소 | `kiwoom_orders.KiwoomOrderClient` (`ust20001` 등) | 주문 TR | LIVE·REPLACE 켜진 경우만 | 없음 | 없음 (주문은 재시도 안 함) | 같은 브로커 토큰 |
| Scanner 후보 매수 account1 | `trading/scanner_buy_orders.py`, `web/scanner_order_api.py` | `usa20101` + 주문 | 사용자 요청 | 없음 | `_read_retry` 429 2/4/8초 | `_get_token` |
| 계좌 화면·포트폴리오 조회 | `web/kiwoom_holdings._load_kiwoom_portfolio`, `portfolio_read_api` | 잔고·예수금·평가 | 화면·MCP 요청 (캐시) | 없음 | 8005 시 1회 강제 재발급(`stale_gen`) | `_get_token` |
| 에이전트 브로커 캡처 | `agent_runtime/broker_capture.py` | 잔고 | `AGENT_RUNTIME_ENABLED` 시 | 없음 | 8005 시 1회 재발급 | `_get_token` |
| 자동매수 SHADOW | `trading/auto_buy_us/market.py` + `limiter` | `usa20101`·`ust21110`·`ust21120`·잔고 | 30초 tick | **전체·TR별 1/s, tick 20회, 피크 0, 429 60초(영속)** | 없음 (리다이렉트·어댑터 재시도 0) | `get_token_entry(reason=auto_buy_us_tick, stale_gen)` |
| 토큰 발급 | `web/kiwoom_holdings.get_token_entry` | OAuth | 캐시 만료·강제 | 프로세스 잠금 `_TOKEN_LOCK` (단일 발급) | 없음 | 세대(`gen`) |

- 모든 경로가 `requests.Session`을 각자 만든다(S01 세션, SHADOW `ThrottledSession`, 화면 세션 등).
- 공통 전송 지점이 없어서 App Key 전체 호출 수를 세거나 막는 곳이 없다.
- 토큰만 프로세스 안에서 공유된다(같은 캐시·잠금·세대).

### 2.3 확인된 계약과 추정

| 항목 | 상태 | 근거 |
|---|---|---|
| 같은 App Key 재발급 시 기존 토큰 그대로 반환, 이전 토큰 유효 | **실측 확인** (운영 기록) | `web/kiwoom_holdings.py` 주석(만료 `expires_dt` KST) |
| 8005 = 토큰 무효, HTTP 401 = 인증 실패 | 최신 main 분류 계약 | `trading/auto_stop/auth_recovery.token_invalid` |
| 미국 조회 초당 5회(피크 KST 09–10 초당 3회), 주문 초당 10회(피크 3회), 전체 50/s, 차트 20/s, `usa10099` 분당 5회 | 사용자 제공(키움 문서 기준), **App Key 단위 산정 방식·창 크기 미실측** | 대화 기록 |
| 일부 TR 개별 초당 1회 한도 | 문서상 존재, **어느 TR인지 미확인** | 대화 기록 |
| 429 이후 차단 지속 시간 | **미확인** (SHADOW 60초는 내부 정책) | — |
| 조회·주문 한도가 서로 독립인지 | **미확인** | — |

## 3. 문제

1. **App Key 전체 한도를 누구도 세지 않는다.** S01 연속 조회(응답을 받으면 바로 다음 요청)만으로도 초당 4~5건에 닿을 수 있고, 여기에 SHADOW 1건이 더해지면 넘는다.
2. **S01은 429를 받으면 종목 장애·감시 슬롯 누락으로 기록한다.** SHADOW가 원인이어도 S01 장애로 보인다.
3. **토큰 발급 잠금 경합.** SHADOW가 발급 중이면 S01은 조회 예산 안에서만 기다린다. 그 안에 끝나지 않으면 발급을 건너뛴다(`TokenIssueSkipped`).
4. **우선순위 역전.** 이미 나간 SHADOW 요청은 되돌릴 수 없다. 응답 대기 동안 S01이 같은 창을 쓰게 된다.

## 4. 방안 비교

### A. 자동매수 측 제한 강화 + S01 실행 상태에 따른 보류 (S01 변경 없음)

- SHADOW가 보내기 직전에 S01 상태를 **읽기 전용으로** 확인한다. 예: S01 저널 `auto_stop_runtime`의 lease·heartbeat, 진행 중 tick 여부. S01이 진행 중이면 보류한다.
- SHADOW 한도도 더 낮춘다(예: 0.5/s, tick 10회).
- **장점:** S01을 바꾸지 않는다. 바로 할 수 있다.
- **한계 (모의 검증 `test_option_a_reduces_but_cannot_prove_priority`):**
  - S01 상태 확인과 S01 tick 시작 사이의 경계 경쟁은 막을 수 없다. SHADOW 요청이 나간 직후 S01이 시작하면 같은 1초 창에 겹친다.
  - S01 자체의 연속 조회가 한도에 가까우면 SHADOW 0건이어도 넘을 수 있다. A는 이것을 다루지 못한다.
  - S01 저널을 읽는 것 자체가 S01 저널 잠금과 경합할 수 있다(읽기 전용 연결이라도 WAL·잠금 상태에 따라).
  - 결국 "겹침 감소"이지 "S01 우선권 보장"이 아니다. 위상이 맞으면 깨끗해 보이는데, 이것은 운이다(`test_option_a_without_boundary_race_is_clean_only_by_luck`).

### B. App Key 단위 공통 호출 관리기 (권장, S01 변경 필요)

**구성**
- `trading/kiwoom_call_gate.py` (가칭): App Key 지문(`_token_key`와 같은 기준)별 승인기 하나.
- 모든 account1 세션의 전송 직전에 끼운다. 세션 어댑터 또는 `session.request` 감싸기 방식이다. S01·Scanner·화면·SHADOW 세션 모두 해당된다.

**전송 직전 승인 (`acquire(class, api_id, deadline)`)**
- 조회 창(1초)과 TR별 창, 주문 창을 따로 센다.
- 승인을 받지 못하면 호출자 정책에 따라 다르게 처리한다.
  - S01: 짧게 기다린다(조회 시간 예산 안).
  - SHADOW: 바로 `BudgetExhausted`로 끝난다.

**우선순위 (높은 순)**
- **P0 S01 매도·취소·주문 상태 확인:** 주문 창 별도, 항상 먼저.
- **P1 S01 시세 감시·필수 조회(잔고·주문내역):** 조회 창의 대부분을 쓴다.
- **P2 사용자 수동 주문·화면 조회:** 사람 요청이라 S01 다음 순위다.
- **P3 SHADOW:** 다음 세 조건을 모두 만족할 때만 받는다.
  - P0~P2 대기 요청이 없다.
  - 창에 예비분(`reserve`, 예: 1건)이 남는다.
  - SHADOW 동시 전송이 1건 이하다.

**S01 감시 예산 확보**
- 조회 창 용량의 일부(예: 5 중 3)는 P1 전용으로 둔다.
- SHADOW는 남은 용량 안에서, 초당 1건 이하만 쓴다.

**토큰 갱신 경합**
- 발급도 승인기를 거친다(P1 등급).
- SHADOW 발급은 S01 발급 cooldown(S01 저널)을 존중하도록 승인기가 cooldown 상태를 보관한다.
- 단일 발급(`_TOKEN_LOCK`)과 세대 재사용은 그대로 둔다.

**프로세스 간 공유**
- 운영은 단일 프로세스라 프로세스 메모리 승인기로 충분하다.
- 수동 스크립트는 다른 프로세스에서 돈다. 이런 프로세스는 파일 잠금(SQLite 1행 카운터, `BEGIN IMMEDIATE`)으로 같은 창을 쓰거나 운영 중 실행을 금지한다. 앞의 방식은 지연·잠금 비용이 있어 후자를 권장한다.

**관리자 장애 시**
- 승인기 내부 오류(예외·상태 손상)가 나면 **S01은 지금 동작으로 되돌아간다**(fail-open). 그래야 S01 손절 감시가 승인기 때문에 멈추지 않는다.
- SHADOW는 **보내지 않는다**(fail-closed).
- 장애는 URGENT로 알린다.

**우선순위 역전**
- 이미 나간 요청은 선점할 수 없다. 그래서 SHADOW에는 다음 제한을 둔다.
  - 동시 1건.
  - 짧은 HTTP timeout(예: 5초).
  - S01 tick 예정 시각 직전 구간(예: 1초) 금지.
- 최악의 경우 S01이 기다리는 시간은 SHADOW 요청 1건의 응답 시간(timeout 상한)이다.

**한도 미검증 시 초기 정책**
- 조회 창 용량은 사용자 제공 한도보다 낮게 시작한다. 정상 시간 3/s, 피크 2/s다.
- SHADOW는 1/s 이하, 피크 0이다.
- 주문 창은 3/s다.
- 429가 나면 해당 창 용량을 1 줄이고, 10분간 429가 없으면 복원한다.

**모의 검증 (`test_option_b_*`)**
- 모든 1초 창이 용량 이하였다.
- S01 대기 요청이 있는 동안 SHADOW 전송은 0건이었다.
- 위상(SHADOW tick 오프셋)과 무관하게 성립했다.

### 비교 요약

| 기준 | A | B |
|---|---|---|
| S01 코드 변경 | 없음 | 필요 (전송 지점 감싸기, 실패 시 지금 동작) |
| App Key 전체 한도 보장 | 아니오 | 예 (근사 창 기준) |
| S01 우선권 입증 | 아니오 (경계 경쟁) | 예 (진행 중 SHADOW 1건 대기 상한) |
| 토큰 발급 경합 | 남음 | 승인기에서 조정 |
| 장애 영향 | 없음 | 승인기 장애 시 S01 fail-open 설계 필요 |
| 도입 비용 | 낮음 | 중간 (S01 회귀 테스트 전체 재검증) |

## 5. 제안

1. **SHADOW 활성화 선행 조건: B 구현·검증.** S01 변경이므로 별도 승인이 필요하다.
2. B 전까지 SHADOW를 꼭 켜야 한다면 A를 보조로 둔다. 이때 운영 판단은 "S01 우선권 미보장"이다. S01 429·감시 슬롯 누락 지표가 늘면 즉시 끈다(`AUTO_BUY_US_RT_KILL=true`).
3. B 구현 순서:
   - ① 승인기 + SHADOW만 연결(S01 무변경, SHADOW가 승인기 창을 보고 후순위로만 쓴다)
   - ② 화면·Scanner 연결
   - ③ S01 연결(fail-open, 회귀 895건 + 신규)
   - ④ VM 조회 전용 계측
   - ⑤ SHADOW 활성화 판단

## 6. 실제 VM 조회 검증 항목 (승인 후, 조회 전용·주문 없음)

1. account1 App Key 1초 창 실측: S01 tick 동안 실제 전송 수(HTTP 미터 `http_requests`)와 429 발생 시각.
2. S01 tick당 조회 수·소요 시간 분포(정상·장애 시). 승인기 용량 산정 근거로 쓴다.
3. 429 후 차단 지속 시간. 같은 TR 재시도가 성공하기까지의 시간을 S01 기록으로 사후 분석한다(추가 호출 없이).
4. 피크 시간(KST 09–10) 한도 3/s 적용 여부: 기존 S01 기록에서 429 분포를 확인한다.
5. 토큰 `expires_dt` 갱신 주기와 재발급 시 같은 토큰 반환 여부(기존 실측 재확인, 발급 기록 `auth_token_events`).
6. TR별 개별 한도 대상 확인(키움 공지·문서). 실측으로 한도를 시험하지 않는다.
7. SHADOW 저널 `api_budget`과 `abu_api_calls`의 `sent`·`budget_skip`이 실제 HTTP 수와 일치하는지(SHADOW 활성화 뒤).
