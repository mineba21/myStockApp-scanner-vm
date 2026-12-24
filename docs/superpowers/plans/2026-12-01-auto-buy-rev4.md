# 자동매수 rev4 구현 계획

> **에이전트 작업자용:** 필수 하위 스킬은 superpowers:subagent-driven-development(권장) 또는 superpowers:executing-plans다. 단계는 체크박스(`- [ ]`)로 추적한다.

**목표:** PR #16의 자동매수 SHADOW를 rev4로 바꾼다.
- 정규장 초반 전용
- 장전(09:25~09:29:30 ET) 프리마켓 7% 차단(H2)
- 재주문 0회
- 보고서 누락일 복원 제거
- Codex 78a5e1e 리뷰 결함 8건 수정

**구조:** 기존 rev3 코드(78a5e1e)를 고친다. 새 아키텍처, 새 외부 API, 스키마 변경은 없다. 재주문 코드는 삭제하지 않고 설정으로 끈다.

**기술 스택:** Python 3.11.18, pandas 1.5.3, SQLite, pytest

**설계 문서:** `docs/superpowers/specs/2026-12-01-auto-buy-rev4-design.md` (rev4). rev4에 없는 내용은 `2026-11-30-auto-buy-simplification-design.md`(rev3)를 따른다.

## 전역 제약

