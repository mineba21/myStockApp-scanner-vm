"""UST20001_SELL 1주 실매도 검증 (trading/auto_stop/sell_verify.py). 모의 브로커·임시 SQLite 만, 네트워크·실주문 없음.

2026-12-07 Codex 통합 리뷰 반례(R1~R9)를 각각 재현 조건 그대로 두고, 수정 후 전송 0회·거짓 VERIFIED 0건을 확인한다.
"""
from __future__ import annotations

import json
import multiprocessing
import os
import shutil
import sqlite3
import stat
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from tests.auto_stop_fakes import (LIVE_ENV, Clock, Engine, FakeBroker, Harness, migrated_journal,
                                   settings as make_settings, ts)
from trading.auto_stop import sell_verify as V
from trading.auto_stop.brokers import LiveStopSellBroker
from trading.auto_stop.store import AutoStopStore
from trading.auto_stop.verify_lock import VERIFY_LOCK_KEY
from trading.kiwoom_execution_evidence import KST
from trading.kiwoom_orders import KiwoomOrderClient, OrderRejected, OrderUnknown
from trading.kiwoom_readonly import REAL_BASE_URL, KiwoomError

SWITCHES = {"KIWOOM_WEB_ENABLED": "true", "KIWOOM_TRADING_ENABLED": "true", "ACCOUNT1_ORDER_ENABLED": "true"}


def kst_ordered_at(t, us_day):
    """ExecutionEvidence.normalize 와 같은 정규화: ord_dt(미국 거래일) + ord_time(KST)."""
    hhmmss = datetime.fromtimestamp(t, KST).strftime("%H:%M:%S")
    return datetime.strptime(us_day + " " + hhmmss, "%Y%m%d %H:%M:%S").replace(tzinfo=KST).timestamp()


SEND_OK = ts(2026, 11, 23, 9, 45)


@pytest.fixture
def any_send_window(monkeypatch):
    """전송 시각 제한(KST 날짜 = 미국 거래일)만 끈다. 대조의 귀속 판정은 그대로 둔다 (cutoff·세션 경계 등 다른 조건 시험용)."""
    monkeypatch.setattr(V, "send_window_problem", lambda t: None)


class VerifyBroker(FakeBroker):
    """FakeBroker + 미국 거래일 주문내역(order_history). 전송 행은 FakeBroker.rows 와 같은 객체라 fill() 이 반영된다."""

    def __init__(self, clock, **kw):
        super().__init__(clock, **kw)
        self.history, self.history_calls = {}, []
        self.orders = object()                         # 주문 가능한 브로커 표시 (실제 주문 객체 아님)

    def order_history(self, day):
        self.history_calls.append(day)
        return [dict(r) for r in self.history.get(day, [])]

    def sell(self, ticker, exchange, qty, price):
        res = super().sell(ticker, exchange, qty, price)
        n, t = res["order_number"], self.clock()
        us_day = V._us_day(t)
        row = self.rows[n]
        row.update(order_number=n.zfill(9), price=str(price), account="account1", order_date=us_day,
                   ordered_at=kst_ordered_at(t, us_day))
        self.history.setdefault(us_day, []).append(row)
        return res

    def add_history(self, day, **row):
        base = {"ticker": "T", "side": "SELL", "quantity": 1, "filled_quantity": 0, "remaining_quantity": 1,
                "price": "49.75", "state": "OPEN", "ordered_at": self.clock(), "order_date": day,
                "account": "account1"}
        base.update(row)
        self.history.setdefault(day, []).append(base)
        return base


class Env:
    def __init__(self, tmp_path, monkeypatch, *, switches=True, clock=None, broker=None, st=None, init=True):
        for k, v in SWITCHES.items():
            if switches:
                monkeypatch.setenv(k, v)
            else:
                monkeypatch.delenv(k, raising=False)
        # 기본 시각: 월요일 09:45 ET = KST 23:45 (미국 거래일 = KST 날짜, 주문 귀속이 날짜 계약과 무관한 전송 구간).
        self.clock = clock or Clock(SEND_OK)
        self.st = st or replace(make_settings(tmp_path), mode="OFF")
        monkeypatch.setenv("SCANNER_ORDER_JOURNAL_PATH", self.st.journal_path)
        migrated_journal(self.st.journal_path)
        self.store = AutoStopStore(self.st.journal_path)
        # 전송 선점 파일: 실제 홈 디렉터리가 아니라 임시 경로 (테스트가 실도구 실행을 막지 않도록)
        self.marker = tmp_path / "home" / ".mystockapp" / "ust20001_verify_send_claimed.json"
        self.journal = V.VerifyJournal(self.st.journal_path, expected_path=self.st.journal_path,
                                       send_marker=self.marker, require_identity=False)
        if init:
            self.journal.init(self.clock())
        self.broker = broker or VerifyBroker(self.clock, price="50.00", qty=3)

    def preflight(self, ticker="T"):
        return V.preflight(broker=self.broker, journal=self.journal, settings=self.st, ticker=ticker, now=self.clock)

    def approve(self, ticker="T"):
        plan = self.preflight(ticker)
        return plan, self.journal.issue(plan, self.clock())

    def execute(self, ticker="T", price=None, approval=None):
        if approval is None:
            plan, approval = self.approve(ticker)
            price = price or plan["limit_price"]
        return V.execute(broker=self.broker, journal=self.journal, settings=self.st, ticker=ticker,
                         price=price or "49.75", approval=approval, now=self.clock)

    def reconcile(self, **kw):
        return V.reconcile(broker=self.broker, journal=self.journal, now=self.clock, **kw)

    def lock(self):
        return self.journal.lock()


@pytest.fixture
def env(tmp_path, monkeypatch):
    return Env(tmp_path, monkeypatch)


def no_send(env, before=0):
    assert len(env.broker.sells) == before, "차단된 경로는 브로커 전송 0회여야 한다"


# ── 사전 점검 ──────────────────────────────────────────────────────
def test_preflight_plans_one_share_limit_without_side_effects(env):
    plan = env.preflight()
    assert plan["qty"] == 1 and plan["account"] == "account1" and plan["exchange"] == "ND"
    assert plan["ref_price"] == "50.00" and plan["limit_price"] == "49.75"     # 50bps 슬리피지, 엔진과 같은 계산
    assert plan["held"] == 3 and plan["sellable"] == 3 and plan["preexisting_orders"] == []
    assert plan["journal_id"] == env.journal.identity["id"] and plan["us_day"] == "20261123"
    assert env.broker.history_calls == ["20261123"]               # 전송 구간에서는 미국 거래일 = KST 날짜
    assert env.broker.sells == [] and env.journal.attempts() == [] and env.lock() is None


def test_issued_approval_is_single_use_format(env):
    plan, approval = env.approve()
    j = env.journal.identity["id"][:8]
    assert approval.startswith(f"SELL:T:1@49.75:account1:J{j}:N") and V.APPROVAL_RE.match(approval)
    _, approval2 = env.approve()
    assert approval2 != approval                       # 발급마다 다른 일회용 번호


@pytest.mark.parametrize("ticker", ["CINF", "evrg", " EVRG "])
def test_managed_tickers_are_always_excluded(env, ticker):
    env.broker.holding = {ticker.strip().upper(): {"qty": 5, "sellable": 5, "avg_cost": Decimal("1")}}
    with pytest.raises(V.VerifyRefused, match="제외"):
        env.preflight(ticker)


@pytest.mark.parametrize("ticker", ["", "T;DROP", "1ABC", "A" * 11])
def test_invalid_ticker_format_refused(env, ticker):
    with pytest.raises(V.VerifyRefused, match="형식"):
        env.preflight(ticker)


@pytest.mark.parametrize("mode", ["SHADOW", "LIVE"])
def test_ticker_managed_by_auto_stop_refused_in_any_mode(env, mode):
    env.store.insert_position(env.clock(), mode=mode, ticker="T", exchange="ND", source="MANUAL_LINK",
                              scan_result_id=1, signal_snapshot={}, stop_price=Decimal("45"), qty=1,
                              broker_qty=3, avg_cost="60", max_active=20)
    with pytest.raises(V.VerifyRefused, match="관리 중"):
        env.preflight()


@pytest.mark.parametrize("when", [ts(2026, 11, 23, 9, 0), ts(2026, 11, 23, 15, 56), ts(2026, 11, 22, 11, 0)])
def test_outside_regular_session_or_after_cutoff_refused(env, when):
    env.clock.set(when)
    with pytest.raises(V.VerifyRefused, match="정규장"):
        env.preflight()


def test_balance_checks(env):
    env.broker.holdings_exc = KiwoomError("timeout")
    with pytest.raises(V.VerifyRefused, match="잔고 조회 실패"):
        env.preflight()
    env.broker.holdings_exc = None
    env.broker.holding["T"]["sellable"] = 0
    with pytest.raises(V.VerifyRefused, match="매도가능 0주"):
        env.preflight()
    env.broker.holding = {}
    with pytest.raises(V.VerifyRefused, match="잔고에 없습니다"):
        env.preflight()


def test_external_open_or_prior_sell_orders_refused(env):
    env.broker.external = [{"order_number": "000000555", "ticker": "T", "side": "SELL", "state": "OPEN",
                            "quantity": 1, "ordered_at": env.clock(), "order_date": "20261123"}]
    with pytest.raises(V.VerifyRefused, match="미체결"):
        env.preflight()
    env.broker.external = []
    env.broker.add_history("20261123", order_number="000000556", state="FILLED", filled_quantity=1,
                           remaining_quantity=0)
    with pytest.raises(V.VerifyRefused, match="매도"):
        env.preflight()                                # 오늘 같은 종목 매도 이력: 체결·잔고 귀속 불가


def test_preexisting_order_numbers_recorded(env):
    env.broker.add_history("20261123", order_number="000000700", side="BUY", state="FILLED",
                           filled_quantity=1, remaining_quantity=0)
    assert env.preflight()["preexisting_orders"] == [["20261123", "000000700", ["T", "BUY", "account1", "FILLED", [1, 1, 0]]]]


def test_invalid_or_inconsistent_quote_refused(env):
    env.broker.quote_age = 600
    with pytest.raises(V.VerifyRefused, match="stale"):
        env.preflight()
    env.broker.quote_age = 30
    env.broker.quotes = ["50.00", "60.00"]
    with pytest.raises(V.VerifyRefused, match="일치하지"):
        env.preflight()
    from trading.auto_stop.quotes import QuoteUnavailable
    env.broker.quote_exc = QuoteUnavailable("429")
    with pytest.raises(V.VerifyRefused, match="시세를 확정"):
        env.preflight()


def test_sub_dollar_reference_refused(env):
    env.broker.price = Decimal("0.80")
    with pytest.raises(V.VerifyRefused, match=r"\$1"):
        env.preflight()


# ── 저널 식별·이력 (R3) ────────────────────────────────────────────
def test_verify_requires_init_and_init_is_separate(tmp_path, monkeypatch):
    e = Env(tmp_path, monkeypatch, init=False)
    with pytest.raises(V.VerifyRefused, match="식별자"):
        e.preflight()
    ident = e.journal.init(e.clock())
    assert stat.S_IMODE(os.stat(e.journal.evidence_dir).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(e.journal.evidence_dir / "identity.json").st_mode) == 0o600
    with pytest.raises(V.VerifyRefused, match="이미"):
        e.journal.init(e.clock())
    assert e.store.runtime_get(V.IDENTITY_KEY) == ident and e.broker.sells == []


def test_journal_missing_corrupt_or_other_path_fail_closed(tmp_path, monkeypatch, env):
    missing = tmp_path / "none.sqlite"
    with pytest.raises(V.VerifyRefused, match="없습니다"):
        V.VerifyJournal(missing, expected_path=missing, send_marker=env.marker)
    assert not missing.exists()                        # 새로 만들지 않는다
    with pytest.raises(V.VerifyRefused, match="설정된 운영 저널"):
        V.VerifyJournal(env.st.journal_path, expected_path=tmp_path / "other.sqlite", send_marker=env.marker)
    bad = tmp_path / "bad.sqlite"
    bad.write_bytes(b"not a database" * 100)
    with pytest.raises(V.VerifyRefused):
        V.VerifyJournal(bad, expected_path=bad, send_marker=env.marker)
    # 복사·이동된 저널: 식별자 경로가 달라 거부 (증거 디렉터리를 같이 옮겨도)
    moved = tmp_path / "moved" / "j.sqlite"
    moved.parent.mkdir()
    shutil.copy(env.st.journal_path, moved)
    shutil.copytree(env.journal.evidence_dir, moved.with_name("j.sqlite.ust20001_verify"))
    with pytest.raises(V.VerifyRefused, match="복사·이동"):
        V.VerifyJournal(moved, expected_path=moved, send_marker=env.marker)


def test_R3_deleted_journal_cannot_rerun_verified(tmp_path, monkeypatch, env):
    """R3: 검증 완료 후 저널을 지우고 다시 만들면 수정 전에는 두 번째 실매도가 나갔다."""
    a = env.execute()
    env.broker.fill(a["order_number"], 1)
    assert env.reconcile()["verdict"] == "matched"
    os.unlink(env.st.journal_path)
    migrated_journal(env.st.journal_path)              # 새(빈) 운영 저널
    fresh = V.VerifyJournal(env.st.journal_path, expected_path=env.st.journal_path, send_marker=env.marker, require_identity=False)
    with pytest.raises(V.VerifyRefused, match="식별자가 없습니다"):
        V.preflight(broker=env.broker, journal=fresh, settings=env.st, ticker="T", now=env.clock)
    with pytest.raises(V.VerifyRefused, match="이미 선점"):
        fresh.init(env.clock())                        # 전송 선점 파일이 남아 새 식별자도 만들지 않는다
    env.marker.unlink()                                # 선점 파일까지 지워도: 증거 디렉터리가 남아 init 거부
    with pytest.raises(V.VerifyRefused, match="기존 파일"):
        fresh.init(env.clock())
    no_send(env, 1)


