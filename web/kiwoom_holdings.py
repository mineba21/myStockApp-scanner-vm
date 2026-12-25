"""키움 실계좌 잔고를 WEB 보유현황 행으로 변환하는 읽기 전용 어댑터."""

from __future__ import annotations

import collections
import hashlib
import json
import logging
import math
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from trading.kiwoom_readonly import (
    KiwoomConfig,
    KiwoomError,
    KiwoomReadOnlyClient,
    load_profile_configs,
)


_LOCK = threading.Lock()
_BALANCE_CACHE: dict[str, Any] = {"expires_at": 0.0, "rows": [], "accounts": []}
_TOKEN_CACHE: dict[str, tuple[float, str]] = {}
# 토큰 발급 직렬화 (프로세스 안). 계좌 조회 _LOCK 과 별개라 자동 손절 경로에도 적용된다. 프로세스 간 공유는 하지 않는다.
_TOKEN_LOCK = threading.Lock()
_LAST_TOKEN: dict[str, str] = {}          # 직전에 받은 토큰 (재반환 여부 비교용, 메모리에만 둔다)
# 발급 기록 (토큰·App Key·Secret·응답 전문 없음). 자동 손절 tick 이 꺼내 저널 runtime 에 남긴다.
_TOKEN_EVENTS: "collections.deque[dict[str, Any]]" = collections.deque(maxlen=200)
_log = logging.getLogger(__name__)

ACCOUNT_NAMES = {
    "account1": "자유투자",
    "account2": "퀀트투자",
    "account4": "ISA",
}
ACCOUNT_MARKETS = {
    "account1": frozenset({"US"}),
    "account2": frozenset({"US"}),
    "account4": frozenset({"KR"}),
}


def _number(value: Any, *, absolute: bool = False) -> float:
    if value is None:
        return 0.0
    text = str(value).strip().replace(",", "")
    if not text:
        return 0.0
    try:
        number = float(text)
    except (TypeError, ValueError):
        return 0.0
    return abs(number) if absolute else number


def _ticker(value: Any) -> str:
    ticker = str(value or "").strip().upper().split("_", 1)[0]
    # "A" + 6-char KRX code (digits or alphanumeric such as 0000D0). Requiring a
    # digit after the prefix keeps 7-letter US tickers that start with A intact.
    if (len(ticker) == 7 and ticker.startswith("A") and ticker[1].isdigit()
            and ticker[1:].isascii() and ticker[1:].isalnum()):
        ticker = ticker[1:]
    return ticker


def _account_name(profile: str) -> str:
    label = ACCOUNT_NAMES.get(profile)
    return label if label else "키움 실계좌"


def map_kiwoom_holding(
    profile: str,
    raw: dict[str, Any],
    *,
    updated_at: str | None = None,
) -> dict[str, Any]:
    """``kt00018`` 종목 행을 기존 WEB 보유현황 스키마로 맞춘다."""
    ticker = _ticker(raw.get("stk_cd"))
    quantity = _number(raw.get("rmnd_qty"), absolute=True)
    avg_price = _number(raw.get("pur_pric"), absolute=True)
    current_price = _number(raw.get("cur_prc"), absolute=True)
    eval_amount = _number(raw.get("evlt_amt"), absolute=True)
    profit_loss = _number(raw.get("evltv_prft"))
    profit_loss_pct = _number(raw.get("prft_rt"))
    timestamp = updated_at or datetime.now(timezone.utc).isoformat()
    return {
        "id": f"kiwoom:{profile}:KR:{ticker}",
        "account_id": None,
        "account_name": _account_name(profile),
        "account_profile": profile,
        "currency": "KRW",
        "ticker": ticker,
        "name": str(raw.get("stk_nm") or ticker).strip(),
        "market": "KR",
        "quantity": quantity,
        "avg_price": avg_price,
        "current_price": current_price,
        "entry_price": None,
        "initial_stop_loss": None,
        "current_stop_loss": None,
        "initial_r": None,
        "unrealized_r": None,
        "eval_amount": eval_amount or round(current_price * quantity, 2),
        "profit_loss": profit_loss,
        "profit_loss_pct": profit_loss_pct,
        "price_updated_at": timestamp,
        "last_buy_date": None,
        "sell_status": "BROKER_LIVE",
        "sell_severity": None,
        "sell_reason": None,
        "sell_checked_at": None,
        "last_alert_severity": None,
        "last_alert_reason": None,
        "last_alert_at": None,
        "memo": "키움 REST API 실계좌 조회",
        "source": "kiwoom",
        "read_only": True,
    }


