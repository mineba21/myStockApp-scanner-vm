"""자동매수 RT1 저널 스키마: 런타임 검증(읽기 전용)과 명시적 Migration 진입점.

- 런타임(스케줄러·웹 API·store)은 DDL 을 실행하지 않는다. ``schema_status`` 는 ``mode=ro`` 로 열어 버전과 구조만
  확인하며 파일이 없으면 만들지 않는다.
- 생성은 전용 Alembic(``trading/auto_buy_us/journal_migrations``)과 ``scripts.auto_buy_us_journal_migrate`` 로만 한다.
  버전 표는 ``abu_alembic_version`` 으로 운영 DB·S01 저널과 분리된다.
"""
from __future__ import annotations

import os
import hashlib
import json
import re
import sqlite3
from functools import lru_cache
from pathlib import Path

from trading.auto_buy_us.paths import SIDE_SUFFIXES, journal_conflict, journal_path_problem, new_journal_problem

EXPECTED_SCHEMA_VERSION = "abu0002"
VERSION_TABLE = "abu_alembic_version"
MIGRATIONS_DIR = Path(__file__).with_name("journal_migrations")
OWNED_PREFIX = "abu_"
FILE_MODE = 0o600
_OWNED_SQL = "SELECT type, name, sql FROM sqlite_master WHERE name GLOB 'abu_*' AND sql IS NOT NULL"


def _norm(sql: str) -> str:
    return re.sub(r"\s+", " ", sql or "").strip()


PRESERVED_TABLES = ("abu_orders", "abu_fills", "abu_positions", "abu_sleeves", "abu_daily_perf", "abu_order_events")


@lru_cache(maxsize=None)
def expected_objects(version: str = "abu0001") -> dict:
    """버전별 기대 구조 {이름: (종류, 정규화 SQL)}. 메모리 DB 에 DDL_V1, ``abu0002`` 면 DDL_V2 까지 차례로 적용해 얻는다.

    ``ALTER TABLE … RENAME`` 뒤 SQLite 가 표 이름을 따옴표로 감싸 저장하므로 손으로 쓴 SQL 과 비교하지 않는다.
    기본값은 v1 이다 (abu0001 리비전 호환). 저널 파일에는 아무것도 쓰지 않는다.
    """
    from trading.auto_buy_us.journal_migrations.ddl_v1 import DDL_V1
    from trading.auto_buy_us.journal_migrations.ddl_v2 import DDL_V2
    if version not in ("abu0001", "abu0002"):
        raise ValueError(f"알 수 없는 스키마 버전: {version}")
    db = sqlite3.connect(":memory:")
    try:
        for stmt in DDL_V1 + (DDL_V2 if version == "abu0002" else ()):
            db.execute(stmt)
        return {name: (kind, _norm(sql)) for kind, name, sql in db.execute(_OWNED_SQL)}
    finally:
        db.close()


def owned_objects(db) -> dict:
    """저널의 abu_ 소유 객체 {이름: (종류, 정규화 SQL)} (버전 표 제외)."""
    return {name: (kind, _norm(sql)) for kind, name, sql in db.execute(_OWNED_SQL) if name != VERSION_TABLE}


def structure_diff(db, version: str = "abu0001") -> list[str]:
    """기대 구조와의 차이 (빈 목록 = 정확히 일치). 기본값은 v1 (abu0001 리비전 호환)."""
    have, want = owned_objects(db), expected_objects(version)
    diff = [f"없음: {n}" for n in sorted(set(want) - set(have))]
    diff += [f"예상 밖 객체: {n}" for n in sorted(set(have) - set(want))]
    diff += [f"정의 다름: {n}" for n in sorted(set(want) & set(have)) if have[n] != want[n]]
    return diff


@lru_cache(maxsize=1)
def _v1_columns() -> dict:
    """보존 대상 표의 v1 열 목록 (메모리 v1 DB 의 PRAGMA table_info 순서)."""
    from trading.auto_buy_us.journal_migrations.ddl_v1 import DDL_V1
    db = sqlite3.connect(":memory:")
    try:
        for stmt in DDL_V1:
            db.execute(stmt)
        return {t: tuple(r[1] for r in db.execute(f"PRAGMA table_info({t})")) for t in PRESERVED_TABLES}
    finally:
        db.close()


