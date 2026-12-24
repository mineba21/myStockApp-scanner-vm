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

from trading.auto_buy_us.paths import BACKUP_PREFIX, SIDE_SUFFIXES, backup_dir_problem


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
    src_path = Path(src).resolve()
    problem = backup_dir_problem(str(src_path), dest_dir)
    if problem:
        raise BackupRefused(problem)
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
    p = argparse.ArgumentParser(description="자동매수 저널 온라인 백업 (전용 폴더, 자동 삭제 없음)")
    p.add_argument("--src", default=os.getenv("AUTO_BUY_US_RT_JOURNAL_PATH", ""))
    p.add_argument("--dest", required=True, help="자동매수 전용 백업 폴더")
    args = p.parse_args(argv)
    if not args.src:
        print("[중단] AUTO_BUY_US_RT_JOURNAL_PATH 또는 --src 가 필요합니다.", file=sys.stderr)
        return 2
    try:
        print(backup(args.src, args.dest))
    except (BackupRefused, sqlite3.Error, OSError, ValueError) as exc:
        print(f"[중단] 백업 실패 (원본 변경 없음): {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
