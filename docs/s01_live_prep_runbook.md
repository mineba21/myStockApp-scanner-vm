# S01 자동손절 초기 LIVE 준비 Runbook (Codex 운영 VM 실행용)

2026-12-06 작성. 운영 VM 작업은 Codex가 이 문서대로 실행하고, ⛔ 승인 지점마다 결과를 보고한 뒤 사용자 명시 승인을 받는다.
`AGENTS.md`, `CLAUDE.md`, `docs/auto_stop_sell.md`, `docs/vm_shadow_runbook.md`를 먼저 읽는다.

## 0. 범위와 우선순위

1. Scanner 저널 불일치 정리 (A): DVA는 표준 refresh(2026-12-09 완료), CINF·ELV는 정정 체결이라 #25 일회성 도구로 G5 이후 정리 (A-6)
2. PR #17 병합과 SHADOW 배포·운영 검증 (B)
3. LIVE 전 운영 확인: 알림 전달, 외부 heartbeat, 주문 권한 영향, 조회 전용 계약 (C)
4. 긴급 대응 절차 확보 (D)
5. 2026-12-18 대체 검증 승인 범위는 아래 절차를 따른다. F는 별도 직접 시험을 위한 기존 경로다.

### 최종 통합 대상과 병합 순서 (2026-12-09 통합 11015cd 독립 재리뷰 FAIL 반영 후, 같은 날 #25 추가)

초기 LIVE 전에 아래 7개가 모두 병합·배포되어 있어야 한다. 병합은 PR마다 별도 승인(⛔ G4)이다. 순서를 바꾸지 않는다.

| 순서 | PR | 내용 | 검토 기준 head |
|---|---|---|---|
| 0 | #25 | CINF·ELV 정정 체결 정리용 일회성 도구 (`scripts/scanner_resolve_modified.py`, 실행은 A-6, 승인된 두 행만 허용) | `86cd59d` (독립 재검증 PASS 후 확정) |
| 1 | #17 | Scanner 매수 ↔ 자동손절 교차 선점(`buy_guard`) | `db07bab` |
| 2 | #18 | 이 runbook (문서만) | 독립 검증 PASS 때의 head (G4 승인 기록에 SHA를 남긴다) |
| 3 | #19 | cutoff 이후 트리거 재확인 + 손절가 불일치 방어 | `c661e61` |
| 4 | #20 | UST20001 1주 검증 스크립트(**일회성**: 전송 권한 1회 선점, 브로커 호출 직전 최종 확인, 재시도 없음, **잠금 자동 해제 없음**) — 운영 저널 공통 선점, 주문·기존 주문·잔고 대조와 증거 수집, 공용 주문 조회 응답 검증, 공용 잔고 조회 완전성 검증, 자동손절 잔고 어댑터 식별 불가 행 거부, 기존 주문 누락 REVIEW. **#17 위에 쌓여 있음 (#17 다음에만 병합)** | `345ab42` |
| 5 | #21 | Scanner 미국 수동 매수 전용 스위치 `SCANNER_US_BUY_ENABLED` | `d2079ac` |
| 6 | #22 | 외부 주문 판정(거래일·방향·UNKNOWN·MODIFIED 잔량)·상태·수량 일관성·자기 주문 상태 충돌·주문번호 정규화 | `d3081ac` |

