"""스캐너 후보 매수(account1 미국, account4 국내) 저널·전송 테스트. 가짜 브로커만 사용한다."""
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, Response

from trading.scanner_buy_orders import (
    Account1LiveBroker,
    Account4LiveBroker,
    ScannerBuyBlocked,
    ScannerBuyOrders,
    kr_tick_size,
    parse_limit_price,
)
from trading.kiwoom_orders import OrderRejected, OrderUnknown
from trading.kiwoom_readonly import KiwoomConfig, KiwoomError


class FakeBroker:
    def __init__(self, *, price="100.00", max_qty=50, buy_error=None, as_of=1000.0,
                 exchange="ND", upper=None):
        self.price, self.max_qty, self.buy_error = Decimal(price), max_qty, buy_error
        self.as_of, self.exchange, self.upper = as_of, exchange, upper
        self.buys, self.capacity_calls, self.lookups = [], [], []
        self.match = None
        self.on_capacity = None

    def quote(self, ticker):
        quote = {"exchange": self.exchange, "price": self.price}
        if self.exchange == "KRX":
            quote.update(upper_limit=self.upper, lower_limit=None)
        else:
            quote["as_of"] = self.as_of
        return quote

    def buy_capacity(self, ticker, exchange, price):
        self.capacity_calls.append((ticker, exchange, str(price)))
        if self.on_capacity:
            hook, self.on_capacity = self.on_capacity, None
            hook()
        if isinstance(self.max_qty, Exception):
            raise self.max_qty
        return {"max_quantity_with_reserve": self.max_qty, "broker_orderable_cash": "9999.00",
                "reserve_bps": "150"}

    def buy(self, ticker, exchange, quantity, price):
        self.buys.append((ticker, exchange, quantity, str(price)))
        if self.buy_error:
            raise self.buy_error
        return {"order_number": "123456789"}

    def lookup(self, intent):
        self.lookups.append(intent)
        return self.match


class Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


def candidate(**overrides):
    values = dict(id=7, market="US", ticker="NVDA", name="NVIDIA", stop_loss=92.0,
                  strict_filter_passed=True)
    values.update(overrides)
    return values


def kr_candidate(**overrides):
    values = dict(id=8, market="KR", ticker="005930", name="삼성전자", stop_loss=65_000.0,
                  strict_filter_passed=True)
    values.update(overrides)
    return values


@pytest.fixture
def setup(tmp_path):
    brokers = {"US": FakeBroker(), "KR": FakeBroker(price="70000", exchange="KRX", upper=Decimal("91000"))}
    clock = Clock()
    service = ScannerBuyOrders(tmp_path / "journal.sqlite3", lambda market: brokers[market], clock=clock)
    return service, brokers["US"], clock, brokers["KR"]


def test_preview_records_prepared_order_without_sending(setup):
    service, broker, _, _ = setup
    row = service.prepare(candidate(), 3, 101.5)

    assert row["state"] == "PREPARED"
    assert (row["account_profile"], row["market"], row["currency"]) == ("account1", "US", "USD")
    assert (row["ticker"], row["exchange"], row["quantity"], row["price"]) == ("NVDA", "ND", 3, "101.50")
    assert row["details"]["risk"] == {"stop_loss": "92.00", "risk_per_share": "9.50", "total_risk": "28.50"}
    assert broker.buys == []


@pytest.mark.parametrize("overrides,message", [
    ({"market": "JP"}, "지원하지 않는 시장"),
    ({"strict_filter_passed": False}, "Strict"),
    ({"strict_filter_passed": None}, "Strict"),
    ({"stop_loss": 101.5}, "손절가"),
    ({"ticker": "BAD TICKER"}, "종목코드"),
])
def test_preview_blocks_ineligible_candidates(setup, overrides, message):
    service, broker, _, _ = setup
    with pytest.raises(ScannerBuyBlocked, match=message):
        service.prepare(candidate(**overrides), 1, 101.5)
    assert broker.buys == []


def test_kr_preview_accepts_krx_alphanumeric_code(setup):
    service, _, _, kr_broker = setup
    row = service.prepare(kr_candidate(ticker="0000d0"), 1, 70000)
    assert row["ticker"] == "0000D0"


@pytest.mark.parametrize("ticker", ["00593", "0059300", "00 930", "00593!", "００５９３０"])
def test_kr_preview_still_rejects_malformed_codes(setup, ticker):
    service, _, _, _ = setup
    with pytest.raises(ScannerBuyBlocked, match="종목코드"):
        service.prepare(kr_candidate(ticker=ticker), 1, 70000)