def map_kiwoom_overseas_holding(
    profile: str,
    raw: dict[str, Any],
    *,
    updated_at: str | None = None,
) -> dict[str, Any]:
    """``ust21070`` 미국주식 원장잔고 행을 WEB 보유현황 스키마로 맞춘다."""
    ticker = str(raw.get("stk_cd") or "").strip().upper()
    quantity = _number(raw.get("poss_qty"), absolute=True)
    avg_price = _number(raw.get("frgn_stk_book_uv"), absolute=True)
    current_price = _number(raw.get("now_pric"), absolute=True)
    eval_amount = _number(raw.get("evlt_amt"), absolute=True)
    timestamp = updated_at or datetime.now(timezone.utc).isoformat()
    return {
        "id": f"kiwoom:{profile}:US:{ticker}",
        "account_id": None,
        "account_name": _account_name(profile),
        "account_profile": profile,
        "currency": str(raw.get("crnc_code") or "USD").strip().upper(),
        "ticker": ticker,
        "name": str(raw.get("frgn_stk_nm") or ticker).strip(),
        "market": "US",
        "exchange": str(raw.get("stex_nm") or "").strip(),
        "exchange_rate": _number(raw.get("exch_rate"), absolute=True),
        "quantity": quantity,
        "avg_price": avg_price,
        "current_price": current_price,
        "entry_price": None,
        "initial_stop_loss": None,
        "current_stop_loss": None,
        "initial_r": None,
        "unrealized_r": None,
        "eval_amount": eval_amount or round(current_price * quantity, 2),
        "profit_loss": _number(raw.get("pl_amt")),
        "profit_loss_pct": _number(raw.get("pl_rt")),
        "eval_amount_krw": _number(raw.get("evlt_amt_krw"), absolute=True),
        "profit_loss_krw": _number(raw.get("pl_amt_krw")),
        "price_updated_at": timestamp,
        "last_buy_date": None,
        "sell_status": "BROKER_LIVE",
        "sell_severity": None,
        "sell_reason": None,
        "sell_checked_at": None,
        "last_alert_severity": None,
        "last_alert_reason": None,
        "last_alert_at": None,
        "memo": "키움 REST API 미국주식 실계좌 조회",
        "source": "kiwoom",
        "read_only": True,
    }


def _token_key(profile: str, config: KiwoomConfig) -> str:
    fingerprint = hashlib.sha256(config.app_key.encode("utf-8")).hexdigest()[:16]
    return f"{profile}:{config.mode}:{fingerprint}"


# 키움은 같은 App Key 로 재발급을 요청하면 **기존 토큰을 그대로 돌려준다**
# (실측: 두 번 발급한 토큰이 동일하고 첫 토큰도 계속 유효). 즉 issue_token()
# 은 만료 시계를 초기화하지 않는다. 그래서 "발급 시각 + 23시간" 으로 캐시하면
# 수명이 얼마 안 남은 토큰을 23시간짜리로 붙들게 되고, 토큰이 죽은 뒤에도
# 캐시가 계속 그것을 내주어 8005(Token이 유효하지 않습니다)가 반복된다
# (운영 실측: 서비스 시작 Sep 03 03:52 UTC → 캐시 만료 예정 Sep 04 02:52 인데
#  실제 오류는 그 창 안쪽인 Sep 03 23:30 부터 발생).
#
# 응답의 ``expires_dt`` 를 실제 만료 시각으로 사용한다. 표기는 **KST** 다 —
# UTC 로 읽으면 잔여 수명이 32.9시간으로 나와 키움이 명시한 최대 24시간을
# 넘어버린다(KST 로 읽으면 23.9시간으로 맞다).
_KST = timezone(timedelta(hours=9))
_TOKEN_EXPIRY_MARGIN_SECONDS = 600      # 만료 직전 경계에서 쓰지 않도록 10분 여유
_TOKEN_FALLBACK_TTL_SECONDS = 1800      # expires_dt 파싱 실패 시 짧게만 재사용


def _token_expiry(token_data: dict[str, Any]) -> datetime | None:
    """``expires_dt``(KST) 를 실제 만료 시각으로 해석한다. 없거나 형식이 다르면 None (추정하지 않는다)."""
    raw = str(token_data.get("expires_dt") or "").strip()
    if len(raw) != 14 or not raw.isdigit():
        return None
    try:
        return datetime.strptime(raw, "%Y%m%d%H%M%S").replace(tzinfo=_KST)
    except ValueError:
        return None


