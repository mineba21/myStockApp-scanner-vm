"""자동매수 SHADOW 저널 저장소: 연결·트랜잭션·runtime·시스템 이벤트·API 호출 집계.

스키마는 저널 전용 Migration 이 만든다. 여기서는 DDL 을 실행하지 않고, 파일이 없으면 생성하지 않고 실패한다.

작업자는 하나다(수명 flock, `worker.WorkerLock`). 그래서 `tx()` 는 짧은 일반 `BEGIN IMMEDIATE` 트랜잭션이고,
`busy_timeout` 2초를 넘기면 `sqlite3.OperationalError` 가 호출자에게 올라간다(엔진이 `LEDGER_BUSY` 로 집계).
`read()` 는 query_only 연결이라 쓰기를 거부한다.
"""
from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

LEVELS = ("INFO", "WARN", "URGENT")
API_OUTCOMES = ("sent", "ok", "err", "http_429", "timeout", "budget_skip")   # sent=실제 전송, budget_skip=미전송


class Store:
    def __init__(self, path: str, clock=time.time):
        self.path = str(path)
        self.clock = clock
        self._uri = Path(self.path).resolve().as_uri() + "?mode=rw"

    def connect(self) -> sqlite3.Connection:
        if not Path(self.path).is_file():
            raise FileNotFoundError(self.path)
        try:
            db = sqlite3.connect(self._uri, uri=True, timeout=2, isolation_level=None)
        except sqlite3.OperationalError as e:
            raise FileNotFoundError(self.path) from e
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA busy_timeout=2000")
        return db

    @contextmanager
    def tx(self):
        """짧은 쓰기 트랜잭션 (BEGIN IMMEDIATE). 예외가 나면 전부 되돌린다."""
        db = self.connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
            except BaseException:
                db.execute("ROLLBACK")
                raise
            db.execute("COMMIT")
        finally:
            db.close()

    @contextmanager
    def read(self):
        db = self.connect()
        db.execute("PRAGMA query_only=ON")       # 읽기 경로에서 실수로 쓰지 못하게
        try:
            db.execute("BEGIN")
            try:
                yield db
            except BaseException:
                db.execute("ROLLBACK")
                raise
            db.execute("COMMIT")
        finally:
            db.close()

    # ── runtime ──────────────────────────────────────────────────
    @staticmethod
    def get_runtime(db, key: str) -> Any:
        r = db.execute("SELECT value FROM abu_runtime WHERE key=?", (key,)).fetchone()
        return json.loads(r["value"]) if r and r["value"] is not None else None

    @staticmethod
    def set_runtime(db, key: str, value: Any) -> None:
        db.execute("INSERT INTO abu_runtime(key,value) VALUES(?,?) "
                   "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                   (key, json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)))

    # ── 시스템 이벤트 ────────────────────────────────────────────
    @staticmethod
    def event(db, level: str, kind: str, now: float, **details) -> None:
        if level not in LEVELS:
            raise ValueError(f"level 은 {LEVELS} 중 하나여야 합니다: {level!r}")
        db.execute("INSERT INTO abu_system_events(at,level,kind,details_json,notified) VALUES(?,?,?,?,0)",
                   (now, level, kind,
                    json.dumps(details, ensure_ascii=False, sort_keys=True, default=str)))

    # ── API 호출 집계 ────────────────────────────────────────────
    @staticmethod
    def count_api(db, now: float, api_id: str, outcome: str, n: int = 1) -> None:
        if outcome not in API_OUTCOMES:
            raise ValueError(f"outcome 은 {API_OUTCOMES} 중 하나여야 합니다: {outcome!r}")
        minute = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%M")
        db.execute("INSERT INTO abu_api_calls(minute,api_id,outcome,n) VALUES(?,?,?,?) "
                   "ON CONFLICT(minute,api_id,outcome) DO UPDATE SET n = n + excluded.n",
                   (minute, api_id, outcome, n))