def test_preview_blocks_fat_finger_price_and_sub_cent_price(setup):
    service, _, _, _ = setup
    with pytest.raises(ScannerBuyBlocked, match="10%"):
        service.prepare(candidate(), 1, 110.01)
    with pytest.raises(ScannerBuyBlocked, match="둘째 자리"):
        service.prepare(candidate(), 1, 100.001)


def test_preview_blocks_quantity_above_broker_capacity(setup):
    service, broker, _, _ = setup
    broker.max_qty = 2
    with pytest.raises(ScannerBuyBlocked, match="2주"):
        service.prepare(candidate(), 3, 100)


def test_execute_sends_once_after_fresh_capacity_check(setup):
    service, broker, _, _ = setup
    row = service.prepare(candidate(), 3, 100)
    broker.capacity_calls.clear()

    result = service.execute(row["id"], "nvda")

    assert result["state"] == "SUBMITTED" and result["order_number"] == "123456789"
    assert broker.capacity_calls == [("NVDA", "ND", "100.00")]
    assert broker.buys == [("NVDA", "ND", 3, "100.00")]
    with pytest.raises(ScannerBuyBlocked, match="이미 사용"):
        service.execute(row["id"], "NVDA")
    assert len(broker.buys) == 1


def test_execute_requires_matching_ticker_and_unexpired_preview(setup):
    service, broker, clock, _ = setup
    row = service.prepare(candidate(), 1, 100)
    with pytest.raises(ScannerBuyBlocked, match="종목코드"):
        service.execute(row["id"], "AAPL")
    clock.now += 121
    with pytest.raises(ScannerBuyBlocked, match="만료"):
        service.execute(row["id"], "NVDA")
    assert broker.buys == []


def test_capacity_drop_before_send_blocks_without_sending(setup):
    service, broker, _, _ = setup
    row = service.prepare(candidate(), 3, 100)
    broker.max_qty = 1
    with pytest.raises(ScannerBuyBlocked, match="1주"):
        service.execute(row["id"], "NVDA")
    assert broker.buys == [] and service.status(row["id"])["state"] == "BLOCKED"


def test_capacity_error_before_send_blocks_without_sending(setup):
    service, broker, _, _ = setup
    row = service.prepare(candidate(), 1, 100)
    broker.max_qty = KiwoomError("HTTP 오류")
    with pytest.raises(ScannerBuyBlocked):
        service.execute(row["id"], "NVDA")
    assert broker.buys == [] and service.status(row["id"])["state"] == "BLOCKED"


def test_rejection_is_recorded(setup):
    service, broker, _, _ = setup
    broker.buy_error = OrderRejected("미국주식 주문 거절: 장 종료")
    row = service.prepare(candidate(), 1, 100)
    result = service.execute(row["id"], "NVDA")
    assert result["state"] == "REJECTED" and "장 종료" in result["details"]["error"]


def test_unknown_response_locks_ticker_until_manual_resolution(setup):
    service, broker, _, _ = setup
    broker.buy_error = OrderUnknown("접수 여부 불명")
    first = service.prepare(candidate(), 1, 100)
    assert service.execute(first["id"], "NVDA")["state"] == "UNKNOWN"

    with pytest.raises(ScannerBuyBlocked, match="UNKNOWN"):
        service.prepare(candidate(), 1, 100)
    assert len(broker.buys) == 1

    resolved = service.resolve(first["id"], "NVDA", "키움 앱에서 접수 확인")
    assert resolved["state"] == "RESOLVED_MANUAL"
    assert resolved["details"]["resolved_from"] == "UNKNOWN"
    assert service.prepare(candidate(), 1, 100)["state"] == "PREPARED"


def test_two_previews_cannot_both_be_in_flight(setup):
    service, broker, _, _ = setup
    first = service.prepare(candidate(), 1, 100)
    second = service.prepare(candidate(), 1, 100)
    broker.buy_error = OrderUnknown("접수 여부 불명")
    service.execute(first["id"], "NVDA")

    with pytest.raises(ScannerBuyBlocked, match="확인되지 않은 주문"):
        service.execute(second["id"], "NVDA")
    assert len(broker.buys) == 1


