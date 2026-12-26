# account1 미국 자동매수 LIVE-Oriented SHADOW (RT1)

2026-11-29 작성, 2026-11-30 단순화 구조(abu0002)로 개정, 2026-12-01 rev4(재주문 0회·장전 7% 검사)로 개정, 2026-12-24 S01 LIVE와 통합(S01 양보·토큰 정책·모니터 화면, 전략 변경 없음). VM 배포안: `docs/auto_buy_us_vm_deploy.md`. rev4 설계: `docs/superpowers/specs/2026-12-01-auto-buy-rev4-design.md`(rev3와 다른 부분은 rev4가 우선, 부록 B에 테스트 변경 목록). rev3 설계: `docs/superpowers/specs/2026-11-30-auto-buy-simplification-design.md`(rev3, 이전 설계 `2026-11-28-kiwoom-live-oriented-shadow-design.md`와 충돌하면 이 문서가 우선). 사용자 승인 범위는 **개발**이다.
VM 배포, 저널 Migration 실행, SHADOW 활성화는 **하지 않았고** 각각 별도 승인이 필요하다. LIVE는 구현하지 않았다.

## 무엇을 하나

- 스캐너가 만든 신호(정규 스케줄 스캔, Strict 통과)로 B00 / B00N / B01 세 전략이 **가상 매수**를 낸다. 전략별 가상 자금(sleeve)은 서로 독립이다. 신호는 하루 한 번 정규 스캔에서 최초 통과한 종목만 쓴다.
- D+1 개장 후 30분 안의 첫 유효 시세로 지정가 주문(`ENTRY`, Scanner 가격 +1%)을 만들고, 개장 후 60분(10:30 ET)까지 미체결이면 취소하고 끝낸다. **재주문은 하지 않는다**(`max_replaces_per_session = 0`, rev4). 사이클당 BUY는 `ENTRY` 1건이다. 매수는 개장 후 30분 안에 시작한 것만 허용하고 이월하지 않는다.
- **장전 검사(H2, rev4):** 09:25:00~09:29:30 ET에 계획 종목마다 프리마켓 시세를 1회 조회해, Scanner 가격 S의 107% 이상이면 그 신호를 영구 종료한다(`CHASE_7PCT_PREOPEN`). 검증 토큰이 없으면(기본) 모든 계획이 보류된다(`PREOPEN_UNVERIFIED`). 아래 "장전 검사" 절.
- Scanner 가격 **7% 미만**에서만 산다. 시세가 7%에 한 번이라도 닿으면 그 신호의 신규 매수를 영구 종료한다(`CHASE_7PCT`, 재주문은 없음).
- 체결 시 Scanner 손절가를 포지션 `initial_stop`으로 고정하고, 유효 시세가 손절가 이하이면 **즉시** 가상 청산(`STOP_EXIT`)한다. 가상 매도 주문의 지정가·재가격·이월은 없다.
- 결과는 전용 SQLite 저널에만 쌓고, 일일 운영 보고와 마일스톤을 만든다. 목적은 실주문 없이 LIVE 전환 전에 체결 가능성·관측 공백·호출 부하를 재는 것이다.

### 하지 않는 것

- **기본 OFF.** `AUTO_BUY_US_RT_MODE`의 기본값은 `OFF`다. 허용 값은 `OFF`, `SHADOW`뿐이다.
- **LIVE 거부.** `LIVE`를 포함한 그 밖의 값은 OFF로 처리하고 경고를 낸다. LiveExecutor는 구성 자체를 거부한다.
- **주문 TR 미호출.** `ust20000`, `ust20001`, `ust20003` 등 주문·취소 TR을 부르지 않고 `trading.kiwoom_orders`를 import하지 않는다. 조회(`usa20101`, 거래소 확정, 일 1회 계좌 참고 스냅샷)만 한다.
- S01(`trading/auto_stop`), 스캐너, 기존 수동·스캐너 매수 경로를 수정하지 않는다. S01 세션·429 계수도 건드리지 않는다.
- 실계좌 보유·현금을 판단에 쓰지 않는다 (가상 자금 기준). 실계좌 값은 참고 스냅샷일 뿐이다.
- 호가 기반 체결, WebSocket, 화면·API에서의 조작. SHADOW 체결 모델은 전량 체결만 만든다(부분체결 경로는 LIVE 대비용이며 테스트 대역 executor로만 검증).
- **기간·건수 충족은 LIVE 승인이 아니다.** 판정(verdict)은 `NOT_RECOMMENDED`, B01은 `NEED_MORE_DATA`, `live_approval=False`로 고정이며 자동으로 바뀌지 않는다 (아래 "운영 검증 일정").

### 제거된 기능 (2026-11-30 단순화)

| 제거 | 이유 / 대체 |
|---|---|
| 다중 작업자 인수(저널 lease)와 토큰 방식 보호 | 프로세스 수명 `flock` 하나로 대체. 살아 있는 프로세스는 잠금을 잃지 않는다 |
| 저널에 전송 간격·429를 예약하는 방식 | 간격·tick 상한은 메모리, 429는 `api_cooldown_until` 영속 + 재시작 60초 쿨다운 |
| 가상 매도 주문(50bp 지정가, 300초 재가격, 세션 3회, 이월, 컷오프 보류) | 손절가 이하 첫 유효 시세로 즉시 `STOP_EXIT` |
| 마감 트랜잭션과 마감 실패 보류 | 마감 뒤에는 만료와 직전 세션 보고 1건뿐(누락일 복원 없음, rev4). 이전 BUY 미해소 시 계획 전체 보류 |
| 알림 전송 중 표지 | 보낸 뒤에만 `notified=1`. 최소 한 번 전송 |

## 구성

| 파일 | 역할 |
|---|---|
| `trading/auto_buy_us/settings.py` | 환경변수(모드·저널·킬스위치·추가 휴장일)와 상수. LIVE 값 거부, S01 저널과 같은 경로면 OFF |
| `trading/auto_buy_us/signals.py` | 운영 DB 읽기 전용. 정규 스캔 완료 확인 후 신호 스냅샷을 저널에 기록, 최초 통과 판정 |
| `trading/auto_buy_us/strategy.py` | B00/B01 적격·등급 순위 (순수 함수) |
| `trading/auto_buy_us/sizing.py` | 수량, Entry Heat, Current Heat, 섹터, 열린 BUY 예약 (순수 함수) |
| `trading/auto_buy_us/decision.py` | 진입 계획, 개장 검사, 7% 상한(`cap7`)·재주문 검사(재주문 경로는 비활성: `max_replaces_per_session = 0`), 종료 조건, 손절 판정 (순수 함수) |
| `trading/auto_buy_us/market.py` | 조회 전용 어댑터. 시세·거래소 확정·계좌 스냅샷. S01 브로커를 `allow_orders=False`로 재사용하되 전용 클라이언트·세션 |
| `trading/auto_buy_us/limiter.py` | SHADOW 호출 제한(`CallBudget`, 메모리 간격·429 쿨다운·재시작 쿨다운)과 `ThrottledSession` |
| `trading/auto_buy_us/s01_guard.py` | S01 tick 진행 여부·정규장 감시 여부 확인 (읽기만) |
| `trading/auto_buy_us/monitor.py`, `web/auto_buy_us_api.py` | AUTO BUY MONITOR 조회 (`GET /api/auto-buy-us/monitor`, 저널 `mode=ro`, 쓰기 엔드포인트 없음) |
| `trading/auto_buy_us/worker.py` | 수명 flock `WorkerLock`, 복구 정합성 점검 `consistency_problems` |
| `trading/auto_buy_us/fill_model.py` | `CUR_V1` 체결 근거, 관측 공백(`has_gap`) |
| `trading/auto_buy_us/executor.py` | `ShadowExecutor`(브로커 호출 없음, 취소는 즉시 확인). LIVE는 생성 거부 |
| `trading/auto_buy_us/ledger.py` | 원자적 원장 함수(체결·취소 확인+재주문·가상 손절·늦은 체결 로트). 재주문 경로는 `max_replaces_per_session = 0`이라 비활성 |
| `trading/auto_buy_us/store.py` | 저널 SQLite 접근(DDL 없음, `mode=rw`, busy_timeout 2초), 트랜잭션, 이벤트 |
| `trading/auto_buy_us/schema.py` | 런타임 스키마 검증(읽기 전용), Migration 진입점 |
| `trading/auto_buy_us/journal_migrations/` | 저널 전용 Alembic (`abu0001`, `abu0002`, 버전 표 `abu_alembic_version`) |
| `scripts/auto_buy_us_journal_migrate.py` | 배포 작업: 백업·사전 점검·upgrade·사후 검증 |
| `trading/auto_buy_us/engine.py` | tick 오케스트레이션 (단일 작업자) |
| `trading/auto_buy_us/report.py` | 일 마감 성과, 지표, 마일스톤, 일일 운영 보고 |
| `trading/auto_buy_us/runner.py` | 스케줄러 진입점: 프로세스 잠금·스키마 확인·Engine 조립·알림 |
| `scheduler.py` | `auto_buy_us_rt_tick` 30초 `IntervalTrigger` 작업 1개 (`max_instances=1`, coalesce) |

- 테이블(`abu_` 접두사)은 저널에 **저널 전용 Migration으로만** 만든다. 런타임은 DDL을 실행하지 않는다. 운영 DB와 운영 Alembic(`alembic/`), S01 저널은 변경하지 않는다.
- 저널을 삭제·초기화하거나 과거 사본으로 덮어쓰지 않는다. 가상 자금 기준(`initial_cash`)이 사라지고 중복 방지가 깨진다.

## tick (30초, 뉴욕 시각 기준)

1. 모드 확인. `OFF`/`mode_block`이면 저널을 열지 않고 종료한다 (`mode_block`은 같은 내용을 하루 한 번 경고). 저널 경로 없음은 `NO_JOURNAL`, 스키마 미준비(`abu0002`가 아님)는 `SCHEMA_NOT_READY` (하루 한 번 경고).
2. 잠금: `<저널>.lock`에 `flock`을 시도한다. 못 잡으면 `BUSY`(다음 tick에 다시 시도). 잠금 파일이 이상하면 `LOCK_REFUSED`로 끝낸다(아래 "단일 작업자와 잠금"). 잠금 확인까지는 저널을 열지 않는다.
3. 잠금을 처음 잡은 직후 **복구 점검**(HTTP 없음)을 한다(아래 "재시작 복구"). 통과해야 정상 tick이 시작된다. 점검 실패는 `ERROR_HOLD`, DB 잠금 대기 초과는 `RECOVERY_RETRY`.
4. 킬스위치가 켜져 있으면 `KILLED`로 키움 호출 없이 DB 처리만 한다(기한이 지난 PLANNED → `BLOCKED(KILLED)`, 10:30 지난 WORKING 취소 확정).
5. 처리 순서: 만료(`_expire_due`: 마감이 지난 WORKING BUY → `EXPIRED`/`EXPIRED_UNOBSERVED`, 마감까지 남은 PLANNED → `NOT_STARTED`) → 시세 없이 가능한 정리(`CANCEL_REQUESTED`·`UNKNOWN` 확인, 개장 30분 기한이 지난 PLANNED → `NOT_STARTED`, 10:30이 지난 WORKING 취소) → **직전 마감 세션 일일 보고 1건(누락일 복원 없음)** → **장전 검사 단계**(09:25:00~09:29:30 ET 창에서 판정되지 않은 계획 종목의 프리마켓 시세 1회 조회와 판정, 창이 끝나면 판정 못 한 계획 `BLOCKED(PREOPEN_UNVERIFIED)`; 아래 "장전 검사" 절. 개장 뒤에는 시세 루프 전에 남은 계획만 보류 처리) → 정규장이면 시세 조회·체결·종료 조건·재주문·가상 손절, 마감 후면 신호 수집·진입 계획(BUY `PLANNED`)·신규 종목 거래소 확정·계좌 참고 스냅샷·가상 자금 초기화(`SLEEVE_INIT_PENDING`이면 재시도).
6. 시세 조회 대상은 매수 관리 중인 종목(매 tick, 30초)과 보유 종목(`NEEDS_REVIEW` 포함, 60초 간격)이다. 종목당 시세는 tick 안에서 한 번만 조회하고 그 종목의 모든 주문·포지션을 한 트랜잭션에서 처리한다. 종목마다 조회 전에 마감 시각을 다시 확인한다. 연속 오류 보류(`consecutive_errors` ≥ 5) 중이면 tick당 1건만 조회하되 가장 오래전에 조회한 종목부터 돌아간다(한 종목이 계속 무효여도 나머지 종목의 가상 손절 감시가 이어진다). 한 종목의 예상 밖 오류는 그 종목의 무효 시세(`QUOTE_ERROR`)로 남기고 다음 종목을 본다. 429·인증 실패·호출 상한은 이전처럼 그 tick의 조회를 모두 멈춘다. 단 **장전 검사 조회는 보류 중에도 그대로 보낸다**(보류는 개장 뒤 정규장 시세 루프에만 적용). 그 계획들은 개장 시점에 `ERROR_HOLD` 보류로 끝난다(`BLOCKED(ERROR_HOLD)`).
7. 오류 이벤트 기록, heartbeat(잠금 보유 PID·획득 시각 포함), 알림 outbox 전송(`WARN`/`URGENT`/`DAILY_REPORT`, 채널마다 최대 20건, 합계 3초까지만 기다림).

