# 자동매수 SHADOW rev4 설계 (정규장 초반 전용 · 재주문 없음 · 프리마켓 7% 차단)

- 작성: 2026-12-01. PR #16 계속. 브랜치는 `ccr-c4e498f2-e6cfic`이고, 기준 head는 `78a5e1e`(rev3 구현 완료)다.
- 상태: **구현 승인 (2026-12-01).** 코드 수정, 테스트, PR #16 커밋·Push까지 승인됐다. main Merge, 운영 VM 변경, 운영 Migration, S01 변경, SHADOW 활성화, LIVE 주문은 승인되지 않았다.
- 사용자 확인 (2026-12-01): 키움 REST가 프리마켓 시세를 지원하는 것으로 보인다. 그러나 **지원 가능성**과 **실제 응답 계약 검증 완료**는 다르다. 실제 VM 조회 증거를 확인하기 전까지 검증 토큰은 켜지 않는다.
- 기반 문서: `2026-11-30-auto-buy-simplification-design.md`(rev3). rev4는 rev3를 바꾸는 부분만 적는다. 여기 적지 않은 내용은 rev3를 따른다.
- 원칙:
  - 자동매수는 **미국 정규장 초반에만** 한다.
  - LIVE 운영에 필요한 최소 기능만 둔다.
  - 장중 신규 종목 발굴과 늦은 시간 신규 진입은 하지 않는다.

## 0. 사용자 확정 사항 (2026-12-01)

| # | 결정 | rev3와의 차이 |
|---|---|---|
| R1 | **프리마켓 추격 차단 H2:** 09:25~09:29:30 ET에 계획 종목마다 프리마켓 시세를 1회 조회한다. S×1.07 이상이면 그 신호의 매수 자격을 영구 종료한다. 조회에 실패하면 **그 종목만** 보류한다 | 새로 추가 |
| R2 | 정규장 첫 유효 시세에서 현재가와 **검증된** 고가로 7%를 다시 검사한다 | 고가 검사 추가 |
| R3 | **재주문 C:** 최초 지정가(Scanner +1%) 1회만 낸다. `max_replaces_per_session = 0`. 시작 창 09:30~10:00, 10:30 이후 신규 매수와 신규 가상 체결 추론을 금지한다. 미체결은 취소하고 이월하지 않는다 | 재주문 3회 → 0회 |
| R4 | 보고서 누락일 자동 복원을 **제거**한다. 당일 결과만 기록하고, 누락일과 관측 공백은 목록·건수로 표시한다 | 복원 제거 |
| R5 | 가상 손절 조회 간격은 **60초 유지** | 변경 없음 |
| R6 | S01 우선, SHADOW는 남은 예산에서만 동작한다. 예산이 부족하면 신규 매수 판단부터 제한한다. 감시가 빠진 구간을 손절 미발생으로 처리하지 않는다 | 우선순위·공백 표시 명시 |
| R7 | 78a5e1e 독립 리뷰의 P1·P2 8건을 반영한다 | 3장 |
| R8 | 범위를 동결한다(6장). 세 전략과 판정(`NOT_RECOMMENDED`, B01 `NEED_MORE_DATA`, `live_approval=False`)은 유지한다 | — |

## 1. 키움 프리마켓 시세 지원 여부와 rev4 판정 규칙

### 1.1 문서로 확인한 내용

키움 공식 샘플(`Kiwoom-Securities/Kiwoom-REST-API`, 미국주식 시세·차트·실시간)을 대조했다.

| TR | 장구분 정보 | 프리마켓 |
|---|---|---|
| `usa20101` 현재가 10호가 (사용 중) | 없음. `cur_prc`, `open/high/low_pric`, `dt`+`bid_tm`(분 단위) | 개장 전에 프리마켓 가격을 주는지 **문서에 없다** |
| `usa20100` 현재가 종목정보 | 없음. `high_pric`, `trd_susp_tp`(거래정지여부) | 문서에 없다 |
| `usa06011` 분봉 차트 | 요청에 장 선택 항목이 없다 | 프리마켓 봉 포함 여부가 문서에 없다 |
| `FE` 실시간 체결가 | **`290 장구분` 있음** | WebSocket이라 쓰지 않는다(R1) |

결론: **REST 문서만으로는 프리마켓 시세와 프리마켓 고가를 받을 수 있는지 확인할 수 없다.** 프리마켓 전 구간의 고점은 확인할 수 없는 구간이다.

### 1.2 VM 확인 항목 (조회 전용, 실제 키움 호출, 별도 승인)

S01 운영 절차에 있는 조회 전용 스크립트 방식으로 확인한다. 개장 전후로 몇 종목을 조회한다.

