"""키움 API 공통 호출 승인기 (설계: docs/superpowers/specs/2026-12-25-kiwoom-call-gate-design.md).

같은 App Key 를 쓰는 모든 전송을 프로세스를 넘어 집계하고 등급별로 다룬다.
  P0 S01 매도·취소·재주문·대조와 주문 직전 조회 / P1 S01 감시·정기 조회 / P2 사용자·Scanner·화면·MCP·CLI / P3 자동매수 SHADOW

지키는 것:
- P0~P2 는 승인기 때문에 실패하지 않는다. 승인기에 문제가 생기면 그대로 보낸다. S01 은 승인기를 기다리지 않는다
  (공유 상태 잠금만 최대 LOCK_TIMEOUT_SEC, 한 번 실패하면 DEGRADED_SEC 동안 공유 상태를 건너뛴다).
- P3 는 모든 조건을 확인했을 때만 보낸다. 확인할 수 없으면 보내지 않는다 (admit_shadow).
- 어떤 요청도 다시 보내지 않는다. 공유 상태 잠금은 HTTP 를 기다리는 동안 쥐지 않는다.

여기 있는 수치는 승인기 자체 상한이다. 키움의 실제 한도(창 크기·산정 방식)는 확인되지 않았다.
상태 파일에는 시각·등급·횟수·프로그램 이름만 남긴다. App Key 는 SHA-256 앞 16자리로만 쓴다.
"""
from __future__ import annotations

import contextvars
import errno
import fcntl
import hashlib
import json
import logging
import math
import os
import sys
import threading
import time
from collections import Counter, deque
from contextlib import contextmanager
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from pathlib import Path

import requests
from requests.adapters import HTTPAdapter

log = logging.getLogger(__name__)

P0, P1, P2, P3 = 0, 1, 2, 3
WINDOW_SEC = 1.0
SOFT_CAP = 4                        # P2 조회가 S01·SHADOW 와 겹칠 때만 쓰는 자체 상한 (1초당)
RESERVED = {P0: 3, P1: 2}           # 그중 S01 몫
P2_MAX_WAIT_SEC, P2_POLL_SEC = 1.0, 0.05
LOCK_TIMEOUT_SEC = 0.04             # 깨어나는 오차를 더해도 호출 1건이 0.05초를 넘지 않게
LOCK_POLL_SEC, S01_LOCK_POLL_SEC = 0.002, 0.0005       # 경합하면 S01 이 더 자주 확인해 먼저 얻는다
DEGRADED_SEC = 30.0
COOLDOWN_429_SEC, RETRY_AFTER_MAX_SEC = 60.0, 86400.0
GRANT_MAX_SEC = 60.0
# 다음 S01 tick 예정 이만큼 전에 SHADOW 허가가 끝난다: 마지막 SHADOW 때문에 최대 1초 밀린 화면 조회 묶음도 tick 전에 끝나게
SHADOW_GUARD_SEC = 5.0
UNEXPLAINED_429_MAX = 2             # 최근 1초 로컬 전송이 이 이하인데 429 → 다른 곳에서 같은 App Key 를 쓴다는 단서
LOG_EVERY_SEC = 600.0
_BLOCK, _DIGEST = 4096, 16          # 한 페이지: pwrite 한 번이라 강제 종료로 반만 쓰이지 않는다
_KEEP_SENDS, _KEEP_PROCS = 40, 8
DEFAULT_DIR = Path.home() / ".local" / "state" / "mystockapp" / "kiwoom_gate"
ENV_SWITCH, ENV_DIR, ENV_EXCLUSIVE = "KIWOOM_CALL_GATE", "KIWOOM_CALL_GATE_DIR", "KIWOOM_GATE_EXCLUSIVE_KEY"
ENV_PACING = "KIWOOM_GATE_P2_PACING"
OAUTH = "oauth"
_NEVER_WAIT = (OAUTH, "ust2000", "kt1000")      # 토큰 발급(발급 잠금을 쥔 채 부른다)과 주문·취소 TR