def test_evidence_dir_removed_or_mismatched_fail_closed(env):
    a = env.execute()
    env.broker.fill(a["order_number"], 1)
    env.reconcile()
    # 증거 파일은 있는데 저널 시도 기록이 사라짐 (저널 조작·교체)
    db = sqlite3.connect(env.st.journal_path)
    db.execute("DELETE FROM auto_stop_runtime WHERE key LIKE 'verify:attempt:%'")
    db.commit()
    db.close()
    with pytest.raises(V.VerifyRefused, match="운영 저널에 없습니다"):
        env.preflight()
    shutil.rmtree(env.journal.evidence_dir)
    with pytest.raises(V.VerifyRefused, match="증거 디렉터리"):
        env.preflight()
    no_send(env, 1)


def test_malformed_attempt_or_lock_record_fail_closed(env):
    env.store.runtime_set("verify:attempt:1", {"id": 1, "state": "WHATEVER"}, env.clock())
    with pytest.raises(V.VerifyRefused, match="형식"):
        env.preflight()
    db = sqlite3.connect(env.st.journal_path)
    db.execute("DELETE FROM auto_stop_runtime WHERE key='verify:attempt:1'")
    db.execute("INSERT OR REPLACE INTO auto_stop_runtime(key,value,updated_at) VALUES(?, '{bad', 0)",
               (VERIFY_LOCK_KEY,))
    db.commit()
    db.close()
    with pytest.raises(V.VerifyRefused, match="fail closed"):
        env.preflight()


# ── 실행 ───────────────────────────────────────────────────────────
def test_execute_records_sending_and_lock_before_single_send(env):
    seen = []
    original = env.broker.sell

    def sell(ticker, exchange, qty, price):
        seen.append(([a["state"] for a in env.journal.attempts()], env.lock()))   # 전송 시점에 커밋된 기록
        return original(ticker, exchange, qty, price)
    env.broker.sell = sell
    a = env.execute()
    assert seen[0][0] == ["SENDING"] and seen[0][1]["ticker"] == "T" and seen[0][1]["state"] == "SENDING"
    assert env.broker.sells == [{"ticker": "T", "qty": 1, "price": Decimal("49.75"), "number": "1000"}]
    assert a["state"] == "SUBMITTED" and a["order_number"] == "1000" and a["qty"] == 1
    assert a["account_profile"] == "account1" and a["approval"].startswith("SELL:T:1@49.75:account1:J")
    assert env.lock()["state"] == "SUBMITTED"         # 접수 후에도 잠금 유지
    path = env.journal.evidence_path(a["id"])
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert json.loads(path.read_text())["journal_id"] == env.journal.identity["id"]


def test_approval_must_be_issued_and_match_exactly(env):
    plan, approval = env.approve()
    j, n = approval.split(":J")[1].split(":N")
    for bad in [approval.replace("SELL:T:1", "SELL:T:2"), approval.replace("49.75", "49.70"),
                approval.replace("account1", "account2"), approval.replace("SELL:T:", "SELL:X:"), "yes",
                "SELL:T:1@49.75:account1", f"SELL:T:1@49.75:account1:J{j}:N{'0' * 8}",   # 발급되지 않은 번호
                f"SELL:T:1@49.75:account1:J{'0' * 8}:N{n}"]:                              # 다른 저널
        with pytest.raises(V.VerifyRefused):
            env.execute(price="49.75", approval=bad)
    no_send(env)
    assert env.journal.attempts() == []


def test_R8_same_approval_never_reused_after_explicit_reject(env):
    """R8: 명시적 거부 뒤 같은 승인 문자열로 다시 실행하면 수정 전에는 재전송됐다."""
    calls = []

    def sell(*a):
        calls.append(a)
        raise OrderRejected("[8030] 거부")
    env.broker.sell = sell
    plan, approval = env.approve()
    assert env.execute(price="49.75", approval=approval)["state"] == "REJECTED"
    assert env.lock()["state"] == "REJECTED"           # 일회성: 거부도 잠금 유지 (사람 확인)
    with pytest.raises(V.VerifyRefused, match="이미 사용"):
        env.execute(price="49.75", approval=approval)
    with pytest.raises(V.VerifyRefused, match="이미 선점"):
        env.execute()                                  # 새 승인을 받으려 해도 사전 점검에서 거부
    assert len(calls) == 1


def test_approval_expiry_and_session_bound(env, monkeypatch, any_send_window):
    plan, approval = env.approve()
    env.clock.advance(V.APPROVAL_MAX_AGE_SEC + 1)
    with pytest.raises(V.VerifyRefused, match="지났습니다"):
        env.execute(price="49.75", approval=approval)
    monkeypatch.setattr(V, "APPROVAL_MAX_AGE_SEC", 10**6)        # 세션 경계만 따로 확인
    plan, approval = env.approve()
    env.clock.set(ts(2026, 11, 24, 10, 0))             # 다음 정규장 세션
    with pytest.raises(V.VerifyRefused, match="세션"):
        env.execute(price="49.75", approval=approval)
    no_send(env)


def test_order_switches_required(tmp_path, monkeypatch):
    e = Env(tmp_path, monkeypatch, switches=False)
    plan, approval = e.approve()                       # 사전 점검은 스위치와 무관 (읽기 전용)
    with pytest.raises(V.VerifyRefused, match="KIWOOM_WEB_ENABLED"):
        e.execute(price="49.75", approval=approval)
    monkeypatch.setenv("KIWOOM_WEB_ENABLED", "true")
    monkeypatch.setenv("KIWOOM_TRADING_ENABLED", "true")
    with pytest.raises(V.VerifyRefused, match="ACCOUNT1_ORDER_ENABLED"):
        e.execute(price="49.75", approval=approval)
    assert e.broker.sells == [] and e.journal.attempts() == []


def test_read_only_broker_refused(env):
    env.broker.orders = None
    with pytest.raises(V.VerifyRefused, match="조회 전용"):
        env.execute()


def test_price_drift_since_approval_refused(env):
    plan, approval = env.approve()
    env.broker.price = Decimal("52.00")                # 승인 후 시세 상승: 계산 지정가 1% 초과 차이
    with pytest.raises(V.VerifyRefused, match="1%"):
        env.execute(price="49.75", approval=approval)
    env.broker.price = Decimal("49.70")                # 승인 가격이 현재 기준가보다 높음
    with pytest.raises(V.VerifyRefused, match="기준가"):
        env.execute(price="49.75", approval=approval)
    no_send(env)


def test_R7_notional_cap_checked_on_sent_price(env):
    """R7: 계산 지정가는 상한 이하지만 실제 전송(승인) 가격이 상한을 넘으면 수정 전에는 전송됐다."""
    plan, approval = env.approve()                     # 승인 49.75
    env.st = replace(env.st, max_order_notional_usd=Decimal("49.70"))
    env.broker.price = Decimal("49.90")                # 새 계산 지정가 49.65 ≤ 상한, 승인 49.75 > 상한
    with pytest.raises(V.VerifyRefused, match="상한"):
        env.execute(price="49.75", approval=approval)
    no_send(env)


def test_execute_reruns_preflight(env):
    plan, approval = env.approve()
    env.broker.holding["T"]["sellable"] = 0
    with pytest.raises(V.VerifyRefused, match="매도가능"):
        env.execute(price="49.75", approval=approval)
    assert env.journal.attempts() == []


@pytest.mark.parametrize("exc,state", [
    (OrderUnknown("timeout"), "UNKNOWN"),
    (RuntimeError("boom"), "UNKNOWN"),
    (OrderRejected("[8030] 거부"), "REJECTED"),
    (KiwoomError("입력 검증"), "NOT_SENT"),
])
def test_send_failures_never_retried_and_lock_always_held(env, exc, state):
    """일회성: 응답 불명·거부·미전송 모두 잠금 유지, 새 승인으로도 재전송 없음, 재시작 뒤 reconcile 도 주문 없음."""
    calls = []

    def sell(*a):
        calls.append(a)
        raise exc
    env.broker.sell = sell
    a = env.execute()
    assert a["state"] == state and len(calls) == 1
    assert env.lock()["state"] == state and env.marker.exists()
    for _ in range(2):
        with pytest.raises(V.VerifyRefused, match="이미 선점"):
            env.execute()
    restarted = Env.__new__(Env)
    restarted.__dict__.update(env.__dict__)
    restarted.journal = V.VerifyJournal(env.st.journal_path, expected_path=env.st.journal_path, send_marker=env.marker)
    out = restarted.reconcile()
    assert out["attempt"]["state"] == state and restarted.lock()["state"] == state
    with pytest.raises(V.VerifyRefused, match="이미 선점"):
        restarted.execute()
    assert len(calls) == 1


def test_missing_order_number_is_unknown_and_locked(env):
    env.broker.sell = lambda *a: {"order_number": ""}
    assert env.execute()["state"] == "UNKNOWN" and env.lock()["state"] == "UNKNOWN"


def test_lock_survives_process_restart(env):
    env.broker.sell = lambda *a: (_ for _ in ()).throw(OrderUnknown("timeout"))
    env.execute()
    again = V.VerifyJournal(env.st.journal_path, expected_path=env.st.journal_path, send_marker=env.marker)   # 새 프로세스와 같음
    assert again.lock()["state"] == "UNKNOWN"
    env.clock.advance(7 * 86400)                       # 시간 경과로 풀리지 않는다
    assert again.lock()["state"] == "UNKNOWN"


def test_submitted_attempt_blocks_duplicate_execution(env):
    env.execute()
    with pytest.raises(V.VerifyRefused, match="이미 선점"):
        env.execute()
    with pytest.raises(V.VerifyRefused, match="이미 선점"):
        env.preflight()
    assert len(env.broker.sells) == 1


# ── 전송 직전 재확인 (R4·R5) ───────────────────────────────────────
def test_R4_kill_switch_blocks_and_distinguishes_sent(env):
    """R4: 영속 긴급 중지가 켜져 있어도 수정 전에는 전송됐다."""
    env.store.set_kill_switch(env.clock(), True, actor="test", reason="stop")
    with pytest.raises(V.VerifyRefused, match="긴급 중지"):
        env.execute()
    no_send(env)
    assert env.journal.attempts() == [] and not env.marker.exists()
    env.store.set_kill_switch(env.clock(), False, actor="test", reason="resume")
    first = env.execute()                              # 중지 해제 후 전송된 시도
    env.broker.fill(first["order_number"], 0, state="CANCELLED")
    env.reconcile()
    env.store.set_kill_switch(env.clock(), True, actor="test", reason="stop")
    st = V.status(env.journal)
    assert st["kill_switch"]["on"] and st["send_claimed"]
    assert [a["broker_sent"] for a in st["attempts"]] == ["전송됨 또는 불명(사람 확인)"]


def test_R4_kill_switch_set_during_preflight_window(env):
    plan, approval = env.approve()
    real = env.broker.holdings

    def holdings():                                    # 사전 점검 도중(선점 전) 긴급 중지
        env.store.set_kill_switch(env.clock(), True, actor="test", reason="stop")
        return real()
    env.broker.holdings = holdings
    with pytest.raises(V.VerifyRefused, match="긴급 중지"):
        env.execute(price="49.75", approval=approval)
    no_send(env)
    assert env.journal.attempts() == [] and env.lock() is None


def test_R4_kill_after_submit_reconcile_still_reads(env):
    a = env.execute()
    env.store.set_kill_switch(env.clock(), True, actor="test", reason="stop")
    env.broker.fill(a["order_number"], 1)
    assert env.reconcile()["verdict"] == "matched"    # 대조(읽기)는 계속, 추가 전송 없음
    no_send(env, 1)


def test_R4b_permission_revoked_before_claim(env, monkeypatch):
    """R4b: 사전 점검 이후 권한이 꺼져도 수정 전에는 전송됐다."""
    plan, approval = env.approve()
    real = env.broker.quote

    def quote(*a):
        monkeypatch.setenv("ACCOUNT1_ORDER_ENABLED", "false")
        return real(*a)
    env.broker.quote = quote
    with pytest.raises(V.VerifyRefused, match="ACCOUNT1_ORDER_ENABLED"):
        env.execute(price="49.75", approval=approval)
    no_send(env)
    assert env.journal.attempts() == []


def test_R5_cutoff_passed_before_claim(env, any_send_window):
    """R5: 사전 점검 이후 마감 cutoff 이 지나도 수정 전에는 전송됐다."""
    env.clock.set(ts(2026, 11, 23, 15, 54, 50))
    plan, approval = env.approve()
    real = env.broker.quote

    def quote(*a):
        env.clock.set(ts(2026, 11, 23, 15, 59))
        return real(*a)
    env.broker.quote = quote
    with pytest.raises(V.VerifyRefused, match="cutoff"):
        env.execute(price="49.75", approval=approval)
    no_send(env)


@pytest.mark.parametrize("snapshot_limit,match", [(V.SNAPSHOT_MAX_AGE_SEC, "사전 점검"), (10**6, "시세")])
def test_R5b_stale_snapshot_or_quote_at_claim(env, monkeypatch, snapshot_limit, match):
    """R5b: 사전 점검 시세가 낡아도 수정 전에는 전송됐다. 선점 시각(잠금 획득 후) 기준으로 다시 확인한다."""
    monkeypatch.setattr(V, "SNAPSHOT_MAX_AGE_SEC", snapshot_limit)
    plan, approval = env.approve()
    real = V._claim

    def late(*a, **k):
        env.clock.advance(200)                         # 사전 점검 → 선점 사이 지연 (시세 한도 120초 초과)
        return real(*a, **k)
    monkeypatch.setattr(V, "_claim", late)
    with pytest.raises(V.VerifyRefused, match=match):
        env.execute(price="49.75", approval=approval)
    no_send(env)


# ── 동시 선점 (R1·R2) — 같은 운영 저널의 계좌·종목 잠금 ───────────
@pytest.fixture
def live(tmp_path, monkeypatch):
    """자동손절 LIVE 엔진과 검증 스크립트가 같은 운영 저널·같은 (가짜) 계좌를 쓴다."""
    clock = Clock()
    broker = VerifyBroker(clock, price="50.00", qty=13)
    h = Harness(tmp_path, monkeypatch, broker=broker)
    h.clock = clock
    h.engine = h.new_engine("w1")
    e = Env(tmp_path, monkeypatch, clock=clock, broker=broker, st=h.st)
    return SimpleNamespace(h=h, e=e, broker=broker)


