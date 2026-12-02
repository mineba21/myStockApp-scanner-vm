"""자동매수 저널 스키마 v2: 매수 상태 머신(CANCEL_REQUESTED·UNKNOWN)·STOP_EXIT·로트 연결.

Revision ID: abu0002
Revises: abu0001
Create Date: 2026-11-30

순서: 거부 조건 검사 → 쓰지 않는 runtime 키 삭제 → 보존 해시 → DDL_V2 → foreign_key_check·integrity_check →
보존 해시 재확인. 어느 단계든 실패하면 예외로 트랜잭션 전체가 되돌려진다 (env.py 가 foreign_keys=OFF 로 연결).
downgrade 는 지원하지 않는다.
"""
from alembic import op

from trading.auto_buy_us.journal_migrations.ddl_v2 import DDL_V2, REMOVED_RUNTIME_KEYS
from trading.auto_buy_us.schema import (abu_foreign_key_violations, preservation_digest, structure_diff,
                                        v2_incompatibilities)

revision = "abu0002"
down_revision = "abu0001"
branch_labels = None
depends_on = None


def upgrade():
    conn = op.get_bind()
    raw = conn.connection.driver_connection if hasattr(conn.connection, "driver_connection") else conn.connection
    reasons = v2_incompatibilities(raw)
    if reasons:
        raise RuntimeError(f"[{','.join(reasons)}] abu0002 와 호환되지 않는 미종료 상태가 있어 Migration 을 중단합니다.")
    for key in REMOVED_RUNTIME_KEYS:
        op.execute(f"DELETE FROM abu_runtime WHERE key='{key}'")
    before = preservation_digest(raw)
    seq = raw.execute("SELECT seq FROM sqlite_sequence WHERE name='abu_orders'").fetchone()
    for stmt in DDL_V2:
        op.execute(stmt)
    if seq is not None:                    # 삭제된 마지막 id 까지 포함한 AUTOINCREMENT 값을 그대로 유지
        raw.execute("UPDATE sqlite_sequence SET seq=? WHERE name='abu_orders'", (seq[0],))
    fk = abu_foreign_key_violations(raw)
    if fk:
        raise RuntimeError(f"abu_ 테이블 외래키 불일치 {len(fk)}건. Migration 을 롤백합니다.")
    integrity = raw.execute("PRAGMA integrity_check").fetchone()[0]
    if integrity != "ok":
        raise RuntimeError(f"저널 무결성 검사 실패: {integrity}")
    diff = structure_diff(raw, version="abu0002")
    if diff:
        raise RuntimeError(f"abu0002 적용 뒤 저널 구조가 기대와 다릅니다 ({'; '.join(diff[:5])}). Migration 을 롤백합니다.")
    after = preservation_digest(raw)
    if after != before:
        changed = sorted(t for t in before if before[t] != after.get(t))
        raise RuntimeError(f"이관 전후 원장 해시가 다릅니다 ({', '.join(changed)}). Migration 을 롤백합니다.")


def downgrade():
    raise RuntimeError("자동매수 저널 downgrade 는 기록 삭제가 되므로 지원하지 않습니다.")
