"""자동매수 파일 경로 보호: 자동매수가 여는 파일이 다른 주문 저널의 파일과 하나라도 같으면 거부한다.

같은 파일인지는 해석한 경로(심볼릭 링크·폴더 링크 포함)와 (장치, inode)(하드 링크 포함) 둘 다로 본다. 파일을 열거나 만들지
않는다: 같은 프로세스에서 SQLite 파일을 열었다 닫으면 S01 연결이 쥔 잠금이 풀릴 수 있으므로 열기 전에 막아야 한다.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

SIDE_SUFFIXES = ("-wal", "-shm", "-journal")
LOCK_SUFFIX = ".lock"
S01_JOURNAL_ENV = "SCANNER_ORDER_JOURNAL_PATH"
PROTECTED_ENVS = {S01_JOURNAL_ENV: "S01 주문 저널", "ALLOCATION_JOURNAL_PATH": "ETF 배분 주문 저널"}

# 자동매수 전용 백업 폴더에 있어도 되는 파일: scripts.auto_buy_us_journal_backup 의 사본과 Migration 보고서
BACKUP_PREFIX = "auto_buy_us-"
_OWN_BACKUP_FILE = re.compile(r"auto_buy_us(-.+\.sqlite3(-wal|-shm|-journal)?|_migrate-.+\.json)")


def _family(path) -> list[str]:
    """본체·보조 파일·잠금 파일 경로. 본체가 링크면 SQLite 는 해석한 이름 옆에 보조 파일을 만들므로 두 이름을 모두 본다.

    `~` 는 여는 쪽에 따라 홈 폴더일 수도, 글자 그대로의 폴더일 수도 있어 두 해석을 모두 본다.
    """
    bases = dict.fromkeys(str(b) for p in (Path(path), Path(path).expanduser()) for b in (p, p.resolve()))
    return [base + s for base in bases for s in ("", *SIDE_SUFFIXES, LOCK_SUFFIX)]


def _identity(path: str) -> set:
    out = {("path", str(Path(path).resolve()))}
    try:
        st = os.stat(path)
        out.add(("inode", st.st_dev, st.st_ino))
    except (FileNotFoundError, NotADirectoryError):
        pass
    return out


def _protected() -> list[tuple[str, str, str]]:
    return [(env, label, value) for env, label in PROTECTED_ENVS.items() if (value := os.getenv(env, "").strip())]


def s01_path_missing() -> str | None:
    """S01 저널 경로를 모르면 겹침을 확인할 수 없다: 배포 명령(Migration·백업)은 진행하지 않는다."""
    if os.getenv(S01_JOURNAL_ENV, "").strip():
        return None
    return f"{S01_JOURNAL_ENV} 가 없어 S01 저널과 겹치는지 확인할 수 없습니다 (앱 폴더의 .env 에 있어야 합니다)."


def journal_path_problem(journal: str) -> str | None:
    """저널 경로의 공통 허용 기준. 앱·모니터·Migration(`--check`·실제 실행·직접 호출)·백업이 모두 이 함수로 판정한다.

    허용: ① 이미 정리된 절대경로(`~`·상대경로·`.`·`..`·`//`·끝의 `/` 없음) ② 폴더·파일 이름마다 앞뒤 공백과 제어문자 없음
    ③ 파일 이름이 다른 저널의 보조·잠금 파일 꼴이 아님. ②③은 링크를 해석한 경로에도 적용한다. 그래서 통과한 경로는
    누가 어떻게 열어도 같은 파일이고, 해석한 경로로 다시 검사해도 판정이 같다.
    """
    raw = str(journal)
    if not raw.startswith("/") or raw.startswith("//") or "\0" in raw or os.path.normpath(raw) != raw:
        return f"저널은 정리된 절대경로여야 합니다 (상대경로, ~, ., .., //, 끝의 / 불가): {raw!r}"
    for p in (Path(raw), Path(raw).resolve()):
        if any(part != part.strip() or not part.isprintable() for part in p.parts):
            return f"저널 경로의 이름에 앞뒤 공백이나 제어문자가 있습니다: {raw!r}"
        if p.name.endswith((*SIDE_SUFFIXES, LOCK_SUFFIX)):
            return f"저널 이름이 다른 저널의 보조·잠금 파일 이름과 같은 꼴입니다: {raw!r}"
    return None


def new_journal_problem(target: str) -> str | None:
    """아직 없는 저널을 만들 수 없는 사유. 폴더를 대신 만들지 않는다 (경로 오타를 새 폴더로 굳히지 않는다)."""
    if os.path.lexists(target):
        return f"저널 경로에 일반 파일이 아닌 것이 있습니다: {target}"
    parent = os.path.dirname(target)
    if not os.path.isdir(parent):
        return f"저널을 둘 폴더가 없습니다 (먼저 만들고 다시 실행할 것): {parent}"
    if not os.access(parent, os.W_OK | os.X_OK):
        return f"저널을 둘 폴더에 쓸 수 없습니다: {parent}"
    return None


def journal_conflict(journal: str) -> str | None:
    """자동매수 저널(본체·보조 파일·잠금 파일)이 보호 대상 저널(본체·보조 파일·잠금 파일)과 겹치면 사유.

    경로를 해석할 수 없으면 OSError·RuntimeError·ValueError 가 올라간다 (호출 측이 거부한다).
    """
    own = {f: _identity(f) for f in _family(journal)}
    for env, label, value in _protected():
        for other in _family(value):
            ident = _identity(other)
            for f, mine in own.items():
                if mine & ident:
                    return f"자동매수 파일 {f} 이(가) {label}({env})의 파일 {other} 과(와) 겹칩니다"
    return journal_path_problem(journal)


def backup_dir_problem(journal: str, directory: str) -> str | None:
    """백업 폴더를 쓸 수 없는 사유 (None = 사용 가능). 폴더를 만들지 않는다.

    전용 폴더만 받는다: 다른 파일이 하나라도 있으면 거부한다. S01 백업의 보존 정리와 자동매수 백업이 서로의 파일을 건드리지
    않게 하기 위해서다.
    """
    raw = Path(directory).expanduser()
    if raw.is_symlink():
        return f"백업 폴더가 심볼릭 링크입니다 (실제 폴더 경로를 지정할 것): {raw}"
    ident = _identity(str(raw))
    if ident & _identity(str(Path(journal).expanduser().resolve().parent)):
        return "백업 위치는 원본 폴더와 달라야 합니다."
    files = _family(journal)
    for env, label, value in _protected():
        if ident & _identity(str(Path(value).expanduser().resolve().parent)):
            return f"백업 폴더가 {label}({env}) 폴더와 같습니다: {raw}"
        files += _family(value)
    if any(ident & _identity(f) for f in files):
        return f"백업 폴더 경로가 저널·잠금 파일 경로와 같습니다: {raw}"
    if not raw.exists():
        return None
    if not raw.is_dir():
        return f"백업 폴더가 폴더가 아닙니다: {raw}"
    foreign = sorted(p.name for p in raw.iterdir() if not _OWN_BACKUP_FILE.fullmatch(p.name))
    if foreign:
        return (f"백업 폴더는 자동매수 전용이어야 합니다. 다른 파일이 있습니다: {', '.join(foreign[:3])} 등 {len(foreign)}개 "
                f"(예: {raw / 'auto_buy_us'} 를 지정할 것)")
    return None