def test_R1_engine_triggers_between_preflight_and_claim(live, any_send_window):
    """R1 (수정 전 재현 조건 그대로): 검증 사전 점검 뒤 같은 종목이 자동손절 등록·트리거·전송되면 수정 전에는
    일반 10주 매도와 검증 1주 매도가 모두 나갔다."""
    plan, approval = live.e.approve()
    real = live.broker.quote

    fired = []

    def quote(*a):
        if not fired:                                  # 실행 중 사전 점검의 첫 시세 조회 시점 (1회)
            fired.append(1)
            live.h.add(qty=10, broker_qty=13)
            live.broker.price = Decimal("44.00")
            live.h.tick()
            live.broker.price = Decimal("50.00")
        return real(*a)
    live.broker.quote = quote
    with pytest.raises(V.VerifyRefused):
        live.e.execute(price="49.75", approval=approval)
    assert [s["qty"] for s in live.broker.sells] == [10]   # 일반 손절만, 검증 매도 0회


def test_R1_verify_first_blocks_engine_sell_with_alert(live, any_send_window):
    a = live.e.execute()
    assert a["state"] == "SUBMITTED" and live.e.lock()["ticker"] == "T"
    pid = live.h.add(qty=10, broker_qty=12)
    live.broker.price = Decimal("44.00")
    live.h.tick(2)
    assert [s["qty"] for s in live.broker.sells] == [1]    # 엔진 매도 0회
    assert live.h.event(pid)["state"] == "OPEN"
    assert any("verify_lock" in k for k in live.h.alert_keys())
    assert all(o["requested_qty"] != 10 for o in live.h.orders())


@pytest.mark.parametrize("outcome", ["REJECTED", "NOT_SENT", "UNKNOWN", "CANCELLED", "LOOKUP_FAIL"])
def test_failed_verify_keeps_engine_and_scanner_blocked(live, any_send_window, outcome):
    """일회성: 검증 실패(거부·미전송·응답 불명·취소·조회 실패)는 잠금을 풀지 않는다 → 같은 종목 엔진 매도 0회, 재전송 0회."""
    orig = live.broker.sell
    exc = {"REJECTED": OrderRejected("거부"), "NOT_SENT": KiwoomError("입력 검증"), "UNKNOWN": OrderUnknown("timeout")}
    if outcome in exc:
        def once(*a):
            live.broker.sell = orig
            raise exc[outcome]
        live.broker.sell = once
    a = live.e.execute()
    if outcome == "CANCELLED":
        live.broker.rows[a["order_number"]].update(state="CANCELLED", remaining_quantity=0)
        assert live.e.reconcile()["attempt"]["state"] == "REVIEW"
    if outcome == "LOOKUP_FAIL":
        saved = live.broker.order_history
        live.broker.order_history = lambda d: (_ for _ in ()).throw(KiwoomError("HTTP 오류: 503"))
        assert live.e.reconcile()["attempt"]["state"] == "REVIEW"
        live.broker.order_history = saved
    assert live.e.lock()["ticker"] == "T"
    before = len(live.broker.sells)
    pid = live.h.add(qty=10, broker_qty=12)
    live.broker.price = Decimal("44.00")
    live.h.tick(2)
    assert len(live.broker.sells) == before and live.h.event(pid)["state"] == "OPEN"     # 엔진 매도 0회
    with pytest.raises(V.VerifyRefused, match="이미 선점"):
        live.e.execute()
    assert len(live.broker.sells) == before


def test_engine_gate_blocks_when_lock_lands_after_precheck(live):
    """엔진 사전 검사 이후·선점 직전에 검증 잠금이 커밋되면 최종 선점 게이트가 막는다 (같은 트랜잭션 판단)."""
    pid = live.h.add(qty=10, broker_qty=13)
    real = live.h.engine._snapshot

    def snapshot(*a, **k):                             # 사전 검사(_scanner_block) 이후 시점
        live.e.store.runtime_set(VERIFY_LOCK_KEY, {"attempt": 9, "ticker": "T", "state": "SENDING"}, live.h.clock())
        return real(*a, **k)
    live.h.engine._snapshot = snapshot
    live.broker.price = Decimal("44.00")
    live.h.tick()
    assert live.broker.sells == [] and live.h.orders() == []
    assert live.h.event(pid)["state"] == "OPEN"


def test_lock_for_other_ticker_does_not_block_engine(live):
    live.e.store.runtime_set(VERIFY_LOCK_KEY, {"attempt": 1, "ticker": "OTHER", "state": "SUBMITTED"},
                             live.h.clock())
    live.h.add(qty=10, broker_qty=13)
    live.broker.price = Decimal("44.00")
    live.h.tick()
    assert [s["qty"] for s in live.broker.sells] == [10]


def test_unreadable_lock_blocks_engine(live):
    db = sqlite3.connect(live.h.st.journal_path)
    db.execute("INSERT OR REPLACE INTO auto_stop_runtime(key,value,updated_at) VALUES(?, '[1,2]', 0)",
               (VERIFY_LOCK_KEY,))
    db.commit()
    db.close()
    live.h.add(qty=10, broker_qty=13)
    live.broker.price = Decimal("44.00")
    live.h.tick()
    assert live.broker.sells == []
    assert any("verify_lock" in k for k in live.h.alert_keys())


def _scanner(path):
    from tests.test_scanner_auto_stop_exclusion import scanner_for
    return scanner_for(path)


def test_R2_scanner_buy_between_preflight_and_claim(env):
    """R2 (수정 전 재현 조건): 검증 사전 점검 뒤 같은 종목 Scanner 매수가 전송되면 수정 전에는 둘 다 나갔다."""
    from tests.test_scanner_auto_stop_exclusion import us
    svc, brokers = _scanner(env.st.journal_path)
    oid = svc.prepare(us("T"), 1, 101.5)["id"]
    plan, approval = env.approve()
    real = env.broker.quote

    fired = []

    def quote(*a):
        if not fired:
            fired.append(1)
            svc.execute(oid, "T")
        return real(*a)
    env.broker.quote = quote
    with pytest.raises(V.VerifyRefused, match="Scanner"):
        env.execute(price="49.75", approval=approval)
    assert len(brokers["US"].buys) == 1
    no_send(env)


def test_R2_verify_first_blocks_scanner_buy(env):
    from tests.test_scanner_auto_stop_exclusion import us
    from trading.scanner_buy_orders import ScannerBuyBlocked
    svc, brokers = _scanner(env.st.journal_path)
    oid = svc.prepare(us("T"), 1, 101.5)["id"]
    env.execute()
    with pytest.raises(ScannerBuyBlocked, match="검증"):
        svc.execute(oid, "T")
    assert brokers["US"].buys == []
    with pytest.raises(ScannerBuyBlocked):
        svc.prepare(us("T"), 1, 101.5)


def test_scanner_unreadable_lock_fails_closed(env):
    from tests.test_scanner_auto_stop_exclusion import us
    from trading.scanner_buy_orders import ScannerBuyBlocked
    svc, brokers = _scanner(env.st.journal_path)
    oid = svc.prepare(us("T"), 1, 101.5)["id"]
    env.store.runtime_set(VERIFY_LOCK_KEY, {"no_ticker": True}, env.clock())
    with pytest.raises(ScannerBuyBlocked, match="fail closed"):
        svc.execute(oid, "T")
    assert brokers["US"].buys == []


# 별도 프로세스 동시 실행: 같은 저널 파일의 BEGIN IMMEDIATE 로만 직렬화된다 (프로세스 간 메모리 공유 없음).
def _proc_verify(e, approval, barrier):
    barrier.wait()
    try:
        V.execute(broker=e.broker, journal=e.journal, settings=e.st, ticker="T", price="49.75",
                  approval=approval, now=e.clock)
    except V.VerifyRefused:
        pass


def _proc_scanner(svc, oid, barrier, delay):
    import time
    from trading.scanner_buy_orders import ScannerBuyBlocked
    barrier.wait()
    time.sleep(delay)
    try:
        svc.execute(oid, "T")
    except ScannerBuyBlocked:
        pass


def _proc_engine(h, barrier, delay):
    import time
    barrier.wait()
    time.sleep(delay)
    h.add(qty=10, broker_qty=13)
    h.engine.tick()


def _sent(path):
    db = sqlite3.connect(path)
    verify = sum(1 for (v,) in db.execute("SELECT value FROM auto_stop_runtime WHERE key LIKE 'verify:attempt:%'")
                 if json.loads(v)["state"] == "SUBMITTED")
    auto = db.execute("SELECT COUNT(*) FROM auto_stop_orders WHERE mode='LIVE' AND state='SUBMITTED'").fetchone()[0]
    try:
        buys = db.execute("SELECT COUNT(*) FROM scanner_buy_orders WHERE state='SUBMITTED'").fetchone()[0]
    except sqlite3.OperationalError:
        buys = 0
    db.close()
    return verify, auto, buys


def test_processes_scanner_vs_verify_never_both(tmp_path, monkeypatch):
    from tests.test_scanner_auto_stop_exclusion import us
    ctx = multiprocessing.get_context("fork")
    outcomes = {}
    for i in range(16):
        (tmp_path / f"s{i}").mkdir()
        e = Env(tmp_path / f"s{i}", monkeypatch)
        svc, _ = _scanner(e.st.journal_path)
        oid = svc.prepare(us("T"), 1, 101.5)["id"]
        plan, approval = e.approve()
        barrier = ctx.Barrier(2)
        ps = [ctx.Process(target=_proc_verify, args=(e, approval, barrier)),
              ctx.Process(target=_proc_scanner, args=(svc, oid, barrier, (i % 8) * 0.004))]
        for p in ps:
            p.start()
        for p in ps:
            p.join(60)
            assert p.exitcode == 0
        verify, _, buys = _sent(e.st.journal_path)
        outcomes[(verify, buys)] = outcomes.get((verify, buys), 0) + 1
        assert (verify, buys) in ((1, 0), (0, 1)), f"반복 {i}: 검증 {verify}·매수 {buys} (둘 다 전송 금지)"
    print("process race outcomes (verify, buys):", outcomes)


def test_processes_engine_vs_verify_never_both(tmp_path, monkeypatch, any_send_window):
    ctx = multiprocessing.get_context("fork")
    outcomes = {}
    for i in range(16):
        base = tmp_path / f"e{i}"
        base.mkdir()
        clock = Clock()
        broker = VerifyBroker(clock, price="44.00", qty=13)        # 손절가 45 아래: 등록 즉시 트리거
        h = Harness(base, monkeypatch, broker=broker)
        h.clock = clock
        h.engine = h.new_engine(f"w{i}")
        vbroker = VerifyBroker(clock, price="50.00", qty=13)
        e = Env(base, monkeypatch, clock=clock, broker=vbroker, st=h.st)
        plan, approval = e.approve()
        barrier = ctx.Barrier(2)
        ps = [ctx.Process(target=_proc_verify, args=(e, approval, barrier)),
              ctx.Process(target=_proc_engine, args=(h, barrier, (i % 8) * 0.004))]
        for p in ps:
            p.start()
        for p in ps:
            p.join(60)
            assert p.exitcode == 0
        verify, auto, _ = _sent(h.st.journal_path)
        outcomes[(verify, auto)] = outcomes.get((verify, auto), 0) + 1
        assert (verify, auto) in ((1, 0), (0, 1)), f"반복 {i}: 검증 {verify}·손절 {auto} (둘 다 전송 금지)"
    print("process race outcomes (verify, auto_stop):", outcomes)


# ── 대조 (R6·R9) ───────────────────────────────────────────────────
def test_reconcile_open_order_keeps_state_lock_and_never_cancels(env):
    a = env.execute()
    r = env.reconcile()
    assert r["verdict"] == "open" and env.journal.attempt(a["id"])["state"] == "SUBMITTED"
    assert env.lock()["state"] == "SUBMITTED" and env.broker.cancels == []


def test_reconcile_fill_and_balance_verifies_and_blocks_rerun(env):
    a = env.execute()
    env.broker.fill(a["order_number"], 1)
    r = env.reconcile()
    assert r["verdict"] == "matched"
    assert r["balance"] == {"before": 3, "after": 2, "expected_after": 2}
    final = env.journal.attempt(a["id"])
    assert final["state"] == "MATCHED" and final["details"]["matched"][0]["row"]["state"] == "FILLED"
    assert env.lock()["state"] == "MATCHED" and env.marker.exists()  # 증거 일치여도 잠금 유지, 재전송 금지 기록 유지
    with pytest.raises(V.VerifyRefused, match="이미 선점"):
        env.execute()
    assert "검증 플래그" in r["operator"] and "잠금을 풀지 않으며" in r["operator"]


def test_reconcile_fill_with_balance_not_reflected_waits_then_verifies(env):
    a = env.execute()
    env.broker.fill(a["order_number"], 1)
    env.broker.holding["T"]["qty"] = 3                 # 잔고 반영 지연: 사전 보유 그대로
    r = env.reconcile()
    assert r["verdict"] == "balance_pending" and env.journal.attempt(a["id"])["state"] == "SUBMITTED"
    assert env.lock()["state"] == "SUBMITTED"          # 잠금 유지
    with pytest.raises(V.VerifyRefused, match="이미 선점"):
        env.execute()
    env.broker.holding["T"]["qty"] = 2
    assert env.reconcile()["verdict"] == "matched"
    no_send(env, 1)


@pytest.mark.parametrize("qty", [1, 0, 4])
def test_reconcile_fill_with_other_balance_change_is_review(env, qty):
    a = env.execute()
    env.broker.fill(a["order_number"], 1)
    env.broker.holding["T"]["qty"] = qty               # 사전 3주 → 1주 감소(2)도, 그대로(3)도 아님
    r = env.reconcile()
    assert r["verdict"] == "review" and env.journal.attempt(a["id"])["state"] == "REVIEW"
    assert env.lock()["state"] == "REVIEW"


