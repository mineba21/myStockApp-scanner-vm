"""G7 일회성 검증용: 자동 손절이 이미 받은 usa20101 응답에서 원본 시세 필드 6개만 기록한다.

목적: `USA20101_QUOTE_TIME` 계약 근거 (cur_prc 부호 의미, dt/bid_tm 분 단위 갱신, 수신 시각과의 차이).
- 증권사 추가 호출·토큰 발급 없음. LiveStopSellBroker._quote_once 가 받은 응답 dict 를 읽기만 한다.
- 기본 꺼짐. AUTO_STOP_US_QUOTE_CAPTURE_UNTIL(ISO 시각, 오프셋 없으면 KST)이 미래일 때만 기록하고,
  그 시각이 지나면 재시작 없이 멈춘다.
- 기록 항목: 종목·거래소, cur_prc·pred_pre_sig·pred_pre·base_pric·dt·bid_tm(형식 검증을 통과한 응답 문자열
  그대로), 수신 시각, parse_ok(시세 해석 성공 여부일 뿐 정규장·신선도 판정이 아님), unverified(누락·형식 불일치
  필드 이름). 형식이 틀린 값·복합값·32자 초과 값은 기록하지 않고 unverified 로만 남긴다. 호가 단계·토큰·계좌·헤더는
  쓰지 않는다. 요청과 응답의 종목·거래소가 다르면 쓰지 않는다.
- 양: 종목별로 증권사 시각(dt, bid_tm)이 바뀌었거나 직전 기록 후 60초가 지났을 때 한 줄. 같은 시각 안에서는
  최초 음수 현재가 표본, 그리고 직전 기록이 불완전(누락·해석 실패)했을 때 최초 완비 표본만 추가로 쓴다.
  파일 전체 MAX_LINES 줄, MAX_FILE_BYTES 상한 (재시작 후에도 파일에서 센다).
- 파일 안전: 저널(SCANNER_ORDER_JOURNAL_PATH)과 같은 폴더의 CAPTURE_FILENAME. O_NOFOLLOW·O_NONBLOCK 으로 한 번
  열고, 같은 fd 의 fstat 로 일반 파일·현재 사용자 소유·하드링크 1개를 확인한 뒤에만 권한(600)·계수·append 한다.
  아니면 그 표본을 생략한다. 공통 lock 은 비차단으로 잡고 못 잡으면 그 표본을 생략한다.
- 어떤 오류도 밖으로 내보내지 않는다: 시세 판단·손절·매도 로직의 결과는 기록 여부와 무관하다.
  (일반 로컬 파일 쓰기는 동기식이다. O_NONBLOCK 이 디스크 지연까지 없애지는 않는다.)
검증 기록이 끝나면 env 를 지우고, 이 모듈과 호출 1곳(brokers.py)을 제거한다 (docs/auto_stop_sell.md).
"""
from __future__ import annotations

import json
import os
import re
import stat
import threading
import time
from datetime import datetime
from zoneinfo import ZoneInfo

ENV_UNTIL = "AUTO_STOP_US_QUOTE_CAPTURE_UNTIL"
CAPTURE_FILENAME = "g7_usa20101_capture.jsonl"
FIELDS = ("cur_prc", "pred_pre_sig", "pred_pre", "base_pric", "dt", "bid_tm")
MIN_INTERVAL_SEC = 60.0
MAX_LINES = 5000
MAX_LINE_BYTES = 512
MAX_FILE_BYTES = MAX_LINES * MAX_LINE_BYTES
MAX_VALUE_LEN = 32
KST = ZoneInfo("Asia/Seoul")

_NUM = re.compile(r"[+-]?[0-9][0-9,]*(?:\.[0-9]+)?")
_PATTERNS = {
    "cur_prc": _NUM, "pred_pre": _NUM, "base_pric": _NUM,
    "pred_pre_sig": re.compile(r"[0-9]{1,2}"),
    "dt": re.compile(r"[0-9]{8}"),
    "bid_tm": re.compile(r"[0-9]{1,2}:?[0-9]{2}(?::?[0-9]{2})?"),
}

_lock = threading.Lock()
_state: dict[tuple[str, str], dict] = {}
_lines: dict[tuple[int, int], int] = {}      # (st_dev, st_ino) → 줄 수 (재시작 후 첫 기록 때 파일에서 센다)


def capture_until(now: float | None = None) -> float | None:
    """기록 종료 시각(epoch). 꺼져 있거나 형식이 틀렸거나 이미 지났으면 None."""
    raw = os.getenv(ENV_UNTIL, "").strip()
    if not raw:
        return None
    try:
        until = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if until.tzinfo is None:
        until = until.replace(tzinfo=KST)
    ts = until.timestamp()
    return ts if ts > (time.time() if now is None else now) else None


def capture_path() -> str | None:
    journal = os.getenv("SCANNER_ORDER_JOURNAL_PATH", "").strip()
    if not journal:
        return None
    return os.path.join(os.path.dirname(os.path.abspath(journal)), CAPTURE_FILENAME)