_LEVEL: contextvars.ContextVar[int] = contextvars.ContextVar("kiwoom_call_level", default=P2)


def _now() -> float:
    return time.time()


def _mono() -> float:
    return time.monotonic()


def _sleep(sec: float) -> None:
    time.sleep(sec)


class ShadowRefused(Exception):
    """SHADOW 전송을 승인하지 않음 (보내지 않았다). retry_in: 이만큼 뒤 다시 물어볼 수 있다 (없으면 다음 tick)."""
    not_sent = True

    def __init__(self, reason: str, retry_in: float | None = None):
        super().__init__(reason)
        self.retry_in = retry_in


class _Unavailable(Exception):
    """공유 상태를 읽거나 쓰지 못함."""


class _Busy(_Unavailable):
    """공유 상태 잠금을 제때 얻지 못함."""


@contextmanager
def priority(level: int):
    """이 블록(과 안에서 부르는 함수)의 키움 호출 등급."""
    token = _LEVEL.set(level)
    try:
        yield
    finally:
        _LEVEL.reset(token)


def fingerprint(app_key: str) -> str:
    return hashlib.sha256(str(app_key).encode("utf-8")).hexdigest()[:16]


@dataclass
class Ticket:
    level: int
    started: float
    waited: float = 0.0


def _fresh() -> dict:
    return {"sends": [], "cooldown": 0.0, "grant": None, "damaged": None, "sent": {}, "http_429": 0, "odd_429": 0,
            "procs": {}}


def _new_pending() -> dict:
    return {"sends": [], "sent": Counter(), "cooldown": 0.0, "http_429": 0, "odd_429": 0}


def _retry_after(value, now: float) -> float:
    """유효한 Retry-After(초 또는 HTTP 날짜)를 시각으로. 해석할 수 없거나 지난 값이면 0."""
    text = str(value or "").strip()
    if not text:
        return 0.0
    try:
        sec = float(text)
    except ValueError:
        try:
            sec = parsedate_to_datetime(text).timestamp() - now
        except (TypeError, ValueError, OverflowError):
            return 0.0
    if not math.isfinite(sec) or sec <= 0:
        return 0.0
    return now + min(sec, RETRY_AFTER_MAX_SEC)


def _program() -> str:
    """실행 인자는 비밀값일 수 있어 남기지 않는다. 파일 이름만."""
    return os.path.basename(sys.argv[0] if sys.argv else "")[:24] or "python"