def _token_ttl_seconds(token_data: dict[str, Any]) -> float:
    """``expires_dt``(KST) 를 지금부터 남은 초로 환산한다.

    파싱할 수 없으면 짧은 폴백 TTL 을 쓴다 — 형식이 바뀌었을 때 조용히
    23시간짜리 캐시로 되돌아가지 않게 하기 위함이다. 폴백 TTL 은 캐시 재사용 기간일 뿐
    실제 토큰 유효시간이 아니다 (발급 기록의 remaining_sec 은 None 으로 남긴다).
    """
    expires_at = _token_expiry(token_data)
    if expires_at is None:
        return _TOKEN_FALLBACK_TTL_SECONDS
    remaining = (expires_at - datetime.now(timezone.utc)).total_seconds()
    return max(0.0, remaining - _TOKEN_EXPIRY_MARGIN_SECONDS)


# ── 토큰 발급 세대 (프로세스 메모리) ─────────────────────────────────
# 키움은 같은 토큰 문자열을 재반환할 수 있으므로 문자열 비교로 '갱신 여부'를 판단하지 않는다. 발급에 성공할 때마다
# 세대(_TOKEN_GEN)를 올리고, 발급 시도(성공·실패)마다 시도 번호(_TOKEN_ATTEMPTS)를 올린다.
# - 인증 오류를 받은 요청은 자기가 쓴 토큰의 세대를 stale_gen 으로 넘긴다. 잠금을 얻은 뒤 캐시 세대가 이미 다르면
#   (다른 경로가 갱신) 발급하지 않고 그 토큰을 쓴다.
# - 잠금을 기다리는 동안 다른 호출이 발급을 시도했으면: 성공이면 그 토큰을 쓰고, 실패면 같은 실패로 끝낸다
#   (대기하던 호출들이 실패한 발급을 줄지어 반복하지 않게). 프로세스 간 공유는 하지 않는다.
_TOKEN_GEN: dict[str, int] = {}
_TOKEN_ATTEMPTS: dict[str, int] = {}
_TOKEN_LAST_ATTEMPT: dict[str, dict[str, Any]] = {}


class TokenEntry(tuple):
    """(token, gen, issued). issued=False 면 이번 호출은 HTTP 발급 없이 캐시(또는 다른 경로의 발급)를 썼다."""
    __slots__ = ()

    def __new__(cls, token: str, gen: int, issued: bool):
        return super().__new__(cls, (token, gen, issued))

    token = property(lambda self: self[0])
    gen = property(lambda self: self[1])
    issued = property(lambda self: self[2])


class TokenIssueSkipped(KiwoomError):
    """발급하지 않음: 잠금 대기 중 다른 호출의 발급이 실패했거나(peer_failed), 호출자가 발급을 막았다(deferred)."""


class TokenStr(str):
    """토큰 문자열 + 그 토큰의 발급 세대(gen). 기존 호출부는 문자열로 그대로 쓰고, 인증 오류를 처리하는 호출부는
    요청에 실제로 쓴 토큰의 세대(token.gen)를 stale_gen 으로 넘긴다 (나중에 캐시를 다시 읽어 추정하지 않는다)."""
    __slots__ = ("gen",)

    def __new__(cls, value, gen=None):
        obj = super().__new__(cls, value)
        obj.gen = gen
        return obj


def _cached_entry(key: str, now: float) -> TokenEntry | None:
    # 캐시 항목 하나(만료, 토큰, 세대)를 한 번에 읽는다: 토큰과 세대가 서로 다른 발급에서 오지 않는다.
    cached = _TOKEN_CACHE.get(key)
    if cached and cached[0] > now:
        gen = cached[2] if len(cached) > 2 else _TOKEN_GEN.get(key, 0)
        return TokenEntry(cached[1], gen, False)
    return None


def _get_token(
    profile: str,
    config: KiwoomConfig,
    client: KiwoomReadOnlyClient,
    *,
    force: bool = False,
    reason: str | None = None,
    stale_gen: int | None = None,
) -> str:
    """프로필별 토큰 문자열 (기존 호출부 호환, 발급 세대 .gen 포함). 규칙은 get_token_entry."""
    entry = get_token_entry(profile, config, client, force=force, reason=reason, stale_gen=stale_gen)
    return TokenStr(entry.token, entry.gen)


