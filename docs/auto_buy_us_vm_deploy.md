# 미국 자동매수 SHADOW — VM 배포안 (2026-12-24, 승인 전)

대상: account1 미국 자동매수 SHADOW(`docs/auto_buy_us_shadow.md`). 가상 매수·가상 손절 데이터를 모으는 것이 목적이다.
**이 문서의 어떤 단계도 아직 실행하지 않았다.** ⛔ 단계는 결과를 보여 주고 사용자 승인을 받은 뒤에만 진행한다.
판정은 `NOT_RECOMMENDED`, B01은 `NEED_MORE_DATA` 그대로다. LIVE와 실제 주문은 범위 밖이다.

## 활성화 차단 조건: S01 우선권 완전 보장 (미충족)

기존 활성화 조건(App Key 공통 호출 승인기로 S01 우선권을 완전히 보장)은 **그대로 유효하다**. 2026-12-24에 사용자가 이 조건의 변경을 승인하지 않았다.
현재 구현(A)은 이 조건을 충족하지 않으므로 **5단계(SHADOW 전환)는 진행할 수 없다**. 사용자가 B(S01 변경)를 승인해 구현·검증하거나 조건 변경을 따로 승인해야 풀린다.

| 안 | 내용 | S01 코드 | 남는 위험 |
|---|---|---|---|
| A (구현됨) | SHADOW가 S01 tick 중 조회를 멈추고, 시작을 15초 어긋나게 하고, 요청 timeout을 5초로 줄이고, 정규장에는 토큰 발급도 S01에 맡김 | 변경 없음 | 이미 나간 SHADOW 요청 1건(보통 5초 이내)과 겹치거나 합산 호출로 S01이 429를 받을 가능성이 남는다 |
| B | App Key 공통 호출 승인기 | **변경 필요 (별도 승인)** | 우선권을 보장할 수 있으나 LIVE 손절 코드를 고친다 |

A는 겹침을 줄이는 조치일 뿐 보장이 아니다. 1~4단계도 각각 승인이 있어야 하며, 4단계까지 마쳐도 모드는 OFF다.

## 공통 규칙

- 재시작은 미국 장외에만 한다. S01 LIVE 감시가 재시작 동안 멈추기 때문이다. KST 09:00~10:00도 피한다.
- 스위치(`AUTO_BUY_US_RT_MODE`, `AUTO_BUY_US_RT_KILL`)는 `.env` 값이라 **재시작해야 적용된다**. 장중에 SHADOW를 끄려면 S01도 잠시 멈춘다.
- `AUTO_STOP_US_*`, `KIWOOM_TRADING_ENABLED`, `ACCOUNT1_ORDER_ENABLED`, `SCANNER_US_BUY_ENABLED`는 바꾸지 않는다.
- S01 LIVE 중에는 별도 프로세스로 토큰을 발급하는 스크립트(`scripts/auto_stop_readonly_probe.py` 등)를 쓰지 않는다.
- 저널을 지우거나 백업으로 덮어쓰지 않는다. `.env` 값·토큰·계좌번호를 출력하지 않는다.

## 1단계. 사전 확인 (변경 없음)

- `git status -sb`(깨끗함), `git log -1`(되돌릴 커밋으로 기록), 진행 중 스캔 없음.
- 서비스 `mystockapp-scanner`가 프로세스 1개로 도는지(`main.py`는 uvicorn worker 1개). 여러 개면 S01 양보가 동작하지 않으므로 멈춘다.
- S01 health 기준값 기록: `mode=LIVE`, `schema_ready=true`, `schema_version=as0001`, `unresolved_orders=0`, `global_hold.reasons`.
- `AUTO_STOP_US_AUTH_COOLDOWN_SEC` 값을 기록한다(없으면 60초). 길수록 SHADOW가 토큰을 기다리는 시간도 길어진다.
- S01 최근 3거래일 보고에서 `api.http_429`, `watch.normal_rate_pct`, `watch.missed`, `ticks.max_gap_sec`를 기준값으로 기록한다.
- 새 저널 폴더가 로컬 디스크인지(`df -T`, NFS 금지), `/tmp`가 아닌지, 앱 사용자가 쓸 수 있는지.

## 2단계. ⛔ 코드 배포 (모드 OFF)