def test_recent_sending_order_cannot_be_resolved(setup):
    service, _, clock, _ = setup
    row = service.prepare(candidate(), 1, 100)
    with service.db() as db:
        db.execute("UPDATE scanner_buy_orders SET state='SENDING', updated_at=? WHERE id=?",
                   (clock.now, row["id"]))
    with pytest.raises(ScannerBuyBlocked, match="전송 중"):
        service.resolve(row["id"], "NVDA")
    clock.now += 121
    assert service.resolve(row["id"], "NVDA")["state"] == "RESOLVED_MANUAL"


def test_refresh_records_broker_fill_state(setup):
    service, broker, _, _ = setup
    row = service.execute(service.prepare(candidate(), 3, 100)["id"], "NVDA")
    broker.match = {"state": "PARTIAL", "filled_quantity": 1, "remaining_quantity": 2}

    result = service.refresh(row["id"])

    assert result["broker_state"] == "PARTIAL"
    assert result["details"]["filled_quantity"] == 1
    assert broker.lookups[0]["order_number"] == "123456789"
    assert broker.lookups[0]["price"] == "100.00"


def test_request_resolved_during_precheck_is_never_sent(setup):
    service, broker, clock, _ = setup
    first = service.prepare(candidate(), 1, 100)
    second = service.prepare(candidate(), 1, 100)

    def stall_then_resolve_and_reorder():
        # 사전 확인이 지연되는 동안 사용자가 잠금을 풀고 새 주문을 보냈다.
        clock.now += 121
        service.resolve(first["id"], "NVDA")
        with service.db() as db:
            db.execute("UPDATE scanner_buy_orders SET expires_at=? WHERE id=?", (clock.now + 60, second["id"]))
        assert service.execute(second["id"], "NVDA")["state"] == "SUBMITTED"

    broker.on_capacity = stall_then_resolve_and_reorder
    with pytest.raises(ScannerBuyBlocked, match="수동 정리"):
        service.execute(first["id"], "NVDA")
    assert len(broker.buys) == 1
    assert service.status(first["id"])["state"] == "RESOLVED_MANUAL"


def test_abandoned_preview_cannot_be_sent_by_a_delayed_execute(setup):
    # 리뷰 재현: execute A가 서버에서 지연된 채 브라우저만 끊김 → 복구 → 새 주문 B 전송 → A 뒤늦게 처리.
    service, broker, _, _ = setup
    a = service.prepare(candidate(), 1, 100)
    assert service.abandon(a["id"])["state"] == "ABANDONED"

    b = service.prepare(candidate(), 1, 100)
    assert service.execute(b["id"], "NVDA")["state"] == "SUBMITTED"
    with pytest.raises(ScannerBuyBlocked, match="이미 사용"):
        service.execute(a["id"], "NVDA")
    assert len(broker.buys) == 1
    assert [r["id"] for r in service.recent()] == [b["id"]]


def test_abandon_never_changes_a_claimed_or_sent_order(setup):
    service, broker, _, _ = setup
    sent = service.prepare(candidate(), 1, 100)
    service.execute(sent["id"], "NVDA")
    assert service.abandon(sent["id"])["state"] == "SUBMITTED"

    claimed = service.prepare(candidate(), 1, 100)
    with service.db() as db:
        db.execute("UPDATE scanner_buy_orders SET state='SENDING' WHERE id=?", (claimed["id"],))
    assert service.abandon(claimed["id"])["state"] == "SENDING"
    with pytest.raises(ScannerBuyBlocked):
        service.abandon("missing")


def test_submitted_save_failure_reports_order_number_and_keeps_lock(setup, monkeypatch):
    service, broker, _, _ = setup
    row = service.prepare(candidate(), 1, 100)
    original = service._set_state

    def failing(order_id, state, **kwargs):
        if state == "SUBMITTED":
            raise OSError("disk full")
        return original(order_id, state, **kwargs)

    monkeypatch.setattr(service, "_set_state", failing)
    with pytest.raises(ScannerBuyBlocked, match="123456789"):
        service.execute(row["id"], "NVDA")
    assert len(broker.buys) == 1 and service.status(row["id"])["state"] == "SENDING"
    with pytest.raises(ScannerBuyBlocked, match="SENDING"):
        service.prepare(candidate(), 1, 100)


def test_preview_records_reserve_and_warns_about_recent_submission(setup):
    service, _, clock, _ = setup
    first = service.prepare(candidate(), 2, 100)
    assert first["details"]["capacity_at_preview"]["reserve_bps"] == 150
    service.execute(first["id"], "NVDA")

    again = service.prepare(candidate(), 1, 100)
    assert any("최근 24시간" in w and "2주" in w for w in again["details"]["warnings"])
    clock.now += 86401
    later = service.prepare(candidate(), 1, 100)
    assert not any("최근 24시간" in w for w in later["details"]["warnings"])