키움 호출은 모두 트랜잭션 밖에서 하고 결과를 받은 뒤 짧은 트랜잭션에 쓴다. 단, `ShadowExecutor`는 로컬 계산이라 종목 트랜잭션 안(주문별 SAVEPOINT)에서 `submit`/`observe`/`cancel`을 부른다.

### 단일 작업자와 잠금

- 잠금 파일은 `<저널>.lock` 하나이며 모든 작업자가 같은 파일을 쓴다. 0600, `O_NOFOLLOW|O_CLOEXEC`.
- 첫 SHADOW tick에서 `flock(LOCK_EX|LOCK_NB)`를 잡으면 **프로세스가 끝날 때까지 쥔다**(tick마다 풀지 않는다, 모드가 OFF로 바뀌어도 놓지 않는다). 프로세스가 죽으면 OS가 푼다. 같은 프로세스 안의 tick 겹침은 `runner._LOCK`이 막는다.
- `LOCK_REFUSED`: 잠금 파일이 심볼릭 링크, 일반 파일 아님, 하드 링크 2개 이상, 다른 사용자 소유, 열기·잠금 사이 inode 불일치, 예상 밖 flock 오류이거나, 잡은 뒤 파일이 삭제·교체되었을 때(`intact()`). 이 경우 HTTP 0, 저널 쓰기 0, runner가 `URGENT`(하루 한 번)를 보낸다. 사람이 확인하고 프로세스를 다시 시작한다.
- 한계: `intact()`는 **tick 시작 시에만** 확인한다. tick 도중 잠금 파일이 교체되면 새 작업자가 그 tick의 남은 부분과 겹칠 수 있다. 새 작업자의 HTTP는 시작 60초 쿨다운이 막는다.
- 멈춘(hang) 프로세스는 잠금을 계속 쥐어 자동매수가 멈춘다. 불확실하면 보류한다는 원칙에 맞으므로 받아들이며, heartbeat의 PID·시각을 외부에서 점검한다.
- heartbeat·worker 키는 tick이 끝(`_finish`)에서 갱신한다. 따라서 `ERROR_HOLD`(복구 보류), `RECOVERY_RETRY`, `LOCK_REFUSED`, `BUSY`로 끝난 tick은 갱신하지 않는다. 외부 heartbeat 점검은 오래된 heartbeat를 "보류 또는 멈춤"으로 읽고, `URGENT` 알림과 `recovery_hold` 키를 함께 확인한다.
- **운영 항목:** SHADOW 활성화 전에 실제 VM의 **로컬 디스크**에서 flock이 동작하는지 확인한다(NFS 금지). 앱 systemd 유닛과 uvicorn worker 수도 확인한다(worker가 여러 개여도 하나만 작업자가 된다).

### 재시작 복구 (잠금 획득 직후, HTTP 없음)

1. runtime `recovery_hold`가 있으면 곧바로 `ERROR_HOLD`.
2. `PRAGMA quick_check`가 `ok`이고 `OPEN` 포지션 수량이 연결된 BUY 체결 합과 같은지(abu0001 시절 로트는 진입 주문 체결과 비교) 점검한다. 저널을 읽지 못해도 보류한다. 이 점검(`consistency_problems`)은 `OPEN` 로트만 본다(`NEEDS_REVIEW` 로트는 제외). "(전략, 종목)마다 열린 BUY는 하나"는 복구 점검이 아니라 고유 인덱스(`abu_order_open`)가 강제하며 `schema_status`가 그 인덱스 존재를 검증한다.
3. 실패하면 `recovery_hold`를 영속 기록하고 `URGENT RECOVERY_FAILED`를 보낸다. 기록 실패(DB 잠금)면 이번 tick만 보류하고 다음 tick에 다시 점검하며 URGENT를 직접 보낸다. DB 잠금 대기 초과로 읽지 못하면 영속 보류하지 않고 `RECOVERY_RETRY`다.
4. 직전 작업자의 `api_phase`가 남아 있으면 `WARN API_PHASE_UNCLOSED`를 남긴다(응답을 다 받지 못하고 끝났다는 뜻, 감사용).
5. **쿨다운:** `max(잠금 획득 시각 + 60초, api_cooldown_until)`까지 HTTP를 보내지 않는다(`startup_cooldown_sec=60`, 테스트에서만 바꿀 수 있고 환경변수는 없다). 기준이 프로세스 시작이 아니라 잠금 획득 시각이라, 이전 작업자가 429를 기록하기 전에 죽어도 60초가 지켜진다. 쿨다운 중에도 `CANCEL_REQUESTED` 확인 등 로컬 처리는 한다.
6. 429 쿨다운을 저널에 기록하지 못하면 메모리 쿨다운은 그대로 걸고 `URGENT COOLDOWN_PERSIST_FAILED`를 남긴다. 저널에 쓸 수 없으면 URGENT는 알림기로 **직접** 보내며 프로세스 메모리에서 같은 키를 1시간 동안 중복 억제한다(재시작하면 초기화).

### 두 가지 보류 (서로 다르다)

| | `recovery_hold` (설계의 ERROR_HOLD, 영속) | 연속 오류 보류 (`consecutive_errors` ≥ 5, 일시) |
|---|---|---|
| 원인 | 복구 정합성·무결성 점검 실패 | 시세 조회·응답 오류가 연속 5회 |
| 막는 것 | **계획까지 전부**(tick이 `ERROR_HOLD`로 끝남) | 주문 시작(`BLOCKED(ERROR_HOLD)`)·재주문·가상 손절 실행. 계획은 막지 않음 |
| 해제 | **자동 해제 없음.** 사람이 키를 지운다 | 다음 유효 시세가 오면 오류 횟수가 풀린다 |

**`recovery_hold` 해제 절차:** 앱 중지 → 원인 확인(`RECOVERY_FAILED` 이벤트의 `reason`·`problems`, 저널 백업과 대조) → `sqlite3 <저널> "DELETE FROM abu_runtime WHERE key='recovery_hold'"` → 앱 시작. 앱을 켠 채로 지우지 않는다. 지운 뒤 첫 tick이 복구 점검을 다시 하고, 원인이 남아 있으면 다시 보류한다.

### 계획 보류 (`PLAN_HELD`, URGENT)

마감 뒤 다음 세션 계획을 만들기 직전에 다음 중 하나면 **모든 전략**의 계획을 보류하고 `URGENT PLAN_HELD`를 남긴다. 사유가 풀리면 다음 tick에 정상 계획한다.

- `OPEN_PRIOR_BUY`: 이전 세션의 BUY가 `PLANNED`/`WORKING`/`CANCEL_REQUESTED`/`UNKNOWN` 중 하나로 열려 있다(만료·취소 확정 실패, 미확정 주문).
- `RECOVERY_HOLD`: `recovery_hold` 키가 있다(방어 계층).

연속 오류 보류는 계획 보류 사유가 아니다. 시세 조회가 있어야 오류가 풀리므로 계획까지 막으면 교착된다.

### 알림 전송 (최소 한 번)

- 알림은 쓰기 트랜잭션 밖에서 보내고, 성공한 뒤에만 짧은 트랜잭션으로 `notified=1`로 표시한다. 실패·표시 실패는 다시 보낸다.
- **채널 분리:** Slack과 Telegram은 설정된 것만 각각 전송하고 결과도 따로 본다. 한쪽만 성공하면 `abu_runtime.notify_partial`에 남겨 실패한 채널만 다시 보내고, 모든 채널에 보낸 뒤 `notified=1`이 된다. 한 채널에 전달된 알림을 다른 채널이 24시간 넘게 못 보내면 그만둔다. 어느 채널에도 전달되지 않은 알림은 계속 남는다.
- **시간 제한:** 채널마다 별도 스레드가 한 묶음(20건)씩 보내고 tick은 전체 3초까지만 기다린다. 늦은 결과는 다음 tick이 거둔다. 스레드는 저널에 접근하지 않는다.
- **재시도 순서:** 채널은 첫 실패에서 그 묶음을 멈추고 0·60·120…최대 600초 쉰다. 아직 시도하지 않은 `URGENT`는 쉬는 중에도 보낸다. 시도가 적은 `URGENT`가 먼저이고 3번 이상 거절된 알림은 등급과 관계없이 뒤로 보내 다른 알림을 막지 않게 한다. 한 건이 60초 넘게 돌아오지 않으면 실패로 보고 새 스레드로 잇는다(채널당 3개까지). 멈춘 알림은 돌아올 때까지 다시 보내지 않으며, 늦게 성공해도 그 뒤의 실패로 정해진 채널 대기는 그대로다. 서로 다른 4건이 모두 돌아오지 않으면 그 채널은 하나가 끝나거나 재시작할 때까지 멈춘다.
- 저널에 쓸 수 없을 때의 직접 알림과 설정·스키마·잠금 알림도 같은 방식으로 채널별로 보낸다(대기 목록은 프로세스 메모리).
- 전송과 표시 사이에 프로세스가 죽으면 재시작 뒤 한 번 더 갈 수 있다. **외부 알림(Slack)은 최소 한 번 전송이며 중복될 수 있다.**

- **예외 (LIVE 선행 조건):** 지금은 `executor.submit`/`observe`/`cancel`을 종목별 쓰기 트랜잭션 **안에서** 부른다. `ShadowExecutor`는 브로커를 부르지 않으므로 SHADOW에서는 문제가 없지만, LIVE Executor를 만들기 전에 이 호출을 트랜잭션 밖으로 옮기고 `SENDING`/`UNKNOWN` 같은 중간 상태를 두어야 한다. 또 같은 tick에서 `cancel()` 호출을 주문당 한 번으로 중복 제거해야 하고, 이미 있는 늦은 체결 로트에 같은 tick 두 번째 늦은 체결이 더해지는 경우를 처리해야 한다. SHADOW executor가 보고하는 체결은 **주문 누적 수량**이며 엔진은 원장 누적과의 차이만 반영한다(늦은 부분체결 중복 반영 방지).

