"""키움 API 공통 호출 승인기 (설계: docs/superpowers/specs/2026-12-25-kiwoom-call-gate-design.md).

같은 App Key 를 쓰는 전송을 등급별로 집계하고 SHADOW 를 전송 직전에 승인한다.
  P0 S01 매도·취소·재주문·대조와 주문 직전 조회 / P1 S01 감시·정기 조회 / P2 사용자·Scanner·화면·MCP·CLI / P3 자동매수 SHADOW

승인 권한은 한 호스트에 하나뿐이다: S01 tick 을 돌리는 프로세스가 App Key 로 정해지는 루프백 UDP 포트를 점유해 얻고, 허가·SHADOW
자리·최근 호출은 그 프로세스의 메모리에만 둔다. 포트는 커널이 한 프로세스에만 주고 프로세스가 죽으면 푼다 (옮기거나 바꿀 파일이 없다).
다른 프로세스는 자기 호출을 그 포트로 알리기만 하며 SHADOW 를 보낼 수 없다. 알림은 SHADOW 를 막는 쪽으로만 작용한다.

지키는 것:
- S01(P0·P1)은 승인기의 디스크·잠금·다른 프로세스의 응답을 기다리지 않는다: 메모리에 덧붙이고(deque) 바로 보낸다.
- P0~P2 는 승인기 때문에 실패하지 않는다. 대기는 P2 조회에만 있고 1초를 넘지 않는다.
- P3 는 모든 조건을 확인했을 때만 보낸다. 확인할 수 없으면 보내지 않는다 (admit_shadow).
- 어떤 요청도 다시 보내지 않는다.

상태 파일은 재시작 뒤에도 429 쿨다운·손상 표시·누적 집계를 잇기 위한 기록일 뿐이다. 허가는 파일에 쓰지 않는다. 파일은 뒤쪽 스레드와
SHADOW 스레드만 읽고 쓴다. 여기 있는 수치는 승인기 자체 상한이다. 키움의 실제 한도(창 크기·산정 방식)는 확인되지 않았다.
상태에는 시각·등급·횟수·프로그램 이름만 남긴다. App Key 는 SHA-256 앞 16자리로만 쓴다.
"""
from __future__ import annotations

import contextvars
import hashlib
import json
import logging
import math
import os
import queue
import re
import select
import socket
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
ASK_TIMEOUT_SEC = 0.2               # 다른 프로세스의 P2 조회가 승인 권한의 답을 기다리는 상한
SILENT_SEC = 30.0                   # 답이 없었으면 이 동안은 묻지 않고 보낸다
COOLDOWN_429_SEC, RETRY_AFTER_MAX_SEC = 60.0, 86400.0
GRANT_MAX_SEC = 60.0
# 다음 S01 tick 예정 이만큼 전에 SHADOW 허가가 끝난다: 마지막 SHADOW 때문에 최대 1초 밀린 화면 조회 묶음도 tick 전에 끝나게
SHADOW_GUARD_SEC = 5.0
START_HOLD_SEC = 60.0               # 승인 권한을 얻은 직후: 앞선 세대의 호출·응답을 알 수 없는 동안
UNKNOWN_HOLD_SEC = 60.0             # 알림을 놓쳤거나 해석하지 못한 뒤
FOREIGN_S01_SEC = 90.0              # 다른 프로세스가 S01 호출을 했다 (S01 lease 길이)
# 화면을 쓰는 사람이 있으면 SHADOW 는 조회 묶음 직후의 조용한 구간에만 보낸다 (_user_reason)
USER_ABSENT_SEC = 120.0
USER_BURST_SEC, _KEEP_GAPS = 5.0, 20
UNEXPLAINED_429_MAX = 2             # 최근 1초 로컬 전송이 이 이하인데 429 → 다른 곳에서 같은 App Key 를 쓴다는 단서
LOG_EVERY_SEC = 600.0
DISK_WAIT_SEC = 1.0                 # SHADOW 스레드가 다른 저장이 끝나기를 기다리는 상한
_BLOCK, _DIGEST = 4096, 16          # 한 페이지: pwrite 한 번이라 강제 종료로 반만 쓰이지 않는다
_KEEP_SENDS, _KEEP_PROCS = 200, 8
_EVENTS_MAX, _JOBS_MAX = 20000, 32
_DATAGRAM, _RX_SUSPECT, _RX_LIMIT = 2048, 64, 2000
DEFAULT_DIR = Path.home() / ".local" / "state" / "mystockapp" / "kiwoom_gate"
ENV_SWITCH, ENV_DIR, ENV_EXCLUSIVE = "KIWOOM_CALL_GATE", "KIWOOM_CALL_GATE_DIR", "KIWOOM_GATE_EXCLUSIVE_KEY"
ENV_PACING = "KIWOOM_GATE_P2_PACING"
OAUTH = "oauth"
_NEVER_WAIT = (OAUTH, "ust2000", "kt1000")      # 토큰 발급(발급 잠금을 쥔 채 부른다)과 주문·취소 TR
# 한도 초과를 HTTP 200 본문으로 알리는 경우의 표지. 실제 응답으로 확인하지 못했다: 맞으면 SHADOW 를 쉬게 할 뿐이다
_LIMIT_BODY = re.compile(r'\[1700[:\]]|"return_code"\s*:\s*"?1700\b|허용된 요청 (?:개수|건수|횟수)를 초과')