def test_reconcile_cancelled_unfilled_is_review_and_never_resent(env):
    """일회성: 체결 0주 취소도 자동 잠금 해제·새 승인 재전송 없음 (사람 확인)."""
    a = env.execute()
    env.broker.rows[a["order_number"]].update(state="CANCELLED", remaining_quantity=0)
    assert env.reconcile()["verdict"] == "review"
    assert env.journal.attempt(a["id"])["state"] == "REVIEW" and env.lock()["state"] == "REVIEW"
    with pytest.raises(V.VerifyRefused, match="이미 선점"):
        env.execute()
    no_send(env, 1)


def test_R9_cancelled_with_remaining_quantity_is_review(env):
    """R9: 취소 상태인데 잔량 1이 남은 모순 행을 수정 전에는 CANCELLED 로 종결해 새 시도를 허용했다."""
    a = env.execute()
    env.broker.rows[a["order_number"]].update(state="CANCELLED", filled_quantity=0, remaining_quantity=1)
    assert env.reconcile()["verdict"] == "review"
    assert env.journal.attempt(a["id"])["state"] == "REVIEW" and env.lock()["state"] == "REVIEW"
    with pytest.raises(V.VerifyRefused):
        env.execute()
    no_send(env, 1)


@pytest.mark.parametrize("row", [
    {"state": "FILLED", "filled_quantity": 1, "remaining_quantity": 1},
    {"state": "FILLED", "filled_quantity": 0, "remaining_quantity": 0},
    {"state": "OPEN", "filled_quantity": 1, "remaining_quantity": 0},
    {"state": "REJECTED", "filled_quantity": 1, "remaining_quantity": 0},
    {"state": "MODIFIED", "filled_quantity": 0, "remaining_quantity": 1},
    {"state": "UNKNOWN", "filled_quantity": 0, "remaining_quantity": 1},
])
def test_contradicting_final_state_is_review(env, row):
    a = env.execute()
    env.broker.rows[a["order_number"]].update(row)
    assert env.reconcile()["verdict"] == "review"
    assert env.journal.attempt(a["id"])["state"] == "REVIEW" and env.lock() is not None


@pytest.mark.parametrize("field,value", [("price", "49.70"), ("quantity", 2), ("side", "BUY"),
                                         ("ticker", "X"), ("account", "account2"), ("ordered_at", 0.0)])
def test_identity_mismatch_is_review_not_verified(env, field, value):
    a = env.execute()
    env.broker.fill(a["order_number"], 1)
    env.broker.rows[a["order_number"]][field] = value
    assert env.reconcile()["verdict"] == "review"
    assert env.journal.attempt(a["id"])["state"] == "REVIEW"


def test_R6_previous_day_same_number_fill_never_verified(env):
    """R6: 전날 같은 번호·같은 시각대 체결 행 + 다른 이유의 잔고 감소로 수정 전에는 VERIFIED 가 됐다."""
    a = env.execute()
    env.broker.history["20261123"].clear()             # 오늘 행이 아직 안 보임
    prev = env.broker.add_history("20261120", order_number=a["order_number"].zfill(9), state="FILLED",
                                  filled_quantity=1, remaining_quantity=0,
                                  ordered_at=kst_ordered_at(a["sent_at"] - 86400 * 3, "20261120"))
    env.broker.holding["T"]["qty"] = 2                 # 다른 이유로 잔고 1주 감소
    r = env.reconcile()
    assert r["verdict"] == "unmatched" and env.journal.attempt(a["id"])["state"] == "SUBMITTED"
    assert env.broker.history_calls[-1:] == ["20261123"]               # 전송 거래일만, 3일 전은 조회 안 함
    assert prev["order_date"] not in env.broker.history_calls


def test_R6_open_current_plus_past_fill_plus_balance_drop_not_verified(env):
    a = env.execute()                                  # 현재 주문 OPEN
    env.broker.add_history("20261122", order_number=a["order_number"].zfill(9), state="FILLED",
                           filled_quantity=1, remaining_quantity=0)
    env.broker.holding["T"]["qty"] = 2
    assert env.reconcile()["verdict"] == "open"
    assert env.journal.attempt(a["id"])["state"] == "SUBMITTED"


def test_preexisting_number_collision_is_review(env):
    env.broker.add_history("20261123", order_number="000001000", side="BUY", state="FILLED",
                           filled_quantity=1, remaining_quantity=0, ordered_at=env.clock() - 60)
    a = env.execute()                                  # 가짜 브로커가 같은 번호 1000 을 다시 쓴다
    env.broker.fill(a["order_number"], 1)
    assert env.reconcile()["verdict"] == "review"      # 같은 번호 행 둘 → 고유 대조 불가


def test_other_orders_after_preflight_make_balance_unattributable(env):
    a = env.execute()
    env.broker.fill(a["order_number"], 1)
    env.broker.add_history("20261123", order_number="000002000", side="BUY", state="FILLED", filled_quantity=1,
                           remaining_quantity=0)
    r = env.reconcile()
    assert r["verdict"] == "review" and "같은 종목 주문" in r["note"]
    assert env.journal.attempt(a["id"])["state"] == "REVIEW" and env.lock()["state"] == "REVIEW"


def test_pending_fill_then_contradicting_row_is_review_and_lock_never_released(env):
    a = env.execute()
    env.broker.fill(a["order_number"], 1)
    env.broker.holding["T"]["qty"] = 3                 # 잔고 미반영 → 대기 (잠금 유지)
    assert env.reconcile()["verdict"] == "balance_pending"
    assert env.lock()["state"] == "SUBMITTED"
    env.broker.rows[a["order_number"]].update(state="CANCELLED", filled_quantity=0, remaining_quantity=0)
    assert env.reconcile()["verdict"] == "review"
    assert env.lock()["state"] == "REVIEW"


def test_reconcile_unknown_lists_new_candidates_only(env):
    env.broker.add_history("20261123", order_number="000000600", side="BUY", state="FILLED", filled_quantity=1,
                           remaining_quantity=0)
    env.broker.sell = lambda *a: (_ for _ in ()).throw(OrderUnknown("timeout"))
    a = env.execute()
    env.broker.add_history("20261123", order_number="000000777", state="FILLED", filled_quantity=1,
                           remaining_quantity=0)
    r = env.reconcile()
    assert r["verdict"] == "manual_review" and [c["order_number"] for c in r["candidates"]] == ["000000777"]
    assert env.journal.attempt(a["id"])["state"] == "UNKNOWN" and env.lock()["state"] == "UNKNOWN"


def test_reconcile_unmatched_keeps_state(env):
    a = env.execute()
    env.broker.history.clear()
    assert env.reconcile()["verdict"] == "unmatched"
    assert env.journal.attempt(a["id"])["state"] == "SUBMITTED" and env.lock() is not None


# ── 자동 손절과 같은 전송·조회 경로 ──────────────────────────────
def test_send_goes_through_live_broker_ust20001_limit_sell(env):
    posted = []
    orders = KiwoomOrderClient.__new__(KiwoomOrderClient)
    orders._post = lambda token, api_id, payload, **k: posted.append((api_id, payload, k)) or {"ord_no": "123"}
    cfg = SimpleNamespace(mode="real", base_url=REAL_BASE_URL, timeout_seconds=15)
    live = LiveStopSellBroker(cfg, client=SimpleNamespace(session=None), token="t", evidence=object(),
                              orders=orders, allow_orders=True)
    env.broker.sell = live.sell
    a = env.execute()
    assert a["state"] == "SUBMITTED" and a["order_number"] == "123"
    api_id, payload, k = posted[0]
    assert api_id == "ust20001" and len(posted) == 1
    assert payload == {"stex_tp": "ND", "stk_cd": "T", "ord_qty": "1", "ord_uv": "49.75", "trde_tp": "00"}


def test_live_broker_order_history_is_read_only_ust21150_day():
    seen = []
    ev = SimpleNamespace(history=lambda day: seen.append(day) or [{"order_number": "1"}])
    cfg = SimpleNamespace(mode="real", base_url=REAL_BASE_URL, timeout_seconds=15)
    live = LiveStopSellBroker(cfg, client=SimpleNamespace(session=None), token="t", evidence=ev)
    assert live.order_history("20261123") == [{"order_number": "1"}] and seen == ["20261123"]
    assert live.orders is None


# ── CLI: 거부 가능한 조건은 토큰 발급·브로커 생성 전에 끝낸다 ───────────
@pytest.fixture
def cli(monkeypatch, env):
    from scripts import auto_stop_ust20001_verify as cli_mod
    built = []
    monkeypatch.setattr(cli_mod, "_broker", lambda allow_orders: built.append(allow_orders) or env.broker)
    monkeypatch.setattr(cli_mod.S.Settings, "from_env", classmethod(lambda cls: env.st))
    monkeypatch.setattr(cli_mod, "SEND_MARKER", env.marker)        # 실제 홈 디렉터리에 쓰지 않는다
    return cli_mod, built


def test_cli_refuses_before_building_broker(cli, env, capsys):
    mod, built = cli
    plan, approval = env.approve()
    assert mod.main(["preflight", "--ticker", "CINF"]) == 2
    assert mod.main(["execute", "--ticker", "T", "--price", "49.75", "--confirm", "SELL:T:1@49.75:account1"]) == 2
    assert mod.main(["execute", "--ticker", "T", "--price", "49.75",
                     "--confirm", approval[:-8] + "00000000"]) == 2              # 발급되지 않은 번호
    env.store.set_kill_switch(env.clock(), True, actor="test", reason="stop")
    assert mod.main(["execute", "--ticker", "T", "--price", "49.75", "--confirm", approval]) == 2
    assert mod.main(["preflight", "--ticker", "T"]) == 2
    assert built == [] and env.broker.sells == []
    assert "거부" in capsys.readouterr().err


def test_cli_has_no_journal_path_option(cli):
    mod, _ = cli
    with pytest.raises(SystemExit):
        mod.main(["--journal", "/tmp/x.sqlite", "status"])


def test_cli_init_status_and_completed_verification_block(tmp_path, monkeypatch):
    from scripts import auto_stop_ust20001_verify as mod
    e = Env(tmp_path, monkeypatch, init=False)
    built = []
    monkeypatch.setattr(mod, "_broker", lambda allow_orders: built.append(allow_orders) or e.broker)
    monkeypatch.setattr(mod.S.Settings, "from_env", classmethod(lambda cls: e.st))
    monkeypatch.setattr(mod, "SEND_MARKER", e.marker)              # 실제 홈 디렉터리에 쓰지 않는다
    assert mod.main(["status"]) == 0
    assert mod.main(["preflight", "--ticker", "T"]) == 2           # init 전
    assert mod.main(["init"]) == 0 and mod.main(["init"]) == 2
    e.journal = V.VerifyJournal(e.st.journal_path, expected_path=e.st.journal_path, send_marker=e.marker)
    a = e.execute()
    e.broker.fill(a["order_number"], 1)
    e.reconcile()
    plan_approval = "SELL:T:1@49.75:account1:J" + e.journal.identity["id"][:8] + ":N12345678"
    assert mod.main(["execute", "--ticker", "T", "--price", "49.75", "--confirm", plan_approval]) == 2
    assert built == []


# ── 2026-12-07 Codex 재리뷰(6d7b83e) 독립 반례: 재현 조건 그대로, 수정 후 안전한 결과를 확인 ──────────────
def _contradictory_row(side_label, status_label, day):
    """실제 ExecutionEvidence.normalize 결과: 무효주문·취소완료 이름인데 잔여 1이 남은 행."""
    from trading.kiwoom_execution_evidence import ExecutionEvidence
    return ExecutionEvidence.normalize(dict(ord_no="777", stk_cd="T", slby_tp_nm=side_label, crnc_code="USD",
                                            ord_qty="1", cntr_qty="0", ord_remnq="1", cncl_qty="0", mdfy_qty="0",
                                            ord_uv="49.75", ord_time="00:00:00", ord_stat_nm=status_label), day)


@pytest.mark.parametrize("side_label", ["매수", "매도"])
@pytest.mark.parametrize("status_label", ["무효주문", "취소완료"])
def test_codex_r2_contradictory_terminal_row_refuses_verify_sell(env, side_label, status_label):
    """수정 전: 무효주문(잔여 1) 매수 행이 있어도 검증 매도가 전송됐다. 방향과 무관하게 상태·수량 모순이면 거부."""
    row = _contradictory_row(side_label, status_label, "20261123")
    assert row["state"] in ("REJECTED", "CANCELLED") and row["remaining_quantity"] == 1
    env.broker.history["20261123"] = [dict(row, account="account1")]
    with pytest.raises(V.VerifyRefused, match="상태 수량 모순"):
        env.execute()
    no_send(env)
    assert env.lock() is None


def test_codex_r2_oldest_observation_age_blocks_send(env):
    """수정 전: 잔고 조회 후 주문내역 조회가 45초 걸려도 완료 시각(checked_at)으로 신선하다고 판단해 전송됐다."""
    plan, approval = env.approve()
    orig = env.broker.day_orders

    def slow_orders(ticker):
        env.clock.advance(45)
        env.broker.holding[ticker]["sellable"] = 0          # 오래된 잔고 관측 이후 실제 매도가능 수량 변화
        return orig(ticker)
    env.broker.day_orders = slow_orders
    with pytest.raises(V.VerifyRefused, match="가장 오래된 관측"):
        env.execute(price=plan["limit_price"], approval=approval)
    no_send(env)
    assert env.lock() is None


def test_codex_r2_observed_times_recorded_per_source(env):
    plan = env.preflight()
    obs = plan["observed_at"]
    assert {"holdings", "day_orders", "order_history:20261123"} <= set(obs)
    assert plan["oldest_observed_at"] == min(obs.values()) == obs["holdings"]


