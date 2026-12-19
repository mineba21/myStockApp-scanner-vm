"""기존 tick + 임시 SQLite + 가짜 키움/Slack. 주문 또는 운영 자격증명을 쓰지 않는다."""
from datetime import datetime
from decimal import Decimal
from unittest.mock import Mock

import pytest

from tests.auto_stop_fakes import Harness
from trading.auto_stop import first_sell, runner
from trading.auto_stop.brokers import BalanceUnavailable, LiveStopSellBroker
from trading.kiwoom_execution_evidence import KST
from trading.kiwoom_readonly import KiwoomConfig, KiwoomError, KiwoomReadOnlyClient


def start(tmp_path, monkeypatch, tickers=("CINF",)):
    h = Harness(tmp_path, monkeypatch, balance_sync_sec=300, replace_enabled=False)
    for t in tickers:
        qty = {"CINF": 5, "EVRG": 48}[t]
        h.broker.holding[t] = dict(qty=qty, sellable=qty, avg_cost=Decimal("50"))
        h.add(ticker=t, qty=qty, broker_qty=qty)
    h.broker.price = Decimal("44")
    h.tick()
    assert len(h.broker.sells) == len(tickers)
    # 보고 대상의 사후 저널을 재현한다. #30의 승인 로직에 의존하지 않는다.
    with h.store.tx() as db:
        db.execute("UPDATE auto_stop_positions SET source='PROMOTED',source_ref='alternative:20261218:shadow:'||id")
    h.clock.advance(30)
    h.broker.report_holdings = Mock(side_effect=h.broker.holdings)
    return h


def fill(h, qty=5, index=0, **change):
    o = h.orders()[index]
    row = h.broker.fill(o["order_number"], qty)
    row.update(account="account1", price=o["limit_price"], cntr_uv="43.9100", cntr_time="00:00:15",
               matched_intent_id=o["id"], ordered_at=o["sent_at"], order_date="20261123")
    row.update(change)


def reports(h):
    return [msg for sev, msg in h.sent_alerts if msg.startswith(first_sell.HEADER)]


def test_report_after_sold_and_restart(tmp_path, monkeypatch):
    h = start(tmp_path, monkeypatch)
    fill(h)
    h.tick()
    msg, = reports(h)
    assert "MATCHED" in msg and "지정가 43.78 USD" in msg and "체결단가 43.9100 USD" in msg
    assert "누적 체결 5주" in msg and "5 → 0주" in msg
    assert h.pos(1)["broker_qty_last"] == 5 and h.pos(1)["state"] == "SOLD"
    h.engine = h.new_engine("new")
    h.tick(2)
    assert reports(h) == [msg]
    assert len(h.broker.sells) == 1 and not h.broker.cancels
    h.broker.report_holdings.assert_called_once()


def test_both_sell_one_read(tmp_path, monkeypatch):
    h = start(tmp_path, monkeypatch, ("CINF", "EVRG"))
    for i, o in enumerate(h.orders()):
        fill(h, o["requested_qty"], i)
    h.tick()
    h.broker.report_holdings.assert_called_once()
    assert len(reports(h)) == 2 and all("MATCHED" in msg for msg in reports(h))
    assert any("48 → 0주" in msg for msg in reports(h))


def test_partial_then_full(tmp_path, monkeypatch):
    h = start(tmp_path, monkeypatch)
    fill(h, 2)
    h.tick(2)
    msg, = reports(h)
    assert "REVIEW" in msg and "5 → 3주" in msg and "누적 체결 2주" in msg
    fill(h)
    h.tick()
    assert len(reports(h)) == 2 and "MATCHED" in reports(h)[1]
    assert len(h.broker.sells) == 1 and not h.broker.cancels


@pytest.mark.parametrize("change", [
    dict(cntr_uv=None), dict(cntr_uv="0"), dict(cntr_uv="43.77"), dict(cntr_uv="NaN"),
    dict(cntr_time="25:00:00"), dict(cntr_time="01:00:00"), dict(order_date="20261122"),
    dict(order_number="bad"), dict(cntr_uv={"secret": "LEAK"}), dict(price="45"),
    dict(account="account2"), dict(order_number="123"), dict(ticker="EVRG"), dict(side="BUY"),
    dict(quantity=9), dict(remaining_quantity=1), dict(matched_intent_id=45), dict(ordered_at=0),
])
def test_bad_proof_review_only(tmp_path, monkeypatch, change):
    h = start(tmp_path, monkeypatch)
    fill(h, **change)
    h.tick(2)
    msg, = reports(h)
    assert "REVIEW" in msg and "LEAK" not in msg
    assert h.pos(1)["state"] == "SOLD" and h.orders()[0]["state"] == "FILLED"
    assert len(h.broker.sells) == 1 and not h.broker.cancels


@pytest.mark.parametrize("failure", [True, False])
def test_unproven_balance(tmp_path, monkeypatch, failure):
    h = start(tmp_path, monkeypatch)
    fill(h)
    if failure:
        h.broker.report_holdings.side_effect = KiwoomError("LEAK")
    else:
        h.broker.holding["CINF"]["qty"] = 1
    h.tick(2)
    msg, = reports(h)
    assert "REVIEW" in msg and "LEAK" not in msg
    assert ("5 → ?주" if failure else "5 → 1주") in msg
    h.broker.report_holdings.assert_called_once()


