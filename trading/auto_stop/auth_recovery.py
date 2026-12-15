"""자동 손절 읽기 전용 API 의 인증 오류 복구 (M1)와 인증 장애 기록 (M2), API 안정성 보완.

- 대상: 시세(일반 감시·회복 조회·주문 직전)·잔고·주문 상태 대조·주문내역 조회. 주문·취소 API 는 재시도하지 않는다.
- 판정(token_invalid): 키움 업무 응답 코드 8005, HTTP 401, 그리고 운영 실측 형식인 HTTP 200 + return_code=3 + 메시지 안의
  명시적 '8005:Token이 유효하지 않' (2026-12-14 G7). 다른 return_code=3 오류는 아니다. HTTP 403·그 밖의 권한 오류는 토큰
  만료로 보지 않는다.
  구조화 속성(kiwoom_readonly._parse_response 의 kind/http_status/return_code)을 우선하고, 속성이 없는 기존 형식의
  오류는 '(8005)'·'Token이 유효하지 않' 문구만 인정한다 (web.kiwoom_holdings._is_invalid_token_error 와 같은 해석).
- 복구: web.kiwoom_holdings.get_token_entry(force=True, stale_gen=실패한 요청의 토큰 세대) 로 재발급 → 브로커 토큰 갱신
  → 실패한 조회 1회 재시도. 재시도한 조회가 실제 응답을 돌려줘야 복구로 본다. 토큰 발급 성공만으로 복구로 보지 않는다.
  다른 경로가 이미 새 세대를 발급했으면 새로 발급하지 않고 그 토큰을 쓴다 (토큰 문자열이 같아도 세대로 구분).
- 발급 실패 대응 통일: 최초 발급(빈 캐시·만료 캐시)과 강제 재발급 모두 실패 원인·발급 시도 시각을 남기고 cooldown 을
  건다. 재조회가 인증 오류·timeout·429·5xx·그 밖의 오류로 끝나 인증 복구를 확인하지 못해도 cooldown 을 건다.
  cooldown 은 실패를 확인한 시각부터 계산하고 저널 runtime 에 남아 tick·재시작을 넘어 유지된다. cooldown 중에는 캐시에
  유효 토큰이 없을 때의 최초 발급도 하지 않는다 (issue_gate). 다른 경로가 이미 확보한 유효 캐시 토큰은 그대로 쓴다.
- 제한: 한 tick·한 인증 프로필당 강제 재발급 1회 (LIVE·SHADOW 가 같은 프로필이면 함께 1회). cooldown 기본 60초
  (AUTO_STOP_US_AUTH_COOLDOWN_SEC)는 키움 공식 호출 제한이 아니라 반복 발급을 막는 내부 운영 정책이다.
- 장애 해제: 인증 오류를 받은 조회 대상(failing: 시세는 종목별 'quote:CINF', 그 밖은 조회 유형)마다 따로 기록하고,
  그 대상의 실제 응답으로만 지운다. 발급 실패('token_issue')는 어떤 조회든 실제 응답이 오면 지운다. 실패 대상이 모두
  지워져야 장애를 해제하고 cooldown 을 푼다. 다른 종목·다른 조회 유형의 성공만으로는 해제하지 않는다.
  인증 해제와 유효 시세 판단은 별개다 (시세 검증·종목 장애 회복 조건은 quote_health 가 그대로 판단한다).
- 기록: 저널 runtime `auth_state:{profile}`(현재 장애 상태·실패 대상·직전 장애 요약)·`auth_events`(최근 50건), 일별 통계,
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
# 운영 실측 형식 (2026-12-14 S01 G7, 시세 오류 172건): HTTP 200 + return_code=3 +
# return_msg "인증에 실패했습니다[8005:Token이 유효하지 않습니다]". return_code=3 만으로는 판정하지 않고,
# 메시지 안에 독립된 코드 8005 바로 뒤에 ':' 와 토큰 무효 문구가 있어야 한다 (18005·'주문번호 8005' 등은 제외).
_RC3_TOKEN_TEXT = re.compile(r"(?<!\d)8005\s*:\s*Token이 유효하지 않")


def token_invalid(exc) -> dict | None:
    """토큰 무효로 확인된 오류면 {http_status, return_code[, auth_code]}, 아니면 None. 감싼 예외(__cause__)까지 본다."""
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
            if kind == "api" and status == 200 and str(code) == "3" and _RC3_TOKEN_TEXT.search(str(e)):
                return {"http_status": 200, "return_code": "3", "auth_code": "8005"}
            if kind is None and status is None and code is None and _TOKEN_TEXT.search(str(e)):
                return {"http_status": None, "return_code": "8005"}
        e = e.__cause__
    return None


def responded(exc) -> bool:
    """재조회 예외가 '증권사가 토큰을 받아들이고 응답했다'는 증거인지 (시세 내용 오류·8005 외 업무 응답 코드)."""
    seen, e = set(), exc
    while e is not None and id(e) not in seen:
        seen.add(id(e))
        if getattr(e, "responded", False):
            return True
        if isinstance(e, KiwoomError) and getattr(e, "kind", None) == "api" \
                and str(getattr(e, "return_code", None)) != "8005" and not token_invalid(e):
            return True
        e = e.__cause__
    return False


ISSUE_TARGET = "token_issue"
FAILING_KEEP = 50
MIN_RECOVERY_BUDGET_SEC = 2.0      # 재발급 + 재조회 1건을 보낼 최소 예산


class IssueDeferred(KiwoomError):
    """발급 cooldown 중이라 최초 발급을 하지 않음 (HTTP 요청 없음)."""


def _kind(target) -> str:
    return str(target).split(":", 1)[0]


class AuthRecovery:
    """tick 하나 동안 쓰는 인증 복구 상태. 장애 상태·실패 대상·cooldown 은 저널 runtime 에 남아 tick·재시작을 넘어
    유지된다."""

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
        level = logging.INFO if kind in ("recovered", "peer_refreshed", "target_recovered") else logging.WARNING
        log.log(level, "[자동손절 인증] %s", json.dumps(ev, ensure_ascii=False, default=str))

    def _open(self, now, target, info):
        st = self._load()
        if not st.get("open"):
            st.update(open=True, first_error_at=now, first_error={"where": target, **info}, errors=0, forced=0,
                      cooldown_skips=0, recovered_at=None, last_result=None, failing={})
            self._event("auth_error_first", where=target, **info)
        st["errors"] = int(st.get("errors") or 0) + 1
        st.update(last_error_at=now, last_error={"where": target, **info})
        failing = st.get("failing")
        if not isinstance(failing, dict):
            failing = st["failing"] = {}
        rec = failing.get(target) or {"first_at": now, "count": 0}
        rec.update(count=int(rec.get("count") or 0) + 1, last_at=now, **{k: v for k, v in info.items() if v is not None})
        failing[target] = rec
        if len(failing) > FAILING_KEEP:
            for k in sorted(failing, key=lambda k: failing[k].get("last_at") or 0)[:len(failing) - FAILING_KEEP]:
                failing.pop(k, None)

    def in_cooldown(self) -> bool:
        return self.clock() < float(self._load().get("cooldown_until") or 0)

    def _cooldown(self, now):
        """cooldown 은 실패를 확인한 시각부터 계산한다 (이미 더 늦게 끝나는 cooldown 은 줄이지 않는다)."""
        st = self._load()
        st["cooldown_until"] = max(float(st.get("cooldown_until") or 0), now + self.cooldown_sec)

    # ── 발급 ────────────────────────────────────────────────────
    def issue_gate(self, target=ISSUE_TARGET):
        """최초 발급(캐시에 유효 토큰이 없을 때) 직전에 부르는 검사. cooldown 중이면 발급하지 않는다."""
        def gate():
            st = self._load()
            if self.clock() < float(st.get("cooldown_until") or 0):
                st["cooldown_skips"] = int(st.get("cooldown_skips") or 0) + 1
                self._stat("auth_skip_cooldown", _kind(target))
                self._save()
                err = IssueDeferred("토큰 발급 cooldown 중이라 발급하지 않습니다.")
                err.kind, err.token_issue, err.deferred = "token_skip", True, True
                raise err
        return gate

    def issue_failed(self, target, exc, *, forced=False):
        """발급 실패 (최초·강제 공통). 원인·발급 시도 시각·실패 확인 시각을 남기고 cooldown 을 건다."""
        now = self.clock()
        err = {"where": target, "issue_kind": "force" if forced else "normal", "error_type": type(exc).__name__,
               "http_status": getattr(exc, "http_status", None), "return_code": getattr(exc, "return_code", None),
               "requested_at": getattr(exc, "token_requested_at", None), "failed_at": now,
               "peer_failed": bool(getattr(exc, "peer_failed", False))}
        if not forced:
            self._open(now, ISSUE_TARGET, {"http_status": err["http_status"], "return_code": err["return_code"]})
        st = self._load()
        self._cooldown(now)
        st.update(last_result="issue_failed", last_issue_error=err)
        self._stat("auth_issue_fail", _kind(target))
        self._event("issue_failed", cooldown_sec=self.cooldown_sec,
                    **{k: v for k, v in err.items() if k != "failed_at"})
        self._save()

    # ── 복구 ────────────────────────────────────────────────────
    def recover(self, broker, target, exc, *, budget_left=None):
        """인증 오류 기록 후 재시도에 쓸 TokenEntry 를 돌려준다 (없으면 None: 재시도하지 않는다)."""
        from web.kiwoom_holdings import get_token_entry, peek_entry
        info = token_invalid(exc) or {}
        now, kind = self.clock(), _kind(target)
        self._stat("auth_error", kind)
        self._open(now, target, info)
        st = self._load()
        used_gen = getattr(broker, "token_gen", None)
        current = peek_entry(self.profile, broker.config)
        if current is not None and ((used_gen is not None and current.gen != used_gen)
                                    or (used_gen is None and current.token != broker.token)):
            # 다른 경로(다른 모드 브로커·화면 조회)가 이미 새 세대를 발급했다: 새로 발급하지 않고 그 토큰으로 재시도한다.
            self._event("peer_refreshed", where=target)
            self._save()
            return current
        if self.forced_this_tick:
            self._stat("auth_skip_tick", kind)
            self._save()
            return None
        if now < float(st.get("cooldown_until") or 0):
            st["cooldown_skips"] = int(st.get("cooldown_skips") or 0) + 1
            self._stat("auth_skip_cooldown", kind)
            self._save()
            return None
        if budget_left is not None and budget_left < MIN_RECOVERY_BUDGET_SEC:
            # 조회 시간 예산이 남지 않았다: 이 조회에서는 재발급하지 않는다 (다음 조회·다음 tick 에서 복구)
            self._stat("auth_skip_budget", kind)
            self._save()
            return None
        self.forced_this_tick = True
        st["forced"] = int(st.get("forced") or 0) + 1
        self._stat("token_force", kind)
        reason = f"auth_error:{kind}:{info.get('return_code') or info.get('http_status')}"
        lock_timeout = None if budget_left is None else max(0.0, budget_left - MIN_RECOVERY_BUDGET_SEC / 2)
        try:
            entry = get_token_entry(self.profile, broker.config, broker.client, force=True, reason=reason,
                                    stale_gen=used_gen, lock_timeout=lock_timeout)
        except Exception as e:
            if getattr(e, "not_sent", False):
                # 잠금 대기·조회 예산 때문에 발급 요청을 보내지 않았다: 발급 실패가 아니다 (cooldown 없음)
                self.forced_this_tick = False
                st["forced"] = max(0, int(st.get("forced") or 0) - 1)
                self._stat("auth_skip_budget", kind)
                self._save()
                return None
            self.issue_failed(target, e, forced=True)
            return None
        if not entry.issued:
            self._event("peer_refreshed", where=target, waited=True)
        st = self._load()
        st["pending"] = {"where": target, "at": now, "same_token": entry.token == broker.token,
                         "issued": entry.issued}
        self._save()
        return entry

    def retried(self, target):
        self._stat("read_retry", _kind(target))

    def result(self, target, ok, note=None):
        """재시도 결과. ok=True 실제 응답 확인, False 인증 오류 지속, None 인증 외 오류·예산 소진(인증 복구 미확인).
        복구를 확인하지 못하면(False·None) 확인 시각부터 cooldown 을 건다."""
        now, st, kind = self.clock(), self._load(), _kind(target)
        same = (st.get("pending") or {}).get("same_token")
        if ok:
            self._stat("auth_recovery_ok", kind)
            self._resolve(target, now)
            return
        self._cooldown(now)
        if ok is False:
            self._stat("auth_recovery_fail", kind)
            st["last_result"] = "auth_persists"
            self._event("auth_persists", where=target, same_token=same, cooldown_sec=self.cooldown_sec)
        else:
            self._stat("auth_recovery_unverified", kind)
            st["last_result"] = "unverified"
            self._event("retry_other_error", where=target, same_token=same, cooldown_sec=self.cooldown_sec,
                        note=note)
        self._save()

    def note_success(self, target):
        """재시도 없이 성공한 읽기. 그 대상(또는 발급 실패)이 실패 목록에 있을 때만 지운다."""
        st = self._load()
        if not st.get("open"):
            return
        failing = st.get("failing")
        if failing is None or target in failing or ISSUE_TARGET in failing:
            self._resolve(target, self.clock())

    def _resolve(self, target, now):
        st = self._load()
        failing = st.get("failing")
        if isinstance(failing, dict):
            failing.pop(target, None)
            failing.pop(ISSUE_TARGET, None)      # 실제 응답이 왔다 = 토큰 발급 문제는 풀렸다
            if failing:
                # 다른 대상의 인증 오류가 남아 있다: 장애·cooldown 유지
                self._event("target_recovered", where=target, remaining=sorted(failing)[:10])
                self._save()
                return
        if st.get("open"):
            self._recovered(target, now)
        else:
            self._save()

    def prune(self, active_targets):
        """더 이상 조회·대조하지 않는 대상(관리 종료 종목의 시세, 끝난 주문의 상태 조회)을 실패 목록에서 뺀다.
        실제 복구가 아니라 '관측 종료'다: 복구 통계를 올리지 않고 cooldown 도 풀지 않으며 장애 이력은 남긴다.
        남은 실패 대상이 없으면 장애를 '관측 종료'로 닫는다 (인증 정상 확인으로 기록하지 않는다)."""
        st = self._load()
        failing = st.get("failing")
        if not st.get("open") or not isinstance(failing, dict):
            return
        ended = [t for t in failing if _kind(t) in ("quote", "orders", "status") and t not in active_targets]
        if not ended:
            return
        now = self.clock()
        history = list(st.get("ended_targets") or [])
        for t in ended:
            failing.pop(t, None)
            history.append({"target": t, "ended_at": now})
            self._stat("auth_observation_ended", _kind(t))
        st["ended_targets"] = history[-FAILING_KEEP:]
        self._event("observation_ended", targets=ended, remaining=sorted(failing)[:10])
        if failing:
            self._save()
            return
        first = float(st.get("first_error_at") or now)
        incident = {"first_error_at": first, "closed_at": now, "observed_sec": round(now - first, 3),
                    "closed_by": "observation_ended", "verified": False, "ended_targets": ended,
                    "errors": st.get("errors"), "forced": st.get("forced"), "cooldown_skips": st.get("cooldown_skips"),
                    "first_error": st.get("first_error"), "last_issue_error": st.get("last_issue_error")}
        self._state = {"open": False, "first_error_at": first, "recovered_at": None, "last_result": "observation_ended",
                       "cooldown_until": st.get("cooldown_until") or 0, "failing": {},
                       "ended_targets": st["ended_targets"], "last_incident": incident}
        self._save()

    def _recovered(self, where, now):
        st = self._state
        first = float(st.get("first_error_at") or now)
        incident = {"first_error_at": first, "recovered_at": now, "outage_sec": round(now - first, 3),
                    "errors": st.get("errors"), "forced": st.get("forced"), "cooldown_skips": st.get("cooldown_skips"),
                    "first_error": st.get("first_error"), "recovered_by": where,
                    "same_token": (st.get("pending") or {}).get("same_token"),
                    "last_issue_error": st.get("last_issue_error")}
        self._stat_max("auth_outage_sec", _kind(where), incident["outage_sec"])
        self._state = {"open": False, "first_error_at": first, "recovered_at": now, "last_result": "recovered",
                       "cooldown_until": 0, "failing": {}, "last_incident": incident}
        self._event("recovered", **{k: incident[k] for k in ("recovered_by", "outage_sec", "errors", "forced",
                                                              "same_token")})
        self._save()
