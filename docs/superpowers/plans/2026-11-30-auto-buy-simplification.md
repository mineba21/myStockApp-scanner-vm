# 자동매수 SHADOW 단순화 구현 계획

> **에이전트 작업자용:** 필수 하위 스킬은 superpowers:subagent-driven-development(권장) 또는 superpowers:executing-plans이다. 이 계획을 작업 단위로 실행한다. 단계는 체크박스(`- [ ]`)로 추적한다.

**목표:** PR #16의 자동매수 SHADOW를 "Scanner → 매수 주문 관리 → (가상) 손절"의 단순한 구조로 바꾼다. 매수 상태 머신, 7% 추격 상한, 단일 작업자 flock, 단순 가상 손절, 저널 abu0002가 들어간다.

**구조:**
- 신호·전략·수량·시세·인증 모듈은 그대로 둔다.
- 실행 구조를 바꾼다. Lease·fencing·저널 호출 예약을 없애고, 프로세스 수명 동안 쥐는 flock과 메모리 호출 제한을 쓴다.
- 가상 매도 주문(재가격·이월·마감 트랜잭션)을 즉시 가상 청산(`STOP_EXIT`)으로 바꾼다.
- 매수는 `PLANNED → WORKING → CANCEL_REQUESTED → (CANCELLED + REPLACE)` 상태 머신으로 관리한다.

**기술 스택:** Python 3.11.18, pandas 1.5.3, SQLite 3.45.1(표준 `sqlite3`), 저널 전용 Alembic, pytest

**설계 문서:** `docs/superpowers/specs/2026-11-30-auto-buy-simplification-design.md` (rev3). 장·절 번호(예: 8.2, C5)는 이 문서를 가리킨다. 작업자는 설계 문서와 이 계획을 함께 읽는다.

## 전역 제약

