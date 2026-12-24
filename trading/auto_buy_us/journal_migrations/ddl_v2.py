"""자동매수 RT1 저널 스키마 v2 DDL (abu0002). v1(ddl_v1.py)은 수정하지 않는다.

abu_orders 를 SQLite 표준 절차(새 표 생성 → 행 복사 → 기존 표 삭제 → 이름 변경)로 다시 만든다.
- state CHECK 에 CANCEL_REQUESTED, UNKNOWN 추가, kind CHECK 에 STOP_EXIT 추가 (나머지 열·순서는 v1 과 같다).
- 열린 주문 UNIQUE 인덱스와 종료 상태 불변 트리거는 4개 열린 상태 기준으로 다시 만든다.
- abu_fills.position_id (NULL 허용), abu_positions 종료 기록 불변 트리거를 추가한다.
재작성은 foreign_keys=OFF 연결(env.py)에서만 성공한다. 실행 전후 검증은 리비전이 맡는다.
"""

OPEN_STATES = "('PLANNED','WORKING','CANCEL_REQUESTED','UNKNOWN')"

DDL_V2 = (
    "CREATE TABLE abu_orders_new (id INTEGER PRIMARY KEY AUTOINCREMENT, strategy TEXT NOT NULL, "
    "side TEXT NOT NULL CHECK(side IN ('BUY','SELL')), "
    "kind TEXT NOT NULL CHECK(kind IN ('ENTRY','ORIGINAL','REPLACE','CARRY_OVER','STOP_EXIT')), "
    "decision_id INTEGER REFERENCES abu_decisions(id), position_id INTEGER REFERENCES abu_positions(id), "
    "ticker TEXT NOT NULL, exchange TEXT, qty INTEGER NOT NULL, limit_price TEXT NOT NULL, "
    "state TEXT NOT NULL CHECK(state IN ('PLANNED','WORKING','FILLED','EXPIRED','EXPIRED_UNOBSERVED',"
    "'NOT_STARTED','SKIPPED_OPEN','BLOCKED','CANCELLED','CANCEL_REQUESTED','UNKNOWN')), "
    "executor TEXT NOT NULL CHECK(executor IN ('SHADOW','LIVE')), fill_model TEXT, open_check_basis TEXT, "
    "created_at REAL NOT NULL, created_quote_id INTEGER, created_quote_as_of REAL, session_day TEXT, "
    "expires_at REAL, broker_ref TEXT, ended_at REAL, end_reason TEXT)",
    "INSERT INTO abu_orders_new SELECT * FROM abu_orders",
    "DROP TABLE abu_orders",
    "ALTER TABLE abu_orders_new RENAME TO abu_orders",
    f"CREATE UNIQUE INDEX abu_order_open ON abu_orders(strategy, ticker, side) WHERE state IN {OPEN_STATES}",
    "CREATE TRIGGER abu_orders_terminal_no_update BEFORE UPDATE ON abu_orders "
    f"WHEN OLD.state NOT IN {OPEN_STATES} BEGIN SELECT RAISE(ABORT, 'abu immutable'); END",
    "CREATE TRIGGER abu_orders_terminal_no_delete BEFORE DELETE ON abu_orders "
    f"WHEN OLD.state NOT IN {OPEN_STATES} BEGIN SELECT RAISE(ABORT, 'abu immutable'); END",
    "ALTER TABLE abu_fills ADD COLUMN position_id INTEGER REFERENCES abu_positions(id)",
    "CREATE TRIGGER abu_positions_closed_no_update BEFORE UPDATE ON abu_positions "
    "WHEN OLD.state='CLOSED' BEGIN SELECT RAISE(ABORT, 'abu immutable'); END",
    "CREATE TRIGGER abu_positions_closed_no_delete BEFORE DELETE ON abu_positions "
    "WHEN OLD.state='CLOSED' BEGIN SELECT RAISE(ABORT, 'abu immutable'); END",
)

# (사유 코드, 건수를 세는 SELECT). 하나라도 0 보다 크면 Migration 을 거부한다.
GUARDS = (
    ("OPEN_SELL_ORDERS",
     "SELECT COUNT(*) FROM abu_orders WHERE side='SELL' AND state IN ('PLANNED','WORKING')"),
    ("INCOMPATIBLE_POSITION_EXITING",
     "SELECT COUNT(*) FROM abu_positions WHERE state='EXITING'"),
    ("INCOMPATIBLE_POSITION_SELL_HISTORY",
     "SELECT COUNT(*) FROM abu_positions WHERE state!='CLOSED' "
     "AND (session_replace_count>0 OR carry_over_count>0)"),
    ("OPEN_BUY_WORKING",
     "SELECT COUNT(*) FROM abu_orders WHERE side='BUY' AND state='WORKING'"),
    ("CLOSE_INCOMPLETE",
     "SELECT COUNT(*) FROM abu_runtime WHERE key='close_failed' AND value IS NOT NULL AND TRIM(value)!='null'"),
)

OBSOLETE_RUNTIME_KEYS = ("lease", "lease_seq", "api_budget", "notify_inflight", "closed_day")

# 이관 때 지우는 runtime 키 전부: 폐기 키 + 구 마감 미완료 표지(거부 조건을 통과한 값은 JSON null 뿐이다)
REMOVED_RUNTIME_KEYS = OBSOLETE_RUNTIME_KEYS + ("close_failed",)

# 정의가 바뀌는 객체 (배포 스크립트의 "기존 객체 정의 변경" 검사에서 제외)
REBUILT = ("abu_orders", "abu_order_open", "abu_orders_terminal_no_update", "abu_orders_terminal_no_delete",
           "abu_fills")
