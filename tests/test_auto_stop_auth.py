"""M1·M2 (2026-11-29): 자동 손절 읽기 전용 API 의 인증 오류 자동 복구와 토큰·인증 장애 기록.

실제 키움 API 를 쓰지 않는다. 모의 키움 서버(AuthServer)가 토큰 유효성·업무 응답 코드·HTTP 상태를 흉내 내고, 실제
LiveStopSellBroker·ShadowBroker·web.kiwoom_holdings._get_token 경로를 그대로 탄다. 실주문·실취소 없음."""
import json
import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

import web.kiwoom_holdings as kh
from tests.auto_stop_fakes import Harness, ts
from tests.test_auto_stop_review4 import SHADOW_ENV
from trading.auto_stop import brokers as B
from trading.auto_stop.auth_recovery import AuthRecovery, token_invalid
from trading.auto_stop.brokers import LiveStopSellBroker, ShadowBroker
from trading.auto_stop.us_calendar import NEW_YORK
from trading.kiwoom_orders import OrderUnknown
from trading.kiwoom_readonly import KiwoomConfig, KiwoomError, _tagged

KST = timezone(timedelta(hours=9))
CFG = KiwoomConfig("APPKEY-fake-0001", "APPSECRET-fake-0001", "real", 10.0)
SECRETS = ("APPKEY-fake-0001", "APPSECRET-fake-0001")
T0 = ts(2026, 11, 23, 10, 0)


class Resp:
    status_code = 200


class Session:
    def __init__(self):
        self.calls = []

    def post(self, url, headers=None, **kw):
        self.calls.append((headers or {}).get("api-id") or "token")
        return Resp()


class AuthServer:
    """모의 키움. valid: 현재 유효 토큰 집합. issue_plan: 다음 발급들이 돌려줄 토큰 (비면 TOKEN-n 새로 생성)."""

    def __init__(self, clock, fake):
        self.clock, self.fake = clock, fake
        self.valid, self.issued, self.n = set(), [], 0
        self.issue_plan, self.reject_mode = [], "8005"   # 8005 | 401 | 403
        self.issue_error = None
        self.heal_on_issue = True                       # 발급한 토큰을 유효로 만든다

    def issue(self):
        if self.issue_error:
            raise self.issue_error
        if self.issue_plan:
            tok = self.issue_plan.pop(0)
        else:
            self.n += 1
            tok = f"TOKEN-{self.n:04d}-" + "x" * 24
        if self.heal_on_issue:
            self.valid.add(tok)
        self.issued.append(tok)
        exp = datetime.now(KST) + timedelta(hours=23)       # 캐시 TTL 은 실제 시계 기준 (_token_ttl_seconds)
        return {"token": tok, "expires_dt": exp.strftime("%Y%m%d%H%M%S"), "token_type": "bearer"}

    def check(self, token, api):
        if token in self.valid:
            return
        if self.reject_mode == "401":
            raise _tagged(KiwoomError(f"{api} HTTP 오류: 401"), kind="http", http_status=401)
        if self.reject_mode == "403":
            raise _tagged(KiwoomError(f"{api} HTTP 오류: 403"), kind="http", http_status=403)
        raise _tagged(KiwoomError(f"{api} 실패 (8005): Token이 유효하지 않습니다"), kind="api", http_status=200,
                      return_code="8005")

    def kill_all(self):
        self.valid.clear()


class AuthClient:
    def __init__(self, server):
        self.server, self.config, self.session = server, CFG, Session()

    def issue_token(self):
        self.session.post("token")
        return self.server.issue()

    def get_overseas_orderbook(self, token, *, exchange, ticker):
        self.session.post("q", headers={"api-id": "usa20101"})
        self.server.check(token, "usa20101")
        f = self.server.fake
        now = datetime.fromtimestamp(self.server.clock(), NEW_YORK)
        return {"quote": {"stk_cd": ticker, "stex_tp": exchange, "cur_prc": str(f.price),
                          "dt": now.strftime("%Y%m%d"), "bid_tm": now.strftime("%H:%M")}}

    def get_overseas_account_balance(self, token):
        self.session.post("b", headers={"api-id": "ust21070"})
        self.server.check(token, "ust21070")
        rows = [{"stk_cd": t, "poss_qty": str(h["qty"]), "sell_alowq": str(h["sellable"]),
                 "frgn_stk_book_uv": str(h.get("avg_cost") or "60")} for t, h in self.server.fake.holding.items()]
        return {"complete": True, "holdings": rows}


