"""Scanner 미국 수동 매수 권한과 S01 자동손절 매도 권한 분리 (2026-12-06). 네트워크·실주문 없음."""
from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from tests.auto_stop_fakes import migrated_journal
from tests.test_scanner_buy_orders import Clock, FakeBroker, FakeDb, candidate, kr_scan_row, scan_row
from trading.kiwoom_readonly import KiwoomConfig
from trading.order_permissions import (OrderPermissionDenied, SCANNER_US_BUY_FLAG, scanner_buy_block_reason,
                                       scanner_buy_missing)
from trading.scanner_buy_orders import Account1LiveBroker, ScannerBuyBlocked, ScannerBuyOrders
from web import scanner_order_api as api

# S01 자동손절 LIVE 에 필요한 스위치만 켠 운영 상태 (Scanner 미국 매수 전용 스위치는 꺼짐)
S01_LIVE_ENV = {"KIWOOM_WEB_ENABLED": "true", "KIWOOM_TRADING_ENABLED": "true", "ACCOUNT1_ORDER_ENABLED": "true",
                "AUTO_STOP_US_MODE": "LIVE"}


def _journal(tmp_path, name="journal.sqlite3"):
    """운영 LIVE 와 같은 저널: 자동손절 저널 Migration 적용 (자동손절 LIVE 인데 표가 없으면 매수는 fail closed)."""
    return migrated_journal(tmp_path / name)


@pytest.fixture
def s01_live(tmp_path, monkeypatch):
    for k, v in S01_LIVE_ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv(SCANNER_US_BUY_FLAG, raising=False)
    monkeypatch.setenv("ACCOUNT4_ORDER_ENABLED", "false")
    monkeypatch.setenv("SCANNER_ORDER_JOURNAL_PATH", _journal(tmp_path))
    brokers = {"US": FakeBroker(), "KR": FakeBroker(price="70000", exchange="KRX")}
    monkeypatch.setattr(api, "_broker", lambda market: brokers[market])
    return brokers


def _preview(row, quantity=1, price=100):
    return api.preview_buy(api.BuyPreviewRequest(result_id=row.id, quantity=quantity, limit_price=price), FakeDb(row))


def _execute(order_id, ticker):
    return api.execute_buy(order_id, api.BuyConfirmRequest(confirmation_ticker=ticker))


# ── 정책 함수 ─────────────────────────────────────────────────────
def test_default_is_off_for_both_markets(monkeypatch):
    for k in ("KIWOOM_WEB_ENABLED", "KIWOOM_TRADING_ENABLED", "ACCOUNT1_ORDER_ENABLED", "ACCOUNT4_ORDER_ENABLED",
              SCANNER_US_BUY_FLAG, "SCANNER_ORDER_JOURNAL_PATH"):
        monkeypatch.delenv(k, raising=False)
    assert SCANNER_US_BUY_FLAG in scanner_buy_missing("US")
    assert "ACCOUNT4_ORDER_ENABLED" in scanner_buy_missing("KR")
    assert scanner_buy_block_reason("US") and scanner_buy_block_reason("KR")


def test_s01_live_switches_do_not_open_scanner_us_buy(s01_live):
    assert scanner_buy_missing("US") == [SCANNER_US_BUY_FLAG]


@pytest.mark.parametrize("off", ["KIWOOM_WEB_ENABLED", "KIWOOM_TRADING_ENABLED", "ACCOUNT1_ORDER_ENABLED"])
def test_dedicated_switch_alone_never_opens_us_buy(s01_live, monkeypatch, off):
    """전용 스위치는 추가 조건일 뿐: 공통 안전장치·계좌 스위치를 대신하지 않는다."""
    monkeypatch.setenv(SCANNER_US_BUY_FLAG, "true")
    monkeypatch.setenv(off, "false")
    assert scanner_buy_missing("US") == [off]


def test_kr_policy_unchanged_and_ignores_us_switch(s01_live, monkeypatch):
    monkeypatch.setenv(SCANNER_US_BUY_FLAG, "true")
    assert scanner_buy_missing("KR") == ["ACCOUNT4_ORDER_ENABLED"]
    monkeypatch.setenv(SCANNER_US_BUY_FLAG, "false")
    monkeypatch.setenv("ACCOUNT4_ORDER_ENABLED", "true")
    assert scanner_buy_missing("KR") == []                 # account4 는 기존과 같은 조건으로 열린다


@pytest.mark.parametrize("value", ["", "1", "yes", "TRUE ", "on"])
def test_only_literal_true_enables(s01_live, monkeypatch, value):
    monkeypatch.setenv(SCANNER_US_BUY_FLAG, value)
    assert scanner_buy_missing("US") == ([] if value.strip().lower() == "true" else [SCANNER_US_BUY_FLAG])


def test_unknown_market_refused():
    assert scanner_buy_missing("JP") and scanner_buy_block_reason("JP")


# ── UI·API ───────────────────────────────────────────────────────
def test_ui_capabilities_show_us_disabled_under_s01_live(s01_live):
    cap = api.capabilities("us")
    assert cap["execution_enabled"] is False and SCANNER_US_BUY_FLAG in cap["reason"]
    order = _preview(scan_row())
    assert order["state"] == "PREPARED"                    # 미리보기는 기존처럼 가능 (전송 없음)
    assert order["execution_enabled"] is False and SCANNER_US_BUY_FLAG in order["execution_block_reason"]