def get_token_entry(
    profile: str,
    config: KiwoomConfig,
    client: KiwoomReadOnlyClient,
    *,
    force: bool = False,
    reason: str | None = None,
    stale_gen: int | None = None,
    gate: Callable[[], None] | None = None,
    lock_timeout: float | None = None,
    detached: bool = False,
    accept: Callable[[], bool] | None = None,
) -> TokenEntry:
    """프로필별 토큰. 캐시가 유효하면 그대로, 아니면(또는 force) 발급한다.

    - stale_gen: 인증 오류를 받은 요청이 쓴 토큰의 세대. force 여도 캐시 세대가 이미 다르면 발급하지 않는다.
    - gate: 실제 HTTP 발급 직전에만 부른다 (예외를 내면 발급하지 않음). 자동 손절의 발급 실패 cooldown 용.
    - lock_timeout: 발급 잠금 대기 상한(초). 넘기면 발급하지 않고 TokenIssueSkipped(not_sent) (자동 손절 조회 예산).
    - detached: 발급 잠금을 쥐지 않고 요청을 보낸 뒤 결과만 반영한다 (자동매수 SHADOW 용: 응답이 멎어도 S01 이 기다리지 않는다).
      실패는 공용 발급 실패로 남기지 않는다 (남기면 S01 이 발급 cooldown 에 들어간다).
    - accept: detached 응답을 공용 캐시에 반영해도 되는지 (반영 직전에 부른다). 거짓이면 응답을 버린다: 세대·시도 번호·캐시는
      그대로 두고 발급 기록에만 discarded 로 남긴 뒤 TokenIssueSkipped(discarded) 를 낸다.
    - 클라이언트가 요청을 보내지 않았다고 표시한 예외(not_sent: 조회 예산 소진)는 발급 시도로 기록하지 않는다.
    발급할 때마다 기록을 남긴다: 프로필, 일반/강제, 요청 사유, 요청·응답 시각, 응답 expires_dt, 실제 만료 시각
    (expires_dt 해석 가능할 때만), 캐시 재사용 예정 시각, 남은 유효 시간(실제 만료 시각을 알 때만), 직전 토큰과 같은지
    (메모리 비교 boolean), 세대, 실패 시 HTTP 상태·업무 응답 코드. 토큰 원문·App Key·Secret 은 남기지 않는다."""
    key = _token_key(profile, config)
    attempts_seen = _TOKEN_ATTEMPTS.get(key, 0)
    if not force:
        hit = _cached_entry(key, time.monotonic())
        if hit is not None:
            return hit
    if detached:
        return _issue_detached(key, profile, config, client, force=force, reason=reason, stale_gen=stale_gen, accept=accept)
    lock = _TOKEN_LOCK
    if not lock.acquire(timeout=max(0.0, lock_timeout) if lock_timeout is not None else -1):
        err = TokenIssueSkipped("OAuth 토큰 발급 생략: 발급 잠금 대기가 조회 시간 예산을 넘었습니다.")
        err.kind, err.token_issue, err.not_sent = "token_skip", True, True
        raise err
    try:
        return _issue_locked(key, profile, config, client, force=force, reason=reason, stale_gen=stale_gen,
                             gate=gate, attempts_seen=attempts_seen)
    finally:
        lock.release()


def _issue_locked(key, profile, config, client, *, force, reason, stale_gen, gate, attempts_seen) -> TokenEntry:
    """발급 잠금 안에서: 대기 중 다른 호출의 발급 결과 재사용 → 세대 비교 → gate → 실제 발급."""
    now = time.monotonic()
    hit = _cached_entry(key, now)
    if _TOKEN_ATTEMPTS.get(key, 0) != attempts_seen:
        # 잠금을 기다리는 동안 다른 호출이 발급을 시도했다
        last = _TOKEN_LAST_ATTEMPT.get(key) or {}
        if last.get("ok") and hit is not None:
            return hit
        if not last.get("ok"):
            err = TokenIssueSkipped(f"OAuth 토큰 발급 생략: 같은 프로필의 직전 발급이 실패했습니다 ({last.get('error_type')})")
            for k, v in (("kind", "token_skip"), ("http_status", last.get("http_status")),
                         ("return_code", last.get("return_code")), ("token_issue", True),
                         ("peer_failed", True), ("token_requested_at", last.get("requested_at"))):
                setattr(err, k, v)
            raise err
    if hit is not None and (not force or (stale_gen is not None and hit.gen != stale_gen)):
        return hit                                # 유효 캐시 (force: 다른 경로가 이미 새 세대로 갱신)
    if gate is not None:
        gate()
    previous = _LAST_TOKEN.get(key)
    requested = time.time()
    event: dict[str, Any] = {"profile": profile, "kind": "force" if force else "normal",
                             "reason": reason, "requested_at": requested}
    try:
        token_data = client.issue_token()
    except Exception as exc:
        if getattr(exc, "not_sent", False):
            raise                                 # 요청을 보내지 않았다 (조회 예산): 발급 시도·실패로 기록하지 않는다
        info = {"error_type": type(exc).__name__, "http_status": getattr(exc, "http_status", None),
                "return_code": getattr(exc, "return_code", None)}
        _TOKEN_LAST_ATTEMPT[key] = {"ok": False, "requested_at": requested, **info}
        _TOKEN_ATTEMPTS[key] = _TOKEN_ATTEMPTS.get(key, 0) + 1    # 끝난 시도만 센다 (대기자가 결과를 본다)
        event.update(ok=False, responded_at=time.time(), **info)
        _record_token_event(event)
        try:
            exc.token_issue = True                # 분류용 (자동 손절 인증 장애 기록·cooldown)
            exc.token_requested_at = requested
        except Exception:
            pass
        raise
    return _store_issued(key, event, requested, token_data, previous)