| 확인 토큰 | 확인 방법 | 결과에 따라 달라지는 것 |
|---|---|---|
| `USA20101_PREOPEN` | 09:25 ET 조회 결과가 다음을 만족하는지: `dt`=당일, `bid_tm`이 04:00~09:29 사이 분 단위로 갱신, `cur_prc`가 키움 앱의 프리마켓 가격과 같음 | 프리마켓 판정 사용 가능 여부 |
| `USA20101_HIGH_SCOPE` | 개장 직후 `high_pric`가 앱의 (a) 정규장 고가인지, (b) 프리마켓 포함 당일 고가인지, (c) 그 외인지 | 정규장 고가 검사 사용 여부와 의미 |

- 두 토큰은 VM 확인을 통과한 뒤에만 설정 `AUTO_BUY_US_RT_VERIFIED_CONTRACTS`(쉼표 구분)에 넣는다. S01의 `AUTO_STOP_US_VERIFIED_CONTRACTS`와 같은 방식이다.
- **토큰이 없으면 그 시세는 검증되지 않은 것으로 본다.** 미확인 시세를 정상 프리마켓 시세로 간주하지 않는다.

### 1.3 개장 전 검사 (H2)

- **시각:** 09:25:00 ~ 09:29:30 ET 사이의 tick에서 한다(장전 창, 사용자 확정).
  - KST로는 22:25~22:29(서머타임) 또는 23:25~23:29라서 KST 09~10시 피크와 겹치지 않는다.
- **대상:** 당일 `PLANNED` BUY의 **종목**. 같은 종목을 여러 전략이 계획했어도 종목당 응답 1건을 공유한다.
- **조회:** 기존 `usa20101`을 쓴다. 새 API는 없다. 종목마다 **유효 응답 1건을 받으면 끝**이다.
  - 예산 부족이나 429로 보내지 못했으면 창 안의 다음 tick에서 다시 시도한다. 보낸 요청은 다시 보내지 않는다.
- **유효한 프리마켓 관측 조건:** 모두 만족해야 한다.
  1. `USA20101_PREOPEN` 토큰이 설정돼 있다.
  2. 종목·거래소가 요청과 같고 가격이 양수다.
  3. `dt`가 당일 세션 날짜다.
  4. 시세 시각(`dt`+`bid_tm`)이 04:00 ET 이상이고 정규장 개장 시각 미만이다.
  5. 수신 시각 기준 시세 나이가 `quote_max_age_sec`(120초) 이하다.
- **판정:**
  - 유효 관측이고 `P ≥ S×1.07` → `PLANNED → SKIPPED_OPEN(CHASE_7PCT_PREOPEN)`. 그 사이클은 영구 종료된다.
  - 유효 관측이고 `P < S×1.07` → 통과. 정규장 첫 시세 검사로 간다.
  - 유효 관측이 없음(실패, 무효, 토큰 없음, 창 안에 응답을 받지 못함) → 09:29:30 이후 첫 tick에서 `PLANNED → BLOCKED(PREOPEN_UNVERIFIED)`. **그 종목만** 보류하고 다른 종목은 계속한다.
- 관측한 시세는 `abu_quotes`에 남긴다(`source='PREOPEN'`). 7% 판정 근거를 추적할 수 있다.
- 프리마켓 전 구간 고점은 판정에 쓰지 않는다. 보고서에 **"프리마켓 고점 미확인(1회 관측)"**을 기록한다.

### 1.4 정규장 첫 유효 시세 (rev3 시작 검사에 추가)

- 기존 검사는 그대로다: 기한, 보류, 7%, `open_check`, 현금.
- 7% 검사에 **검증된 고가**를 추가한다.
  - `USA20101_HIGH_SCOPE`가 (a) 또는 (b)로 확인돼 토큰이 있을 때만 쓴다.
  - `high_pric ≥ S×1.07` → `SKIPPED_OPEN(CHASE_7PCT)`.
- 토큰이 없으면 현재가로만 판정하고 "정규장 고가 미검증"을 기록한다.
- 7%는 **추가 매수 금지** 조건이다. 보유분을 매도하는 조건이 아니다.

### 1.5 키움이 프리마켓 시세를 주지 않는 경우의 영향

- `USA20101_PREOPEN`을 확인할 수 없으면, 모든 계획 종목이 `BLOCKED(PREOPEN_UNVERIFIED)`로 끝난다. **SHADOW 매수가 0건**이 된다(H2를 그대로 적용한 결과).
- 이 경우 활성화하지 않는다. VM 결과를 보고하고 정책을 다시 검토한다(사용자 지시). 재검토 후보:
  - 정규장 첫 시세와 고가만으로 판정(H1)
  - `usa06011` 분봉의 프리마켓 봉 지원 여부 확인
  - 주문 시작 시각 조정
- 어느 쪽이든 설계 변경이고, 승인이 필요하다.

## 2. 매수 상태 머신: 전후 비교

### 2.1 rev3 (78a5e1e 구현)

