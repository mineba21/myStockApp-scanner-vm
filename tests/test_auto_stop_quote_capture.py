"""G7 일회성 usa20101 원본 필드 기록 (trading/auto_stop/quote_capture.py).

가짜 조회 클라이언트만 쓴다 (증권사·실주문·운영 DB 없음). 기록 여부와 무관하게 시세 결과·호출 수가 같아야 한다.
"""
import json
import os
import stat
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from trading.auto_stop import quote_capture as QC
from trading.auto_stop.brokers import LiveStopSellBroker
from trading.auto_stop.quotes import QuoteUnavailable
from trading.kiwoom_readonly import REAL_BASE_URL


def _raw(ticker="NVDA", exchange="ND", cur="-152.66", bid_tm="10:00", **extra):
    return {"stk_cd": ticker, "stex_tp": exchange, "cur_prc": cur, "pred_pre_sig": "5", "pred_pre": "-1.34",
            "base_pric": "154.00", "dt": "20261123", "bid_tm": bid_tm, **extra}


class _Client:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0

    def get_overseas_orderbook(self, token, *, exchange, ticker):
        self.calls += 1
        return {"quote": dict(self.outcomes.pop(0))}


def _broker(outcomes):
    cfg = SimpleNamespace(mode="real", base_url=REAL_BASE_URL, timeout_seconds=15)
    client = _Client(outcomes)
    b = LiveStopSellBroker(cfg, client=client, token="t", evidence=object(), clock=lambda: 1000.0)
    b.sleep = lambda s: None
    return b, client


def _future(hours=1):
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    QC._reset_for_tests()
    monkeypatch.delenv(QC.ENV_UNTIL, raising=False)
    monkeypatch.setenv("SCANNER_ORDER_JOURNAL_PATH", str(tmp_path / "journal.sqlite3"))
    yield
    QC._reset_for_tests()


def _rows(tmp_path):
    p = tmp_path / QC.CAPTURE_FILENAME
    return [json.loads(line) for line in p.read_text().splitlines()] if p.exists() else []


def test_off_by_default_writes_nothing(tmp_path):
    b, _ = _broker([_raw()])
    assert b.quote("NVDA", "ND").price == Decimal("152.66")
    assert not (tmp_path / QC.CAPTURE_FILENAME).exists()
    assert QC.capture_quote(_raw(), "NVDA", "ND", time.time(), True) is False


def test_on_records_only_allowed_fields_with_receive_time(tmp_path, monkeypatch):
    monkeypatch.setenv(QC.ENV_UNTIL, _future())
    raw = _raw(acnt_no="12345678901", token="Bearer secret", sel_1th_pre_bid="152.70", buy_1th_pre_bid="152.60")
    b, _ = _broker([raw])
    before = time.time()
    b.quote("NVDA", "ND")
    [row] = _rows(tmp_path)
    assert set(row) == {"ticker", "exchange", *QC.FIELDS, "received_at", "received_at_kst", "parse_ok"}
    assert (row["cur_prc"], row["pred_pre_sig"], row["pred_pre"], row["base_pric"], row["dt"], row["bid_tm"]) == \
        ("-152.66", "5", "-1.34", "154.00", "20261123", "10:00")
    assert row["ticker"] == "NVDA" and row["exchange"] == "ND" and row["parse_ok"] is True
    assert before <= row["received_at"] <= time.time()
    text = (tmp_path / QC.CAPTURE_FILENAME).read_text()
    assert "12345678901" not in text and "secret" not in text and "152.70" not in text
    assert stat.S_IMODE(os.stat(tmp_path / QC.CAPTURE_FILENAME).st_mode) == 0o600


@pytest.mark.parametrize("raw", [
    _raw(cur="-152.66"), _raw(cur="+152.66"), _raw(cur="152.66"), _raw(cur="1,152.66"),
    _raw(cur="-152.66", sel_1th_pre_bid="152.70", buy_1th_pre_bid="-152.60"),
])
def test_quote_result_and_call_count_identical_on_and_off(raw, monkeypatch):
    off, c_off = _broker([raw])
    q_off = off.quote("NVDA", "ND")
    monkeypatch.setenv(QC.ENV_UNTIL, _future())
    on, c_on = _broker([raw])
    q_on = on.quote("NVDA", "ND")
    assert q_on == q_off
    assert c_on.calls == c_off.calls == 1


def test_write_failure_never_affects_quote(tmp_path, monkeypatch):
    monkeypatch.setenv(QC.ENV_UNTIL, _future())
    monkeypatch.setenv("SCANNER_ORDER_JOURNAL_PATH", str(tmp_path / "missing_dir" / "journal.sqlite3"))
    b, _ = _broker([_raw()])
    assert b.quote("NVDA", "ND").price == Decimal("152.66")

    monkeypatch.setenv("SCANNER_ORDER_JOURNAL_PATH", str(tmp_path / "journal.sqlite3"))
    (tmp_path / QC.CAPTURE_FILENAME).mkdir()          # 기록 파일 자리에 폴더 → os.open 실패
    b, _ = _broker([_raw()])
    assert b.quote("NVDA", "ND").price == Decimal("152.66")
    assert QC.capture_quote(_raw(bid_tm="10:05"), "NVDA", "ND", time.time(), True) is False