def test_codex_r2_final_time_read_after_journal_and_file_checks(env, any_send_window):
    """수정 전: 최종 시각을 저널·증거 파일 확인 전에 읽어 그 사이 cutoff 이 지나도 전송됐다."""
    env.clock.set(ts(2026, 11, 23, 15, 54, 58))
    plan, approval = env.approve()
    orig, calls = env.journal.gate_db, []

    def delayed_gate(db, ticker):
        calls.append(1)
        result = orig(db, ticker)
        if len(calls) == 2:                                   # 최종 BEGIN IMMEDIATE 안의 파일 확인이 오래 걸림
            env.clock.advance(4)
        return result
    env.journal.gate_db = delayed_gate
    with pytest.raises(V.VerifyRefused, match="cutoff"):
        env.execute(price=plan["limit_price"], approval=approval)
    assert env.clock() > ts(2026, 11, 23, 15, 55)
    no_send(env)
    assert env.lock() is None


def test_codex_r2_kill_switch_rechecked_at_final_time(env):
    plan, approval = env.approve()
    orig, calls = env.journal.gate_db, []

    def gate_then_kill(db, ticker):
        calls.append(1)
        result = orig(db, ticker)
        if len(calls) == 2:
            db.execute("INSERT OR REPLACE INTO auto_stop_runtime(key,value,updated_at) VALUES(?,?,?)",
                       ("kill_switch", json.dumps({"on": True, "reason": "test"}), env.clock()))
        return result
    env.journal.gate_db = gate_then_kill
    with pytest.raises(V.VerifyRefused, match="긴급 중지"):
        env.execute(price=plan["limit_price"], approval=approval)
    no_send(env)


def test_codex_r2_concurrent_reconcile_reports_actual_journal_state(env):
    """수정 전: 다른 대조가 먼저 REVIEW 로 바꿨는데도 verdict 'verified' 를 반환했다."""
    a = env.execute()
    n = a["order_number"]
    env.broker.fill(n, 1)
    orig = env.broker.holdings

    def holdings():
        env.broker.rows[n]["state"] = "UNKNOWN"
        assert env.reconcile()["attempt"]["state"] == "REVIEW"
        return orig()
    env.broker.holdings = holdings
    out = env.reconcile()
    # 다른 대조가 먼저 REVIEW 로 바꿨다. 이 호출은 잔고 확인 뒤 재조회에서 원주문 상태 변화를 보고 REVIEW 를 의도했고,
    # 그 전이도 저널 상태가 바뀌어 기록되지 않았다.
    assert out["verdict"] == "concurrent_change" and out["intended"] in ("matched", "review")
    assert out["attempt"]["state"] == "REVIEW" and env.lock()["state"] == "REVIEW"
    last = env.journal.attempt(a["id"])["details"]["reconcile"][-1]
    assert last["verdict"] == "concurrent_change"            # 증거도 확정 상태와 일치


def test_codex_r2_same_number_on_other_trading_day_is_review(env):
    """수정 전: 다른 거래일의 같은 번호 행을 무시하고 VERIFIED 로 잠금을 풀었다."""
    a = env.execute()
    n = a["order_number"]
    env.broker.fill(n, 1)
    env.clock.advance(86400)
    env.broker.external = [dict(env.broker.rows[n], order_date="20261124", side="BUY", state="FILLED")]
    out = env.reconcile()
    assert out["verdict"] == "review" and out["attempt"]["state"] == "REVIEW"
    assert env.lock()["state"] == "REVIEW"


def test_codex_r2_kst_indexed_prior_fill_with_open_current_is_review(env, any_send_window):
    """주문내역이 KST 날짜로 색인될 때: 조회한 미국 거래일의 FILLED 행은 전날 체결, 현재 주문은 OPEN.
    수정 전에는 잔고 감소와 합쳐 VERIFIED 가 됐다."""
    env.clock.set(ts(2026, 11, 24, 11, 30))                  # KST 11-25 01:30
    a = env.execute()
    n = a["order_number"]
    actual = env.broker.rows[n]
    old = dict(actual, state="FILLED", filled_quantity=1, remaining_quantity=0)
    assert old["ordered_at"] == a["sent_at"] - 86400
    actual.update(order_date="20261125", ordered_at=a["sent_at"])
    env.broker.history["20261124"] = [old]
    env.broker.history["20261125"] = [actual]
    env.broker.external = [old, actual]
    env.broker.holding["T"]["qty"] -= 1
    out = env.reconcile()
    assert actual["state"] == "OPEN"
    assert out["verdict"] == "review" and out["attempt"]["state"] == "REVIEW" and env.lock() is not None


def test_codex_r2_conflicting_same_day_reads_are_review(env):
    """수정 전: 주문내역 FILLED, 이후 당일 주문 조회 OPEN 인데도 VERIFIED 가 됐다."""
    a = env.execute()
    n = a["order_number"]
    actual = env.broker.rows[n]
    env.broker.history[a["order_date"]] = [dict(actual, state="FILLED", filled_quantity=1, remaining_quantity=0)]
    env.broker.external = [dict(actual)]
    env.broker.holding["T"]["qty"] -= 1
    out = env.reconcile()
    assert actual["state"] == "OPEN"
    assert out["verdict"] == "review" and out["attempt"]["state"] == "REVIEW" and env.lock() is not None


def test_codex_r2_normal_fill_still_matches_and_keeps_lock(env):
    a = env.execute()
    env.broker.fill(a["order_number"], 1)                   # 가짜 브로커가 잔고도 1주 줄인다
    out = env.reconcile()
    assert out["verdict"] == "matched" and out["attempt"]["state"] == "MATCHED" and env.lock()["state"] == "MATCHED"


# ── 2026-12-08 Codex 재리뷰(d1908a4) P1·P2: 주문 귀속·조회 기간·잔고 귀속 공통 원칙 ─────────────────────────
# 귀속 불명 → 차단 / 상태 충돌 → 차단 / 수량 불일치 → 차단 / 조회 기간 누락 → 차단 / 체결 증거 부족 → 검증 보류 /
# 결과 불명 → 재전송 금지. 빈 응답·반영 지연은 종결 증거가 아니다.
KST_AFTER_MIDNIGHT = ts(2026, 11, 24, 11, 30)                     # KST 11-25 01:30, 미국 거래일 11-24


def _older_only_visible(env, old_state):
    """Codex 반례: KST 색인 가정 조회에서 현재 주문(OPEN)은 아직 미노출, 전날 같은 번호·시각·종목·방향·가격·수량 행만 늦게 보임."""
    a = env.execute()
    actual = env.broker.rows[a["order_number"]]
    old = dict(actual, state=old_state, filled_quantity=int(old_state == "FILLED"), remaining_quantity=0)
    assert old["ordered_at"] == a["sent_at"] - 86400
    actual.update(order_date="20261125", ordered_at=a["sent_at"])
    env.broker.history = {"20261124": [old], "20261125": []}
    env.broker.external = [old]
    if old_state == "FILLED":
        env.broker.holding["T"]["qty"] -= 1
    return a, actual


@pytest.mark.parametrize("old_state", ["FILLED", "CANCELLED"])
def test_codex_r3_send_refused_where_attribution_depends_on_date_contract(env, old_state):
    """수정 전: 이 시각에 보낸 뒤 전날 행 하나로 CANCELLED·VERIFIED·잠금 해제, 새 승인으로 두 번째 매도. 이제 전송 자체를 하지 않는다."""
    env.clock.set(KST_AFTER_MIDNIGHT)
    with pytest.raises(V.VerifyRefused, match="KST 날짜"):
        env.execute()
    no_send(env)
    assert env.lock() is None and env.journal.attempts() == []


@pytest.mark.parametrize("old_state", ["FILLED", "CANCELLED"])
def test_codex_r3_older_same_number_row_never_attributed(env, any_send_window, old_state):
    """방어 겹: 날짜 경계 구간에 보낸 기록이 있더라도 대조는 어느 날짜 행도 현재 주문으로 귀속하지 않는다."""
    env.clock.set(KST_AFTER_MIDNIGHT)
    a, actual = _older_only_visible(env, old_state)
    out = env.reconcile()
    assert actual["state"] == "OPEN"
    assert out["verdict"] == "review" and out["attempt"]["state"] == "REVIEW" and env.lock()["state"] == "REVIEW"
    with pytest.raises(V.VerifyRefused, match="이미 선점"):    # 새 승인 문자열을 받아도 추가 매도 없음
        env.execute()
    no_send(env, 1)


def test_codex_r3_intervening_session_never_verified(env):
    """수정 전: 월요일 체결, 수요일 같은 종목 별도 매수·매도, 다음 월요일 대조에서 수요일을 조회하지 않고 VERIFIED."""
    a = env.execute()
    env.broker.fill(a["order_number"], 1)
    for n, side in [("000002001", "BUY"), ("000002002", "SELL")]:
        env.broker.add_history("20261125", order_number=n, side=side, state="FILLED",
                               filled_quantity=1, remaining_quantity=0)
    env.clock.set(ts(2026, 11, 30, 9, 45))
    out = env.reconcile()
    assert out["verdict"] == "review" and out["attempt"]["state"] == "REVIEW" and env.lock()["state"] == "REVIEW"
    assert env.journal.block_reason(env.journal.attempts()) is not None


def test_codex_r3_next_day_reconcile_never_verifies_even_without_other_orders(env):
    a = env.execute()
    env.broker.fill(a["order_number"], 1)
    env.clock.set(ts(2026, 11, 24, 9, 45))
    assert env.reconcile()["verdict"] == "review"            # 기간 경과로 잠금 해제·재실행 허용 없음
    assert env.journal.attempt(a["id"])["state"] == "REVIEW" and env.lock()["state"] == "REVIEW"


@pytest.mark.parametrize("when,ok", [
    (ts(2026, 11, 23, 9, 30), True),                  # EST 개장 = KST 23:30
    (ts(2026, 11, 23, 9, 57, 59), True),              # +120초도 KST 23:59:59
    (ts(2026, 11, 23, 9, 58, 1), False),              # +120초가 KST 자정을 넘음
    (ts(2026, 11, 23, 10, 0), False),                 # KST 00:00
    (ts(2026, 11, 23, 15, 0), False),                 # KST 05:00
    (ts(2026, 7, 13, 10, 0), True),                   # EDT: KST 23:00
    (ts(2026, 7, 13, 10, 59), False),                 # EDT: +120초가 KST 자정을 넘음
])
def test_codex_r3_date_boundary_window(when, ok):
    assert (V.attribution_window_problem(when) is None) is ok


def test_codex_r3_window_rechecked_at_final_claim_time(env):
    env.clock.set(ts(2026, 11, 23, 9, 57, 50))
    plan, approval = env.approve()
    orig, calls = env.journal.gate_db, []

    def slow_gate(db, ticker):
        calls.append(1)
        result = orig(db, ticker)
        if len(calls) == 2:
            env.clock.advance(20)                          # 최종 확인 직전 구간을 벗어남
        return result
    env.journal.gate_db = slow_gate
    with pytest.raises(V.VerifyRefused, match="KST 날짜"):
        env.execute(price=plan["limit_price"], approval=approval)
    no_send(env)


def test_codex_r3_empty_or_delayed_history_is_not_termination(env):
    a = env.execute()
    env.broker.history["20261123"].clear()
    for _ in range(3):                                      # 빈 응답 반복: 상태·잠금 불변
        assert env.reconcile()["verdict"] == "unmatched"
    assert env.journal.attempt(a["id"])["state"] == "SUBMITTED" and env.lock()["state"] == "SUBMITTED"
    env.broker.history["20261123"].append(env.broker.rows[a["order_number"]])   # 늦게 반영
    env.broker.fill(a["order_number"], 1)
    out = env.reconcile()
    assert out["verdict"] == "matched" and out["attempt"]["state"] == "MATCHED" and env.lock()["state"] == "MATCHED"


def test_codex_r3_same_number_same_day_other_time_is_review(env):
    a = env.execute()
    env.broker.history["20261123"].clear()
    env.broker.add_history("20261123", order_number=a["order_number"].zfill(9), state="CANCELLED",
                           remaining_quantity=0, ordered_at=kst_ordered_at(a["sent_at"] - 3600, "20261123"))
    out = env.reconcile()
    assert out["verdict"] == "review" and out["attempt"]["state"] == "REVIEW"


def test_codex_r3_order_between_balance_and_reread_blocks_verified(env):
    a = env.execute()
    env.broker.fill(a["order_number"], 1)
    orig = env.broker.holdings

    def holdings():
        res = orig()
        env.broker.add_history("20261123", order_number="000003001", side="BUY", state="FILLED",
                               filled_quantity=1, remaining_quantity=0)
        return res
    env.broker.holdings = holdings
    out = env.reconcile()
    assert out["verdict"] == "review" and out["attempt"]["state"] == "REVIEW" and env.lock()["state"] == "REVIEW"


def test_codex_r3_same_day_after_kst_midnight_checks_kst_day_too(env):
    """같은 미국 거래일에 KST 자정 이후 대조: KST 날짜 내역도 조회 기간에 포함 (KST 계약이면 자정 이후 주문이 거기 있다)."""
    a = env.execute()
    env.broker.fill(a["order_number"], 1)
    env.clock.set(ts(2026, 11, 23, 11, 0))                  # KST 11-24 01:00
    env.broker.add_history("20261124", order_number="000004001", side="BUY", state="FILLED",
                           filled_quantity=1, remaining_quantity=0)
    out = env.reconcile()
    assert "20261124" in out["history_days"]
    assert out["verdict"] == "review" and out["attempt"]["state"] == "REVIEW"


def test_codex_r3_unknown_send_never_resent(env):
    from trading.kiwoom_orders import OrderUnknown as OU
    env.broker.sell_exc = OU("timeout")
    a = env.execute()
    assert a["state"] == "UNKNOWN"
    env.broker.sell_exc = None
    with pytest.raises(V.VerifyRefused, match="이미 선점"):
        env.execute()
    assert env.reconcile()["verdict"] == "manual_review" and env.lock()["state"] == "UNKNOWN"