```
PLANNED ─(09:30~10:00 첫 유효 시세, 검사 통과)→ WORKING(ENTRY, L0=S×1.01)
WORKING ─(5분 미체결, 재주문 <3)→ CANCEL_REQUESTED(REPRICE) ─확인→ CANCELLED + REPLACE WORKING (최대 3회)
WORKING ─(손절가·7%·10:30·위험)→ CANCEL_REQUESTED(사유) ─확인→ CANCELLED
CANCEL_REQUESTED ─(확정 불가)→ UNKNOWN ─(확정)→ FILLED/CANCELLED
```

### 2.2 rev4

```
PLANNED ─(09:25~09:29:30 장전 검사: 유효 관측 P≥1.07S)→ SKIPPED_OPEN(CHASE_7PCT_PREOPEN)   [영구 종료]
PLANNED ─(장전 유효 관측 없음)→ BLOCKED(PREOPEN_UNVERIFIED)                              [그 종목만]
PLANNED ─(09:30~10:00 첫 유효 시세: 현재가/검증 고가 7%, open_check, 현금 통과)→ WORKING(ENTRY, L0=S×1.01)
WORKING ─(체결 보고: 부분/전량, 누적 기준)→ 로트 반영 / FILLED
WORKING ─(손절가 ≤ / 7% ≥ / t_eff ≥ 10:30)→ CANCEL_REQUESTED(STOP_REACHED|CHASE_7PCT|WINDOW_END)
CANCEL_REQUESTED ─(확인)→ CANCELLED          ※ REPLACE 없음
CANCEL_REQUESTED ─(확정 불가)→ UNKNOWN ─(확정 보고)→ FILLED / CANCELLED (늦은 체결은 로트에 반영)
```

- 사이클 = 계획 1건 = **BUY 주문 1건**이다. 새 BUY는 `start_buy` 한 곳에서만 생긴다.
- 그대로 두는 것:
  - 취소 확인, UNKNOWN, 부분체결, 늦은 체결, 누적 체결 중복 제거, 예약 유지, 이전 거래일 미확정 BUY가 있으면 계획 보류
  - 이 처리는 **기한 이후에도 계속**한다.