class AuthEvidence:
    def __init__(self, server, client, token):
        self.server, self.client, self.token = server, client, token

    def history(self, day):
        self.client.session.post("h", headers={"api-id": "ust21150"})
        self.server.check(self.token, "ust21150")
        return []

    def lookup(self, intent):
        self.client.session.post("h", headers={"api-id": "ust21150"})
        self.server.check(self.token, "ust21150")
        return {"order_number": intent["order_number"], "state": "OPEN", "filled_quantity": 0,
                "remaining_quantity": intent["quantity"]}


class Orders:
    def __init__(self):
        self.sells, self.cancels = [], []

    def sell_us_limit(self, token, **kw):
        self.sells.append(token)
        raise OrderUnknown("접수 여부 불명 (테스트)")

    def cancel_us_order(self, token, **kw):
        self.cancels.append(token)
        raise OrderUnknown("취소 접수 여부 불명 (테스트)")


@pytest.fixture(autouse=True)
def _clean_token_cache():
    kh._TOKEN_CACHE.clear(); kh._LAST_TOKEN.clear(); kh.drain_token_events()
    yield
    kh._TOKEN_CACHE.clear(); kh._LAST_TOKEN.clear(); kh.drain_token_events()


def make_reader(server, *, orders=None):
    """runner.live_reader 와 같은 순서: 프로세스 토큰 캐시에서 토큰을 받아 조회 전용 브로커를 만든다."""
    client = AuthClient(server)
    token = kh._get_token("account1", CFG, client, reason="auto_stop_tick")
    return LiveStopSellBroker(CFG, client=client, token=token, evidence=AuthEvidence(server, client, token),
                              orders=orders, allow_orders=orders is not None)


def auth_harness(tmp_path, monkeypatch, *, tickers=("CINF",)):
    holder = {}
    h = Harness(tmp_path, monkeypatch, env=SHADOW_ENV, mode="SHADOW", price_interval_sec=60,
                factory=lambda mode: holder["f"](mode))
    server = AuthServer(h.clock, h.broker)
    h.server, h.made = server, []
    h.set(balance_sync_sec=300)            # 잔고는 첫 tick 에만: 인증 오류를 시세 경로에서 먼저 만나게 한다

    def factory(mode):
        reader = make_reader(server)
        h.made.append(reader)
        return ShadowBroker(reader, "IMMEDIATE") if mode == "SHADOW" else reader
    holder["f"] = factory
    h.broker.price = Decimal("50")
    h.clock.set(T0)
    for t in tickers:
        h.broker.holding[t] = {"qty": 10, "sellable": 10, "avg_cost": Decimal("60")}
        h.add(mode="SHADOW", ticker=t)
    return h


def run(h, n=1, step=30):
    for _ in range(n):
        h.tick()
        h.clock.advance(step)


def stat(h, metric, day="2026-11-23"):
    with h.store.tx() as db:
        return {r["key"]: r["value"] for r in db.execute(
            "SELECT key, value FROM auto_stop_daily_stats WHERE day=? AND mode='SHADOW' AND metric=?", (day, metric))}


def auth_state(h):
    return h.store.runtime_get("auth_state:account1") or {}


def forced(h):
    return [e for e in (h.store.runtime_get("auth_token_events") or []) if e.get("kind") == "force"]


# ═════════════════════ 판정 기준 ═════════════════════
def test_token_invalid_detection():
    assert token_invalid(_tagged(KiwoomError("x 실패 (8005): Token"), kind="api", return_code="8005"))
    assert token_invalid(_tagged(KiwoomError("x HTTP 오류: 401"), kind="http", http_status=401))
    assert not token_invalid(_tagged(KiwoomError("x HTTP 오류: 403"), kind="http", http_status=403))
    assert not token_invalid(_tagged(KiwoomError("x 실패 (1903): 없음"), kind="api", return_code="1903"))
    assert not token_invalid(_tagged(KiwoomError("x HTTP 오류: 429"), kind="http", http_status=429))
    wrapped = B.QuoteUnavailable("T: 시세 조회 실패")
    wrapped.__cause__ = _tagged(KiwoomError("x 실패 (8005): Token"), kind="api", return_code="8005")
    assert token_invalid(wrapped)                                # 감싼 예외의 원인까지 본다
    assert token_invalid(KiwoomError("usa20101 실패 (8005): Token이 유효하지 않습니다"))  # 구조화 속성 없는 기존 형식