def preservation_digest(db) -> dict:
    """보존 대상 표별 (행 수, SHA-256). v1 열만, rowid 순. 표가 없으면 빼고 돌려준다."""
    have = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    out = {}
    for table, cols in _v1_columns().items():
        if table not in have:
            continue
        h, n = hashlib.sha256(), 0
        for row in db.execute(f'SELECT {", ".join(cols)} FROM {table} ORDER BY rowid'):
            h.update(json.dumps(row, default=str).encode())
            n += 1
        out[table] = (n, h.hexdigest())
    return out


def abu_foreign_key_violations(db) -> list:
    return [tuple(r) for r in db.execute("PRAGMA foreign_key_check") if str(r[0]).startswith("abu_")]


def v2_incompatibilities(db) -> list[str]:
    """abu0002 로 올릴 수 없게 만드는 사유 코드 목록. abu_ 표가 없으면 빈 목록."""
    from trading.auto_buy_us.journal_migrations.ddl_v2 import GUARDS
    have = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"abu_orders", "abu_positions", "abu_runtime"} <= have:
        return []
    return [code for code, sql in GUARDS if db.execute(sql).fetchone()[0] > 0]


def _ro_connect(path: str):
    return sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=5)


def schema_status(path: str | None) -> dict:
    """런타임 스키마 상태. 읽기 전용, 파일·테이블을 만들지 않는다. 판단 불가면 준비 안 됨(fail closed)."""
    st = {"journal_exists": False, "schema_ready": False, "schema_version": None,
          "expected_schema_version": EXPECTED_SCHEMA_VERSION, "migration_required": True, "schema_error": None}
    path = str(path or "").strip()
    if not path:
        st["schema_error"] = "AUTO_BUY_US_RT_JOURNAL_PATH가 설정되지 않았습니다."
        return st
    try:
        conflict = journal_conflict(path)          # 다른 주문 저널과 겹치면 읽기로도 열지 않는다 (모니터 포함)
    except (OSError, RuntimeError, ValueError) as exc:
        conflict = f"저널 경로를 해석할 수 없습니다: {exc}"
    if conflict:
        st["schema_error"] = conflict
        return st
    if not os.path.isfile(path):
        st["schema_error"] = "자동매수 저널 파일이 없습니다 (Migration 필요)."
        return st
    st["journal_exists"] = True
    try:
        db = _ro_connect(path)
    except sqlite3.Error as exc:
        st["schema_error"] = f"자동매수 저널을 읽기 전용으로 열지 못했습니다: {exc}"
        return st
    try:
        names = {r[0] for r in db.execute("SELECT name FROM sqlite_master")}
        if VERSION_TABLE in names:
            rows = [r[0] for r in db.execute(f"SELECT version_num FROM {VERSION_TABLE}")]
            st["schema_version"] = rows[0] if len(rows) == 1 else (",".join(rows) or None)
        diff = structure_diff(db, version=EXPECTED_SCHEMA_VERSION)
        if st["schema_version"] == EXPECTED_SCHEMA_VERSION and not diff:
            st["schema_ready"], st["migration_required"] = True, False
        elif st["schema_version"] is None and len(diff) == len(expected_objects(EXPECTED_SCHEMA_VERSION)):
            st["schema_error"] = "자동매수 스키마가 없습니다 (Migration 필요)."
        elif st["schema_version"] != EXPECTED_SCHEMA_VERSION:
            st["schema_error"] = (f"스키마 버전 {st['schema_version']} ≠ 기대 {EXPECTED_SCHEMA_VERSION} "
                                  "(Migration 필요).")
        else:
            st["schema_error"] = "스키마 구조가 기대(v2)와 다릅니다: " + "; ".join(diff)
    except sqlite3.Error as exc:
        st["schema_error"] = f"스키마를 확인하지 못했습니다: {exc}"
        st["schema_ready"], st["migration_required"] = False, True
    finally:
        db.close()
    return st