def test_no_tag_no_report(tmp_path, monkeypatch):
    h = start(tmp_path, monkeypatch)
    with h.store.tx() as db:
        db.execute("UPDATE auto_stop_positions SET source_ref='shadow:1'")
    fill(h)
    h.tick()
    assert not reports(h)
    h.broker.report_holdings.assert_not_called()


def test_slack_failure_not_masked(tmp_path, monkeypatch):
    h = start(tmp_path, monkeypatch)
    slack, telegram = Mock(return_value=False), Mock(return_value=True)
    monkeypatch.setattr("notifications.slack.send_slack_message", slack)
    monkeypatch.setattr("notifications.telegram.send_telegram_message", telegram)
    h.engine.notifier = runner.notifier
    fill(h)
    h.tick()
    alert = lambda: next(a for a in h.store.recent_alerts() if a["dedup_key"].startswith("first_sell:"))
    assert alert()["state"] == "FAILED"
    slack.return_value = True
    h.tick()
    assert alert()["state"] == "SENT" and alert()["attempts"] == 2
    h.broker.report_holdings.assert_called_once()


def adapter():
    cfg = KiwoomConfig("dummy", "dummy", mode="real")
    client = KiwoomReadOnlyClient(cfg)
    client.session.post = Mock(side_effect=AssertionError("unexpected HTTP"))
    client.issue_token = Mock(side_effect=AssertionError("no token"))
    return LiveStopSellBroker(cfg, client=client, token="existing")


def test_status_preserves_fill_price_from_same_row():
    b = adapter()
    at = datetime(2026, 12, 21, 23, 42, 1, tzinfo=KST).timestamp()
    raw = dict(ord_no="77", stk_cd="CINF", slby_tp_nm="매도", crnc_code="USD", ord_qty="5",
               cntr_qty="5", ord_remnq="0", cncl_qty="0", mdfy_qty="0", ord_uv="43.78",
               cntr_uv="43.99", ord_time="23:42:01", cntr_time="23:42:02", ord_stat_nm="체결완료")
    b.evidence.rows = Mock(return_value=[raw])
    o = dict(id=3, ticker="CINF", order_number="77", requested_qty=5, limit_price="43.78",
             sent_at=at, created_at=at)
    row = b.status(o)
    assert row["price"] == "43.78" and row["cntr_uv"] == "43.99" and row["cntr_time"] == "23:42:02"
    b.evidence.rows.assert_called_once()
    raw["cntr_uv"] = {"secret": "LEAK"}
    assert b.status(o)["cntr_uv"] is None
    b.client.issue_token.assert_not_called()


@pytest.mark.parametrize("bad", [KiwoomError("8005"), {"complete": False, "holdings": []},
                                  {"complete": True}, {"complete": True, "holdings": [{}]}])
def test_balance_no_reissue_or_recovery(bad):
    b = adapter()
    auth = Mock()
    b.attach_auth(auth)
    b.client.get_overseas_account_balance = Mock(side_effect=[bad])
    with pytest.raises((KiwoomError, BalanceUnavailable)):
        b.report_holdings()
    b.client.get_overseas_account_balance.assert_called_once_with("existing")
    b.client.issue_token.assert_not_called()
    assert not auth.mock_calls and b._meter.deadline is None


def test_reuse_fresh_normal_balance(tmp_path, monkeypatch):
    h = start(tmp_path, monkeypatch)
    fill(h)
    h.set(balance_sync_sec=0)
    normal = h.broker.holdings

    def sync():
        h.clock.advance(1)
        return normal()

    h.broker.holdings = sync
    h.tick()
    assert "MATCHED" in reports(h)[0]
    h.broker.report_holdings.assert_not_called()


def test_report_after_crash_with_stale_evidence(tmp_path, monkeypatch):
    h = start(tmp_path, monkeypatch)
    fill(h)
    with monkeypatch.context() as m:
        m.setattr(first_sell, "report", Mock(side_effect=RuntimeError()))
        assert h.tick()["status"] == "OK"
    assert not reports(h) and h.pos(1)["state"] == "SOLD"
    h.clock.advance(301)
    h.engine = h.new_engine("new")
    h.tick()
    assert "REVIEW" in reports(h)[0]
    h.broker.report_holdings.assert_not_called()


def test_missing_order_number_does_not_swallow_alert(tmp_path, monkeypatch):
    h = start(tmp_path, monkeypatch)
    with h.store.tx() as db:
        db.execute("UPDATE auto_stop_orders SET state='UNKNOWN', order_number=NULL")
    h.tick(2)
    msg, = reports(h)
    assert "REVIEW" in msg and "주문 미확인" in msg
    h.broker.report_holdings.assert_not_called()


def test_complete_zero_balance_and_no_issue():
    b = adapter()
    b.client.get_overseas_account_balance = Mock(return_value={"complete": True, "holdings": []})
    assert b.report_holdings() == {}
    b.client.issue_token.assert_not_called()
    b.token = ""
    with pytest.raises(BalanceUnavailable):
        b.report_holdings()
    b.client.get_overseas_account_balance.assert_called_once_with("existing")