# ── 잔고 확인 전후 재조회 (Codex 코드 리뷰 1~3회차 반례 유지) ────────────────────────────────
def _reread_changes(env, mutate):
    a = env.execute()
    env.broker.fill(a["order_number"], 1)
    orig = env.broker.holdings

    def holdings():
        res = orig()
        mutate(env.broker.rows[a["order_number"]])
        return res
    env.broker.holdings = holdings
    return a, env.reconcile()


@pytest.mark.parametrize("change", [
    {"state": "OPEN", "filled_quantity": 0, "remaining_quantity": 1},   # 재조회에서 원주문 OPEN
    {"price": "49.70"},                                                 # 재조회에서 신원(가격) 변화
    {"account": "account2"},
    {"ordered_at": 0.0},
])
def test_codex_cr1_reread_own_order_change_is_review(env, change):
    a, out = _reread_changes(env, lambda r: r.update(change))
    assert out["verdict"] == "review" and out["attempt"]["state"] == "REVIEW" and env.lock()["state"] == "REVIEW"


def test_codex_cr1_reread_own_order_disappears_is_review(env):
    a = env.execute()
    env.broker.fill(a["order_number"], 1)
    orig = env.broker.holdings

    def holdings():
        res = orig()
        env.broker.history["20261123"].clear()
        return res
    env.broker.holdings = holdings
    out = env.reconcile()
    assert out["verdict"] == "review" and env.lock()["state"] == "REVIEW"


@pytest.mark.parametrize("when", [ts(2026, 11, 24, 0, 0, 1), ts(2026, 11, 23, 10, 0, 1)])
def test_codex_cr1_reconcile_crossing_ny_or_kst_midnight_is_review(env, when):
    a = env.execute()
    env.broker.fill(a["order_number"], 1)
    orig = env.broker.holdings

    def holdings():
        env.clock.set(when)                                  # 대조 중 뉴욕 자정 또는 KST 자정 경과
        return orig()
    env.broker.holdings = holdings
    out = env.reconcile()
    assert out["verdict"] == "review" and out["attempt"]["state"] == "REVIEW" and env.lock()["state"] == "REVIEW"


@pytest.mark.parametrize("delta", [60, 30, -0.5])
def test_codex_cr2_reread_order_time_shift_inside_window_is_review(env, delta):
    """두 시각이 모두 전송 허용 범위 안이어도, 같은 주문의 관측 시각이 바뀌면 같은 관측이 아니다."""
    a, out = _reread_changes(env, lambda r: r.update(ordered_at=r["ordered_at"] + delta))
    assert out["verdict"] == "review" and out["attempt"]["state"] == "REVIEW" and env.lock()["state"] == "REVIEW"


def test_codex_cr2_mirror_time_differs_in_first_read_is_review(env):
    a = env.execute()
    env.broker.fill(a["order_number"], 1)
    row = env.broker.rows[a["order_number"]]
    env.broker.external = [dict(row, ordered_at=row["ordered_at"] + 30)]
    out = env.reconcile()
    assert out["verdict"] == "review" and env.lock()["state"] == "REVIEW"


def test_codex_cr3_equivalent_price_notation_still_verifies(env):
    a, out = _reread_changes(env, lambda r: r.update(price=str(r["price"]) + "0"))
    assert out["verdict"] == "matched" and out["attempt"]["state"] == "MATCHED"


def test_codex_cr3_unparseable_price_never_matches():
    base = {"order_number": "1", "ticker": "T", "side": "SELL", "account": "account1", "ordered_at": 1.0,
            "state": "FILLED", "quantity": 1, "filled_quantity": 1, "remaining_quantity": 0}
    assert V._own_signature({**base, "price": "49.75"}) == V._own_signature({**base, "price": "49.750"})
    assert V._own_signature({**base, "price": "x"}) != V._own_signature({**base, "price": "49.75"})
    assert V._own_signature({**base, "price": "NaN"}) != V._own_signature({**base, "price": "49.75"})


# ── 2026-12-08 Codex 재리뷰(89c7744): 일회성 단순화·조회 실패 차단·행 순서 무관 ─────────────────────────
# 불변 조건
#   1 불확실한 주문 정보 → '주문 없음' 아님   2 모순 → '종결' 아님   3 행 순서와 무관
#   4 실거래 전송 선점 이후 추가 실매도 0회   5 귀속·체결 증거 불명확 → VERIFIED 아님
#   6 저널·반환값·증거 파일 일치            7 조회 실패·상태 충돌 시 신규 브로커 주문 0회
from tests.test_kiwoom_execution_evidence import response as ev_response, row as ev_row, service as ev_service
from trading.auto_stop.verify_lock import verify_block_db


def _filled_with_balance_mismatch(env):
    """체결은 보이지만 잔고가 아직 사전 보유와 같음 → 대기 (SUBMITTED·잠금 유지). VERIFIED·잠금 해제 아님."""
    a = env.execute()
    env.broker.fill(a["order_number"], 1)
    env.broker.holding["T"]["qty"] += 1
    out = env.reconcile()
    assert out["verdict"] == "balance_pending" and out["attempt"]["state"] == "SUBMITTED"
    assert env.lock()["state"] == "SUBMITTED"
    return a


def _raw_row(n, **kw):
    """실제 ust21150 행 (ExecutionEvidence.normalize 입력)."""
    return ev_row(ord_no=str(n), stk_cd="T", slby_tp_nm="매도", ord_qty="1", cntr_qty="0", ord_remnq="1",
                  ord_uv="49.75", ord_time="23:45:00", ord_stat_nm="접수", **kw)


def _assert_blocked_everywhere(env, buys_before=0):
    """불변 7: 검증 매도 0회 추가, 같은 종목 Scanner 매수 0회, 엔진이 볼 종목 잠금 유지."""
    from tests.test_scanner_auto_stop_exclusion import us
    from trading.scanner_buy_orders import ScannerBuyBlocked
    with env.journal.tx() as db:
        assert verify_block_db(db, "T")
    svc, brokers = _scanner(env.st.journal_path)
    with pytest.raises(ScannerBuyBlocked):
        svc.prepare(us("T"), 1, 101.5)
    assert brokers["US"].buys == []
    with pytest.raises(V.VerifyRefused, match="이미 선점"):
        env.execute()


@pytest.mark.parametrize("malformed_first", [True, False])
@pytest.mark.parametrize("pending_first", [True, False])
def test_codex_r4_mixed_page_is_review_regardless_of_row_order(env, malformed_first, pending_first):
    """Codex 89c7744 P1: 같은 HTTP 페이지에 다른 종목의 해석 불가 시각 행 + 검증 주문의 유효한 OPEN 행. 수정 전에는
    오류 행이 앞이면 unmatched·잠금 없음 → Scanner 매수 1회. 이제 행 순서와 무관하게 조회 실패 → REVIEW·잠금 유지."""
    a = _filled_with_balance_mismatch(env) if pending_first else env.execute()
    good = _raw_row(env.broker.rows[a["order_number"]]["order_number"])
    bad = dict(good, ord_no="000000777", stk_cd="OTHER", ord_time="--")
    evidence = ev_service(ev_response([bad, good] if malformed_first else [good, bad]), account="account1")
    env.broker.order_history = evidence.history
    out = env.reconcile()
    assert out["verdict"] == "review" and out["attempt"]["state"] == "REVIEW" and "lookup_error" in out
    assert env.lock()["state"] == "REVIEW"
    _assert_blocked_everywhere(env)
    no_send(env, 1)


@pytest.mark.parametrize("where", ["order_history", "day_orders", "holdings", "reread"])
def test_codex_r4_any_lookup_failure_is_review_not_empty(env, where):
    """불변 1·7: 조회 실패(첫 조회·잔고·재조회 어디서든)는 '주문 없음'이나 '대기'가 아니라 REVIEW·잠금 유지."""
    a = env.execute()
    env.broker.fill(a["order_number"], 1)
    fail = lambda *a, **k: (_ for _ in ()).throw(KiwoomError("HTTP 오류: 503"))   # noqa: E731
    if where == "reread":
        orig_h, orig_o = env.broker.holdings, env.broker.order_history

        def holdings():
            env.broker.order_history = fail
            return orig_h()
        env.broker.holdings = holdings
    else:
        setattr(env.broker, where, fail)
    out = env.reconcile()
    assert out["verdict"] == "review" and out["attempt"]["state"] == "REVIEW"
    _assert_blocked_everywhere(env)


@pytest.mark.parametrize("status,rows", [(200, True), (503, False)])
def test_codex_r4_no_data_code_with_rows_or_http_error_blocks_send(env, status, rows):
    """Codex 89c7744 P1: 코드 20 + 실제 OPEN 행, HTTP 503 + 빈 목록을 빈 정상 조회로 받아 1주 전송하던 문제. 이제 전송 0회."""
    import json as _json
    import requests
    raw = _raw_row("000000777")

    def hist(day):
        r = requests.Response()
        r.status_code = status
        r._content = _json.dumps(dict(return_code=20, return_msg="체결내역이 없습니다",
                                      result_list=[raw] if rows else [])).encode()
        return ev_service(r, account="account1", rate_limit_delays=()).history(day)
    plan, approval = env.approve()
    env.broker.order_history = hist
    env.broker.day_orders = lambda ticker: hist("20261123")
    with pytest.raises(V.VerifyRefused, match="주문내역 조회 실패"):
        env.execute(price=plan["limit_price"], approval=approval)
    no_send(env)
    assert env.journal.attempts() == [] and not env.marker.exists()


def test_codex_r4_reconcile_with_contradicting_no_data_response_is_review(env):
    import json as _json
    import requests
    a = env.execute()
    raw = _raw_row(env.broker.rows[a["order_number"]]["order_number"])

    def hist(day):
        r = requests.Response()
        r.status_code = 200
        r._content = _json.dumps(dict(return_code=20, return_msg="체결내역이 없습니다", result_list=[raw])).encode()
        return ev_service(r, account="account1").history(day)
    env.broker.order_history = hist
    out = env.reconcile()
    assert out["verdict"] == "review" and env.lock()["state"] == "REVIEW"      # 빈 응답(unmatched)으로 보지 않는다


def _permutation_verdicts(tmp_path, monkeypatch, mutate):
    import itertools
    verdicts = set()
    for k, order in enumerate(itertools.permutations(range(3))):
        (tmp_path / str(k)).mkdir()
        e = Env(tmp_path / str(k), monkeypatch)
        e.broker.add_history("20261123", order_number="000000600", side="BUY", state="FILLED", filled_quantity=1,
                             remaining_quantity=0, ordered_at=e.clock() - 120)
        a = e.execute()
        e.broker.fill(a["order_number"], 1)
        mutate(e, a)
        rows = e.broker.history["20261123"]
        e.broker.history["20261123"] = [rows[i] for i in order if i < len(rows)] + rows[3:]
        out = e.reconcile()
        verdicts.add((out["verdict"], out["attempt"]["state"], e.lock() is None))
    return verdicts


def test_codex_r4_row_order_never_changes_verdict(tmp_path, monkeypatch):
    """불변 3: 같은 행 집합이면 순서를 바꿔도 판정이 같다 (정상 → 모두 MATCHED, 충돌 → 모두 REVIEW)."""
    (tmp_path / "buy").mkdir()
    (tmp_path / "bad").mkdir()
    other_buy = _permutation_verdicts(tmp_path / "buy", monkeypatch,
                               lambda e, a: e.broker.add_history("20261123", order_number="000000601", side="BUY",
                                                                 state="FILLED", filled_quantity=1,
                                                                 remaining_quantity=0, ordered_at=e.clock() - 90)
                               and None)
    bad = _permutation_verdicts(tmp_path / "bad", monkeypatch,
                                lambda e, a: e.broker.history["20261123"].append(
                                    dict(e.broker.rows[a["order_number"]], state="OPEN", filled_quantity=0,
                                         remaining_quantity=1)))
    assert bad == {("review", "REVIEW", False)}
    # 사전 점검 뒤 생긴 다른 BUY(601)는 잔고 귀속 불가 → 순서와 무관하게 REVIEW
    assert other_buy == {("review", "REVIEW", False)}


def test_codex_r4_row_order_normal_set_matches_in_every_order(tmp_path, monkeypatch):
    verdicts = _permutation_verdicts(tmp_path, monkeypatch, lambda e, a: None)
    assert verdicts == {("matched", "MATCHED", False)}      # 증거 일치여도 잠금은 풀리지 않는다


@pytest.mark.parametrize("journal_number,row_number", [("1000", "000001000"), ("000001000", "1000"),
                                                       (1000, "000001000"), ("1000", "1000")])
def test_codex_r4_order_number_notation_is_one_order(env, journal_number, row_number):
    """주문번호 표기 차이(1000 / 000001000 / 정수)는 같은 주문이다 — 같은 규칙으로 정규화한 값끼리 비교."""
    env.broker.sell = (lambda orig: lambda *x: {**orig(*x), "order_number": journal_number})(env.broker.sell)
    a = env.execute()
    assert a["order_number"] == str(journal_number)        # 원본 번호는 그대로 보존
    row = env.broker.history["20261123"][0]
    row.update(order_number=row_number, state="FILLED", filled_quantity=1, remaining_quantity=0)
    env.broker.holding["T"]["qty"] -= 1
    out = env.reconcile()
    assert out["verdict"] == "matched" and out["attempt"]["state"] == "MATCHED"


def test_codex_r4_preexisting_number_in_other_notation_is_collision(env):
    env.broker.add_history("20261123", order_number="1000", side="BUY", state="FILLED",
                           filled_quantity=1, remaining_quantity=0, ordered_at=env.clock() - 60)
    a = env.execute()                                      # 가짜 브로커가 같은 번호 1000 을 쓴다 (행은 000001000)
    env.broker.fill(a["order_number"], 1)
    out = env.reconcile()
    assert out["verdict"] == "review" and env.lock()["state"] == "REVIEW"