def target_problem(path: str) -> str | None:
    """Migration 대상 거부 사유 (None = 진행 가능).

    거부: 심볼릭 링크 · S01 주문 저널 경로 · 본체·보조·잠금 파일이 다른 주문 저널의 파일과 겹침(paths.journal_conflict) · 하드 링크가 여럿인 파일(공유 DB) · 다른 사용자 소유 · 그룹/기타 권한이
    있는 기존 파일(0600 보다 넓음) · 같은 이름의 -wal/-shm/-journal 이 심볼릭 링크 · abu_ 가 아닌 사용자 객체.
    """
    problem = journal_path_problem(path)       # 가장 먼저: 아래 검사와 upgrade_journal 이 같은 파일을 보게 한다
    if problem:
        return problem
    raw = Path(path)
    if raw.is_symlink():
        return f"대상 경로가 심볼릭 링크입니다 (실제 파일 경로를 지정할 것): {raw}"
    target = raw.resolve()
    s01 = os.getenv("SCANNER_ORDER_JOURNAL_PATH", "").strip()
    if s01 and Path(s01).expanduser().resolve() == target:
        return f"대상 경로가 S01 주문 저널(SCANNER_ORDER_JOURNAL_PATH)과 같습니다: {target}"
    conflict = journal_conflict(str(path))
    if conflict:
        return conflict
    for side in SIDE_SUFFIXES:
        if Path(str(target) + side).is_symlink():
            return f"저널 보조 파일이 심볼릭 링크입니다: {target}{side}"
    if not target.is_file():
        return None
    st = target.stat()
    if st.st_nlink > 1:
        return f"대상 파일의 하드 링크가 {st.st_nlink}개입니다 (공유 DB 거부): {target}"

    try:
        db = _ro_connect(str(target))
        try:
            foreign = sorted(f"{kind} {name}" for kind, name in db.execute(
                "SELECT type, name FROM sqlite_master WHERE name NOT LIKE 'sqlite\\_%' ESCAPE '\\'")
                if not name.startswith(OWNED_PREFIX))
        finally:
            db.close()
    except sqlite3.Error as exc:
        return f"대상 파일을 SQLite 로 읽지 못했습니다: {exc}"
    if foreign:
        return "대상 파일에 abu_ 가 아닌 객체가 있습니다 (별도 저널 파일만 허용): " + ", ".join(foreign)
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        return f"대상 파일 소유자가 현재 사용자와 다릅니다: {target}"
    if st.st_mode & 0o077:
        return (f"대상 파일 권한 {oct(st.st_mode & 0o777)} 이 0600 보다 넓습니다 "
                f"(chmod 600 후 다시 실행): {target}")
    return None


def secure_files(path: str) -> None:
    """저널과 남아 있는 보조 파일을 0600 으로 (현재 사용자 소유의 일반 파일만, 링크는 건드리지 않음)."""
    for candidate in (path,) + tuple(path + side for side in SIDE_SUFFIXES):
        p = Path(candidate)
        if p.is_file() and not p.is_symlink() and (not hasattr(os, "getuid") or p.stat().st_uid == os.getuid()):
            os.chmod(p, FILE_MODE)