def _value(raw: dict, key: str) -> str | None:
    """형식을 통과한 원본 문자열, 아니면 None (누락·복합값·초과 길이·형식 불일치는 원본으로 인정하지 않는다)."""
    v = raw.get(key)
    if isinstance(v, bool) or not isinstance(v, (str, int, float)):
        return None
    s = v if isinstance(v, str) else str(v)
    if len(s) > MAX_VALUE_LEN or not _PATTERNS[key].fullmatch(s):
        return None
    return s


def capture_quote(raw, ticker: str, exchange: str, received_at, parse_ok: bool) -> bool:
    """조건이 맞으면 한 줄을 쓴다. 완전히 쓰면 True. 예외는 절대 내보내지 않는다."""
    try:
        return _capture(raw, ticker, exchange, received_at, parse_ok)
    except Exception:
        return False


def _decide(st, minute, received_at, neg, complete) -> bool:
    if st is None or st["minute"] != minute or received_at - st["at"] >= MIN_INTERVAL_SEC:
        return True
    if neg and not st["neg"]:
        return True                       # 같은 시각의 최초 음수 현재가
    return complete and not st["complete"]  # 직전 기록이 불완전 → 최초 완비(복구) 표본


def _capture(raw, ticker, exchange, received_at, parse_ok) -> bool:
    if received_at is None or capture_until(received_at) is None or not isinstance(raw, dict):
        return False
    path = capture_path()
    if path is None:
        return False
    ticker, exchange = str(ticker).strip().upper(), str(exchange).strip().upper()
    if (str(raw.get("stk_cd") or "").strip().upper() != ticker
            or str(raw.get("stex_tp") or "").strip().upper() != exchange):
        return False
    values = {k: _value(raw, k) for k in FIELDS}
    unverified = [k for k in FIELDS if values[k] is None]
    complete = bool(parse_ok) and not unverified
    neg = values["cur_prc"] is not None and values["cur_prc"].startswith("-")
    key, minute = (ticker, exchange), (values["dt"], values["bid_tm"])
    received_at = float(received_at)
    if not _lock.acquire(blocking=False):
        return False                      # 다른 기록 중: 이 표본만 생략 (대기하지 않음)
    try:
        st = _state.get(key)
        if not _decide(st, minute, received_at, neg, complete):
            return False
        row = {"ticker": ticker, "exchange": exchange, **values,
               "received_at": received_at,
               "received_at_kst": datetime.fromtimestamp(received_at, KST).isoformat(timespec="milliseconds"),
               "parse_ok": bool(parse_ok), "unverified": unverified}
        line = (json.dumps(row, ensure_ascii=True, separators=(",", ":")) + "\n").encode("ascii")
        if len(line) > MAX_LINE_BYTES or not _append(path, line):
            return False
        same = st is not None and st["minute"] == minute
        _state[key] = {"minute": minute, "at": received_at, "complete": complete,
                       "neg": neg or (same and st["neg"])}
        return True
    finally:
        _lock.release()


def _write(fd, data) -> int:
    return os.write(fd, data)


def _count_lines(fd, size) -> int:
    """MAX_LINES 에 닿으면 즉시 멈춘다."""
    n, off = 0, 0
    while off < size and n < MAX_LINES:
        chunk = os.pread(fd, 65536, off)
        if not chunk:
            break
        n += chunk.count(b"\n")
        off += len(chunk)
    return min(n, MAX_LINES)


def _append(path, line) -> bool:
    nofollow, nonblock = getattr(os, "O_NOFOLLOW", None), getattr(os, "O_NONBLOCK", None)
    if not nofollow or not nonblock:
        return False                      # 안전 옵션을 못 쓰면 기록하지 않는다
    flags = (os.O_RDWR | os.O_APPEND | os.O_CREAT | nofollow | nonblock
             | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOCTTY", 0))
    try:
        fd = os.open(path, flags, 0o600)
    except OSError:
        return False                      # 심볼릭 링크(ELOOP)·폴더·권한 오류 등
    try:
        st = os.fstat(fd)
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_nlink != 1
                or st.st_size > MAX_FILE_BYTES):
            return False                  # FIFO·소켓·장치·다른 소유자·하드링크·비정상 크기: 읽지도 쓰지도 않음
        ident = (st.st_dev, st.st_ino)
        if ident not in _lines:
            _lines[ident] = _count_lines(fd, st.st_size)
        # 직전 쓰기가 줄바꿈 없이 끊겼으면 새 줄을 분리해 정상 기록과 섞이지 않게 한다 (조각은 JSON 이 아닌 줄로 남음)
        torn = st.st_size > 0 and os.pread(fd, 1, st.st_size - 1) != b"\n"
        data = (b"\n" + line) if torn else line
        lines_after = _lines[ident] + (2 if torn else 1)
        if lines_after > MAX_LINES or st.st_size + len(data) > MAX_FILE_BYTES:
            return False
        if stat.S_IMODE(st.st_mode) != 0o600:
            os.fchmod(fd, 0o600)
        try:
            written = _write(fd, data)
        except OSError:
            _lines.pop(ident, None)
            return False
        if written != len(data):
            _lines.pop(ident, None)       # 불완전 쓰기: 성공 아님. 다음 기록 때 다시 센다
            return False
        _lines[ident] = lines_after
        return True
    finally:
        os.close(fd)


def _reset_for_tests():
    with _lock:
        _state.clear()
        _lines.clear()
