"""S01 G7 (2026-12-14) P1: 실제 운영 인증 오류 형식 — HTTP 200 + return_code=3 + 메시지 안의 '8005:Token이 유효하지 않습니다'.

운영 로그의 시세 오류 172건이 이 형식이었고, token_invalid() 가 인식하지 못해 기존 재발급·복구 경로에 들어가지 못했다.
오류 객체는 실제 파서(KiwoomReadOnlyClient._parse_response)로 만든다. 실제 키움 API·실주문·운영 DB 를 쓰지 않는다.
"""
from decimal import Decimal

import pytest
import requests

import web.kiwoom_holdings as kh
from tests.test_auto_stop_auth import (  # noqa: F401  (_clean_token_cache: 프로세스 토큰 캐시 격리 autouse 픽스처)
    Orders, _clean_token_cache, _live_broker, auth_harness, auth_state, forced, run, stat)
from trading.auto_stop import quote_health as QH
from trading.auto_stop.auth_recovery import responded, token_invalid
from trading.kiwoom_orders import OrderUnknown
from trading.kiwoom_readonly import KiwoomError, KiwoomReadOnlyClient, _tagged

REAL_MSG = "인증에 실패했습니다[8005:Token이 유효하지 않습니다]"   # 기존 운영 실측 형식 (tests/test_kiwoom_token_cache.py)
SPACED_MSG = "8005: Token이 유효하지 않습니다"


class _Resp:
    def __init__(self, status, data):
        self.status_code, self._data = status, data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code))

    def json(self):
        return self._data


def parsed(status, code, msg, op="미국주식 호가 조회"):
    """실제 파서가 만드는 예외 (kind/http_status/return_code 태그 포함)."""
    with pytest.raises(KiwoomError) as e:
        KiwoomReadOnlyClient._parse_response(_Resp(status, {"return_code": code, "return_msg": msg}), op)
    return e.value


def use_return3(server, msg=REAL_MSG):
    """모의 서버가 무효 토큰에 실제 운영 형식(HTTP 200, return_code=3)으로 응답하게 한다."""
    def check(token, api):
        if token not in server.valid:
            raise parsed(200, 3, msg, op=api)
    server.check = check


# ═════════════════════ 판정 ═════════════════════
@pytest.mark.parametrize("msg", [REAL_MSG, SPACED_MSG, "[8005 : Token이 유효하지 않습니다.]"])
def test_return3_with_explicit_8005_token_message_is_token_invalid(msg):
    exc = parsed(200, 3, msg)
    assert (exc.kind, exc.http_status, exc.return_code) == ("api", 200, "3")
    info = token_invalid(exc)
    assert info and info["http_status"] == 200 and info["return_code"] == "3" and info["auth_code"] == "8005"
    wrapped = KiwoomError("T: 시세 조회 실패")
    wrapped.__cause__ = exc
    assert token_invalid(wrapped)                                 # 감싼 예외(__cause__)까지 본다
    assert not responded(exc)                                     # 재조회가 이 오류면 '응답 받음(복구)'이 아니다
    assert QH.classify(exc)["category"] == "auth"                  # 시세 장애 분류도 인증으로


@pytest.mark.parametrize("status,code,msg", [
    (200, 3, "조회할 자료가 없습니다"),                               # 다른 return_code=3 오류
    (200, 3, "주문번호 8005 를 찾을 수 없습니다"),                    # 관련 없는 숫자 8005
    (200, 3, "[18005:Token이 유효하지 않습니다]"),                   # 8005 가 독립 코드가 아님
    (200, 3, "[8005:처리 중 오류]"),                                 # 8005 뒤에 토큰 무효 문구가 없음
    (200, 3, "Token이 유효하지 않습니다"),                            # 명시적 8005 없음
    (200, 4, REAL_MSG),                                            # return_code 가 3 이 아님
    (200, 1501, REAL_MSG),
])
def test_other_errors_are_not_token_invalid(status, code, msg):
    exc = parsed(status, code, msg)
    assert token_invalid(exc) is None
    assert responded(exc)                                          # 증권사가 토큰을 받아들이고 업무 오류로 응답
    assert QH.classify(exc)["category"] == "kiwoom_api_error"


def test_http_and_existing_formats_unchanged():
    assert token_invalid(parsed(401, 3, REAL_MSG))["http_status"] == 401     # 기존 HTTP 401
    assert token_invalid(_tagged(KiwoomError("x 실패 (8005): Token"), kind="api", http_status=200,
                                 return_code="8005"))["return_code"] == "8005"   # 기존 상위 코드 8005
    assert token_invalid(KiwoomError("usa20101 실패 (8005): Token이 유효하지 않습니다"))  # 구조화 속성 없는 기존 형식
    for status in (403, 429, 500, 503):
        exc = parsed(status, 3, REAL_MSG)                          # HTTP 오류 본문은 보지 않는다 (기존과 같다)
        assert exc.kind == "http" and token_invalid(exc) is None
    assert token_invalid(requests.Timeout("t")) is None and token_invalid(requests.ConnectionError("c")) is None
    # 2xx 이지만 200 이 아닌 응답의 return_code=3 은 인증 오류로 확정하지 않는다
    assert token_invalid(_tagged(KiwoomError(f"x 실패 (3): {REAL_MSG}"), kind="api", http_status=206,
                                 return_code="3")) is None