def preflight_problems(path: str) -> list[str]:
    """Migration 사전 점검 사유 목록 (빈 목록 = 진행 가능). ``--check`` 와 실제 실행이 같은 함수·같은 기준을 쓴다.

    순서: 대상 거부(target_problem, 경로는 resolve 전 값) → [기존 파일이면] 무결성 → abu_ 외래키 → abu0002 비호환
    (abu0002 가 아닌 저널) 또는 기대 v2 구조 불일치(abu0002 로 표시된 저널, structure_diff).
    대상 거부·무결성 실패는 그 뒤 검사가 의미 없으므로 거기서 멈춘다. 파일이 없으면 대상 거부와 만들 폴더만 본다.
    """
    problem = target_problem(path)
    if problem:
        return [problem]
    resolved = str(Path(path).expanduser().resolve())
    if not os.path.isfile(resolved):
        problem = new_journal_problem(resolved)
        return [problem] if problem else []
    out: list[str] = []
    try:
        db = _ro_connect(resolved)
        try:
            integrity = db.execute("PRAGMA integrity_check").fetchone()[0]
            if integrity != "ok":
                return [f"저널 무결성 검사 실패: {integrity}"]
            fk = abu_foreign_key_violations(db)
            if fk:
                out.append(f"abu_ 테이블 외래키 위반 {len(fk)}건 (예: {fk[:3]}). 수동 조사 전 Migration 하지 않습니다.")
            names = {r[0] for r in db.execute("SELECT name FROM sqlite_master")}
            version = None
            if VERSION_TABLE in names:
                version = [r[0] for r in db.execute(f"SELECT version_num FROM {VERSION_TABLE}")]
            if version != [EXPECTED_SCHEMA_VERSION]:
                reasons = v2_incompatibilities(db)
                if reasons:
                    out.append(f"[{','.join(reasons)}] abu0002 와 호환되지 않는 미종료 상태가 있어 Migration 을 거부합니다 "
                               "(원인을 해소한 뒤 다시 실행).")
            else:
                # 이미 abu0002 로 표시된 저널: Alembic 은 할 일이 없으므로 기대 v2 구조와 다르면 여기서 거부한다
                # (커밋 뒤 검증 실패로 미루지 않는다). 자동 복구·재생성은 하지 않는다.
                diff = structure_diff(db, version=EXPECTED_SCHEMA_VERSION)
                if diff:
                    out.append(f"abu0002 로 표시된 저널의 구조가 기대(v2)와 다릅니다: {'; '.join(diff)}. "
                               "자동 복구하지 않습니다. 수동 조사 전 Migration 하지 않습니다.")
        finally:
            db.close()
    except sqlite3.Error as exc:
        return [f"저널을 검사하지 못했습니다: {exc}"]
    return out


def _preflight_existing(path: str) -> None:
    """직접 호출(upgrade_journal)용: preflight_problems 가 비어 있지 않으면 ValueError (스크립트와 같은 사유 문구)."""
    problems = preflight_problems(path)
    if problems:
        raise ValueError("; ".join(problems))


class PostCommitVerifyFailed(RuntimeError):
    """Migration 은 커밋됐지만 사후 단계(권한 정리·스키마 검증)가 실패했다. 롤백할 수 없어 백업에서 복원해야 한다."""


def upgrade_journal(path: str, *, allow_create: bool = False, revision: str = "head") -> str:
    """저널 전용 Alembic upgrade. 배포 스크립트·테스트에서만 부른다 (런타임 자동 실행 금지).

    ``revision`` 은 테스트에서 abu0001 저널을 만들 때만 쓴다 (기본 head).
    """
    from alembic import command
    from alembic.config import Config

    _preflight_existing(path)                    # 배포 스크립트(--check 포함)와 같은 기준 (심볼릭 링크 판정은 resolve 전)
    path = str(Path(path).resolve())
    if not os.path.isfile(path) and not allow_create:
        raise FileNotFoundError(f"자동매수 저널이 없습니다: {path} (새로 만들려면 --allow-create)")
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    cfg.attributes["journal_path"] = path
    created = False
    if not os.path.isfile(path):
        # 새 저널은 소유자 전용(0600)으로 먼저 만든다 (umask 와 무관, 기존 파일·링크는 따라가지 않음).
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), FILE_MODE)
        os.close(fd)
        created = True
    old_umask = os.umask(0o077)            # SQLite 보조 파일(-journal/-wal/-shm)도 소유자 전용
    try:
        command.upgrade(cfg, revision)
    except BaseException:
        if created and os.path.getsize(path) == 0:
            os.unlink(path)                # 이번에 만든 빈 파일은 남기지 않는다
        raise
    finally:
        os.umask(old_umask)
    try:
        secure_files(path)
        if revision != "head":
            db = _ro_connect(path)
            try:
                return db.execute(f"SELECT version_num FROM {VERSION_TABLE}").fetchone()[0]
            finally:
                db.close()
        st = schema_status(path)
    except Exception as exc:
        raise PostCommitVerifyFailed(f"Migration 은 이미 커밋되어 롤백할 수 없습니다. 백업에서 복원해야 합니다. "
                                     f"커밋 뒤 단계 실패: {exc}") from exc
    if not st["schema_ready"]:
        raise PostCommitVerifyFailed(f"Migration 은 이미 커밋되어 롤백할 수 없습니다. 백업에서 복원해야 합니다. "
                                     f"런타임은 SCHEMA_NOT_READY 로 거부합니다. 스키마 검증 실패: {st['schema_error']}")
    return st["schema_version"]