_LEVEL: contextvars.ContextVar[int] = contextvars.ContextVar("kiwoom_call_level", default=P2)


def _now() -> float:
    return time.time()


def _mono() -> float:
    return time.monotonic()


def _sleep(sec: float) -> None:
    time.sleep(sec)


def _port(key: str) -> int:
    """App Key 와 모드로 정해지는 루프백 포트. 설정으로 바꿀 수 없다 (값이 다르면 승인 권한이 둘이 된다).
    임시 포트 범위(Linux 32768~, macOS 49152~)보다 아래를 쓴다."""
    return 20000 + int(hashlib.sha256(f"kiwoom-gate:{key}".encode()).hexdigest()[:8], 16) % 10000


class ShadowRefused(Exception):
    """SHADOW 전송을 승인하지 않음 (보내지 않았다). retry_in: 이만큼 뒤 다시 물어볼 수 있다 (없으면 다음 tick)."""
    not_sent = True

    def __init__(self, reason: str, retry_in: float | None = None):
        super().__init__(reason)
        self.retry_in = retry_in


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


# ── S01 tick 표시 (이 프로세스의 메모리) ─────────────────────────
class _S01Window:
    """S01 tick 의 세대. 허가는 자기를 준 세대에서만 유효하므로 tick 이 시작되는 순간 앞선 허가가 모두 죽는다."""
    epoch = 0
    running = False


_S01 = _S01Window()


def s01_started() -> int:
    """S01 tick 시작 (runner 의 잠금 안에서만 부른다). 메모리만 바꾸므로 실패하거나 기다리지 않는다."""
    _S01.running = True
    _S01.epoch += 1
    return _S01.epoch


def s01_finished() -> None:
    _S01.running = False


# ── 뒤쪽 작업 (디스크를 쓰는 일은 모두 여기서) ─────────────────────
_JOBS: "queue.SimpleQueue" = queue.SimpleQueue()
_WORKER: threading.Thread | None = None


def in_background(job) -> bool:
    """디스크를 쓰는 일을 맡기고 바로 돌아온다. 결과를 기다리지 않는다. 밀려 있으면 버린다 (버려지면 SHADOW 가 멈출 뿐이다)."""
    global _WORKER
    try:
        if _JOBS.qsize() >= _JOBS_MAX:
            return False
        _JOBS.put(job)
        if _WORKER is None or not _WORKER.is_alive():
            _WORKER = threading.Thread(target=_work, args=(_JOBS,), name="kiwoom-gate", daemon=True)
            _WORKER.start()
        return True
    except Exception:
        return False


def _work(jobs) -> None:
    while True:
        try:
            jobs.get()()
        except Exception:
            log.warning("[호출 승인기] 뒤쪽 작업 실패 (SHADOW 만 멈춥니다)", exc_info=True)