- 브랜치는 `ccr-c4e498f2-e6cfic`(PR #16, Draft)다. 일반 Push만 한다. main Merge, Force Push, 운영 VM 변경, 운영 Migration, S01 변경, SHADOW 활성화, LIVE 주문은 하지 않는다.
- S01(`trading/auto_stop/`), Scanner, `web/`, `trading/kiwoom_*` 파일은 바꾸지 않는다. 자동매수 코드에서 하위 클래스를 만들거나 import하는 것만 허용된다.
- 실제 키움 호출과 운영 DB는 테스트에 쓰지 않는다. 검증 토큰은 실제 VM 증거를 확인하기 전까지 운영 기본값에서 켜지 않는다. **기본값은 빈 집합이다.**
- 값:
  - 장전 창: `09:25:00 ≤ t < 09:29:30` ET
  - 프리마켓 시작: `04:00` ET
  - 7% 기준: `S×1.07` (`CHASE_PCT`)
  - 최초 지정가: `floor_cent(S×1.01)`
  - `max_replaces_per_session = 0`
  - 시작 창: 개장 ~ 개장+30분
  - 매수 종료: 개장+60분
  - 가상 손절 조회 간격: 60초
- 새 종료 사유 문자열:
  - `CHASE_7PCT_PREOPEN` (`SKIPPED_OPEN`)
  - `PREOPEN_UNVERIFIED` (`BLOCKED`)
  - 남은 REPRICE 확정: 기존 `REPLACE_LIMIT`
- 검증 토큰 환경변수는 `AUTO_BUY_US_RT_VERIFIED_CONTRACTS`(쉼표 구분)다. 토큰은 `USA20101_PREOPEN`, `USA20101_HIGH_SCOPE`.
- 커밋 메시지 끝에 다음 두 줄을 붙인다:
  `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`
  `Claude-Session: https://claude.ai/code/session_01Ex2wCiUWn1bTXfVzPnuL1S`
- 테스트는 `.venv/bin/python -m pytest`로 돌린다. 안전성 테스트를 삭제하거나 완화하지 않는다. 삭제·변경한 테스트는 사유와 대체 테스트를 보고서에 적는다.

## 검토 중점

1. **장전 창 경계:** 09:24:59 tick은 조회하지 않는다. 09:29:30 이후 첫 tick에서 응답이 없는 종목은 보류한다. 작업 2의 `test_preopen_window_bounds`.
2. **같은 종목을 두 전략이 계획:** 응답 1건을 공유한다. 7%이면 두 계획이 함께 종료되고, 실패이면 둘 다 보류된다. 작업 2의 `test_preopen_shared_ticker`.
3. **재시작한 프로세스가 장전 창 중간에 시작:** 60초 쿨다운 때문에 창 안에 보내지 못하면 보류(H2)한다. 시작은 하지 않는다. 작업 2의 `test_preopen_startup_cooldown_blocks`.
4. **토큰이 없는 기본 설정:** 모든 계획이 `BLOCKED(PREOPEN_UNVERIFIED)`이고 주문은 0건이다. 그래도 엔진은 정상 상태이며 오류 알림 폭주가 없다(이벤트 1건, WARN). 작업 2의 `test_no_token_blocks_all_quietly`.
5. **기존 저널에 남은 `CANCEL_REQUESTED(REPRICE)`:** 재시작하면 시세 없이 `CANCELLED(REPLACE_LIMIT)`로 확정되고 REPLACE는 0건이다. 작업 1의 `test_leftover_reprice_confirms_without_replace`.

---

### Task 1: 재주문 0회 기본값과 남은 REPRICE 처리

**파일:**
- 수정: `trading/auto_buy_us/settings.py` (`max_replaces_per_session: int = 0`)
- 수정: `trading/auto_buy_us/engine.py` `_settle_cancel` — 재주문 횟수 검사(`replace_count >= max_replaces`)를 `q is None or held` 대기보다 **먼저** 한다
- 테스트: `tests/test_auto_buy_us_buy_cycle.py`
  - 재주문을 전제한 기존 테스트는 엔진 설정에 `max_replaces_per_session=3`을 명시해 그대로 둔다. 비활성 경로의 회귀 보호용이다.

**인터페이스:** 공개 시그니처 변경 없음.

- [ ] **1단계: 실패하는 테스트**

```python
def test_default_no_reprice(env):            # 기본 설정: 5분이 지나도 REPRICE 0건, 10:30에 CANCELLED(WINDOW_END), 사이클 BUY 주문 1건
def test_leftover_reprice_confirms_without_replace(env):
    # max=3 엔진에서 CANCEL_REQUESTED(REPRICE)를 만들고(cancel_script PENDING), 새 Engine(기본 max=0)·새 WorkerLock으로 재시작
    # → 시세 무효 tick에서도 CANCELLED(end_reason="REPLACE_LIMIT"), REPLACE 0건, LEDGER_ERROR 0건
def test_no_carry_over_next_day(env):        # 미체결 주문은 다음 거래일에 남지 않음
```

- [ ] **2단계:** `.venv/bin/python -m pytest tests/test_auto_buy_us_buy_cycle.py -q` → 새 테스트 FAIL
- [ ] **3단계:** 구현한다. 재주문 전제 테스트에 `max_replaces_per_session=3`을 명시한다.
- [ ] **4단계:** `-k auto_buy_us` 전체 PASS
- [ ] **5단계:** 커밋한다. 첫 커밋에 이 계획 문서와 수정한 설계 문서를 함께 넣는다.

---

### Task 2: 장전 프리마켓 검사(H2)와 검증 고가

**파일:**
- 수정: `settings.py`
  - `PREOPEN_START = time(9, 25)`, `PREOPEN_END = time(9, 29, 30)`, `PREMARKET_START = time(4, 0)` (ET)
  - `Settings.verified_contracts: frozenset`, `from_env`에서 `AUTO_BUY_US_RT_VERIFIED_CONTRACTS`를 파싱한다. 모르는 토큰은 무시하고 경고를 남긴다.
- 수정: `market.py`
  - `QuoteEvidence.high: Decimal | None = None` (기본값이 있어 기존 생성자와 호환된다)
  - `_OrderbookClient(KiwoomReadOnlyClient)`: `get_overseas_orderbook`를 덮어써서 응답 `summary`를 `self.last_orderbook[(ticker, exchange)]`에 둔다. `build_market_data`가 이 클래스를 쓴다.
  - `KiwoomMarketData.quote()`: 고가는 `last_orderbook`의 `high_pric`를 양수 Decimal로 바꿔 넣는다. 잘못된 값이면 None.
  - `KiwoomMarketData.preopen_quote(ticker, exchange) -> QuoteEvidence`: `reader.quote` 결과에 `decision.preopen_reason`을 적용한다. 정규장 `validate`와 `close_guard`는 적용하지 않는다. `source='PREOPEN'`.
- 수정: `decision.py`
  - `preopen_reason(price, as_of, received_at, session_open_ts, session_day, verified: frozenset, settings) -> str | None`
  - 사유는 다음 순서로 판정한다:
    - `PREOPEN_UNVERIFIED_CONTRACT` (토큰 없음)
    - `price_invalid`
    - `no_quote_time`
    - `not_today`
    - `before_premarket` (< 04:00)
    - `not_preopen` (≥ 개장)
    - `stale` (`received_at − as_of > quote_max_age_sec`)
- 수정: `engine.py`
  - `_work_inner`: 당일이 거래일이고 `PREOPEN_START ≤ ET 시각 < 개장`이면 `_preopen_check(now, clk)`를 부른다.
  - `_preopen_check`
    - 장전 창 안: 당일 `PLANNED` 종목 가운데 아직 응답이 없는 것을 종목 단위로 조회한다(`_mkt()` 경유).
    - 응답 1건을 `abu_quotes`에 남긴다. 계획마다 판정한다:
      - 유효이고 `P ≥ S×1.07` → `ledger.start_buy(... OpenVerdict(False, "CHASE_7PCT_PREOPEN"))`
      - 유효이고 `P < S×1.07` → 통과 표시
      - 무효 → `end_buy(..., "BLOCKED", "PREOPEN_UNVERIFIED")`
    - 예산 부족이나 429로 보내지 못했으면 다음 tick에 다시 시도한다.
    - **창이 끝난 뒤 첫 tick**(또는 개장 뒤 첫 처리)에서는, 판정되지 않은 계획을 모두 `BLOCKED(PREOPEN_UNVERIFIED)`로 끝낸다.
  - 장전 판정 결과는 `abu_quotes`(`source='PREOPEN'`, 당일, 종목)로 다시 계산할 수 있다. 그래서 runtime 키를 새로 만들지 않는다. "통과"는 당일 `PREOPEN` 유효 관측이 있고 `P < S×1.07`인 경우다.
  - `_buy_step` PLANNED 시작 검사:
    - 장전 통과 기록이 없으면 `BLOCKED(PREOPEN_UNVERIFIED)`.
    - `USA20101_HIGH_SCOPE` 토큰이 있고 `q.high ≥ S×1.07`이면 `SKIPPED_OPEN(CHASE_7PCT)`.
- 수정: `tests/auto_buy_us_fakes.py`
  - `FakeMarket.preopen_quote`(대본 `preopen_prices`)와 `high`
  - `Env` 설정에 두 토큰을 기본으로 넣는다. 토큰 없는 경우는 전용 테스트로 확인한다.
- 테스트: `tests/test_auto_buy_us_preopen.py` (신규)

**인터페이스:**
- 만드는 것: `Settings.verified_contracts`, `QuoteEvidence.high`, `KiwoomMarketData.preopen_quote`, `decision.preopen_reason`, 엔진 `_preopen_check`
- 쓰는 것: `ledger.start_buy`, `ledger.end_buy`, `ledger.record_quote`, `decision.chase_hit`

- [ ] **1단계: 실패하는 테스트**

```python
def test_preopen_chase_ends_cycle_permanently(env): ...   # 09:26 P=107 → SKIPPED_OPEN(CHASE_7PCT_PREOPEN); 9:31 P=100 → 주문 0건
def test_preopen_pass_then_starts(env): ...               # 09:26 P=103 → 통과; 9:31 → WORKING(101.00)
@pytest.mark.parametrize("case", ["no_token","other_day","after_open","before_4am","stale","bad_symbol"])
def test_preopen_invalid_blocks_only_that_ticker(env, case): ...   # AAA 무효 → BLOCKED(PREOPEN_UNVERIFIED), BBB 정상 시작
def test_preopen_window_bounds(env): ...                  # 09:24:59 조회 0건; 09:29:30 이후 첫 tick 미응답 → BLOCKED
def test_preopen_budget_retry_within_window(env): ...     # 첫 시도 BudgetExhausted → 다음 tick 재시도·성공
def test_preopen_shared_ticker(env): ...                  # 두 전략 같은 종목 → preopen 호출 1회, 두 계획 같은 결과
def test_preopen_startup_cooldown_blocks(env): ...        # 잠금 09:29:00 획득(쿨다운 60초) → 창 안 전송 0 → BLOCKED
def test_no_token_blocks_all_quietly(env): ...            # verified_contracts 빈 집합 → 전부 BLOCKED, WARN 이벤트 1건, TICK_ERROR 0
def test_verified_high_blocks_start(env): ...             # 토큰 있음, 9:31 P=103·high=107.5 → SKIPPED_OPEN(CHASE_7PCT)
def test_unverified_high_ignored(env): ...                # HIGH_SCOPE 토큰 없음 → high 무시, P=103 → WORKING
def test_settings_parse_verified_contracts(monkeypatch): ...  # 기본 빈 집합, "USA20101_PREOPEN, X" → {"USA20101_PREOPEN"}
def test_orderbook_client_captures_high(): ...            # FakeKiwoomAdapter 응답 high_pric → QuoteEvidence.high
```

- [ ] **2단계:** `.venv/bin/python -m pytest tests/test_auto_buy_us_preopen.py -q` → FAIL
- [ ] **3단계:** 구현한다.
- [ ] **4단계:** `-k auto_buy_us` 전체 PASS
- [ ] **5단계:** 커밋

---

### Task 3: 엔진 리뷰 결함 #2·#4·#7

**파일:** `trading/auto_buy_us/engine.py`, 테스트 `tests/test_auto_buy_us_review3.py` (신규)

- **#2:** `_buy_step` WORKING 분기에서 `t_eff ≥ manage_end`이면 `observe`를 부르지 않고 바로 `request_cancel(WINDOW_END)`. 기한 뒤에도 executor가 보고하는 체결(`CancelResult.fill_qty`)은 계속 반영한다.
- **#4:** `_regular` 종목 루프에서 유효 시세를 받으면, 그 종목 처리부터 `held=False`로 `_process_ticker`를 부른다. 같은 시세로 손절을 판정한다. 그 tick의 나머지 종목도 `held=False`로 처리하고, 오류 횟수 0 기록은 지금처럼 tick 끝에 한다.
- **#7:** `_work`의 `except AuthFailed`에서 `_auth_failed(self.clock(), …)`를 부른다. 관측 시각 기준이다. `_mkt` 생성 실패 경로도 같은 시각을 쓴다.

- [ ] **1단계: 실패하는 테스트**

```python
def test_no_virtual_fill_after_manage_end(env): ...        # 10:30:05 수신 시세 ≤ 지정가 → FILLED 0, CANCELLED(WINDOW_END)
def test_executor_fill_after_deadline_still_recorded(env): ... # 10:30 뒤 CancelResult(fill_qty=4) → 로트 4주 반영
def test_first_valid_quote_after_hold_applies_stop(env): ...  # 연속 오류 5회 뒤 첫 유효 시세 ≤ K → 같은 tick STOP_EXIT, 오류 0
def test_auth_retry_from_observation_time(env): ...        # tick 시작 t, 실패 관측 t+12 → next_retry_at == t+12+60
```

- [ ] **2~4단계:** RED → 구현 → `-k auto_buy_us` PASS
- [ ] **5단계:** 커밋

---

### Task 4: 인프라 리뷰 결함 #3·#5·#6

**파일:** `worker.py`, `limiter.py`, `journal_migrations/versions/abu0002_buy_state_machine.py`, `schema.py`. 테스트는 `tests/test_auto_buy_us_review3.py`에 추가한다.

- **#5:**
  - `WorkerLock`이 잡을 때 `owner_pid = os.getpid()`를 기록한다.
  - `held()`/`intact()`/`try_acquire()`는 `os.getpid() != owner_pid`이면 상속받은 fd를 **unlock하지 않고 닫는다**. 상태를 초기화한 뒤 쥐지 않은 것으로 다룬다(`try_acquire`는 새로 시도해 BUSY).
  - 모듈 수준 `os.register_at_fork(after_in_child=_reset_inherited)`로 살아 있는 인스턴스(`weakref.WeakSet`)를 초기화한다.
- **#6:**
  - `CallBudget.acquire(api_id, *, guard_sec: float = 0.0)`, `_gate`가 `[09:00 KST − guard_sec, 10:00 KST)`를 막는다.
  - `ThrottledSession.request`는 `kw["timeout"]`(숫자 또는 (connect, read) 튜플의 합, 없으면 10초)+1초를 `guard_sec`로 넘긴다.
- **#3:**
  - abu0002 `upgrade()`의 마지막 검사에 `structure_diff(raw, version="abu0002")`가 빈 목록인지를 추가한다(커밋 전).
  - `upgrade_journal`은 Alembic 전에 파일 권한 검사(`target_problem`)를 이미 한다. 이것을 유지한다.
  - 커밋 뒤 `schema_status` 실패 메시지에는 "롤백 불가, 백업에서 복원 필요, 런타임은 SCHEMA_NOT_READY로 거부"를 넣는다.
  - abu0002의 DDL 문장(`ddl_v2.py`)은 바꾸지 않는다.

- [ ] **1단계: 실패하는 테스트**

```python
def test_forked_child_does_not_own_lock(tmp_path): ...     # os.fork(): 자식 held() False, try_acquire() False, 종료코드로 전달; 부모 held() True
def test_peak_guard_blocks_before_0900_kst(): ...          # 08:59:50 KST, guard 11초 → BudgetExhausted, 전송 0
def test_peak_guard_allows_outside(): ...                  # 08:59:40 KST, guard 11초 → 전송
def test_abu0002_structure_mismatch_rolls_back(tmp_path, monkeypatch): ...  # 기대 구조 불일치 주입 → 예외, 파일 해시·버전 abu0001 유지
```

- [ ] **2~4단계:** RED → 구현 → `-k auto_buy_us` PASS
- [ ] **5단계:** 커밋

---

### Task 5: 보고서 — 누락일 복원 제거, 미확정 사이클 청산 제외, 손절 감시 공백

**파일:** `engine.py` `_catch_up_reports`, `report.py`, 테스트 `tests/test_auto_buy_us_report.py`, `tests/test_auto_buy_us_engine.py`

- **R4:**
  - `_catch_up_reports` → 직전 마감 세션 하나만 만든다(`last_report_day == L`이면 아무것도 하지 않는다). 다음 세션 개장 뒤라면 late로 표시한다.
  - 누락일 반복 생성을 삭제한다.
  - 보고서는 기존 `_skipped_days`로 `누락 거래일: [목록] (N일)`을 표시한다. 누락일에는 `abu_daily_perf` 행을 만들지 않는다.
- **#8:** `report.trades`에서 사이클에 열린 BUY(`PLANNED`, `WORKING`, `CANCEL_REQUESTED`, `UNKNOWN`)가 있으면 `closed=False`. 현금, 실현손익, MDD는 그대로 둔다.
- **손절 감시 공백:**
  - `stop_watch_gaps(db, day) -> list[dict]`: 보유 로트마다 `[max(opened_at, open_ts), min(closed_at or close_ts, close_ts)]` 구간에서 그 종목의 유효 `abu_quotes.received_at` 간격이 `gap_max_sec`(300초)를 넘은 구간을 찾는다.
  - 보고서에 `손절 감시 공백: N건 [종목…]`을 표시한다. N>0이면 그 날 성과 줄에 `데이터 부족: 성과 확정 불가`를 붙인다.
- 삭제할 테스트는 다음과 같다. 대체 테스트를 보고서에 적는다.
  - `test_reports_regenerated_for_missed_days_without_duplicates` → `test_missed_days_listed_not_regenerated`
  - 그 밖의 누락일 재생성 전제 테스트

- [ ] **1단계: 실패하는 테스트**

```python
def test_missed_days_listed_not_regenerated(env): ...      # 화~목 다운 → 금 tick: 목요일 보고 1건만(late), 화·수 daily_perf 없음, 보고서에 "누락 거래일" 2일
def test_open_buy_cycle_not_counted_closed(store): ...     # 로트 전부 CLOSED + UNKNOWN BUY → closed 0, PF None
def test_stop_watch_gap_reported(store): ...               # 로트 보유 중 10:00~10:10 시세 없음 → 공백 1건, "성과 확정 불가"
def test_no_gap_no_flag(store): ...
```

- [ ] **2~4단계:** RED → 구현 → `-k auto_buy_us` PASS
- [ ] **5단계:** 커밋

---

### Task 6: 문서와 전체 회귀

**파일:** `docs/auto_buy_us_shadow.md`, `tests/test_auto_buy_us_docs.py`, rev4 설계 문서 끝에 "부록 B. rev4 테스트 변경 목록"

- 운영 문서에 넣을 내용:
  - 장전 검사, H2 보류, 검증 토큰(기본 비활성)과 VM 확인 절차
  - 재주문 0회, 남은 REPRICE 처리
  - 누락일 표시, 손절 감시 공백
  - 리뷰 결함 수정 요약
  - 활성화 조건(rev4 9장)
- 문서 테스트에 넣을 문자열: `CHASE_7PCT_PREOPEN`, `PREOPEN_UNVERIFIED`, `AUTO_BUY_US_RT_VERIFIED_CONTRACTS`, `USA20101_PREOPEN`, `USA20101_HIGH_SCOPE`, `09:25`, `max_replaces_per_session`, `손절 감시 공백`, `누락 거래일`
- [ ] 회귀:

```bash
.venv/bin/python --version; .venv/bin/python -c "import pandas;print(pandas.__version__)"
.venv/bin/python -m pytest tests/ -q -k auto_buy_us
.venv/bin/python -m pytest tests/ -q -k "auto_stop or s01"
.venv/bin/python -m pytest -q
git diff --stat origin/main HEAD -- trading/auto_stop scanner web 'trading/kiwoom_*' trading/scanner_buy_orders.py alembic database config.py
```

기대 결과: 모두 통과하고 diff는 비어 있다.

- [ ] 커밋

## 자체 점검

- **설계 대비:**
  - R1·R2 → 작업 2
  - R3 → 작업 1·3
  - R4 → 작업 5
  - R5 → 변경 없음(60초 유지)
  - R6 → 우선순위는 이미 구현됨. 공백 표시는 작업 5
  - R7 → 작업 1(#1 남은 REPRICE), 3(#2·#4·#7), 4(#3·#5·#6), 5(#8)
  - 7장 파일 목록 → 작업 1~6
- **이름 일관성:** `preopen_reason`, `preopen_quote`, `verified_contracts`, `QuoteEvidence.high`, `stop_watch_gaps`, `guard_sec`, `owner_pid`