### 항목 단위 오류 격리

- 종목·주문 단위 원장 처리는 SAVEPOINT 안에서 하고, 실패하면 그 항목만 되돌린다.
- 되돌린 단계마다 `URGENT` `LEDGER_ERROR` 이벤트(`step`, 오류, 컨텍스트)를 남기고 **나머지 항목은 계속 처리한다.** 같은 tick에서 재시도하지 않는다.
- 알림 중복 억제 키는 `(step, 오류 종류 + 메시지 앞 200자)`다. 키마다 마지막 기록 시각을 `abu_runtime`의 `error_dedupe`에 두고 1시간(3600초) 안의 같은 키는 다시 기록하지 않는다. 1시간이 지난 키는 정리한다.
- SQLite 잠금 대기 초과(2초)는 `WARN LEDGER_BUSY`로 집계하고 다음 tick에 다시 처리한다.
- 예상 밖 tick 오류는 `URGENT` `TICK_ERROR`(같은 중복 억제)로 남긴다.
- account1 조회 스위치가 꺼져 있으면(`read_access_block_reason`) 원장 오류가 아니라 `WARN` `READ_BLOCKED`(같은 중복 억제)로 남긴다.

## 신호·주문 시점 정책

| 항목 | 정책 |
|---|---|
| 결정 스캔 | 거래일 D의 `ScanLog(market='US', triggered_by='scheduler', status='DONE')` 중 신호 마감(D 22:00 ET)까지 끝난 첫 스캔. 수동 스캔은 쓰지 않는다 |
| 신호 행 | 해당 스캔 구간에 저장된 US 행, `strict_filter_passed is True` |
| 수집 실패 | 수집 전에 다른 US 스캔이 시작됐으면 그날 `MISSED`. 마감까지 결정 스캔이 없으면 `NO_SIGNAL_SCAN`. 둘 다 D+1 신규 매수 없음. 수집 상태를 기록하는 트랜잭션에서 `WARN` 이벤트(`SIGNAL_DAY_MISSED` / `NO_SIGNAL_SCAN`)를 하루 한 번 남긴다 |
| 신호 유효기간 | D+1 정규장 1회 |
| 판단가·지정가 | 판단가 S = 스캔 `price`(D 종가). 최초 지정가 = `floor_cent(S × 1.01)`. 재주문 지정가 = `min(floor_cent(P × 1.01), cap7)`, `cap7`은 S×1.07보다 작은 가장 큰 센트 가격(S=$100이면 $106.99). 7% 이상 가격의 주문은 구조적으로 만들어지지 않는다. 재주문 지정가는 재주문 코드가 비활성이라(`max_replaces_per_session = 0`) 운영에서는 쓰이지 않는다 |
| 수량 | D 저녁 계획 시점에 전략 가상 자금과 판단가로 계산. 주문 시작 직전에 `슬리브 현금 − 같은 전략의 다른 열린 BUY 예약분(WORKING/CANCEL_REQUESTED/UNKNOWN, 잔량×unit_cost(지정가))`이 이 주문의 `qty×unit_cost(지정가)`보다 적으면 `BLOCKED(INSUFFICIENT_CASH)`(선착순: 다른 `PLANNED`는 세지 않는다) |
| 주문 생성 | D+1 개장 후 **첫 유효 시세**(시각 ≥ 개장, 120초 이내) 수신 시. 개장 검사: `price ≤ stop`이면 `SKIPPED_OPEN`(`OPEN_BELOW_STOP`), `(price−stop)/price < 3%`이면 `SKIPPED_OPEN`(`OPEN_R_TOO_SMALL`), `price ≥ S×1.07`이면 `SKIPPED_OPEN`(`CHASE_7PCT`, 영구 종료), `USA20101_HIGH_SCOPE` 토큰이 있고 검증된 `high_pric ≥ S×1.07`이어도 같다. 그 전에 장전 검사(`CHASE_7PCT_PREOPEN`/`PREOPEN_UNVERIFIED`)를 통과해야 시작한다 |
| 개장 검사 시세 부재 | 개장 후 30분 안에 유효 시세가 없으면 `NOT_STARTED`(관측 불명). 이 만료는 시세 조회보다 먼저 돌므로 재시작·늦은 tick이어도 기한 뒤에는 시작하지 않는다 |
| 체결 근거 | 시세 `as_of`가 주문 생성 시각의 분보다 엄격히 이후이고 수신 시각도 이후인 것만. 주문 생성에 쓴 시세는 체결 근거가 아니다 |
| 마감 이후 시세 | `as_of` 또는 수신 시각이 그날 정규장 마감 이후이면 `invalid_reason=AFTER_CLOSE`로 기록만 하고 체결·손절·마지막 가격에 쓰지 않는다 (연속 오류로 세지 않음) |
| 관리 창과 만료 | 정상 경로는 10:30 ET(개장+60분, 조기폐장일도 같다)에 남은 주문을 취소(`WINDOW_END`)한다. 매수 주문은 다음 날로 이월하지 않는다. 재시작 지연 등으로 10:30 처리를 못 한 WORKING만 D+1 정규장 마감에 `EXPIRED` / `EXPIRED_UNOBSERVED`(관측 공백 여부)로 만료한다 |
| 손절가 | 체결 시 Scanner `stop_loss`를 `initial_stop`으로 고정, 이후 바꾸지 않는다 |
| 전략 간 중복 | 같은 종목을 여러 전략이 각자 가상 보유할 수 있다. 같은 전략 안에서는 보유 중 종목 재진입 없음 (`HELD`) |
| 섹터 | 상한 35%. 섹터를 알 수 없으면 매수 계획 차단 (`SECTOR_UNKNOWN`) |
| Current Heat | 보고일에 유효 시세가 없는 포지션이 있으면 값을 내지 않고 `UNPRICED`. 표시·경고 전용이며 매수를 막지 않는다 |
| 최초 통과 판정 | 이전 세션에 Strict 통과 기록이 있으면 `ALREADY_PASSED`. 알 수 없으면 `FIRST_PASS_UNKNOWN` (아래 규칙) |

### 신호 수집·계획 보조 규칙

| 항목 | 동작 |
|---|---|
| 한 스캔의 중복 티커 | 같은 티커 행이 여러 개이면 Strict 통과 행을 남기고 `DUPLICATE_TICKER_ROWS` 경고 이벤트를 남긴다 |
| 수집 공백과 최초 통과 | 최초 탐지일을 **포함해** 전일까지 중 수집(`CAPTURED`)되지 않은 거래일이 하나라도 있으면(`CAPTURE_GAP`) 최초 통과 여부는 **불명**(`first_strict_pass=NULL`)이다. 수집 시작 이전 탐지(`BEFORE_COLLECTION`), 결정일 이후 탐지(`DETECTED_AFTER_DAY`)도 불명. 불명은 `FIRST_PASS_UNKNOWN`으로 B00·B01 모두 적격에서 제외한다 |
| 원장 단계 오류 | 위 "항목 단위 오류 격리": `URGENT` `LEDGER_ERROR` 후 계속 |
| 호출 제한 | SHADOW 전용 `CallBudget` 하나를 **프로세스 전체가 공유**한다(`runner._budget`). tick마다 새로 만들지 않아 429 쿨다운과 호출 간격이 tick을 넘어 유지된다 |

## 장전 검사 (H2, rev4)

개장 전에 프리마켓에서 이미 Scanner 가격 S의 107% 이상이면 정규장 시작 전에 그 신호를 끝낸다.

- **창:** 09:25:00 ≤ t < 09:29:30 ET (KST 22:25~22:29 또는 23:25~23:29로 KST 09~10시 피크와 겹치지 않음). 09:24:59 tick은 조회하지 않는다.
- **대상과 호출:** 당일 `PLANNED` BUY의 종목. 같은 종목을 여러 전략이 계획해도 **종목당 응답 1건을 공유**한다(7%이면 두 계획이 함께 종료, 무효이면 둘 다 보류). 기존 `usa20101`을 쓰고 새 API는 없다. 유효 응답 1건을 받으면 그 종목은 끝이다.
- **판정:** 유효 관측이고 `P ≥ S×1.07` → `SKIPPED_OPEN(CHASE_7PCT_PREOPEN)`(영구 종료). 유효이고 `P < S×1.07` → 통과, 정규장 첫 유효 시세 검사로 간다. **응답이 무효이면 그 종목만 즉시 `BLOCKED(PREOPEN_UNVERIFIED)`** (다른 종목은 계속). 관측은 `abu_quotes`에 `source='PREOPEN'`으로 남는다.
- **보내지 못했을 때:** 예산 부족·429·쿨다운 때문에 아직 보내지 못한 종목은 창 안의 다음 tick에서 다시 시도하고, 창 끝(09:29:30)까지 응답이 없으면 그 시점에 `BLOCKED(PREOPEN_UNVERIFIED)`다. 재시작한 프로세스가 창 중간에 시작해 60초 쿨다운 때문에 창 안에 보내지 못하면 그날 그 종목은 보류(H2)이며 시작하지 않는다.
- **시도 표지 (불확실하면 당일 매수 포기):** 장전 조회를 보내기 전에 `abu_quotes`에 시도 표지(`source='PREOPEN_SENT'`, `valid=0`)를 짧은 트랜잭션으로 남긴다. 표지 기록이 실패하면 보내지 않는다(아직 시도하지 않았으므로 창 안 다음 tick에 재시도). 결과(시세)를 받지 않은 것이 확실한 경우(예산·쿨다운으로 미전송, 429 거절, 토큰 재발급 단계 예산 부족)에만 `PREOPEN_NOT_SENT` 행으로 표지를 무효화해 창 안 재시도를 허용한다. 요청을 보낸 뒤의 타임아웃·조회 오류는 무효 `PREOPEN` 결과로 기록되어 보류다. 표지 뒤에 결과(`PREOPEN`)도 무효화 행도 없으면(응답 기록 tx 실패, 무효화 기록 실패, 전송 중 중단·인증 실패) **다시 조회하지 않고** 그 종목을 그날 `BLOCKED(PREOPEN_UNVERIFIED)`로 끝낸다. 재시작 뒤에도 `abu_quotes`로 다시 계산하므로 유지된다. 보고서·시세 통계·감시 공백은 `source LIKE 'PREOPEN%'` 행을 모두 뺀다.
- **수신 기한:** 창 끝 `min(09:29:30 ET, 개장)` 이후에 받은 응답은 시세 시각과 관계없이 무효(`late_response`)이며 그 종목은 보류다. 창이 끝난 뒤 저장된 결과로 판정할 때도 같은 기한을 다시 적용한다.
- **시작 직전 토큰 재확인:** 장전 통과 기록이 있어도 신규 매수를 시작하는 tick의 설정에 `USA20101_PREOPEN`이 없으면 `BLOCKED(PREOPEN_UNVERIFIED)`다. 고가 검사도 그 tick 설정의 `USA20101_HIGH_SCOPE` 기준이다.
- **유효 관측 조건:** (1) `USA20101_PREOPEN` 토큰이 설정됨, (2) 종목·거래소가 요청과 같고 가격이 양수, (3) `dt`가 당일 세션 날짜, (4) 시세 시각(`dt`+`bid_tm`)이 04:00 ET 이상이고 개장 시각 미만, (5) 수신 시각 기준 나이가 120초 이하(과도한 미래 시각도 무효).
- **토큰이 없는 기본 설정:** `AUTO_BUY_US_RT_VERIFIED_CONTRACTS`가 비어 있으면(기본) 장전 HTTP를 보내지 않고 모든 계획이 `BLOCKED(PREOPEN_UNVERIFIED)`가 된다. 주문 0건이며 엔진은 정상이다. 오류 알림 폭주 없이 `WARN`(`PREOPEN_UNVERIFIED_CONTRACT`) 이벤트가 하루 1건(1시간 dedupe) 남는다. 이는 의도된 안전 기본값이다.
- **한계:** 프리마켓 전 구간의 고점은 확인할 수 없다(1회 관측). 보고서에 `프리마켓 고점 미확인(1회 관측)`을 항상 적는다.
- **정규장 첫 시세 7% 재검사:** 현재가에 더해, `USA20101_HIGH_SCOPE` 토큰이 있으면 검증된 `high_pric ≥ S×1.07`도 `SKIPPED_OPEN(CHASE_7PCT)`다(그 고가는 전이 evidence에 기록). 토큰이 없으면 현재가로만 판정하고 보고서에 `정규장 고가 미검증`을 적는다. 7%는 **추가 매수 금지** 조건일 뿐 보유분 매도 조건이 아니다.

