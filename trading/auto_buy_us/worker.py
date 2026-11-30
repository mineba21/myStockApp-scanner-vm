"""단일 작업자 잠금(flock)과 복구 정합성 점검. 저널 외의 자원(config·DB 모델)은 import 하지 않는다."""
from __future__ import annotations

import errno
import fcntl
import os
import stat
import time


class LockFileRefused(Exception):
    """잠금 파일이 안전하지 않다(심볼릭 링크·일반 파일 아님·하드 링크·타 사용자 소유). 호출 측은 API 호출과 주문 처리를 하지 않는다."""


class WorkerLock:
    """`<저널>.lock` 에 거는 프로세스 수명 flock. 잡으면 fd 를 계속 쥐고, 프로세스가 죽으면 OS 가 푼다."""

    def __init__(self, journal_path: str, clock=time.time):
        self.path = journal_path + ".lock"
        self._clock = clock
        self._fd: int | None = None
        self.acquired_at: float | None = None
        self.recovered: bool = False

    def held(self) -> bool:
        return self._fd is not None

    def try_acquire(self) -> bool:
        if self._fd is not None:
            return True
        try:
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        except OSError as e:
            raise LockFileRefused(f"잠금 파일을 안전하게 열 수 없습니다: {self.path} ({e})") from e
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise LockFileRefused(f"잠금 파일이 일반 파일이 아닙니다: {self.path}")
            if st.st_nlink > 1:
                raise LockFileRefused(f"잠금 파일에 하드 링크가 여러 개 있습니다: {self.path}")
            if st.st_uid != os.getuid():
                raise LockFileRefused(f"잠금 파일의 소유자가 다릅니다: {self.path}")
            if stat.S_IMODE(st.st_mode) & ~0o600:
                os.fchmod(fd, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as e:
                if e.errno in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
                    os.close(fd)
                    return False
                raise LockFileRefused(f"잠금(flock)을 거는 중 예상하지 못한 오류가 났습니다: {self.path} ({e})") from e
            # 열기와 잠금 사이에 파일이 바뀌었는지(삭제·교체) 확인한다.
            try:
                cur = os.stat(self.path, follow_symlinks=False)
            except OSError as e:
                raise LockFileRefused(f"잠금 파일이 사라졌거나 확인할 수 없습니다: {self.path} ({e})") from e
            if (cur.st_ino, cur.st_dev) != (st.st_ino, st.st_dev):
                raise LockFileRefused(f"잠금을 거는 사이 잠금 파일이 교체되었습니다: {self.path}")
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        self._fd = fd
        self.acquired_at = self._clock()
        try:  # 내용은 참고용이다. 실패해도 잠금은 유효하다.
            os.ftruncate(fd, 0)
            os.pwrite(fd, f"{os.getpid()} {self.acquired_at}\n".encode(), 0)
        except OSError:
            pass
        return True

    def intact(self) -> bool:
        """쥐고 있는 fd 가 지금 경로의 잠금 파일과 같은 파일인지(삭제·교체되지 않았는지) 확인한다."""
        if self._fd is None:
            return False
        try:
            a, b = os.fstat(self._fd), os.stat(self.path, follow_symlinks=False)
        except OSError:
            return False
        return (a.st_ino, a.st_dev) == (b.st_ino, b.st_dev)

    def close(self) -> None:
        """테스트 전용: 프로세스 종료를 흉내 낸다."""
        if self._fd is not None:
            try:
                os.close(self._fd)
            finally:
                self._fd = None
        self.acquired_at = None
        self.recovered = False


def consistency_problems(db) -> list[str]:
    """읽기 전용 정합성 점검. 문제를 한국어 문장 목록으로 돌려준다."""
    qc = [r[0] for r in db.execute("PRAGMA quick_check").fetchall()]
    if qc != ["ok"]:
        return [f"저널 무결성 점검(quick_check)이 실패했습니다: {'; '.join(str(x) for x in qc[:5])}"]
    problems: list[str] = []
    rows = db.execute(
        "SELECT p.id, p.strategy, p.ticker, p.qty, p.opened_at, "
        "(SELECT SUM(f.qty) FROM abu_fills f WHERE f.position_id = p.id) AS linked, "
        "(SELECT COUNT(*) FROM abu_fills f WHERE f.position_id = p.id) AS n_linked, "
        "(SELECT SUM(f.qty) FROM abu_fills f JOIN abu_orders o ON o.id = f.order_id "
        " WHERE o.side='BUY' AND o.strategy=p.strategy AND o.ticker=p.ticker "
        " AND f.at = p.opened_at AND f.position_id IS NULL) AS legacy "
        "FROM abu_positions p WHERE p.state='OPEN'").fetchall()
    for r in rows:
        if r[6]:
            fills, src = r[5], "연결된 체결"
        else:
            fills, src = r[7], "진입 주문 체결(abu0001 시절 로트)"
        if (fills or 0) != r[3]:
            problems.append(
                f"OPEN 포지션 {r[1]} {r[2]}(id={r[0]})의 수량 {r[3]} 이(가) {src} 합 {fills or 0} 과(와) 다릅니다.")
    return problems