# ── 국내(account4) ─────────────────────────────────────────────

def test_kr_tick_size_and_price_parsing():
    assert [kr_tick_size(p) for p in (1_999, 4_995, 19_990, 49_950, 199_900, 499_500, 500_000)] \
        == [1, 5, 10, 50, 100, 500, 1_000]
    assert parse_limit_price("KR", 70_000) == Decimal("70000")
    with pytest.raises(ScannerBuyBlocked, match="호가단위"):
        parse_limit_price("KR", 70_050)
    with pytest.raises(ScannerBuyBlocked, match="정수"):
        parse_limit_price("KR", 70_000.5)


def test_kr_preview_uses_account4_and_won_risk(setup):
    service, us, _, kr = setup
    row = service.prepare(kr_candidate(), 10, 70_000)

    assert (row["account_profile"], row["market"], row["currency"], row["exchange"]) == \
        ("account4", "KR", "KRW", "KRX")
    assert row["price"] == "70000"
    assert row["details"]["risk"] == {"stop_loss": "65000", "risk_per_share": "5000", "total_risk": "50000"}
    assert not any("시세 시각" in w for w in row["details"]["warnings"])
    assert us.buys == [] and kr.buys == []


def test_kr_preview_blocks_above_upper_limit_and_fat_finger(setup):
    service, _, _, kr = setup
    kr.price, kr.upper = Decimal("85000"), Decimal("91000")
    with pytest.raises(ScannerBuyBlocked, match="상한가"):
        service.prepare(kr_candidate(), 1, 92_000)
    kr.price = Decimal("70000")
    with pytest.raises(ScannerBuyBlocked, match="10%"):
        service.prepare(kr_candidate(), 1, 78_000)


def test_kr_execute_sends_to_kr_broker_only(setup):
    service, us, _, kr = setup
    row = service.prepare(kr_candidate(), 2, 70_000)
    result = service.execute(row["id"], "005930")
    assert result["state"] == "SUBMITTED"
    assert kr.buys == [("005930", "KRX", 2, "70000")] and us.buys == []


def test_in_flight_lock_is_per_account(setup):
    service, us, _, kr = setup
    us.buy_error = OrderUnknown("x")
    service.execute(service.prepare(candidate(), 1, 100)["id"], "NVDA")
    # 다른 계좌의 다른 종목은 영향을 받지 않는다.
    assert service.prepare(kr_candidate(), 1, 70_000)["state"] == "PREPARED"


class DomesticClient:
    session = None

    def __init__(self, quote):
        self.quote = quote

    def get_domestic_quote(self, token, *, ticker):
        return {"quote": self.quote}


class DomesticEvidence:
    def __init__(self, cash="1000000", history=()):
        self.cash, self.rows = Decimal(cash), list(history)

    def orderable_cash(self):
        return self.cash

    def history(self):
        return self.rows


class DomesticOrders:
    def __init__(self):
        self.calls = []

    def buy_kr_limit(self, token, **kwargs):
        self.calls.append(kwargs)
        return {"order_number": "0001234"}


def kr_live(quote=None, **kwargs):
    return Account4LiveBroker(KiwoomConfig("key", "secret", "real"),
                              client=DomesticClient(quote or {}), token="t", **kwargs)


def test_account4_broker_requires_real_profile():
    with pytest.raises(KiwoomError):
        Account4LiveBroker(KiwoomConfig("key", "secret", "mock"), token="t")


def test_account4_quote_parses_signed_prices_and_checks_code():
    broker = kr_live({"stk_cd": "A005930", "cur_prc": "-70100", "upl_pric": "+91100", "lst_pric": "-49100"},
                     evidence=DomesticEvidence())
    assert broker.quote("005930") == {"exchange": "KRX", "price": Decimal("70100"),
                                      "upper_limit": Decimal("91100"), "lower_limit": Decimal("49100")}
    with pytest.raises(ScannerBuyBlocked, match="일치"):
        kr_live({"stk_cd": "000660", "cur_prc": "100"}, evidence=DomesticEvidence()).quote("005930")
    with pytest.raises(ScannerBuyBlocked, match="현재가"):
        kr_live({"stk_cd": "005930", "cur_prc": ""}, evidence=DomesticEvidence()).quote("005930")