- 브랜치는 `ccr-c4e498f2-e6cfic`(PR #16)다. main 직접 Push·Merge, Force Push, PR #14 Close는 하지 않는다.
- Commit·Push는 사용자가 구현 시작을 승인한 뒤에만 한다. 첫 커밋에는 설계 문서와 이 계획을 함께 넣는다.
- 커밋 메시지 끝에는 다음 두 줄을 붙인다:
  `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`
  `Claude-Session: https://claude.ai/code/session_01Ex2wCiUWn1bTXfVzPnuL1S`
- S01(`trading/auto_stop/`), Scanner(`scanner/`), 키움 공통 모듈(`web/kiwoom_*`, `trading/kiwoom_*`)은 수정하지 않는다. import만 한다.
- 실제 키움 호출, 실제 주문, 운영 DB·운영 저널은 테스트에 쓰지 않는다. 운영 VM 변경·운영 Migration·SHADOW 활성화·LIVE 구현은 하지 않는다.
- 기본 `AUTO_BUY_US_RT_MODE=OFF`. OFF/SHADOW만 허용하고 주문 TR은 부르지 않는다. 런타임은 DDL을 실행하지 않는다.
- 정책 값(설계 3장)은 바꾸지 않는다. B00/B00-N/B01, 슬리브 30%, 위험 0.75%, Heat 4%, 종목 15%, 섹터 35%, R 3~15%, 비용 `unit_cost`/`unit_proceeds`(10bp), 호출 제한(전체·TR별 초당 1회, tick당 20회, KST 09:00~10:00 전송 0, 429 → 60초).
- 새 상수:
  - `CHASE_PCT = Decimal("0.07")`
  - `buy_manage_min = 60` (개장 후 분)
  - 시작 창 `open_check_wait_min = 30` (기존)
  - 재주문 간격 `replace_after_sec = 300` (기존)
  - 재주문 최대 `max_replaces_per_session = 3` (기존)
  - `startup_cooldown_sec = 60`
- 금액·가격 계산은 `Decimal`로 한다. 센트 내림은 `ROUND_FLOOR`, 올림은 `ROUND_CEILING`이다. 7% 비교는 반올림 전 값으로 한다.
- 사용자에게 보이는 문구(이벤트 사유·보고서·오류 메시지)는 한국어로 쓴다. 코드 식별자는 영어다.
- 테스트 명령은 `.venv/bin/python -m pytest …`이다. 새 테스트는 `config`/`database.models`를 conftest보다 먼저 import하지 않는다.

## 검토 중점

설계가 암시하지만 작업 단위 테스트가 놓치기 쉬운 입력이다. 사람이 겪을 가능성이 높은 순서로 적었다. 각 줄에는 소유 작업에 넣을 고정 테스트를 함께 적었다.

1. **정확히 경계값인 시세:** `P == S×1.07`은 종료, `P == K`는 `STOP_REACHED`, `P == cap7`은 허용이다. 작업 4의 `test_boundaries_exact`.
2. **10:30 직전에 보냈는데 응답은 10:30 이후에 도착한 시세:** REPLACE를 만들지 않고 `WINDOW_END`로 끝낸다(C6). 작업 7의 `test_late_response_after_manage_end_never_replaces`.
3. **같은 tick 갭다운:** WORKING 주문이 지정가로 체결된 직후 같은 시세가 `≤ K`다. 체결분 포지션이 같은 tick에 그 시세로 청산된다. 작업 8의 `test_gap_down_fill_and_stop_same_tick`.
4. **잠금 파일이 이미 있는데 심볼릭 링크이거나, 하드 링크가 여럿이거나, 다른 사용자 소유다:** 잠그지 않고 `LOCK_REFUSED`로 끝내며 저널에는 쓰지 않는다. 작업 2의 `test_lock_file_refusals`.
5. **취소 요청과 확인 사이에 같은 전략의 다른 종목이 체결돼 현금이 줄었다:** 확인 시점 재검사가 줄어든 현금으로 수량을 다시 정한다. 작업 7의 `test_confirm_recheck_uses_current_cash`.

---

## 파일 구조

| 파일 | 작업 | 책임 |
|---|---|---|
| `trading/auto_buy_us/journal_migrations/ddl_v2.py` (신규, 동결) | 1 | abu0002 문장, 거부 조건 SQL, 삭제할 runtime 키 |
| `trading/auto_buy_us/journal_migrations/versions/abu0002_buy_state_machine.py` (신규) | 1 | 거부 조건 → 보존 해시 → 재작성 → FK·무결성 → 해시 비교 |
| `trading/auto_buy_us/journal_migrations/env.py` | 1 | 연결에서 `PRAGMA foreign_keys=OFF` (C1) |
| `trading/auto_buy_us/schema.py` | 1 | 버전별 기대 구조, `preservation_digest`, `v2_incompatibilities`, `upgrade_journal` 안으로 옮긴 사전 검사 |
| `scripts/auto_buy_us_journal_migrate.py` | 1 | 사후 검증을 v2 기준으로 (재작성 객체 제외, 보존 해시 비교) |
| `trading/auto_buy_us/worker.py` (신규) | 2 | `WorkerLock`, `LockFileRefused`, `consistency_problems` |
| `trading/auto_buy_us/store.py` | 2, 3 | `busy_timeout` 2초. Lease·fence 제거 |
| `trading/auto_buy_us/limiter.py` | 3 | 메모리 간격·쿨다운, `hold_until`, `on_cooldown` 콜백. `JournalBudgetState` 제거 |
| `trading/auto_buy_us/runner.py` | 3 | 프로세스 전역 `WorkerLock`, `LOCK_REFUSED` 알림 |
| `trading/auto_buy_us/engine.py` | 3, 7, 8, 10 | tick 골격, 복구 점검, `api_phase`, 매수 상태 머신, 가상 손절, 마감 뒤 처리 |
| `trading/auto_buy_us/settings.py` | 3, 4, 7, 8 | 필드 추가·제거 (각 작업에 명시) |
| `trading/auto_buy_us/decision.py` | 4, 8 | `chase_cap`, `chase_hit`, `reprice_limit`, `reprice_check`, `end_condition`, `StopVerdict.ref`. `exit_limit` 제거 |
| `trading/auto_buy_us/executor.py`, `fill_model.py` | 4, 8 | `Observation.qty`, `CancelResult`. `sell_fill` 제거 |
| `trading/auto_buy_us/ledger.py` | 5, 6, 8 | 예약 범위 확장, 부분체결·로트, 취소·재주문, `stop_exit`. 매도 함수 제거 |
| `trading/auto_buy_us/sizing.py` | 5 | 변경 없음 (`sleeve_state` 입력만 바뀜) |
| `trading/auto_buy_us/report.py` | 9 | 사이클 단위 지표, 지연 생성 표시, 사이클 요약, 가정 문구 |
| `docs/auto_buy_us_shadow.md`, `tests/test_auto_buy_us_docs.py` | 11 | 운영 문서와 문서 테스트 |
| `tests/auto_buy_us_fakes.py` | 3, 7 | `make_engine(lock=…)`, `ScriptedExecutor` |

테스트 파일:
- 신규:
  - `test_auto_buy_us_schema_v2.py` (1)
  - `test_auto_buy_us_worker.py` (2)
  - `test_auto_buy_us_restart.py` (3)
  - `test_auto_buy_us_buy_cycle.py` (7)
  - `test_auto_buy_us_stop.py` (6, 8)
- 수정: 기존 `test_auto_buy_us_*` 파일. 각 작업에 교체·삭제 대상을 적었다.

---

### Task 1 (작업 1): 저널 abu0002와 Migration 검사 이동

**파일:**
- 신규: `trading/auto_buy_us/journal_migrations/ddl_v2.py`
- 신규: `trading/auto_buy_us/journal_migrations/versions/abu0002_buy_state_machine.py`
- 수정: `trading/auto_buy_us/journal_migrations/env.py` (`PRAGMA foreign_keys=ON` 줄 → `OFF`)
- **변경 금지:** `trading/auto_buy_us/journal_migrations/versions/abu0001_initial.py`와 `ddl_v1.py`는 한 글자도 바꾸지 않는다(사용자 안전 조건 "기존 abu0001 변경 금지"). abu0001은 `structure_diff(raw)`를 인자 없이 부르므로, 기본값이 v1이어야 한다.
- 수정: `trading/auto_buy_us/schema.py`, `scripts/auto_buy_us_journal_migrate.py`
- 테스트: `tests/test_auto_buy_us_schema_v2.py`(신규), `tests/test_auto_buy_us_schema.py`(기대 버전 `abu0002`로)

**인터페이스:**
- 만드는 것:
  - `ddl_v2.DDL_V2: tuple[str, ...]`:
    - `abu_orders_new` 생성. state CHECK에 `CANCEL_REQUESTED`, `UNKNOWN`, kind CHECK에 `STOP_EXIT`를 더한다. 나머지 열과 순서는 v1과 같다.
    - `INSERT INTO abu_orders_new SELECT * FROM abu_orders` → `DROP TABLE abu_orders` → `ALTER TABLE abu_orders_new RENAME TO abu_orders`
    - 인덱스 `abu_order_open`을 `WHERE state IN ('PLANNED','WORKING','CANCEL_REQUESTED','UNKNOWN')`로 다시 만든다.
    - 트리거 `abu_orders_terminal_no_update`/`_no_delete`를 같은 4개 상태 기준으로 다시 만든다.
    - `ALTER TABLE abu_fills ADD COLUMN position_id INTEGER REFERENCES abu_positions(id)`
    - 트리거 `abu_positions_closed_no_update`/`_no_delete` (`WHEN OLD.state='CLOSED'`, `RAISE(ABORT, 'abu immutable')`)
  - `ddl_v2.GUARDS: tuple[tuple[str, str], ...]`: (사유 코드, 건수를 세는 SELECT) 5개. 설계 11장 표 그대로다. `OPEN_SELL_ORDERS`, `INCOMPATIBLE_POSITION_EXITING`, `INCOMPATIBLE_POSITION_SELL_HISTORY`, `OPEN_BUY_WORKING`, `CLOSE_INCOMPLETE`(`abu_runtime` key `close_failed`가 있고 value가 JSON null이 아님).
  - `ddl_v2.OBSOLETE_RUNTIME_KEYS = ("lease", "lease_seq", "api_budget", "notify_inflight", "closed_day")`
  - `ddl_v2.REBUILT = ("abu_orders", "abu_order_open", "abu_orders_terminal_no_update", "abu_orders_terminal_no_delete", "abu_fills")`: 정의가 바뀌는 객체
  - `schema.EXPECTED_SCHEMA_VERSION = "abu0002"`
  - `schema.expected_objects(version: str = "abu0001") -> dict`: 메모리 DB에 `DDL_V1`, 그리고 `version="abu0002"`면 `DDL_V2`까지 적용한 결과다(C2). 버전별로 캐시한다. **기본값은 v1이다.** v2가 필요한 호출자(`schema_status`, 스크립트 `_verify`, 테스트)는 `version=EXPECTED_SCHEMA_VERSION`을 명시한다.
  - `schema.structure_diff(db, version: str = "abu0001") -> list[str]`: 기본값 v1 (abu0001 리비전 호환). `schema_status`는 `version=EXPECTED_SCHEMA_VERSION`으로 부른다.
  - `schema.PRESERVED_TABLES = ("abu_orders", "abu_fills", "abu_positions", "abu_sleeves", "abu_daily_perf", "abu_order_events")`
  - `schema.preservation_digest(db) -> dict[str, tuple[int, str]]`: 표마다 (행 수, SHA-256). 열은 **v1 열 목록**(메모리 v1 DB의 `PRAGMA table_info`)만, `ORDER BY rowid`.
  - `schema.v2_incompatibilities(db) -> list[str]`: 걸린 사유 코드 목록. abu_ 표가 없으면 빈 목록이다.
  - `schema.upgrade_journal(path, *, allow_create=False, revision="head") -> str`
    - 이미 있는 파일이면 Alembic 전에 다음을 검사하고, 실패하면 `ValueError`(메시지 한국어)를 낸다:
      - `PRAGMA integrity_check == 'ok'`
      - abu_ 외래키 위반 0건
      - `v2_incompatibilities` 빈 목록 (버전이 abu0001일 때만)
    - `revision`은 테스트에서 abu0001 저널을 만들 때만 쓴다.
  - abu0002 `upgrade()`의 순서:
    1. `v2_incompatibilities`가 있으면 `RuntimeError("[코드,…] …")`
    2. `OBSOLETE_RUNTIME_KEYS`를 `DELETE`
    3. `before = preservation_digest`
    4. `DDL_V2` 실행
    5. `foreign_key_check`(abu_ 대상)가 비어 있고 `PRAGMA integrity_check == 'ok'` (C12. `quick_check`가 아님)
    6. `after == before`가 아니면 `RuntimeError`
- 쓰는 것: 기존 `DDL_V1`, `target_problem`, `secure_files`

- [ ] **1단계: 실패하는 테스트 작성** (`tests/test_auto_buy_us_schema_v2.py`)

```python
def test_fresh_journal_is_v2(tmp_path):
    p = str(tmp_path / "j.sqlite")
    assert upgrade_journal(p, allow_create=True) == "abu0002"
    assert schema_status(p)["schema_ready"]

def test_v2_accepts_new_states_and_kind(v2): ...      # CANCEL_REQUESTED·UNKNOWN 상태, STOP_EXIT kind INSERT 성공, 'BOGUS' 는 IntegrityError
def test_v2_open_index_blocks_new_order_while_cancel_requested(v2): ...   # 같은 (strategy,ticker,BUY) 두 번째 INSERT → IntegrityError
def test_v2_cancelled_order_is_immutable(v2): ...
def test_v2_closed_position_rejects_update_and_delete(v2): ...           # OPEN 은 UPDATE 가능, CLOSED 는 'abu immutable'
def test_v2_fills_position_id_nullable(v2): ...

def test_v1_to_v2_preserves_history(tmp_path):
    p = make_v1_journal_with_history(tmp_path)   # revision="abu0001" 로 만들고 FILLED BUY·CLOSED 포지션·FILLED SELL·sleeves·daily_perf·events 를 넣는다
    before = digest(p); seq = sqlite_sequence(p)
    assert upgrade_journal(p) == "abu0002"
    assert digest(p) == before and sqlite_sequence(p) == seq   # id·AUTOINCREMENT 보존

@pytest.mark.parametrize("seed,code", [
    (SELL_WORKING, "OPEN_SELL_ORDERS"), (POS_EXITING, "INCOMPATIBLE_POSITION_EXITING"),
    (POS_REPLACED, "INCOMPATIBLE_POSITION_SELL_HISTORY"), (BUY_WORKING, "OPEN_BUY_WORKING"),
    (CLOSE_FAILED, "CLOSE_INCOMPLETE")])
def test_v1_incompatible_refused_and_unchanged(tmp_path, seed, code):
    p = make_v1_journal(tmp_path, seed); h = file_sha(p)
    with pytest.raises(ValueError, match=code):
        upgrade_journal(p)
    assert file_sha(p) == h and version(p) == "abu0001"

def test_v1_planned_buy_open_and_needs_review_positions_are_allowed(tmp_path): ...
def test_v2_removes_obsolete_runtime_keys(tmp_path): ...     # lease·api_budget·closed_day 지움, heartbeat·exchanges 유지
def test_digest_mismatch_rolls_back(tmp_path, monkeypatch): ...  # 두 번째 digest 만 다르게 → 예외, 버전 abu0001 유지
def test_direct_upgrade_refuses_fk_violation(tmp_path): ...  # 스크립트 없이 upgrade_journal 직접 호출 → ValueError
def test_migrate_script_v1_to_v2_ok(tmp_path): ...           # main([...]) == 0, 보고서 result OK
def test_migrate_script_check_reports_incompatibility_exit2(tmp_path): ...
```

- [ ] **2단계: 실패 확인**

실행: `.venv/bin/python -m pytest tests/test_auto_buy_us_schema_v2.py -q`
기대: FAIL (`upgrade_journal`가 `abu0001`을 돌려주거나 `revision` 인자가 없다)

- [ ] **3단계: 구현.** 위 인터페이스대로 만든다.
  - 재작성은 `PRAGMA foreign_keys=OFF` 연결에서만 성공한다(C1). `defer_foreign_keys`는 쓰지 않는다.
  - abu0001 리비전의 "기존 객체가 있으면 v1과 같아야 한다" 검사는 `version="abu0001"`로 비교한다.
  - 스크립트 `run()`: 사전 점검에 `v2_incompatibilities`를 더해 exit 2로 끝낸다. `--check`도 포함한다.
  - 스크립트 `_verify()`: `ddl_v2.REBUILT` 객체는 "정의 변경" 검사에서 뺀다. 표 데이터 비교는 `abu_orders`, `abu_fills`, `abu_runtime`, `abu_alembic_version`을 빼고 전체 해시로 한다. `preservation_digest`는 이관 전후 일치를 확인한다.

- [ ] **4단계: 통과 확인**

실행: `.venv/bin/python -m pytest tests/test_auto_buy_us_schema_v2.py tests/test_auto_buy_us_schema.py tests/test_auto_buy_us_review2.py -k "schema or migrat or p2_" -q`
기대: PASS. 이어서 `.venv/bin/python -m pytest tests/ -q -k auto_buy_us` 전체도 PASS여야 한다. v2는 v1 값을 모두 받아들이므로 기존 런타임 코드는 그대로 동작한다.

- [ ] **5단계: 커밋** (사용자 승인 뒤). 설계 문서와 이 계획을 함께 넣는다.

```bash
git add docs/superpowers/specs/2026-11-30-auto-buy-simplification-design.md docs/superpowers/plans/2026-11-30-auto-buy-simplification.md \
  trading/auto_buy_us/journal_migrations trading/auto_buy_us/schema.py scripts/auto_buy_us_journal_migrate.py tests/test_auto_buy_us_schema*.py
git commit -m "feat(auto_buy_us): 저널 abu0002 — 매수 상태·STOP_EXIT·로트 연결, 거부 조건과 보존 검증"
```

---

### Task 2 (작업 2): 단일 작업자 잠금과 정합성 점검 모듈

**파일:**
- 신규: `trading/auto_buy_us/worker.py`
- 수정: `trading/auto_buy_us/store.py` (`connect`: `timeout=2`, `PRAGMA busy_timeout=2000`)
- 테스트: `tests/test_auto_buy_us_worker.py`

**인터페이스:**
- 만드는 것:
  - `class LockFileRefused(Exception)`: 메시지는 한국어
  - `class WorkerLock`
    - `__init__(self, journal_path: str, clock=time.time)`. `self.path = journal_path + ".lock"`, `acquired_at: float | None`, `recovered: bool = False`
    - `try_acquire(self) -> bool`
      - 이미 쥐고 있으면 `True`. fd를 프로세스 수명 동안 유지하고 tick마다 풀지 않는다.
      - 처음 잡을 때 `acquired_at = clock()`
      - 파일은 `os.open(path, O_RDWR|O_CREAT|O_NOFOLLOW|O_CLOEXEC, 0o600)`로 연다.
      - `fstat` 결과가 일반 파일이 아니거나, `st_nlink > 1`이거나, `st_uid != os.getuid()`이면 `LockFileRefused`
      - 모드가 0600보다 넓으면 `fchmod(0o600)`
      - `fcntl.flock(fd, LOCK_EX|LOCK_NB)`가 실패하면 fd를 닫고 `False`
      - 잡으면 파일 내용을 `"{pid} {acquired_at}\n"`으로 덮어쓴다.
    - `held(self) -> bool`
    - `close(self) -> None`: 테스트 전용으로 프로세스 종료를 흉내 낸다. fd를 닫고 `acquired_at=None`, `recovered=False`
  - `consistency_problems(db) -> list[str]`: 읽기 전용이다. 문제를 한국어 문장 목록으로 돌려준다.
    - `PRAGMA quick_check != 'ok'`
    - `OPEN` 포지션 수량 ≠ 로트 체결 합. `abu_fills.position_id = pos.id`의 `SUM(qty)`로 계산한다.
    - 연결된 체결이 하나도 없는 abu0001 시절 로트는 `abu_fills f JOIN abu_orders o`(`o.side='BUY'`, 같은 strategy·ticker, `f.at = pos.opened_at`, `f.position_id IS NULL`)의 `SUM(f.qty)`로 계산한다. 기존 `record_buy_fill`이 체결 시각과 `opened_at`에 같은 `now`를 썼기 때문이다.
    - 열린 BUY 주문의 유일성은 인덱스가 보장하므로 검사하지 않는다.

- [ ] **1단계: 실패하는 테스트 작성**

```python
def test_lock_busy_across_processes_and_released_on_death(tmp_path):
    jp = str(tmp_path / "j.sqlite")
    child = subprocess.Popen([sys.executable, "-c", HOLD_SCRIPT, jp], stdout=subprocess.PIPE)   # 잡고 "ok" 출력 후 대기
    assert child.stdout.readline().strip() == b"ok"
    lock = WorkerLock(jp)
    assert lock.try_acquire() is False
    child.kill(); child.wait()
    assert lock.try_acquire() is True and lock.held()

def test_lock_held_across_calls_and_second_instance_busy(tmp_path):
    a, b = WorkerLock(jp), WorkerLock(jp)
    assert a.try_acquire() and a.try_acquire()        # 같은 인스턴스는 계속 True, acquired_at 불변
    assert b.try_acquire() is False                   # 같은 프로세스의 다른 fd 도 BUSY (flock 은 열린 파일 단위)
    a.close(); assert b.try_acquire()

def test_lock_file_mode_is_0600(tmp_path): ...        # umask 022 에서도 0600, 기존 0644 파일은 0600 으로 고침
def test_lock_file_refusals(tmp_path): ...            # 심볼릭 링크·하드 링크 2개 → LockFileRefused. root 일 때만 다른 uid 소유도 확인
def test_consistency_ok_for_fresh_and_legacy_lot(store): ...
def test_consistency_detects_qty_mismatch(store): ...  # OPEN 포지션 qty 를 체결 합과 다르게 넣으면 문제 1건
def test_busy_timeout_is_2s(store): ...               # PRAGMA busy_timeout == 2000
```

- [ ] **2단계: 실패 확인.** `.venv/bin/python -m pytest tests/test_auto_buy_us_worker.py -q` → FAIL (모듈 없음)
- [ ] **3단계: 구현.** 위 인터페이스대로 만든다. 엔진은 아직 이 모듈을 쓰지 않는다.
- [ ] **4단계: 통과 확인.** 같은 명령 PASS, `-k auto_buy_us` 전체 PASS
- [ ] **5단계: 커밋**

```bash
git add trading/auto_buy_us/worker.py trading/auto_buy_us/store.py tests/test_auto_buy_us_worker.py
git commit -m "feat(auto_buy_us): 프로세스 수명 flock WorkerLock 과 복구 정합성 점검"
```

---

### Task 3 (작업 3): 엔진·러너를 단일 작업자 구조로 전환 (Lease·fencing·저널 예약 제거)

**파일:**
- 수정: `trading/auto_buy_us/store.py`
  - 제거: `LeaseLost`, `set_fence`/`clear_fence`/`_check_fence`, `acquire/renew/release_lease`, `_raw_tx`의 `fenced`
  - `tx()`는 일반 `BEGIN IMMEDIATE` 트랜잭션이 된다.
- 수정: `trading/auto_buy_us/limiter.py`
- 수정: `trading/auto_buy_us/engine.py`: `tick`, `_tick_owned` → `_tick_locked`, `_mkt`, `_call`, `_finish`, 모든 `except LeaseLost`, `_renew` 제거
- 수정: `trading/auto_buy_us/runner.py`, `trading/auto_buy_us/settings.py`
  - `lease_sec` 제거
  - `startup_cooldown_sec: int = 60` 추가 (C10, 환경변수 없음)
- 수정: `tests/auto_buy_us_fakes.py`
  - `make_engine(..., lock=None)`. `None`이면 `WorkerLock(store.path, clock)`을 만든다. `owner` 인자는 없앤다.
- 수정: `tests/test_auto_buy_us_engine.py`
  - `Env`가 `self.lock = WorkerLock(self.path, self.clock)` 하나를 모든 엔진에 공유한다.
  - `Env.new_engine(label, settings=None, market=None, lock=None)`. `label`은 표시용이라 기존 호출 40곳을 고치지 않는다.
  - `Env.settings`에 `startup_cooldown_sec=0`
- 테스트 신규: `tests/test_auto_buy_us_restart.py`

**인터페이스:**
- `CallBudget(settings, clock=time.time, sleep=time.sleep)`
  - `require_state`, `attach_state`, `state` 제거
  - `not_before: float = -inf`
  - `hold_until(self, ts: float) -> None`: 늘리기만 한다.
  - `on_cooldown: Callable[[float], None] | None = None`
  - `_gate` 순서: 피크 → `max(cooldown_until, not_before)` → tick 상한. 간격 대기 뒤 `_gate`를 다시 부른다(기존과 같음).
  - `acquire`는 DB에 접근하지 않는다.
  - `on_response(429)`: 메모리 쿨다운을 건 뒤 `on_cooldown(until)`을 부른다. 콜백 예외는 삼키고 `RateLimited`를 낸다.
- `Engine(store, market_factory, settings, *, session_factory, budget, lock: WorkerLock, clock=time.time, executor=None, notifier=None, reporter=None)`
- `Engine.tick() -> dict` 상태 값:
  - `OFF`
  - `BUSY`: 잠금 실패
  - `LOCK_REFUSED`: `reason` 포함
  - `ERROR_HOLD`: `recovery_hold`가 있거나 정합성 실패
  - `RECOVERY_RETRY`: 복구 점검 중 `sqlite3.OperationalError`
  - 그 밖에는 기존 상태(`OK`, `KILLED`, `AUTH_ERROR`, `ERROR`, `ERROR_HOLD`)
- runtime 키 상수(engine): `RT_COOLDOWN="api_cooldown_until"`, `RT_PHASE="api_phase"`, `RT_WORKER="worker"`, `RT_HOLD="recovery_hold"`
- 복구 점검 `_recover(now) -> str | None`. `lock.recovered`가 False일 때만, HTTP 없이 실행한다.
  1. `read()`로 `recovery_hold`, `api_cooldown_until`, `api_phase`, `consistency_problems`를 읽는다.
  2. `recovery_hold`가 있으면 `"ERROR_HOLD"`를 돌려준다. `recovered`는 False로 남아 다음 tick에 다시 본다. 사람이 키를 지우면 자동으로 이어 간다.
  3. 문제가 있으면 tx로 `recovery_hold={reason, at, pid}`와 URGENT `RECOVERY_FAILED`를 남기고 `"ERROR_HOLD"`
  4. `api_phase`가 남아 있으면 WARN `API_PHASE_UNCLOSED`
  5. `budget.hold_until(max(lock.acquired_at + settings.startup_cooldown_sec, api_cooldown_until or 0))`, `lock.recovered = True`, `None`
  6. `sqlite3.OperationalError`면 `"RECOVERY_RETRY"` (C4)
- `_mkt()`: 시장 어댑터를 만들기 전에 tx로 `api_phase={pid, lock_acquired_at, started_at}`를 기록한다. 실패하면 `_market_failed=True`, 오류를 기록하고 HTTP를 보내지 않는다.
- `_persist_cooldown(until)`: tx로 `api_cooldown_until = max(기존, until)`. 실패하면 `_note_error(level="URGENT", kind="COOLDOWN_PERSIST_FAILED")`
- `_finish()`: 이 순서로 처리하고, 예외가 나도 항상 실행한다.
  - 오류 이벤트
  - API 집계
  - `heartbeat=now` (숫자 그대로)
  - `worker={pid, lock_acquired_at, at}`
  - `api_phase` 삭제
  - 알림 전송
- `_note_error`: `sqlite3.OperationalError`이고 메시지에 `locked` 또는 `busy`가 있으면 level `WARN`, kind `LEDGER_BUSY`로 기록하고 `actions["ledger_busy"]`를 늘린다.
- runner:
  - `_LOCKS: dict[str, WorkerLock]`(경로별 프로세스 전역), `_budget(settings) -> CallBudget(settings)`
  - 결과가 `LOCK_REFUSED`면 `_schema_notice("lock", "URGENT", …)`
  - 모드가 OFF여도 잠금은 놓지 않는다(설계자 결정 5).

- [ ] **1단계: 실패하는 테스트 작성** (`tests/test_auto_buy_us_restart.py`. `Env`는 `tests.test_auto_buy_us_engine`에서 가져온다)

```python
def test_no_http_for_60s_after_lock(env):                # startup_cooldown_sec=60 엔진
    eng = env.new_engine("A", dataclasses.replace(env.settings, startup_cooldown_sec=60))
    env.scan(MON, ["AAA"]); env.market.exchanges["AAA"] = "NAS"
    env.tick(at(MON, 17), eng); env.tick(at(MON, 17, 0, 59), eng)
    assert env.market.calls == []
    env.tick(at(MON, 17, 1), eng)
    assert env.market.calls                               # 잠금 획득 + 60초부터 전송

def test_persisted_cooldown_longer_than_startup_wins(env): ...      # api_cooldown_until = t+120 → t+119 까지 0건
def test_429_persist_failure_keeps_memory_cooldown_and_urgent(env, monkeypatch): ...  # 이후 60초 동안 0건, COOLDOWN_PERSIST_FAILED URGENT
def test_new_process_after_unrecorded_429_waits_from_lock(env): ... # lock.close() + 새 WorkerLock·새 CallBudget → 획득 + 60초 안 0건
def test_api_phase_left_over_warns_and_is_cleared(env): ...
def test_api_phase_write_failure_sends_nothing(env, monkeypatch): ...
def test_recovery_inconsistency_holds_until_key_removed(env): ...   # ERROR_HOLD, recovery_hold, RECOVERY_FAILED URGENT, 호출 0 → 키 삭제 후 정상
def test_recovery_db_busy_retries_without_hold(env): ...            # 다른 연결이 BEGIN IMMEDIATE 를 쥔 동안 → RECOVERY_RETRY, recovery_hold 없음
def test_second_lock_same_process_is_busy(env): ...                 # 기존 test_two_engines_same_tick_no_duplicates 대체
def test_lock_kept_between_ticks_and_in_off_mode(tmp_path, monkeypatch): ...  # runner: SHADOW tick 뒤 OFF tick 이어도 다른 WorkerLock 은 False
def test_send_path_has_no_db_access(monkeypatch): ...              # budget.acquire 중 sqlite3.connect 가 예외를 내도 전송 허용
def test_peak_rechecked_after_spacing_wait(): ...                   # review2 의 08:59:59 테스트를 JournalBudgetState 없이 옮김
```

삭제·교체할 기존 테스트 (작업 11 부록에 기록):

| 기존 테스트 | 처리 |
|---|---|
| `test_auto_buy_us_store.py`: `test_lease_exclusive`, `test_renew_after_takeover_raises`, `test_renew_expired_raises`, `test_release_only_owner` | 삭제. 같은 요구사항은 `test_auto_buy_us_worker.py`의 잠금 테스트가 확인한다 |
| `test_auto_buy_us_engine.py`: `test_two_engines_same_tick_no_duplicates`, `test_lease_lost_stops_writes`, `test_lease_lost_during_exchange_resolution_writes_nothing`, `test_lease_lost_before_finish_skips_finish_writes` | 첫째는 `test_second_lock_same_process_is_busy`로 교체, 나머지는 삭제(살아 있는 작업자는 잠금을 잃지 않는다) |
| `test_auto_buy_us_engine.py`: `test_unexpected_exception_records_tick_error_and_releases_lease` | 이름을 `…_records_tick_error`로 바꾸고 `lease` 단언을 지운다 |
| `test_auto_buy_us_review2.py` P1-1 전부 (`test_p1_lease_*`, `test_p1_fenced_*`, `test_p1_same_owner_*`, `test_p1_fencing_*`, `test_p1_notify_*`) | `test_p1_read_connection_is_query_only`만 남기고 삭제. 알림 2건은 작업 10에서 새 규칙으로 다시 쓴다 |
| `test_auto_buy_us_review2.py` P1-4의 `_journal_budget`·`test_p1_429_cooldown_survives_new_budget_and_process`·`test_p1_spacing_holds_across_workers`·`test_p1_unreadable_persistent_state_holds_sending` | 삭제. `test_auto_buy_us_restart.py`의 쿨다운·작업자 교체 테스트로 교체 |

- [ ] **2단계: 실패 확인.** `.venv/bin/python -m pytest tests/test_auto_buy_us_restart.py -q` → FAIL
- [ ] **3단계: 구현.** 위 인터페이스대로 만든다. `engine.py`에서 `LeaseLost`·`_renew`·`set_fence`·`JournalBudgetState`·`attach_state`·`owner` 참조를 모두 없앤다. `grep -n "LeaseLost\|lease\|fence\|JournalBudgetState\|attach_state" trading/auto_buy_us` 결과가 비어야 한다.
- [ ] **4단계: 통과 확인.** `.venv/bin/python -m pytest tests/ -q -k auto_buy_us` → PASS
- [ ] **5단계: 커밋**

```bash
git commit -am "refactor(auto_buy_us): Lease·fencing·저널 호출 예약 제거, 수명 flock·복구 점검·api_phase·재시작 60초 쿨다운"
```

---

### Task 4 (작업 4): 순수 판단 함수 (7% 상한·재주문 검사·손절 기준 시세)와 executor 확장

**파일:**
- 수정: `trading/auto_buy_us/settings.py` (`CHASE_PCT = Decimal("0.07")`)
- 수정: `trading/auto_buy_us/decision.py`, `trading/auto_buy_us/executor.py`
- 테스트: `tests/test_auto_buy_us_decision.py`, `tests/test_auto_buy_us_executor.py`

**인터페이스:**
- 만드는 것 (decision):
  - `chase_cap(S: Decimal) -> Decimal`: `ceil_cent(S×1.07) − 0.01`
  - `chase_hit(S: Decimal, P: Decimal) -> bool`: `P >= S×(1+CHASE_PCT)`. 반올림 전 값으로 비교한다.
  - `reprice_limit(S, P) -> Decimal`: `min(floor_cent(P×1.01), chase_cap(S))`
  - `end_condition(S, K, P) -> str | None`: `P <= K`이면 `"STOP_REACHED"`, 아니고 `chase_hit`이면 `"CHASE_7PCT"`, 아니면 `None`
  - `@dataclass(frozen=True) class Reprice: ok: bool; qty: int = 0; limit: Decimal | None = None; reason: str | None = None`
  - `@dataclass(frozen=True) class RepriceRoom: cash: Decimal; position_value: Decimal; sector_value: Decimal; heat_risk: Decimal`
    - 이 주문의 예약을 뺀 상태에서 남은 여유다(C11).
    - `cash`: 쓸 수 있는 현금
    - `position_value`: 15%×equity − 이 사이클 체결분 평가액
    - `sector_value`: 35%×equity − 섹터 평가액·예약
    - `heat_risk`: 4%×equity − Entry Heat
    - 원장(작업 5의 `reprice_room`)이 계산하고, 판단 함수는 받기만 한다.
  - `reprice_check(*, S, K, P, target_qty: int, filled_qty: int, filled_risk: Decimal, planned_risk: Decimal, room: RepriceRoom) -> Reprice`
    - 판정 순서는 설계 8.2의 1~6이다: `end_condition` → L → R 밴드 → 위험 재계산 → **종목·섹터·Heat 한도(5-1, C11)** → 현금.
    - 5-1의 수량 상한:
      - `floor(room.position_value / uc)`
      - `floor(room.sector_value / uc)`
      - `floor(room.heat_risk / (L − K))`
      - `uc = Decimal(repr(unit_cost(L)))`
      - 이 상한들로 줄인 수량이 0이면 `RISK_LIMIT`
    - 사유는 `CHASE_7PCT`, `STOP_REACHED`, `RISK_LIMIT`, `INSUFFICIENT_CASH`
    - 현금은 `cents(q×unit_cost(L)) <= cash_avail`를 만족하는 가장 큰 q로 줄인다. `unit_cost`는 float를 돌려주므로 `Decimal(repr(...))`로 바꾼 뒤 센트 반올림한다. `ledger._per_unit`·`_cents`와 같은 방식이다.
    - 재주문 횟수·시각 검사는 여기서 하지 않는다(엔진 몫).
  - `StopVerdict`에 `ref: Optional[Decimal] = None`
    - `stop_check`의 TRIGGER는 `ref=price`
    - `confirm_stop`의 TRIGGER는 `ref=second`
    - 늦은 체결 로트는 `stop=Decimal("Infinity")`로 부른다. 그러면 가격과 관계없이 TRIGGER 또는 CONFIRM이 된다.
- 만드는 것 (executor):
  - `Observation(state: Literal["WORKING","PARTIAL","FILLED"], price, basis, qty: int = 0)`
  - `ShadowExecutor.observe(order, q)`는 BUY만 받는다. 체결이면 `qty = order["qty"] − order.get("filled_qty", 0)`
  - `@dataclass(frozen=True) class CancelResult: status: Literal["CANCELLED","PENDING","UNKNOWN"]; fill_qty: int = 0; fill_price: Decimal | None = None`
  - `ShadowExecutor.cancel(order) -> CancelResult("CANCELLED")`. `submit`은 그대로다.

- [ ] **1단계: 실패하는 테스트 작성**

```python
D = Decimal
def test_chase_cap_values():
    assert chase_cap(D("100")) == D("106.99")
    assert chase_cap(D("100.005")) == D("107.00")
    assert chase_cap(D("10.01")) == D("10.71")

def test_boundaries_exact():
    assert not chase_hit(D("100"), D("106.99")) and chase_hit(D("100"), D("107")) and chase_hit(D("100"), D("108"))
    assert not chase_hit(D("100.005"), D("107.00")) and chase_hit(D("100.005"), D("107.01"))
    assert end_condition(D("100"), D("92"), D("92")) == "STOP_REACHED"
    assert reprice_limit(D("100"), D("106.50")) == D("106.99")          # P×1.01 > cap7 → cap7

def test_reprice_limit_below_cap():
    assert reprice_limit(D("100"), D("105.00")) == D("106.05")

BIG = RepriceRoom(D(100000), D(100000), D(100000), D(100000))
def test_reprice_risk_recalc_shrinks_qty():
    v = reprice_check(S=D(100), K=D(92), P=D(105), target_qty=10, filled_qty=0, filled_risk=D(0),
                      planned_risk=D(90), room=BIG)
    assert v == Reprice(True, 6, D("106.05"), None)                        # floor(90/14.05)=6

def test_reprice_partial_fill_risk():
    v = reprice_check(S=D(100), K=D(92), P=D(105), target_qty=10, filled_qty=4, filled_risk=D(36),
                      planned_risk=D(90), room=BIG)
    assert (v.ok, v.qty) == (True, 3)                                       # floor(54/14.05)=3, min(6,3)

def test_reprice_position_sector_heat_limits_shrink_qty():
    uc = D(repr(unit_cost(D("106.05"))))
    # 각각 한 한도만 좁힌다: position_value = 2×uc → qty 2, sector_value = 1×uc → qty 1, heat_risk = D("28.10") → floor(28.10/14.05)=2
    # 셋 중 하나라도 0 이면 Reprice(False, reason="RISK_LIMIT")

def test_reprice_reasons():  # P=107 → CHASE_7PCT, P=92 → STOP_REACHED, K=80 → RISK_LIMIT(R 24.6%), filled_risk>=planned → RISK_LIMIT,
    ...                      # room.cash < cents(unit_cost(106.05)) → INSUFFICIENT_CASH, room.cash = cents(3×unit_cost(106.05)) → qty 3

def test_stop_verdict_ref():
    assert stop_check(D(92), D("91.5"), D("92.5"), S).ref == D("91.5")
    assert confirm_stop(D(60), D("60.5"), D(92), S).ref == D("60.5")
    assert stop_check(D("Infinity"), D(120), D(119), S).action == "TRIGGER"   # 늦은 로트: 가격 무관

def test_shadow_cancel_and_partial_qty(): ...   # cancel → CANCELLED, observe 체결 qty = qty − filled_qty
```

- [ ] **2단계: 실패 확인.** `.venv/bin/python -m pytest tests/test_auto_buy_us_decision.py tests/test_auto_buy_us_executor.py -q` → FAIL
- [ ] **3단계: 구현.** `exit_limit`과 `sell_fill`은 아직 지우지 않는다(작업 8에서 엔진과 함께 지운다).
- [ ] **4단계: 통과 확인.** 같은 명령 PASS, `-k auto_buy_us` 전체 PASS
- [ ] **5단계: 커밋**

```bash
git commit -am "feat(auto_buy_us): 7% 추격 상한·재주문 검사(위험·현금 재계산)·손절 기준 시세·executor 취소 결과"
```

---

### Task 5 (작업 5): 원장 매수 상태 머신 (예약 확장·부분체결·취소와 재주문)

**파일:**
- 수정: `trading/auto_buy_us/ledger.py`
- 테스트: `tests/test_auto_buy_us_ledger.py` (기존 `test_buy_fill_atomic`, `test_double_fill_rejected`, `test_cash_math`, `test_buy_fill_negative_cash_rejected`는 새 시그니처로 고친다)

**인터페이스:**
- `OPEN_BUY_STATES = ("PLANNED", "WORKING", "CANCEL_REQUESTED", "UNKNOWN")`. 기존 `_LIVE_STATES`도 이 4개를 쓴다. 종료 상태가 아니면 `ended_at`을 남기지 않는다.
- `filled_qty(db, order_id) -> int`: 그 주문의 `MAX(cum_qty)`, 없으면 0
- `cycle_fills(db, decision_id) -> tuple[int, Decimal]`: 사이클 BUY 체결 수량 합, `Σ qty×(price − K)`
- `replace_count(db, decision_id) -> int`: `kind='REPLACE'` 주문 수
- `open_buy_reservations(db, strategy, *, exclude_order_id=None) -> tuple[Decimal, Decimal]`
  - 열린 BUY 주문마다 잔량 = `qty − filled_qty`
  - 현금 예약은 `Σ cents(잔량×unit_cost(limit))`, 위험 예약은 `Σ 잔량×(limit − K)`
- `cash_available(db, strategy, *, exclude_order_id=None) -> Decimal`: 슬리브 현금 − 다른 열린 BUY의 현금 예약
- `reprice_room(db, order_id) -> RepriceRoom` (작업 4의 dataclass, C11)
  - `sleeve_inputs`와 같은 입력으로 이 주문을 뺀 `sleeve_state`를 만든다.
  - `cash = cash_available(…, exclude_order_id=order_id)`
  - `position_value = 15%×equity − 이 사이클 살아 있는 로트의 qty×(last 또는 entry)`
  - `sector_value = 35%×equity − sector_values[섹터]`
  - `heat_risk = 4%×equity − entry_heat_usd`
  - 한도 값은 `settings.RISK["MAX_POSITION_PCT"]`, `SECTOR_CAP_PCT`, `RISK["MAX_TOTAL_HEAT_PCT"]`를 쓴다.
- `buy_cash_short(db, order_id) -> bool`: `cash_available(…, exclude_order_id=order_id)`를 쓰도록 바꾼다(예약 범위 확장).
- `sleeve_inputs`
  - `open_buys`를 위 4개 상태의 주문 행으로 만든다: `reserved_cash`, `planned_risk` = 잔량 기준.
  - 섹터 조회는 `o.state='FILLED'` 대신 "BUY 체결이 있는 주문"으로 찾는다. 부분체결 뒤 취소된 주문도 포함하기 위해서다.
- `record_buy_fill(db, order_id, qty: int, price: Decimal, q_id: int | None, now: float, *, basis: str) -> int`
  - 주문은 `WORKING`/`CANCEL_REQUESTED`/`UNKNOWN`이어야 하고 `0 < qty <= 잔량`이다.
  - `abu_fills`에 `cum_qty = 이전 + qty`, `position_id`를 넣는다.
  - 현금 `−cents(qty×unit_cost(price))`. 음수가 되면 `StaleState`
  - 로트는 이렇게 정한다:
    - 같은 사이클(`decision_id`)의 살아 있는 로트(`state != 'CLOSED'`)가 있으면 수량을 더한다. `entry_price`는 가중평균을 소수 8자리로 둔다.
    - 없으면 새 `OPEN` 로트를 만든다. `initial_stop=K`, `last_valid_price=price`, `opened_at=now`
  - 누적이 주문 수량에 닿으면 그 주문을 현재 상태에서 `FILLED`로 바꾼다.
  - 돌려주는 값은 position_id다.
- `request_cancel(db, order_id, reason: str, now) -> None`: `WORKING → CANCEL_REQUESTED`, `end_reason=reason`
- `mark_unknown(db, order_id, now, detail: str) -> None`: `CANCEL_REQUESTED → UNKNOWN`, WARN `ORDER_UNKNOWN`
- `@dataclass(frozen=True) class Replacement: qty: int; limit: Decimal; quote_id: int; quote_as_of: float | None; broker_ref: str`
- `confirm_cancel_and_replace(db, order_id, now, *, replacement: Replacement | None = None, end_reason: str | None = None) -> int | None`
  - `CANCEL_REQUESTED`/`UNKNOWN` → `CANCELLED`. `end_reason`을 주면 덮어쓴다.
  - `replacement`이 있으면 같은 호출 안에서 REPLACE 주문을 만든다: `WORKING`, `kind='REPLACE'`, 같은 decision·`session_day`·`expires_at`, `created_at=now`, `created_quote_id`/`as_of`. 만들어진 id를 돌려준다.
  - `replacement`은 다음 조건을 모두 만족할 때만 허용한다. 아니면 `ValueError`:
    - 원래 상태가 `CANCEL_REQUESTED`
    - `end_reason`이 `REPRICE`
    - `replace_count < settings.max_replaces_per_session`. 상한은 인자 `max_replaces`로 받는다.

- [ ] **1단계: 실패하는 테스트 작성**

```python
def test_reservations_include_cancel_requested_and_unknown(store): ...    # 각 상태에서 cash_available 이 같은 만큼 줄어듦
def test_reprice_room_excludes_own_reservation(store): ...  # 이 주문 예약은 빠지고, 같은 섹터 다른 주문 예약·체결 로트 평가액은 반영
def test_partial_fills_accumulate_into_one_lot(store):
    # qty 10 주문: 4@101 → 로트 qty 4, entry 101; 6@101.5 → 주문 FILLED, 로트 qty 10, entry_price == "101.30000000"
    # 현금 감소 == cents(4×uc(101)) + cents(6×uc(101.5)); 두 체결 모두 position_id == 로트 id
def test_fill_over_remaining_rejected(store): ...
def test_cancel_confirm_with_replacement_is_atomic(store):
    # request_cancel(REPRICE) → confirm_cancel_and_replace(replacement=…) → 원 주문 CANCELLED, REPLACE WORKING(qty·limit)
    # 같은 tx 안에서 REPLACE INSERT 를 IntegrityError 로 실패시키면(SAVEPOINT) 원 주문은 CANCEL_REQUESTED 그대로
def test_unknown_never_replaces(store): ...            # UNKNOWN + replacement → ValueError
def test_replacement_limit_of_three(store): ...         # 네 번째 replacement → ValueError
def test_open_order_blocks_second_buy_while_cancel_requested(store): ...
```

- [ ] **2단계: 실패 확인.** `.venv/bin/python -m pytest tests/test_auto_buy_us_ledger.py -q` → FAIL
- [ ] **3단계: 구현.** 엔진의 기존 `record_buy_fill` 호출(`_apply_quote`)은 `record_buy_fill(db, o["id"], obs.qty, obs.price, q_id, now, basis=obs.basis)`로 고친다. 매수 상태 머신 자체는 작업 7에서 만든다.
- [ ] **4단계: 통과 확인.** 같은 명령 PASS, `-k auto_buy_us` 전체 PASS
- [ ] **5단계: 커밋**

```bash
git commit -am "feat(auto_buy_us): 원장 — 열린 BUY 예약 확장, 부분체결 로트 누적, 취소 확인+REPLACE 원자 처리"
```

---

### Task 6 (작업 6): 원장 가상 청산 `stop_exit`와 늦은 체결 로트

**파일:**
- 수정: `trading/auto_buy_us/ledger.py`
- 테스트: `tests/test_auto_buy_us_stop.py`(신규, 원장 부분)

**인터페이스:**
- `lot_cost(db, position) -> Decimal`
  - 로트에 연결된 체결이 있으면 `Σ cents(qty×unit_cost(price))`
  - 없으면(abu0001 로트) `cents(qty×unit_cost(entry_price))`
- `stop_exit(db, position_id, ref_price: Decimal, q_id: int | None, now, *, reason: Literal["STOP","STOP_LATE_FILL"]) -> int`
  - 포지션은 `OPEN`이어야 한다.
  - 한 호출에서 다음을 모두 쓴다:
    - SELL 주문 INSERT: `kind='STOP_EXIT'`, `state='FILLED'`, `limit_price=ref_price`, `ended_at=now`, `end_reason=reason`
    - 체결: `price=ref_price`, `position_id` 포함
    - 현금 `+cents(qty×unit_proceeds(ref_price))`
    - 실현손익 `+= 위 대금 − lot_cost`
    - 포지션 `CLOSED`: `exit_price=ref_price`, `exit_reason=reason`, `closed_at=now`
  - 체결가는 가공하지 않는다. 10bp는 `unit_proceeds`에서 한 번만 적용된다(D10).
  - 돌려주는 값은 SELL 주문 id다.
- `is_late_lot(db, position_id) -> bool`: 같은 사이클에 이미 `CLOSED`된 다른 로트가 있으면 True

- [ ] **1단계: 실패하는 테스트 작성**

```python
def test_stop_exit_raw_price_and_single_slippage(store):
    pos = open_lot(store, qty=10, price=D("101.00"))
    with store.tx() as db:
        ledger.stop_exit(db, pos, D("91.50"), q_id=None, now=T, reason="STOP")
    fill, p, cash = ...
    assert fill["price"] == "91.50" and p["exit_price"] == "91.50" and p["state"] == "CLOSED" and p["exit_reason"] == "STOP"
    proceeds = ledger._cents(10 * ledger._per_unit(unit_proceeds, D("91.50")))
    assert cash_delta == proceeds
    assert proceeds != ledger._cents(10 * ledger._per_unit(unit_proceeds, D("91.50") * D("0.999")))
    assert pnl_delta == proceeds - ledger._cents(10 * ledger._per_unit(unit_cost, D("101.00")))

def test_stop_exit_order_is_filled_and_immutable(store): ...
def test_late_fill_after_close_creates_new_lot(store):
    # 로트 4주 청산 → CANCEL_REQUESTED 주문에 record_buy_fill(3, 101) → 새 OPEN 로트, is_late_lot True
    # Σ abu_fills(BUY).qty == Σ 로트 qty (4 + 3), 닫힌 로트 행은 그대로
def test_legacy_lot_cost_falls_back_to_entry_price(store): ...
```

- [ ] **2단계: 실패 확인.** `.venv/bin/python -m pytest tests/test_auto_buy_us_stop.py -q` → FAIL
- [ ] **3단계: 구현**
- [ ] **4단계: 통과 확인.** 같은 명령 PASS, `-k auto_buy_us` 전체 PASS
- [ ] **5단계: 커밋**

```bash
git commit -am "feat(auto_buy_us): 즉시 가상 청산 STOP_EXIT(10bp 1회)와 늦은 체결 로트"
```

---

### Task 7 (작업 7): 엔진 매수 상태 머신 (시작 30분·관리 60분·재주문·종료·미확정)

**파일:**
- 수정: `trading/auto_buy_us/engine.py`
  - `_apply_quote`의 BUY 부분 → `_buy_step`
  - 새 `_settle_cancel`, `_settle_without_quote`
  - `_watch` 수정
- 수정: `trading/auto_buy_us/settings.py` (`buy_manage_min: int = 60`)
- 수정: `tests/auto_buy_us_fakes.py` (`ScriptedExecutor`)
- 테스트: `tests/test_auto_buy_us_buy_cycle.py`(신규), `tests/test_auto_buy_us_engine.py`(아래 표의 테스트 수정)

**인터페이스:**
- 쓰는 것:
  - 작업 4의 `chase_hit`, `end_condition`, `reprice_check`, `Reprice`, `CancelResult`, `Observation.qty`
  - 작업 5의 `record_buy_fill`, `request_cancel`, `mark_unknown`, `confirm_cancel_and_replace`, `Replacement`, `reprice_room`, `cash_available`, `cycle_fills`, `replace_count`, `filled_qty`
- `ScriptedExecutor(ShadowExecutor)`
  - `observe_script: dict[int, list[Observation]]`, `cancel_script: dict[int, list[CancelResult]]`
  - 주문 id별 대본을 차례로 쓰고, 마지막 항목은 반복한다. 대본이 없으면 부모 동작을 따른다.
  - `never_fill=True`면 observe가 늘 `WORKING`이다.
- 시각:
  - `start_deadline = open_ts + open_check_wait_min×60`
  - `manage_end = open_ts + buy_manage_min×60`
  - `t_eff = max(self.clock(), q.received_at)` (C6)
- 종목 트랜잭션 안의 순서 (주문·포지션마다 `_guard` SAVEPOINT):
  1. 그날 열린 BUY 각각에 `_buy_step(db, o, q, q_id, now, clk, held)`
  2. **매수 처리 뒤에 포지션을 다시 읽는다** (같은 tick 체결분도 손절 판정 대상, 작업 8)
  3. 포지션
- `_buy_step` 판정표. 주문 행에 다음을 붙여서 넘긴다:
  - `S = decision_price`, `K = stop_price`, `planned_risk`, 목표 = `abu_decisions.qty`
  - `filled_qty`. ShadowExecutor가 잔량 체결에 쓴다.

| 상태 | 순서대로 확인 | 결과 |
|---|---|---|
| PLANNED | `t_eff ≥ start_deadline` | `NOT_STARTED(NO_VALID_QUOTE_30M)` |
| | `held` | `BLOCKED(ERROR_HOLD)` |
| | `chase_hit(S,P)` | `start_buy(… OpenVerdict(False,"CHASE_7PCT"))` → `SKIPPED_OPEN(CHASE_7PCT)` |
| | `open_check` 실패 | `SKIPPED_OPEN(사유)` |
| | `buy_cash_short` | `BLOCKED(INSUFFICIENT_CASH)` |
| | 통과 | `submit` → `WORKING` |
| WORKING | `observe` 체결 | `record_buy_fill`. 주문이 `FILLED`가 되면 끝 |
| | `end_condition(S,K,P)` | 그 사유로 `request_cancel` |
| | `t_eff ≥ manage_end` | `request_cancel(WINDOW_END)` |
| | `now − created_at ≥ replace_after_sec`, `replace_count < 3`, `not held` | `reprice_check`. 통과하면 `request_cancel(REPRICE)`, 실패하면 `request_cancel(v.reason)` |
| | 그 밖 (3회 소진 포함) | 유지 (10:30까지) |
| CANCEL_REQUESTED·UNKNOWN | (요청 직후 포함) | `_settle_cancel(db, o, q, …)` |

- `_settle_cancel(db, o, q | None, q_id, now, clk, held)`:
  1. `r = executor.cancel(o)`
  2. `r.fill_qty`가 있으면 `record_buy_fill`. 주문이 `FILLED`가 되면 끝
  3. `PENDING`이면 상태를 유지한다.
  4. `UNKNOWN`이면, `CANCEL_REQUESTED`일 때 `mark_unknown`
  5. `CANCELLED`:
     - 원래 상태가 `UNKNOWN`이거나 `end_reason != "REPRICE"` → `confirm_cancel_and_replace(…)`
     - `t_eff ≥ manage_end` → `end_reason="WINDOW_END"`로 확인
     - `q is None` 또는 `held` → 유지 (다음 시세를 기다림)
     - 그 밖에는 `reprice_check`를 다시 한다. `room=reprice_room(db, o.id)`은 이 시점 원장 값이다(현금·종목·섹터·Heat, C11).
       - 통과하면 `submit`한 뒤 `replacement`으로 확인
       - 실패하면 `end_reason=v.reason`으로 확인
- `_settle_without_quote(now, clk)`: 매 tick, `_expire_due` 직후에 실행한다. HTTP 없이 처리한다.
  - 그날 `WORKING`이고 `now ≥ manage_end` → `request_cancel(WINDOW_END)` + `_settle_cancel(q=None)`
  - `CANCEL_REQUESTED`/`UNKNOWN` → `_settle_cancel(q=None)`
  - `now ≥` 그 세션 `manage_end`인데 아직 열린 `CANCEL_REQUESTED`/`UNKNOWN`이 있으면 `_note_error(level="URGENT", kind="ORDER_UNRESOLVED")` (1시간 중복 억제)
- `_expire_due`: `CANCEL_REQUESTED`/`UNKNOWN`은 만료하지 않는다(기존 쿼리 그대로 `PLANNED`/`WORKING`만).
- `_watch`:
  - 매수 종목은 매 tick 조회한다. 그날 `PLANNED`(`now < start_deadline`), 그날 `WORKING`/`CANCEL_REQUESTED`/`UNKNOWN`(`now < manage_end`)
  - 포지션만 있는 종목은 지금처럼 `quote_interval_sec` 간격이다.

- [ ] **1단계: 실패하는 테스트 작성** (`tests/test_auto_buy_us_buy_cycle.py`. S=100, K=92, L0=101.00인 기존 `Env` 시드)

```python
def test_first_order_at_scanner_plus_1pct(env): ...        # 9:31 P=103 → ENTRY WORKING limit "101.00"
def test_chase_at_start_skips_permanently(env): ...        # 9:31 P=107 → SKIPPED_OPEN(CHASE_7PCT), 9:40 P=100 이어도 주문 0
def test_reprice_every_5min_max_3_then_hold_until_1030(env):
    # ScriptedExecutor(never_fill), P=103 고정: 9:31 ENTRY, 9:36·9:41·9:46(±tick) REPLACE 1~3 (limit "104.03"),
    # 9:52 추가 없음, 10:29:30 마지막 주문 WORKING, 10:30 → CANCELLED(WINDOW_END). 사이클 BUY 주문 정확히 4건
def test_reprice_creates_replace_only_after_cancel_confirmed(env): ...   # cancel_script PENDING → CANCEL_REQUESTED 유지, 새 주문 0, 예약 유지
def test_chase_after_reprice_ends_cycle_permanently(env):
    # ScriptedExecutor(never_fill) (그렇지 않으면 P ≤ 새 지정가라 체결된다)
    # 9:31 P=103 ENTRY → 9:36 P=104 REPLACE(105.04) → 9:41 P=106 REPLACE(106.99) → 9:43 P=107 → CANCELLED(CHASE_7PCT)
    # 9:50 P=101 → 새 주문 0
def test_cancel_confirmed_without_quote_waits(env): ...    # 확인 tick 에 시세 무효 → CANCEL_REQUESTED 유지 → 다음 유효 시세에서 REPLACE
def test_unknown_keeps_reservation_no_replace_and_urgent(env): ...  # UNKNOWN → 다른 계획의 cash_available 감소, 10:30 뒤 ORDER_UNRESOLVED URGENT
def test_unknown_resolved_as_fill_is_recorded(env): ...
def test_partial_fill_reorders_only_remaining_with_risk_recalc(env): ...   # PARTIAL 4주 → REPLACE qty = min(목표−4, 위험 상한)
def test_late_response_after_manage_end_never_replaces(env):
    # 10:29:50 tick, FakeMarket 이 received_at 을 10:30:01 로 돌려줌 → REPLACE 0, CANCELLED(WINDOW_END)
def test_confirm_recheck_uses_current_cash(env): ...       # 같은 전략 다른 종목 체결로 현금이 줄면 REPLACE qty 축소 / 0 이면 INSUFFICIENT_CASH
def test_restart_with_cancel_requested_resumes_confirmation(env): ...  # 새 WorkerLock·새 Engine → 첫 tick 에 확인부터
def test_manage_window_on_early_close_and_dst_days(env, …): ...       # 개장 시각 기준 +30/+60분 (조기폐장·DST 전환일)
```

기존 엔진 테스트 수정 (재주문·즉시 청산 때문에 결과가 바뀐다):

| 테스트 | 바뀌는 단언 |
|---|---|
| `test_full_day_fill_and_stop` | BBB(P=105)는 9:36 이후 REPLACE `106.05`로 체결된다. AAA 손절은 작업 8에서 고친다 |
| `test_expired_vs_unobserved`, `test_early_close_day_expires_at_1300`, `test_restart_gap_marks_unobserved` | 미체결 WORKING을 유지하려면 `ScriptedExecutor(never_fill)`을 쓰고, 10:30에 `WINDOW_END`로 끝나는지 확인한다. 장 마감 만료는 "재시작 지연으로 10:30을 놓친 경우"로 바꿔 확인한다 |
| `test_stale_working_buy_not_filled_next_session` | 그대로 둔다 (이전 세션 WORKING은 만료) |

- [ ] **2단계: 실패 확인.** `.venv/bin/python -m pytest tests/test_auto_buy_us_buy_cycle.py -q` → FAIL
- [ ] **3단계: 구현.** 위 판정표대로 만든다. 새 BUY 주문은 `start_buy`와 `confirm_cancel_and_replace(replacement=…)` 두 곳에서만 생긴다(7.3).
- [ ] **4단계: 통과 확인.** `.venv/bin/python -m pytest tests/ -q -k auto_buy_us` → PASS
- [ ] **5단계: 커밋**

```bash
git commit -am "feat(auto_buy_us): 매수 상태 머신 — 개장 30분 시작, 60분까지 5분 간격 재주문 최대 3회, 7%·손절가·위험 종료, 미확정 보류"
```

---

### Task 8 (작업 8): 엔진 가상 손절 단순화와 가상 매도 제거 (부분체결 중 손절 포함)

**파일:**
- 수정: `trading/auto_buy_us/engine.py`
  - 포지션 처리: `OPEN`은 손절, `NEEDS_REVIEW`는 가격만
  - `_confirm`
  - 제거: `_trigger`, 매도 주문 루프, `EXITING` 처리, `before_cutoff` 사용, `STALE_SELL_ORDER`, `_close_session`의 이월 루프
- 수정: `trading/auto_buy_us/ledger.py`
  - 제거: `_new_sell`, `trigger_stop`, `defer_stop`, `record_sell_fill`, `reprice_sell`, `carry_over`
  - `needs_review`: `("OPEN",)`만 받고 SELL 취소 루프를 없앤다.
- 수정: `trading/auto_buy_us/decision.py` (`exit_limit`, `MIN_EXIT_PRICE` 제거)
- 수정: `trading/auto_buy_us/fill_model.py` (`sell_fill` 제거), `executor.py` (매도 분기 제거)
- 수정: `trading/auto_buy_us/settings.py` (`slip_bps`, `max_carry_over_sessions` 제거. `session_cutoff_min`은 S01 `market_clock`이 읽으므로 남긴다)
- 테스트: `tests/test_auto_buy_us_stop.py`(엔진 부분 추가), 기존 테스트 정리(아래 표)

**인터페이스:**
- 쓰는 것: `stop_exit`, `is_late_lot`, `StopVerdict.ref`, `needs_review`
- 포지션 판정 (종목 트랜잭션, 매수 처리 뒤 다시 읽은 목록):
  - `NEEDS_REVIEW`: `set_last_price`만
  - `OPEN`:
    - 늦은 로트(`is_late_lot`)이면서 이번 tick에 열렸으면(`opened_at == now`) 건너뛴다. 다음 시세에서 청산한다.
    - 그 밖에는 `stop = Decimal("Infinity") if is_late_lot else K`로 `stop_check(stop, P, prev)`
      - `CONFIRM`이고 `held`가 아니면 확인 목록에 넣는다.
      - `TRIGGER`이고 `held`가 아니면 `stop_exit(ref=v.ref, reason="STOP_LATE_FILL" if late else "STOP")`
      - `set_last_price`는 CONFIRM이 아닐 때만 한다(기존과 같음).
- `_confirm`: 두 번째 시세 `q2`가 유효하면 `confirm_stop`
  - `REVIEW` → `needs_review`
  - `TRIGGER` → `stop_exit(ref=v.ref …)`. `ref`는 `q2.price`다.
  - 재조회 실패·무효는 기존 `_review_unconfirmed`를 그대로 쓴다.
- 부분체결 중 손절(D11): 같은 tick에서 다음 순서로 이어진다. 작업 7의 `_buy_step`과 위 포지션 판정을 조합한 결과다.
  1. `_buy_step`이 `P ≤ K`로 `request_cancel(STOP_REACHED)`
  2. 포지션 판정이 체결분을 `STOP_EXIT`
  3. 취소가 `PENDING`/`UNKNOWN`이면 예약을 유지하고, 그 뒤 체결은 작업 6의 늦은 로트가 된다.

- [ ] **1단계: 실패하는 테스트 작성** (`tests/test_auto_buy_us_stop.py`에 추가)

```python
def test_stop_exit_at_first_quote_below_stop(env): ...           # 11:00 P=91 → CLOSED exit_price "91.00", SELL kind STOP_EXIT 1건
def test_gap_down_uses_quote_price(env): ...                      # P=80 → exit "80.00"
def test_gap_down_fill_and_stop_same_tick(env): ...               # WORKING(101) 에 P=91: 체결 101 → 같은 tick STOP_EXIT 91.00
def test_jump_confirm_success_uses_second_quote(env): ...         # prev 100, Q1 60(급변) → Q2 60.5 → exit "60.50"
def test_jump_confirm_second_above_stop_no_exit(env): ...
def test_jump_inconsistent_needs_review(env): ...
def test_partial_fill_stop_cancels_remaining_and_blocks_buys(env):
    # PARTIAL 4주 후 P=91: 주문 CANCELLED(STOP_REACHED), 로트 청산, 이후 tick 새 BUY 0
def test_late_fill_after_stop_is_exited_next_quote(env):
    # cancel_script: PENDING → CancelResult("CANCELLED", 3, 101) → 새 로트 OPEN → 다음 유효 시세(가격 무관 P=99)에서 STOP_LATE_FILL
    # Σ BUY 체결 == Σ 로트 qty, 첫 로트 행 불변
def test_unknown_then_fill_after_stop_creates_late_lot(env): ...
def test_no_sell_orders_except_stop_exit(env): ...                # 하루 시나리오 뒤 SELL kind 는 STOP_EXIT 뿐, WORKING SELL 0
```

삭제·교체할 기존 테스트:

| 기존 테스트 | 처리 |
|---|---|
| `test_auto_buy_us_engine.py`: `test_cutoff_trigger_carries_to_next_session`, `test_sell_reprice_after_replace_interval` | 삭제 (기능 제거). 대체: `test_stop_exit_at_first_quote_below_stop` |
| `test_auto_buy_us_engine.py`: `test_full_day_fill_and_stop`, `test_gap_down_does_not_assume_stop_price`, `test_quote_jump_is_confirmed_in_same_tick`, `test_quote_jump_unconfirmed_needs_review`, `test_needs_review_positions_are_priced_but_never_acted_on` | 단언을 `STOP_EXIT` 즉시 청산으로 고친다 (`EXITING`·매도 지정가 `90.54` → `CLOSED`·`91.00`) |
| `test_auto_buy_us_ledger.py`: `test_sell_fill_closes_and_realizes`, `test_stop_trigger_and_fill_events_sequence`, `test_carry_over_limit_review`, `test_trigger_stop_kind_rules`, `test_needs_review_cancels_working_sell` | 삭제. 대체: 작업 6의 원장 테스트, `test_needs_review_open_only` |
| `test_auto_buy_us_decision.py`: `test_exit_limit` / `test_auto_buy_us_executor.py`: `test_sell_needs_newer_as_of` | 삭제 |
| `test_auto_buy_us_review2.py` P1-2 전부 (`_working_original_sell`, `test_p1_carry_over_*`, `test_p1_close_*`, `test_p1_prior_day_sell_*`, `test_p1_multi_day_downtime_*`, `test_p1_early_close_friday_*`) | 삭제 (가상 매도 이월 제거). "마감 실패 뒤 신규 계획" 요구사항은 작업 10의 계획 보류 테스트가 확인한다 |
| `test_auto_buy_us_review2.py` P2 급변 3건 | 남기고, `trigger_stop` 단언을 `STOP_EXIT`로 고친다 |

- [ ] **2단계: 실패 확인.** `.venv/bin/python -m pytest tests/test_auto_buy_us_stop.py -q` → FAIL
- [ ] **3단계: 구현.** 다음 명령의 결과가 비어야 한다: `grep -rn "trigger_stop\|defer_stop\|reprice_sell\|record_sell_fill\|carry_over(\|exit_limit\|sell_fill\|EXITING\|before_cutoff\|slip_bps" trading/auto_buy_us --include=*.py`. 단 schema·ddl의 과거 값 CHECK, 그리고 `ddl_v2` 거부 조건에 나오는 `EXITING`은 예외다.
- [ ] **4단계: 통과 확인.** `.venv/bin/python -m pytest tests/ -q -k auto_buy_us` → PASS
- [ ] **5단계: 커밋**

```bash
git commit -am "refactor(auto_buy_us): 가상 손절을 즉시 STOP_EXIT 로 단순화, 가상 매도 재가격·이월·컷오프 제거, 부분체결 중 손절"
```

---

### Task 9 (작업 9): 보고서 (사이클 단위 지표·지연 생성·사이클 요약·가정 문구)

**파일:**
- 수정: `trading/auto_buy_us/report.py`
- 테스트: `tests/test_auto_buy_us_report.py`

**인터페이스:**
- `STOP_ASSUMPTION = "가상 손절은 손절가 이하 첫 유효 시세(급변 시 재확인 시세)로 즉시 청산된다고 가정한다. 실제 S01은 지정가 매도·재가격·미체결·이월이 있어 체결 가격과 시점이 다를 수 있다."` (설계 9.1 문구 그대로)
- `LATE_MARK = "지연 생성: 현금·평가는 생성 시점 원장 기준"`
- `trades(db, strategy) -> list[dict]`: 매수 사이클(`decision_id`)마다 한 건이다.
  - 로트는 연결된 BUY 체결의 주문 decision으로 묶는다. abu0001 로트는 포지션 하나가 거래 하나다.
  - 키: `qty`, `cost`(Σ lot_cost), `proceeds`(청산 로트의 Σ cents(qty×unit_proceeds(exit_price))), `entry`(가중평균), `exit`(가중평균 또는 None), `stop`, `closed: bool`(모든 로트 CLOSED), `last_price`, `last_valid_at`, `opened_day`
- `metrics`:
  - `entries`, `closed`, `pf_closed`, `avg_r_*`를 `trades` 기준으로 계산한다(C8).
  - `fill_rate = 체결 사이클 / (시작 사이클 − 미관측 사이클)`
    - 시작 사이클: ENTRY가 `WORKING`을 거친 사이클. 즉 ENTRY 상태가 `PLANNED`·`NOT_STARTED`·`SKIPPED_OPEN`·`BLOCKED`가 아님.
    - 미관측: 마지막 주문이 `EXPIRED_UNOBSERVED`
- `milestones`: `entries_40`·`closed_40`을 `trades` 기준으로 센다.
- `close_day(db, session_day, now, *, late: bool = False)`: `late`면 `status='INCOMPLETE'`
- `daily_report(db, session_day, *, late: bool = False) -> str`
  - `late`면 첫 줄이 `LATE_MARK`다.
  - 매수 사이클 요약 한 줄: `매수 사이클: 시작 N, 재주문 N, 종료 사유 {사유: 건수, …}, 7% 종료 N, 미확정 주문 N, 늦은 체결 로트 N`. 그날 `session_day` 기준이다.
  - 마지막 줄 근처에 `STOP_ASSUMPTION`
  - 전략별 성과 줄에 MDD 계산에서 뺀 거래일 수(`INCOMPLETE` 일수)와 데이터 누락(미평가 포지션) 건수를 표시한다(C13).
  - 판정은 그대로다: `NOT_RECOMMENDED`, B01 `NEED_MORE_DATA`, `live_approval=False`
- `session_reporter(db, session_day, now, *, late: bool = False) -> None`

- [ ] **1단계: 실패하는 테스트 작성**

```python
def test_report_contains_stop_assumption_and_cycle_summary(store): ...
def test_late_report_marked_and_incomplete(store): ...      # late=True → 첫 줄 LATE_MARK, abu_daily_perf.status INCOMPLETE, MDD 계산 제외
def test_late_lot_does_not_inflate_entries_or_closed(store): ...   # 한 사이클 로트 2개 → entries 1, closed 1, PnL = 두 로트 합
def test_fill_rate_per_cycle_counts_replaces_once(store): ...      # ENTRY CANCELLED + REPLACE FILLED → 체결 사이클 1/1
def test_cycle_summary_counts_end_reasons(store): ...
def test_report_shows_mdd_excluded_days_and_missing_data(store): ...   # INCOMPLETE 2일·미평가 1건 → 두 숫자 표시, 판정 NOT_RECOMMENDED, live_approval False
```

기존 `test_fill_rate_excludes_unobserved`, `test_entries_40_*` 테스트는 사이클 기준 기대값으로 고친다.

- [ ] **2단계: 실패 확인.** `.venv/bin/python -m pytest tests/test_auto_buy_us_report.py -q` → FAIL
- [ ] **3단계: 구현.** 엔진의 `reporter` 호출 시그니처 `(db, day, now)`는 계속 동작해야 한다. `late`의 기본값이 False이기 때문이다.
- [ ] **4단계: 통과 확인.** 같은 명령 PASS, `-k auto_buy_us` 전체 PASS
- [ ] **5단계: 커밋**

```bash
git commit -am "feat(auto_buy_us): 보고서 — 사이클 단위 지표, 지연 생성 표시, 매수 사이클 요약, 가상 손절 가정 문구"
```

---

### Task 10 (작업 10): 엔진 마감 뒤 처리 (보고 재생성·계획 보류·알림 단순화)

**파일:**
- 수정: `trading/auto_buy_us/engine.py`
  - 제거: `_close_session`, `RT_CLOSED`, `RT_CLOSE_FAILED`, `CLOSE_HOLD` 분기, `RT_NOTIFY_INFLIGHT`
  - 추가: `_catch_up_reports`, `_plan_hold_reason`
  - 수정: `_notify`
- 테스트: `tests/test_auto_buy_us_engine.py`, `tests/test_auto_buy_us_review2.py`(알림 2건 다시 작성)

**인터페이스:**
- `RT_LAST_REPORT = "last_report_day"`
- `_catch_up_reports(now) -> None`: 매 tick, 슬리브가 있을 때만 실행한다.
  - 마지막 마감 세션 L, `last = last_report_day`
  - 대상: `last`가 없으면 `[L]`, 있으면 `last` 다음 세션부터 L까지
  - 날짜 D마다 tx 하나: `reporter(db, D, now, late=now >= next_session(D).open_ts)`, `last_report_day=D`
  - 실패하면 `_note_error("report", …)`를 남기고 그 뒤 날짜는 다음 tick으로 미룬다. 다른 처리는 계속한다.
- `_plan_hold_reason(pday) -> str | None`: 하나라도 걸리면 그 코드를 돌려준다. `_after_close`가 `_plan` 직전에 부른다.
  - 열린 BUY(4개 상태 중 무엇이든) 가운데 `session_day < pday`인 것 → `"OPEN_PRIOR_BUY"`
  - `recovery_hold` → `"RECOVERY_HOLD"`
  - 연속 오류 ≥ `max_consecutive_errors` → `"ERROR_HOLD"`
  - 걸리면 `_note_error("plan_hold", {"session_day": pday, "reason": 코드}, …, level="URGENT", kind="PLAN_HELD")`를 남기고 계획하지 않는다.
- `_notify()`
  - 미발송 이벤트(`WARN`·`URGENT`·`DAILY_REPORT`)를 최대 20건 보낸다.
  - 보내는 데 성공하면 짧은 tx로 `notified=1`
  - inflight 기록은 없다. 최소 한 번 전송이며, 크래시하면 중복될 수 있다(설계자 결정 8).
- `_work_inner` 순서:
  1. `_expire_due`
  2. `_settle_without_quote`
  3. `_catch_up_reports`
  4. 정규장이면 `_regular`, 마감 뒤·휴장이면 `_after_close`

- [ ] **1단계: 실패하는 테스트 작성**

```python
def test_reports_regenerated_for_missed_days_without_duplicates(env): ...   # 화~목 다운 → 금 tick 에서 화·수·목 보고 3건, 재실행 시 추가 0, 화·수는 late
def test_report_failure_does_not_block_and_retries(env, monkeypatch): ...
def test_first_run_reports_only_last_session(env): ...
def test_plan_held_while_prior_buy_unresolved(env): ...     # 화요일 UNKNOWN 남김 → 화 마감 뒤 수요일 계획 0, PLAN_HELD URGENT; 해소 뒤 계획 생성
def test_plan_held_on_recovery_hold_and_error_hold(env): ...
def test_expire_failure_then_retry_plans_once(env, monkeypatch): ...   # 만료 tx 실패 주입 → 계획 없음 → 다음 tick 만료 성공 → 계획 1회
def test_notify_marks_after_send_and_retries_on_failure(env): ...      # 기존 notify 2건 대체 (inflight 없음)
```

기존 수정·삭제 대상:
- `test_close_failure_holds_tick_*` 계열 → 삭제(작업 8에서 이미 삭제)
- `test_auto_buy_us_report.py::test_engine_notify_sends_daily_report_once` → 새 `_catch_up_reports` 경로로 고친다.

- [ ] **2단계: 실패 확인.** `.venv/bin/python -m pytest tests/test_auto_buy_us_engine.py -q -k "report or plan_held or notify or expire_failure"` → FAIL
- [ ] **3단계: 구현.** `grep -n "closed_day\|close_failed\|notify_inflight\|CLOSE_HOLD" trading/auto_buy_us/*.py` 결과는 `ddl_v2.py`(삭제·거부 대상 키 이름)에만 나와야 한다.
- [ ] **4단계: 통과 확인.** `.venv/bin/python -m pytest tests/ -q -k auto_buy_us` → PASS
- [ ] **5단계: 커밋**

```bash
git commit -am "refactor(auto_buy_us): 마감 트랜잭션 제거 — 보고 누락 재생성, 이전 BUY 미해소·보류 시 계획 전체 보류, 알림 inflight 제거"
```

---

### Task 11 (작업 11): 운영 문서, 테스트 교체 목록, 전체 회귀

**파일:**
- 수정: `docs/auto_buy_us_shadow.md`
  - 상태 머신·tick 순서·잠금·복구·`recovery_hold` 해제 절차·abu0002 배포 절차·가상 손절 가정·제거된 기능 목록
  - "Lease fencing"·"CLOSE_HOLD"·"STALE_SELL_ORDER"·"api_budget"·"notify_inflight" 설명 제거
- 수정: `tests/test_auto_buy_us_docs.py`
  - `test_doc_codex_157ffad_fixes` → `test_doc_simplified_structure`
  - 기존 `BLOCKED(…)`·NEEDS_REVIEW·S01 호환 단언은 유지한다. 단 `carry_over_count` 문장 단언은 지운다.
- 수정: `docs/superpowers/specs/2026-11-30-auto-buy-simplification-design.md` 끝에 "부록 A. 테스트 교체 목록"(작업 3·7·8·10 표의 실제 결과)을 붙인다.

- [ ] **1단계: 문서 테스트를 먼저 고친다** (실패해야 한다)

```python
def test_doc_simplified_structure():
    text = DOC.read_text(encoding="utf-8")
    for needle in ("CANCEL_REQUESTED", "UNKNOWN", "CHASE_7PCT", "WINDOW_END", "STOP_EXIT", "STOP_LATE_FILL",
                   "106.99", "10:30", "flock", "recovery_hold", "api_cooldown_until", "api_phase", "60초",
                   "abu0002", "OPEN_SELL_ORDERS", "INCOMPATIBLE_POSITION_EXITING", "OPEN_BUY_WORKING",
                   "CLOSE_INCOMPLETE", "지연 생성", "최소 한 번 전송", "S01 우선권 미보장"):
        assert needle in text, needle
    for gone in ("Lease fencing", "fencing token", "CLOSE_HOLD", "STALE_SELL_ORDER", "api_budget", "notify_inflight"):
        assert gone not in text, gone
    assert STOP_ASSUMPTION in text
```

- [ ] **2단계: 실패 확인.** `.venv/bin/python -m pytest tests/test_auto_buy_us_docs.py -q` → FAIL
- [ ] **3단계: 문서 작성.** `recovery_hold` 해제 절차를 넣는다: 앱 중지 → 원인 확인 → `sqlite3 <저널> "DELETE FROM abu_runtime WHERE key='recovery_hold'"` → 앱 시작. 부록 A도 작성한다.
- [ ] **4단계: 전체 회귀**

```bash
.venv/bin/python --version                                   # Python 3.11.18
.venv/bin/python -c "import pandas; print(pandas.__version__)"  # 1.5.3
.venv/bin/python -m pytest tests/ -q -k auto_buy_us          # 자동매수 전체 PASS
.venv/bin/python -m pytest tests/ -q -k "auto_stop or s01"   # S01 전체 PASS (기존 895건 수준, 실패 0)
.venv/bin/python -m pytest -q                                # 프로젝트 전체 PASS
git diff --stat origin/main -- trading/auto_stop scanner web trading/kiwoom_* | tail -1   # S01·Scanner·키움 공통 변경 0
```

기대: 모두 실패 0. S01·Scanner·키움 공통 모듈 diff가 없어야 한다.

- [ ] **5단계: 커밋과 Push** (사용자 승인 범위 안에서만). 그다음 Draft PR #16 본문을 갱신한다. 본문 끝에는 다음 두 줄을 붙인다:
  `🤖 Generated with [Claude Code](https://claude.com/claude-code)`
  `https://claude.ai/code/session_01Ex2wCiUWn1bTXfVzPnuL1S`

```bash
git commit -am "docs(auto_buy_us): 단순화 구조 운영 문서·테스트 교체 목록"
git push -u origin ccr-c4e498f2-e6cfic
```

---

## 자체 점검 결과

**설계 대비 누락 점검:**
- 1~6장(목표·정책·흐름) → 작업 7·8·10
- 7장(상태 머신·사이클·종료·미확정) → 작업 5·7
- 8장(가격·수량·부분체결) → 작업 4·5·7
- 9장(가상 손절·부분체결 중 손절) → 작업 6·8
- 10.1~10.3(잠금·복구·SQLite·호출 제한) → 작업 2·3
- 10.4(인증 재시도 시각): 현재 코드가 이미 실패 확인 시각 + 60초(`_auth_failed`의 `now`)다. 작업 3에서 `_renew` 제거 뒤에도 유지되는지 기존 `test_p2_auth_failure_bounded_retry_and_recovery`로 확인한다.
- 10.5·10.6(보고·계획 보류) → 작업 9·10
- 11장 → 작업 1
- 13·14장 → 코드 변경 없음 (`_watch` 조정은 작업 7)
- 15장 Codex 표 → 작업 3(전송·간격·429·Lease), 10(마감 실패·보고 누락), 1(직접 호출), 기존 테스트(인증)
- 16장 테스트 범위 → 각 작업 테스트
- 부록 목록 → 작업 11

**이름 일관성:** `record_buy_fill(db, order_id, qty, price, q_id, now, *, basis)`, `confirm_cancel_and_replace(…, replacement=, end_reason=)`, `Replacement`, `CancelResult`, `Reprice`, `WorkerLock.try_acquire/close`, `budget.hold_until/on_cooldown`, `RT_COOLDOWN/RT_PHASE/RT_WORKER/RT_HOLD/RT_LAST_REPORT`. 작업마다 같은 이름을 쓴다.

**비율:** 설계 문서는 약 700줄, 이 계획은 그보다 짧다. 코드 블록은 테스트 이름과 핵심 단언, 정확한 값에만 썼다.