- 통합 검증 브랜치는 `claude/integration-pr25-17-22`(#25 → #17~#22)이다. 이전 `claude/integration-pr17-21`(9c54987)은 #25 이전 기준이다. 위 순서로 하나씩 병합한 결과에서 전체 테스트를 실행한다. 이 브랜치는 병합 대상이 아니다.
- 병합 직전에 PR head가 위 SHA와 다르면 멈추고 보고한다. 문서만 바뀐 커밋은 예외다.
- #20·#22는 운영 DB나 저널 스키마를 바꾸지 않는다. Migration 없이 코드 갱신과 재시작으로 배포한다. #20은 운영 저널 `auto_stop_runtime`에 `verify:*` 키만 쓰며, 이 키도 F의 `init` 이후에만 생긴다. F-3 `execute`는 추가로 실행 사용자 홈의 `~/.mystockapp/ust20001_verify_send_claimed.json`(전송 선점 기록)을 만든다.
- #20은 account2와 공용인 주문 조회(`trading/kiwoom_execution_evidence.py`)를 fail closed 방향으로만 바꾼다: HTTP 오류·200 이외 상태·코드 20 + 실제 행·연속조회 중 무자료는 빈 결과가 아니라 조회 실패다.
- #20은 자동손절 잔고 어댑터(`LiveStopSellBroker.holdings`)도 fail closed 방향으로만 바꾼다: 종목코드가 비었거나 해석할 수 없는 잔고 행, 음수 수량이 있으면 잔고 조회 실패다(엔진은 잔고 동기화 보류).
- #20은 account2·account4·화면과 공용인 잔고 조회(`trading/kiwoom_readonly.py`의 `get_overseas_account_balance`·`get_account_balance`)도 fail closed 방향으로만 바꾼다: 모든 페이지 HTTP 200 + 성공 코드 0 + 마지막 `cont-yn` 없음·빈 값·`N`일 때만 `complete=True`다. HTTP 206 등 200 이외 상태, 성공 코드 누락, 알 수 없는 `cont-yn`, 반복 `next-key`는 불완전 잔고다(자동손절 보류, 검증 사전 점검 거부·대조 REVIEW, account2 리밸런싱의 전체 잔고 스냅샷 단계 중단). **account2 매도 직전 매도가능수량 확인(`_sellable_quantity`)은 `complete`를 보지 않는다** — 기준 main에도 있는 기존 결함이며 #23으로 분리했다(S01 범위 밖). 화면도 불완전한 미국 잔고의 평가금액은 제외하지만 보유종목 목록에는 반환된 행을 쓴다(#24). 실서버의 마지막 페이지 `cont-yn` 값은 실데이터로 확인하지 않았다 — SHADOW에서 잔고 조회 실패가 반복되면 이 조건부터 확인한다.

이 문서 범위 밖 (각각 별도 승인): 실주문·실취소, `AUTO_STOP_US_MODE=LIVE`, `AUTO_STOP_US_VERIFIED_CONTRACTS` 변경,
UST20001 1주 실매도 검증 실행(절차는 F에 있고 G8·G9·G10 승인 후에만 실행), `AUTO_STOP_US_REPLACE_ENABLED=true`. 자동매수(AUTO BUY) 브랜치는 건드리지 않는다.

### 승인 지점

| ID | 단계 | 승인 전에 보고할 것 |
|---|---|---|
| ⛔ G1 | A-6 CINF 정리 (G5 이후) | A-6 `check` 출력 전체(`fingerprint`, 같은 종목 원본 행 전체, 원주문·정정 주문 끝 3자리, 체결 수량·가격), 키움 앱 주문내역 직접 대조 결과, 직전 백업 파일명, A-2 스냅샷 |
| ⛔ G2 | A-4 DVA refresh | DVA A-3 결과 (2026-12-09 승인·완료: `FILLED` 10, `scanner_in_flight=False`) |
| ⛔ G3 | A-6 ELV 정리 (G5 이후) | G1과 같음 |
| ⛔ G4 | B-3 PR 병합 (#25부터 순서대로, PR마다) | B-1 PR·main 상태, 통합 브랜치 테스트 결과, A-5 DVA 결과, CINF·ELV A-3 결과(정정 체결) |
| ⛔ G5 | B-4 운영 재시작 | 대상 커밋, pytest 결과, Alembic current, 백업 파일명, 진행 중 스캔 없음 |
| ⛔ G6 | C-1 알림 시험 메시지 전송 | 보낼 문구 |
| ⛔ G7 | C-4 계약 기록 커밋·push | 문서 diff (env는 바꾸지 않음) |
| ⛔ G8 | F-1 검증 `init` | 운영 저널 경로, `status` 출력(식별자 없음·검증 기록 없음·증거 디렉터리 없음) |
| ⛔ G9 | F-3 검증 `execute` | F-2 `preflight` 출력 전체(종목·1주·지정가·기준가·보유·매도가능·`preexisting_orders`)와 승인 문자열 |
| ⛔ G10 | F-6 최종 검증 확정 (계약 기록 커밋) | F-4 `reconcile` 결과(`matched`)·증거 JSON, F-5 키움 앱 주문내역·잔고 직접 대조 결과 |
| ⛔ G11 | F-7 검증 종목 잠금 해제 | 해제 방법(이 runbook에 없음, 별도 승인으로 정함), 해제가 필요한 이유, `status` 출력 |
| ⛔ G12 | F-8 `UST20001_SELL` 검증 플래그 추가 | G10 확정 기록 커밋, 플래그 변경 전후 env 값 |

### 공통 금지

- 저널 직접 SQL UPDATE·DELETE, 백업으로 복원·덮어쓰기, 시간 경과만으로 잠금 해제, `resolve`(수동 정리)로 이 3건 처리.
- 기존 포지션·관리 수량·손절가 변경, 종목 등록·해제·LIVE 전환.
- `.env` 값 출력. 다음 키만 이름=값으로 읽는다: `AUTO_STOP_US_*`, `KIWOOM_WEB_ENABLED`, `KIWOOM_TRADING_ENABLED`, `ACCOUNT1_ORDER_ENABLED`, `ACCOUNT4_ORDER_ENABLED`, `ALLOCATION_EXECUTION_MODE`, `SCANNER_ORDER_JOURNAL_PATH`.
- 계좌번호·토큰·원 응답 전문 출력. 주문번호는 끝 3자리만 보고한다.
- 강제 push, `git reset --hard`, 작업 트리 덮어쓰기.
- 검증 스크립트 관련 금지 사항:
  - `verify:*` 키와 증거 디렉터리를 직접 수정하거나 삭제하지 않는다.
  - 승인 문자열을 임의로 만들거나 다시 쓰지 않는다.
  - 거부(`REJECTED`) 뒤에 새 `preflight`와 새 승인 없이 재실행하지 않는다.
  - 운영 저널을 다른 경로로 복사해 실행하지 않는다.

### 즉시 중단하고 보고할 조건

- 작업 트리가 깨끗하지 않거나, 배포 커밋이 예상과 다르거나, 진행 중 스캔이 있음.
- 백업 무결성 `ok`가 아님.
- A-3 결과가 진행 조건과 하나라도 다름 (조회 실패 포함).
- refresh가 409·503을 돌려줌 (재시도하지 않는다).
- `alembic current`가 바뀜, pytest 실패, 재시작 후 health가 기대와 다름.
- `AUTO_STOP_US_MODE`가 SHADOW가 아니거나 `AUTO_STOP_US_REPLACE_ENABLED`가 true. (A~C·F 기준. "CINF·EVRG LIVE 2단계 적용 절차"는 그 절차에 적힌 기대값을 쓴다.)

아래 `$J`는 `SCANNER_ORDER_JOURNAL_PATH`, `$KEY`는 `SITES_API_KEY`다. 명령은 앱 폴더에서 env를 서브셸로 읽어 실행한다:
`KEY=$(grep '^SITES_API_KEY=' .env | cut -d= -f2-)` (출력 금지).

## A. Scanner 저널 불일치 정리

### 경로 확인 결과 (코드 기준 main `71a14a3`, PR #17에서도 같음)

- 표준 갱신 경로: `POST /api/scanner-orders/buy/{id}/refresh` (화면 `체결 확인` 버튼과 같다).
  - `ScannerBuyOrders.refresh()` → `Account1LiveBroker.lookup()` → `ExecutionEvidence.lookup()` → `ust21150` 조회만 한다.
  - 주문(`ust20000/20001`)·취소(`ust20003`) 호출이 없다. `KiwoomOrderClient`는 객체만 만들고 호출하지 않는다.
  - `state=SUBMITTED`인 행만 대상이고 `state`는 바꾸지 않는다. `broker_state`와 `details`(체결·잔여 수량, 확인 시각)만 조건부 UPDATE로 갱신한다 (`WHERE id=? AND state='SUBMITTED'`). 기존 `details`는 병합 보존한다.
  - 고유 대조: 주문번호(그 날짜에 정확히 1건), 종목, 방향(BUY), 수량, 지정가, 주문 시각(`sent_at-1초 ~ +120초`, KST 주문일과 전일). 하나라도 다르면 409로 끝나고 아무것도 쓰지 않는다.
  - 그 날짜 주문내역에 USD가 아니거나 방향·수량이 이상한 행, 중복 주문번호가 하나라도 있으면 조회 실패로 끝난다 (쓰기 없음).
  - 필요한 스위치: `KIWOOM_WEB_ENABLED=true`, `SCANNER_ORDER_JOURNAL_PATH`. 주문 스위치는 필요 없다.
- 무효주문 매핑 (`ExecutionEvidence.normalize`, 자동손절 LIVE 대조도 같은 함수):

  | 증권사 원본 | 조건 | 내부 `broker_state` |
  |---|---|---|
  | `무효주문` | `cncl_qty = ord_qty` 이고 `ord_remnq = 0` | `CANCELLED` (모의 계좌 취소 원주문 표기) |
  | `무효주문` | 그 밖 (`cncl_qty = 0` 등) | `REJECTED` |
  | `체결완료` | `cntr_qty = ord_qty`, `ord_remnq = 0` | `FILLED` |
  | `접수` | `cntr_qty + ord_remnq = ord_qty`, 잔여 > 0 | `OPEN` / `PARTIAL` |
  | 그 밖 | | `UNKNOWN` (미확정 유지) |

  - 자동손절의 Scanner 미확정 판정(`SCANNER_IN_FLIGHT_SQL`)은 `broker_state ∈ {FILLED, CANCELLED, REJECTED}`이면 미확정에서 뺀다.
  - CINF·ELV(체결 0, 잔여 0)는 두 분기 모두 "증권사에 살아 있는 주문 없음 + 체결 0"이므로 차단 해제 판단은 같다. 다만 `REJECTED`라는 이름은 '장 마감 소멸'과 '거부'를 구분하지 않는다. 그래서 A-3에서 `cncl_qty`와 정규화 결과를 먼저 확인한다.
- 장기 미갱신 원인: Scanner 주문 체결 확인은 화면 버튼·API 호출 때만 일어나고 스케줄러·자동손절 엔진이 갱신하지 않는다. CINF·ELV는 미체결(OPEN) 때 한 번 확인된 뒤 다시 확인되지 않았고 DVA는 확인된 적이 없다 (`broker_state` 없음).

### A-1. 백업 (변경 없음)

```bash
( set -a; . ./.env; set +a; .venv/bin/python -m scripts.auto_stop_journal_backup --dest /var/backups/mystockapp --keep 30 )
```
파일명과 무결성 `ok`만 보고한다.

### A-2. 스냅샷 (읽기 전용, 갱신 전후 모두 실행)

```bash
( set -a; . ./.env; set +a; .venv/bin/python - <<'PY'
import os, sqlite3, json
from trading.auto_stop.store import SCANNER_IN_FLIGHT_SQL
J = os.environ["SCANNER_ORDER_JOURNAL_PATH"]
db = sqlite3.connect(f"file:{J}?mode=ro", uri=True); db.row_factory = sqlite3.Row
print("rows", db.execute("SELECT COUNT(*) FROM scanner_buy_orders").fetchone()[0])
for r in db.execute("SELECT * FROM scanner_buy_orders WHERE account_profile='account1' AND ticker IN ('CINF','DVA','ELV') ORDER BY created_at"):
    d = json.loads(r["details"] or "{}")
    print({k: r[k] for k in ("id","ticker","exchange","quantity","price","state","broker_state","created_at","sent_at")},
          "ord_no=*" + str(r["order_number"] or "")[-3:],
          {k: d.get(k) for k in ("filled_quantity","remaining_quantity","checked_at")})
for t in ("CINF","DVA","ELV"):
    print(t, "scanner_in_flight", bool(db.execute(SCANNER_IN_FLIGHT_SQL, (t,)).fetchone()))
for r in db.execute("SELECT id,mode,ticker,state,stop_price,initial_managed_qty,remaining_managed_qty FROM auto_stop_positions WHERE state IN ('ACTIVE','EXITING','NEEDS_REVIEW')"):
    print("pos", dict(r))
PY
)
curl -s -H "Authorization: Bearer $KEY" 127.0.0.1:8000/api/auto-stop/health | jq '{mode, unresolved_orders, needs_review, live_order_block_reason, missing_live_contracts, live_qty_cap}'
```

### A-3. 매핑 사전 확인 (읽기 전용, 저널 쓰기 없음)

refresh가 쓸 값을 같은 함수(`ExecutionEvidence.lookup`)로 미리 본다. 토큰을 새로 발급하므로 **미국 정규장 밖**에서 실행한다.

```bash
( set -a; . ./.env; set +a; OID='<A-2의 해당 id>' .venv/bin/python - <<'PY'
import os, sqlite3
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from scripts.auto_stop_readonly_probe import _client
from trading.kiwoom_execution_evidence import ExecutionEvidence, order_number
J = os.environ["SCANNER_ORDER_JOURNAL_PATH"]
db = sqlite3.connect(f"file:{J}?mode=ro", uri=True); db.row_factory = sqlite3.Row
r = dict(db.execute("SELECT * FROM scanner_buy_orders WHERE id=?", (os.environ["OID"],)).fetchone())
client, token = _client("account1")
ev = ExecutionEvidence(client, token, account="account1")
intent = {"id": r["id"], "order_number": r["order_number"], "ticker": r["ticker"], "side": "BUY",
          "quantity": r["quantity"], "price": r["price"], "created_at": r["created_at"], "sent_at": r["sent_at"]}
m = ev.lookup(intent)
print("lookup", None if m is None else {k: m[k] for k in ("ticker","side","quantity","price","state","filled_quantity","remaining_quantity","order_date")})
num = order_number(r["order_number"]); sent = r["sent_at"] or r["created_at"]
for off in (0, 1):
    day = (datetime.fromtimestamp(sent, ZoneInfo("Asia/Seoul")) - timedelta(days=off)).strftime("%Y%m%d")
    raw = [x for x in ev.rows("ust21150", {"ord_dt": day, "query_tp": "1", "slby_tp": "0", "stex_tp": "", "stk_cd": "",
                                         "oppo_trde_tp": "%", "fr_ord_no": ""}) if str(x.get("stk_cd") or "").strip().upper() == r["ticker"]]
    # 원주문뿐 아니라 같은 종목의 그날 주문 전체(정정 주문·다른 미체결 포함)를 출력한다. 주문번호는 끝 3자리만.
    for x in raw:
        mark = "ORIGINAL" if order_number(x.get("ord_no")) == num else "same_ticker"
        print(day, mark, "ord_no=*" + str(x.get("ord_no") or "").strip()[-3:],
              {k: x.get(k) for k in ("slby_tp_nm","crnc_code","ord_qty","cntr_qty","ord_remnq","cncl_qty","mdfy_qty","ord_uv","cntr_uv","ord_time","cntr_time","ord_stat_nm","comm_ord_tp_nm")})
PY
)
```

진행 조건 (모두 충족해야 A-4로 간다)
- `lookup`이 `None`이 아니고 종목·BUY·수량·지정가가 저널과 같다. 원본 행이 정확히 1건이다.
- CINF·ELV: `state ∈ {REJECTED, CANCELLED}`, `filled_quantity=0`, `remaining_quantity=0`, 원본 `ord_stat_nm=무효주문`. `cncl_qty`를 기록한다.
- DVA: `state=FILLED`, `filled_quantity=quantity`(10), `remaining_quantity=0`, 원본 `체결완료`.
- 하나라도 다르면 멈추고 보고한다 (`None`, `UNKNOWN`, `OPEN`, 수량 불일치, 조회 실패). refresh를 실행하지 않는다.
- 2026-12-09 실행 결과: DVA는 조건 충족. CINF·ELV는 `state=MODIFIED`(원본 `무효주문`, `mdfy_qty=ord_qty`, `cncl_qty=0`)로 조건 불일치 — 영웅문Global에서 정정됐고 같은 날 정정 주문이 전량 체결됐다. refresh는 `MODIFIED`만 기록해 차단이 풀리지 않으므로 실행하지 않았다. A-6으로 처리한다.

### A-4. ⛔ G1·G2·G3 refresh (종목마다 따로 승인)

```bash
curl -s -X POST -H "Authorization: Bearer $KEY" 127.0.0.1:8000/api/scanner-orders/buy/<id>/refresh | jq '{id, ticker, state, broker_state, filled: .details.filled_quantity, remaining: .details.remaining_quantity, checked_at: .details.checked_at}'
```

### A-5. 갱신 후 확인

- A-2를 다시 실행한다. 기대값:
  - 해당 행 `state=SUBMITTED`(불변), `broker_state`가 A-3 결과와 같음, 체결·잔여 수량 일치, `checked_at` 갱신, `scanner_in_flight=False`.
  - 전체 행 수, 다른 행, `auto_stop_positions`(수량·손절가), health `unresolved_orders`·`needs_review`는 불변.
- 갱신 전후 표(상태·`broker_state`·체결·잔여·`scanner_in_flight`)로 보고한다.

### A-6. ⛔ G1·G3 CINF·ELV 정정 체결 정리 (G5 배포 이후, 종목마다 따로 승인)

#25가 병합·배포된 뒤에만 실행한다. 정리가 끝날 때까지 두 종목의 Scanner 미확정 차단은 유지되고, LIVE를 활성화하지 않는다. 운영은 SHADOW다.

1. A-1 백업, A-2 스냅샷.
2. `check` (읽기 전용, 미국 정규장 밖):
   ```bash
   ( set -a; . ./.env; set +a; .venv/bin/python -m scripts.scanner_resolve_modified check --order-id <A-2 id> --replacement-suffix <정정 주문번호 끝 3자리> )
   ```
   `result=MATCHED`, 원주문 `MODIFIED`·정정 주문 `FILLED`, 체결 합계 = 저널 수량인지 확인하고 출력 전체를 보고한다. `REFUSED`이면 멈춘다(재시도하지 않는다).
3. ⛔ 승인 후 `apply`:
   ```bash
   ( set -a; . ./.env; set +a; .venv/bin/python -m scripts.scanner_resolve_modified apply --order-id <id> --replacement-suffix <끝 3자리> --replacement-fill-price <check의 replacement_fill_price> --evidence-fingerprint <check의 fingerprint> --confirm-ticker <종목> --note "영웅문 정정 체결 확인, G1/G3 승인" )
   ```
   도구는 실행 직전 다시 조회하고 모두 일치할 때만 그 행 하나를 `SUBMITTED → RESOLVED_MANUAL`로 바꾼다. 허용 대상은 운영 저널의 CINF·ELV 행 id 두 개뿐이다. 변경 전·후 기록 파일은 `~/.mystockapp/scanner_resolve_modified/`에 따로 남는다.
   `apply`는 실행 직전 조회한 증거의 지문이 승인 때 `check` 지문과 다르면 거부한다(주문내역이 바뀌었으면 새 `check`와 새 승인이 필요하다).
   결과 해석: `RESOLVED`(종료 0) 정상. `REFUSED`(종료 1) 저널 변경 없음, 멈추고 보고한다. `RESOLVED_RECORD_INCOMPLETE`(종료 3) 저널은 바뀌었고 변경 후 기록만 실패했다 — 다시 실행하지 말고 A-2와 변경 전 기록 파일로 상태를 확인해 보고한다. 종료 코드 1이어도 오류 메시지가 `REFUSED`가 아니면 A-2로 먼저 확인한다. 출력 없이 프로세스가 끝났거나 연결이 끊겼으면, 다시 실행하기 전에 A-2로 해당 행 상태부터 확인한다(`RESOLVED_MANUAL`이면 이미 커밋됨).
4. A-2 재실행. 기대값: 해당 행 `RESOLVED_MANUAL`·`broker_state=MODIFIED`, `scanner_in_flight=False`. 전체 행 수·다른 행·`auto_stop_positions`(수량·손절가)·health `unresolved_orders`·`needs_review` 불변.
5. 두 건 모두 끝나면 #25 도구 제거를 별도 PR로 진행한다.

## B. PR #17 병합과 SHADOW 배포

- 대상: PR #17 head `db07babe0c22122e758bdb6e38c5d941c4e0e848` (base main `71a14a3`). 변경 파일에 `alembic/`, `database/`, `trading/auto_stop/journal_migrations/`가 없으므로 운영 DB·저널 Migration은 필요 없다. 배포는 코드 갱신과 재시작이다.
- 2026-12-06 로컬 격리 테스트: PR head에서 1971개 통과.

1. B-1 상태 확인: 위 표의 PR마다 `gh pr view <번호> --json headRefOid,mergeable,state,baseRefName`, 그리고 `git ls-remote origin main`. 각 head SHA가 표의 검토 기준 head와 같고 `MERGEABLE`, main이 `71a14a3`(또는 이 runbook PR 병합 커밋처럼 문서만 바뀐 커밋, 위 순서대로 먼저 병합한 PR의 병합 커밋)인지 확인한다. 그 밖에 코드가 바뀐 커밋이 main에 더 있으면 멈추고 보고한다. 모두 병합한 뒤 main tree가 통합 브랜치 tree와 같은지 확인하고 전체 테스트를 다시 실행한다.
2. B-2 (2026-12-09 변경, Dean 승인): 병합 전에 A-5 DVA 결과와 CINF·ELV A-3 결과를 확인한다. A-3 출력에서 원주문(`ORIGINAL`: `무효주문`, `mdfy_qty=ord_qty`, 체결·잔여·취소 0, 채널 `REST API`), 원주문 이후 같은 종목 매수가 정확히 1건(영웅문Global, 같은 수량, `체결완료`, 잔여 0), 같은 종목 잔여 주문 0건을 모두 확인한다. CINF·ELV의 `scanner_in_flight=False`는 병합 조건이 아니라 **A-6(G5 배포 이후)의 완료 조건**이다. A-6이 끝나기 전에는 두 종목 차단을 유지하고 LIVE로 넘어가지 않는다. A-3 결과가 정정 체결이 아니거나 잔여 주문이 있으면 병합하지 않고 보고한다.
3. ⛔ G4 병합: 기존 승인 절차대로 병합한다 (Squash/merge 방식은 기존 PR 관례를 따른다).
4. ⛔ G5 VM 배포 (미국 정규장 밖):
   - `git status -sb` 깨끗함, `git fetch origin && git log --oneline HEAD..origin/main`으로 받을 커밋 확인.
   - `git diff --stat HEAD origin/main -- alembic alembic.ini database trading/auto_stop/journal_migrations` 가 비어 있음.
   - `/api/scan/status` 진행 중 스캔 없음. A-1 백업 다시 실행.
   - `git pull --ff-only origin main`, `.venv/bin/python -m pytest -q` 통과, `.venv/bin/alembic current` 불변.
   - account2 임시 차단 (G5 승인 범위에 포함해 확인받는다): `.env`의 `ALLOCATION_EXECUTION_MODE`를 `real`에서 `disabled`로 바꾼다(변경 전 `.env` 사본 보관). account2 리밸런싱의 잔고 스냅샷·호가 미리보기·매수·매도 주문 전송이 모두 막히고(`EvidenceBroker`), 기존 주문 대조(조회)는 유지된다. 화면의 실행 가능 표시도 꺼진다(`/api/asset-allocation/rebalance/capabilities`). #23 해결·검증 후 별도 승인으로 복구한다.
   - 서비스 재시작 (`mystockapp-scanner`).
5. B-5 배포 후 확인:
   - `git log -1` = 병합 커밋 SHA. `journalctl -u <서비스> -n 50`에 오류 없음. `/api/health` ok.
   - `/api/auto-stop/health`: `mode=SHADOW`, `shadow_fill_model=NEXT_QUOTE`, `shadow_replace_enabled=true`(현재 운영값 유지), `replace_enabled=false`, `schema_ready=true`, `schema_version=as0001`, `kill_switch=null`.
   - `.env`의 위 허용 키 값이 배포 전과 같음. 예외는 `ALLOCATION_EXECUTION_MODE=disabled` 하나.
   - account2 차단 확인: `/api/asset-allocation/rebalance/capabilities`가 `execution_enabled=false`, `execution_mode=disabled`. account1·account4 주문 스위치(`ACCOUNT1_ORDER_ENABLED`·`ACCOUNT4_ORDER_ENABLED`)와 Scanner 매수 경로는 그대로.
   - 포지션 수·관리 수량·손절가·저널 행 수가 배포 전과 같음 (A-2).
   - Scanner: `/api/scan/status` 정상, `/api/results` 응답, KR·US 다음 예약 스캔 시각.
   - 다음 미국 정규장: "감시 시작" 알림 수신, `heartbeat_age_sec < 60`, 장 마감 후 일일 보고 (`docs/vm_shadow_runbook.md` 8단계).

## C. LIVE 전 운영 확인 (주문 없음)

### C-1. ⛔ G6 알림 전달 시험

손절 실패·감시 장애 알림이 실제로 오는지 확인한다. 자동손절과 같은 전송 함수로 시험 문구만 보낸다 (주문·저널 변경 없음).
```bash
( set -a; . ./.env; set +a; .venv/bin/python -c "from trading.auto_stop.runner import notifier; print(notifier('URGENT', '[자동손절 알림 시험] LIVE 전 알림 경로 확인 — 조치 불필요'))" )
```
- `True`가 나오고 사용자가 Slack·Telegram 수신을 확인한다.
- 최근 실제 알림 전달 상태도 확인한다 (읽기 전용): `SELECT severity, state, COUNT(*) FROM auto_stop_alerts WHERE created_at > strftime('%s','now','-7 days') GROUP BY 1,2` (mode=ro). `FAILED` 또는 `attempts>=5`인 PENDING이 있으면 원인을 보고한다.

### C-2. 외부 heartbeat 동작 확인

- `crontab -l`에 `docs/auto_stop_sell.md` "외부 heartbeat"의 줄이 있는지, `~/.config/mystockapp/heartbeat.env` 권한이 600인지 확인한다 (값은 출력하지 않음).
- 없으면 설치를 안내만 한다 (ping URL은 사용자가 만든다).
- 판정식이 현재 health에서 참인지 직접 확인: 위 cron 줄의 `jq -e ...` 부분만 실행해 종료 코드 0.
- 사용자가 모니터 서비스에서 최근 ping 시각과 경보 채널 시험(서비스의 테스트 알림)을 확인한다.
- 앱 중단 감지는 이 경로뿐이다 (엔진 자체 알림은 엔진이 멈추면 오지 않는다).

### C-3. 주문 권한 영향 확인 (값 읽기만)

LIVE 전송에는 `KIWOOM_TRADING_ENABLED=true`와 `ACCOUNT1_ORDER_ENABLED=true`가 필요하다. PR #21(권한 분리)이 배포된 뒤에는 Scanner 미국 수동 매수에 전용 스위치 `SCANNER_US_BUY_ENABLED=true`가 **추가로** 필요하다. 그래서 LIVE 전환이 수동 매수 권한을 자동으로 넓히지 않는다.

| 스위치 | 함께 열리는 기능 (다른 조건) |
|---|---|
| `KIWOOM_TRADING_ENABLED` | account4 Scanner 수동 매수(`ACCOUNT4_ORDER_ENABLED`), account2 리밸런싱 실행(`ALLOCATION_EXECUTION_MODE=mock/real`), account1 Scanner 수동 매수(`ACCOUNT1_ORDER_ENABLED`와 `SCANNER_US_BUY_ENABLED`) |
| `ACCOUNT1_ORDER_ENABLED` | PR #21 배포 후: 이것만으로는 수동 매수가 열리지 않는다 (`SCANNER_US_BUY_ENABLED`도 필요). PR #21 배포 전: account1 Scanner 수동 매수가 열린다 |

- UST20001 1주 검증 스크립트(F)도 `KIWOOM_WEB_ENABLED`·`KIWOOM_TRADING_ENABLED`·`ACCOUNT1_ORDER_ENABLED`를 실행 선점 트랜잭션에서 다시 확인한다. 실행 도중 하나라도 꺼지면 보내지 않는다. `AUTO_STOP_US_MODE`와는 무관하다.
- 현재 값 7개를 보고한다: `KIWOOM_WEB_ENABLED`, `KIWOOM_TRADING_ENABLED`, `ACCOUNT1_ORDER_ENABLED`, `ACCOUNT4_ORDER_ENABLED`, `SCANNER_US_BUY_ENABLED`, `ALLOCATION_EXECUTION_MODE`, `AUTO_STOP_US_REPLACE_ENABLED`.
- PR #21 배포 확인 방법: 앱의 `GET /api/scanner-orders/capabilities?market=US` 응답 `reason`에 `SCANNER_US_BUY_ENABLED`가 들어 있는지 본다.
- **LIVE 전환 전 조건**: PR #21이 배포되어 있어야 한다. `SCANNER_US_BUY_ENABLED`는 사용자가 미국 수동 매수를 쓰기로 정한 경우에만 true다. 값이 없거나 false면 LIVE를 켜도 수동 매수는 닫혀 있다.
- PR #21 배포 전에 미국 수동 매수를 쓰고 있었다면(`ACCOUNT1_ORDER_ENABLED=true`), 배포 때 `SCANNER_US_BUY_ENABLED`를 둘지 사용자에게 묻는다. 임의로 켜지 않는다.
- `KIWOOM_TRADING_ENABLED`가 false면 LIVE 전환이 account4·account2 실행 경로의 공통 안전장치도 함께 연다는 점을 보고하고 사용자 결정을 기다린다.

### C-4. 조회 전용 계약 확인 (미국 정규장 중, 주문 없음)

`docs/vm_shadow_runbook.md` 6단계와 `docs/auto_stop_sell.md` "조회 전용 확인"을 따른다. 초기 LIVE 최소 범위:

| 계약 | 최소 확인 |
|---|---|
| `USA20101_QUOTE_TIME` | 보유 종목 `quote --samples 5 --interval 20`을 정규장 중간, 개장 직후 2분 안, cutoff(15:55 ET) 직전에 한 번씩. `dt`/`bid_tm`·`cur_prc`를 키움 앱 정규장 현재가와 사용자가 대조. 프리마켓 시각(09:30 ET 이전)이 나오면 기록 |
| `UST21070_SELLABLE` | 미체결 주문이 없는 상태에서 CINF·EVRG `balance`. 행 1개, `sell_alowq` = 앱 매도가능수량 (미체결 매도분 차감 확인은 재주문 기능과 함께 후순위) |
| `UST21150_STATUS` | 과거 주문일 `orders`로 매도 방향 체결 행 1건 이상과 무효·취소 행 1건 이상의 원본 상태·수량·정규화 결과를 앱 주문내역과 대조. A-3 매수 행 결과도 근거로 함께 기록 |

- 사용자가 일치를 확인한 계약만 `docs/auto_stop_sell.md` "조회 전용 확인 기록" 표에 날짜·근거와 함께 기록한다 (⛔ G7). env는 바꾸지 않는다.

## D. 긴급 대응

| 상황 | 조치 | 비고 |
|---|---|---|
| 즉시 신규 매도 중지 | 화면 `전체 긴급 중지`(STOP+사유) 또는 `POST /api/auto-stop/kill-switch {"enabled":true,"confirmation":"STOP","reason":"..."}` | 재시작 불필요, 재시작 후에도 유지. 접수된 주문은 취소하지 않음 |
| SHADOW 복귀 | 긴급 중지 → `.env` `AUTO_STOP_US_MODE=SHADOW` → 재시작 | LIVE 주문·이벤트는 SHADOW에서도 실계좌 주문내역으로 계속 대조된다 (주문 행 mode 기준). 신규 LIVE 매도 없음 |
| 완전 중지 | `.env` `AUTO_STOP_US_MODE=OFF` 또는 `ACCOUNT1_ORDER_ENABLED=false` → 재시작 | 대조는 계속. `ACCOUNT1_ORDER_ENABLED=false`는 account1 Scanner 수동 매수도 막는다 |
| 미체결 LIVE 주문이 남음 | 키움 앱에서 직접 취소 → 다음 대조에서 장중이면 외부 취소로 NEEDS_REVIEW | 앱에 수동 취소 버튼 없음 |
| 장 마감 후 미체결 소멸 | 자동 재주문 없음 (`POST_CLOSE_EXPIRY` 미검증 → 다음 정규장 NEEDS_REVIEW). `무효주문`은 취소 수량이 주문 수량과 같으면 소멸(WARN 알림)로 보고 다음 정규장에, 그 밖에는 즉시 NEEDS_REVIEW | 잔여는 키움 앱에서 직접 판단 |
| 부분체결 | 체결분 반영, 기존 주문을 `PARTIAL_FILLED`로 계속 추적. 주문이 잔여를 남기고 끝나면 재주문 없이 NEEDS_REVIEW. 2단계 적용 시 5분 뒤 취소, 확정 후 잔여만 재주문 | 잔여는 키움 앱에서 직접 판단 |
| UNKNOWN / CANCEL_UNKNOWN | 키움 앱 주문내역에서 주문번호 확인 → 화면 `대조`(증거 해제) | 해제 후에도 NEEDS_REVIEW. 자동 재개·재전송 없음 |
| 같은 종목 외부 매도가 UNKNOWN, 잔량 있는 MODIFIED, 방향 불명이거나, 자기 주문번호 행의 종목·방향이 다름 (#22) | 엔진이 신규 매도·재주문 취소를 보내지 않고 청산 이벤트를 NEEDS_REVIEW로 바꾸며 알림을 보낸다. 키움 앱에서 그 주문의 실제 상태를 확인하고, 살아 있으면 직접 취소한다. 종결이 확인되면 `NEEDS_REVIEW 정리` 절차를 따른다 | 전일의 같은 주문번호는 다른 주문이다. 실제로 종결된 외부 주문(FILLED·CANCELLED·REJECTED·잔량 0 MODIFIED)이면 차단하지 않는다 |
| 손절가 불일치 `stop_mismatch` (#19) | 청산 이벤트와 포지션의 손절가가 다르다. 매도도, 감시 복귀도 하지 않는다(NEEDS_REVIEW + 알림). Scanner 신호의 손절가를 확인한 뒤 `NEEDS_REVIEW 정리` 절차를 따른다 | 어느 손절가도 직접 고치지 않는다 |
| 검증 잠금 때문에 손절이 보류됨 `verify_in_flight`·`verify_lock_unreadable` | 같은 종목 1주 검증 시도가 있다(어느 상태든, `MATCHED` 포함). URGENT 알림이 온다. F-4 `reconcile`·`status`로 상태를 확인하고 보고한다 | 검증 스크립트는 잠금을 풀지 않는다. 시간 경과·재시작·거부·취소·증거 일치로 풀리지 않는다. 해제는 F-7(⛔ G11, 별도 승인)이다. 검증 종목은 자동손절에 등록하지 않는다 |
| 자기 주문번호 표기 차이·해석 불가 `attribution_unknown`·`journal_number_unparseable` (#22) | 저널 `1000`과 주문내역 `000001000`은 같은 주문으로 대조한다. 번호를 해석할 수 없거나 정규화 후 겹치면 신규 매도를 보내지 않고 NEEDS_REVIEW + 알림 | 저널의 원본 번호는 고치지 않는다 |
| 긴급 중지 중 검증 | 새 검증 시도는 만들어지지 않는다(전송 0). 이미 전송된 시도는 `status`의 `broker_sent`로 구분하고 `reconcile`(조회)만 계속한다 | 긴급 중지가 접수된 검증 주문을 취소하지는 않는다. 필요하면 키움 앱에서 직접 취소한다 |
| NEEDS_REVIEW 정리 | 키움 잔고·주문내역과 화면 대조 → `해제` → 필요하면 재등록 → `RESUME` | 저널 직접 수정 금지 |
| 앱이 뜨지 않음 | `journalctl` 확인 → 보고 → 지시에 따라 직전 배포 커밋으로 코드만 되돌림 | 저널은 그대로 |

## CINF·EVRG 대체 검증 적용 절차 (2026-12-18 승인, 운영 미적용)

1. 대체 증거 인정은 완료했다. account1 직접 매도는 미검증이다. 별도 시험 G8·G9, 검증 도구 전용 잠금과 해제는 생략한다. F의 직접 검증 확정과 플래그 승인을 완료로 간주하지 않는다. 추가 SHADOW 기간을 요구하지 않는다.
2. 기존 G7 증거와 12월 18일 미국장 수집 원본·지문·보고 결과를 대조한다. 동일 행의 부호·등락·기준가, 정규장·120초 이내 시세, 분 단위 갱신, 독립 자료와의 일치를 확인한다. 운영 프로세스와 별개로 토큰을 발급하지 않는다.
3. 미지원 배포본에서는 전환하지 않는다. 별도 승인 전인 설정안은 `AUTO_STOP_US_SELL_ALTERNATIVE` 값 `CINF_EVRG_20261218`과 G7 조회 3개 계약이다. `UST20001_SELL`과 `POST_CLOSE_EXPIRY`는 미기재, 재주문 OFF, 오류 임계값 5회 유지. 설정 적용은 별도 승인이 필요하다. 적용 시 health의 `sell_alternative=true`, `direct_sell_verified=false`와 차단 사유를 함께 확인한다.
4. 검증 플래그 변경과 LIVE 전환은 각각 별도 승인 후에만 진행한다. 양쪽 포지션의 계좌·종목·수량·손절가·미확정 주문과 전환 가능 상태를 먼저 확인한다. 전환 후 각각 ACTIVE인지 확인하고 NEEDS_REVIEW나 일부 전환은 정상 완료로 보고하지 않는다.
5. 최초 자연 손절이 발생하면 거래일·계좌·종목·매도 방향·주문번호·지정가·요청량·누적 체결·잔여·전후 보유량을 대조한다. 주문 불명·거부·미체결·부분체결 시 추가 전송하지 않는다. 직접 검증 판정과 플래그 변경은 자동으로 하지 않는다.
6. 두 종목을 외부에서 매매할 때는 먼저 해당 종목 관리를 중지하고 미확정 주문을 확인한다. 원본이 달라졌거나 전환을 되돌려야 할 때는 신규 전송부터 차단한다. 상한 우회, 과거 저널 복원, 직접 SQL, 새 종목에 기존 승인 재사용은 금지한다.

## CINF·EVRG LIVE 2단계 적용 절차 (미체결 취소·잔여 재주문, 운영 미적용)

실행은 Codex가 맡고, 사용자가 Codex에 적용을 지시한 뒤 시작한다. **1~2번 사전 점검을 모두 통과하면 3~5번을 중간 승인이나 추가 정규장 관찰 없이 이어서 한다.** 한 항목이라도 다르면 그 자리에서 멈추고 보고한다. 조건과 한계는 `docs/auto_stop_sell.md` "2026-12-24 LIVE 2단계"를 먼저 읽는다. 실계좌 취소 계약의 미확인 항목은 이 적용으로 확인된 것이 아니다.

시간: 미국 정규장이 아니고 다음 개장까지 1시간 이상 남았을 때 시작한다. 개장 30분 전까지 5번을 끝내지 못하면 6번으로 되돌려 1단계로 개장을 맞는다.

1. **사전 점검 (변경 없음)** — 아래를 모두 확인한다.
   - `git status -sb` 깨끗함, 현재 배포 커밋 SHA 기록(되돌릴 때 쓴다). `git fetch origin` 후 `origin/main`이 사용자가 지정한 배포 SHA와 같음. `git diff --stat HEAD origin/main -- alembic alembic.ini database trading/auto_stop/journal_migrations requirements.txt`가 비어 있음. 진행 중 스캔 없음.
   - S-1 출력: LIVE 포지션이 CINF 5주 $157.61, EVRG 48주 $76.47 두 건뿐이고 모두 `ACTIVE`, 체결 0, 주문 행 없음.
   - S-2 출력: `mode=LIVE`, `kill_switch=null`, `sell_alternative=true`, `replace_enabled=false`, `replace_alternative=null`(배포 전 코드에 이 필드가 있으면 `false`), `live_order_block_reason=null`, `unresolved_orders=0`, `needs_review=0`, `events=[]`, `global_hold.reasons=[]`, `market_open=false`, `verified_contracts`는 조회 3개(`USA20101_QUOTE_TIME`·`UST21070_SELLABLE`·`UST21150_STATUS`)를 포함하고 `UST20001_SELL`·`UST20003_PARTIAL_CANCEL`·`POST_CLOSE_EXPIRY`는 없음.
   - 키움 앱: 두 종목의 보유가 관리 수량 이상이고 미체결 주문 없음.
2. **백업** — A-1 명령으로 저널을 백업하고 무결성 `ok`를 확인한다. `.env`도 복사해 둔다(권한 600). 스키마 변경은 없다.
3. **코드 배포** — `.env`는 그대로 두고 `git pull --ff-only origin main`, `.venv/bin/python -m pytest -q` 통과, 서비스 재시작. `git log -1`이 배포 SHA와 같고 `journalctl`에 오류가 없으며, S-1은 1번과 같고, S-2는 `replace_alternative=false`·`direct_cancel_verified=false`가 보이는 것 말고는 1번과 같은지 확인한다. 매도 동작은 1단계와 같다. 설정과 무관하게 함께 바뀌는 것은 네 가지다: 확인 필요 전환과 알림의 동시 저장, 관리 해제와 매도 선점의 직렬화, 앱에서 취소한 주문의 늦은 체결 계속 대조, 확인 필요 알림의 체결 추적 문구. 하나라도 다르면 6번의 코드 되돌리기를 한다.
4. **설정 적용** — 3번을 통과하면 이어서 아래 두 값을 한 번에 넣고 한 번만 재시작한다. 다른 값은 바꾸지 않는다.
   - `AUTO_STOP_US_REPLACE_ALTERNATIVE=CINF_EVRG_REPLACE_20261224`
   - `AUTO_STOP_US_REPLACE_ENABLED=true`
5. **적용 확인** — S-2에서 `replace_enabled=true`, `replace_alternative=true`, `alternative_replace_block_reason=null`, `live_cancel_block_reason=null`, `live_order_block_reason=null`, `direct_cancel_verified=false`이고 나머지는 3번과 같음. S-1도 1번과 같음. 하나라도 다르면 6번으로 되돌린다. 모두 맞으면 "적용 완료, 실제 취소·재주문은 아직 발생하지 않음"으로 보고한다. 다음 개장 때 "감시 시작" 알림과 `heartbeat_age_sec < 60`을 확인한다.
6. **되돌리기** — 급하면 먼저 화면에서 전체 긴급 중지를 켠다. 긴급 중지는 이미 접수된 주문을 취소하지 않는다.
   - 설정: `AUTO_STOP_US_REPLACE_ALTERNATIVE`는 비우고 `AUTO_STOP_US_REPLACE_ENABLED=false`로 함께 바꿔 재시작한다. 최초 매도 1회 상태로 돌아간다. 취소 대기 중에 끄면 대조는 계속되고 재주문은 나가지 않는다.
   - 코드: 설정을 먼저 되돌린 뒤 1번에서 기록한 커밋으로 코드만 되돌리고 재시작한다. **미확정 주문이나 열린 이벤트가 있으면 코드를 되돌리지 않고 보고한다**(이전 코드는 늦은 체결을 놓칠 수 있다). 저널은 그대로 둔다.
7. **최초 취소·재주문 발생 시** — 아래 "최초 실제 취소·재주문 대조"를 따른다.

**S-1 저널 확인** (읽기 전용, 주문번호는 끝 3자리만 나온다)

```bash
( set -a; . ./.env; set +a; .venv/bin/python - <<'PY'
import json, os, sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo
at = lambda t: datetime.fromtimestamp(t, ZoneInfo("Asia/Seoul")).strftime("%m-%d %H:%M:%S") if t else None
db = sqlite3.connect(f"file:{os.environ['SCANNER_ORDER_JOURNAL_PATH']}?mode=ro", uri=True); db.row_factory = sqlite3.Row
for p in db.execute("SELECT * FROM auto_stop_positions WHERE mode='LIVE' ORDER BY id").fetchall():
    print("포지션", p["id"], p["ticker"], p["state"], "손절가", p["stop_price"], "관리", p["initial_managed_qty"],
          "체결", p["total_filled_qty"], "잔여", p["remaining_managed_qty"], "| 증권사 보유", p["broker_qty_last"], "확인", at(p["last_balance_at"]))
    rows = db.execute("SELECT o.* FROM auto_stop_orders o JOIN auto_stop_exit_events e ON e.id=o.exit_event_id "
                      "WHERE e.position_id=? ORDER BY o.id", (p["id"],)).fetchall()
    for o in rows:
        d = json.loads(o["details"] or "{}")
        claim, proof, final = [(d.get(k) or [{}])[-1] for k in ("claim", "cancel_proof", "final")]
        print("  주문", o["attempt_no"], o["kind"], o["state"], "*" + str(o["order_number"] or "")[-3:], "수량", o["requested_qty"],
              "체결", o["filled_qty"], "지정가", o["limit_price"], "전송 전 보유", claim.get("held"), "| 전송", at(o["sent_at"]),
              "취소요청", at(o["cancel_sent_at"]), "취소번호", bool(o["cancel_order_number"]), "취소증거", proof or None, "종결", at(final.get("at")))
    if rows:
        held = (json.loads(rows[0]["details"] or "{}").get("claim") or [{}])[0].get("held")
        filled = sum(o["filled_qty"] for o in rows)
        print("  검산: 최초 보유", held, "- 주문 체결 합", filled, "= 기대 보유", None if held is None else held - filled)
PY
)
```

**S-2 health 확인** (`$KEY`는 위와 같음)

```bash
curl -s -H "Authorization: Bearer $KEY" 127.0.0.1:8000/api/auto-stop/health | jq '{mode, kill_switch, verified_contracts, sell_alternative, replace_enabled, replace_alternative, alternative_replace_block_reason, live_cancel_block_reason, live_order_block_reason, direct_cancel_verified, unresolved_orders, needs_review, events, global_hold, market_open, heartbeat_age_sec}'
```

### 최초 실제 취소·재주문 대조

엔진은 재주문 전 취소 증거와 보유를 스스로 대조하지만, **재주문의 체결단가와 체결 후 잔고를 맞춰 주는 자동 보고는 없다.** 첫 사례는 사람이 대조한다. 부분체결되거나 취소된 최초 주문에는 `[S01 최초 매도 대조] REVIEW`(전량 청산 미확정)가 정상 흐름에서도 온다.

1. **장중** — `취소 확정`·`재주문 접수` 알림이 오면 S-1을 실행하고 키움 앱 주문내역·잔고와 비교한다. 장중에는 조회 스크립트로 토큰을 새로 발급하지 않는다.
2. **장 종료 후** — S-1을 다시 실행하고, `( set -a; . ./.env; set +a; .venv/bin/python -m scripts.auto_stop_readonly_probe orders --date <미국 거래일 YYYYMMDD> --limit 200 )`로 원본 행을 본다. 출력에 주문번호 전체가 있으므로 보고나 Slack에 붙이지 않는다.
3. 아래를 모두 확인한다.

   | 대조 | 맞아야 하는 값 |
   |---|---|
   | 원주문 | 앱·원본 행의 `ord_qty` = `cntr_qty` + `cncl_qty`, `ord_remnq` = 0. S-1의 체결·취소증거와 같음. `ord_stat_nm` 표기 기록 |
   | 취소 | 취소번호 있음. 취소 요청부터 종결까지 걸린 시간 기록 |
   | 재주문 | 수량 = 원주문 수량 − 원주문 최종 체결. 원주문 종결 뒤에 전송. 같은 시각에 살아 있는 매도는 1건뿐 |
   | 재주문 체결 | 앱의 체결 수량 = S-1, 체결단가 ≥ 지정가 |
   | 누적 | 주문 체결 합 ≤ 승인 수량(CINF 5, EVRG 48). S-1 포지션 `체결`과 같음 |
   | 잔고 | 앱 보유 = S-1 `기대 보유`. 그 사이 직접 매매가 있었으면 그 수량을 따로 적는다 |
   | 매도가능수량 | 취소 확정 뒤 앱 매도가능수량이 언제 복구됐는지 기록(미확인 계약의 근거) |

4. 결과를 Slack에 한 번 보낸다. 모두 맞고 마지막 주문까지 종결됐으면 `MATCHED`, 하나라도 다르거나 확인하지 못했으면 `REVIEW`다. 아직 진행 중이면 `진행 중`으로 적고 종결 뒤 다시 보낸다.
   ```bash
   ( set -a; . ./.env; set +a; .venv/bin/python -c "from trading.auto_stop.runner import notifier; print(notifier('INFO', '[S01 최초 취소·재주문 대조] <MATCHED|REVIEW> · <종목> · 원주문 *<끝3자리> 주문/체결/취소 <a>/<b>/<c> · 재주문 *<끝3자리> 주문/체결 <d>/<e> · 보유 <최초>→<현재> · <다른 점 또는 일치>'))" )
   ```
   `REVIEW`면 `INFO`를 `URGENT`로 바꾼다. `True`가 나오는지 확인한다.
5. `REVIEW`면 전체 긴급 중지를 켜고 보고한다. 저널은 고치지 않는다.
6. `MATCHED`여도 `UST20003_PARTIAL_CANCEL`·`UST20001_SELL`을 추가하지 않는다. 확인한 값과 여전히 모르는 값(부분체결 뒤 취소가 아니었다면 그 행 형태 등)을 `docs/auto_stop_sell.md`에 기록하자고 제안만 한다.

### 무효주문 종결 뒤 늦은 체결 수동 대응

`무효주문`이면서 체결과 취소가 모두 0인 주문은 실제 거부와 구분할 수 없어 바로 종결한다. **그 뒤에 온 체결은 자동 추적하지 않고 저널에도 남지 않으며, 보유가 줄어도 새 알림이 없다.** 신호는 `증권사가 주문을 무효/거부 처리했습니다 … 체결을 자동으로 추적 중인 주문은 없습니다` 알림이다. 자동 매도는 멈춰 있고 다시 나가지 않는다. 위험은 저널 잔여만 믿고 직접 파는 것이다.

1. **바로 팔지 않는다.** 앱에서 그 주문의 주문·체결·취소·잔여 수량과 보유·매도가능수량을 본다. S-1로 저널의 체결과 `전송 전 보유`를 본다.
2. 앱에 잔여가 남아 있으면 살아 있는 주문이다. 앱에서 취소하고 잔여 0을 확인한다.
3. 5분 이상 간격으로 두 번 확인해 체결 수량과 보유가 같을 때까지 기다린다. 장 종료 뒤에도 한 번 더 본다.
4. 계산한다. 앱 체결은 이 포지션의 **모든** 자동손절 주문을 합친다.
   - 실제 남은 관리 수량 = 관리 수량 − 앱 체결 합
   - 최초 보유(첫 주문의 `전송 전 보유`) − 앱 체결 합 = 현재 보유. 다르면 직접 매매나 다른 주문이 섞인 것이므로 팔지 말고 보고한다.
   - 예: 관리 5주, 저널 체결 0, 앱 체결 2이면 남은 수량은 5가 아니라 **3주**다.
5. 직접 팔기로 정하면 화면에서 `해제`가 성공한 것을 먼저 확인한다. 그 뒤 앱에서 4번의 남은 수량 **이하**로만 판다. 해제하면 이 포지션의 자동손절은 끝난다.
6. 저널의 체결 수량은 실제보다 적은 채로 남는다. 직접 SQL, 화면 `대조`(UNKNOWN 전용), 재전환으로 맞추지 않는다. 앱 체결 수량·시각과 저널 차이를 기록해 보고한다. 일일 보고의 체결·잔여도 이 차이만큼 틀리다.

### 2단계 알림 대응

| 알림·상태 | 뜻 | 할 일 |
|---|---|---|
| `증권사가 주문을 무효/거부 처리했습니다` NEEDS_REVIEW | 거부됐거나, 취소·체결 반영 전에 종결됨. 이후 체결은 자동 추적하지 않는다 | 위 "무효주문 종결 뒤 늦은 체결 수동 대응" |
| `cancel_stuck` (URGENT) | 취소가 5분 넘게 확정되지 않음 | 앱에서 원주문 확인. 확정 전에는 재주문이 나가지 않지만, `CANCEL_PENDING`은 나중에 확정되면 자동 재주문할 수 있다. 직접 매도하려면 먼저 전체 긴급 중지를 켜고, 원주문 종료와 `해제` 성공을 확인한다 |
| 재주문 대기 `holding_mismatch`·`sellable_wait` (URGENT) | 취소는 확정됐지만 매도가능수량이 모자라거나 보유가 예상보다 많음. **걸려 있는 매도 주문이 없다** | 수량이 맞으면 자동으로 이어진다. 급하면 화면에서 `해제`가 성공한 것을 확인한 뒤 앱에서 직접 매도. 해제가 거부되면 재주문이 이미 나간 것이므로 앱에서 매도하지 않는다 |
| `외부에서 취소된 것으로 보이지만` NEEDS_REVIEW | 앱에서 취소한 주문의 체결·취소 합이 주문 수량과 아직 다름 | 앱에서 체결 수량 확인. 늦은 체결은 자동 반영된다. 수량이 맞을 때까지 `해제`는 거부되고 재주문은 없다. 주문번호가 기록되지 않은 `UNKNOWN`만은 자동 대조되지 않으므로 앱에서 수량을 확인한 뒤 주문번호로 다시 해제한다 |
| `보유 N주 < 관리 잔여` NEEDS_REVIEW | 체결로 설명되지 않는 보유 감소 | 자동 재개 없음. 앱 주문내역·잔고 확인 후 직접 처리 |
| `replace_cutoff` (URGENT) | 취소는 확정됐지만 마감 5분 전을 지나 재주문하지 않음. **걸려 있는 매도 주문이 없다** | 필요하면 앱에서 직접 매도. 다음 거래일에도 자동 재전송 없음(NEEDS_REVIEW) |
| `CANCEL_UNKNOWN` (URGENT) | 취소 응답을 받지 못함. 원주문이 살아 있을 수 있다 | 앱에서 확인 후 직접 처리. 나중에 취소가 확인되면 NEEDS_REVIEW로 바뀌며 자동 재주문은 없다. 원주문이 미체결이거나 취소 수량이 맞지 않으면 화면의 `대조`도 거부된다. 이때는 보고하고 저널을 고치지 않는다 |
| 재주문 한도 도달 NEEDS_REVIEW | 세션 3회 소진 | 마지막 주문은 남아 있다. 앱에서 판단 |

## F. UST20001 1주 실매도 검증 (별도 승인 후, 미국 정규장 중)

대체 승인 적용 중에는 이 절차를 실행하지 않는다. 대체 승인 설정이 있으면 검증 도구의 주문 전송이 차단된다.

`docs/auto_stop_sell.md` "1주 실매도 검증 스크립트"를 먼저 읽는다. 저널은 `SCANNER_ORDER_JOURNAL_PATH`만 쓴다. 경로 인자는 없다.

**전제 조건**
- 위 6개 PR이 배포되어 있다.
- 조회 전용 3개 계약이 확인되어 있다(C-4).
- 긴급 중지가 꺼져 있다.
- `AUTO_STOP_US_REPLACE_ENABLED=false`다.

**종목 선정**
- 사용자가 정한다. 검증만을 위해 아무 종목이나 팔지 않는다.
- CINF·EVRG는 제외한다.
- 자동손절 관리 종목, 그리고 당일·전일에 같은 종목 매도 이력이 있는 종목은 거부된다.

**스위치**: `KIWOOM_WEB_ENABLED`·`KIWOOM_TRADING_ENABLED`·`ACCOUNT1_ORDER_ENABLED`가 true여야 한다. C-3 영향표를 다시 확인한다.

명령은 env 서브셸로 실행한다: `( set -a; . ./.env; set +a; .venv/bin/python -m scripts.auto_stop_ust20001_verify <명령> )`

1. **F-1 ⛔ G8 `init`** (최초 1회, 주문·조회 없음)
   - 먼저 `status`를 실행해 다음을 확인한다: `identity=null`, 시도 0건, 증거 디렉터리 `<저널 파일명>.ust20001_verify/`가 없거나 비어 있다.
   - `status`의 `send_claimed=false`도 확인한다. `true`이면 이미 실거래 전송 권한이 선점된 것이므로 F를 더 진행하지 않고 보고한다.
   - 승인 후 `init`을 실행한다.
   - `init`이 거부되면(전송 선점 기록·식별자·기록·증거 파일이 이미 있음) 멈추고 보고한다. 지우거나 우회하지 않는다.
2. **F-2 `preflight --ticker <T>`** (증권사 조회 전용·주문 없음. 운영 저널에는 일회용 승인 `verify:issued:<번호>`를 기록한다)
   - 지정가와 일회용 승인 문자열을 받는다: `SELL:<T>:1@<P>:account1:J<8자>:N<8자>`.
   - 승인은 발급 후 3600초 안에, 같은 정규장 세션에서만 유효하다.
   - **전송 허용 시각**: KST 날짜와 미국 거래일이 같은 구간에만 실행된다. EST(11~3월)는 09:30~09:58 ET(KST 23:30~23:58), EDT는 09:30~10:58 ET(KST 22:30~23:58). 주문내역 날짜 계약이 검증되지 않아, 그 밖에서는 주문을 이 시도로 귀속할 수 없기 때문이다. F-2와 F-3을 모두 이 구간 안에서 실행한다.
3. **F-3 ⛔ G9 `execute --ticker <T> --price <P> --confirm "<승인 문자열>"`** (실제 주문 실행 승인 → 주문 전송·응답 기록)
   - 사용자가 승인 문자열을 그대로 돌려준 경우에만 실행한다.
   - **일회성**: 실거래 전송 권한은 한 번만 선점된다. 결과(SUBMITTED·REJECTED·UNKNOWN·NOT_SENT)가 무엇이든 이후 `execute`는 새 승인 문자열이 있어도 항상 거부된다. 저널 삭제·초기화·경로 변경·재시작으로도 다시 보낼 수 없다(`~/.mystockapp/ust20001_verify_send_claimed.json`). 이 파일과 `verify:*` 기록을 지우지 않는다.
   - **브로커 호출 직전 최종 확인**: 선점 커밋 뒤, 매도 직전에 긴급 중지·주문 권한·현재 시각(정규장·cutoff·전송 허용 시각·세션)·승인 만료·사전 점검 관측 신선도(30초)·시세를 다시 확인한다. 하나라도 어긋나면 매도하지 않고 결과가 `NOT_SENT`다(`details.final_check`에 사유). 이 경우에도 선점은 소비되어 다시 실행할 수 없다.
   - 거부·응답 불명·미전송·검증 실패로 추가 실매도가 필요하면 F를 반복하지 않는다. 키움 앱 주문내역·잔고를 확인해 보고하고, 별도 승인 절차를 따른다.
   - 선점 전 거부 메시지(전송 0회)가 나오면 그대로 보고한다. 거부 사유: 긴급 중지, 권한 꺼짐, cutoff 경과, 전송 허용 시각 밖, 시세나 사전 점검이 낡음, 금액 상한 초과, 자동손절·Scanner와 경합, 주문내역·잔고 조회 실패(HTTP 오류·불완전·모순 응답·식별 불가 잔고 행), 기존 주문 조회 결과 불일치, 이미 전송 권한 선점.
4. **F-4 `reconcile`과 `status`** (증거 수집. 둘 다 증권사에 주문·취소를 보내지 않고 잠금을 풀지 않는다. `reconcile`은 운영 저널에 상태 전이·대조 증거를, 증거 디렉터리에 증거 파일을 쓴다. `status`는 저널을 읽기만 한다)
   - `reconcile` 결과는 셋뿐이고, **어느 결과든 종목 잠금은 유지된다.**
     - `matched` → `MATCHED`: 증거 일치(주문 귀속·전량 체결·잔고 1주 감소·전후 재조회·기존 주문 불변). **최종 검증 확정이 아니다.** F-5로 간다.
     - 대기(상태 `SUBMITTED` 그대로): `unmatched`(주문내역에 아직 없음 — 빈 응답을 취소·종료로 보지 않음), `open`(미체결 — 스크립트는 취소하지 않음), `balance_pending`(체결은 보이지만 잔고 미반영). 몇 분 뒤 다시 `reconcile`한다.
     - `review` → `REVIEW`: 다시 판정하지 않는다. 조회 실패·불완전·모순 응답(주문·잔고), 귀속 불명, 상태·수량 충돌, **사전 점검 때 있던 주문의 변화**(예: 취소됐던 매수가 다시 미체결), 취소·거부, 다른 같은 종목 주문, 잔고 불일치, 재조회 변화가 모두 여기다. `note`·`order_rows`와 키움 앱 주문내역·잔고를 대조해 보고한다.
   - `MATCHED`는 **전송과 같은 미국 거래일**의 대조에서만 나온다. 그날 안에 대조를 마친다. 다음 날 이후 대조는 `review`다.
   - 미체결이 오래가면 사용자가 키움 앱에서 직접 취소할 수 있다. 그 뒤 `reconcile`은 `review`(체결 0주 취소)이며 재전송하지 않는다.
   - `UNKNOWN`·`REJECTED`·`NOT_SENT`·`REVIEW`·`MATCHED`는 다시 판정하지 않는다. `UNKNOWN`은 `candidates`와 키움 앱 주문내역을 대조해 보고한다.
   - `concurrent_change`: 다른 대조가 먼저 상태를 바꿔 이번 판정은 기록되지 않았다. 보고된 `attempt.state`(저널 확정 상태)를 기준으로 다시 `reconcile`한다.
   - 주문번호는 끝 3자리만 보고한다.
5. **F-5 운영자 직접 확인** (주문 없음)
   - 키움 앱에서 검증 주문의 주문번호·종목·방향(매도)·수량 1·지정가·체결 수량·체결가를 직접 본다.
   - 키움 앱 잔고에서 그 종목 보유가 사전 점검 보유 − 1인지 본다.
   - 같은 종목의 다른 주문(사전 점검 때 있던 주문 포함)이 그대로인지 본다.
   - 증거 JSON(`auto_stop_ust20001_verify_attempt1.json`)의 `matched` 근거와 위 결과가 모두 같은지 대조해 보고한다. 하나라도 다르면 F-6으로 가지 않는다.
6. **F-6 ⛔ G10 최종 검증 확정**
   - F-4 `matched`와 F-5 대조가 모두 일치할 때만 승인을 요청한다.
   - 승인 후 `docs/auto_stop_sell.md` "미검증 API 계약과 검증 절차" 확인 기록 표(C-4와 같은 형식)에 `UST20001_SELL` 행(확인 시각, 필드 일치 여부, 판정 `확인`)를 기록하고 커밋한다. 계좌번호·토큰·원 응답 전문은 적지 않는다.
7. **F-7 ⛔ G11 종목 잠금 해제** (선택)
   - 검증 잠금(`verify:lock:account1`)은 그 종목의 자동손절 매도·Scanner 매수만 막는다. 다른 종목, LIVE 전환, 검증 플래그에는 영향이 없다. 그 종목을 자동손절에 등록하거나 Scanner로 매수할 필요가 없으면 잠금을 유지해도 된다.
   - **이 runbook에는 해제 명령이 없다.** 검증 스크립트에도 없다. 직접 SQL UPDATE·DELETE, 저널 복원으로 풀지 않는다. 해제가 필요해지면 방법을 별도 승인으로 정한 뒤 진행한다.
   - 잠금을 해제해도 전송 선점 파일은 지우지 않는다(검증 스크립트 영구 재실행 금지).
8. **F-8 ⛔ G12 검증 플래그 변경**
   - G10 확정 기록이 커밋된 뒤에만 진행한다.
   - 별도 승인으로 운영자가 `AUTO_STOP_US_VERIFIED_CONTRACTS`에 `UST20001_SELL`을 추가한다. 스크립트는 플래그를 바꾸지 않는다.
9. **영구 재실행 금지 확인** (F-3 이후 언제든)
   - `status`의 `send_claimed=true`, `block_reason`에 "이미 선점"이 나오는지 확인한다. F-7로 잠금을 해제한 뒤에도 같아야 한다.

## E. 보고 형식

- A: 백업 파일명, 종목별 A-3 결과(원본 상태·`cncl_qty`·정규화), 갱신 전후 표, 차단 여부 변화.
- B: PR #17 병합 커밋, 배포 SHA, 재시작 시각, health 요약, env 허용 키 불변 여부, 포지션·저널 불변 여부, Scanner 확인, 다음 정규장 감시 시작·일일 보고 요약.
- C: 알림 시험 결과, 최근 7일 알림 전달 상태, heartbeat 설치·판정·모니터 확인, 주문 스위치 6개 값과 권한 확대 여부, 계약별 확인 결과.
- F: 매 단계 `status` 요약(식별자 앞 8자, 시도 상태, `broker_sent`, 잠금, `send_claimed`), `preflight` 계획, `execute` 결과 상태(`NOT_SENT`이면 `final_check` 사유), `reconcile` 판정과 근거(주문번호 끝 3자리, 상태·체결·잔량, 잔고 전후), F-5 키움 앱 대조 결과.
- 남은 LIVE_BLOCKER와 다음 승인 지점.