def _issue_detached(key, profile, config, client, *, force, reason, stale_gen, accept=None) -> TokenEntry:
    seen = _cached_entry(key, time.monotonic())
    if seen is not None and (not force or (stale_gen is not None and seen.gen != stale_gen)):
        return seen
    requested = time.time()
    event: dict[str, Any] = {"profile": profile, "kind": "force" if force else "normal",
                             "reason": reason, "requested_at": requested}
    try:
        token_data = client.issue_token()
    except Exception as exc:
        if not getattr(exc, "not_sent", False):
            event.update(ok=False, responded_at=time.time(), error_type=type(exc).__name__,
                         http_status=getattr(exc, "http_status", None), return_code=getattr(exc, "return_code", None))
            _record_token_event(event)
            try:
                exc.token_issue = True
            except Exception:
                pass
        raise

    def discard(why):
        # 보냈고 응답도 받았지만 쓰지 않는다: 세대·시도 번호·캐시를 바꾸지 않아 S01 에는 아무 일도 없었던 것과 같다
        _record_token_event({**event, "ok": True, "responded_at": time.time(), "discarded": why})

    def skipped(why, text):
        discard(why)
        err = TokenIssueSkipped(f"OAuth 토큰 반영 생략: {text}")
        err.kind, err.discarded = "token_skip", True
        return err
    if not _TOKEN_LOCK.acquire(timeout=0):
        raise skipped("busy", "다른 호출이 발급 중입니다.")     # 다른 호출(S01 등)의 결과를 쓰게 한다
    try:
        hit = _cached_entry(key, time.monotonic())
        if hit is not None and (seen is None or hit.gen != seen.gen):
            discard("superseded")                     # 기다리는 사이 다른 호출이 갱신했다
            return hit
        if accept is not None and not accept():
            raise skipped("not_accepted", "응답을 받은 시점에는 발급이 S01 의 몫입니다.")
        return _store_issued(key, event, requested, token_data, _LAST_TOKEN.get(key))
    finally:
        _TOKEN_LOCK.release()


def _store_issued(key, event, requested, token_data, previous) -> TokenEntry:
    """발급 성공 결과를 캐시·세대에 반영한다 (발급 잠금 안에서)."""
    token = str(token_data["token"])
    ttl = _token_ttl_seconds(token_data)
    expires_at = _token_expiry(token_data)
    responded = time.time()
    gen = _TOKEN_GEN.get(key, 0) + 1
    _TOKEN_GEN[key] = gen
    _TOKEN_LAST_ATTEMPT[key] = {"ok": True, "requested_at": requested}
    _TOKEN_ATTEMPTS[key] = _TOKEN_ATTEMPTS.get(key, 0) + 1
    if ttl > 0:
        _TOKEN_CACHE[key] = (time.monotonic() + ttl, token, gen)
    else:
        # 이미 만료됐거나 여유분도 안 남았다 — 캐시하지 않는다.
        _TOKEN_CACHE.pop(key, None)
    _LAST_TOKEN[key] = token
    expires_raw = str(token_data.get("expires_dt") or "").strip() or None
    remaining = (expires_at - datetime.now(timezone.utc)).total_seconds() if expires_at else None
    event.update(ok=True, responded_at=responded, gen=gen, expires_dt=expires_raw,
                 expiry_known=expires_at is not None,
                 token_expires_at=expires_at.timestamp() if expires_at else None,
                 cache_until=(responded + ttl) if ttl > 0 else None,
                 remaining_sec=round(remaining, 1) if remaining is not None else None,
                 cached=ttl > 0, same_as_previous=None if previous is None else token == previous)
    _record_token_event(event)
    return TokenEntry(token, gen, True)


def _record_token_event(event: dict[str, Any]) -> None:
    _TOKEN_EVENTS.append(dict(event))
    level = logging.INFO if event.get("ok") else logging.WARNING
    _log.log(level, "[키움 토큰] %s", json.dumps(event, ensure_ascii=False, default=str))