# ═════════════════════ 수정 전 결함 재현 → 복구 ═════════════════════
def test_quote_return3_recovers_with_single_reissue_and_fresh_quote(tmp_path, monkeypatch):
    h = auth_harness(tmp_path, monkeypatch)
    use_return3(h.server)
    run(h, 2)
    h.server.kill_all()                                           # 기존 토큰 무효 (운영 형식 응답)
    ok_before = sum(stat(h, "quote_ok").values())
    h.broker.price = Decimal("51.25")                             # 복구 후 시세는 재조회 값이어야 한다
    run(h, 2)
    assert len(forced(h)) == 1                                    # 강제 재발급 1회
    assert stat(h, "auth_recovery_ok") == {"quote": 1.0} and stat(h, "read_retry") == {"quote": 1.0}
    assert sum(stat(h, "quote_ok").values()) > ok_before and not stat(h, "quote_fail")
    st = auth_state(h)
    assert st["open"] is False and st["last_incident"]["first_error"]["return_code"] == "3"
    pos = h.store.positions()[0]
    assert Decimal(pos["last_quote_price"]) == Decimal("51.25")   # 이전 시세(50) 재사용 없음
    assert h.orders() == []


def test_balance_status_history_return3_recover(tmp_path, monkeypatch):
    h = auth_harness(tmp_path, monkeypatch)
    use_return3(h.server)
    b, _ = _live_broker(h, h.server)
    old = b.token
    h.server.kill_all()
    assert b.holdings()["CINF"]["qty"] == 10 and b.token != old
    h.server.kill_all()
    b2, _ = _live_broker(h, h.server)
    row = b2.status({"id": 1, "order_number": "5000", "ticker": "CINF", "requested_qty": 10, "limit_price": "49",
                     "sent_at": 0, "created_at": 0})
    assert row["state"] == "OPEN" and b2.evidence.token == b2.token
    h.server.kill_all()
    b3, _ = _live_broker(h, h.server)
    assert b3.day_orders("CINF") == []
    assert len([e for e in kh._TOKEN_EVENTS if e["kind"] == "force"]) == 3


def test_multiple_tickers_return3_single_reissue(tmp_path, monkeypatch):
    h = auth_harness(tmp_path, monkeypatch, tickers=("CINF", "EVRG"))
    use_return3(h.server)
    run(h, 1)
    h.server.kill_all()
    run(h, 2)
    assert len(forced(h)) == 1                                    # 같은 tick·같은 프로필: 중복 발급 없음
    assert sum(stat(h, "quote_ok").values()) >= 4


def _persisting_outage(tmp_path, monkeypatch, return3):
    tmp_path.mkdir()
    h = auth_harness(tmp_path, monkeypatch)
    if return3:
        use_return3(h.server)
    run(h, 1)
    h.server.kill_all()
    h.server.heal_on_issue = False                                # 새 토큰도 같은 형식으로 거부
    h.broker.price = Decimal("40")                                # 손절가(45) 아래여도 유효 시세가 없으면 매도 없음
    run(h, 6)
    return h


def test_return3_persists_is_not_counted_as_recovered_and_blocks_orders(tmp_path, monkeypatch):
    h = _persisting_outage(tmp_path / "r3", monkeypatch, True)
    assert stat(h, "auth_recovery_fail") and not stat(h, "auth_recovery_ok")   # 재조회도 같은 오류: 복구 아님
    st = auth_state(h)
    assert st["open"] is True and st["cooldown_until"] > 0 and stat(h, "auth_skip_cooldown")
    assert h.orders() == [] and h.store.positions()[0]["state"] == "ACTIVE"    # 신규 주문 보류
    kh._TOKEN_CACHE.clear(); kh._LAST_TOKEN.clear(); kh.drain_token_events()
    base = _persisting_outage(tmp_path / "8005", monkeypatch, False)
    # 재발급 횟수·cooldown 생략·실패 기록이 기존 8005 형식과 같다 (기존 복구 제한 그대로)
    assert len(forced(h)) == len(forced(base))
    for metric in ("auth_recovery_fail", "auth_skip_cooldown", "read_retry", "auth_error"):
        assert stat(h, metric) == stat(base, metric), metric


def test_cooldown_limit_then_recovery_return3(tmp_path, monkeypatch):
    h = auth_harness(tmp_path, monkeypatch)
    use_return3(h.server)
    run(h, 1)
    h.server.kill_all()
    h.server.heal_on_issue = False
    run(h, 3)
    assert len(forced(h)) == 1 and stat(h, "auth_skip_cooldown")
    h.server.heal_on_issue = True
    run(h, 2)
    assert len(forced(h)) == 2 and auth_state(h)["open"] is False


def test_sell_and_cancel_return3_never_retried(tmp_path, monkeypatch):
    """주문·취소 경로는 운영 형식 인증 오류여도 재발급·재전송하지 않는다 (결과 불명도 마찬가지)."""
    h = auth_harness(tmp_path, monkeypatch)
    orders = Orders()

    def sell(token, **kw):
        orders.sells.append(token)
        raise parsed(200, 3, REAL_MSG, op="미국주식 매도주문")

    orders.sell_us_limit = sell
    b, _ = _live_broker(h, h.server, orders=orders)
    h.server.kill_all()
    with pytest.raises(Exception):
        b.sell("CINF", "ND", 1, Decimal("49"))
    with pytest.raises(OrderUnknown):
        b.cancel("CINF", "ND", "5000")
    assert len(orders.sells) == 1 and len(orders.cancels) == 1    # 자동 재전송 0회
    assert [e for e in kh._TOKEN_EVENTS if e["kind"] == "force"] == []