- PR 병합 후 `git fetch origin` → 받을 커밋 확인 → `git pull --ff-only origin main`.
- 운영 DB 변경 없음 확인: `git diff --stat <이전 커밋> HEAD -- alembic database`가 비어 있고 `alembic heads`가 `d4e8a17c5b92`.
- `python -m pytest -q` 통과(주문·운영 DB 미사용). `AUTO_BUY_US_RT_*`는 넣지 않는다(기본 OFF).
- 재시작 후: S01 health가 1단계 기준값과 같은지, 예약 스캔 시각, `AUTO BUY MONITOR` 탭이 `OFF`·저널 미설정으로 보이는지.

## 3단계. 프리마켓 시세 계약 확인 (09:25~09:29 ET)

KST로는 겨울(표준시) 23:25~23:29, 서머타임 22:25~22:29다.

`USA20101_PREOPEN`을 확인하지 않으면 모든 계획이 막혀 **가상 매수가 0건**이다. 추가 코드나 토큰 발급 없이 기존 화면으로 본다. 2단계와 무관하게 먼저 할 수 있다.

1. 미국 Strict 통과 종목 3개의 스캔 카드에서 매수 창을 연다(시세만 조회, 주문은 누르지 않는다).
2. 현재가와 `시세 기준시각`을 적고 키움 앱의 프리마켓 가격과 비교한다. 1분 이상 뒤 한 번 더 반복한다.
3. 통과 조건: 기준시각이 당일 04:00~09:29 ET(화면은 KST로 표시: 겨울 18:00~23:29, 서머타임 17:00~22:29)이고 2회 사이에 갱신되고, 가격이 앱과 같다.
   `시세 기준시각 미제공`(대체 TR `usa20100`)이거나 전일 종가·전일 시각이면 불통과다.
4. 불통과면 활성화하지 않는다. 장전 정책 변경은 전략 변경이라 별도 승인이 필요하다.

`USA20101_HIGH_SCOPE`는 선택이며 이번에는 넣지 않는다(고가 대신 현재가로만 7%를 판정).

## 4단계. ⛔ 저널 생성 (abu0002, 앱 중지)

S01 저널과 다른 새 파일이다. 경로는 1단계에서 확인한 폴더로 정한다. S01 저널·운영 DB는 건드리지 않는다.
파일 이름은 S01 저널 이름으로 시작하지 않게 한다(예: `auto_buy_us_shadow.sqlite3`). 백업 정리가 이름 앞부분으로 오래된 사본을 고르기 때문이다.
저널에 이미 `abu_` 테이블이 있으면 새로 만들지 말고 멈추고 보고한다.

앱을 멈춘 뒤 `.env`에 `AUTO_BUY_US_RT_JOURNAL_PATH=<새 저널 절대경로>`만 추가하고, 앱 사용자로 실행한다.

```bash
( set -a; . ./.env; set +a; .venv/bin/python -m scripts.auto_buy_us_journal_migrate --backup-dir /var/backups/mystockapp --allow-create --check; echo "exit=$?" )
```

```bash
( set -a; . ./.env; set +a; .venv/bin/python -m scripts.auto_buy_us_journal_migrate --backup-dir /var/backups/mystockapp --allow-create; echo "exit=$?" )
```

- 첫 명령은 `CHECK_ONLY`·`exit=0`, 둘째는 `result: OK`·`schema_version: abu0002`·`exit=0`이어야 한다. 파일 권한은 600.
- `exit=2`는 거부(변경 없음, 백업 폴더에 쓸 수 없는 경우 포함), `3`은 롤백됨, `4`는 커밋 후 검증 실패다. 모두 멈추고 보고한다. 모드는 OFF이므로 앱(S01 포함)은 다시 시작해도 된다.
- 새 저널은 그 시점까지 백업할 내용이 없다. 이후 정기 백업은 `scripts.auto_stop_journal_backup`을 `--src <새 저널>`로 한 줄 더 실행한다.
- 앱 시작 후 S01 health를 다시 확인하고, 모니터에 저널 준비됨·`OFF`가 보이는지 본다.

## 5단계. ⛔ SHADOW 전환 (현재 차단됨)

시작 조건: 위 활성화 차단 조건 해소, 3단계 통과, 사용자 승인, 미국 장외.