def drain_token_events() -> list[dict[str, Any]]:
    """쌓인 토큰 발급 기록을 꺼낸다 (꺼낸 기록은 지운다)."""
    out = []
    while True:
        try:
            out.append(_TOKEN_EVENTS.popleft())
        except IndexError:
            return out


def peek_token(profile: str, config: KiwoomConfig) -> str | None:
    """발급 없이 캐시의 유효 토큰만 돌려준다 (다른 경로가 이미 갱신했는지 확인용)."""
    hit = peek_entry(profile, config)
    return hit.token if hit else None


def peek_entry(profile: str, config: KiwoomConfig) -> TokenEntry | None:
    """발급 없이 캐시의 유효 토큰과 세대."""
    return _cached_entry(_token_key(profile, config), time.monotonic())


def _is_invalid_token_error(exc: KiwoomError) -> bool:
    """8005(Token이 유효하지 않습니다) 계열인지."""
    text = str(exc)
    return "8005" in text or "Token이 유효하지 않" in text


def _currency_item(report: dict[str, Any], currency: str = "USD") -> dict[str, Any]:
    return next(
        (
            item
            for item in report.get("items", [])
            if str(item.get("crnc_code") or "").strip().upper() == currency
        ),
        {},
    )


def _empty_report() -> dict[str, Any]:
    return {"summary": {}, "items": [], "holdings": []}


