"""자동매수 SHADOW 저널 저장소: 연결·트랜잭션·lease·runtime·시스템 이벤트·API 호출 집계.

스키마는 저널 전용 Migration 이 만든다. 여기서는 DDL 을 실행하지 않고, 파일이 없으면 생성하지 않고 실패한다.

Lease fencing: lease 를 얻으면 단조 증가하는 fencing token(`lease_seq`, 해제해도 줄지 않음)을 받는다. 작업자가
`set_fence` 로 (owner, token, clock) 을 걸면 그 뒤 모든 `tx()` 는 BEGIN IMMEDIATE 직후와 COMMIT 직전에 현재 lease 의
owner·token·만료 시각을 확인하고, 하나라도 다르면 ROLLBACK 후 LeaseLost 를 낸다. 쓰기 잠금을 쥔 채 확인하므로
다른 작업자가 그 사이에 인수할 수 없다. `read()` 는 query_only 연결이라 쓰기를 거부한다.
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
_LEASE_KEY = "lease"
_LEASE_SEQ_KEY = "lease_seq"


class LeaseLost(Exception):
    """lease 를 잃음. 이 작업자는 더 이상 상태를 변경하지 않는다."""


class Store:
    def __init__(self, path: str, clock=time.time):
        self.path = str(path)
        self.clock = clock
        self._uri = Path(self.path).resolve().as_uri() + "?mode=rw"
        self._fence = None                 # (owner, token, clock): 걸려 있으면 tx() 마다 lease 를 확인한다

    # ── fencing ──────────────────────────────────────────────────
    def set_fence(self, owner: str, token: int, clock=None) -> None:
        self._fence = (owner, int(token), clock or self.clock)

    def clear_fence(self) -> None:
        self._fence = None

    def _check_fence(self, db) -> None:
        if self._fence is None:
            return
        owner, token, clock = self._fence
        cur = self._lease(db)
        if not cur or cur.get("owner") != owner or cur.get("token") != token or clock() >= cur["until"]:
            raise LeaseLost("lease 소유권(fencing token)이 없어 쓰기를 거부합니다.")

    def connect(self) -> sqlite3.Connection:
        if not Path(self.path).is_file():
            raise FileNotFoundError(self.path)
        try:
            db = sqlite3.connect(self._uri, uri=True, timeout=30, isolation_level=None)
        except sqlite3.OperationalError as e:
            raise FileNotFoundError(self.path) from e
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA busy_timeout=30000")
        return db

    @contextmanager
    def tx(self):
        """쓰기 트랜잭션. fence 가 걸려 있으면 시작 직후·커밋 직전에 lease 를 확인한다 (실패 시 전부 되돌림)."""
        with self._raw_tx(fenced=True) as db:
            yield db

    @contextmanager
    def _raw_tx(self, fenced: bool):
        db = self.connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            try:
                if fenced:
                    self._check_fence(db)
                yield db
                if fenced:
                    self._check_fence(db)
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

    # ── lease ────────────────────────────────────────────────────
    def _lease(self, db):
        return self.get_runtime(db, _LEASE_KEY)

    def acquire_lease(self, owner: str, now: float, lease_sec: int) -> int | None:
        """lease 획득. 성공하면 새 fencing token(1 이상, 단조 증가), 다른 작업자가 유효하게 쥐고 있으면 None."""
        with self._raw_tx(fenced=False) as db:
            cur = self._lease(db)
            if cur and cur["owner"] != owner and now < cur["until"]:
                return None
            token = int(self.get_runtime(db, _LEASE_SEQ_KEY) or 0) + 1
            self.set_runtime(db, _LEASE_SEQ_KEY, token)
            self.set_runtime(db, _LEASE_KEY, {"owner": owner, "until": now + lease_sec, "token": token})
            return token

    def renew_lease(self, owner: str, now: float, lease_sec: int, token: int | None = None) -> None:
        with self._raw_tx(fenced=False) as db:
            cur = self._lease(db)
            if (not cur or cur["owner"] != owner or now >= cur["until"]
                    or (token is not None and cur.get("token") != token)):
                raise LeaseLost("lease 소유권이 없습니다.")
            self.set_runtime(db, _LEASE_KEY, {**cur, "until": now + lease_sec})

    def release_lease(self, owner: str, token: int | None = None) -> None:
        """자기 lease 만 해제한다. token 을 주면 token 까지 같아야 한다 (이전 작업자가 새 lease 를 지우지 못하게)."""
        with self._raw_tx(fenced=False) as db:
            cur = self._lease(db)
            if cur and cur["owner"] == owner and (token is None or cur.get("token") == token):
                db.execute("DELETE FROM abu_runtime WHERE key=?", (_LEASE_KEY,))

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