def test_parse_failure_keeps_same_error_and_records_parse_flag(tmp_path, monkeypatch):
    bad = _raw(cur="abc")
    off, _ = _broker([bad])
    with pytest.raises(QuoteUnavailable) as e_off:
        off.quote("NVDA", "ND")
    monkeypatch.setenv(QC.ENV_UNTIL, _future())
    on, _ = _broker([bad])
    with pytest.raises(QuoteUnavailable) as e_on:
        on.quote("NVDA", "ND")
    assert str(e_on.value) == str(e_off.value) and e_on.value.info == e_off.value.info
    [row] = _rows(tmp_path)
    assert row["parse_ok"] is False and row["cur_prc"] == "abc"


def test_symbol_mismatch_is_not_recorded(tmp_path, monkeypatch):
    monkeypatch.setenv(QC.ENV_UNTIL, _future())
    b, _ = _broker([_raw(ticker="NVDX")])
    with pytest.raises(QuoteUnavailable):
        b.quote("NVDA", "ND")
    assert _rows(tmp_path) == []
    assert QC.capture_quote(_raw(exchange="NY"), "NVDA", "ND", time.time(), True) is False


def test_until_expired_invalid_or_naive_kst(monkeypatch):
    now = time.time()
    monkeypatch.setenv(QC.ENV_UNTIL, (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat())
    assert QC.capture_until(now) is None
    assert QC.capture_quote(_raw(), "NVDA", "ND", now, True) is False
    monkeypatch.setenv(QC.ENV_UNTIL, "내일")
    assert QC.capture_until(now) is None
    monkeypatch.setenv(QC.ENV_UNTIL, "2026-12-18T06:00:00")
    expected = datetime(2026, 12, 18, 6, 0, tzinfo=QC.KST).timestamp()
    assert QC.capture_until(expected - 10) == expected
    assert QC.capture_until(expected) is None


def test_stops_after_until_without_restart(tmp_path, monkeypatch):
    monkeypatch.setenv(QC.ENV_UNTIL, "2026-12-18T06:00:00+09:00")
    end = datetime(2026, 12, 18, 6, 0, tzinfo=QC.KST).timestamp()
    assert QC.capture_quote(_raw(bid_tm="15:59"), "NVDA", "ND", end - 30, True) is True
    assert QC.capture_quote(_raw(bid_tm="16:00"), "NVDA", "ND", end + 30, True) is False
    assert len(_rows(tmp_path)) == 1


def test_throttle_by_broker_time_or_interval(tmp_path, monkeypatch):
    monkeypatch.setenv(QC.ENV_UNTIL, "2099-01-01T00:00:00+00:00")
    t = 1_900_000_000.0
    assert QC.capture_quote(_raw(bid_tm="10:00"), "NVDA", "ND", t, True)
    assert not QC.capture_quote(_raw(bid_tm="10:00", cur="-152.70"), "NVDA", "ND", t + 20, True)
    assert QC.capture_quote(_raw(bid_tm="10:01"), "NVDA", "ND", t + 30, True)
    assert not QC.capture_quote(_raw(bid_tm="10:01"), "NVDA", "ND", t + 80, True)
    assert QC.capture_quote(_raw(bid_tm="10:01"), "NVDA", "ND", t + 90, True)       # 60초 경과: 정체도 남긴다
    assert QC.capture_quote(_raw(ticker="MMM", exchange="NY", bid_tm="10:00"), "MMM", "NY", t + 91, True)
    assert [r["bid_tm"] for r in _rows(tmp_path)] == ["10:00", "10:01", "10:01", "10:00"]


def test_max_lines_counts_existing_file_after_restart(tmp_path, monkeypatch):
    monkeypatch.setenv(QC.ENV_UNTIL, "2099-01-01T00:00:00+00:00")
    monkeypatch.setattr(QC, "MAX_LINES", 3)
    (tmp_path / QC.CAPTURE_FILENAME).write_text('{"x":1}\n{"x":2}\n')
    t = 1_900_000_000.0
    assert QC.capture_quote(_raw(bid_tm="10:00"), "NVDA", "ND", t, True)
    assert not QC.capture_quote(_raw(bid_tm="10:01"), "NVDA", "ND", t + 60, True)
    assert len((tmp_path / QC.CAPTURE_FILENAME).read_text().splitlines()) == 3


def test_no_journal_path_means_off(monkeypatch):
    monkeypatch.setenv(QC.ENV_UNTIL, "2099-01-01T00:00:00+00:00")
    monkeypatch.delenv("SCANNER_ORDER_JOURNAL_PATH", raising=False)
    assert QC.capture_quote(_raw(), "NVDA", "ND", time.time(), True) is False
