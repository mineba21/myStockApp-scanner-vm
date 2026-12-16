"""G7 일회성 usa20101 원본 필드 기록 (trading/auto_stop/quote_capture.py).

가짜 조회 클라이언트만 쓴다 (증권사·실주문·운영 DB 없음). 기록 여부와 무관하게 시세 결과·호출 수가 같아야 한다.
FIFO·잠금 반례는 별도 프로세스에서 제한 시간을 두고 실행한다 (테스트 자체가 무한 대기하지 않도록).
"""
import errno
import json
import os
import socket
import stat
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from trading.auto_stop import brokers
from trading.auto_stop import quote_capture as QC
from trading.auto_stop.brokers import LiveStopSellBroker
from trading.auto_stop.quotes import QuoteUnavailable
from trading.kiwoom_readonly import REAL_BASE_URL

REPO = Path(__file__).resolve().parents[1]
FIXED = 2_000_000_000.123456        # 2033년: 아래 UNTIL(2099)보다 앞
FAR = "2099-01-01T00:00:00+00:00"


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


def _cap(tmp_path):
    return tmp_path / QC.CAPTURE_FILENAME


def _rows(tmp_path):
    p = _cap(tmp_path)
    return [json.loads(line) for line in p.read_text().splitlines()] if p.exists() else []


def _send(raw=None, t=FIXED, ticker="NVDA", exchange="ND", parse_ok=True):
    return QC.capture_quote(raw or _raw(ticker=ticker, exchange=exchange), ticker, exchange, t, parse_ok)


# ── 기본 동작 (기존 15건) ──────────────────────────────────────────────

def test_off_by_default_writes_nothing(tmp_path):
    b, _ = _broker([_raw()])
    assert b.quote("NVDA", "ND").price == Decimal("152.66")
    assert not _cap(tmp_path).exists()
    assert QC.capture_quote(_raw(), "NVDA", "ND", time.time(), True) is False


def test_on_records_only_allowed_fields_with_receive_time(tmp_path, monkeypatch):
    monkeypatch.setenv(QC.ENV_UNTIL, FAR)
    raw = _raw(acnt_no="12345678901", token="Bearer secret", sel_1th_pre_bid="152.70", buy_1th_pre_bid="152.60")
    b, _ = _broker([raw])
    monkeypatch.setattr(brokers.time, "time", lambda: FIXED)     # 수신 시각 고정 → 결정적 비교
    b.quote("NVDA", "ND")
    [row] = _rows(tmp_path)
    assert set(row) == {"ticker", "exchange", *QC.FIELDS, "received_at", "received_at_kst", "parse_ok", "unverified"}
    assert (row["cur_prc"], row["pred_pre_sig"], row["pred_pre"], row["base_pric"], row["dt"], row["bid_tm"]) == \
        ("-152.66", "5", "-1.34", "154.00", "20261123", "10:00")
    assert row["ticker"] == "NVDA" and row["exchange"] == "ND" and row["parse_ok"] is True and row["unverified"] == []
    assert row["received_at"] == FIXED
    assert row["received_at_kst"] == datetime.fromtimestamp(FIXED, QC.KST).isoformat(timespec="milliseconds")
    text = _cap(tmp_path).read_text()
    assert "12345678901" not in text and "secret" not in text and "152.70" not in text
    assert stat.S_IMODE(os.stat(_cap(tmp_path)).st_mode) == 0o600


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
    _cap(tmp_path).mkdir()          # 기록 파일 자리에 폴더 → 기록 생략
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
    assert row["parse_ok"] is False and row["cur_prc"] is None and row["unverified"] == ["cur_prc"]
    assert "abc" not in _cap(tmp_path).read_text()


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
    assert QC.capture_until(expected - 0.001) == expected
    assert QC.capture_until(expected) is None


def test_stops_after_until_without_restart(tmp_path, monkeypatch):
    monkeypatch.setenv(QC.ENV_UNTIL, "2026-12-18T06:00:00+09:00")
    end = datetime(2026, 12, 18, 6, 0, tzinfo=QC.KST).timestamp()
    assert QC.capture_quote(_raw(bid_tm="15:59"), "NVDA", "ND", end - 30, True) is True
    assert QC.capture_quote(_raw(bid_tm="16:00"), "NVDA", "ND", end + 30, True) is False
    assert len(_rows(tmp_path)) == 1