def test_api_execute_blocked_under_s01_live(s01_live):
    order = _preview(scan_row())
    with pytest.raises(HTTPException) as exc:
        _execute(order["id"], "NVDA")
    assert exc.value.status_code == 503 and SCANNER_US_BUY_FLAG in exc.value.detail
    assert s01_live["US"].buys == []
    assert api.buy_status(order["id"])["state"] == "PREPARED"   # 선점하지 않음


def test_api_execute_allowed_with_dedicated_switch(s01_live, monkeypatch):
    monkeypatch.setenv(SCANNER_US_BUY_FLAG, "true")
    order = _preview(scan_row())
    assert _execute(order["id"], "NVDA")["state"] == "SUBMITTED" and len(s01_live["US"].buys) == 1


def test_account4_buy_unaffected_by_us_switch(s01_live, monkeypatch):
    monkeypatch.setenv("ACCOUNT4_ORDER_ENABLED", "true")
    order = _preview(kr_scan_row(), 1, 70_000)
    assert order["execution_enabled"] is True
    assert _execute(order["id"], "005930")["state"] == "SUBMITTED" and len(s01_live["KR"].buys) == 1


# ── 서버 실제 전송 경로 (UI·라우트 우회 시에도) ─────────────────────
class _Orders:
    def __init__(self):
        self.calls = []

    def buy_us_limit(self, token, **kw):
        self.calls.append(kw)
        return {"order_number": "123456789"}


def _real_us_broker(orders):
    fake = FakeBroker()
    broker = Account1LiveBroker(KiwoomConfig("key", "secret", "real"), client=SimpleNamespace(session=None),
                                token="t", evidence=object(), orders=orders)
    broker.quote, broker.buy_capacity = fake.quote, fake.buy_capacity
    return broker


def test_account1_adapter_refuses_send_without_dedicated_switch(s01_live):
    orders = _Orders()
    broker = _real_us_broker(orders)
    with pytest.raises(OrderPermissionDenied, match=SCANNER_US_BUY_FLAG):
        broker.buy("NVDA", "ND", 1, Decimal("100"))
    assert orders.calls == []


def test_service_direct_execute_marks_blocked_not_unknown(s01_live, tmp_path):
    """라우트를 거치지 않고 서비스를 직접 호출해도 증권사로 나가지 않고, 미전송이 확실하므로 BLOCKED 로 남는다."""
    orders = _Orders()
    broker = _real_us_broker(orders)
    service = ScannerBuyOrders(_journal(tmp_path, "direct.sqlite3"), lambda market: broker, clock=Clock())
    order = service.prepare(candidate(), 1, 100)
    with pytest.raises(ScannerBuyBlocked, match="보내지 않았습니다"):
        service.execute(order["id"], "NVDA")
    row = service.status(order["id"])
    assert row["state"] == "BLOCKED" and orders.calls == []
    assert SCANNER_US_BUY_FLAG in row["details"]["permission"]
    # BLOCKED 는 미확정이 아니므로 같은 종목 새 미리보기를 막지 않는다
    assert service.prepare(candidate(), 1, 100)["state"] == "PREPARED"


def test_service_direct_execute_sends_with_dedicated_switch(s01_live, monkeypatch, tmp_path):
    monkeypatch.setenv(SCANNER_US_BUY_FLAG, "true")
    orders = _Orders()
    service = ScannerBuyOrders(_journal(tmp_path, "direct.sqlite3"), lambda market: _real_us_broker(orders), clock=Clock())
    order = service.prepare(candidate(), 1, 100)
    assert service.execute(order["id"], "NVDA")["state"] == "SUBMITTED"
    assert len(orders.calls) == 1 and orders.calls[0]["quantity"] == 1


def test_switch_turned_off_between_check_and_send_blocks(s01_live, monkeypatch, tmp_path):
    """라우트 검사 통과 후 전송 직전에 스위치가 꺼지면 어댑터가 다시 막는다 (호출 시점 재확인)."""
    monkeypatch.setenv(SCANNER_US_BUY_FLAG, "true")
    orders = _Orders()
    broker = _real_us_broker(orders)
    real_capacity = broker.buy_capacity

    def capacity(*a):
        monkeypatch.setenv(SCANNER_US_BUY_FLAG, "false")
        return real_capacity(*a)
    broker.buy_capacity = capacity
    service = ScannerBuyOrders(_journal(tmp_path, "race.sqlite3"), lambda market: broker, clock=Clock())
    order = service.prepare(candidate(), 1, 100)
    with pytest.raises(ScannerBuyBlocked):
        service.execute(order["id"], "NVDA")
    assert orders.calls == [] and service.status(order["id"])["state"] == "BLOCKED"


# ── S01 자동손절 매도는 전용 스위치와 무관 ──────────────────────────
def test_auto_stop_live_gate_does_not_require_scanner_switch(s01_live, monkeypatch):
    from trading.auto_stop import settings as S
    monkeypatch.setenv(SCANNER_US_BUY_FLAG, "false")
    st = S.Settings(mode="LIVE", journal_path="", verified_contracts=frozenset(S.LIVE_REQUIRED))
    reason = S.live_order_block_reason(st) or ""
    assert SCANNER_US_BUY_FLAG not in reason             # 스키마 등 다른 사유만 남는다
    monkeypatch.setenv(SCANNER_US_BUY_FLAG, "true")
    assert (S.live_order_block_reason(st) or "") == reason