# ═════════════════════ 정상·복구 ═════════════════════
def test_normal_token_no_extra_issue(tmp_path, monkeypatch):
    h = auth_harness(tmp_path, monkeypatch)
    run(h, 6)
    assert len(h.server.issued) == 1 and forced(h) == []         # 정상 토큰: 추가 발급 0회
    assert stat(h, "quote_ok") and not stat(h, "auth_error")


@pytest.mark.parametrize("mode", ["8005", "401"])
def test_quote_auth_error_recovers_with_new_token(tmp_path, monkeypatch, mode):
    h = auth_harness(tmp_path, monkeypatch)
    run(h, 2)
    h.server.reject_mode = mode
    h.server.kill_all()                                          # 기존 토큰 무효화 (다음 발급은 새 토큰)
    ok_before = sum(stat(h, "quote_ok").values())
    run(h, 2)
    assert len(forced(h)) == 1 and forced(h)[0]["same_as_previous"] is False
    assert sum(stat(h, "quote_ok").values()) > ok_before    # 재발급 후 실제 유효 시세로 정상 감시
    assert stat(h, "auth_error") and stat(h, "auth_recovery_ok") == {"quote": 1.0}
    assert stat(h, "read_retry") == {"quote": 1.0} and not stat(h, "quote_fail")
    assert sum(stat(h, "pos_auth_recovered_watch").values()) == 1  # 재시도 후 복구된 슬롯은 따로 센다
    st = auth_state(h)
    assert st["open"] is False and st["recovered_at"] >= st["first_error_at"]
    assert st["last_incident"]["outage_sec"] >= 0


def test_403_does_not_reissue(tmp_path, monkeypatch):
    h = auth_harness(tmp_path, monkeypatch)
    run(h, 1)
    h.server.reject_mode = "403"
    h.server.kill_all()
    run(h, 3)
    assert forced(h) == [] and len(h.server.issued) == 1         # 403 은 토큰 만료로 보지 않는다
    assert stat(h, "quote_fail") and not stat(h, "auth_error")


def test_balance_auth_error_recovers(tmp_path, monkeypatch):
    h = auth_harness(tmp_path, monkeypatch)
    run(h, 1)
    h.server.kill_all()
    assert h.store.acquire_lease("w1", h.clock(), 90)
    h.engine._auth = h.engine._new_auth()
    for b in h.engine._brokers.values():
        b.attach_auth(h.engine._auth)
    out = h.engine._balance_sync(force=True, mode="SHADOW")
    assert out and out["CINF"]["qty"] == 10
    h.engine._end_tick()
    assert len(forced(h)) == 1 and stat(h, "auth_recovery_ok") == {"balance": 1.0}


def _live_broker(h, server, orders=None):
    rec = AuthRecovery(h.store, h.clock, profile="account1", cooldown_sec=60, stat=lambda m, k: None)
    b = make_reader(server, orders=orders)
    b.attach_auth(rec)
    return b, rec


def test_status_and_order_history_auth_error_recover(tmp_path, monkeypatch):
    h = auth_harness(tmp_path, monkeypatch)
    server = h.server
    b, _ = _live_broker(h, server)
    old = b.token
    server.kill_all()
    row = b.status({"id": 1, "order_number": "5000", "ticker": "CINF", "requested_qty": 10, "limit_price": "49",
                    "sent_at": T0, "created_at": T0})
    assert row["state"] == "OPEN" and b.token != old and b.evidence.token == b.token   # 주문 대조 토큰 일관성
    server.kill_all()
    b2, _ = _live_broker(h, server)                              # 다음 tick (새 복구 객체)
    assert b2.day_orders("CINF") == [] and b2.evidence.token == b2.token
    assert len([e for e in kh._TOKEN_EVENTS if e["kind"] == "force"]) == 2


def test_recovery_quote_keeps_existing_recovery_rule(tmp_path, monkeypatch):
    """종목 장애 중 인증 복구 1회 성공만으로 정상(OK) 복귀하지 않는다: 기존 회복 확인 조건 유지."""
    from trading.auto_stop import quote_health as QH
    h = auth_harness(tmp_path, monkeypatch)
    run(h, 1)
    h.server.reject_mode = "403"
    h.server.kill_all()
    run(h, 12)                                                   # 403 연속 → 종목 장애
    health = h.store.runtime_get("quote_health:SHADOW")
    assert next(iter(health.values()))["state"] != QH.OK
    h.server.reject_mode = "8005"                                # 이제 토큰 무효로 응답 → 재발급 후 회복 조회 성공
    for _ in range(30):
        run(h, 1)
        if forced(h):
            break
    assert len(forced(h)) == 1 and stat(h, "auth_recovery_ok")
    health = h.store.runtime_get("quote_health:SHADOW")
    assert next(iter(health.values()))["state"] != QH.OK         # 회복 확인 횟수를 채우기 전에는 정상 복귀하지 않음