- `.env` 사본을 권한 600으로 남기고 `AUTO_BUY_US_RT_VERIFIED_CONTRACTS=USA20101_PREOPEN`, `AUTO_BUY_US_RT_MODE=SHADOW`를 넣고 재시작한다.
- 확인: 모니터 `SHADOW`, heartbeat 60초 안팎, 복구 보류 없음, `SHADOW 아닌 주문 0건`. S01 health는 기준값과 같아야 한다. 저널 잠금 `<저널>.lock`이 만들어진다.
- 재시작 후 60초는 조회하지 않는 것이 정상이다.
- 첫 계획은 다음 정규 미국 스캔(16:30 ET) 뒤, 첫 가상 매수는 그다음 거래일 개장 후다.
- Slack: 별도 설정 없이 S01과 같은 `SLACK_WEBHOOK_URL`로 경고와 하루 1건의 마감 보고가 온다.

## 6단계. 관찰과 중단 기준

| 볼 것 | 정상 | 중단 |
|---|---|---|
| S01 `api.http_429`, `watch.missed`, `watch.normal_rate_pct` | 기준값과 같음 | SHADOW 가동 뒤 늘거나 나빠짐 |
| S01 `ticks.max_gap_sec` | 60초 이내 | 60초 초과가 새로 생김 |
| 토큰 발급 기록 (`journalctl -u mystockapp-scanner`의 `[키움 토큰]` 줄) | 사유 `auto_buy_us_tick`이 드묾 | 발급이 반복되거나 S01 발급 실패가 겹침 |
| 모니터 `SHADOW 아닌 주문` | 0 | 1 이상 |
| 복구 보류·`AUTH_FAILED`·heartbeat | 없음·없음·180초 이내 | 계속되면 원인 확인 (S01에는 영향 없음) |
| 일일 보고, 모니터 `미완료/누락일` | 거래일마다 1건, 0 / 0 | 없음 또는 `INCOMPLETE` 반복 |

첫 거래일은 개장~10:30 ET와 마감 보고를 직접 확인하고, 이후 5·20거래일 마일스톤 보고를 본다. 표본이 쌓여도 LIVE 승인이 아니다.

## 독립 리뷰 결과와 남은 한계 (2026-12-24)

1차 지적 7건(P1 1, P2 2, P3 4)은 재리뷰에서 해결을 확인했다. 재리뷰의 신규 P3 5건은 4건을 고치고 1건은 한계로 남겼다. 이 마지막 수정은 회귀 테스트로만 확인했고 재리뷰는 받지 않았다.

| P3 | 처리 |
|---|---|
| A. S01 발급 쿨다운이 길면 SHADOW의 예외 발급이 이를 앞지름 | 수정: 대기 시간을 `max(120초, S01 쿨다운 + 60초)`로 |
| B. 급변 재확인이 계속 미뤄져도 기록이 없고 그날이 `COMPLETE`가 됨 | 수정: `JUMP_CONFIRM_DEFERRED` 기록, 확인 전에 마감하면 `INCOMPLETE` |
| C. 테스트가 잡지 못하는 연결부 2곳 | 수정: `S01Yield` 형과 보고서 쓰기 실패 테스트 추가 |
| D. 정규장 판단에 S01이 아닌 SHADOW 휴장일 설정을 씀 | 수정: S01 설정의 거래 달력 사용 |
| E. 정규장 밖에서 SHADOW 발급이 실패하며 겹치면 S01의 장외 주문 대조가 60초 늦어질 수 있음 | **문서로만 남김** (코드 변경 없음) |

A에도 좁은 경합이 남는다: 예외 발급이 실패하는 몇 초 사이에 S01이 처음 토큰을 요청하면 S01 시세 조회가 잠시 멈출 수 있다.

## 되돌리기

1. SHADOW만 끄기: `AUTO_BUY_US_RT_MODE=OFF` 후 재시작. 가상 포지션은 저널에 남는다.
2. 코드 되돌리기: 1을 먼저 한 뒤 1단계에서 기록한 커밋으로 돌리고 재시작한다. 운영 DB·S01 저널 변경이 없어 데이터 복원은 필요 없다.
3. S01에 429나 감시 누락이 이어지면 장중이라도 1을 할지 사용자가 정한다(재시작 동안 S01 감시가 멈춘다).