def _safe_overseas_call(call: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    try:
        return call()
    except KiwoomError as exc:
        # 토큰 만료는 "계좌 권한 없음" 과 성격이 다르다 — 빈 결과로 덮으면
        # 호출부의 재시도가 발동하지 못하고 잔고가 조용히 0 으로 보인다.
        if _is_invalid_token_error(exc):
            raise
        # 국내전용 계좌가 미국주식 조회 TR을 호출하면 508540을 반환한다.
        message = str(exc)
        if "508540" in message or "조회내역이 없습니다" in message or "실패 (20)" in message:
            return _empty_report()
        raise


def _optional_report(client: Any, method: str, token: str) -> dict[str, Any]:
    call = getattr(client, method, None)
    return call(token) if callable(call) else _empty_report()


def _holdings_valuation(report: dict[str, Any]) -> dict[str, Any] | None:
    """Report the same ledger valuation as the holdings, never another TR fallback."""
    summary = report.get("summary")
    if (report.get("complete") is not True or not isinstance(summary, dict)
            or str(summary.get("crnc_code") or "").strip() != "USD"):
        return None
    fields = {
        "evaluation_amount": "tot_evlt_amt",
        "profit_loss": "tot_pl_amt",
        "profit_loss_pct": "tot_pl_rt",
        "evaluation_amount_krw": "tot_evlt_amt_krw",
        "profit_loss_krw": "tot_pl_amt_krw",
    }
    result: dict[str, Any] = {}
    for target, source in fields.items():
        try:
            value = float(str(summary[source]).strip().replace(",", ""))
        except (KeyError, TypeError, ValueError):
            return None
        if not math.isfinite(value):
            return None
        if target.startswith("evaluation_amount") and value < 0:
            return None
        result[target] = value
    result["valuation_source"] = "ust21070"
    # Cash, FX and overall assets remain the broker's separate cash/asset reports.
    result["exchange_rate_source"] = "ust21120.crnc_rt"
    result["estimated_assets_source"] = "ust21120.aset_evlt_amt"
    return result


def _account_summary(
    profile: str,
    domestic_balance: dict[str, Any],
    domestic_deposit: dict[str, Any],
    overseas_deposit: dict[str, Any],
    overseas_currency: dict[str, Any],
    overseas_valuation: dict[str, Any],
    *,
    updated_at: str,
) -> dict[str, Any]:
    domestic = domestic_balance.get("summary", {})
    cash = domestic_deposit.get("summary", {})
    usd_cash = _currency_item(overseas_deposit)
    usd_assets = _currency_item(overseas_currency)
    usd_profit = _currency_item(overseas_valuation)
    return {
        "account_profile": profile,
        "account_name": _account_name(profile),
        "display_name": ACCOUNT_NAMES.get(profile, profile),
        "updated_at": updated_at,
        "read_only": True,
        "domestic": {
            "currency": "KRW",
            "cash": _number(cash.get("entr")),
            "withdrawable_cash": _number(cash.get("pymn_alow_amt")),
            "orderable_cash": _number(cash.get("ord_alow_amt")),
            "d2_cash": _number(cash.get("d2_entra")),
            "purchase_amount": _number(domestic.get("tot_pur_amt"), absolute=True),
            "evaluation_amount": _number(domestic.get("tot_evlt_amt"), absolute=True),
            "profit_loss": _number(domestic.get("tot_evlt_pl")),
            "profit_loss_pct": _number(domestic.get("tot_prft_rt")),
            "estimated_assets": _number(domestic.get("prsm_dpst_aset_amt"), absolute=True),
        },
        "overseas": {
            "currency": "USD",
            "cash": _number(usd_cash.get("fc_entra")),
            "withdrawable_cash": _number(usd_cash.get("fc_pymn_alowa")),
            "orderable_cash": _number(usd_cash.get("fc_ord_alowa")),
            "orderable_cash_source": "ust21110.fc_ord_alowa",
            # Do not infer reservation treatment from the field name. The
            # rebalance adapter must verify this before using cash for orders.
            "cash_includes_reservations": None,
            "evaluation_amount": _number(usd_assets.get("evlt_amt"), absolute=True),
            "profit_loss": _number(usd_profit.get("pl_amt")),
            "profit_loss_pct": _number(usd_profit.get("pl_rt")),
            "exchange_rate": _number(usd_assets.get("crnc_rt"), absolute=True),
            "cash_krw": _number(usd_assets.get("chg_entr")),
            "evaluation_amount_krw": _number(usd_assets.get("chg_evlt_amt"), absolute=True),
            "profit_loss_krw": _number(usd_profit.get("chg_profit_amt")),
            "estimated_assets_krw": _number(
                overseas_currency.get("summary", {}).get("aset_evlt_amt"),
                absolute=True,
            ),
        },
    }


def _load_kiwoom_portfolio(
    *,
    force: bool = False,
    client_factory: Callable[[KiwoomConfig], KiwoomReadOnlyClient] = KiwoomReadOnlyClient,
) -> dict[str, list[dict[str, Any]]]:
    """계좌별 주식·현금·평가 요약을 조회하고 메모리에만 캐시한다."""
    try:
        cache_seconds = max(0, int(os.getenv("KIWOOM_BALANCE_CACHE_SECONDS", "60")))
    except ValueError:
        cache_seconds = 60
    now = time.monotonic()
    if not force and _BALANCE_CACHE["expires_at"] > now:
        return {
            "rows": list(_BALANCE_CACHE["rows"]),
            "accounts": list(_BALANCE_CACHE["accounts"]),
        }

    with _LOCK:
        now = time.monotonic()
        if not force and _BALANCE_CACHE["expires_at"] > now:
            return {
                "rows": list(_BALANCE_CACHE["rows"]),
                "accounts": list(_BALANCE_CACHE["accounts"]),
            }
        rows: list[dict[str, Any]] = []
        accounts: list[dict[str, Any]] = []
        updated_at = datetime.now(timezone.utc).isoformat()
        for profile, config in load_profile_configs().items():
            client = client_factory(config)

            def _fetch(token: str) -> dict[str, Any]:
                """한 계좌의 조회 TR 묶음. 토큰이 죽으면 통째로 재시도한다."""
                return {
                    "balance": client.get_account_balance(token),
                    "domestic_deposit": _optional_report(
                        client, "get_domestic_deposit", token),
                    "overseas_balance": _safe_overseas_call(
                        lambda: client.get_overseas_account_balance(token)),
                    "overseas_deposit": _safe_overseas_call(
                        lambda: _optional_report(client, "get_overseas_deposit", token)),
                    "overseas_currency": _safe_overseas_call(
                        lambda: _optional_report(
                            client, "get_overseas_currency_valuation", token)),
                    "overseas_valuation": _safe_overseas_call(
                        lambda: _optional_report(
                            client, "get_overseas_valuation", token)),
                }

            token_now = _get_token(profile, config, client)
            used_gen = getattr(token_now, "gen", None)       # 이 요청이 실제로 쓴 토큰의 세대 (캐시 재조회 아님)
            try:
                fetched = _fetch(token_now)
            except KiwoomError as exc:
                if not _is_invalid_token_error(exc):
                    raise
                # 캐시된 토큰이 서버에서 이미 죽은 경우 — 강제 재발급 후 1회만
                # 재시도한다. 이 재시도가 없으면 캐시가 만료될 때까지 계속
                # 실패하고, 사실상 서비스 재시작으로만 복구된다.
                # 실패한 요청이 쓴 토큰의 세대를 넘겨, 그 사이 다른 기능(자동 손절 등)이 이미 갱신했으면 재발급하지 않는다.
                fetched = _fetch(_get_token(profile, config, client, force=True, stale_gen=used_gen))

            balance = fetched["balance"]
            domestic_deposit = fetched["domestic_deposit"]
            overseas_balance = fetched["overseas_balance"]
            overseas_deposit = fetched["overseas_deposit"]
            overseas_currency = fetched["overseas_currency"]
            overseas_valuation = fetched["overseas_valuation"]
            allowed_markets = ACCOUNT_MARKETS.get(profile, frozenset({"KR", "US"}))
            if "KR" in allowed_markets:
                rows.extend(
                    map_kiwoom_holding(profile, item, updated_at=updated_at)
                    for item in balance["holdings"]
                    if _number(item.get("rmnd_qty"), absolute=True) > 0
                )
            if "US" in allowed_markets:
                rows.extend(
                    map_kiwoom_overseas_holding(profile, item, updated_at=updated_at)
                    for item in overseas_balance["holdings"]
                    if _number(item.get("poss_qty"), absolute=True) > 0
                )
            accounts.append(
                _account_summary(
                    profile,
                    balance,
                    domestic_deposit,
                    overseas_deposit,
                    overseas_currency,
                    overseas_valuation,
                    updated_at=updated_at,
                )
            )
            accounts[-1]["_holdings_valuation"] = _holdings_valuation(overseas_balance)
        rows.sort(
            key=lambda item: (
                item["account_profile"],
                item["market"],
                item["ticker"],
            )
        )
        _BALANCE_CACHE.update(
            expires_at=now + cache_seconds,
            rows=rows,
            accounts=accounts,
        )
        return {"rows": list(rows), "accounts": list(accounts)}


def get_kiwoom_holdings(
    *,
    force: bool = False,
    client_factory: Callable[[KiwoomConfig], KiwoomReadOnlyClient] = KiwoomReadOnlyClient,
) -> list[dict[str, Any]]:
    """기존 WEB 호환용 실계좌 종목 행을 반환한다."""
    return _load_kiwoom_portfolio(force=force, client_factory=client_factory)["rows"]


def get_kiwoom_account_summaries(
    *,
    force: bool = False,
    holdings_basis: bool = False,
    client_factory: Callable[[KiwoomConfig], KiwoomReadOnlyClient] = KiwoomReadOnlyClient,
) -> list[dict[str, Any]]:
    """계좌 요약. 화면/MCP는 holdings_basis로 보유종목과 같은 원장 기준을 쓴다.

    기본값은 기존 사이징 소비자의 자산 기준을 보존한다. 표시 수정으로 주문 예산이나
    스캐너 전략을 바꾸지 않으며, 보고용 값으로 공유 캐시를 덮어쓰지 않는다.
    """
    accounts = _load_kiwoom_portfolio(force=force, client_factory=client_factory)["accounts"]
    result = []
    for cached in accounts:
        account = {**cached, "overseas": dict(cached["overseas"])}
        valuation = account.pop("_holdings_valuation", None)
        if holdings_basis and "US" in ACCOUNT_MARKETS.get(account["account_profile"], ()):
            if valuation is None:
                # Fail closed for this account only: no other TR or zero is
                # substituted, and the other accounts stay available.
                account["overseas"] = {}
                account["error"] = "미국주식 원장 평가 합계를 확인하지 못했습니다."
            else:
                account["overseas"].update(valuation)
        result.append(account)
    return result


def add_profit_loss_to_assets_pct(
    rows: list[dict[str, Any]], accounts: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Attach each broker holding's P/L as a share of its account's assets."""
    rows = [dict(row) for row in rows]
    totals = {}
    for account in accounts:
        profile = account.get("account_profile")
        market = "US" if "US" in ACCOUNT_MARKETS.get(profile, ()) else "KR"
        summary = account.get("overseas" if market == "US" else "domestic") or {}
        cash = summary.get("cash")
        evaluation = summary.get("evaluation_amount")
        try:
            cash, evaluation = float(cash), float(evaluation)
            total = cash + evaluation
            if math.isfinite(cash) and math.isfinite(evaluation) and total > 0:
                totals[(profile, market)] = total
        except (TypeError, ValueError):
            pass
    for row in rows:
        if row.get("source") != "kiwoom":
            continue
        total = totals.get((row.get("account_profile"), row.get("market")))
        row["profit_loss_to_assets_pct"] = (
            _number(row.get("profit_loss")) / total * 100 if total else None
        )
    return rows


def clear_kiwoom_cache() -> None:
    """테스트 및 강제 새로고침용 캐시 초기화."""
    with _LOCK:
        _BALANCE_CACHE.update(expires_at=0.0, rows=[], accounts=[])
        _TOKEN_CACHE.clear()
        _TOKEN_GEN.clear()
        _TOKEN_ATTEMPTS.clear()
        _TOKEN_LAST_ATTEMPT.clear()