def test_account4_capacity_uses_orderable_cash_with_reserve():
    broker = kr_live(evidence=DomesticEvidence(cash="1000000"), reserve_bps=100)
    # 1,000,000 × 0.99 = 990,000 → 70,000원 14주
    assert broker.buy_capacity("005930", "KRX", Decimal("70000"))["max_quantity_with_reserve"] == 14


def test_account4_buy_uses_krx_regular_limit():
    orders = DomesticOrders()
    broker = kr_live(evidence=DomesticEvidence(), orders=orders)
    assert broker.buy("005930", "KRX", 3, Decimal("70000"))["order_number"] == "0001234"
    assert orders.calls == [{"exchange": "KRX", "ticker": "005930", "quantity": 3, "price": 70000}]


@pytest.mark.parametrize("filled,remaining,state", [(0, 3, "OPEN"), (1, 2, "PARTIAL"), (3, 0, "FILLED"), (1, 0, "UNKNOWN")])
def test_account4_lookup_matches_order_identity(filled, remaining, state):
    row = {"order_number": "0001234", "ticker": "005930", "side": "BUY", "quantity": 3,
           "filled_quantity": filled, "remaining_quantity": remaining, "price": "70000"}
    broker = kr_live(evidence=DomesticEvidence(history=[row]))
    intent = {"order_number": "1234", "ticker": "005930", "quantity": 3, "price": "70000"}
    assert broker.lookup(intent)["state"] == state
    assert broker.lookup({**intent, "price": "71000"}) is None


# ── 미국(account1) 어댑터 ───────────────────────────────────────

def test_live_broker_requires_real_profile():
    with pytest.raises(KiwoomError):
        Account1LiveBroker(KiwoomConfig("key", "secret", "mock"), token="t")


class QuoteClient:
    def __init__(self, responses, fallback_responses=None):
        self.responses = responses
        self.fallback_responses = fallback_responses or {}
        self.fallback_calls = []

    def get_overseas_orderbook(self, token, *, exchange, ticker):
        value = self.responses.get(exchange)
        if isinstance(value, Exception) or value is None:
            raise value or KiwoomError("조회 실패 (7): [1903:종목 정보가 없습니다.]")
        return {"quote": value}

    def get_overseas_quote(self, token, *, exchange, ticker):
        self.fallback_calls.append((exchange, ticker))
        value = self.fallback_responses.get(exchange)
        if isinstance(value, Exception) or value is None:
            raise value or KiwoomError("조회 실패 (7): [1903:종목 정보가 없습니다.]")
        return {"quote": value}


def live_broker(responses, fallback_responses=None):
    return Account1LiveBroker(KiwoomConfig("key", "secret", "real"),
                              client=QuoteClient(responses, fallback_responses), token="t",
                              evidence=object(), orders=object())


def test_live_broker_resolves_single_matching_exchange():
    broker = live_broker({
        "ND": {"stk_cd": "NVDA", "stex_tp": "ND", "cur_prc": "+182.454", "dt": "20261020", "bid_tm": "15:59"},
        "NY": KiwoomError("조회 실패 (7): [1903:종목 정보가 없습니다.]"),
        "NA": {"stk_cd": "NVDA", "stex_tp": "NA", "cur_prc": "0"},
    })
    quote = broker.quote("NVDA")
    assert quote["exchange"] == "ND" and quote["price"] == Decimal("182.45")
    assert quote["as_of"] is not None


def test_live_broker_refuses_ambiguous_exchange():
    same = {"stk_cd": "ABC", "cur_prc": "10"}
    broker = live_broker({"ND": {**same, "stex_tp": "ND"}, "NY": {**same, "stex_tp": "NY"}})
    with pytest.raises(ScannerBuyBlocked, match="2건"):
        broker.quote("ABC")


# ── API ─────────────────────────────────────────────────────────

from web import scanner_order_api as api  # noqa: E402


class FakeDb:
    def __init__(self, row):
        self.row = row

    def query(self, model):
        return self

    def filter(self, *args):
        return self

    def first(self):
        return self.row


def scan_row(**overrides):
    values = dict(id=7, market="US", ticker="NVDA", name="NVIDIA", stop_loss=92.0,
                  strict_filter_passed=True)
    values.update(overrides)
    return SimpleNamespace(**values)


def kr_scan_row():
    return scan_row(id=8, market="KR", ticker="005930", name="삼성전자", stop_loss=65_000.0)