# ═════════════════════ 반복 인증 장애 ═════════════════════
def test_same_token_returned_and_query_ok(tmp_path, monkeypatch):
    h = auth_harness(tmp_path, monkeypatch)
    run(h, 1)
    tok = h.server.issued[0]
    h.server.valid.discard(tok)                                  # 일시적으로 거부된 뒤 같은 토큰 재반환·정상 조회
    h.server.issue_plan = [tok]
    run(h, 2)
    f = forced(h)
    assert len(f) == 1 and f[0]["same_as_previous"] is True
    assert stat(h, "auth_recovery_ok") and auth_state(h)["open"] is False


def test_same_token_returned_auth_persists(tmp_path, monkeypatch):
    h = auth_harness(tmp_path, monkeypatch)
    run(h, 1)
    tok = h.server.issued[0]
    h.server.kill_all()
    h.server.heal_on_issue = False
    h.server.issue_plan = [tok, tok]
    run(h, 2)                                                    # 다음 시세 슬롯(+60초)까지
    f = forced(h)
    assert len(f) == 1 and f[0]["same_as_previous"] is True
    assert stat(h, "auth_recovery_fail") == {"quote": 1.0} and stat(h, "quote_fail")
    st = auth_state(h)
    assert st["open"] is True and st["cooldown_until"] > h.clock() and st["last_result"] == "auth_persists"


def test_new_token_auth_persists(tmp_path, monkeypatch):
    h = auth_harness(tmp_path, monkeypatch)
    run(h, 1)
    h.server.kill_all()
    h.server.heal_on_issue = False                               # 새 토큰도 거부
    run(h, 2)
    assert len(forced(h)) == 1 and forced(h)[0]["same_as_previous"] is False
    assert stat(h, "auth_recovery_fail") and auth_state(h)["open"] is True


def test_issue_api_failure(tmp_path, monkeypatch):
    h = auth_harness(tmp_path, monkeypatch)
    run(h, 1)
    h.server.kill_all()
    h.server.issue_error = _tagged(KiwoomError("OAuth 토큰 발급 HTTP 오류: 500"), kind="http", http_status=500)
    run(h, 2)
    f = forced(h)
    assert len(f) == 1 and f[0]["ok"] is False and f[0]["http_status"] == 500
    assert stat(h, "auth_issue_fail") and not stat(h, "read_retry")   # 발급 실패: 조회 재시도 없음
    assert auth_state(h)["last_result"] == "issue_failed" and auth_state(h)["cooldown_until"] > h.clock()


def test_multiple_tickers_single_reissue(tmp_path, monkeypatch):
    h = auth_harness(tmp_path, monkeypatch, tickers=("CINF", "EVRG"))
    run(h, 1)
    h.server.kill_all()
    run(h, 2)
    assert len(forced(h)) == 1                                   # 같은 tick·같은 프로필: 강제 재발급 1회
    assert sum(stat(h, "quote_ok").values()) >= 4


def test_multi_tick_cooldown_then_recovery(tmp_path, monkeypatch):
    h = auth_harness(tmp_path, monkeypatch)
    run(h, 1)
    h.server.kill_all()
    h.server.heal_on_issue = False
    first = h.clock()
    run(h, 3)                                                    # +60s 강제 1회(실패), +90s cooldown 으로 재발급 생략
    assert len(forced(h)) == 1 and stat(h, "auth_skip_cooldown")
    assert auth_state(h)["cooldown_skips"] >= 1 and auth_state(h)["open"] is True
    h.server.heal_on_issue = True                                # 장애 해소
    run(h, 2)                                                    # +120s cooldown 종료 → 재발급·실제 조회로 복구
    assert len(forced(h)) == 2 and auth_state(h)["open"] is False
    inc = auth_state(h)["last_incident"]
    assert inc["first_error_at"] >= first and inc["recovered_at"] - inc["first_error_at"] == inc["outage_sec"]
    assert inc["forced"] == 2 and inc["cooldown_skips"] >= 1
    assert stat(h, "auth_outage_sec")