class CallGate:
    """App Key 하나의 승인기. 같은 폴더를 쓰는 프로세스끼리 상태를 공유한다."""

    def __init__(self, key: str, directory: str, app_fingerprint: str):
        self.key, self.app_fingerprint = key, app_fingerprint
        base = Path(directory)
        self._state, self._lock_path, self._slot_path = (base / f"{key}{s}" for s in (".json", ".lock", ".shadow"))
        self._thread_lock = threading.Lock()        # 공유 상태 접근 (flock 은 스레드를 구분하지 않게 쓴다)
        self._local = threading.Lock()              # 아래 메모리 값
        self._pending = _new_pending()
        self._degraded_until = -math.inf
        self._slot = threading.local()              # SHADOW 자리: 승인받은 스레드만 푼다
        self._stats: dict[int, dict] = {}
        self._logged_at = _mono()

    # ── 공유 상태 ────────────────────────────────────────────
    @contextmanager
    def _locked(self, timeout: float, poll: float = LOCK_POLL_SEC):
        deadline = _mono() + timeout
        if not self._thread_lock.acquire(timeout=max(0.0, timeout)):
            raise _Busy("승인기 잠금을 다른 스레드가 쥐고 있습니다")
        fd = None
        try:
            try:
                fd = os.open(self._lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            except FileNotFoundError:
                self._lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                fd = os.open(self._lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            while not _flock(fd):
                if _mono() >= deadline:
                    raise _Busy("승인기 잠금을 다른 프로세스가 쥐고 있습니다")
                _sleep(poll)
            yield
        finally:
            _unlock_close(fd)
            self._thread_lock.release()

    def _read(self) -> dict:
        """잠금 안에서만 부른다. 파일이 없으면 새 상태, 내용이 손상됐으면 손상 표시가 있는 새 상태."""
        try:
            fd = os.open(self._state, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except FileNotFoundError:
            return _fresh()
        try:
            raw = os.pread(fd, _BLOCK + 1, 0)
        finally:
            os.close(fd)
        try:
            digest, body = raw[:_DIGEST], raw[_DIGEST:]
            if len(raw) != _BLOCK or hashlib.sha256(body).hexdigest()[:_DIGEST].encode() != digest:
                raise ValueError("체크섬 불일치")
            state = json.loads(body)
            if set(state) != set(_fresh()):
                raise ValueError("형식 불일치")
            return state
        except ValueError as exc:
            log.error("[호출 승인기] 공유 상태가 손상되어 SHADOW 를 차단합니다 (%s): %s", self.key[-8:], exc)
            return {**_fresh(), "damaged": {"at": round(_now(), 3), "why": str(exc)[:60]}}

    def _write(self, state: dict) -> None:
        state["sends"] = state["sends"][-_KEEP_SENDS:]
        text = json.dumps(state, ensure_ascii=True, separators=(",", ":")).encode()
        body = text.ljust(_BLOCK - _DIGEST)
        if len(body) != _BLOCK - _DIGEST:
            raise OSError(errno.EFBIG, "승인기 상태가 한 블록을 넘습니다")
        data = hashlib.sha256(body).hexdigest()[:_DIGEST].encode() + body
        try:
            fd = os.open(self._state, os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except FileNotFoundError:                    # 처음 만들 때는 완성된 파일을 옮겨 놓는다 (빈 파일이 남지 않게)
            tmp = f"{self._state}.{os.getpid()}.new"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            try:
                os.pwrite(fd, data, 0)
            finally:
                os.close(fd)
            os.replace(tmp, self._state)
            return
        try:
            if os.pwrite(fd, data, 0) != _BLOCK:
                raise OSError(errno.EIO, "승인기 상태를 끝까지 쓰지 못했습니다")
            if os.fstat(fd).st_size != _BLOCK:
                os.ftruncate(fd, _BLOCK)
        finally:
            os.close(fd)

    def _update(self, change, timeout: float = LOCK_TIMEOUT_SEC, poll: float = LOCK_POLL_SEC):
        """잠금 → 읽기 → 못 남긴 기록 합치기 → change(state) → 쓰기. 실패하면 _Unavailable."""
        if self.degraded():
            raise _Unavailable("조금 전 호출 기록에 실패했습니다")
        with self._local:
            pending, self._pending = self._pending, _new_pending()
        try:
            with self._locked(timeout, poll):
                state = self._read()
                _merge(state, pending)
                out = change(state)
                self._write(state)
                return out
        except BaseException as exc:
            with self._local:                        # 남기지 못한 기록은 다음 기회에 다시 합친다
                _merge_pending(self._pending, pending)
            if isinstance(exc, _Busy):
                raise
            if isinstance(exc, OSError):
                raise _Unavailable(f"승인기 상태 접근 실패: {type(exc).__name__}") from exc
            raise

    def degraded(self) -> bool:
        """최근 공유 상태 접근에 실패해 건너뛰는 중인지."""
        return _mono() < self._degraded_until

    def _degrade(self, exc) -> None:
        if not self.degraded():
            log.warning("[호출 승인기] 공유 상태를 %d초 동안 건너뜁니다 (P0~P2 는 그대로 전송, SHADOW 차단): %s",
                        DEGRADED_SEC, exc)
        self._degraded_until = _mono() + DEGRADED_SEC

    # ── P0~P2 ────────────────────────────────────────────────
    def before_send(self, level: int, api_id: str) -> Ticket:
        """전송 직전 기록. 예외를 내지 않는다. 대기는 P2 조회에만 있다 (_wait_turn)."""
        entered = _mono()
        try:
            if level == P2 and not str(api_id).startswith(_NEVER_WAIT):
                self._wait_turn(entered)
            else:
                self._update(lambda state: _record(state, level), poll=S01_LOCK_POLL_SEC if level < P2 else LOCK_POLL_SEC)
        except _Unavailable as exc:
            self._degrade_once(exc)
            self._remember(level)
        except Exception:
            log.warning("[호출 승인기] 내부 오류, 요청은 그대로 보냅니다", exc_info=True)
            self._degraded_until = _mono() + DEGRADED_SEC
            self._remember(level)
        started = _mono()
        return Ticket(level, started, started - entered)

    def _degrade_once(self, exc) -> None:
        if not self.degraded():
            self._degrade(exc)

    def _wait_turn(self, entered: float) -> None:
        """P2 조회. 직전 SHADOW 1건 때문에 자체 상한이 차면 그 1건이 1초 창에서 빠질 때까지 기다린다: SHADOW 가 사용자 조회에
        429 를 더하지 않게. S01 과 겹칠 때 기다리는 것은 KIWOOM_GATE_P2_PACING=ON 일 때만이다."""
        pacing = p2_pacing()

        def turn(state, last=False):
            recent = _recent(state)
            rivals = {lv for _, lv in recent if lv != P2}
            if not pacing and rivals != {P3}:
                rivals = set()
            reserved = max((RESERVED.get(lv, 0) for lv in rivals), default=0)
            if last or not rivals or len(recent) < SOFT_CAP - reserved:
                _record(state, P2)
                return True
            return False
        while not self._update(turn):
            if _mono() - entered >= P2_MAX_WAIT_SEC - P2_POLL_SEC / 2:
                self._stat(P2)["overrun"] += 1
                self._update(lambda state: turn(state, last=True))
                return
            _sleep(P2_POLL_SEC)

    def _remember(self, level: int) -> None:
        with self._local:
            self._pending["sends"].append([round(_now(), 3), level])
            self._pending["sends"] = self._pending["sends"][-_KEEP_SENDS:]
            self._pending["sent"][f"P{level}"] += 1

    def after_send(self, ticket: Ticket, status, retry_after=None) -> None:
        """응답(또는 전송 오류면 status=None) 뒤 집계. 429 만 공유 상태에 남긴다. 예외를 내지 않는다."""
        try:
            latency = _mono() - ticket.started
            with self._local:
                s = self._stat(ticket.level)
                s["calls"] += 1
                s["latency"].append(latency)
                s["waited"].append(ticket.waited)
                s["errors"] += status is None
                s["http_429"] += status == 429
            if status == 429:
                self._note_429(retry_after)
            self._log_summary()
        except Exception:
            log.warning("[호출 승인기] 응답 집계 실패", exc_info=True)
            self._degraded_until = _mono() + DEGRADED_SEC

    def _note_429(self, retry_after) -> None:
        now = _now()
        until = max(now + COOLDOWN_429_SEC, _retry_after(retry_after, now))

        def change(state):
            state["cooldown"] = max(state["cooldown"], until)
            state["http_429"] += 1
            state["odd_429"] += len(_recent(state)) <= UNEXPLAINED_429_MAX
        try:
            self._update(change)
        except _Unavailable as exc:
            self._degrade_once(exc)
            with self._local:
                self._pending["cooldown"] = max(self._pending["cooldown"], until)
                self._pending["http_429"] += 1

    # ── P3 ───────────────────────────────────────────────────
    def admit_shadow(self, api_id: str) -> None:
        """SHADOW 전송 직전 최종 승인. 통과하면 SHADOW 자리를 쥔다: 응답이 끝나면 반드시 release_shadow()."""
        if os.getenv(ENV_EXCLUSIVE, "").strip().lower() != self.app_fingerprint:
            raise ShadowRefused(f"이 App Key 를 승인기 밖에서 쓰는 곳이 없다는 확인({ENV_EXCLUSIVE})이 없습니다.")
        try:
            fd = os.open(self._slot_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        except OSError as exc:
            raise ShadowRefused("승인기 상태가 없어 S01 의 허가를 확인할 수 없습니다.") from exc
        try:
            if not _flock(fd):
                raise ShadowRefused("먼저 보낸 SHADOW 요청이 아직 끝나지 않았습니다 (동시 1건).")
            reason, retry_in = self._update(_shadow_check, timeout=0.0)
            if reason:
                raise ShadowRefused(reason, retry_in)
        except ShadowRefused:
            _unlock_close(fd)
            raise
        except _Busy as exc:
            _unlock_close(fd)
            raise ShadowRefused(f"승인기 잠금 정체: {exc}") from exc
        except _Unavailable as exc:
            _unlock_close(fd)
            raise ShadowRefused(f"호출 기록을 확인할 수 없습니다: {exc}") from exc
        except BaseException as exc:
            _unlock_close(fd)
            if not isinstance(exc, Exception):
                raise
            log.warning("[호출 승인기] 내부 오류로 SHADOW 를 보내지 않습니다", exc_info=True)
            raise ShadowRefused(f"승인기 내부 오류: {type(exc).__name__}") from exc
        self._slot.fd = fd

    def release_shadow(self) -> None:
        """이 스레드가 쥔 자리를 푼다. 쥔 것이 없으면(거부됐거나 다른 스레드의 자리) 아무 일도 하지 않는다."""
        fd, self._slot.fd = getattr(self._slot, "fd", None), None
        _unlock_close(fd)

    def grant_shadow(self, until: float) -> None:
        """S01 이 자기 일이 없는 동안의 허가 시간을 준다 (trading.auto_stop.runner). 실패하면 허가가 없는 것이다."""
        now = _now()
        self._set_grant([round(now, 3), round(min(float(until), now + GRANT_MAX_SEC), 3)])

    def revoke_shadow(self) -> None:
        self._set_grant(None)

    def _set_grant(self, grant) -> None:
        def change(state):
            state["grant"] = grant
        try:
            self._update(change)
        except _Unavailable as exc:
            self._degrade_once(exc)

    # ── 확인 ─────────────────────────────────────────────────
    def _stat(self, level: int) -> dict:
        return self._stats.setdefault(level, {"calls": 0, "errors": 0, "http_429": 0, "overrun": 0,
                                              "latency": deque(maxlen=512), "waited": deque(maxlen=512)})

    def metrics(self) -> dict:
        """이 프로세스의 등급별 호출 수·지연·승인기 대기 (최근 512건 분위수)."""
        with self._local:
            return {f"P{lv}": {**{k: s[k] for k in ("calls", "errors", "http_429", "overrun")},
                               "latency": _dist(s["latency"]), "waited": _dist(s["waited"])}
                    for lv, s in sorted(self._stats.items())}

    def _log_summary(self) -> None:
        if _mono() - self._logged_at >= LOG_EVERY_SEC:
            self._logged_at = _mono()
            log.info("[호출 승인기] %s %s", self.key[-8:], json.dumps(self.metrics()))

    def status(self) -> dict:
        """공유 상태 요약 (읽기만 한다)."""
        state = _fresh()
        if self._state.exists():
            with self._locked(0.5):
                state = self._read()
        return {"key": self.key, "sent": state["sent"], "http_429": state["http_429"],
                "unexplained_429": state["odd_429"], "cooldown_until": state["cooldown"] or None,
                "grant": state["grant"], "damaged": state["damaged"],
                "processes": [{"pid": int(pid), "program": name, "last_at": at}
                              for pid, (name, at) in state["procs"].items()]}

    def clear_damage(self) -> None:
        """운영자가 확인한 뒤 손상 표시를 지운다. 허가는 S01 이 다시 준다."""
        def change(state):
            state["damaged"] = state["grant"] = None
        self._update(change, timeout=1.0)


def _flock(fd: int) -> bool:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError as exc:
        if exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
            return False
        raise


def _unlock_close(fd: int | None) -> None:
    if fd is None:
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)      # fork 로 복제된 fd 가 남아 있어도 바로 풀린다
    except OSError:
        pass
    try:
        os.close(fd)
    except OSError:
        pass


def _recent(state: dict) -> list:
    edge = _now() - WINDOW_SEC
    return [s for s in state["sends"] if s[0] > edge]


def _record(state: dict, level: int) -> None:
    now = _now()
    state["sends"] = [s for s in state["sends"] if s[0] > now - 2 * WINDOW_SEC] + [[round(now, 3), level]]
    state["sent"][f"P{level}"] = state["sent"].get(f"P{level}", 0) + 1
    procs = {**state["procs"], str(os.getpid()): [_program(), round(now, 3)]}
    state["procs"] = dict(sorted(procs.items(), key=lambda kv: -kv[1][1])[:_KEEP_PROCS])


def _shadow_check(state: dict) -> tuple[str | None, float | None]:
    """잠금 안에서 SHADOW 조건을 모두 확인하고, 통과하면 전송을 기록한다."""
    now, grant = _now(), state["grant"]
    if state["damaged"]:
        return "승인기 공유 상태가 손상되어 확인이 필요합니다 (clear-damage).", None
    if now < state["cooldown"]:
        return f"같은 App Key 의 429 쿨다운 중입니다 ({int(state['cooldown'] - now) + 1}초 남음).", None
    if not grant or not grant[0] <= now < grant[1]:
        return "S01 의 허가 시간이 아닙니다.", None
    recent = _recent(state)
    if recent:
        return "같은 App Key 의 다른 호출 직후입니다.", min(WINDOW_SEC, max(s[0] for s in recent) + WINDOW_SEC - now + 0.002)
    _record(state, P3)
    return None, None


def _merge(state: dict, p: dict) -> None:
    state["sends"] = sorted(state["sends"] + p["sends"])
    for k, n in p["sent"].items():
        state["sent"][k] = state["sent"].get(k, 0) + n
    state["cooldown"] = max(state["cooldown"], p["cooldown"])
    state["http_429"] += p["http_429"]


def _merge_pending(into: dict, p: dict) -> None:
    into["sends"] = sorted(p["sends"] + into["sends"])[-_KEEP_SENDS:]
    into["sent"].update(p["sent"])
    into["cooldown"] = max(into["cooldown"], p["cooldown"])
    into["http_429"] += p["http_429"]


def _dist(values) -> dict:
    v = sorted(values)
    if not v:
        return {}
    return {**{name: round(v[min(len(v) - 1, math.ceil(q * len(v)) - 1)], 4)
               for name, q in (("p50", .5), ("p95", .95), ("p99", .99))}, "max": round(v[-1], 4)}


# ── 연결 ─────────────────────────────────────────────────────
_GATES: dict[tuple[str, str], CallGate] = {}
_GATES_LOCK = threading.Lock()


def enabled() -> bool:
    """기본 꺼짐: P0~P2 는 승인기가 없던 때와 똑같이 보내고 SHADOW 는 차단된다."""
    return os.getenv(ENV_SWITCH, "").strip().upper() == "ON"


def p2_pacing() -> bool:
    """P2 조회를 S01 과 겹칠 때 늦출지. 모의에서 S01 의 429 는 약 4분의 1로 줄지만, S01 주문 시각이 한 tick 밀린 사례도 나와
    (설계 문서 2.2) 기본은 끈다. 끄면 P2 는 S01 과 겹쳐도 바로 보낸다."""
    return os.getenv(ENV_PACING, "").strip().upper() == "ON"


def gate_for(config) -> CallGate | None:
    """이 설정(모드·App Key)의 승인기. KIWOOM_CALL_GATE=ON 이 아니면 None."""
    if not enabled():
        return None
    directory = os.getenv(ENV_DIR, "").strip() or str(DEFAULT_DIR)
    fp = fingerprint(config.app_key)
    key = f"{config.mode}-{fp}"
    with _GATES_LOCK:
        gate = _GATES.get((directory, key))
        if gate is None:
            gate = _GATES[(directory, key)] = CallGate(key, os.path.expanduser(directory), fp)
        return gate


class _ClosedGate:
    def admit_shadow(self, api_id):
        raise ShadowRefused(f"공통 호출 승인기가 꺼져 있습니다 ({ENV_SWITCH}=ON 이 아님).")

    def release_shadow(self):
        pass

    def after_send(self, *a, **k):
        pass


def shadow_gate(config):
    """SHADOW 용. 승인기가 꺼져 있으면 모든 요청을 거부하는 대역을 준다."""
    return gate_for(config) or _ClosedGate()


def shadow_blockers(config) -> dict[str, str]:
    """운영자가 풀어야 SHADOW 가 나갈 수 있는 사유 (저절로 풀리는 허가 시간·쿨다운은 넣지 않는다). 읽기만 한다."""
    gate = gate_for(config)
    if gate is None:
        return {"off": f"공통 호출 승인기가 꺼져 있습니다 ({ENV_SWITCH}=ON 이 아님)."}
    out = {}
    if os.getenv(ENV_EXCLUSIVE, "").strip().lower() != gate.app_fingerprint:
        out["exclusive"] = f"이 App Key 를 승인기 밖에서 쓰는 곳이 없다는 확인({ENV_EXCLUSIVE})이 없습니다."
    try:
        if gate.status()["damaged"]:
            out["damaged"] = "승인기 공유 상태가 손상됐습니다. 원인을 확인한 뒤 clear-damage 로 풀어야 합니다."
    except (OSError, _Unavailable) as exc:
        out["unreadable"] = f"승인기 공유 상태를 읽을 수 없습니다 ({type(exc).__name__})."
    return out


class _GateAdapter(HTTPAdapter):
    """실제 전송 직전에 기록한다. 재시도 설정은 requests 기본(0회) 그대로다."""

    def __init__(self, config):
        self._config = config
        super().__init__()

    def send(self, request, *args, **kw):
        try:
            gate = gate_for(self._config)
        except Exception:
            log.warning("[호출 승인기] 준비 실패, 요청은 그대로 보냅니다", exc_info=True)
            gate = None
        if gate is None:
            return super().send(request, *args, **kw)
        ticket = gate.before_send(_LEVEL.get(), request.headers.get("api-id") or OAUTH)
        status = retry_after = None
        try:
            response = super().send(request, *args, **kw)
            status, retry_after = response.status_code, response.headers.get("Retry-After")
            return response
        finally:
            gate.after_send(ticket, status, retry_after)


class GatedSession(requests.Session):
    """키움 클라이언트의 기본 세션."""

    def __init__(self, config):
        super().__init__()
        self.mount("https://", _GateAdapter(config))
        self.mount("http://", _GateAdapter(config))


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="키움 호출 승인기 상태 확인 (키움 호출 없음)")
    ap.add_argument("command", choices=("status", "fingerprint", "clear-damage"))
    ap.add_argument("profile", help="키움 프로필 이름 (예: account1)")
    a = ap.parse_args(argv)
    from trading.kiwoom_readonly import KiwoomConfig
    config = KiwoomConfig.from_profile(a.profile)
    if a.command == "fingerprint":
        print(fingerprint(config.app_key))
        return 0
    gate = gate_for(config)
    if gate is None:
        print(f"{ENV_SWITCH}=OFF")
        return 1
    if a.command == "clear-damage":
        gate.clear_damage()
    print(json.dumps(gate.status(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