@pytest.fixture
def api_env(tmp_path, monkeypatch):
    brokers = {"US": FakeBroker(), "KR": FakeBroker(price="70000", exchange="KRX")}
    monkeypatch.setenv("KIWOOM_WEB_ENABLED", "true")
    monkeypatch.setenv("SCANNER_ORDER_JOURNAL_PATH", str(tmp_path / "journal.sqlite3"))
    monkeypatch.setenv("KIWOOM_TRADING_ENABLED", "true")
    monkeypatch.setenv("ACCOUNT1_ORDER_ENABLED", "false")
    monkeypatch.setenv("ACCOUNT4_ORDER_ENABLED", "false")
    # Scanner 미국 수동 매수 전용 스위치 (2026-12-06 분리). 기존 테스트는 계좌·공통 스위치 동작을 그대로 검증한다.
    monkeypatch.setenv("SCANNER_US_BUY_ENABLED", "true")
    monkeypatch.setattr(api, "_broker", lambda market: brokers[market])
    return brokers


def preview(row, quantity=1, price=100):
    return api.preview_buy(api.BuyPreviewRequest(result_id=row.id, quantity=quantity, limit_price=price),
                           FakeDb(row))


def execute(order_id, ticker):
    return api.execute_buy(order_id, api.BuyConfirmRequest(confirmation_ticker=ticker))


def test_api_preview_reads_candidate_from_db_and_reports_disabled(api_env):
    result = preview(scan_row(), 2)
    assert result["state"] == "PREPARED" and result["account_profile"] == "account1"
    assert result["execution_enabled"] is False
    assert "ACCOUNT1_ORDER_ENABLED" in result["execution_block_reason"]


def test_api_quote_and_preview_block_unassessed_rows(api_env, monkeypatch):
    monkeypatch.setenv("KIWOOM_WEB_ENABLED", "true")
    row = scan_row(strict_filter_passed=None)
    with pytest.raises(HTTPException) as quote_err:
        api.buy_quote(Response(), row.id, FakeDb(row))
    assert quote_err.value.status_code == 409
    with pytest.raises(HTTPException) as preview_err:
        preview(row)
    assert preview_err.value.status_code in (409, 422)


def test_api_execute_is_blocked_unless_both_switches_are_on(api_env, monkeypatch):
    order = preview(scan_row())
    with pytest.raises(HTTPException) as exc:
        execute(order["id"], "NVDA")
    assert exc.value.status_code == 503 and api_env["US"].buys == []

    monkeypatch.setenv("ACCOUNT1_ORDER_ENABLED", "true")
    monkeypatch.setenv("KIWOOM_TRADING_ENABLED", "false")
    with pytest.raises(HTTPException):
        execute(order["id"], "NVDA")
    assert api_env["US"].buys == []

    monkeypatch.setenv("KIWOOM_TRADING_ENABLED", "true")
    assert execute(order["id"], "NVDA")["state"] == "SUBMITTED" and len(api_env["US"].buys) == 1


def test_api_market_switches_are_independent(api_env, monkeypatch):
    monkeypatch.setenv("ACCOUNT1_ORDER_ENABLED", "true")
    order = preview(kr_scan_row(), 1, 70_000)
    assert order["account_profile"] == "account4" and order["execution_enabled"] is False
    with pytest.raises(HTTPException) as exc:
        execute(order["id"], "005930")
    assert exc.value.status_code == 503 and "ACCOUNT4_ORDER_ENABLED" in exc.value.detail
    assert api_env["KR"].buys == []

    monkeypatch.setenv("ACCOUNT4_ORDER_ENABLED", "true")
    assert execute(order["id"], "005930")["state"] == "SUBMITTED"
    assert api.capabilities("kr")["account_name"] == "ISA"


def test_api_failure_messages_do_not_claim_unsent_orders(api_env, monkeypatch):
    import requests
    monkeypatch.setenv("ACCOUNT1_ORDER_ENABLED", "true")
    order = preview(scan_row())

    def explode(*args, **kwargs):
        raise RuntimeError("unexpected")
    monkeypatch.setattr(api.ScannerBuyOrders, "execute", explode)
    with pytest.raises(HTTPException) as exc:
        execute(order["id"], "NVDA")
    assert exc.value.detail == api.MAY_BE_SENT_DETAIL and "보내지 않았습니다" not in exc.value.detail

    def timeout(*args, **kwargs):
        raise requests.Timeout("slow")
    monkeypatch.setattr(api.ScannerBuyOrders, "refresh", timeout)
    with pytest.raises(HTTPException) as exc:
        api.refresh_buy(order["id"])
    assert exc.value.detail == api.LOOKUP_FAILED_DETAIL