### 검증 토큰과 VM 확인 절차

`AUTO_BUY_US_RT_VERIFIED_CONTRACTS`(쉼표 구분, 기본 빈 집합)에는 **실제 VM 증거를 확인한 뒤에만** 토큰을 넣는다. 키움이 프리마켓 시세를 지원할 수 있다는 것(지원 가능성)은 응답 계약을 검증했다는 것과 다르다. 토큰이 없으면 그 시세는 검증되지 않은 것으로 보고, 모르는 토큰은 무시하며 경고를 남긴다. S01의 `AUTO_STOP_US_VERIFIED_CONTRACTS`와 같은 방식이다. VM 확인은 조회 전용(주문 없음)이고 별도 승인 후 운영자가 한다. **S01 LIVE 중에는 별도 프로세스에서 토큰을 발급하지 않는다**(`scripts/auto_stop_readonly_probe.py` 사용 금지, `docs/auto_stop_sell.md` G7). 실행 중인 서버의 스캔 카드 매수 창 시세(`GET /api/scanner-orders/quote`, 공용 토큰, `usa20101`)로 확인한다. 절차는 `docs/auto_buy_us_vm_deploy.md` 3단계.

| 토큰 | VM에서 확인할 것 | 결과의 의미 |
|---|---|---|
| `USA20101_PREOPEN` | 09:25 ET에 몇 종목을 조회해 `dt`=당일, `bid_tm`이 04:00~09:29 ET 사이에서 분 단위로 갱신, `cur_prc`가 키움 앱의 프리마켓 가격과 같은지, 그리고 `dt`+`bid_tm`을 ET로 해석하는 것이 맞는지(시간대 해석) | 모두 만족하면 토큰을 켜 프리마켓 판정을 쓴다. 아니면 켜지 않는다(모든 계획 보류). |
| `USA20101_HIGH_SCOPE` | 개장 직후 `high_pric`가 앱의 (a) 정규장 고가인지, (b) 프리마켓 포함 당일 고가인지, (c) 그 외인지 | (a) 또는 (b)로 확인되면 켠다(정규장 고가 검사 사용). (c)이거나 모르면 켜지 않는다. |

프리마켓 시세가 없으면(`USA20101_PREOPEN` 확인 불가) SHADOW 매수는 0건이므로 활성화하지 않고, VM 결과를 보고해 정책(정규장 첫 시세·고가 판정 H1, `usa06011` 분봉 프리마켓 봉 확인, 시작 시각 조정)을 재검토한다. 이는 설계 변경이라 승인이 필요하다.

## rev4 결정과 리뷰 결함 수정 요약 (2026-12-01)