def test_throttle_by_broker_time_or_interval(tmp_path, monkeypatch):
    monkeypatch.setenv(QC.ENV_UNTIL, FAR)
    t = FIXED
    assert _send(_raw(bid_tm="10:00"), t)
    assert not _send(_raw(bid_tm="10:00", cur="-152.70"), t + 20)     # 같은 분, 음수·완비 이미 기록
    assert _send(_raw(bid_tm="10:01"), t + 30)
    assert not _send(_raw(bid_tm="10:01"), t + 80)
    assert _send(_raw(bid_tm="10:01"), t + 90)       # 60초 경과: 정체도 남긴다
    assert _send(_raw(ticker="MMM", exchange="NY", bid_tm="10:00"), t + 91, "MMM", "NY")
    assert [r["bid_tm"] for r in _rows(tmp_path)] == ["10:00", "10:01", "10:01", "10:00"]


def test_max_lines_counts_existing_file_after_restart(tmp_path, monkeypatch):
    monkeypatch.setenv(QC.ENV_UNTIL, FAR)
    monkeypatch.setattr(QC, "MAX_LINES", 3)
    _cap(tmp_path).write_text('{"x":1}\n{"x":2}\n')
    assert _send(_raw(bid_tm="10:00"))
    assert not _send(_raw(bid_tm="10:01"), FIXED + 60)
    assert len(_cap(tmp_path).read_text().splitlines()) == 3


def test_no_journal_path_means_off(monkeypatch):
    monkeypatch.setenv(QC.ENV_UNTIL, FAR)
    monkeypatch.delenv("SCANNER_ORDER_JOURNAL_PATH", raising=False)
    assert QC.capture_quote(_raw(), "NVDA", "ND", time.time(), True) is False


# ── P1 파일·잠금 안전 ──────────────────────────────────────────────────

_ISOLATED = r"""
import json, os, sys, threading, time
sys.path.insert(0, sys.argv[1])
import tests.conftest                                  # 운영 .env 격리를 먼저 적용
from tests.test_auto_stop_quote_capture import _broker, _raw
from trading.auto_stop import quote_capture as QC
case, out = sys.argv[2], {}
if case == "fifo":
    os.mkfifo(QC.capture_path())
def run(name, ticker):
    b, c = _broker([_raw(ticker=ticker)])
    out[name] = str(b.quote(ticker, "ND").price)
if case == "lock":
    assert QC._lock.acquire(blocking=False)         # 다른 기록이 진행 중인 상황
threads = [threading.Thread(target=run, args=(n, t), daemon=True) for n, t in (("a", "NVDA"), ("b", "MMM"))]
start = time.monotonic()
for th in threads:
    th.start()
for th in threads:
    th.join(5)
out["alive"] = [th.is_alive() for th in threads]
out["elapsed"] = time.monotonic() - start
out["locked_after"] = QC._lock.locked()
if case == "lock":
    QC._lock.release()
    out["locked_after"] = QC._lock.locked()
    b, _ = _broker([_raw(ticker="AAPL")])
    b.quote("AAPL", "ND")
p = QC.capture_path()
out["is_fifo"] = os.path.exists(p) and not os.path.isfile(p)
out["rows"] = [json.loads(l)["ticker"] for l in open(p)] if os.path.isfile(p) else []
print(json.dumps(out))
"""