def test_api_status_returns_journal_row_for_lost_responses(api_env, monkeypatch):
    monkeypatch.setenv("ACCOUNT1_ORDER_ENABLED", "true")
    order = preview(scan_row())
    execute(order["id"], "NVDA")
    status = api.buy_status(order["id"])
    assert status["state"] == "SUBMITTED" and status["order_number"] == "123456789"
    with pytest.raises(HTTPException) as exc:
        api.buy_status("missing")
    assert exc.value.status_code == 409


def test_api_abandon_blocks_late_execute(api_env, monkeypatch):
    monkeypatch.setenv("ACCOUNT1_ORDER_ENABLED", "true")
    order = preview(scan_row())
    assert api.abandon_buy(order["id"])["state"] == "ABANDONED"
    with pytest.raises(HTTPException) as exc:
        execute(order["id"], "NVDA")
    assert exc.value.status_code == 409 and api_env["US"].buys == []


def test_api_hides_broker_errors(api_env, monkeypatch):
    def boom(market):
        raise KiwoomError("secret account 12345678")
    monkeypatch.setattr(api, "_broker", boom)
    with pytest.raises(HTTPException) as exc:
        preview(scan_row())
    assert exc.value.status_code == 503 and "12345678" not in exc.value.detail


def test_api_requires_journal_path(api_env, monkeypatch):
    monkeypatch.delenv("SCANNER_ORDER_JOURNAL_PATH")
    with pytest.raises(HTTPException) as exc:
        preview(scan_row())
    assert exc.value.status_code == 503
    assert api.capabilities("US")["execution_enabled"] is False
    with pytest.raises(HTTPException):
        api.capabilities("JP")


@pytest.mark.parametrize('row,market,price', [(scan_row(), 'US', 100.0), (kr_scan_row(), 'KR', 70000.0)])
def test_quote_reads_broker_without_order_journal_or_trading_permission(api_env, monkeypatch, row, market, price):
    from fastapi import Response
    monkeypatch.delenv('SCANNER_ORDER_JOURNAL_PATH', raising=False)
    monkeypatch.setenv('KIWOOM_TRADING_ENABLED', 'false')
    monkeypatch.setattr(api, '_service', lambda: pytest.fail('quote must not open the order journal'))
    response = Response()
    result = api.buy_quote(response, row.id, FakeDb(row))
    assert result['current_price'] == price
    assert result['market'] == market and result['result_id'] == row.id
    assert result['account_profile'] == ('account1' if market == 'US' else 'account4')
    assert response.headers['cache-control'] == 'no-store'
    assert api_env[market].buys == [] and api_env[market].capacity_calls == []


def test_quote_rejects_missing_and_strict_rejected_candidate(api_env):
    from fastapi import Response
    for row, status in [(None, 404), (scan_row(strict_filter_passed=False), 409)]:
        with pytest.raises(HTTPException) as exc:
            api.buy_quote(Response(), 7, FakeDb(row))
        assert exc.value.status_code == status
    assert api_env['US'].buys == []


@pytest.mark.parametrize('price', ['0', 'NaN', 'Infinity'])
def test_quote_invalid_broker_price_has_no_scan_price_fallback(api_env, price):
    from fastapi import Response
    api_env['US'].price = Decimal(price)
    with pytest.raises(HTTPException) as exc:
        api.buy_quote(Response(), 7, FakeDb(scan_row(price=999)))
    assert exc.value.status_code == 503
    assert '대체하지 않습니다' in exc.value.detail


def test_quote_requires_broker_read_connection(api_env, monkeypatch):
    from fastapi import Response
    monkeypatch.setenv('KIWOOM_WEB_ENABLED', 'false')
    monkeypatch.setattr(api, '_broker', lambda market: pytest.fail('must not query disabled connection'))
    with pytest.raises(HTTPException) as exc:
        api.buy_quote(Response(), 7, FakeDb(scan_row()))
    assert exc.value.status_code == 503


ORDERBOOK_1632 = KiwoomError("호가 조회 실패 (7): 서비스를 처리하는 중에 오류가 발생했습니다[1632]")


def test_orderbook_1632_uses_fresh_quote_with_verified_exchange_and_no_timestamp():
    broker = live_broker({"ND": ORDERBOOK_1632}, {"ND": {
        "stk_cd": "NVDA", "stex_tp": "ND", "cur_prc": "-182.454",
        "dt": "20261106", "bid_tm": "10:00",  # Not a documented timestamp for usa20100.
    }})
    quote = broker.quote("NVDA")
    assert quote == {"exchange": "ND", "price": Decimal("182.45"),
                     "as_of": None, "source": "KIWOOM_USA20100"}
    assert broker.client.fallback_calls == [("ND", "NVDA")]