def _fresh() -> dict:
    return {"gen": "", "saved": 0.0, "cooldown": 0.0, "damaged": None, "sent": {}, "http_429": 0, "odd_429": 0, "procs": {}}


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
    """App Key 하나의 승인기. 프로세스마다 하나이고, 그중 포트를 점유한 하나만 승인 권한을 가진다."""

    def __init__(self, key: str, directory: str, app_fingerprint: str):
        self.key, self.app_fingerprint, self.directory = key, app_fingerprint, directory
        self._state = Path(directory) / f"{key}.json"
        self._events: deque = deque(maxlen=_EVENTS_MAX)     # S01 은 여기에 덧붙이기만 한다 (잠금 없음)
        self._mem = threading.Lock()                        # 아래 메모리 값. 쥔 채로 디스크·소켓·대기를 하지 않는다
        self._disk = threading.Lock()                       # 상태 파일 (S01 은 절대 얻지 않는다)
        self._claiming = threading.Lock()
        self._rx = threading.Lock()                         # 소켓에서 꺼낸 알림이 빠짐없이 _events 에 들어가게
        # 승인 권한
        self._sock: socket.socket | None = None
        self._peer = _udp()                                 # 권한을 가진 프로세스로 알리는 소켓 (연결만 정해 둔다)
        if self._peer is not None:
            self._peer.connect(("127.0.0.1", _port(key)))
        self._asked = 0
        self._claimed_at: float | None = None
        self.claim_error: str | None = None
        self._gen = ""
        self._closed = False
        # 메모리 상태 (_mem)
        self._sends: deque = deque(maxlen=_KEEP_SENDS)      # (단조 시각, 등급)
        self._cooldown, self._cooldown_mono = 0.0, -math.inf
        self._grant: tuple | None = None                    # (세대, 벽시계 시작, 벽시계 끝, 단조 끝)
        self._slot: tuple | None = None                     # 응답을 기다리는 SHADOW 의 (스레드, 번호)
        self._mine = threading.local()
        self._foreign_s01 = self._unknown_at = -math.inf
        self._user_last: float | None = None
        self._user_gaps: deque = deque(maxlen=_KEEP_GAPS)
        self._sent: Counter = Counter()
        self._http_429 = self._odd_429 = 0
        self._procs: dict = {}
        self._damaged: dict | None = None
        self._stats: dict[int, dict] = {}
        # 파일
        self._loaded = False
        self._last_raw: bytes | None = None
        self._save_queued = False
        self._silent_until = -math.inf
        self._logged_at = _mono()

    # ── 승인 권한 ────────────────────────────────────────────
    @property
    def authority(self) -> bool:
        return self._sock is not None and not self._closed

    def claim(self) -> bool:
        """승인 권한을 얻는다 (이미 있으면 그대로). S01 tick 이 끝난 뒤 뒤쪽 스레드가 부른다. 다른 프로세스가 갖고 있으면 False."""
        if self.authority or self._closed:
            return self.authority
        with self._claiming:                                 # 메모리와 bind 뿐이라 오래 쥐지 않는다
            if self.authority:
                return True
            s = _udp()
            try:
                if s is None:
                    raise OSError("소켓을 만들 수 없습니다")
                try:
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
                except OSError:
                    pass
                s.bind(("127.0.0.1", _port(self.key)))       # SO_REUSEADDR·REUSEPORT 를 쓰지 않는다: 점유는 하나다
            except OSError as exc:
                if s is not None:
                    s.close()
                if self.claim_error is None:
                    log.warning("[호출 승인기] 승인 권한을 얻지 못했습니다 (SHADOW 차단): %s", exc)
                self.claim_error = f"승인 권한을 얻지 못했습니다: 다른 프로세스가 갖고 있거나 포트를 쓸 수 없습니다 ({type(exc).__name__})."
                return False
            self._gen = f"{os.getpid()}-{int(_now() * 1000)}"
            self._claimed_at, self.claim_error, self._sock = _mono(), None, s
        threading.Thread(target=self._listen, name="kiwoom-gate-rx", daemon=True).start()
        return True

    def close(self) -> None:
        """승인 권한을 내놓는다 (시험용. 운영에서는 프로세스가 끝날 때 커널이 푼다)."""
        with self._rx, self._mem:
            self._closed, self._grant = True, None
            for s in (self._sock, self._peer):
                if s is not None:
                    s.close()

    # ── 다른 프로세스와의 알림 ─────────────────────────────────
    def _listen(self) -> None:
        while not self._closed:
            try:
                if _readable(self._sock, 1.0):
                    self._receive()
            except (OSError, ValueError):
                if not self._closed:
                    self._events.append(("unknown", _mono()))
                    _REAL_SLEEP(1.0)

    def _receive(self) -> None:
        """커널에 도착해 있는 알림을 모두 옮긴다. 돌아왔을 때 그 전에 도착한 알림은 모두 _events 에 있다."""
        replies = []
        with self._rx:
            if not self.authority:
                return
            n = 0
            while n < _RX_LIMIT:
                try:
                    raw, addr = self._sock.recvfrom(_DATAGRAM)
                except BlockingIOError:
                    break
                except ConnectionError:                      # 앞서 답을 받을 상대가 사라졌다
                    n += 1
                    continue
                n += 1
                make = self._heard(raw)
                if make:
                    replies.append((make, addr))
            if n > _RX_SUSPECT:                              # 수신 버퍼가 넘쳐 못 받은 알림이 있을 수 있다
                self._events.append(("unknown", _mono()))
        for make, addr in replies:
            try:
                self._sock.sendto(json.dumps(make()).encode(), addr)
            except (OSError, ValueError):
                pass

    def _heard(self, raw: bytes):
        """알림 하나. 허가를 주거나 차단을 푸는 알림은 없다. 답이 필요하면 답을 만드는 함수."""
        now = _mono()
        try:
            m = json.loads(raw)
            if m["k"] != self.key:
                raise ValueError("다른 키")
            op, who = m["op"], (int(m["pid"]), str(m["prog"])[:24])
            if op == "send":
                self._events.append(("send", now, int(m["lv"]), who))
            elif op == "429":
                self._events.append(self._limit_event(now, float(m["until"])))
            elif op == "turn":
                return lambda: {"id": m.get("id"), "go": self._turn(who=who)}
            elif op == "status":
                return lambda: {"id": m.get("id"), **self._snapshot()}
            else:
                raise ValueError("모르는 알림")
        except (ValueError, KeyError, TypeError, OverflowError):
            self._events.append(("unknown", now))
        return None

    def _tell(self, op: str, **kw) -> bool:
        """승인 권한을 가진 프로세스에 알린다. 기다리지 않는다. 받을 곳이 없으면 False (그때는 SHADOW 를 보낼 수 있는 곳도 없다)."""
        data = json.dumps({"k": self.key, "op": op, "pid": os.getpid(), "prog": _program(), **kw}).encode()
        for _ in range(2):                                   # 앞선 알림의 '받는 곳 없음' 오류가 이번 전송에서 보고될 수 있다
            try:
                if self._peer is None:
                    return False
                self._peer.send(data)
                return True
            except ConnectionError:
                continue
            except OSError:
                return False
        return False

    def _ask(self, op: str, timeout: float = ASK_TIMEOUT_SEC, **kw):
        """묻고 답을 기다린다 (P2 조회와 상태 확인 전용). 받을 곳이 없으면 None, 답이 없으면 TimeoutError."""
        deadline = time.perf_counter() + timeout
        if not self._rx.acquire(timeout=timeout):            # 여러 스레드가 차례로 기다려도 각자의 상한을 넘지 않게
            raise TimeoutError("앞선 질문이 끝나지 않았습니다")
        try:
            self._asked += 1
            if not self._tell(op, id=self._asked, **kw):
                return None
            while True:
                left = deadline - time.perf_counter()
                if left <= 0:
                    raise TimeoutError("승인 권한을 가진 프로세스가 답하지 않습니다")
                if _readable(self._peer, left):
                    try:
                        answer = json.loads(self._peer.recv(1 << 16))
                        if answer.pop("id", None) == self._asked:    # 앞서 포기한 질문의 늦은 답은 버린다
                            return answer
                    except ConnectionError:
                        return None
                    except BlockingIOError:
                        continue
        finally:
            self._rx.release()

    # ── 메모리 상태 ───────────────────────────────────────────
    def _fold(self) -> None:
        """쌓인 일을 메모리 상태에 반영한다 (_mem 안에서)."""
        if len(self._events) >= _EVENTS_MAX:
            self._unknown_at = _mono()
        while True:
            try:
                e = self._events.popleft()
            except IndexError:
                return
            kind, at = e[0], e[1]
            if kind == "send":
                self._record(at, e[2], e[3])
            elif kind == "429":
                self._note_429(at, e[2], e[3])
            elif kind == "done":
                _, _, level, latency, waited, status = e
                s = self._stat(level)
                s["calls"] += 1
                s["latency"].append(latency)
                s["waited"].append(waited)
                s["errors"] += status is None
                s["http_429"] += status == 429
            else:
                self._unknown_at = max(self._unknown_at, at)

    def _record(self, at: float, level: int, who=None) -> None:
        self._sends.append((at, level))
        self._sent[f"P{level}"] += 1
        pid, program = who or (os.getpid(), _program())
        self._procs[str(pid)] = [program, round(_now(), 3)]
        if len(self._procs) > _KEEP_PROCS:
            self._procs = dict(sorted(self._procs.items(), key=lambda kv: -kv[1][1])[:_KEEP_PROCS])
        if who is not None and level < P2:
            self._foreign_s01, self._grant = max(self._foreign_s01, at), None
        if level == P2:
            gap = at - self._user_last if self._user_last is not None else 0.0
            if gap > USER_ABSENT_SEC:
                self._user_gaps.clear()                      # 자리를 비웠다 돌아왔다: 앞선 간격은 근거가 아니다
            elif gap > USER_BURST_SEC:
                self._user_gaps.append(gap)
            self._user_last = at

    @staticmethod
    def _limit_event(at: float, until: float) -> tuple:
        """429 하나. 남은 시간은 관측한 지금 잰다: 집계하기 전에 벽시계가 바뀌어도 쿨다운이 줄지 않는다."""
        if not math.isfinite(until):
            raise ValueError("시각이 아니다")
        return "429", at, until, at + min(max(0.0, until - _now()), RETRY_AFTER_MAX_SEC)

    def _note_429(self, at: float, until: float, until_mono: float) -> None:
        self._cooldown = max(self._cooldown, min(until, _now() + RETRY_AFTER_MAX_SEC))
        self._cooldown_mono = max(self._cooldown_mono, until_mono)
        self._http_429 += 1
        self._odd_429 += sum(at - WINDOW_SEC < s <= at for s, _ in self._sends) <= UNEXPLAINED_429_MAX

    def _recent(self, now: float) -> list:
        return [s for s in self._sends if s[0] > now - WINDOW_SEC]

    def _stat(self, level: int) -> dict:
        return self._stats.setdefault(level, {"calls": 0, "errors": 0, "http_429": 0, "overrun": 0,
                                              "latency": deque(maxlen=512), "waited": deque(maxlen=512)})

    # ── P0~P2 ────────────────────────────────────────────────
    def before_send(self, level: int, api_id: str) -> Ticket:
        """전송 직전 기록. 예외를 내지 않는다. 대기는 P2 조회에만 있다 (_wait_turn)."""
        entered = _mono()
        try:
            if level == P2 and not str(api_id).startswith(_NEVER_WAIT):
                self._wait_turn(entered)
            else:
                self._note_send(level)
        except Exception:
            self._events.append(("send", _mono(), level, None))
        started = _mono()
        return Ticket(level, started, started - entered)

    def _note_send(self, level: int) -> None:
        """메모리에 덧붙이기만 한다 (deque.append 는 잠금 없이 원자적이다)."""
        self._events.append(("send", _mono(), level, None))
        if not self.authority:
            self._tell("send", lv=level)

    def _wait_turn(self, entered: float) -> None:
        """P2 조회. 직전 SHADOW 1건 때문에 자체 상한이 차면 그 1건이 1초 창에서 빠질 때까지 기다린다: SHADOW 가 사용자 조회에
        429 를 더하지 않게. S01 과 겹칠 때 기다리는 것은 KIWOOM_GATE_P2_PACING=ON 일 때만이다."""
        while True:
            left = P2_MAX_WAIT_SEC - (_mono() - entered)
            last = left <= P2_POLL_SEC / 2
            if self.authority:
                go = self._turn(last)
            else:
                go = self._remote_turn(last, left)
            if go:
                if last:
                    with self._mem:
                        self._stat(P2)["overrun"] += 1
                return
            _sleep(max(0.0, min(P2_POLL_SEC, P2_MAX_WAIT_SEC - (_mono() - entered))))

    def _remote_turn(self, last: bool, left: float) -> bool:
        """승인 권한이 다른 프로세스에 있다. 묻고, 답이 없으면 그대로 보낸다."""
        now = _mono()
        if now >= self._silent_until and not last:
            try:
                answer = self._ask("turn", timeout=min(ASK_TIMEOUT_SEC, left))
                if answer is not None:
                    if answer.get("go"):
                        self._events.append(("send", _mono(), P2, None))
                    return bool(answer.get("go"))
            except (TimeoutError, OSError, ValueError, AttributeError):
                self._silent_until = _mono() + SILENT_SEC
        self._note_send(P2)
        return True

    def _turn(self, last: bool = False, who=None) -> bool:
        """지금 P2 조회를 보내도 되면 기록하고 True."""
        pacing = p2_pacing()
        with self._mem:
            self._fold()
            now = _mono()
            recent = self._recent(now)
            rivals = {lv for _, lv in recent if lv != P2}
            if not pacing and rivals != {P3}:
                rivals = set()
            reserved = max((RESERVED.get(lv, 0) for lv in rivals), default=0)
            if last or not rivals or len(recent) < SOFT_CAP - reserved:
                self._record(now, P2, who)
                return True
            return False

    def after_send(self, ticket: Ticket, status, retry_after=None) -> None:
        """응답(또는 전송 오류면 status=None) 뒤 집계. 예외를 내지 않고 기다리지 않는다."""
        try:
            now = _mono()
            self._events.append(("done", now, ticket.level, now - ticket.started, ticket.waited, status))
            if status == 429:
                self.limited(retry_after)
        except Exception:
            self._events.append(("unknown", _mono()))

    def limited(self, retry_after=None) -> None:
        """호출 한도 초과를 관측했다: 최소 COOLDOWN_429_SEC, 유효한 Retry-After 가 더 길면 그때까지 SHADOW 를 쉬게 한다."""
        now = _now()
        until = max(now + COOLDOWN_429_SEC, _retry_after(retry_after, now))
        self._events.append(self._limit_event(_mono(), until))
        if not self.authority:
            self._tell("429", until=until)
        elif not self._save_queued:
            self._save_queued = True
            if not in_background(self._save_quietly):
                self._save_queued = False

    # ── P3 ───────────────────────────────────────────────────
    def admit_shadow(self, api_id: str) -> None:
        """SHADOW 전송 직전 최종 승인. 통과하면 SHADOW 자리를 쥔다: 응답이 끝나면 반드시 release_shadow()."""
        if os.getenv(ENV_EXCLUSIVE, "").strip().lower() != self.app_fingerprint:
            raise ShadowRefused(f"이 App Key 를 승인기 밖에서 쓰는 곳이 없다는 확인({ENV_EXCLUSIVE})이 없습니다.")
        try:
            self._decide(take=False)
            self._save()                                     # 기록할 수 없으면 보내지 않는다 (429 가 재시작 뒤 사라진다)
            self._receive()
            self._decide(take=True)
        except ShadowRefused:
            raise
        except (OSError, _Busy) as exc:
            raise ShadowRefused(f"호출 기록을 남길 수 없습니다: {type(exc).__name__}") from exc
        except Exception as exc:
            log.warning("[호출 승인기] 내부 오류로 SHADOW 를 보내지 않습니다", exc_info=True)
            raise ShadowRefused(f"승인기 내부 오류: {type(exc).__name__}") from exc

    def _decide(self, take: bool) -> None:
        with self._mem:
            self._fold()
            reason, retry_in = self._shadow_reason()
            if not reason and take:
                now = _mono()
                self._slot = self._mine.slot = (threading.get_ident(), now)
                if self._grant_alive():                      # 자리를 쥔 뒤 한 번 더: 그 사이 S01 tick 이 시작됐으면 내놓는다
                    self._record(now, P3)
                else:
                    self._slot = self._mine.slot = None
                    reason = "S01 의 허가 시간이 아닙니다."
        if reason:
            raise ShadowRefused(reason, retry_in)

    def _grant_alive(self) -> bool:
        g, now = self._grant, _now()
        return bool(g and not _S01.running and g[0] == _S01.epoch and g[1] <= now < g[2] and _mono() < g[3])

    def _shadow_reason(self) -> tuple[str | None, float | None]:
        now = _mono()
        if self._slot is not None:
            return "먼저 보낸 SHADOW 요청이 아직 끝나지 않았습니다 (동시 1건).", None
        if self._damaged:
            return "승인기 공유 상태가 손상되어 확인이 필요합니다 (clear-damage).", None
        left = max(self._cooldown - _now(), self._cooldown_mono - now)
        if left > 0:
            return f"같은 App Key 의 429 쿨다운 중입니다 ({int(left) + 1}초 남음).", None
        if not self.authority:
            return self.claim_error or "이 프로세스에 승인 권한이 없어 S01 의 허가를 확인할 수 없습니다.", None
        if now - self._foreign_s01 < FOREIGN_S01_SEC:
            return "다른 프로세스가 S01 호출을 하고 있어 S01 의 허가를 확인할 수 없습니다.", None
        if now - self._unknown_at < UNKNOWN_HOLD_SEC:
            return "놓쳤거나 해석하지 못한 호출 알림이 있어 호출 기록을 확인할 수 없습니다.", None
        if now - self._claimed_at < START_HOLD_SEC:
            return "승인 권한을 얻은 직후라 앞선 호출을 확인할 수 없습니다.", None
        if not self._grant_alive():
            return "S01 의 허가 시간이 아닙니다.", None
        why = self._user_reason(now)
        if why:
            return why, None
        recent = [at for at, _ in self._recent(now)]
        if recent:
            return "같은 App Key 의 다른 호출 직후입니다.", min(WINDOW_SEC, max(recent) + WINDOW_SEC - now + 0.002)
        return None, None

    def _user_reason(self, now: float) -> str | None:
        """화면을 쓰는 사람이 있을 때의 양보. SHADOW 1건 뒤 1초 안에 화면 조회 묶음이 시작되면 429 를 받거나(막으려면) 늦춰야 하고,
        늦춰진 묶음은 그 뒤의 조회 시각까지 밀어 S01 과 겹치는 자리를 바꾼다. 시작 시각은 미리 알 수 없으므로 최근 관측한 가장
        짧은 묶음 간격의 앞 절반에만 보낸다. 관측이 없으면 USER_ABSENT_SEC 동안 조회가 없을 때까지 보내지 않는다."""
        quiet = now - (self._user_last if self._user_last is not None else self._claimed_at)
        if quiet >= USER_ABSENT_SEC:
            return None
        if self._user_last is not None and self._user_gaps and 0 <= quiet + WINDOW_SEC <= min(self._user_gaps) / 2:
            return None
        return "화면 조회가 곧 이어질 수 있는 시간입니다."

    def release_shadow(self) -> None:
        """이 스레드가 쥔 자리를 푼다. 쥔 것이 없으면(거부됐거나 다른 스레드의 자리) 아무 일도 하지 않는다."""
        mine, self._mine.slot = getattr(self._mine, "slot", None), None
        if mine is not None:
            with self._mem:
                if self._slot == mine:
                    self._slot = None

    def grant_shadow(self, until: float, epoch: int | None = None) -> bool:
        """S01 이 자기 일이 없는 동안의 허가 시간을 준다. 파일을 읽고 쓰므로 S01 스레드에서 부르지 않는다 (runner 는 뒤쪽 작업으로
        부른다). epoch 가 지금 세대가 아니면(그 사이 tick 이 시작됐으면) 주지 않는다."""
        epoch = _S01.epoch if epoch is None else epoch
        if not self.keep():
            return False
        with self._mem:
            if epoch != _S01.epoch:
                return False
            now = _now()
            until = min(float(until), now + GRANT_MAX_SEC)
            self._grant = (epoch, now, until, _mono() + (until - now))
            return True

    def revoke_shadow(self) -> None:
        """허가를 없앤다. 메모리 값 하나라 실패하거나 기다리지 않는다 (S01 tick 시작은 s01_started 로 모든 허가를 무효로 만든다)."""
        self._grant = None

    # ── 상태 파일 (S01 스레드에서 부르지 않는다) ──────────────────
    def keep(self) -> bool:
        """정기 작업: 권한 확보, 알림 수거, 저장, 요약 기록. 승인 권한이 있고 저장까지 됐으면 True."""
        if not self.claim():
            return False
        try:
            self._receive()
            self._save()
        except (OSError, _Busy) as exc:
            self.revoke_shadow()
            log.warning("[호출 승인기] 상태를 저장하지 못해 SHADOW 를 차단합니다: %s", type(exc).__name__)
            return False
        self._log_summary()
        return True

    def _save_quietly(self) -> None:
        self._save_queued = False
        try:
            self._save()
        except (OSError, _Busy) as exc:
            log.warning("[호출 승인기] 429 기록을 저장하지 못했습니다 (SHADOW 는 메모리 기준으로 쉽니다): %s", type(exc).__name__)

    def _save(self) -> None:
        """파일을 확인하고 메모리 상태를 쓴다. 승인 권한을 가진 프로세스만 쓴다."""
        if not self.authority:
            return
        if not self._disk.acquire(timeout=DISK_WAIT_SEC):
            raise _Busy("다른 저장이 끝나지 않았습니다")
        try:
            raw = self._read_raw()
            found, why = _parse(raw)
            if why and not self._damaged:
                log.error("[호출 승인기] 상태 파일이 손상되어 SHADOW 를 차단합니다 (%s): %s", self.key[-8:], why)
            with self._mem:
                self._fold()
                if why:
                    self._damaged = self._damaged or {"at": round(_now(), 3), "why": why}
                elif raw != self._last_raw or not self._loaded:
                    # 처음 읽었거나, 우리가 마지막으로 쓴 내용이 아니다 (삭제·교체·운영자의 clear-damage)
                    self._merge(found or _fresh())
                    if self._loaded:
                        self._grant = None
                doc = self._document()
            self._write_raw(_pack(doc))
            self._loaded = True
        finally:
            self._disk.release()

    def _merge(self, found: dict) -> None:
        now = _now()
        until = min(float(found["cooldown"]), now + RETRY_AFTER_MAX_SEC)
        self._cooldown = max(self._cooldown, until)
        self._cooldown_mono = max(self._cooldown_mono, _mono() + max(0.0, until - now))
        if not self._loaded:
            self._sent.update(found["sent"])
            self._http_429 += found["http_429"]
            self._odd_429 += found["odd_429"]
            self._procs = {**found["procs"], **self._procs}
            self._damaged = found["damaged"] or self._damaged
        elif found["gen"] == _CLEARED:                       # 파일이 사라지거나 옛것으로 바뀐 것은 해제가 아니다
            self._damaged = None

    def _document(self) -> dict:
        return {"gen": self._gen, "saved": round(_now(), 3), "cooldown": self._cooldown, "damaged": self._damaged,
                "sent": dict(self._sent), "http_429": self._http_429, "odd_429": self._odd_429, "procs": self._procs}

    def _read_raw(self) -> bytes | None:
        try:
            fd = os.open(self._state, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except FileNotFoundError:
            return None
        try:
            return os.pread(fd, _BLOCK + 1, 0)
        finally:
            os.close(fd)

    def _write_raw(self, data: bytes) -> None:
        try:
            fd = os.open(self._state, os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except FileNotFoundError:                            # 처음 만들 때는 완성된 파일을 옮겨 놓는다 (빈 파일이 남지 않게)
            self._state.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            tmp = f"{self._state}.{os.getpid()}.new"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            try:
                _pwrite(fd, data)
            finally:
                os.close(fd)
            os.replace(tmp, self._state)
        else:
            try:
                _pwrite(fd, data)
                if os.fstat(fd).st_size != _BLOCK:
                    os.ftruncate(fd, _BLOCK)
            finally:
                os.close(fd)
        self._last_raw = data

    # ── 확인 ─────────────────────────────────────────────────
    def metrics(self) -> dict:
        """이 프로세스의 등급별 호출 수·지연·승인기 대기 (최근 512건 분위수)."""
        with self._mem:
            self._fold()
            return {f"P{lv}": {**{k: s[k] for k in ("calls", "errors", "http_429", "overrun")},
                               "latency": _dist(s["latency"]), "waited": _dist(s["waited"])}
                    for lv, s in sorted(self._stats.items())}

    def _log_summary(self) -> None:
        if _mono() - self._logged_at >= LOG_EVERY_SEC:
            self._logged_at = _mono()
            log.info("[호출 승인기] %s %s", self.key[-8:], json.dumps(self.metrics()))

    def _snapshot(self) -> dict:
        with self._mem:
            self._fold()
            return {**self._document(), "authority": self.authority,
                    "grant": [round(t, 3) for t in self._grant[1:3]] if self._grant_alive() else None}

    def status(self) -> dict:
        """상태 요약 (읽기만 한다). 승인 권한이 다른 프로세스에 있으면 물어보고, 아무 데도 없으면 마지막 파일을 본다."""
        state = None
        if self.authority:
            state = self._snapshot()
        else:
            try:
                state = self._ask("status", timeout=1.0)
            except (TimeoutError, ValueError):
                state = None
        found, why = _parse(self._read_raw())
        if state is None:
            state = {**self._snapshot(), "authority": False}
            if found and not self._loaded:
                state = {**state, **{k: found[k] for k in ("gen", "saved", "damaged")},
                         "cooldown": max(state["cooldown"], found["cooldown"]),
                         "sent": dict(Counter(found["sent"]) + Counter(state["sent"])),
                         "http_429": state["http_429"] + found["http_429"], "odd_429": state["odd_429"] + found["odd_429"],
                         "procs": {**found["procs"], **state["procs"]}}
        return {"key": self.key, "authority": state["gen"] if state["authority"] else None, "sent": state["sent"],
                "http_429": state["http_429"], "unexplained_429": state["odd_429"],
                "cooldown_until": state["cooldown"] or None, "grant": state["grant"],
                "damaged": state["damaged"] or ({"at": None, "why": why} if why else None),
                "saved_at": state["saved"] or None,
                "processes": [{"pid": int(pid), "program": name, "last_at": at} for pid, (name, at) in state["procs"].items()]}

    def clear_damage(self) -> None:
        """운영자가 확인한 뒤 손상 표시를 지운다. 파일만 고친다: 승인 권한을 가진 프로세스가 다음 저장 때 읽어 반영한다
        (네트워크로는 풀 수 없다). 허가는 S01 이 다시 준다."""
        if not self._disk.acquire(timeout=DISK_WAIT_SEC):
            raise _Busy("다른 저장이 끝나지 않았습니다")
        try:
            found, _ = _parse(self._read_raw())
            with self._mem:
                doc = self._document() if self.authority else {**_fresh(), **(found or {})}
                self._damaged = self._grant = doc["damaged"] = None
                doc["gen"] = _CLEARED
            self._write_raw(_pack(doc))
        finally:
            self._disk.release()


class _Busy(Exception):
    """상태 파일을 다른 스레드가 쓰고 있다."""


_REAL_SLEEP = time.sleep
_CLEARED = "cleared"


def _udp() -> socket.socket | None:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setblocking(False)
        return s
    except OSError:
        return None


def _readable(sock: socket.socket, sec: float) -> bool:
    """select.select 는 fd 번호가 1024 를 넘으면 쓸 수 없다."""
    p = select.poll()
    p.register(sock, select.POLLIN)
    return bool(p.poll(max(0.0, sec) * 1000))


def _pack(doc: dict) -> bytes:
    body = json.dumps(doc, ensure_ascii=True, separators=(",", ":")).encode().ljust(_BLOCK - _DIGEST)
    if len(body) != _BLOCK - _DIGEST:
        raise OSError("승인기 상태가 한 블록을 넘습니다")
    return hashlib.sha256(body).hexdigest()[:_DIGEST].encode() + body


def _parse(raw: bytes | None) -> tuple[dict | None, str | None]:
    """(내용, 손상 사유). 파일이 없으면 (None, None)."""
    if raw is None:
        return None, None
    try:
        digest, body = raw[:_DIGEST], raw[_DIGEST:]
        if len(raw) != _BLOCK or hashlib.sha256(body).hexdigest()[:_DIGEST].encode() != digest:
            return None, "체크섬 불일치"
        doc = json.loads(body)
        return (doc, None) if set(doc) == set(_fresh()) else (None, "형식 불일치")
    except ValueError:
        return None, "해석 불가"


def _pwrite(fd: int, data: bytes) -> None:
    if os.pwrite(fd, data, 0) != len(data):
        raise OSError("승인기 상태를 끝까지 쓰지 못했습니다")


def _dist(values) -> dict:
    v = sorted(values)
    if not v:
        return {}
    return {**{name: round(v[min(len(v) - 1, math.ceil(q * len(v)) - 1)], 4)
               for name, q in (("p50", .5), ("p95", .95), ("p99", .99))}, "max": round(v[-1], 4)}


# ── 연결 ─────────────────────────────────────────────────────
_GATES: dict[str, CallGate] = {}
_GATES_LOCK = threading.Lock()
_INHERITED: list = []


def _after_fork() -> None:
    """fork 로 생긴 자식은 승인 권한·허가·자리를 물려받지 않는다. 물려받은 소켓은 닫지 않는다: 부모가 죽어도 자식이 부모의 연결을
    쥐고 있을 수 있는 동안에는 새 프로세스가 권한을 얻지 못하게 한다."""
    global _GATES, _GATES_LOCK, _JOBS, _WORKER
    _INHERITED.extend(_GATES.values())
    _GATES, _GATES_LOCK, _JOBS, _WORKER = {}, threading.Lock(), queue.SimpleQueue(), None
    for gate in _INHERITED:
        gate._closed = True
        gate._mem, gate._disk, gate._rx, gate._claiming = (threading.Lock() for _ in range(4))    # 부모가 쥔 채 복제됐을 수 있다
    _S01.epoch, _S01.running = _S01.epoch + 1, False


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)


def enabled() -> bool:
    """기본 꺼짐: P0~P2 는 승인기가 없던 때와 똑같이 보내고 SHADOW 는 차단된다."""
    return os.getenv(ENV_SWITCH, "").strip().upper() == "ON"


def p2_pacing() -> bool:
    """P2 조회를 S01 과 겹칠 때 늦출지. 모의에서 S01 의 429 는 약 4분의 1로 줄지만, S01 주문 시각이 한 tick 밀린 사례도 나와
    (설계 문서 2.2) 기본은 끈다. 끄면 P2 는 S01 과 겹쳐도 바로 보낸다."""
    return os.getenv(ENV_PACING, "").strip().upper() == "ON"


def gate_for(config) -> CallGate | None:
    """이 설정(모드·App Key)의 승인기. 프로세스에 하나다. KIWOOM_CALL_GATE=ON 이 아니면 None. 파일을 건드리지 않는다."""
    if not enabled():
        return None
    directory = os.path.expanduser(os.getenv(ENV_DIR, "").strip() or str(DEFAULT_DIR))
    fp = fingerprint(config.app_key)
    key = f"{config.mode}-{fp}"
    gate = _GATES.get(key)
    if gate is not None and gate.directory == directory and not gate._closed:
        return gate
    with _GATES_LOCK:
        gate = _GATES.get(key)
        if gate is None or gate.directory != directory or gate._closed:
            if gate is not None:
                gate.close()                                 # 폴더 설정이 바뀌어도 한 프로세스에 둘이 되지 않게
            gate = _GATES[key] = CallGate(key, directory, fp)
        return gate


class _ClosedGate:
    def admit_shadow(self, api_id):
        raise ShadowRefused(f"공통 호출 승인기가 꺼져 있습니다 ({ENV_SWITCH}=ON 이 아님).")

    def release_shadow(self):
        pass

    def after_send(self, *a, **k):
        pass

    def limited(self, *a, **k):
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
    if gate.claim_error:
        out["authority"] = gate.claim_error
    try:
        if gate.status()["damaged"]:
            out["damaged"] = "승인기 공유 상태가 손상됐습니다. 원인을 확인한 뒤 clear-damage 로 풀어야 합니다."
    except OSError as exc:
        out["unreadable"] = f"승인기 공유 상태를 읽을 수 없습니다 ({type(exc).__name__})."
    return out


def limit_in_body(response) -> bool:
    """HTTP 200 본문이 호출 한도 초과를 말하는지 (이미 받은 본문만 본다)."""
    try:
        content = response._content
        return (response.status_code == 200 and isinstance(content, bytes) and len(content) < 4096
                and bool(_LIMIT_BODY.search(content.decode("utf-8", "replace"))))
    except Exception:
        return False


class _GateAdapter(HTTPAdapter):
    """실제 전송 직전에 기록한다. 재시도 설정은 requests 기본(0회) 그대로다."""

    def __init__(self, config):
        self._config = config
        super().__init__()

    def gate(self) -> CallGate | None:
        try:
            return gate_for(self._config)
        except Exception:
            return None

    def send(self, request, *args, **kw):
        gate = self.gate()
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
        self._gate_adapter = _GateAdapter(config)
        self.mount("https://", self._gate_adapter)
        self.mount("http://", _GateAdapter(config))

    def send(self, request, **kw):
        response = super().send(request, **kw)               # 본문까지 받은 뒤 돌아온다 (stream 아님)
        if enabled() and limit_in_body(response):
            gate = self._gate_adapter.gate()
            if gate is not None:
                gate.limited(response.headers.get("Retry-After"))
        return response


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