@pytest.mark.parametrize("bad", ["", "abc", "0", None])
def test_codex_r4_unparseable_row_number_is_review(env, bad):
    a = env.execute()
    env.broker.fill(a["order_number"], 1)
    env.broker.add_history("20261123", order_number=bad, side="BUY", state="FILLED", filled_quantity=1,
                           remaining_quantity=0)
    out = env.reconcile()
    assert out["verdict"] == "review" and env.lock()["state"] == "REVIEW"


def test_codex_r4_send_marker_blocks_after_journal_path_change(tmp_path, monkeypatch, env):
    """불변 4: 전송 선점 뒤 저널 경로를 바꾸고 새 저널을 만들어도 init·preflight·execute 모두 거부."""
    env.execute()
    other = tmp_path / "elsewhere" / "journal.sqlite"
    other.parent.mkdir()
    migrated_journal(str(other))
    monkeypatch.setenv("SCANNER_ORDER_JOURNAL_PATH", str(other))
    fresh = V.VerifyJournal(other, expected_path=other, send_marker=env.marker, require_identity=False)
    with pytest.raises(V.VerifyRefused, match="이미 선점"):
        fresh.init(env.clock())
    no_send(env, 1)


@pytest.mark.parametrize("damage", ["delete_journal", "reset_rows", "corrupt"])
def test_codex_r4_journal_damage_never_allows_resend(env, damage):
    env.execute()
    path = env.st.journal_path
    if damage == "delete_journal":
        os.unlink(path)
        migrated_journal(path)
    elif damage == "reset_rows":
        with sqlite3.connect(path) as db:
            db.execute("DELETE FROM auto_stop_runtime WHERE substr(key,1,7)='verify:'")
    else:
        with open(path, "r+b") as fh:
            fh.seek(0)
            fh.write(b"\0" * 4096)
    with pytest.raises(V.VerifyRefused):
        j = V.VerifyJournal(path, expected_path=path, send_marker=env.marker, require_identity=False)
        try:
            j.init(env.clock())
        except V.VerifyRefused:
            raise
        V.preflight(broker=env.broker, journal=j, settings=env.st, ticker="T", now=env.clock)
    no_send(env, 1)


def test_codex_r4_send_marker_write_failure_sends_nothing(env):
    env.marker.parent.parent.mkdir(parents=True, exist_ok=True)
    env.marker.parent.write_text("not a directory")       # 선점 파일을 만들 수 없음
    with pytest.raises(V.VerifyRefused, match="선점 기록"):
        env.execute()
    no_send(env)
    assert env.journal.attempts() == [] and env.lock() is None


def test_codex_r4_existing_marker_refuses_even_clean_journal(env):
    env.marker.parent.mkdir(parents=True)
    env.marker.write_text("{}")
    for call in (env.preflight, env.execute):
        with pytest.raises(V.VerifyRefused, match="이미 선점"):
            call()
    no_send(env)


def test_codex_r4_journal_report_and_evidence_agree(env):
    """불변 6: reconcile 반환 attempt, 운영 저널, 증거 파일이 같은 상태다."""
    a = env.execute()
    for step in (lambda: None, lambda: env.broker.fill(a["order_number"], 1)):
        step()
        out = env.reconcile()
        doc = json.loads(env.journal.evidence_path(a["id"]).read_text())
        assert out["attempt"] == env.journal.attempt(a["id"]) == doc["attempt"]
        assert out["lock"]["state"] == out["attempt"]["state"]     # 잠금은 모든 상태에서 유지


def test_codex_r4_review_and_rejected_are_terminal_for_reconcile(env):
    """확정 상태는 reconcile 이 다시 판정·전이하지 않는다 (REVIEW 뒤 정상처럼 보여도 VERIFIED 로 바꾸지 않음)."""
    a = env.execute()
    env.broker.rows[a["order_number"]].update(state="CANCELLED", remaining_quantity=0)
    assert env.reconcile()["attempt"]["state"] == "REVIEW"
    env.broker.rows[a["order_number"]].update(state="FILLED", filled_quantity=1, remaining_quantity=0)
    out = env.reconcile()
    assert out["attempt"]["state"] == "REVIEW" and out["verdict"] == "manual_review" and env.lock()["state"] == "REVIEW"
    no_send(env, 1)


# ── 2026-12-09 통합 1f0efa7 독립 재리뷰: P1 3건 + 일회성 단순화 (잠금 자동 해제 없음) ─────────────────
# 불변: 1 전송 조건 무효 → 브로커 호출 0회   2 검증 도구 전송 최대 1회   3 불완전·모순 주문/잔고 → 정상 아님
#       4 검증 스크립트가 종목 잠금을 풀지 않음   5 검증 플래그 자동 변경 없음
def _after_marker(monkeypatch, action):
    """전송 선점 파일 기록(fsync 포함) 직후 action 을 실행한다 — 기록 지연 동안 상황이 바뀌는 조건을 모의한다."""
    original = V._write_send_marker

    def delayed(*args):
        original(*args)
        action()

    monkeypatch.setattr(V, "_write_send_marker", delayed)


def _assert_consumed_not_sent(env, a, reason_part, rerun="이미 선점"):
    assert a["state"] == "NOT_SENT" and reason_part in a["details"]["final_check"][0]["reason"]
    no_send(env)
    assert env.marker.exists() and env.lock()["state"] == "NOT_SENT"      # 선점 소비·영구 기록·잠금 유지
    with pytest.raises(V.VerifyRefused, match=rerun):                     # 새 승인으로도 재실행 불가
        env.execute()
    no_send(env)


def test_r5_marker_delay_past_send_window_sends_nothing(env, monkeypatch):
    """Codex 반례: KST 23:45 최종 검사 통과 → 선점 파일 기록 지연 → 00:05. 수정 전 매도 1회, 이제 0회."""
    start = env.clock()
    _after_marker(monkeypatch, lambda: env.clock.set(start + 20 * 60))
    a = env.execute()
    assert V.send_window_problem(env.clock())
    _assert_consumed_not_sent(env, a, "KST")


@pytest.mark.parametrize("what,change,reason", [
    ("snapshot_age", lambda env, mp: env.clock.set(env.clock() + V.SNAPSHOT_MAX_AGE_SEC + 1), "가장 오래된 관측"),
    ("kill_switch", lambda env, mp: mp.setattr(AutoStopStore, "_kill", staticmethod(lambda db: {"reason": "stop"})),
     "긴급 중지"),
    ("order_switch", lambda env, mp: mp.setenv("ACCOUNT1_ORDER_ENABLED", "false"), "ACCOUNT1_ORDER_ENABLED"),
    ("cutoff", lambda env, mp: env.clock.set(ts(2026, 11, 23, 15, 59)), "cutoff"),
])
def test_r5_final_check_before_broker_call(env, monkeypatch, what, change, reason, any_send_window):
    """선점 커밋 뒤 브로커 호출 직전에 긴급 중지·주문 권한·시각 조건을 다시 본다. 어긋나면 NOT_SENT, 전송 0회."""
    if what == "cutoff":
        monkeypatch.setattr(V, "SNAPSHOT_MAX_AGE_SEC", 10 ** 9)          # 다른 조건이 먼저 걸리지 않게
        monkeypatch.setattr(V, "APPROVAL_MAX_AGE_SEC", 10 ** 9)
        monkeypatch.setattr(V, "validate_detail", lambda *a, **k: None)
    _after_marker(monkeypatch, lambda: change(env, monkeypatch))
    a = env.execute()
    _assert_consumed_not_sent(env, a, reason, rerun="이미 선점|긴급 중지|ACCOUNT1_ORDER_ENABLED")


def test_r5_send_conditions_are_pure_and_cover_approval_expiry(env):
    plan = env.preflight()
    t = env.clock()
    assert V._send_problem(t, env.st, plan, Decimal(plan["limit_price"]), t) is None
    assert "발급 후" in V._send_problem(t, env.st, plan, Decimal(plan["limit_price"]), t - V.APPROVAL_MAX_AGE_SEC - 1)
    assert "해석할 수 없습니다" in V._send_problem(t, env.st, plan, Decimal(plan["limit_price"]), None)


def test_r5_normal_send_records_final_check_time(env):
    """정상 경로: 최종 확인 통과 → 정확히 1회 전송. sent_at = 최종 확인 시각, claimed_at = 선점 시각."""
    a = env.execute()
    assert a["state"] == "SUBMITTED" and len(env.broker.sells) == 1
    assert a["sent_at"] == env.clock() and a["claimed_at"] <= a["sent_at"]
    assert "final_check" not in a["details"]


def test_r5_preexisting_cancelled_buy_reopened_is_review(env):
    """Codex 반례: 사전 점검 CANCELLED 매수 → 대조 때 같은 번호 OPEN·잔여 1. 수정 전 VERIFIED·잠금 해제."""
    old = env.broker.add_history("20261123", order_number="555", side="BUY", state="CANCELLED",
                                 remaining_quantity=0)
    a = env.execute()
    env.broker.fill(a["order_number"], 1)
    old.update(state="OPEN", remaining_quantity=1)
    r = env.reconcile()
    assert r["verdict"] == "review" and r["attempt"]["state"] == "REVIEW" and env.lock()["state"] == "REVIEW"
    assert "사전 점검 때 있던 주문" in r["note"]
    no_send(env, 1)
    with pytest.raises(V.VerifyRefused, match="이미 선점"):
        env.execute()
    no_send(env, 1)


@pytest.mark.parametrize("change", [
    {"state": "OPEN", "remaining_quantity": 1},
    {"state": "PARTIAL", "filled_quantity": 0, "remaining_quantity": 1},
    {"state": "FILLED", "filled_quantity": 1, "remaining_quantity": 0},
    {"side": "SELL"},
    {"account": "account4"},
    {"ticker": "OTHER"},
    {"quantity": 2},
    {"state": "UNKNOWN"},
])
def test_r5_preexisting_order_any_change_is_review(env, change):
    old = env.broker.add_history("20261123", order_number="000000555", side="BUY", state="CANCELLED",
                                 remaining_quantity=0)
    a = env.execute()
    env.broker.fill(a["order_number"], 1)
    old.update(change)
    r = env.reconcile()
    assert (r["verdict"], r["attempt"]["state"], env.lock()["state"]) == ("review", "REVIEW", "REVIEW")
    no_send(env, 1)


def test_r5_preexisting_order_changes_only_on_reread_is_review(env):
    old = env.broker.add_history("20261123", order_number="555", side="BUY", state="CANCELLED", remaining_quantity=0)
    a = env.execute()
    env.broker.fill(a["order_number"], 1)
    orig = env.broker.holdings

    def holdings():                                    # 잔고 확인과 재조회 사이에 기존 주문이 다시 열림
        old.update(state="OPEN", remaining_quantity=1)
        return orig()

    env.broker.holdings = holdings
    r = env.reconcile()
    assert (r["verdict"], env.lock()["state"]) == ("review", "REVIEW")


def test_r5_unchanged_preexisting_closed_buy_still_matches(env):
    """대조군: 사전 점검 때 종결된 매수가 그대로면 정상 경로 (MATCHED, 잠금 유지)."""
    env.broker.add_history("20261123", order_number="555", side="BUY", state="FILLED", filled_quantity=1,
                           remaining_quantity=0, ordered_at=env.clock() - 120)
    a = env.execute()
    env.broker.fill(a["order_number"], 1)
    r = env.reconcile()
    assert (r["verdict"], r["attempt"]["state"], env.lock()["state"]) == ("matched", "MATCHED", "MATCHED")


def test_r5_preflight_refuses_inconsistent_duplicate_preexisting_rows(env):
    env.broker.add_history("20261123", order_number="555", side="BUY", state="FILLED", filled_quantity=1,
                           remaining_quantity=0)
    env.broker.external = [dict(env.broker.history["20261123"][0], state="CANCELLED", filled_quantity=0)]
    with pytest.raises(V.VerifyRefused, match="조회 결과가 서로 다릅니다"):
        env.preflight()


def _adapter(rows, complete=True):
    from tests.test_auto_stop_units import _broker as units_broker
    return units_broker({"complete": complete, "holdings": rows})


@pytest.mark.parametrize("stk_cd", ["", "   ", None, 123, "A B", ["T"]])
def test_r5_unidentified_balance_row_fails_whole_lookup(stk_cd):
    from trading.auto_stop.brokers import BalanceUnavailable
    good = {"stk_cd": "T", "poss_qty": "3", "sell_alowq": "3"}
    for rows in ([{"stk_cd": stk_cd, "poss_qty": "1", "sell_alowq": "1"}],
                 [good, {"stk_cd": stk_cd, "poss_qty": "1", "sell_alowq": "1"}],
                 [{"stk_cd": stk_cd, "poss_qty": "0", "sell_alowq": "0"}, good]):
        with pytest.raises(BalanceUnavailable, match="식별"):
            _adapter(rows).holdings()


@pytest.mark.parametrize("row", [
    {"stk_cd": "T", "poss_qty": "-1", "sell_alowq": "0"},
    {"stk_cd": "T", "poss_qty": "1.5", "sell_alowq": "1"},
    {"stk_cd": "T", "poss_qty": "", "sell_alowq": "1"},
])
def test_r5_unparseable_balance_quantity_fails_whole_lookup(row):
    from trading.auto_stop.brokers import BalanceUnavailable
    with pytest.raises(BalanceUnavailable):
        _adapter([row]).holdings()


def test_r5_complete_empty_balance_is_zero_holdings_but_incomplete_is_failure():
    from trading.auto_stop.brokers import BalanceUnavailable
    assert _adapter([]).holdings() == {}
    with pytest.raises(BalanceUnavailable):
        _adapter([], complete=False).holdings()