def _isolated(case, tmp_path):
    env = {**os.environ, QC.ENV_UNTIL: FAR, "SCANNER_ORDER_JOURNAL_PATH": str(tmp_path / "journal.sqlite3"),
           "HOME": str(tmp_path), "PYTHONDONTWRITEBYTECODE": "1"}
    r = subprocess.run([sys.executable, "-c", _ISOLATED, str(REPO), case], cwd=tmp_path, env=env,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr[-2000:]
    return json.loads(r.stdout.strip().splitlines()[-1])


def test_fifo_never_blocks_quote_or_other_ticker(tmp_path):
    out = _isolated("fifo", tmp_path)
    assert out["alive"] == [False, False] and out["elapsed"] < 5
    assert out["a"] == "152.66" and out["b"] == "152.66"
    assert out["locked_after"] is False and out["is_fifo"] is True


def test_lock_contention_skips_sample_without_waiting(tmp_path):
    out = _isolated("lock", tmp_path)
    assert out["alive"] == [False, False] and out["elapsed"] < 5
    assert out["a"] == "152.66" and out["b"] == "152.66"
    assert out["locked_after"] is False
    assert out["rows"] == ["AAPL"]          # 잠금 중 표본 2개는 생략, 해제 후 표본은 기록


def test_symlink_target_untouched(tmp_path, monkeypatch):
    monkeypatch.setenv(QC.ENV_UNTIL, FAR)
    target = tmp_path / "dummy"
    target.write_bytes(b"dummy\n")
    target.chmod(0o644)
    _cap(tmp_path).symlink_to(target)
    b, _ = _broker([_raw()])
    assert b.quote("NVDA", "ND").price == Decimal("152.66")
    assert target.read_bytes() == b"dummy\n" and stat.S_IMODE(target.stat().st_mode) == 0o644


def test_hardlink_skipped_and_unchanged(tmp_path, monkeypatch):
    monkeypatch.setenv(QC.ENV_UNTIL, FAR)
    other = tmp_path / "other"
    other.write_bytes(b"keep\n")
    other.chmod(0o644)
    os.link(other, _cap(tmp_path))
    assert not _send()
    assert other.read_bytes() == b"keep\n" and stat.S_IMODE(other.stat().st_mode) == 0o644


def test_socket_skipped(tmp_path, monkeypatch):
    monkeypatch.setenv(QC.ENV_UNTIL, FAR)
    monkeypatch.chdir(tmp_path)
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.bind(QC.CAPTURE_FILENAME)
        assert stat.S_ISSOCK(os.lstat(_cap(tmp_path)).st_mode)
        b, _ = _broker([_raw()])
        assert b.quote("NVDA", "ND").price == Decimal("152.66")
        assert not _send(_raw(bid_tm="10:09"))
    finally:
        s.close()


def test_other_owner_skipped_without_chmod(tmp_path, monkeypatch):
    monkeypatch.setenv(QC.ENV_UNTIL, FAR)
    p = _cap(tmp_path)
    p.write_bytes(b"")
    p.chmod(0o644)
    monkeypatch.setattr(QC.os, "geteuid", lambda: os.getuid() + 1)
    assert not _send()
    assert p.read_bytes() == b"" and stat.S_IMODE(p.stat().st_mode) == 0o644


def test_oversized_file_not_read_or_written(tmp_path, monkeypatch):
    monkeypatch.setenv(QC.ENV_UNTIL, FAR)
    p = _cap(tmp_path)
    with open(p, "wb") as fh:
        fh.truncate(QC.MAX_FILE_BYTES + 1)
    p.chmod(0o600)
    assert not _send()
    assert p.stat().st_size == QC.MAX_FILE_BYTES + 1 and QC._lines == {}


def test_line_count_stops_at_limit(tmp_path, monkeypatch):
    monkeypatch.setenv(QC.ENV_UNTIL, FAR)
    monkeypatch.setattr(QC, "MAX_LINES", 3)
    p = _cap(tmp_path)
    p.write_bytes(b"{}\n" * 10)
    p.chmod(0o600)
    assert not _send()
    assert list(QC._lines.values()) == [3] and p.read_bytes() == b"{}\n" * 10


@pytest.mark.skipif(os.geteuid() == 0, reason="root 는 권한 검사를 우회한다")
def test_permission_error_skips_sample(tmp_path, monkeypatch):
    monkeypatch.setenv(QC.ENV_UNTIL, FAR)
    p = _cap(tmp_path)
    p.touch()
    p.chmod(0o400)
    b, _ = _broker([_raw()])
    assert b.quote("NVDA", "ND").price == Decimal("152.66")
    assert p.stat().st_size == 0


def test_disk_full_skips_then_next_sample_recorded(tmp_path, monkeypatch):
    monkeypatch.setenv(QC.ENV_UNTIL, FAR)

    def full(fd, data):
        raise OSError(errno.ENOSPC, "No space left on device")
    with monkeypatch.context() as m:
        m.setattr(QC, "_write", full)
        b, _ = _broker([_raw()])
        assert b.quote("NVDA", "ND").price == Decimal("152.66")
        assert not _send()
    assert _send(t=FIXED + 1)                    # 실패를 성공으로 치지 않아 같은 분 다음 표본이 기록됨
    assert len(_rows(tmp_path)) == 1


def test_short_write_not_success_and_next_line_separated(tmp_path, monkeypatch):
    monkeypatch.setenv(QC.ENV_UNTIL, FAR)
    real = os.write
    with monkeypatch.context() as m:
        m.setattr(QC, "_write", lambda fd, data: real(fd, data[:5]))
        assert not _send()
    assert _send(t=FIXED + 1)
    lines = _cap(tmp_path).read_text().split("\n")
    assert len(lines) == 3 and lines[2] == ""
    with pytest.raises(json.JSONDecodeError):
        json.loads(lines[0])                     # 조각은 JSON 이 아닌 줄로 분리되어 남음 (삭제·수정 안 함)
    assert json.loads(lines[1])["received_at"] == FIXED + 1


def test_nested_long_or_malformed_values_not_recorded(tmp_path, monkeypatch):
    monkeypatch.setenv(QC.ENV_UNTIL, FAR)
    raw = _raw(pred_pre={"token": "FAKE_VALUE"}, base_pric=["FAKE_LIST"], dt="2" * 33,
               cur_prc="Bearer FAKE_TOKEN", pred_pre_sig=True, bid_tm="12345678901")
    assert _send(raw)
    [row] = _rows(tmp_path)
    assert all(row[k] is None for k in QC.FIELDS)
    assert set(row["unverified"]) == set(QC.FIELDS)
    text = _cap(tmp_path).read_text()
    assert "FAKE" not in text and "2" * 33 not in text and "12345678901" not in text


# ── P2 같은 분 표본 ────────────────────────────────────────────────────

def _seq(tmp_path, raws):
    b, c = _broker(raws)
    for _ in raws:
        try:
            b.quote("NVDA", "ND")
        except QuoteUnavailable:
            pass
    assert c.calls == len(raws)
    return _rows(tmp_path)


def _plus():
    return _raw(cur="+154.01", pred_pre_sig="2", pred_pre="+0.01", base_pric="154.00")


def test_same_minute_first_negative_after_positive(tmp_path, monkeypatch):
    monkeypatch.setenv(QC.ENV_UNTIL, FAR)
    rows = _seq(tmp_path, [_plus(), _raw()])
    assert [r["cur_prc"] for r in rows] == ["+154.01", "-152.66"]


def test_same_minute_missing_field_then_complete(tmp_path, monkeypatch):
    monkeypatch.setenv(QC.ENV_UNTIL, FAR)
    missing = _raw()
    del missing["pred_pre_sig"]
    rows = _seq(tmp_path, [missing, _raw()])
    assert [r["unverified"] for r in rows] == [["pred_pre_sig"], []]


def test_same_minute_parse_failure_then_recovery(tmp_path, monkeypatch):
    monkeypatch.setenv(QC.ENV_UNTIL, FAR)
    rows = _seq(tmp_path, [_raw(cur="abc"), _raw()])
    assert [(r["parse_ok"], r["cur_prc"]) for r in rows] == [(False, None), (True, "-152.66")]


def test_same_minute_incomplete_negative_then_complete_negative(tmp_path, monkeypatch):
    monkeypatch.setenv(QC.ENV_UNTIL, FAR)
    neg_missing = _raw()
    del neg_missing["base_pric"]
    rows = _seq(tmp_path, [neg_missing, _raw()])
    assert [(r["cur_prc"], r["unverified"]) for r in rows] == [("-152.66", ["base_pric"]), ("-152.66", [])]


def test_same_minute_repeats_stay_bounded_and_new_minute_resets(tmp_path, monkeypatch):
    monkeypatch.setenv(QC.ENV_UNTIL, FAR)
    missing = _raw()
    del missing["pred_pre_sig"]
    flapping = [_plus(), _raw(), _raw(), _plus(), _raw(), missing, _raw(), _raw(cur="abc"), _raw(), _plus()]
    rows = _seq(tmp_path, flapping)
    assert [r["cur_prc"] for r in rows] == ["+154.01", "-152.66"]      # 최초 표본 + 최초 음수만
    QC._reset_for_tests()
    _cap(tmp_path).unlink()
    rows = _seq(tmp_path, [_plus(), _raw(), _raw(bid_tm="10:01", cur="+154.01", pred_pre="+0.01",
                                                  pred_pre_sig="2"), _raw(bid_tm="10:01")])
    assert [(r["bid_tm"], r["cur_prc"]) for r in rows] == \
        [("10:00", "+154.01"), ("10:00", "-152.66"), ("10:01", "+154.01"), ("10:01", "-152.66")]


# ── SHADOW 실제 연결 경로 ─────────────────────────────────────────────

def test_shadow_factory_real_read_client_path_no_token_issue(tmp_path, monkeypatch):
    from trading.auto_stop import runner
    from trading.kiwoom_readonly import KiwoomReadOnlyClient
    calls, issued = [], []

    def post(url, headers, **kw):
        calls.append(headers["api-id"])
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: dict(_raw(), return_code=0),
                               headers={"cont-yn": "N"}, status_code=200)
    monkeypatch.setattr(KiwoomReadOnlyClient, "issue_token", lambda self, *a, **k: issued.append(1))
    cfg = SimpleNamespace(mode="real", base_url=REAL_BASE_URL, timeout_seconds=15)
    b, _ = _broker([])
    b.client = KiwoomReadOnlyClient(cfg, session=SimpleNamespace(post=post))
    monkeypatch.setattr(runner, "live_reader", lambda **kw: b)
    sh = runner.broker_factory("SHADOW")
    off = sh.quote("NVDA", "ND")
    assert not _rows(tmp_path)
    monkeypatch.setenv(QC.ENV_UNTIL, _future())
    assert sh.quote("NVDA", "ND") == off
    assert calls == ["usa20101", "usa20101"] and issued == []
    [row] = _rows(tmp_path)
    assert all(row[k] == _raw()[k] for k in QC.FIELDS) and row["unverified"] == []
