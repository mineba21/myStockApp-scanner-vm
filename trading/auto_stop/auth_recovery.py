"""자동 손절 읽기 전용 API 의 인증 오류 복구 (M1)와 인증 장애 기록 (M2).

- 대상: 시세(일반 감시·회복 조회·주문 직전)·잔고·주문 상태 대조·주문내역 조회. 주문·취소 API 는 재시도하지 않는다.
- 판정(token_invalid): 키움 업무 응답 코드 8005, HTTP 401. HTTP 403·그 밖의 권한 오류는 토큰 만료로 보지 않는다.
  구조화 속성(kiwoom_readonly._parse_response 의 kind/http_status/return_code)을 우선하고, 속성이 없는 기존 형식의
  오류는 '(8005)'·'Token이 유효하지 않' 문구만 인정한다 (web.kiwoom_holdings._is_invalid_token_error 와 같은 해석).
- 복구: 기존 web.kiwoom_holdings._get_token(force=True) 로 재발급 → 브로커 토큰 갱신 → 실패한 조회 1회 재시도.
  재시도한 조회가 실제 응답(시세·잔고·주문내역)을 돌려줘야 복구로 본다. 토큰 발급 성공만으로 복구로 보지 않는다.
- 제한: 한 tick·한 인증 프로필당 강제 재발급 1회 (LIVE·SHADOW 가 같은 프로필이면 함께 1회). 재발급 실패나 재발급 후
  인증 오류 지속이면 cooldown(기본 60초, AUTO_STOP_US_AUTH_COOLDOWN_SEC) 동안 재발급하지 않는다. 60초는 키움 공식
  호출 제한이 아니라 반복 발급을 막는 내부 운영 정책이다 (기존 오류 백오프는 종목별 시세 슬롯용이라 토큰 단위로는
  쓸 수 없다). 다른 경로가 이미 캐시 토큰을 갱신했으면 새로 발급하지 않고 그 토큰을 쓴다.
- 기록: 저널 runtime `auth_state:{profile}`(현재 장애 상태·직전 장애 요약)·`auth_events`(최근 50건), 일별 통계,
  구조화 로그. 토큰 원문·App Key·Secret·Authorization 헤더·인증 응답 전문은 남기지 않는다. 신규 DDL 없음.
"""
from __future__ import annotations

import json
import logging
import re

from trading.kiwoom_readonly import KiwoomError

log = logging.getLogger(__name__)

EVENTS_KEY = "auth_events"
EVENTS_KEEP = 50
_TOKEN_TEXT = re.compile(r"\(8005\)|Token이 유효하지 않")


def token_invalid(exc) -> dict | None:
    """토큰 무효로 확인된 오류면 {http_status, return_code}, 아니면 None. 감싼 예외(__cause__)까지 본다."""
    seen, e = set(), exc
    while e is not None and id(e) not in seen:
        seen.add(id(e))
        if isinstance(e, KiwoomError):
            status, code, kind = (getattr(e, "http_status", None), getattr(e, "return_code", None),
                                  getattr(e, "kind", None))
            if code is not None and str(code) == "8005":
                return {"http_status": status, "return_code": "8005"}
            if status == 401:
                return {"http_status": 401, "return_code": None if code is None else str(code)}
            if kind is None and status is None and code is None and _TOKEN_TEXT.search(str(e)):
                return {"http_status": None, "return_code": "8005"}
        e = e.__cause__
    return None