@pytest.mark.parametrize("changes", [
    {"stk_cd": "OTHER"}, {"stex_tp": "NY"}, {"cur_prc": "0"},
    {"cur_prc": "NaN"}, {"cur_prc": "Infinity"}, {"cur_prc": "bad"},
])
def test_fallback_still_requires_symbol_exchange_and_valid_price(changes):
    broker = live_broker({"ND": ORDERBOOK_1632}, {"ND": {
        "stk_cd": "NVDA", "stex_tp": "ND", "cur_prc": "100", **changes,
    }})
    with pytest.raises(ScannerBuyBlocked, match="일치 0건"):
        broker.quote("NVDA")


def test_fallback_does_not_choose_between_multiple_matching_exchanges():
    broker = live_broker({"ND": ORDERBOOK_1632, "NY": ORDERBOOK_1632}, {
        exchange: {"stk_cd": "ABC", "stex_tp": exchange, "cur_prc": "100"}
        for exchange in ("ND", "NY")
    })
    with pytest.raises(ScannerBuyBlocked, match="일치 2건"):
        broker.quote("ABC")


@pytest.mark.parametrize("error", ["인증 실패 (8005)", "HTTP 오류: 503", "호가 조회 실패 (7): [16320]"])
def test_other_service_errors_do_not_fall_back_or_claim_symbol_absence(error):
    broker = live_broker({"ND": KiwoomError(error)})
    with pytest.raises(ScannerBuyBlocked, match="시세 조회에 실패"):
        broker.quote("NVDA")
    assert broker.client.fallback_calls == []


def test_one_match_does_not_override_an_unresolved_exchange_query():
    broker = live_broker({"ND": {"stk_cd": "ABC", "stex_tp": "ND", "cur_prc": "100"},
                          "NY": KiwoomError("HTTP 오류: 503")})
    with pytest.raises(ScannerBuyBlocked, match="시세 조회에 실패"):
        broker.quote("ABC")


def test_failed_fallback_reports_quote_failure_without_broker_error_details():
    broker = live_broker({"ND": ORDERBOOK_1632}, {"ND": KiwoomError("secret response")})
    with pytest.raises(ScannerBuyBlocked, match="시세 조회에 실패") as exc:
        broker.quote("NVDA")
    assert "secret" not in str(exc.value)


def test_valid_orderbook_never_calls_fallback():
    broker = live_broker({"ND": {"stk_cd": "NVDA", "stex_tp": "ND", "cur_prc": "100"}})
    assert broker.quote("NVDA")["source"] == "KIWOOM_USA20101"
    assert broker.client.fallback_calls == []


def test_quote_api_preserves_fallback_source_and_missing_timestamp_warning(api_env, monkeypatch):
    from fastapi import Response
    broker = live_broker({"ND": ORDERBOOK_1632}, {"ND": {
        "stk_cd": "NVDA", "stex_tp": "ND", "cur_prc": "100",
    }})
    monkeypatch.setattr(api, "_broker", lambda market: broker)
    monkeypatch.setattr(api, "_service", lambda: pytest.fail("no journal for quote"))
    result = api.buy_quote(Response(), 7, FakeDb(scan_row()))
    assert result["source"] == "KIWOOM_USA20100"
    assert result["current_price"] == 100 and result["exchange"] == "ND"
    assert result["quote_as_of"] is None
    assert any("기준시각" in warning for warning in result["warnings"])


def test_preview_keeps_fallback_warning_and_source_without_submitting(tmp_path):
    broker = live_broker({"ND": ORDERBOOK_1632}, {"ND": {
        "stk_cd": "NVDA", "stex_tp": "ND", "cur_prc": "100",
    }})
    fake = FakeBroker()
    broker.buy_capacity = fake.buy_capacity
    # broker.orders is an inert object: sending a real order cannot succeed in this test.
    service = ScannerBuyOrders(tmp_path / "fallback.sqlite", lambda market: broker, clock=Clock())
    result = service.prepare(candidate(), 1, 100)
    assert result["state"] == "PREPARED"
    assert result["details"]["quote_source"] == "KIWOOM_USA20100"
    assert result["details"]["quote_as_of"] is None
    assert any("시세 시각" in warning for warning in result["details"]["warnings"])
    assert fake.buys == []
