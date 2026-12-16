"""G7 일회성 검증용: 자동 손절이 이미 받은 usa20101 응답에서 원본 시세 필드 6개만 기록한다.

목적: `USA20101_QUOTE_TIME` 계약 근거 (cur_prc 부호 의미, dt/bid_tm 분 단위 갱신, 수신 시각과의 차이).
- 증권사 추가 호출·토큰 발급 없음. LiveStopSellBroker._quote_once 가 받은 응답 dict 를 읽기만 한다.
- 기본 꺼짐. AUTO_STOP_US_QUOTE_CAPTURE_UNTIL(ISO 시각, 오프셋 없으면 KST)이 미래일 때만 기록하고,
  그 시각이 지나면 재시작 없이 멈춘다.
- 기록 항목은 허용 목록뿐: 종목·거래소, cur_prc·pred_pre_sig·pred_pre·base_pric·dt·bid_tm(응답 문자열 그대로),
  수신 시각, 해석 성공 여부. 호가 단계·토큰·계좌·헤더는 쓰지 않는다. 요청과 응답의 종목·거래소가 다르면 쓰지 않는다.
- 종목별로 증권사 시각(dt, bid_tm)이 바뀌었거나 직전 기록 후 60초가 지났을 때만 한 줄 (종목당 분당 약 1~2줄).
  파일 전체 MAX_LINES 줄 상한.
- 저장: 저널(SCANNER_ORDER_JOURNAL_PATH)과 같은 폴더의 CAPTURE_FILENAME (JSONL, 권한 600). 저널·운영 DB 는 건드리지 않는다.
- 어떤 오류도 밖으로 내보내지 않는다: 시세 판단·손절·매도 로직의 결과는 기록 여부와 무관하다.
검증 기록이 끝나면 env 를 지우고, 이 모듈과 호출 1곳(brokers.py)을 제거한다 (docs/auto_stop_sell.md).
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime
from zoneinfo import ZoneInfo

ENV_UNTIL = "AUTO_STOP_US_QUOTE_CAPTURE_UNTIL"
CAPTURE_FILENAME = "g7_usa20101_capture.jsonl"
FIELDS = ("cur_prc", "pred_pre_sig", "pred_pre", "base_pric", "dt", "bid_tm")
MIN_INTERVAL_SEC = 60.0
MAX_LINES = 5000
MAX_VALUE_LEN = 32
KST = ZoneInfo("Asia/Seoul")

_lock = threading.Lock()
_last: dict[tuple[str, str], tuple[tuple, float]] = {}
_lines: dict[str, int] = {}      # 파일 경로 → 지금까지 줄 수 (재시작 후 첫 기록 때 파일에서 센다)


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


def _value(raw: dict, key: str):
    if key not in raw or raw[key] is None:
        return None
    return str(raw[key])[:MAX_VALUE_LEN]


def _count_lines(path: str) -> int:
    try:
        with open(path, "rb") as fh:
            return sum(1 for _ in fh)
    except FileNotFoundError:
        return 0


def capture_quote(raw, ticker: str, exchange: str, received_at: float, parse_ok: bool) -> bool:
    """조건이 맞으면 한 줄을 쓴다. 쓰면 True. 예외는 절대 내보내지 않는다."""
    try:
        return _capture(raw, ticker, exchange, received_at, parse_ok)
    except Exception:
        return False


def _capture(raw, ticker, exchange, received_at, parse_ok) -> bool:
    if capture_until(received_at) is None or not isinstance(raw, dict):
        return False
    path = capture_path()
    if path is None:
        return False
    ticker, exchange = str(ticker).strip().upper(), str(exchange).strip().upper()
    if (str(raw.get("stk_cd") or "").strip().upper() != ticker
            or str(raw.get("stex_tp") or "").strip().upper() != exchange):
        return False
    values = {k: _value(raw, k) for k in FIELDS}
    key = (ticker, exchange)
    sig = (values["dt"], values["bid_tm"])
    with _lock:
        prev = _last.get(key)
        if prev is not None and prev[0] == sig and received_at - prev[1] < MIN_INTERVAL_SEC:
            return False
        if path not in _lines:
            _lines[path] = _count_lines(path)
        if _lines[path] >= MAX_LINES:
            return False
        row = {"ticker": ticker, "exchange": exchange, **values,
               "received_at": round(float(received_at), 3),
               "received_at_kst": datetime.fromtimestamp(received_at, KST).isoformat(timespec="seconds"),
               "parse_ok": bool(parse_ok)}
        line = (json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, line)
        finally:
            os.close(fd)
        _lines[path] += 1
        _last[key] = (sig, received_at)
    return True


def _reset_for_tests():
    with _lock:
        _last.clear()
        _lines.clear()