def test_r5_unidentified_holding_through_real_client_is_review_not_zero(env):
    """Codex 반례: 실제 조회 클라이언트·어댑터 경유, 종목코드 빈 보유 1주 행. 수정 전 0주 → VERIFIED·잠금 해제."""
    from tests.test_kiwoom_readonly import _Response, _Session
    from trading.kiwoom_readonly import KiwoomConfig, KiwoomReadOnlyClient
    env.broker.holding["T"].update(qty=1, sellable=1)
    a = env.execute()
    env.broker.fill(a["order_number"], 1)
    data = {"return_code": 0, "result_list": [{"stk_cd": "", "poss_qty": "1", "sell_alowq": "1"}]}
    adapter = LiveStopSellBroker.__new__(LiveStopSellBroker)
    adapter.token = "mock"
    adapter.client = KiwoomReadOnlyClient(KiwoomConfig("mock", "mock"), _Session([_Response(data)]))
    env.broker.holdings = adapter.holdings
    r = env.reconcile()
    assert r["balance_verdict"] == "unavailable" and "식별" in r["balance"]["error"] or "잔고" in r["balance"]["error"]
    assert (r["verdict"], r["attempt"]["state"], env.lock()["state"]) == ("review", "REVIEW", "REVIEW")
    no_send(env, 1)


def test_r5_complete_empty_balance_after_selling_last_share_matches(env):
    """대조군: 사전 보유 1주를 판 뒤 완전한 빈 잔고(행 없음)는 0주로 정상 판정 (MATCHED, 잠금 유지)."""
    env.broker.holding["T"].update(qty=1, sellable=1)
    a = env.execute()
    env.broker.fill(a["order_number"], 1)
    env.broker.holdings = lambda: {}
    r = env.reconcile()
    assert r["balance"] == {"before": 1, "after": 0, "expected_after": 0}
    assert (r["verdict"], env.lock()["state"]) == ("matched", "MATCHED")


@pytest.mark.parametrize("qty", [-1, True, 1.0, "1", None])
def test_r5_balance_quantity_must_be_nonnegative_int(env, qty):
    a = env.execute()
    env.broker.fill(a["order_number"], 1)
    env.broker.holdings = lambda: {"T": {"qty": qty, "sellable": 0}}
    r = env.reconcile()
    assert (r["verdict"], env.lock()["state"]) == ("review", "REVIEW")


def test_r5_matched_never_releases_lock_or_changes_flag(env, monkeypatch):
    """불변 4·5: 모든 증거가 일치해도 잠금 유지, 검증 플래그 미변경, 엔진·Scanner 는 그 종목을 계속 막는다."""
    from trading.auto_stop.verify_lock import verify_block_db
    monkeypatch.setenv("AUTO_STOP_US_VERIFIED_CONTRACTS", "UST21150_STATUS")
    a = env.execute()
    env.broker.fill(a["order_number"], 1)
    r = env.reconcile()
    assert r["verdict"] == "matched" and r["lock"]["state"] == "MATCHED"
    for _ in range(3):                                 # 반복 대조도 확정 상태 그대로, 잠금 유지
        assert env.reconcile()["verdict"] == "matched"
    with env.journal.tx() as db:
        assert verify_block_db(db, "T").startswith("verify_in_flight")
    assert os.environ["AUTO_STOP_US_VERIFIED_CONTRACTS"] == "UST21150_STATUS"   # 검증 플래그 미변경
    no_send(env, 1)


@pytest.mark.parametrize("outcome", ["reject", "unknown", "cancel", "not_sent"])
def test_r5_every_outcome_keeps_lock_and_blocks_new_approval(env, monkeypatch, outcome):
    """실패·취소·UNKNOWN·미전송 뒤 새 승인을 넣어도 추가 전송 0회, 잠금 유지."""
    if outcome == "reject":
        monkeypatch.setattr(env.broker, "sell", lambda *a: (_ for _ in ()).throw(OrderRejected("x")))
    elif outcome == "unknown":
        monkeypatch.setattr(env.broker, "sell", lambda *a: (_ for _ in ()).throw(OrderUnknown("x")))
    elif outcome == "not_sent":
        _after_marker(monkeypatch, lambda: env.clock.set(env.clock() + 3600))
    a = env.execute()
    if outcome == "cancel":
        env.broker.rows[a["order_number"]].update(state="CANCELLED", remaining_quantity=0)
        env.reconcile()
    sent = len(env.broker.sells)
    monkeypatch.undo()
    for k, v in SWITCHES.items():
        monkeypatch.setenv(k, v)
    with pytest.raises(V.VerifyRefused, match="이미 선점"):
        env.execute()
    assert len(env.broker.sells) == sent <= 1 and env.lock() is not None


# ── 2026-12-09 통합 11015cd 재리뷰: P1 불완전 잔고 응답(206·알 수 없는 cont-yn), P2 기존 주문 누락 ──

def _raw_holdings(pages):
    """실제 조회 클라이언트(get_overseas_account_balance)·자동손절 어댑터 경유 잔고. pages = [(data, status, headers)]."""
    from tests.test_kiwoom_readonly import _Response, _Session
    from trading.kiwoom_readonly import KiwoomConfig, KiwoomReadOnlyClient
    adapter = LiveStopSellBroker.__new__(LiveStopSellBroker)
    adapter.token = "mock"
    adapter.client = KiwoomReadOnlyClient(KiwoomConfig("mock", "mock"), _Session(
        [_Response(d, status_code=s, headers=h) for d, s, h in pages]))
    return adapter.holdings


GOOD_ROW = {"stk_cd": "T", "poss_qty": "3", "sell_alowq": "3"}
INCOMPLETE_BALANCE = [
    pytest.param([({"return_code": 0, "result_list": [GOOD_ROW]}, 206, {})], id="http206"),
    pytest.param([({"return_code": 0, "result_list": [GOOD_ROW]}, 200, {"cont-yn": "?"})], id="cont-yn-unknown"),
    pytest.param([({"return_code": 0, "result_list": [GOOD_ROW]}, 200, {"cont-yn": "y"})], id="cont-yn-lowercase"),
    pytest.param([({"result_list": [GOOD_ROW]}, 200, {})], id="no-success-code"),
    pytest.param([({"return_code": 0, "result_list": [GOOD_ROW]}, 200, {"cont-yn": "Y", "next-key": "k"}),
                  ({"return_code": 0, "result_list": []}, 206, {})], id="page2-http206"),
    pytest.param([({"return_code": 0, "result_list": [GOOD_ROW]}, 200, {"cont-yn": "Y", "next-key": "k"}),
                  ({"return_code": 0, "result_list": []}, 200, {"cont-yn": "Y", "next-key": "k"})], id="repeated-next-key"),
]


@pytest.mark.parametrize("pages", INCOMPLETE_BALANCE)
def test_r6_incomplete_balance_before_send_sends_nothing(env, pages):
    """Codex 반례: 정상 사전 승인 뒤 execute 재점검의 잔고가 불완전(206·cont-yn='?' 등) → 수정 전 1주 전송.
    수정 후: 선점 전 거부, 전송 0회, 시도·잠금 없음, 거부 사유에 잔고 조회 실패."""
    plan, approval = env.approve()
    env.broker.holdings = _raw_holdings(pages)
    with pytest.raises(V.VerifyRefused, match="잔고 조회 실패"):
        env.execute(price=plan["limit_price"], approval=approval)
    no_send(env, 0)
    assert env.journal.attempts() == [] and env.lock() is None and not env.marker.exists()   # 선점 전 거부


@pytest.mark.parametrize("status,headers", [(206, {}), (200, {"cont-yn": "?"}), (200, {"cont-yn": "Y"})])
def test_r6_incomplete_empty_balance_after_fill_is_review_not_zero(env, status, headers):
    """Codex 반례: 마지막 1주 체결 뒤 불완전한 빈 잔고 → 수정 전 after=0·MATCHED. 수정 후 REVIEW·잠금 유지·추가 전송 0회."""
    env.broker.holding["T"].update(qty=1, sellable=1)
    a = env.execute()
    env.broker.fill(a["order_number"], 1)
    env.broker.holdings = _raw_holdings([({"return_code": 0, "result_list": []}, status, headers)])
    r = env.reconcile()
    assert r["balance_verdict"] == "unavailable" and "after" not in r["balance"]
    assert (r["verdict"], r["attempt"]["state"], env.lock()["state"]) == ("review", "REVIEW", "REVIEW")
    no_send(env, 1)
    with pytest.raises(V.VerifyRefused, match="이미 선점"):
        env.execute()
    no_send(env, 1)


@pytest.mark.parametrize("headers", [{}, {"cont-yn": "N"}, {"cont-yn": ""}])
def test_r6_complete_empty_balance_through_real_client_matches(env, headers):
    """대조군: HTTP 200·성공 코드·연속조회 종료의 빈 잔고는 0주 (MATCHED, 잠금 유지)."""
    env.broker.holding["T"].update(qty=1, sellable=1)
    a = env.execute()
    env.broker.fill(a["order_number"], 1)
    env.broker.holdings = _raw_holdings([({"return_code": 0, "result_list": []}, 200, headers)])
    r = env.reconcile()
    assert r["balance"] == {"before": 1, "after": 0, "expected_after": 0}
    assert (r["verdict"], env.lock()["state"]) == ("matched", "MATCHED")
    no_send(env, 1)


def test_r6_complete_multi_page_balance_through_real_client_is_used(env):
    """대조군: 연속조회 Y(next-key) → N 두 페이지가 모두 정상이면 완전한 잔고로 사전 점검·전송한다."""
    holdings = _raw_holdings([
        ({"return_code": 0, "result_list": [{"stk_cd": "AAA", "poss_qty": "1", "sell_alowq": "1"}]}, 200,
         {"cont-yn": "Y", "next-key": "k1"}),
        ({"return_code": 0, "result_list": [GOOD_ROW]}, 200, {"cont-yn": "N"}),
    ])
    env.broker.holdings = holdings
    plan = env.preflight()
    assert (plan["held"], plan["sellable"]) == (3, 3)


def test_r6_preexisting_order_missing_from_both_reads_is_review(env):
    """Codex 반례: 사전 점검 당일 취소 완료 매수 555가 대조의 두 조회에서 모두 사라짐 → 수정 전 MATCHED."""
    day = "20261123"
    old = env.broker.add_history(day, order_number="555", side="BUY", state="CANCELLED", remaining_quantity=0)
    a = env.execute()
    env.broker.fill(a["order_number"], 1)
    env.broker.history[day].remove(old)
    r = env.reconcile()
    assert (r["verdict"], r["attempt"]["state"], env.lock()["state"]) == ("review", "REVIEW", "REVIEW")
    assert "다시 조회한 거래일 내역에 없" in r["note"]
    no_send(env, 1)
    with pytest.raises(V.VerifyRefused, match="이미 선점"):
        env.execute()
    no_send(env, 1)


def test_r6_preexisting_order_missing_only_on_reread_is_review(env):
    day = "20261123"
    old = env.broker.add_history(day, order_number="555", side="BUY", state="CANCELLED", remaining_quantity=0)
    a = env.execute()
    env.broker.fill(a["order_number"], 1)
    orig = env.broker.holdings

    def holdings():                                    # 잔고 확인과 재조회 사이에 기존 주문이 사라짐
        if old in env.broker.history[day]:
            env.broker.history[day].remove(old)
        return orig()

    env.broker.holdings = holdings
    r = env.reconcile()
    assert (r["verdict"], r["attempt"]["state"], env.lock()["state"]) == ("review", "REVIEW", "REVIEW")
    assert "보이지 않습니다" in r["note"] or "같은 종목 주문내역이 다릅니다" in r["note"]   # 어느 검사든 REVIEW
    no_send(env, 1)


def test_r6_preexisting_order_missing_only_on_first_read_is_review(env):
    day = "20261123"
    old = env.broker.add_history(day, order_number="555", side="BUY", state="CANCELLED", remaining_quantity=0)
    a = env.execute()
    env.broker.fill(a["order_number"], 1)
    env.broker.history[day].remove(old)
    orig = env.broker.holdings

    def holdings():                                    # 첫 조회에서만 빠지고 재조회에는 다시 보임
        env.broker.history[day].append(old)
        return orig()

    env.broker.holdings = holdings
    r = env.reconcile()
    assert (r["verdict"], r["attempt"]["state"], env.lock()["state"]) == ("review", "REVIEW", "REVIEW")
    no_send(env, 1)


def test_r6_preexisting_order_present_under_other_number_only_is_review(env):
    """기존 주문 대신 다른 번호의 같은 내용 행만 보이면 누락이다 (주문번호까지 일치해야 같은 주문)."""
    day = "20261123"
    old = env.broker.add_history(day, order_number="555", side="BUY", state="CANCELLED", remaining_quantity=0)
    a = env.execute()
    env.broker.fill(a["order_number"], 1)
    old["order_number"] = "556"
    r = env.reconcile()
    assert (r["verdict"], env.lock()["state"]) == ("review", "REVIEW")


def test_r6_preexisting_order_with_unknown_day_is_review():
    """사전 점검 기존 주문의 거래일을 확인할 수 없으면 (귀속 불명) 누락과 같이 MATCHED 를 막는다."""
    sig = ["T", "BUY", "account1", "CANCELLED", [1, 0, 0]]
    read = {"history": {"20261123": []}, "recent": [{"order_date": "", "order_number": "555"}]}
    assert V._preexisting_missing(read, {("", "555"): sig}) == [["", "555", "거래일을 확인할 수 없음"]]
    assert V._preexisting_missing(read, {("20261123", "555"): sig})[0][2] == "다시 조회한 거래일 내역에 없음"
    assert V._preexisting_missing(read, {("20261120", "555"): sig}) == []      # 다시 조회하지 않은 날짜


def test_r6_preexisting_order_on_day_not_requeried_is_not_required(env):
    """다시 조회하지 않은 날짜(전일 KST day_orders 에서만 본 주문)는 요구하지 않는다: 그 행이 없어도 정상 경로."""
    env.broker.external = [{"ticker": "T", "side": "BUY", "quantity": 1, "filled_quantity": 1, "remaining_quantity": 0,
                            "price": "49.75", "state": "FILLED", "ordered_at": env.clock() - 86400,
                            "order_date": "20261120", "order_number": "777", "account": "account1"}]
    a = env.execute()
    env.broker.external = []
    env.broker.fill(a["order_number"], 1)
    r = env.reconcile()
    assert "20261120" not in r["history_days"]
    assert (r["verdict"], env.lock()["state"]) == ("matched", "MATCHED")