def test_live_and_shadow_share_profile_single_issue(tmp_path, monkeypatch):
    """같은 tick 에 다른 모드 브로커가 인증 오류를 만나면, 이미 갱신된 캐시 토큰을 쓰고 새로 발급하지 않는다."""
    h = auth_harness(tmp_path, monkeypatch)
    run(h, 1)
    h.server.kill_all()
    eng = h.engine
    assert h.store.acquire_lease("w1", h.clock(), 90)
    eng._auth = eng._new_auth()
    shadow = eng._broker("SHADOW")
    live = make_reader(h.server)                                 # 다른 모드 브로커 (같은 프로필 account1)
    live.attach_auth(eng._auth)
    shadow.attach_auth(eng._auth)
    assert shadow.quote("CINF", "ND") and live.holdings()["CINF"]["qty"] == 10
    eng._end_tick()
    assert len(forced(h)) == 1 and live.token == shadow.reader.token


# ═════════════════════ 기존 안전 조건 ═════════════════════
def test_sell_and_cancel_unknown_not_retried(tmp_path, monkeypatch):
    h = auth_harness(tmp_path, monkeypatch)
    orders = Orders()
    b, _ = _live_broker(h, h.server, orders=orders)
    h.server.kill_all()
    with pytest.raises(OrderUnknown):
        b.sell("CINF", "ND", 1, Decimal("49"))
    with pytest.raises(OrderUnknown):
        b.cancel("CINF", "ND", "5000")
    assert len(orders.sells) == 1 and len(orders.cancels) == 1     # 주문·취소 자동 재시도 0회
    assert [e for e in kh._TOKEN_EVENTS if e["kind"] == "force"] == []   # 주문 경로는 재발급 대상 아님


def test_refreshed_token_used_for_next_order(tmp_path, monkeypatch):
    h = auth_harness(tmp_path, monkeypatch)
    orders = Orders()
    b, _ = _live_broker(h, h.server, orders=orders)
    h.server.kill_all()
    b.holdings()                                                 # 조회에서 재발급
    with pytest.raises(OrderUnknown):
        b.sell("CINF", "ND", 1, Decimal("49"))
    assert orders.sells == [b.token] and b.token in h.server.valid  # 이후 신규 주문은 갱신 토큰


def test_shadow_never_builds_order_client(tmp_path, monkeypatch):
    built = []
    real = B.KiwoomOrderClient
    monkeypatch.setattr(B, "KiwoomOrderClient", lambda *a, **k: built.append(1) or real(*a, **k))
    h = auth_harness(tmp_path, monkeypatch)
    run(h, 1)
    h.server.kill_all()
    run(h, 3)
    assert built == [] and all(r.orders is None for r in h.made)   # 토큰 갱신이 실주문 클라이언트를 만들지 않음
    assert len(h.broker.sells) == 0 and len(h.broker.cancels) == 0


def test_http_counts_preserved_through_refresh(tmp_path, monkeypatch):
    h = auth_harness(tmp_path, monkeypatch)
    run(h, 1)
    h.server.kill_all()
    run(h, 1)
    sent = sum(sum(1 for c in r.client.session.calls if c != "token") for r in h.made)
    tokens = sum(sum(1 for c in r.client.session.calls if c == "token") for r in h.made)
    counted = stat(h, "http_requests")
    assert counted.get("usa20101", 0) + counted.get("ust21070", 0) == sent   # 실패·재시도 요청 모두 집계
    assert counted.get("token", 0) == tokens - 1                 # 첫 토큰은 브로커 생성 전에 발급 (계측 밖)
    assert sum(stat(h, "token_issue").values()) == len(h.server.issued)


def test_no_secret_in_logs_or_journal(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    h = auth_harness(tmp_path, monkeypatch)
    run(h, 1)
    h.server.kill_all()
    h.server.heal_on_issue = False
    run(h, 3)
    with h.store.tx() as db:
        journal = json.dumps([dict(r) for r in db.execute("SELECT key, value FROM auto_stop_runtime")]) + \
            json.dumps([dict(r) for r in db.execute("SELECT * FROM auto_stop_alerts")])
    text = caplog.text + journal
    for secret in SECRETS + tuple(h.server.issued):
        assert secret not in text
    assert "Bearer" not in text
    events = h.store.runtime_get("auth_token_events")
    assert events and {"profile", "kind", "reason", "requested_at", "responded_at", "ok"} <= set(events[-1])
