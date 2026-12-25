#!/usr/bin/env python3
"""자동매수 저널 온라인 백업 (전용 폴더). 원본은 읽기만 한다.

  python -m scripts.auto_buy_us_journal_backup --dest /var/backups/mystockapp/auto_buy_us

S01 백업(scripts.auto_stop_journal_backup)과 나눈 이유: 그 함수는 파일 이름 앞부분만으로 오래된 사본을 지우므로 같은 폴더를
쓰면 두 저널의 백업이 서로 지워질 수 있다. 여기서는 새 파일만 배타적으로 만들고 **기존 파일은 지우거나 덮어쓰지 않는다**.
오래된 사본은 사람이 정리한다.
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import time
from pathlib import Path

from trading.auto_buy_us.paths import BACKUP_PREFIX, SIDE_SUFFIXES, backup_dir_problem, s01_path_missing
from trading.auto_buy_us.schema import schema_status, target_problem


def load_app_env() -> str | None:
    """앱과 같은 방법으로 .env 를 읽는다: config.py 의 load_dotenv() 를 그대로 쓴다 (이미 있는 환경변수가 우선).

    실패하면 사유를 돌려준다. 설정값이 섞일 수 있는 예외 문구는 넣지 않는다.
    """
    try:
        import config  # noqa: F401
    except Exception as exc:
        return f"앱 설정(config.py·.env)을 읽지 못했습니다: {type(exc).__name__}"
    return None


class BackupRefused(RuntimeError):
    """백업 폴더나 결과가 안전하지 않다. 원본은 바뀌지 않았다."""


def _stamp() -> str:
    return f"{time.strftime('%Y%m%dT%H%M%S')}-{time.time_ns() % 10**9:09d}"


def _copy(src: Path, target: Path) -> None:
    source = sqlite3.connect(src.as_uri() + "?mode=ro", uri=True, timeout=30)
    try:
        out = sqlite3.connect(target)
        try:
            source.backup(out)
            ok = out.execute("PRAGMA integrity_check").fetchone()[0]
            if ok != "ok":
                raise BackupRefused(f"백업 무결성 검사 실패: {ok}")
        finally:
            out.close()
    finally:
        source.close()


def backup(src: str, dest_dir: str) -> Path:
    problem = target_problem(src) or backup_dir_problem(src, dest_dir)      # 다른 주문 저널은 복사하지 않는다
    if problem:
        raise BackupRefused(problem)
    src_path = Path(src).resolve()
    dest = Path(dest_dir).expanduser().resolve()
    dest.mkdir(parents=True, exist_ok=True)
    target = dest / f"{BACKUP_PREFIX}{src_path.stem}-{_stamp()}.sqlite3"
    # 주문 기록 사본: 처음부터 소유자만 읽기. 같은 이름이 있으면 FileExistsError (덮어쓰지 않는다)
    os.close(os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600))
    try:
        _copy(src_path, target)
        fd = os.open(target, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except BaseException:                 # 이번에 만든 미완성 사본만 지운다
        for p in (str(target), *(str(target) + s for s in SIDE_SUFFIXES)):
            Path(p).unlink(missing_ok=True)
        raise
    return target


def main(argv=None):
    if problem := load_app_env():
        print(f"[중단] {problem}", file=sys.stderr)
        return 2
    p = argparse.ArgumentParser(description="자동매수 저널 온라인 백업 (전용 폴더, 자동 삭제 없음)")
    p.add_argument("--src", default=os.getenv("AUTO_BUY_US_RT_JOURNAL_PATH", "").strip())
    p.add_argument("--dest", required=True, help="자동매수 전용 백업 폴더")
    args = p.parse_args(argv)
    if not args.src:
        print("[중단] AUTO_BUY_US_RT_JOURNAL_PATH 또는 --src 가 필요합니다.", file=sys.stderr)
        return 2
    try:
        if missing := s01_path_missing():
            raise BackupRefused(missing)
        st = schema_status(args.src)
        if st["schema_version"] is None:
            raise BackupRefused(f"자동매수 저널이 아닙니다: {st['schema_error']}")
        print(backup(args.src, args.dest))
    except (BackupRefused, sqlite3.Error, OSError, ValueError) as exc:
        print(f"[중단] 백업 실패 (원본 변경 없음): {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