class AuthRecovery:
    """tick 하나 동안 쓰는 인증 복구 상태. 장애 상태·cooldown 은 저널 runtime 에 남아 tick·재시작을 넘어 유지된다."""

    def __init__(self, store, clock, *, profile, cooldown_sec=60, stat=None, stat_max=None):
        self.store, self.clock, self.profile = store, clock, profile
        self.cooldown_sec = int(cooldown_sec)
        self._stat = stat or (lambda metric, key: None)
        self._stat_max = stat_max or (lambda metric, key, value: None)
        self.key = f"auth_state:{profile}"
        self.forced_this_tick = False
        self._state = None

    # ── 상태 ────────────────────────────────────────────────────
    def _load(self) -> dict:
        if self._state is None:
            self._state = dict(self.store.runtime_get(self.key) or {})
        return self._state

    def _save(self):
        self.store.runtime_set(self.key, self._state, self.clock())

    def _event(self, kind, **fields):
        now = self.clock()
        ev = {"at": now, "kind": kind, "profile": self.profile, **fields}
        events = list(self.store.runtime_get(EVENTS_KEY) or [])
        events.append(ev)
        self.store.runtime_set(EVENTS_KEY, events[-EVENTS_KEEP:], now)
        level = logging.INFO if kind in ("recovered", "peer_refreshed") else logging.WARNING
        log.log(level, "[자동손절 인증] %s", json.dumps(ev, ensure_ascii=False, default=str))

    # ── 복구 ────────────────────────────────────────────────────
    def recover(self, broker, where, exc) -> str | None:
        """인증 오류 기록 후 재시도에 쓸 토큰을 돌려준다 (없으면 None: 재시도하지 않는다)."""
        from web.kiwoom_holdings import _get_token, peek_token
        info = token_invalid(exc) or {}
        now, st = self.clock(), self._load()
        self._stat("auth_error", where)
        if not st.get("open"):
            st.update(open=True, first_error_at=now, first_error={"where": where, **info}, errors=0, forced=0,
                      cooldown_skips=0, recovered_at=None, last_result=None)
            self._event("auth_error_first", where=where, **info)
        st["errors"] = int(st.get("errors") or 0) + 1
        st.update(last_error_at=now, last_error={"where": where, **info})
        current = peek_token(self.profile, broker.config)
        if current and current != broker.token:
            # 다른 경로(다른 모드 브로커·화면 조회)가 이미 갱신했다: 새로 발급하지 않고 그 토큰으로 재시도한다.
            self._event("peer_refreshed", where=where)
            self._save()
            return current
        if self.forced_this_tick:
            self._stat("auth_skip_tick", where)
            self._save()
            return None
        if now < float(st.get("cooldown_until") or 0):
            st["cooldown_skips"] = int(st.get("cooldown_skips") or 0) + 1
            self._stat("auth_skip_cooldown", where)
            self._save()
            return None
        self.forced_this_tick = True
        st["forced"] = int(st.get("forced") or 0) + 1
        self._stat("token_force", where)
        reason = f"auth_error:{where}:{info.get('return_code') or info.get('http_status')}"
        try:
            token = _get_token(self.profile, broker.config, broker.client, force=True, reason=reason)
        except Exception as e:
            err = {"error_type": type(e).__name__, "http_status": getattr(e, "http_status", None),
                   "return_code": getattr(e, "return_code", None)}
            st.update(last_result="issue_failed", cooldown_until=now + self.cooldown_sec, last_issue_error=err)
            self._stat("auth_issue_fail", where)
            self._event("issue_failed", where=where, cooldown_sec=self.cooldown_sec, **err)
            self._save()
            return None
        st["pending"] = {"where": where, "at": now, "same_token": token == broker.token}
        self._save()
        return token

    def retried(self, where):
        self._stat("read_retry", where)

    def result(self, where, ok):
        """재시도 결과. ok=True 실제 응답 확인, False 인증 오류 지속, None 다른 오류(인증 복구 여부 미확인)."""
        now, st = self.clock(), self._load()
        same = (st.get("pending") or {}).get("same_token")
        if ok:
            self._stat("auth_recovery_ok", where)
            self._recovered(where, now)
            return
        if ok is False:
            self._stat("auth_recovery_fail", where)
            st.update(last_result="auth_persists", cooldown_until=now + self.cooldown_sec)
            self._event("auth_persists", where=where, same_token=same, cooldown_sec=self.cooldown_sec)
        else:
            st["last_result"] = "unverified"
            self._event("retry_other_error", where=where, same_token=same)
        self._save()

    def note_success(self, where):
        """재시도 없이 성공한 읽기 (다음 tick·다른 경로 갱신 뒤). 열린 장애가 있으면 실제 해제 시각으로 기록한다."""
        st = self._load()
        if st.get("open"):
            self._recovered(where, self.clock())

    def _recovered(self, where, now):
        st = self._state
        first = float(st.get("first_error_at") or now)
        incident = {"first_error_at": first, "recovered_at": now, "outage_sec": round(now - first, 3),
                    "errors": st.get("errors"), "forced": st.get("forced"), "cooldown_skips": st.get("cooldown_skips"),
                    "first_error": st.get("first_error"), "recovered_by": where,
                    "same_token": (st.get("pending") or {}).get("same_token")}
        self._stat_max("auth_outage_sec", where, incident["outage_sec"])
        self._state = {"open": False, "first_error_at": first, "recovered_at": now, "last_result": "recovered",
                       "cooldown_until": 0, "last_incident": incident}
        self._event("recovered", **{k: incident[k] for k in ("recovered_by", "outage_sec", "errors", "forced",
                                                              "same_token")})
        self._save()
