#!/usr/bin/env python3
"""자동매수 RT1 저널 스키마 Migration (명시적 배포 작업). 스케줄러·웹 API 는 이 작업을 자동 실행하지 않는다.

  python -m scripts.auto_buy_us_journal_migrate --backup-dir /var/backups/mystockapp/auto_buy_us --check          # 점검만
  python -m scripts.auto_buy_us_journal_migrate --backup-dir /var/backups/mystockapp/auto_buy_us --allow-create  # 새 저널

순서: 대상 확인 → 백업(+무결성) → 기존 데이터 건수·해시 기록 → 저널 전용 Alembic upgrade → 버전·무결성·
기존 데이터 보존·신규 객체 확인. 앱을 멈춘 상태에서 실행한다. 실패해도 백업으로 자동 복원하지 않는다.
보고서에는 테이블 이름·건수·해시·스키마만 남기고 행 내용은 남기지 않는다.

경로는 앱과 같은 방법(config.py 의 load_dotenv)으로 .env 에서 읽는다. 셸에서 .env 를 실행하지 않는다.
백업 폴더는 자동매수 전용이어야 한다 (다른 파일이 있으면 거부). 기존 백업은 지우거나 덮어쓰지 않는다.

종료 코드: 0 성공 · 2 커밋 전 실패(대상 거부·abu0002 비호환 상태·점검·백업 중 오류 포함, 저널 변경 없음) · 3 Migration 실패(롤백) · 4 사후 검증 실패
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

from scripts.auto_buy_us_journal_backup import backup, load_app_env
from trading.auto_buy_us.journal_migrations.ddl_v2 import REBUILT, REMOVED_RUNTIME_KEYS
from trading.auto_buy_us.paths import backup_dir_problem, s01_path_missing
from trading.auto_buy_us.schema import (EXPECTED_SCHEMA_VERSION, PostCommitVerifyFailed, VERSION_TABLE, expected_objects,
                                        preservation_digest, preflight_problems, schema_status, structure_diff,
                                        upgrade_journal)


class Abort(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code = code


def _ro(path):
    return sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=30)


def snapshot(path) -> dict:
    """테이블별 건수·내용 해시와 스키마 정의. 읽기 전용."""
    db = _ro(path)
    try:
        objects = [{"type": t, "name": n, "sql": s} for t, n, s in db.execute(
            "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY type, name")]
        tables = [o["name"] for o in objects if o["type"] == "table" and not o["name"].startswith("sqlite_")]
        data = {}
        for t in tables:
            h, n = hashlib.sha256(), 0
            for row in db.execute(f'SELECT * FROM "{t}" ORDER BY rowid'):
                h.update(json.dumps(row, default=str).encode())
                n += 1
            data[t] = {"rows": n, "sha256": h.hexdigest()}
        version = [r[0] for r in db.execute(f"SELECT version_num FROM {VERSION_TABLE}")] \
            if VERSION_TABLE in tables else None
        fk = [list(r) for r in db.execute("PRAGMA foreign_key_check")]
        return {"objects": objects, "tables": data, "version": version,
                "integrity": db.execute("PRAGMA integrity_check").fetchone()[0],
                "foreign_key_violations": len(fk), "foreign_key_sample": fk[:20]}
    finally:
        db.close()


def runtime_digest(db) -> tuple:
    """abu_runtime 에서 이관 때 지우는 키를 뺀 행의 (건수, SHA-256). 남는 키가 이관 전후 같은지 확인한다."""
    marks = ",".join("?" * len(REMOVED_RUNTIME_KEYS))
    h, n = hashlib.sha256(), 0
    try:
        for row in db.execute(f"SELECT key, value FROM abu_runtime WHERE key NOT IN ({marks}) ORDER BY key",
                              REMOVED_RUNTIME_KEYS):
            h.update(json.dumps(row, default=str).encode())
            n += 1
    except sqlite3.Error:                  # 정의가 다른 표는 Migration 이 중단시킨다 (여기서는 판정하지 않음)
        return -1, "unreadable"
    return n, h.hexdigest()


def _writable_dir(directory) -> bool:
    """directory(없으면 가장 가까운 기존 상위 폴더)에 파일을 만들 수 있는가. 만들지는 않는다."""
    p = Path(directory).expanduser().absolute()
    while not p.exists() and p != p.parent:
        p = p.parent
    return p.is_dir() and os.access(p, os.W_OK | os.X_OK)


def _prepare(rep, journal, backup_dir, allow_create, check):
    """커밋 전 단계: 대상·백업 폴더 점검 → 기존 내용 기록 → 백업. 저널은 바꾸지 않는다. (저널 경로, 이전 상태)를 돌려준다."""
    if not journal:
        raise Abort(2, "AUTO_BUY_US_RT_JOURNAL_PATH 또는 --journal 이 필요합니다.")
    problems = preflight_problems(journal)     # --check 와 실제 실행이 같은 기준 (schema.upgrade_journal 도 같은 함수)
    if problems:
        raise Abort(2, "; ".join(problems))
    journal = str(Path(journal).resolve())
    exists = os.path.isfile(journal)
    rep["journal_exists"] = exists
    if not exists and not allow_create:
        raise Abort(2, f"저널 파일이 없습니다: {journal}. 새 저널을 만들려면 --allow-create (경로를 다시 확인할 것).")
    problem = backup_dir_problem(journal, backup_dir)
    if problem:
        raise Abort(2, problem)
    if not _writable_dir(backup_dir):          # 커밋 뒤에 보고서·백업을 못 쓰는 상황을 미리 막는다 (--check 포함)
        raise Abort(2, f"백업 폴더에 쓸 수 없습니다: {backup_dir}")
    rep["status_before"] = schema_status(journal)
    pre = None
    if exists:
        pre = snapshot(journal)
        rep["before"] = {k: pre[k] for k in ("tables", "version", "integrity", "foreign_key_violations")}
        db = _ro(journal)
        try:
            pre["digest"] = preservation_digest(db)
            pre["runtime"] = runtime_digest(db) if "abu_runtime" in pre["tables"] else None
        finally:
            db.close()
    if exists and not check:
        rep["backup"] = str(backup(journal, backup_dir))
    return journal, pre


def run(journal, backup_dir, *, allow_create=False, check=False, report_dir=None) -> dict:
    rep = {"journal": str(journal), "expected_schema_version": EXPECTED_SCHEMA_VERSION, "started_at": time.time()}
    try:
        journal, pre = _prepare(rep, journal, backup_dir, allow_create, check)
    except (sqlite3.Error, OSError, ValueError, RuntimeError, SystemExit) as exc:   # BackupRefused 포함
        raise Abort(2, f"사전 점검·백업 실패 (저널 변경 없음): {type(exc).__name__}: {exc}") from exc
    if check:
        rep["result"] = "CHECK_ONLY"
        return rep
    try:
        rep["schema_version"] = upgrade_journal(journal, allow_create=allow_create)
    except PostCommitVerifyFailed as exc:
        # 커밋은 끝났다: 롤백되지 않았고 원본도 이미 바뀌었다. 복원은 백업으로만 가능하다 (exit 4).
        rep["result"] = "FAILED_VERIFY"
        rep["error"] = str(exc)
        _write(rep, report_dir or backup_dir)
        raise Abort(4, f"Migration 커밋 후 검증 실패 — 롤백 불가, 백업에서 복원하세요. 백업: {rep.get('backup', '없음')} "
                       f"({exc}) 운영 배포를 진행하지 마세요.")
    except Exception as exc:
        rep["result"] = "MIGRATION_FAILED"
        rep["error"] = str(exc)
        _write(rep, report_dir or backup_dir)
        raise Abort(3, f"Migration 실패 (트랜잭션 롤백, 저널 원본 유지, 백업으로 덮어쓰지 않음): {exc}")
    try:
        problems = _verify(journal, pre, rep)
    except Exception as exc:
        problems = [f"사후 검증 중 예외: {exc}"]
    rep["result"] = "FAILED_VERIFY" if problems else "OK"
    rep["problems"] = problems
    _write(rep, report_dir or backup_dir)
    if problems:
        raise Abort(4, "사후 검증 실패 — 운영 배포를 진행하지 마세요 (복원은 백업에서만, "
                       f"백업: {rep.get('backup', '없음')}): " + "; ".join(problems))
    return rep


def _verify(journal, pre, rep) -> list:
    post = snapshot(journal)
    rep["after"] = {k: post[k] for k in ("tables", "version", "integrity", "foreign_key_violations")}
    problems = []
    if post["foreign_key_violations"]:
        problems.append(f"외래키 위반 {post['foreign_key_violations']}건")
    import stat as _stat
    mode = _stat.S_IMODE(os.stat(journal).st_mode)
    if mode & 0o077:
        problems.append(f"저널 권한 {oct(mode)} (0600 이어야 함)")
    if post["version"] != [EXPECTED_SCHEMA_VERSION]:
        problems.append(f"버전 {post['version']} ≠ {EXPECTED_SCHEMA_VERSION}")
    if post["integrity"] != "ok":
        problems.append(f"무결성 {post['integrity']}")
    after_sql = {o["name"]: o["sql"] for o in post["objects"]}
    if pre:
        db = _ro(journal)
        try:
            after = preservation_digest(db)          # 이관 전에 있던 표만 비교한다 (빈 파일이면 새 표는 비교 대상이 아니다)
            if {t: after.get(t) for t in pre["digest"]} != pre["digest"]:
                problems.append("원장 보존 해시(abu_orders·abu_fills·abu_positions·abu_sleeves·abu_daily_perf·"
                                "abu_order_events)가 이관 전후 다릅니다")
            if "abu_runtime" in pre["tables"] and runtime_digest(db) != pre.get("runtime"):
                problems.append("abu_runtime 의 유지 키(heartbeat 등)가 이관 전후 다릅니다")
            if pre["version"] == ["abu0001"] and "abu_fills" in pre["tables"] and db.execute(
                    "SELECT COUNT(*) FROM abu_fills WHERE position_id IS NOT NULL").fetchone()[0]:
                problems.append("기존 체결 행의 abu_fills.position_id 가 NULL 이 아닙니다")
        finally:
            db.close()
        skip = {"abu_orders", "abu_fills", "abu_runtime", VERSION_TABLE}   # 재작성·열 추가·키 정리·버전 갱신
        for t, v in pre["tables"].items():
            if t not in skip and post["tables"].get(t) != v:
                problems.append(f"기존 테이블 {t} 데이터 변경 {v} → {post['tables'].get(t)}")
        before_sql = {o["name"]: o["sql"] for o in pre["objects"]}
        for name, sql in before_sql.items():
            if name not in REBUILT and after_sql.get(name) != sql:
                problems.append(f"기존 객체 정의 변경: {name}")
        rep["added_objects"] = sorted(set(after_sql) - set(before_sql))
    else:
        rep["added_objects"] = sorted(after_sql)
    missing = sorted(set(expected_objects(EXPECTED_SCHEMA_VERSION)) - set(after_sql))
    if missing:
        problems.append(f"신규 객체 없음: {missing}")
    db = _ro(journal)
    try:
        diff = structure_diff(db, version=EXPECTED_SCHEMA_VERSION)
        if diff:
            problems.append(f"구조 차이: {diff}")
    finally:
        db.close()
    st = schema_status(journal)
    if not st["schema_ready"]:
        problems.append(f"런타임 스키마 검증 실패: {st['schema_error']}")
    rep["status_after"] = st
    return problems


def _write(rep, directory):
    if not directory:
        return
    out = Path(directory) / f"auto_buy_us_migrate-{time.strftime('%Y%m%dT%H%M%S')}-{time.time_ns() % 10**9:09d}.json"
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        os.close(os.open(out, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))      # 기존 파일은 덮어쓰지 않는다
        out.write_text(json.dumps(rep, ensure_ascii=False, indent=2, default=str))
    except OSError as exc:       # 보고서는 부가물이다: Migration 결과(종료 코드)를 가리지 않는다
        print(f"[경고] 보고서를 쓰지 못했습니다: {exc}", file=sys.stderr)
        return
    rep["report_file"] = str(out)


def main(argv=None):
    if problem := load_app_env():
        print(f"[중단] {problem}", file=sys.stderr)
        return 2
    p = argparse.ArgumentParser(description="자동매수 RT1 저널 스키마 Migration (명시적 배포 작업)")
    p.add_argument("--journal", default=os.getenv("AUTO_BUY_US_RT_JOURNAL_PATH", "").strip())
    p.add_argument("--backup-dir", required=True, help="자동매수 전용 백업 폴더 (저널 폴더·S01 백업 폴더와 다른 곳)")
    p.add_argument("--allow-create", action="store_true", help="저널 파일이 없을 때 새로 만든다")
    p.add_argument("--check", action="store_true", help="사전 점검만 (백업·변경 없음)")
    args = p.parse_args(argv)
    try:
        if missing := s01_path_missing():
            raise Abort(2, missing)
        rep = run(args.journal, args.backup_dir, allow_create=args.allow_create, check=args.check)
    except Abort as exc:
        print(f"[중단] {exc}", file=sys.stderr)
        return exc.code
    summary = {k: rep.get(k) for k in ("result", "journal", "schema_version", "backup", "report_file",
                                       "added_objects")}
    summary["tables_before"] = {t: v["rows"] for t, v in (rep.get("before") or {}).get("tables", {}).items()}
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