- **재주문 0회:** `max_replaces_per_session = 0`. 최초 지정가(`floor_cent(S×1.01)`) 1회만 내고 10:30까지 미체결이면 취소하며 이월하지 않는다. 재주문 코드는 남기되 비활성이다. **다시 켜려면 rev4 설계 3장 #1(취소 대기 중 영구 7% 종료 조건 보존)을 먼저 고쳐야 한다.** 구 저널에 남은 `CANCEL_REQUESTED(REPRICE)`는 재시작 후 시세 없이 확정되며 REPLACE는 만들지 않는다. 사유 우선순위: 유효 시각 `t_eff`가 해당 세션 10:30 ET 이후이거나 이전 세션 주문이면 `WINDOW_END`가 먼저, 아니면 `REPLACE_LIMIT`(한도 0 소진)이다.
- **10:30 이후 체결 추론 금지(#2):** 10:30 ET 이후에는 가상 체결을 추론하지 않고 바로 `WINDOW_END` 취소를 요청한다. executor가 취소 결과로 보고한 체결은 마감 뒤에도 기록한다.
- **오류 보류 해제 첫 시세(#4):** 연속 오류 보류 뒤 처음 받은 유효 시세(회복 시세)는 그 시세로 손절·급변 재확인을 적용한다. 단 **새 매수 시작은 그 시세에서도 보류**(`BLOCKED(ERROR_HOLD)`)한다.
- **인증 재시도 시각(#7):** 인증 실패의 60초 재시도 제한은 tick 시작이 아니라 실패를 관측한 시각 기준이다.
- **WorkerLock fork 안전(#5):** 잠금을 획득한 PID(`owner_pid`)를 기록하고, fork된 자식은 부모의 flock을 쥔 것으로 보지 않으며 fd만 닫고 **부모의 잠금을 풀지 않는다**(`os.register_at_fork`).
- **KST 09:00 가드(#6):** `[09:00 − 여유, 10:00)` KST에 HTTP를 보내지 않는다. 여유 = 요청 timeout + 1초. SHADOW 요청 timeout은 `min(KIWOOM_TIMEOUT_SECONDS, 5초)`이므로(2026-12-24, 이전 15초) 여유는 6초다. 10초는 timeout이 전달되지 않을 때만 쓰는 폴백이다.
- **abu0002 Migration(#3):** v2 구조 검증을 커밋 전(리비전 트랜잭션 안)에 한다. 커밋 뒤 단계(권한 정리·스키마 검증·사후 검증)가 실패하면(`PostCommitVerifyFailed`) 롤백·자동 복원하지 않고 종료 코드 4와 백업 경로를 출력하며, 운영자가 **백업에서 복원**하고 그동안 런타임은 `SCHEMA_NOT_READY`로 막는다.
- **미확정 BUY 사이클(#8):** 열린 BUY(`PLANNED`·`WORKING`·`CANCEL_REQUESTED`·`UNKNOWN`)가 남은 사이클은 청산 집계에서 제외한다(현금·실현손익·MDD 불변).
- **보고서(R4):** 직전 마감 세션 하루만 생성, 누락일은 `누락 거래일: … (N일)`로 표시만(정상 거래일·손익 0으로 보지 않음), 손절 감시 공백(간격 >300초)은 `손절 감시 공백: N건 [종목]`과 날짜 `INCOMPLETE`(`데이터 부족: 성과 확정 불가`).
- **S01 보호(R6):** 예산 순위는 보유 포지션 손절 감시 → 진행 중 BUY → 장전 검사·신규 시작. SHADOW 자체 제한(초당 1회, KST 09~10시 0회, 429 쿨다운)은 유지한다. 손절 조회 간격 60초는 변경 없다. **S01 우선권 미보장**: App Key 공통 승인기가 없으므로 이것은 활성화 선행 조건으로 남는다.

### SHADOW 활성화 조건 (rev4 9장, 각각 별도 승인)

1. VM 조회 확인: `USA20101_PREOPEN`, `USA20101_HIGH_SCOPE` (위 절). 프리마켓 시세가 없으면 정책 재검토.
2. VM flock 확인: 저널이 로컬 디스크인지(NFS 금지), systemd·uvicorn worker 수와 fork 방식.
3. 운영 저널 Migration: abu0002, 모드 OFF, 백업, `--check` 먼저.
4. App Key 공통 승인기: 설계·검증과 S01 변경 승인.
5. 모니터링: heartbeat 정체 시 URGENT·`recovery_hold` 확인 절차.
6. 모드 전환 승인: `AUTO_BUY_US_RT_MODE=SHADOW`. LIVE는 여전히 거부한다.

## 상태 머신

### 매수 주문 (SHADOW)

S = Scanner 가격(판단가), P = 현재 유효 시세, K = Scanner 최초 손절가.

```
PLANNED ──(첫 유효 시세, 개장 검사 실패)──────────> SKIPPED_OPEN (OPEN_BELOW_STOP / OPEN_R_TOO_SMALL)
PLANNED ──(장전 창 09:25~09:29:30, 프리마켓 P ≥ S×1.07)──> SKIPPED_OPEN (CHASE_7PCT_PREOPEN)
PLANNED ──(장전 유효 관측 없음·토큰 없음)────────> BLOCKED (PREOPEN_UNVERIFIED)  (그 종목만)
PLANNED ──(정규장 첫 시세 P ≥ S×1.07, 또는 검증된 고가 ≥ S×1.07)──> SKIPPED_OPEN (CHASE_7PCT)
PLANNED ──(개장 후 30분 유효 시세 없음)───────────> NOT_STARTED(NO_VALID_QUOTE_30M)  (관측 불명)
PLANNED ──(마감까지 남은 PLANNED)─────────────────> NOT_STARTED(NO_VALID_QUOTE)
PLANNED ──(오류 보류 중 유효 시세)────────────────> BLOCKED(ERROR_HOLD)
PLANNED ──(킬스위치 중 30분 기한·마감 도래)───────> BLOCKED(KILLED)
PLANNED ──(개장 검사 통과, 가상 현금 부족)────────> BLOCKED(INSUFFICIENT_CASH)
PLANNED ──(첫 유효 시세, 개장 검사 통과)──────────> WORKING (kind=ENTRY, 지정가 floor_cent(S×1.01))
WORKING ──(체결 근거 시세: P ≤ 지정가)────────────> FILLED   (전량, 체결가 = 지정가)
WORKING ──(종료 조건)─────────────────────────────> CANCEL_REQUESTED (사유)
WORKING ──(재주문은 비활성: max_replaces_per_session = 0)  (REPRICE 요청은 만들어지지 않는다)
CANCEL_REQUESTED ──(취소 확인)────────────────────> CANCELLED  (REPLACE는 만들지 않는다)
CANCEL_REQUESTED(REPRICE, 구 저널에 남은 것) ──(재시작 후, 시세 불필요)──> CANCELLED (t_eff ≥ 10:30 또는 이전 세션이면 WINDOW_END, 아니면 REPLACE_LIMIT)
CANCEL_REQUESTED ──(취소 확인, 같은 tick 유효 시세 없음)──> 상태 유지, 다음 tick에 확인부터 (예약 유지)
CANCEL_REQUESTED ──(executor가 확정 불가)─────────> UNKNOWN
UNKNOWN ──(확정 상태 보고)────────────────────────> FILLED / CANCELLED (REPLACE는 만들지 않는다)
WORKING ──(마감 도래, 10:30 처리를 못 한 경우, 관측 공백 없음/있음)──> EXPIRED / EXPIRED_UNOBSERVED
```

- 열린 BUY 상태는 `PLANNED`, `WORKING`, `CANCEL_REQUESTED`, `UNKNOWN` 넷이다. (전략, 종목, BUY)마다 열린 주문은 하나이므로 `CANCEL_REQUESTED`·`UNKNOWN`이 남아 있으면 구조적으로 새 주문을 만들 수 없다. 이 넷은 모두 현금·위험 예약을 유지한다(잔량 × `unit_cost(지정가)`).
- **새 BUY는 `PLANNED` → `WORKING`뿐이다**(rev4). 재주문 경로("취소 확인 + REPLACE" 한 SAVEPOINT)의 코드는 남아 있지만 `max_replaces_per_session = 0`으로 꺼져 있다. 다시 켜려면 먼저 rev4 설계 3장 #1(취소 대기 중 영구 7% 종료 조건 보존: `CANCEL_REQUESTED(REPRICE)` 동안 관측한 7%를 기록하지 않아, 확인 시점 재검사 가격이 낮으면 REPLACE가 생길 수 있음)을 고쳐야 한다.
- **남은 `CANCEL_REQUESTED(REPRICE)`:** rev3 저널에 남은 것은 재시작 후 시세 없이 확정되고 REPLACE는 만들지 않는다. 사유는 `t_eff` ≥ 해당 세션 10:30 ET이거나 이전 세션 주문이면 `WINDOW_END`가 먼저, 아니면 `REPLACE_LIMIT`이다(어느 경우도 REPLACE 아님).
- **매수 사이클 = 계획 1건**(`decision_id`). ENTRY 1건(REPLACE 0건). 사이클 상태는 주문 행에서 계산한다(열린 주문 있음 = 진행, 주문이 있고 열린 주문이 없음 = 영구 종료). 그래서 종료된 사이클은 다시 열리지 않는다(7%에 닿은 뒤 가격이 내려와도).
- 같은 tick 처리 순서: (10:30 이후면 `WINDOW_END` 취소가 먼저, 체결 추론 없음) → 체결 판정 → 종료 조건.
- **10:30 ET 이후 가상 체결을 추론하지 않는다**(rev4). 마지막 취소 확인에서 executor가 보고한 체결(`CancelResult.fill_qty`)은 마감 뒤에도 그대로 기록한다.
- 시각 판정(시작 30분, 10:30)은 `max(쓰기 시각, 시세 수신 시각)`으로 한다. 10:29:59에 보낸 조회가 10:30:01에 돌아오면 체결 추론 없이 `WINDOW_END`로 끝낸다.
- 관측 공백: WORKING 동안 그 종목의 유효 시세 간격이 5분(`gap_max_sec=300`)을 넘은 구간이 하나라도 있으면. 그 구간의 지정가 이하 거래를 알 수 없으므로 정상 미체결로 세지 않는다. 장 마감 만료는 엔진이 `EXPIRED_UNOBSERVED`로 기록하고, 10:30 `WINDOW_END`로 끝난 미체결은 상태가 `CANCELLED`로 남으므로 **보고가** 주문별 WORKING 구간(생성~min(종료, 10:30))의 `abu_quotes`로 같은 공백 판정을 해 미관측으로 센다(체결률 분모 제외, 일일 보고의 미관측 건수에 포함).
- 종료 상태는 바뀌지 않는다 (트리거로 UPDATE/DELETE 거부). 정정은 새 `abu_system_events` 기록으로만 한다.
- 진입 판단(`abu_decisions.verdict`)은 `PLANNED`, `INELIGIBLE`, `HELD`, `RANK_CUT`, `SIZE_ZERO`, `EXCHANGE_UNRESOLVED` 등으로 남는다.

### 종료 조건과 사유 (`end_reason`)

체결 판정 뒤 위에서부터 먼저 걸리는 것을 적용한다.

| 조건 | 처리 | 사유 |
|---|---|---|
| 목표 수량 전부 체결 | 종료 | 마지막 주문 `FILLED` |
| P ≤ K | 잔량 취소 요청, 체결분은 가상 손절 | `STOP_REACHED` |
| P ≥ S × 1.07 (정규장) | 잔량 취소 요청, **영구 종료** | `CHASE_7PCT` |
| now ≥ 10:30 ET (개장 + 60분, 조기폐장일도 같다) | 남은 주문 취소 요청 | `WINDOW_END` |
| (재주문 검사 실패 `RISK_LIMIT`/`INSUFFICIENT_CASH`) | 재주문이 꺼져 있어 운영에서는 발생하지 않는다 | — |
| 재주문 없음, 미체결 | 10:30까지 유지한 뒤 | `WINDOW_END` |
| 취소·체결 결과 불명확 | **종료하지 않는다.** 재주문 없이 예약 유지, 계속 확인 | — |

방어 사유(실제로는 도달하기 어렵다): `REPLACE_LIMIT`(REPLACE 한도 0. 구 저널의 남은 `CANCEL_REQUESTED(REPRICE)`가 10:30 전 같은 세션일 때만 나온다. 10:30 이후·이전 세션이면 `WINDOW_END`가 우선), `SUBMIT_*`(executor가 주문을 거부).

- 가격 한도: 재주문 지정가 `L = min(floor_cent(P×1.01), cap7)`, `cap7 = ceil_cent(S×1.07) − $0.01`(S×1.07보다 작은 가장 큰 센트 가격). S=$100이면 `cap7`은 $106.99다. `P == S×1.07`은 종료, `P == cap7`은 허용이다. 계산은 `Decimal`, 비교는 반올림 전 값이다.
- (재주문 비활성 — 아래는 재주문을 다시 켤 때의 규칙) 재주문 수량: 계획 위험·종목 15%·섹터 35%·Entry Heat 4%·현금 한도 안으로 줄이고, 상한은 `계획 목표 − 사이클 누적 체결`이다(한도 여유가 회복되면 수량이 다시 커질 수 있다). 0이면 위 사유로 종료.
- **현금 확인의 비대칭(의도):** 주문 **시작** 시점 현금 검사는 선착순이다(같은 전략의 다른 `PLANNED` 주문은 예약으로 세지 않는다). 재주문 여유(`reprice_room`, 재주문 비활성이라 현재 미사용)는 열린 BUY 네 상태를 모두 예약으로 센다. 과다 사용은 생기지 않는다.

### 미확정 주문 (`CANCEL_REQUESTED`·`UNKNOWN`)

| 상황 | 처리 |
|---|---|
| 취소 요청 후 확인 없음 | 상태 유지, 다음 tick에 다시 확인. 재주문·예약 해제 없음 |
| executor가 확정 불가로 답함 | `UNKNOWN`. 재주문 없음, 예약 유지 |
| 10:30이 지나도 미확정 | 상태·예약 유지, `URGENT ORDER_UNRESOLVED` |
| 장 마감 뒤에도 미확정 | 만료하지 않는다. 다음 계획 전체 보류(`PLAN_HELD`) |
| 나중에 체결로 확정 | 체결을 그대로 반영(늦은 체결 규칙은 아래) |

### 포지션과 가상 손절

```
OPEN ──(유효 시세 ≤ initial_stop)──────────────────> CLOSED(STOP)         (SELL STOP_EXIT 생성과 동시에 FILLED)
OPEN ──(급변 25%+ 이면 같은 tick 재조회, 일치)────────> CLOSED(STOP)         (기준 = 두 번째 시세)
OPEN ──(재조회 불일치)────────────────────────────> NEEDS_REVIEW (가격만 감시)
늦은 체결 로트(OPEN) ──(체결 반영 뒤 첫 유효 시세, 가격 무관)──> CLOSED(STOP_LATE_FILL)
```

- 체결가 = 기준 시세(가공하지 않은 값). 매도 대금 = 수량 × `unit_proceeds(기준 시세)`로 슬리피지 10bp·수수료·세금은 **한 번만** 적용한다.
- 갭다운이면 손절가가 아니라 그 시세로 청산한다. 컷오프·이월·재가격은 없다.
- 부분체결 중 손절: 잔량은 즉시 `CANCEL_REQUESTED(STOP_REACHED)`로 사이클을 종료하고(이후 매수 없음), 지금까지 체결분은 같은 tick에 청산한다. 같은 tick에 체결된 수량도 같은 시세로 판정한다(갭다운 포함).
- 늦게 확인된 체결(취소 확인 전 체결 보고, `UNKNOWN`이 체결로 확정)은 빠짐없이 `abu_fills`에 기록하고, 닫힌 포지션은 건드리지 않고 **새 로트**(`OPEN`, 같은 K)로 연다. 그 로트는 체결을 반영한 뒤 받은 첫 유효 시세에서 `STOP_LATE_FILL`로 청산한다.
- 확정된 청산은 바뀌지 않는다: `CLOSED` 포지션의 UPDATE·DELETE는 트리거(abu0002)가 거부하고, 같은 로트는 한 번만 청산된다.
- 보고서 고정 문구(가상 손절 가정): "가상 손절은 손절가 이하 첫 유효 시세(급변 시 재확인 시세)로 즉시 청산된다고 가정한다. 실제 S01은 지정가 매도·재가격·미체결·이월이 있어 체결 가격과 시점이 다를 수 있다."

### NEEDS_REVIEW 운영 절차

- `NEEDS_REVIEW` 포지션은 감시 대상(보유)에 포함된다. 유효 시세를 받으면 `last_valid_price`/`last_valid_at`만 갱신하고 손절 판정·가상 매도는 하지 않는다. 그래서 그 전략의 일 성과는 평가되고(`COMPLETE` 가능) 보고에 계속 나온다.
- **자동 해소는 없다. 어떤 경로도 이 포지션을 자동으로 청산하지 않는다.** 포지션은 Entry Heat와 섹터 한도를 계속 차지한다.
- 운영자는 `POSITION_NEEDS_REVIEW` 이벤트(사유: 급변 재확인 불일치)를 확인하고 원인을 기록한다. 해당 전략의 지표(손실 청산 누락, Heat 점유)를 해석할 때 이 포지션을 감안한다.
- 해소(가상 청산·정정)는 향후 별도 수동 절차로 설계한다. 지금은 저널을 손으로 고치지 않는다(종료 상태·삽입 전용 표는 트리거로 막혀 있다).

## 호출 제한 (`limiter.py`)

account1 App Key 단위 조회 한도(초당 5회, 피크 3회)를 S01·주문·화면 조회와 공유하므로 SHADOW는 스스로 낮게 제한한다. 간격·tick 상한은 **메모리**에서 관리한다(단일 작업자).

| 규칙 | 값 |
|---|---|
| SHADOW 전체 | 초당 1회 이하 (`calls_per_sec=1.0`) |
| TR별 | 각 TR 초당 1회 이하 (`per_tr_per_sec=1.0`, 개별 한도 확인 전 보수값) |
| tick 당 상한 | 20회 (`max_calls_per_tick`) |
| 감시 종목 상한 | 40종목 (`max_watch`). 초과분은 그 주기 건너뜀 |
| 종목별 조회 간격 | 보유 종목 60초, 매수 관리 중인 종목은 매 tick(30초). 같은 tick에서 시세는 종목당 1회이고 전략들이 공유 |
| 피크 시간 | KST 09:00~10:00에는 SHADOW 조회 0 |
| 429 | 즉시 그 tick 조회 중단, 60초 쿨다운(메모리), 저널 `api_cooldown_until`에 영속(늘리기만), `abu_api_calls`에 집계. 재시도 루프 없음. 영속에 실패하면 메모리 쿨다운 + `URGENT COOLDOWN_PERSIST_FAILED` |
| 전송 직전 재검사 | 피크 → 쿨다운 → tick 상한 → 간격 대기 → **대기 뒤 같은 검사를 다시** → 전송 (08:59:59 대기 → 09:00:00 전송 없음). 전송 경로에는 DB 접근이 없다 |
| 실제 전송 경계 재검사 | 세션에 장착된 재시도 0 어댑터가 `send()` 진입에서 피크(여유 = 요청 timeout + 1초)·쿨다운을 **대기 없이 한 번 더** 검사한다(`check_send`). acquire 통과 뒤 전송 전에 금지 시간에 들어가면 보내지 않고 `budget_skip`으로만 센다(`sent` 아님) |
| 재시작 쿨다운 | `max(잠금 획득 + 60초, api_cooldown_until)`까지 HTTP 0 (위 "재시작 복구") |
| 미확정 전송 표지 | tick의 **첫 HTTP 전에** runtime `api_phase`(pid·잠금 획득 시각·시작 시각)를 기록하고 tick이 정상 종료되면 지운다. 기록에 실패하면 그 tick은 HTTP를 보내지 않는다. 전송마다 쓰지 않는다 |
| 리다이렉트·재시도 | 따라가지 않음(3xx는 오류, 본문 미사용), 어댑터 재시도 0. 요청 1건 = 전송 1건 |
| 계측 | 실제 전송 `sent`, 미전송 `budget_skip`, 결과 `ok`/`err`/`http_429`/`timeout` (`abu_api_calls`) |
| 오류·timeout | 연속 5회 오류면 오류 보류(`BLOCKED(ERROR_HOLD)`), 회복 조회만 |
| 예산 공유 | 프로세스당 `CallBudget` 하나 (tick·전략 공통) |

감시 우선순위: 보유 종목(손절 감시, `NEEDS_REVIEW`는 가격만)과 매수 관리 중인 종목(`WORKING`/`CANCEL_REQUESTED`/`UNKNOWN`은 10:30 전, `PLANNED`는 시작 기한 전)이다. 예산 소진(`BudgetExhausted`)과 429(`RateLimited`)는 `KiwoomError`가 아니므로 S01의 429 재시도 경로를 타지 않는다. 최신 S01 `LiveStopSellBroker.quote`는 모든 예외를 `QuoteUnavailable`로 감싸므로, `market.KiwoomMarketData`가 원인 사슬에서 두 예외를 꺼내 다시 올려 그 tick 조회를 멈춘다(invalid 시세 근거로 남기지 않음).

예상 호출량(매수 5종목, 포지션 10개): 하루 약 4,500회(단순화 전 약 5,850회).

### 공통 호출 승인기 연결 (2026-12-25)

SHADOW의 모든 요청은 전송 직전에 `trading/kiwoom_call_gate.py`의 승인을 받는다(`docs/kiwoom_call_gate.md`). 아래 절들과 다르면 이 절이 우선한다.
- `KIWOOM_CALL_GATE=ON`과 `KIWOOM_GATE_EXCLUSIVE_KEY`가 없으면 한 건도 보내지 않는다.
- S01이 tick을 정상으로 마쳤고 LIVE 미확정 주문·열린 청산·EXITING·보류·인증 장애가 없을 때만, 다음 S01 tick 5초 전까지 보낸다.
- 화면을 쓰는 사람이 있으면(최근 120초 안에 조회) 조회 묶음 간격의 앞 절반에만 보낸다. 처리량이 더 준다(설계 2.3).
- 동시 1건, 같은 App Key의 최근 1초 전송 0건, 429 뒤 최소 60초(유효한 `Retry-After`가 길면 그때까지) 정지.
- 정규장 S01 감시 중에는 토큰을 **절대** 발급하지 않는다. "오래 시도가 없으면 직접 발급" 예외는 없앴다. 감시 시간 밖의 발급은 공용 발급 잠금을
  쥐지 않고 보내며, 실패를 S01의 발급 실패로 남기지 않는다. 개장 60초 전부터는 발급하지 않고, 개장을 넘겨 온 응답은 버린다.
- 거부는 `S01Yield`(보내지 않음)라 급변 재확인은 다음 tick으로 미뤄진다. tick당 조회는 화면을 쓰지 않을 때 약 11건, 화면을 1분 안팎으로 쓰는 동안은 평균 약 3건으로 줄어든다(모의).

### S01 LIVE 통합: 양보·토큰·조회 허용 목록 (2026-12-24)

S01 코드는 바꾸지 않았다. 모두 SHADOW 쪽 규칙이며, 아래 2026-11-29 절과 다르면 이 절이 우선한다.

| 항목 | 처리 |
|---|---|
| S01 tick 양보 | S01 tick이 프로세스 잠금을 쥔 동안 SHADOW는 HTTP를 보내지 않는다. 최대 8초 기다린 뒤에도 진행 중이면 그 호출을 포기한다(`budget_skip`). 상태를 확인할 수 없으면 진행 중으로 본다. 전송 직전에도 한 번 더 확인한다 |
| 토큰 발급 중 양보 | 발급은 공용 발급 잠금을 쥔 채 일어나므로 기다리지 않고 바로 포기한다(서로 기다리는 상황 방지) |
| 시작 시각 | SHADOW 작업의 첫 실행을 45초 뒤로 잡아 S01 tick과 15초 어긋나게 한다. 실행 지연이 있으면 어긋남은 줄 수 있고, 그때는 위 양보가 막는다 |
| 요청 상한 | SHADOW 요청 timeout 5초(연결과 각 읽기에 따로 적용). 보통은 겹침이 5초 안에 끝나지만, 응답이 조금씩 오면 총시간은 더 길 수 있다 |
| 토큰 | 별도 토큰을 발급하지 않고 서버 공용 캐시를 쓴다. 정규장에 S01이 감시 중이면 **일반·강제 발급을 모두 하지 않고** 캐시가 갱신되기를 기다린다. SHADOW 발급이 실패하면 같은 잠금을 기다리던 S01이 `peer_failed`로 60초 발급 쿨다운에 들어가 시세 조회가 멈추기 때문이다(독립 리뷰 P1). 감시할 포지션이 없어 S01이 토큰을 쓰지 않는 날에는, `max(120초, S01 발급 쿨다운 + 60초)` 동안 아무 발급 시도도 없었을 때만 SHADOW가 발급한다. S01은 정상인데 SHADOW만 8005를 받은 경우도 같다. 이 예외 발급이 실패하는 몇 초 사이에 S01이 처음 토큰을 요청하면 위 문제가 다시 생길 수 있다(가능성 매우 낮음) |
| 급변 재확인 중 양보 | 재확인 조회를 S01에 양보해 못 보내면 `NEEDS_REVIEW`로 넘기지 않고 다음 tick의 새 시세로 다시 판정한다(`JUMP_CONFIRM_DEFERRED`, 알림은 로트마다 하루 1건). 첫 급변 시세를 저장하는 트랜잭션에서 로트를 `abu_runtime.unconfirmed_price`에 표시하고 다음 정상 가격이 지운다. 표시가 남은 채 마감하면 그 로트는 평가금액·평균 R·Current Heat에서 모두 미평가, 그날은 `INCOMPLETE`다. 시세를 저널에 쓰지 못했거나 직전 작업자가 정규장 조회 중 `api_phase`를 남기고 죽은 경우에도 해당 로트를 같은 방식으로 표시한다. 표시는 로트·날짜별이라 다음 날의 복구가 아직 마감하지 못한 전날 표시를 지우지 않는다. 429·인증 실패·무효 시세는 이전처럼 `NEEDS_REVIEW`다 |
| 작업 등록 격리 | SHADOW 작업 등록이 실패해도 S01과 스캔 작업은 시작된다. 해석할 수 없는 저널 경로는 OFF로 처리한다 |
| 조회 허용 목록 | 전용 세션은 `usa20101`, `ust21110`, `ust21120`, `ust21070`과 토큰 발급만 보낸다. 주문·취소를 포함한 그 밖의 TR과 주문 경로(`ordr`)는 세션과 전송 어댑터 두 곳에서 `OrderPathRefused`로 거부한다 |
| S01 증거 파일 | SHADOW 시세는 S01 G7 증거 파일(`g7_usa20101_capture.jsonl`)에 기록되지 않는다 |

**남는 한계 — S01 우선권 미보장:** 이미 나간 SHADOW 요청 1건(보통 5초 이내)과 S01 호출의 겹침, 같은 초에 합산된 호출로 S01이 받을 수 있는 429는 막지 못한다. 양보는 같은 프로세스 안에서만 유효하다(uvicorn worker 1개 전제). 화면·수동 주문 호출은 대상이 아니다. 정규장 밖에서는 SHADOW가 발급할 수 있어, 그 발급이 실패하며 겹치면 S01의 장외 미확정 주문 대조가 60초 늦어질 수 있다. 완전한 보장은 App Key 공통 승인기(S01 변경, 별도 승인)가 필요하다.

### AUTO BUY MONITOR 화면 (2026-12-24)

웹 화면의 `AUTO BUY MONITOR` 탭. 모드, heartbeat(180초 넘으면 강조), 복구 보류, 전략별 현금·평가액·누적 수익률(기준일 표시)·진입/청산, 가상 포지션·주문, 경고, 최신 일일 보고 원문, SHADOW가 아닌 주문 수(항상 0이어야 함)를 보여 준다. 조회 전용이며 누적 수익률은 보고서와 같이 `COMPLETE`인 날만 쓴다. PR #14의 같은 이름 화면은 다른 저널용이라 가져오지 않았다.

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

테이블 (모두 `abu_` 접두사, 현재 버전 `abu0002`; `abu0001` 저널은 `SCHEMA_NOT_READY`로 건너뛰고 Migration을 요구한다):

| 테이블 | 내용 | 쓰기 규칙 |
|---|---|---|
| `abu_signal_days` | 일별 수집 상태 `CAPTURED` / `NO_SIGNAL_SCAN` / `MISSED` | 한 번 기록 |
| `abu_signals` | 신호 스냅샷, `first_strict_pass` 포함 | 삽입만 |
| `abu_decisions` | 전략별 판단 (`PLANNED`/`REJECTED`/`RANK_CUT`/`SIZE_ZERO` 등) | 삽입만 |
| `abu_orders` | 가상 주문(BUY `ENTRY`/`REPLACE`, SELL `STOP_EXIT`)과 상태(열린 상태 `PLANNED`/`WORKING`/`CANCEL_REQUESTED`/`UNKNOWN`) | 상태 전이만, 종료 후 불변 |
| `abu_order_events`, `abu_fills` | 전이 이력, 가상 체결(`position_id` = 로트 연결, abu0002) | 삽입만 |
| `abu_positions` | 포지션 로트 (`OPEN`/`CLOSED`/`NEEDS_REVIEW`; `EXITING`은 과거 기록용) | 상태 전이만, `CLOSED`는 UPDATE·DELETE 거부(abu0002) |
| `abu_sleeves` | 전략별 가상 자금, 현금, 실현손익 | 체결 트랜잭션에서만 |
| `abu_quotes` | 조회한 시세와 유효 여부 | 삽입만 |
| `abu_account_snapshots` | 실계좌 참고 스냅샷 (일 1회) | 삽입만 |
| `abu_daily_perf` | 일 마감 성과 `COMPLETE` / `INCOMPLETE` | 마감 후 1회, 재기록 없음 |
| `abu_system_events` | 이벤트·보고 | 삽입만 |
| `abu_api_calls` | 분·TR·결과별 호출 수 | 증가만 |
| `abu_runtime` | `consecutive_errors`, `heartbeat`, `token_invalid`, `exchanges`, `sleeve_pending_day`, `error_dedupe`, `auth_state`, `last_report_day`, `api_cooldown_until`, `api_phase`, `worker`, `recovery_hold` | — |

- 매수 체결(체결 삽입 + 주문 FILLED + 이벤트 + 로트 생성·가산 + 현금 차감), 취소 확인(재주문 코드는 비활성), 가상 손절 청산(`STOP_EXIT` 주문·체결·현금·포지션 CLOSED)은 각각 한 트랜잭션(SAVEPOINT)이다. 전이는 `UPDATE … WHERE id=? AND state=?` 조건부이고 영향 행이 0이면 롤백한다.
- 삽입 전용 표와 종료된 주문에는 UPDATE/DELETE 거부 트리거가 있다. 포지션은 전략·종목당 열린 것 1개, 주문은 전략·종목·방향당 열린 것(위 4개 상태) 1개만 허용한다. 닫힌 로트는 제외하므로 같은 사이클의 늦은 체결 로트를 새로 열 수 있다.
- 가상 자금: 개시 시 account1 순자산(`ust21110`/`ust21120`) × 30%를 전략마다 같은 값으로 한 번 기록한다. 다시 계산하지 않는다.

### Migration 절차 (배포 작업, 앱을 멈춘 상태에서)

```bash
# 1) 사전 점검만 (백업·변경 없음)
.venv/bin/python -m scripts.auto_buy_us_journal_migrate --backup-dir /var/backups/mystockapp/auto_buy_us --check
# 2) 새 저널이면 --allow-create, 기존 저널이면 생략
.venv/bin/python -m scripts.auto_buy_us_journal_migrate --backup-dir /var/backups/mystockapp/auto_buy_us [--allow-create]
```

| 옵션 | 의미 |
|---|---|
| `--journal` | 저널 경로. 기본값은 `AUTO_BUY_US_RT_JOURNAL_PATH`. 앱과 같은 방법(`config.py`의 `load_dotenv()`, 이미 있는 환경변수가 우선)으로 `.env`에서 읽으므로 셸에서 `.env`를 실행하지 않는다 |
| `--backup-dir` | 필수. **자동매수 전용** 백업 폴더. 저널 폴더·S01 저널 폴더·심볼릭 링크이거나 다른 파일이 하나라도 있으면 거부(`--check` 포함) |
| `--allow-create` | 저널 파일이 없을 때 새로 만든다 (경로를 다시 확인할 것) |
| `--check` | 사전 점검만. 백업·변경 없음 |

순서: 대상 확인 → 백업(+무결성) → 기존 데이터 건수·해시 기록 → 저널 전용 Alembic upgrade → 버전·무결성·기존 데이터 보존·신규 객체 확인. 보고서에는 테이블 이름·건수·해시·스키마만 남기고 행 내용은 남기지 않는다.

| 종료 코드 | 의미 |
|---|---|
| 0 | 성공 (`--check`는 `CHECK_ONLY`) |
| 2 | 사전 점검 실패 (설정 읽기 실패, 경로 없음, 저널을 둘 폴더가 없거나 쓰기 불가, 백업 폴더 쓰기 불가, 저널 없음+`--allow-create` 없음, 무결성 실패, **외래키 위반**, 대상·백업 폴더 거부, 점검·백업 중 SQLite·파일 오류). 저널 변경 없음 |
| 3 | Migration 실패 (트랜잭션 롤백, 저널 원본 유지) |
| 4 | 사후 검증 실패 — 운영 배포를 진행하지 말 것 |

- 실패해도 백업으로 자동 복원하지 않는다. 복원은 운영자가 판단한다.
- 스케줄러·웹·store는 저널 스키마를 자동 생성하지 않는다. 준비되지 않으면 tick은 `SCHEMA_NOT_READY`로 건너뛴다.
- 저널 경로가 S01 `SCANNER_ORDER_JOURNAL_PATH`와 같으면 OFF로 처리한다. 두 저널은 반드시 다른 파일이다. 본체뿐 아니라 `-wal`·`-shm`·`-journal`·`.lock`이 S01 저널이나 `ALLOCATION_JOURNAL_PATH`의 파일과 하나라도 겹치면(심볼릭 링크·하드 링크 포함) SHADOW는 OFF, Migration·백업은 종료 코드 2이고 모니터도 그 파일을 열지 않는다(`trading/auto_buy_us/paths.py`). 잠금 파일 자리에 다른 내용이 있으면 지우지 않고 `LOCK_REFUSED`로 끝낸다.
- Migration·백업 명령은 `SCANNER_ORDER_JOURNAL_PATH`가 없으면 겹침을 확인할 수 없으므로 종료 코드 2로 거부한다. 저널 경로의 허용 기준은 `paths.journal_path_problem` 한 곳이다: ① 이미 정리된 절대경로(`~`·상대경로·`.`·`..`·`//`·끝의 `/` 불가) ② 폴더·파일 이름마다 앞뒤 공백·제어문자 없음 ③ `-wal`·`-shm`·`-journal`·`.lock`으로 끝나지 않음(링크를 해석한 경로에도 적용). SHADOW 설정·모니터·백업·`--check`·실제 실행·`upgrade_journal` 직접 호출이 같은 기준을 쓴다. 새 저널은 둘 폴더가 이미 있고 쓸 수 있어야 하며, 폴더를 대신 만들지 않는다.
- Migration도 대상을 거부한다(종료 코드 2, `--check` 포함): 대상 경로가 `SCANNER_ORDER_JOURNAL_PATH`와 같거나, 기존 파일에 `abu_`로 시작하지 않는 사용자 테이블·인덱스·트리거·뷰가 있으면(`sqlite_*` 제외) 진행하지 않는다. `schema.upgrade_journal`도 같은 검사로 `ValueError`를 낸다.
- 사전 점검 기준은 `schema.preflight_problems(path)` 한 곳이다(대상 거부 → 무결성 → `abu_` 외래키 → abu0002 비호환 순서. 이미 abu0002 로 표시된 저널은 비호환 대신 기대 v2 구조와 비교(`structure_diff`)해 필수 객체 누락·예상 밖 객체·정의 불일치가 있으면 백업·Migration 전에 거부하며, 자동 복구하지 않는다). `--check`·실제 실행·`upgrade_journal` 직접 호출이 같은 함수를 써서 같은 사유 문구로 거부한다(종료 코드 2 / `ValueError`). 직접 호출도 심볼릭 링크 경로를 resolve 전에 판정한다.
- 무결성 (Codex P2, 2026-11-30):
  - `PRAGMA integrity_check`와 `PRAGMA foreign_key_check`를 둘 다 본다.
  - 기존 외래키 위반이 있으면 자동 수정하지 않고 종료 코드 2로 멈춘다. 이때 백업·변경은 없다.
  - `--check`는 읽기 전용(`mode=ro`) 연결이다.
  - 사후 검증에서도 위반 0건, 권한 0600을 확인한다.
- 파일 권한 (Codex P2):
  - 새 저널은 `O_CREAT|O_EXCL|O_NOFOLLOW` 0600으로 먼저 만들고, umask 077에서 upgrade한다.
  - 보조 파일(`-journal`/`-wal`/`-shm`)도 0600이다. SQLite는 보조 파일을 DB 파일 권한으로 만든다.
  - 실패로 남은 빈 새 파일은 지운다.
  - 백업 사본은 `scripts.auto_buy_us_journal_backup`이 0600, 배타 생성으로 `auto_buy_us-<저널 이름>-<시각>.sqlite3`에 만든다. 기존 백업을 덮어쓰거나 자동으로 지우지 않으며, 실패하면 이번에 만든 미완성 사본만 지운다. S01용 `scripts.auto_stop_journal_backup`은 같은 이름 앞부분의 오래된 사본을 지우므로 자동매수 저널에 쓰지 않는다.
- 추가 거부 대상:
  - 심볼릭 링크 저널이나 심볼릭 링크 보조 파일.
  - 하드 링크가 둘 이상인 파일(공유 DB).
  - 다른 사용자 소유 파일.
  - 0600보다 넓은 기존 파일(`chmod 600` 후 다시 실행).
- `abu0001`(`abu0001_initial.py`, `ddl_v1.py`)은 그대로이고 새 리비전 `abu0002`가 위에 얹힌다. 런타임이 기대하는 버전은 `abu0002`다.

### abu0002 배포 절차 (앱 중지·모드 OFF, 마감 처리 끝난 뒤)

변경: `abu_orders` 재작성(상태에 `CANCEL_REQUESTED`·`UNKNOWN`, kind에 `STOP_EXIT`, 열린 주문 UNIQUE 인덱스와 불변 트리거를 네 상태로), `abu_fills.position_id` 추가, `CLOSED` 포지션 UPDATE·DELETE 거부 트리거, 이전 구조의 runtime 키 6개(작업자 인수 2개, 저널 호출 예약, 알림 전송 중 표지, 마감 완료 표지, 마감 실패 표지) 삭제. 쓰지 않게 된 열·값(`session_replace_count`, `carry_over_count`, `EXITING`, kind `ORIGINAL`/`CARRY_OVER`)은 과거 기록 보존을 위해 남긴다.

**거부 조건** (같은 `BEGIN IMMEDIATE` 시작 직후 검사, 하나라도 걸리면 아무것도 바꾸지 않고 종료 코드 2와 사유 코드 출력, 강제 옵션 없음):

| 사유 코드 | 조건 |
|---|---|
| `OPEN_SELL_ORDERS` | `PLANNED`/`WORKING` 상태의 SELL 주문 |
| `INCOMPATIBLE_POSITION_EXITING` | `EXITING` 포지션 |
| `INCOMPATIBLE_POSITION_SELL_HISTORY` | `CLOSED`가 아닌데 `session_replace_count > 0` 또는 `carry_over_count > 0`인 포지션 |
| `OPEN_BUY_WORKING` | `WORKING` 상태의 BUY 주문 (`PLANNED` BUY는 허용) |
| `CLOSE_INCOMPLETE` | runtime `close_failed`가 있음 (구 마감 미완료) |

- 거부되면 원인을 해소(장 마감 후 만료·청산 확정)하고 다시 실행한다. `OPEN`·`NEEDS_REVIEW` 포지션은 허용한다.
- 재작성은 Migration 전용 연결에서만 `foreign_keys=OFF`로 한다(런타임은 항상 ON). 커밋 전에 `PRAGMA foreign_key_check`와 `PRAGMA integrity_check`를 모두 통과해야 하고, 오류가 나면 전체를 롤백한다. 이관 전후 `abu_orders`(id 그대로 복사)·`abu_fills`·`abu_positions`·`abu_sleeves`·`abu_daily_perf`·`abu_order_events`의 행 수와 내용 SHA-256, 보존 runtime 키 해시가 같아야 한다(다르면 롤백, 종료 코드 4). 완료된 거래와 손익은 바뀌지 않는다.
- 운영 저널·운영 VM에는 이번 단계에서 실행하지 않았다. 별도 승인 후 `--check` → 백업 → 실행 순서로 한다.

## 환경변수

| 이름 | 기본 | 설명 |
|---|---|---|
| `AUTO_BUY_US_RT_MODE` | `OFF` | `OFF` 또는 `SHADOW`. 그 밖의 값(`LIVE` 포함)은 OFF 처리 + 경고 |
| `AUTO_BUY_US_RT_JOURNAL_PATH` | 없음 | 전용 저널 SQLite 경로. S01 저널과 같으면 OFF |
| `AUTO_BUY_US_RT_KILL` | `false` | `1/true/yes/on`이면 키움 조회·판단을 하지 않고 DB 정리만 한다: 기한이 지난 PLANNED → `BLOCKED(KILLED)`, 10:30 지난 WORKING 취소 확정 (`KILLED`). 위 "tick" 4번과 같다 |
| `AUTO_BUY_US_RT_VERIFIED_CONTRACTS` | 빈 집합 | 쉼표 구분 검증 토큰: `USA20101_PREOPEN`(장전 프리마켓 시세 계약), `USA20101_HIGH_SCOPE`(`high_pric` 범위). **실제 VM 증거 확인 후에만** 설정. 비어 있으면 모든 계획이 `BLOCKED(PREOPEN_UNVERIFIED)`. 위 "검증 토큰과 VM 확인 절차" |
| `AUTO_BUY_US_RT_EXTRA_CLOSED_DATES` | 없음 | 쉼표 구분 `YYYY-MM-DD`. 임시 휴장일. 형식 오류면 OFF 처리 |
| `AUTO_BUY_US_RT_EXTRA_EARLY_CLOSE_DATES` | 없음 | 쉼표 구분 `YYYY-MM-DD`. 임시 조기폐장일. 형식 오류면 OFF 처리 |

위험 값(위험 0.75%, 총 Heat 4%, 종목 15%, R 밴드 3~15%, 섹터 35%), 지정가 1%, 추격 상한 7%(`CHASE_PCT`), 비용(슬리피지 10bp 포함), 시세 유효 120초, 급변 25%, 호출 제한, 시작 창 30분(`open_check_wait_min`), 관리 창 60분(`buy_manage_min`), 재주문 간격 300초·재주문 횟수 `max_replaces_per_session = 0`(재주문 비활성), 재시작 쿨다운 60초(`startup_cooldown_sec`) 등은 코드 상수(`settings.py`)이며 env로 바꾸지 않는다.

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

- 첫 줄이 `⚠ 미완료 데이터 포함`이면 `INCOMPLETE`인 날, 시세 없는 포지션(`UNPRICED`), 미관측 매수(`EXPIRED_UNOBSERVED`, `NOT_STARTED`, 관측 공백이 있는 `WINDOW_END` 취소), 또는 그 뉴욕 날짜의 `URGENT` 이벤트가 있다는 뜻이다. 해당 지표는 '불명 포함' 범위로 읽는다.
- 직전 보고일과 이 날 사이에 일 성과가 없는 세션일이 있으면 `누락 거래일: … (N일)`으로 나열하고(누락일에는 `abu_daily_perf` 행을 만들지 않으며 정상 거래일·손익 0으로 보지 않는다), 보유 로트의 손절 감시 공백(유효 시세 간격 300초 초과)은 `손절 감시 공백: N건 [종목…]`과 `데이터 부족: 성과 확정 불가`로 표시한다. 보고에는 `프리마켓 고점 미확인(1회 관측)`(항상)과 `정규장 고가 미검증`(`USA20101_HIGH_SCOPE` 토큰이 없을 때)을 적는다 (엔진과 같은 거래 달력을 쓴다: 엔진이 보고서에 `AUTO_BUY_US_RT_EXTRA_CLOSED_DATES`·`AUTO_BUY_US_RT_EXTRA_EARLY_CLOSE_DATES`를 넘기므로 임시 휴장일은 누락 거래일·MDD 누락일로 세지 않고 임시 조기폐장일은 그 마감 시각 기준으로 손절 감시 공백을 판정한다. 인자 없이 직접 호출하면 기본 달력이다).
- 섹션: 계획 근거(신호일 수집 상태 `CAPTURED`/`MISSED`/`NO_SIGNAL_SCAN`/`기록 없음`, 전략별 판단 verdict 건수), 감시(종목·정상/무효 시세·최대 지연), 주문(방향·상태별 건수), 포지션·손절, API(TR·결과별 호출, 429), 오류·이벤트(레벨·종류별), 전략별 지표.
- "평가됨"의 정의는 하나다: 포지션은 보고일(뉴욕 날짜)에 유효 시세(`last_valid_at`)가 있을 때만 그날 평가된 것이다. 일 평가, 평균 R(미청산 포함), Current Heat가 모두 이 정의를 쓴다. 전일 가격이나 체결가는 평가로 치지 않는다.
- 전략별: 일 평가(`COMPLETE`/`INCOMPLETE`, 자산, 미평가 수), 누적수익률·MDD(고점은 `initial_cash`에서 시작, 불완전일 있으면 `INCOMPLETE_DAYS:n` 표시), PF(청산), 평균 R(청산만 / 미청산 포함, 시세 없음 제외 수), 진입·청산·체결률·미관측·관측공백률, Entry/Current Heat(미평가 포지션이 있으면 `불명`), 시세 무효율·신선도 p95, 마일스톤.
- `DAILY_REPORT`는 **직전 마감 세션 하루만** 만든다(rev4). 마감 트랜잭션은 없다. `last_report_day`가 이미 그 세션이면 아무것도 하지 않고, 빠진 날을 원장에서 복원·재생성하지 않는다(누락일은 위 `누락 거래일`로 표시만). 보고 생성이 실패하면 그 세션이 아직 직전 마감 세션인 동안에만 다음 tick에 재시도하고, 다음 세션이 지나면 재시도하지 않는다. 실패는 다른 처리를 막지 않는다.
- 손절 감시 공백(유효 시세 간격 300초 초과)이 있는 날은 해당 전략이 `INCOMPLETE`가 되고 `데이터 부족: 성과 확정 불가`가 붙는다. 공백을 손절 미발생으로 보지 않는다. 열린 BUY(`PLANNED`·`WORKING`·`CANCEL_REQUESTED`·`UNKNOWN`)가 남은 사이클은 청산 집계(청산 수·PF·R·`closed_40`)에서 뺀다.
- **지연 생성:** 다음 거래일 개장 뒤에 만든 보고는 첫 줄에 `지연 생성`을 표시하고 `abu_daily_perf`를 `INCOMPLETE`로 저장한다(현금·평가가 생성 시점 원장 기준이므로 MDD에서 제외).
- 주문 섹션의 **매수 사이클 요약**: 시작 수, 재주문 수(rev4 이후 0), 종료 사유별 건수, 7% 종료 건수(`CHASE_7PCT`+`CHASE_7PCT_PREOPEN`), 장전 7% 종료·장전 미확인 건수, 미확정 주문 수, 늦은 체결 로트 수. 사이클은 첫 주문의 세션일 기준으로 그날에 센다.
- 진입·청산·PF·R·체결률은 매수 사이클(`decision_id`) 단위다(`entries_40`/`closed_40`이 늦은 체결 로트로 부풀지 않는다). 전략별 줄에 `MDD 제외 거래일 N일, 데이터 누락(미평가 포지션) N건, 누락 N일 제외`를 표시하고(`누락 N일` = 첫 성과일과 기준일 사이 `abu_daily_perf` 행이 없는 거래일), 하나라도 있으면 `데이터 부족: 성과 확정 불가`를 붙인다. 열린 BUY 때문에만 미확정인 사이클은 마지막 시세로 평균 R(미청산 포함)을 만들지 않고 `미확정 N`으로만 센다. 판정은 항상 `NOT_RECOMMENDED`, B01 `NEED_MORE_DATA`, `live_approval=False`다.
- 보고 끝에 가상 손절 가정 문구(위 "포지션과 가상 손절")가 항상 들어간다.
- 값이 없으면 0이나 전일값으로 채우지 않고 `불명`으로 표시한다.
- 이벤트 종류와 의미:

| 레벨 | 종류 | 의미 / 대응 |
|---|---|---|
| URGENT | `TICK_ERROR` | tick 예기치 않은 오류. 로그 확인 (같은 오류는 1시간에 한 번) |
| URGENT | `LEDGER_ERROR` | 원장 단계 오류(`step`). 그 항목만 되돌리고 계속. 원인 확인 |
| URGENT | `RECOVERY_FAILED` | 복구 점검 실패, `recovery_hold` 기록. 위 해제 절차 |
| URGENT | `PLAN_HELD` | 계획 전체 보류(`OPEN_PRIOR_BUY`/`RECOVERY_HOLD`) |
| URGENT | `ORDER_UNRESOLVED` | 10:30이 지나도 취소·체결 미확정 BUY. 예약 유지 |
| URGENT | `COOLDOWN_PERSIST_FAILED` | 429 쿨다운을 저널에 못 남김(메모리 쿨다운은 유지) |
| URGENT | `REPORT_FAILED` | 일일 보고 생성·읽기 실패. 다음 tick에 재시도 |
| URGENT | `AUTH_FAILED` | 인증 실패 (아래 S01 호환 절) |
| WARN | `API_PHASE_UNCLOSED` | 직전 작업자가 tick 응답을 다 받기 전에 끝남. 쿨다운 적용 |
| WARN | `LEDGER_BUSY` | SQLite 잠금 대기(2초) 초과. 다음 tick에 재처리 |
| URGENT | `API_PHASE_WRITE_FAILED` | `api_phase` 기록 실패로 그 tick은 HTTP 없음 (DB가 잠겨 있을 때만 `LEDGER_BUSY` WARN으로 낮춘다) |
| WARN | `POSITION_NEEDS_REVIEW` | 포지션 검토 필요(급변 재확인 불일치) |
| WARN | `SLEEVE_INIT_PENDING` | 가상 자금 초기화 대기(계좌 스냅샷 불완전). 재시도 중 |
| WARN | `DUPLICATE_TICKER_ROWS` | 한 스캔의 중복 티커 행. Strict 통과 행을 사용 |
| WARN | `SIGNAL_DAY_MISSED` | 결정 스캔 수집 전에 다른 US 스캔이 시작됨. 다음 세션 신규 매수 없음 |
| WARN | `NO_SIGNAL_SCAN` | 신호 마감까지 결정 스캔 없음. 다음 세션 신규 매수 없음 |
| WARN | `READ_BLOCKED` | account1 조회 스위치 꺼짐(`KIWOOM_WEB_ENABLED` 등). 설정 확인 |
| INFO | `AUTH_RECOVERED` | 인증 복구 |
| INFO | `DAILY_REPORT` | 일일 운영 보고 |

tick 상태 값: `OK`, `OFF`, `NO_JOURNAL`, `SCHEMA_NOT_READY`, `BUSY`(다른 프로세스가 잠금 보유), `LOCK_REFUSED`, `RECOVERY_RETRY`, `KILLED`, `ERROR_HOLD`(`recovery_hold` 또는 연속 오류 보류), `AUTH_ERROR`, `ERROR`.

## PR #14 와의 관계

- PR #14의 자동매수 SHADOW 구현은 **동결**한다. 이 패키지는 깨끗한 `main` 기반의 새 구현이며 PR #14 코드를 가져오지 않는다.
- 재사용한 것은 **순수 규칙**(B00/B01 적격·등급 순위, 위험·수량·Heat 산식, 섹터 정규화)뿐이고, 새 패키지에 테스트와 함께 다시 작성했다. 저널·상태·호출 경로는 모두 새로 만들었다.
- 판정과 B01 평가 기준(`NOT_RECOMMENDED`, `NEED_MORE_DATA`)은 그대로 둔다.

## 운영 시 지킬 것

- 이 문서의 구현은 **개발 완료**일 뿐이다. VM 배포, 저널 Migration 실행, SHADOW 활성화는 각각 별도 승인 후에 한다. 배포 성공을 실제 주문 기능 완성으로 보고하지 않는다.
- 문제가 생기면 `AUTO_BUY_US_RT_KILL=true` 또는 `AUTO_BUY_US_RT_MODE=OFF`로 멈춘다. 저널은 지우지 않는다.
- 조회 전용 계약 확인(`usa20101` 시각 주기·시가·1호가, TR별 한도, account1 `ust31490`)은 별도 승인 후 운영자가 한다.
- S01 공통 호출 관리기, LIVE Executor, S01 자동 등록은 이번 범위 밖이다.
- **SHADOW 활성화 전 확인(운영 항목):** (1) 실제 VM의 저널이 로컬 디스크이고 flock이 동작하는지(NFS 금지), (2) uvicorn worker 수·systemd 유닛, (3) `recovery_hold` 해제 절차를 운영자가 알고 있는지, (4) 위 "SHADOW 활성화 선행 조건"(공통 App-Key 승인기). S01/API 경합은 단순화로 바뀌지 않았다 — **S01 우선권 미보장**이며 공통 승인기 없이는 활성화하지 않는다.
- LIVE를 만들 때는 executor 호출을 트랜잭션 밖으로 옮기고, tick당 `cancel()` 중복 호출을 제거하고, 같은 tick에 기존 늦은 체결 로트에 두 번째 늦은 체결이 더해지는 경우를 처리해야 한다.
