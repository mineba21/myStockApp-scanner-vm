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
    except FileNotFoundError:
        pass
    return out


def _protected() -> list[tuple[str, str, str]]:
    return [(env, label, value) for env, label in PROTECTED_ENVS.items() if (value := os.getenv(env, "").strip())]


def s01_path_missing() -> str | None:
    """S01 저널 경로를 모르면 겹침을 확인할 수 없다: 배포 명령(Migration·백업)은 진행하지 않는다."""
    if os.getenv(S01_JOURNAL_ENV, "").strip():
        return None
    return f"{S01_JOURNAL_ENV} 가 없어 S01 저널과 겹치는지 확인할 수 없습니다 (서비스와 같은 .env 를 불러온 뒤 실행할 것)."


def spelling_problem(journal: str) -> str | None:
    """검사한 파일과 여는 파일이 달라질 수 있는 경로 표기면 사유. `./`·끝의 `/.`·`..`·링크를 정리한 이름으로 본다.

    `~` 로 시작하는 경로를 여기서 거부하므로 통과한 경로는 expanduser 를 하든 안 하든 같은 파일이다.
    """
    raw, real = Path(journal), Path(journal).resolve()
    if str(journal) != str(journal).strip():
        return f"저널 경로의 앞뒤에 공백이 있습니다: {str(journal)!r}"
    if raw.parts and raw.parts[0].startswith("~"):
        return f"저널 경로에 ~ 를 쓸 수 없습니다 (절대경로로 지정할 것): {journal}"
    if any(p.name.endswith((*SIDE_SUFFIXES, LOCK_SUFFIX)) for p in (raw, real)):
        return f"저널 이름이 다른 저널의 보조·잠금 파일 이름과 같은 꼴입니다: {journal}"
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
    return spelling_problem(journal)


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