- 10:30 이후에는 신규 가상 체결을 **추론하지 않는다**(3장 #2). 기한 이후 반영하는 체결은 executor가 보고한 체결뿐이다(LIVE 대비). SHADOW executor는 취소할 때 체결을 보고하지 않는다.

### 2.3 재주문 경로의 처리 (설정으로 비활성화)

- `max_replaces_per_session = 0`이면 재주문 요청 조건(`replace_count < 0`)이 거짓이다. 그래서 REPRICE 요청, 재가격 계산, REPLACE 생성이 일어나지 않는다.
- 코드(`reprice_check`, `reprice_room`, `confirm_cancel_and_replace`의 REPLACE 분기)는 **삭제하지 않고 그대로 둔다.** 새 기능도 만들지 않는다.
- 다시 켜려면 3장 #1의 남는 결함을 먼저 고쳐야 한다. 이 조건을 문서에 적는다.
- 결과적으로 `buy_cash_short`(시작 시 선착순)와 `reprice_room`(재주문 시 4개 상태 예약) 사이의 비대칭이 실제로는 생기지 않는다.

## 3. 78a5e1e 독립 리뷰 결함별 계획

| # | 결함 | 현재 코드(확인) | 재주문 0회로 사라지는가 | rev4 수정 |
|---|---|---|---|---|
| 1 | 취소 대기 중 영구 매수 종료 조건 보존 | `CANCEL_REQUESTED(REPRICE)`가 PENDING인 동안 7%를 관측해도 기록하지 않는다. 확인 시점 재검사 가격이 낮으면 REPLACE가 생길 수 있다 | **예.** REPRICE 요청 자체가 없다 | 코드는 고치지 않는다. 재주문을 다시 켜기 전 선행 조건으로 문서화한다 |
| 2 | 10:30 이후 신규 가상 체결 차단 | `_buy_step`이 `observe`(체결 추론)를 10:30 검사보다 **먼저** 한다(engine.py ~821/825) | 아니요 | `t_eff ≥ manage_end`이면 `observe`를 건너뛰고 바로 `request_cancel(WINDOW_END)` |
| 3 | Migration 실패 시 롤백 | 리비전 안의 실패는 롤백된다. 그러나 **커밋 뒤** 검증 실패(`upgrade_journal`의 `schema_status`, 스크립트 `_verify` exit 4)는 이미 바뀐 저널을 남긴다 | 아니요 | v2 구조 검증(`structure_diff(version=abu0002)`)과 버전 확인을 **리비전 트랜잭션 안, 커밋 전**으로 옮긴다. 파일 권한 검사는 실행 전에 한다. 커밋 뒤에는 파일·보존 비교만 남긴다. 그래도 실패하면 exit 4로 백업 경로를 출력하고 런타임은 `SCHEMA_NOT_READY`로 막는다. 자동 복원은 하지 않는다(기존 정책) |
| 4 | 오류 회복 첫 유효 시세에서 손절 적용 | `held`를 tick 시작에 한 번만 계산한다(engine.py ~222). 보류를 푸는 첫 유효 시세에서도 손절 TRIGGER를 건너뛴다 | 아니요 | 유효 시세를 받으면 그 종목 처리부터 `held=False`로 본다. 같은 시세로 손절을 판정하고 오류 횟수를 0으로 되돌린다 |
| 5 | WorkerLock fork 안전성 | fork된 자식이 부모의 fd와 `_fd` 상태를 물려받아 잠금을 쥔 것으로 판단한다(PID 확인 없음) | 아니요 | 획득할 때 `owner_pid`를 기록한다. `held()`/`intact()`/`try_acquire()`는 `os.getpid() != owner_pid`이면 쥐지 않은 것으로 본다. `os.register_at_fork(after_in_child=…)`로 자식의 잠금 상태를 초기화한다(fd만 닫고 unlock하지 않는다) |
| 6 | HTTP 금지 시간 전송 경계 | `_gate`가 검사 시각 기준으로 KST 9시만 본다. 08:59:59에 통과한 요청이 실제로는 09:00 이후에 전송·처리될 수 있다 | 아니요 | 피크 시작 전 여유(`요청 timeout + 1초`, 키움 설정의 `timeout_seconds`)만큼 미리 막는다. 여유 범위는 `[09:00 − margin, 10:00)`. 대기한 뒤 다시 검사하는 것은 유지한다 |
| 7 | 인증 실패 관측 이후 60초 재시도 제한 | `_auth_failed(now, …)`가 **tick 시작 시각**을 쓴다(engine.py ~226) | 아니요 | 실패를 관측한 시각 `self.clock()`으로 `next_retry_at`을 정한다 |
| 8 | 미확정 BUY가 남은 사이클의 확정 청산 집계 차단 | `report.trades`가 "모든 로트 CLOSED"만으로 청산을 확정한다. 열린 BUY(CANCEL_REQUESTED·UNKNOWN)를 보지 않는다 | 아니요(재주문이 없어도 늦은 체결은 생길 수 있다) | 사이클에 열린 BUY가 있으면 `closed=False`. 청산 수, PF, R, `closed_40`에서 뺀다 |

> 위 표의 "현재 코드" 열은 리뷰 제목을 기준으로 코드에서 확인한 해석이다. 구현 착수 전에 Codex 리뷰 원문과 다시 대조한다.

## 4. 보고서 단순화 (R4)

- `_catch_up_reports`의 누락일 반복 생성을 **제거**한다.
- 마감 뒤에는 **직전 마감 세션 하루만** 생성한다. 다음 세션 개장 뒤에 만든 보고는 rev3 C7대로 "지연 생성"으로 표시하고 `INCOMPLETE`로 둔다.
- 누락일:
  - 보고서에 `누락 거래일: [목록] (N일)`로 표시한다. 기존 `_skipped_days`를 쓴다.
  - 누락일에는 `abu_daily_perf` 행을 만들지 않는다. 정상 거래일이나 손익 0으로 간주하지 않는다.
  - MDD 표시에는 "누락 N일 제외"를 함께 적는다.
- 보고 생성 실패나 누락 복구 문제를 이유로 신규 거래일 운영을 멈추지 않는다.
- 원장의 미확정 상태(열린 BUY, `recovery_hold`)는 기존 계획 보류 정책으로 따로 처리한다.
- 관측 공백 두 가지를 목록과 건수로 표시한다.
  - 매수: rev3 최종 수정(78a5e1e)의 WINDOW_END 관측 공백 → 미관측
  - **손절 감시 공백(신규):** 보유 로트마다 정규장 중 유효 시세 간격이 `gap_max_sec`(300초)를 넘은 구간 수
  - 손절 감시 공백이 있는 날은 성과에 "데이터 부족: 성과 확정 불가"로 표시하고, **손절 미발생으로 간주하지 않는다.** `abu_quotes`만 읽어 계산하고 스키마 변경은 없다.

## 5. 예상 API 호출량과 S01 보호

예시: 매수 5종목, 가상 포지션 10개.

| 구분 | 호출 | 하루 |
|---|---|---|
| 장전 검사 (신규) | 계획 종목당 응답 1건 | 약 5회 |
| 매수 관리 | 09:30부터 체결 또는 10:30 취소까지 30초마다 | 최대 약 600회(종목당 120회). 체결되면 바로 빠진다 |
| 가상 손절 | 60초마다(R5) | 약 3,900회 |
| 장 마감 뒤 | 스냅샷 3회 + 새 종목 거래소 확정 3회 | 약 3~20회 |
| **합계** | | **약 4,500회/일** (rev3와 비슷. 재주문 0회는 시세 횟수를 줄이지 않는다) |

- tick당 최대 약 15회(포지션 10 + 매수 5)다. 상한 20회, 전체·TR별 초당 1회.
- 같은 종목 시세는 3개 전략이 공유한다(구현됨, tick당 종목별 1회).
- 확인된 거래소 코드는 재사용한다(구현됨).

**S01 보호**
1. SHADOW 자체 제한(초당 1회, KST 09~10시 0회, 429 쿨다운)은 유지하고, 3장 #6의 경계 여유를 추가한다.
2. 예산 순위는 보유 포지션 손절 감시 → 진행 중 BUY(체결·취소 확인) → 장전 검사·신규 시작 판단 순이다. 지금 `_watch` 순서(포지션 먼저)가 이미 이렇다. tick 상한에 걸리면 뒤쪽의 신규 매수 판단이 먼저 빠진다.
   - 장전 검사를 보내지 못하면 H2에 따라 그 종목만 보류된다(보수적 방향).
3. **S01 시세 재사용은 이번 범위에서 채택하지 않는다.** S01 저널에는 시세를 저장하는 테이블이 없다(`auto_stop_*` 8개 표). 재사용하려면 S01 코드를 바꿔야 하고, 기존 S01 코드는 임의로 바꾸지 않는다.
4. **App Key 단위 공통 승인기**는 별도 승인 대상으로 유지한다. S01 우선권은 이것 없이는 보장되지 않으며, SHADOW 활성화 선행 조건이다.

## 6. 범위 동결 (추가하지 않는 것)

새 투자 전략, 과거 데이터 재계산·복원, 새 외부 데이터 공급자(Yahoo 등), WebSocket 신규 도입, 프리마켓 전체 지속 감시, 다중 작업자·자동 장애 조치, 복잡한 가상 매도 상태 머신, 불필요한 Migration(rev4는 **스키마 변경 없음**. `end_reason` 텍스트와 `abu_quotes.source`만 쓴다), 추가 UI, LIVE 실제 주문.

## 7. 변경·제거 대상 코드

| 파일 | 변경 |
|---|---|
| `settings.py` | `max_replaces_per_session = 0`. `PREOPEN_WINDOW`(09:25:00~09:29:30 ET), `PREMARKET_START`(04:00 ET), `AUTO_BUY_US_RT_VERIFIED_CONTRACTS` 파싱(`USA20101_PREOPEN`, `USA20101_HIGH_SCOPE`) |
| `engine.py` | `_preopen_check`(신규, 작음). 시작 검사에 검증 고가 추가. `_buy_step` 10:30 선검사(#2). 시세별 `held` 해제(#4). 인증 관측 시각(#7). `_catch_up_reports` → 직전 세션 1회(R4) |
| `decision.py` | `preopen_observation_valid(q, session, verified)` 순수 함수 |
| `market.py` | `QuoteEvidence.high` 추가. S01 `Quote`에는 고가가 없다. 그래서 자동매수가 직접 만드는 조회 클라이언트(`KiwoomReadOnlyClient` 하위 클래스, 자동매수 코드)가 `usa20101` 응답 요약을 종목별로 기억하고, `high_pric`를 읽는다. S01 코드는 바꾸지 않는다. 장전 조회용 `preopen_quote()`를 추가한다: 정규장 검증(`validate`) 대신 장전 검증을 쓴다 |
| `worker.py` | `owner_pid`, fork 후 자식 초기화(#5) |
| `limiter.py` | 피크 경계 여유(#6) |
| `schema.py`, `abu0002`, migrate 스크립트 | 커밋 전 v2 구조·버전 검증, 사전 권한 검사(#3). abu0002 리비전 내용 수정은 운영 Migration 전이므로 허용된다(아직 운영에 적용되지 않음) |
| `report.py` | 열린 BUY 사이클 청산 집계 제외(#8). 누락일 목록·건수. 손절 감시 공백 |
| `docs/auto_buy_us_shadow.md` | rev4 운영 조건, VM 확인 절차, 활성화 조건 |
| **삭제** | `_catch_up_reports`의 누락일 반복 생성 경로와 그 테스트. 재주문 코드는 남긴다(비활성) |

## 8. 필요한 최소 테스트

1. **장전 검사:**
   - 유효 관측 7% 이상 → `SKIPPED_OPEN(CHASE_7PCT_PREOPEN)`, 이후 가격이 내려와도 주문 0건
   - 유효 관측 7% 미만 → 통과
   - 무효 관측 각각(토큰 없음, `dt` 다른 날, `bid_tm` ≥ 개장, 04:00 이전, 나이 초과, 종목 불일치) → 그 종목만 `BLOCKED(PREOPEN_UNVERIFIED)`, 다른 종목은 정상 시작
   - 예산 부족으로 보내지 못함 → 창 안에서 다시 시도, 창이 끝나면 보류
   - 같은 종목 두 전략 → 응답 1건 공유
2. **정규장 검증 고가:** 토큰이 있고 `high_pric ≥ 1.07S` → 시작 안 함. 토큰이 없으면 현재가만으로 판정하고 한계를 기록
3. **재주문 0회:** 5분이 지나도 REPRICE 0건, 10:30에 `WINDOW_END` 취소, 사이클 BUY 주문 1건, 다음 거래일 이월 없음
4. **#2:** 10:30 이후 수신 시세 ≤ 지정가 → 체결 0건, 취소만
5. **#4:** 보류 중 첫 유효 시세 ≤ K → 같은 tick에 청산, 오류 횟수 0
6. **#5:** fork 자식에서 `held()`는 False, `try_acquire()`는 BUSY. 부모 잠금은 유지
7. **#6:** 09:00 − margin 직전 대기 → 전송 0건
8. **#7:** tick 시작 뒤 늦게 관측한 인증 실패 → `next_retry_at` = 관측 시각 + 60초
9. **#8:** 로트는 모두 CLOSED인데 UNKNOWN BUY가 남은 사이클 → 청산 수·PF에서 제외
10. **#3:** 커밋 전 v2 구조 불일치 주입 → 롤백(파일 해시 불변)
11. **보고:** 누락일 목록·건수 표시, 누락일 `daily_perf` 행 없음, 손절 감시 공백 → "성과 확정 불가", 직전 세션 하나만 생성
12. **회귀:** 자동매수 전체, S01 전체, 프로젝트 전체 pytest, S01·Scanner·키움 diff 0

지금 테스트 중 재주문(REPLACE) 동작을 전제한 테스트는 `max_replaces_per_session=3`을 명시해 그대로 둔다. 비활성 경로의 회귀 보호용이며, 새 기능은 만들지 않는다. 기본 설정 테스트는 0회로 고정한다.

## 9. 개발 종료 조건과 SHADOW 활성화 조건

**개발 종료 (코드)**
- 7장 구현, 8장 테스트, 전체 회귀 통과
- 운영 문서 갱신
- Codex 독립 리뷰(rev4 head)의 P1·P2 해소
- 이후 신규 기능은 받지 않는다(범위 동결)

**SHADOW 활성화 (각각 별도 승인)**
1. **VM 조회 확인:** `USA20101_PREOPEN`, `USA20101_HIGH_SCOPE`. 결과를 보고하고, 프리마켓 시세가 없으면 1.5에 따라 정책을 재검토한다.
2. **VM flock 확인:** 저널이 로컬 디스크에 있는지, systemd·uvicorn worker 수와 fork 방식(3장 #5).
3. **운영 저널 Migration:** abu0002, 모드 OFF, 백업, `--check` 먼저.
4. **App Key 공통 승인기:** 설계·검증과 S01 변경 승인.
5. **모니터링:** heartbeat 정체 시 URGENT·`recovery_hold` 확인 절차.
6. **모드 전환 승인:** `AUTO_BUY_US_RT_MODE=SHADOW`. LIVE는 여전히 거부한다.

## 10. 구현 세부 (구현자 점검 반영, 설계자 판단)

0. **남은 취소 대기 주문의 처리 (사용자 조건):** 재주문 0회에서는 기존 저널에 남은 `CANCEL_REQUESTED(REPRICE)`를 복구하더라도 REPLACE를 만들지 않는다. 취소가 확인되면 시세를 기다리지 않고 바로 `CANCELLED(REPLACE_LIMIT)`로 확정한다(재주문 횟수 검사를 시세 대기보다 먼저 한다).

1. **재주문 0회의 의미:** 주문을 낸 시각과 관계없이 모든 미체결 주문은 **10:30 ET에 `WINDOW_END`로 취소**한다. 5분 미체결 취소나 재가격 전이는 없다(2.2에도 없다). 재주문 요청 조건 `replace_count < max_replaces_per_session`이 0에서 늘 거짓이므로 따로 가드를 두지 않는다.
2. **장전 tick:** 스케줄러는 이미 30초마다 tick을 돈다(`IntervalTrigger`, 시간 제한 없음). 그래서 스케줄은 바꾸지 않는다.
   - 엔진 `_work_inner`에는 "당일이 거래일이고, 개장 전이며, 장전 창 안"이면 `_preopen_check`를 부르는 분기를 추가한다. 지금은 개장 전 시각에 `_after_close`(전날 마감 뒤 계획) 경로만 탄다.
   - 재시작 60초 쿨다운과 피크 금지는 그대로 적용한다. 장전 창이 10분이라 영향은 작다. 창 안에 보내지 못하면 H2에 따라 보류한다.
   - 장전 관측에는 `close_guard`(마감 뒤 무효)를 적용하지 않는다. 정규장 시세 검증(`validate`의 `pre_open` 거부)과는 다른 검증 함수 `preopen_observation_valid`를 쓴다.
3. **시각대:** `dt`+`bid_tm`은 미국 동부시간(ET)으로 해석한다. S01 운영 문서와 현재 `market.py`·S01 `quotes`가 이미 이 가정을 쓴다. VM 확인 `USA20101_PREOPEN`에 **ET 해석이 앱 시각과 맞는지**도 포함한다.
4. **고가 범위:**
   - (a) 정규장 고가와 (b) 프리마켓 포함 당일 고가는 같은 코드 경로로 쓴다.
   - 토큰 하나로는 (a)와 (b)를 구분할 수 없다. 따라서 보고서는 항상 "프리마켓 고점 미확인"으로 적는다. (b)를 별도로 다루는 것(프리마켓 고점 확인 표기)은 따로 결정해야 한다. 1.3의 "프리마켓 전 구간 고점은 판정에 쓰지 않는다"는 장전 1회 관측을 말한다.
   - (c)이거나 토큰이 없으면 현재가만 쓴다.
5. **abu0002 수정 가능 근거:** 운영 Migration은 승인된 적이 없고 운영 저널에 적용되지 않았다. 테스트 저널은 임시 파일이다.
   - #3은 리비전의 **검증 코드**만 바꾸고 DDL은 바꾸지 않으므로 abu0003은 필요 없다.
   - 만약 개발 VM에 abu0002가 적용된 저널이 있다면, 그 저널은 다시 만든다(SHADOW 이전 데이터라 보존 대상이 아니다).
6. **#8 범위:** 열린 BUY가 남은 사이클은 **지표**(청산 수, PF, R, `closed_40`)에서만 뺀다. 현금, 실현손익, MDD는 원장 값을 그대로 쓴다. 보고서와 원장이 어긋나지 않게 하기 위해서다.
7. **테스트 환경:** 기존 엔진 테스트는 `Env` 설정에 `USA20101_PREOPEN`과 `USA20101_HIGH_SCOPE` 토큰을 기본으로 넣는다. 장전 테스트는 장전 관측을 대본으로 준다. 토큰이 없는 경우는 전용 테스트로 확인한다.

## 11. 설계자 결정 (확인 부탁)

1. 장전 창은 **09:25:00~09:29:30 ET**(사용자 확정)이고, 응답 1건이면 끝, 보내지 못했을 때만 창 안에서 재시도한다. "1회 조회"는 성공 응답 1건으로 해석했다.
2. 프리마켓 시세 유효 조건에 **04:00 ET 이상, 나이 120초 이하**를 넣었다. 04:00은 미국 프리마켓 시작이고, 120초는 S01·rev3의 `quote_max_age_sec`과 같다.
3. 검증 토큰은 환경변수 `AUTO_BUY_US_RT_VERIFIED_CONTRACTS`로 받는다(S01과 같은 방식). 토큰이 없으면 H2에 따라 매수는 0건이다.
4. 장전 보류 상태는 `BLOCKED(PREOPEN_UNVERIFIED)`, 장전 7%는 `SKIPPED_OPEN(CHASE_7PCT_PREOPEN)`이다. 둘 다 스키마 변경이 없다.
5. 재주문 코드는 남기고 테스트는 설정으로 유지한다. 재주문을 다시 켜려면 3장 #1을 먼저 고친다.
6. 손절 감시 공백은 보고서에만 표시한다. 자동으로 청산하거나 보정하지 않는다.
7. #3 Migration: 커밋 뒤 검증이 실패해도 **자동 복원하지 않는다**(기존 정책). 대신 커밋 전 검증 범위를 넓히고, 실패한 저널은 런타임이 쓰지 않는다.

## 부록 B. rev4 테스트 변경 목록 (2026-12-01, 작업 1~6)

삭제하거나 의미가 바뀐 테스트와 사유, 대체 테스트다. 안전성 테스트는 삭제·완화하지 않았다. 새 테스트는 작업별 파일(`test_auto_buy_us_buy_cycle.py`, `_preopen.py`, `_review3.py` 등)에 있다.

| 작업 | 테스트 | 변경 | 사유 / 대체 |
|---|---|---|---|
| 1 | `test_reprice_every_5min_max_3_then_hold_until_1030`, `test_reprice_creates_replace_only_after_cancel_confirmed`, `test_chase_after_reprice_ends_cycle_permanently`, `test_chase_at_confirm_recheck_ends_cycle`, `test_cancel_confirmed_without_quote_waits`, `test_unknown_keeps_reservation_no_replace_and_urgent`, `test_unknown_resolved_as_fill_is_recorded`, `test_partial_fill_reorders_only_remaining_with_risk_recalc`, `test_confirm_and_replace_failure_rolls_back_both`, `test_late_response_after_manage_end_never_replaces`, `test_confirm_recheck_uses_current_cash`, `test_replace_grows_again_when_room_is_restored`, `test_sector_room_shrinks_replace_qty`, `test_restart_with_cancel_requested_resumes_confirmation`, `test_manage_window_on_early_close_and_dst_days`, engine `test_full_day_fill_and_stop`, `test_early_close_day_expires_at_1300`, `test_restart_gap_marks_unobserved`, `_plan_tuesday_with_unknown` | `Env.use(executor, reprice=True)`로 `max_replaces_per_session=3`을 명시 (단언 불변) | 기본값이 0이 되었어도 비활성 재주문 코드의 회귀를 계속 지킨다 |
| 1 | (신규) `test_default_no_reprice`, `test_leftover_reprice_confirms_without_replace`, `test_no_carry_over_next_day` | 추가 | 기본 재주문 0회, 남은 REPRICE의 REPLACE_LIMIT 확정, 이월 없음 |
| 2 | buy_cycle `test_chase_at_start_skips_permanently`, `test_manage_window_on_early_close_and_dst_days`; engine `test_not_started_without_quote`, `test_error_hold_after_5_errors` | 장전 시세 대본(`set_preopen`) 추가 | 정규장 동작을 시험하는 테스트가 기본 장전값(=107)이나 시세 공백(None)으로 장전 단계에서 먼저 끝나지 않게 함. 단언 불변 |
| 2 | engine `test_429_skips_rest_of_tick` | 호출 목록을 `kind=="quote"`로 거름 | 09:26 장전 호출이 섞임. 조회 순서 단언 불변. 이후 작업 5에서 시각 필터 복원 |
| 2 | engine `test_token_invalid_forces_next_build`, review2 `test_p2_auth_failure_bounded_retry_and_recovery`, `test_p2_quote_auth_failure_stops_tick_and_forces_refresh_next` | 정상 엔진으로 09:26 tick을 먼저 돌림 | 시험용 factory·인증 실패 주입이 장전 tick에 먼저 쓰이지 않게 함. 단언 불변 |
| 2 | engine 누락일 보고 3건(`test_reports_regenerated_for_missed_days_without_duplicates`, `test_report_failure_does_not_block_and_retries`, `test_first_run_reports_only_last_session`) | `env.auto_preopen = False` | 화~금 프로세스 다운 시나리오에 장전 tick을 주입하면 "떠 있었음"이 되어 의미가 변함. 작업 5에서 교체 |
| 2 | (신규) `tests/test_auto_buy_us_preopen.py` 25건 | 추가 | 창 경계(`test_preopen_window_bounds`), 같은 종목 공유(`test_preopen_shared_ticker`), 재시작 쿨다운(`test_preopen_startup_cooldown_blocks`), 토큰 없음 조용한 보류(`test_no_token_blocks_all_quietly`) 등 |
| 3 | `test_held_trigger_defers_exit_without_moving_reference_price` → `test_held_trigger_exits_on_first_valid_quote_after_hold` | 이름·기대 변경 | 옛 기대(보류 해제 시세에서 청산을 미룸)가 결함 #4 그 자체. 이제 회복 시세에서 청산(85)한다. 새 매수 시작은 같은 시세에서도 보류 |
| 3 | (신규) `tests/test_auto_buy_us_review3.py` | 추가 | #2(10:30 이후 체결 추론 금지), #4, #7 |
| 4 | (신규) 6건 | 추가 | #5 fork 안전(실제 `os.fork`), #6 가드 여유, #3 구조 검증·커밋 후 실패 메시지. 기존 테스트 변경 없음 |
| 5 | `test_reports_regenerated_for_missed_days_without_duplicates` | **삭제** | 누락일 복원이 R4로 제거됨. 대체: `test_missed_days_listed_not_regenerated`, `test_late_single_report_when_next_session_open`, report `test_missed_days_listed_in_report` |
| 5 | `test_report_failure_does_not_block_and_retries` | 복원 전제 제거 | 수요일 보고 실패·재시도, 화요일 복원 없음으로 변경 |
| 5 | `test_needs_review_positions_are_priced_but_never_acted_on` 마지막 단언 | 변경 | 그날 시세가 1건뿐이라 새 규칙상 감시 공백 → `INCOMPLETE`. 미평가 0은 유지 확인 |
| 5 | `보고 누락` 문자열 → `누락 거래일` (report·docs 테스트, 운영 문서) | 변경 | 표시 문구 변경 |
| 5 | (신규) report: `open_buy_cycle_not_counted_closed`, `stop_watch_gap_reported`, `..._closed_lot_interval_ends_at_close`, `no_gap_no_flag`, `preopen_quote_does_not_fill_gap_or_stats`, `preopen_limitation_lines`, `cycle_summary_counts_preopen_chase_and_unverified`; preopen: 고가 evidence, WARN 로그 | 추가 | #8, 손절 감시 공백, 장전 한계 문구 |
| 6 | docs `test_doc_rev4_preopen_no_reprice_and_report_policy` | 추가 | rev4 문서 needle(`CHASE_7PCT_PREOPEN`, `PREOPEN_UNVERIFIED`, `AUTO_BUY_US_RT_VERIFIED_CONTRACTS`, `USA20101_PREOPEN`, `USA20101_HIGH_SCOPE`, `09:25`, `max_replaces_per_session`, `손절 감시 공백`, `누락 거래일` 등)와 옛 설명(재주문 최대 3회, 누락일 복원) 제거 확인. 기존 docs needle은 제거하지 않았다 |
