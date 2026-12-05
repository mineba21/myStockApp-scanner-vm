"""Scanner 매수 ↔ account1 자동손절의 교차 선점 (docs/auto_stop_sell.md "반대 방향 경쟁").

B안: 손절 트리거부터 청산 완료·미확정 해소까지 같은 account1·종목의 Scanner 매수를 막는다.
모든 브로커는 가짜이며 임시 SQLite 저널만 쓴다. 실계좌·운영 DB 호출 없음.
이 파일은 공개 API(ScannerBuyOrders, 환경변수)만 사용해 수정 전 코드에서도 실행된다.
"""
from __future__ import annotations

import multiprocessing
import shutil
import sqlite3
import threading
import time
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace

import pytest

import trading.scanner_buy_orders as sbo
from tests.auto_stop_fakes import Clock, Engine, FakeBroker, Harness, ts
from trading.auto_stop.store import AutoStopStore
from trading.kiwoom_orders import OrderRejected
from trading.scanner_buy_orders import ScannerBuyBlocked, ScannerBuyOrders


# ── 대역 ───────────────────────────────────────────────────────
class ScanBroker:
    """Scanner 매수 어댑터 대역. buys 는 실제 매수 전송 호출 기록이다."""

    def __init__(self, *, price="100.00", exchange="ND", upper=None, log=None):
        self.price, self.exchange, self.upper, self.log = Decimal(price), exchange, upper, log
        self.buys, self.capacity_calls = [], []
        self.on_capacity = self.on_buy = None

    def quote(self, ticker):
        q = {"exchange": self.exchange, "price": self.price}
        if self.exchange == "KRX":
            q.update(upper_limit=self.upper, lower_limit=None)
        else:
            q["as_of"] = 1000.0
        return q

    def buy_capacity(self, ticker, exchange, price):
        self.capacity_calls.append(ticker)
        if self.on_capacity:
            hook, self.on_capacity = self.on_capacity, None
            hook()
        return {"max_quantity_with_reserve": 50, "broker_orderable_cash": "9999.00", "reserve_bps": "150"}

    def buy(self, ticker, exchange, quantity, price):
        if self.on_buy:
            hook, self.on_buy = self.on_buy, None
            hook()
        self.buys.append((ticker, quantity))
        if self.log:
            with open(self.log, "a") as f:
                f.write(f"BUY {ticker}\n")
        return {"order_number": "777"}

    def lookup(self, intent):
        return None


class SClock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


def us(ticker="T", **kw):
    return dict(id=7, market="US", ticker=ticker, name=ticker, stop_loss=92.0, strict_filter_passed=True, **kw)


def kr(ticker="005930"):
    return dict(id=8, market="KR", ticker=ticker, name="삼성전자", stop_loss=65_000.0, strict_filter_passed=True)


def scanner_for(path):
    brokers = {"US": ScanBroker(), "KR": ScanBroker(price="70000", exchange="KRX", upper=Decimal("91000"))}
    svc = ScannerBuyOrders(path, lambda m: brokers[m], clock=SClock(), preview_ttl=10**9)
    return svc, brokers


@pytest.fixture
def x(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch)                    # AUTO_STOP_US_MODE=LIVE, 저널 Migration 적용
    svc, brokers = scanner_for(h.st.journal_path)
    return SimpleNamespace(h=h, svc=svc, us=brokers["US"], kr=brokers["KR"], tmp=tmp_path, mp=monkeypatch)


def prep(x, ticker="T"):
    return x.svc.prepare(us(ticker), 1, 101.5)["id"]


def trigger(h, price="44.00"):
    h.broker.price = Decimal(price)
    h.tick()


def assert_execute_blocked(x, oid, *, contains=None):
    with pytest.raises(ScannerBuyBlocked) as e:
        x.svc.execute(oid, x.svc.status(oid)["ticker"])
    assert x.us.buys == [], "차단된 Scanner 매수는 브로커 호출 0회여야 한다"
    assert x.svc.status(oid)["state"] in ("BLOCKED", "PREPARED")
    if contains:
        assert contains in str(e.value)
    return str(e.value)


def assert_prepare_blocked(x, ticker="T"):
    with pytest.raises(ScannerBuyBlocked):
        x.svc.prepare(us(ticker), 1, 101.5)


def assert_execute_allowed(x, oid):
    row = x.svc.execute(oid, x.svc.status(oid)["ticker"])
    assert row["state"] == "SUBMITTED" and len(x.us.buys) == 1


def sql(path, statement, args=()):
    db = sqlite3.connect(path)
    db.execute(statement, args)
    db.commit()
    db.close()


# ── 1. 선점 순서 ───────────────────────────────────────────────
def test_scanner_first_then_auto_stop_sell_is_held(x):
    oid = prep(x)
    assert_execute_allowed(x, oid)
    x.h.add()
    trigger(x.h)
    assert x.h.broker.sells == []                         # 정방향 확인(기존): 매도 0회


def test_auto_stop_sell_first_then_scanner_execute_blocked(x):
    oid = prep(x)                                         # 미리보기는 자동손절 이전에 만들어 둠
    pid = x.h.add()
    trigger(x.h)
    assert len(x.h.broker.sells) == 1 and x.h.orders()[0]["state"] == "SUBMITTED"
    msg = assert_execute_blocked(x, oid)
    ev = x.h.event(pid)
    assert f"청산 이벤트 {ev['id']}" in msg and "account1" in msg and "T" in msg
    assert x.svc.status(oid)["state"] == "BLOCKED"
    block = x.svc.status(oid)["details"]["auto_stop_block"]
    assert block["event_id"] == ev["id"] and block["event_state"] == "OPEN"
    assert block["account_profile"] == "account1" and block["ticker"] == "T"


def test_scanner_runs_while_auto_stop_sending_waits_for_broker(x):
    oid = prep(x)
    x.h.add()
    seen = {}
    original = x.h.broker.sell

    def sell_with_scanner_in_between(*a, **k):
        # 자동손절이 SENDING 을 커밋했고 브로커 응답을 기다리는 동안 Scanner 가 실행된다.
        seen["auto_stop_state"] = [o["state"] for o in x.h.store.orders()]
        try:
            x.svc.execute(oid, "T")
        except ScannerBuyBlocked as exc:
            seen["blocked"] = str(exc)
        return original(*a, **k)

    x.h.broker.sell = sell_with_scanner_in_between
    trigger(x.h)
    assert seen["auto_stop_state"] == ["SENDING"]
    assert "blocked" in seen and x.us.buys == []
    assert len(x.h.broker.sells) == 1


def test_auto_stop_runs_while_scanner_waits_for_capacity_and_broker(x):
    """반대 순서 강제: Scanner 가 SENDING 을 선점한 뒤(사전 수량 확인·매수 응답 대기 중) 자동손절이 실행된다."""
    oid = prep(x)
    x.h.add()
    x.h.broker.price = Decimal("44.00")
    x.us.on_capacity = lambda: x.h.tick()
    x.us.on_buy = lambda: x.h.tick()
    assert_execute_allowed(x, oid)
    assert x.h.broker.sells == []                         # 매도 0회 (Scanner 미확정)


def _race_once(base, template, i, monkeypatch):
    path = str(base / f"race{i}.sqlite")
    shutil.copy(template, path)
    monkeypatch.setenv("SCANNER_ORDER_JOURNAL_PATH", path)
    h_clock = Clock()
    st = replace(_BASE_SETTINGS, journal_path=path)
    store = AutoStopStore(path)
    broker = FakeBroker(h_clock, price="44.00")
    engine = Engine(store, lambda mode: broker, settings=st, settings_loader=lambda: st, clock=h_clock,
                    owner=f"w{i}", notifier=lambda sev, text: True)
    svc, brokers = scanner_for(path)
    oid = svc.prepare(us(), 1, 101.5)["id"]
    store.insert_position(h_clock(), mode="LIVE", ticker="T", exchange="ND", source="MANUAL_LINK", scan_result_id=1,
                          signal_snapshot={}, stop_price=Decimal("45.00"), qty=10, broker_qty=10, avg_cost="60",
                          max_active=20)
    return path, svc, brokers["US"], engine, broker, oid


_BASE_SETTINGS = None


@pytest.fixture
def race_env(tmp_path, monkeypatch):
    global _BASE_SETTINGS
    h = Harness(tmp_path, monkeypatch)
    _BASE_SETTINGS = h.st
    return tmp_path, h.st.journal_path, monkeypatch


def test_concurrent_start_threads_never_send_both(race_env):
    base, template, mp = race_env
    outcomes = {}
    for i in range(120):
        _, svc, sbroker, engine, abroker, oid = _race_once(base, template, i, mp)
        barrier = threading.Barrier(2)

        def scan():
            barrier.wait()
            try:
                svc.execute(oid, "T")
            except ScannerBuyBlocked:
                pass

        def stop():
            barrier.wait()
            engine.tick()

        ts_ = [threading.Thread(target=scan), threading.Thread(target=stop)]
        for t in ts_:
            t.start()
        for t in ts_:
            t.join(60)
        key = (len(sbroker.buys), len(abroker.sells))
        outcomes[key] = outcomes.get(key, 0) + 1
        assert key in ((1, 0), (0, 1)), f"반복 {i}: 매수 {key[0]}회·매도 {key[1]}회 (둘 다 전송 금지)"
    print("thread race outcomes (buys, sells):", outcomes)


def _proc_scan(svc, oid, barrier, delay):
    barrier.wait()
    time.sleep(delay)                                     # 시작 지연을 바꿔 가며 양쪽 선점 순서를 모두 만든다
    try:
        svc.execute(oid, "T")
    except ScannerBuyBlocked:
        pass


def _proc_stop(engine, barrier):
    barrier.wait()
    engine.tick()


def test_concurrent_start_separate_processes_never_send_both(race_env):
    base, template, mp = race_env
    ctx = multiprocessing.get_context("fork")
    outcomes = {}
    for i in range(40):
        path, svc, sbroker, engine, abroker, oid = _race_once(base, template, i, mp)
        barrier = ctx.Barrier(2)
        ps = [ctx.Process(target=_proc_scan, args=(svc, oid, barrier, (i % 10) * 0.004)),
              ctx.Process(target=_proc_stop, args=(engine, barrier))]
        for p in ps:
            p.start()
        for p in ps:
            p.join(60)
            assert p.exitcode == 0
        db = sqlite3.connect(path)
        buys = db.execute("SELECT COUNT(*) FROM scanner_buy_orders WHERE state='SUBMITTED'").fetchone()[0]
        sells = db.execute("SELECT COUNT(*) FROM auto_stop_orders WHERE mode='LIVE' AND state='SUBMITTED'"
                           ).fetchone()[0]
        db.close()
        key = (buys, sells)
        outcomes[key] = outcomes.get(key, 0) + 1
        assert key in ((1, 0), (0, 1)), f"반복 {i}: 매수 {buys}건·매도 {sells}건 (둘 다 전송 금지)"
    print("process race outcomes (buys, sells):", outcomes)


# ── 2. 청산 기간 전체 차단 (B안) ─────────────────────────────────
def test_trigger_before_first_order_blocks(x):
    oid = prep(x)
    x.mp.setenv("ACCOUNT1_ORDER_ENABLED", "false")       # 트리거는 났지만 매도 전송은 아직
    pid = x.h.add()
    trigger(x.h)
    assert x.h.event(pid)["state"] == "OPEN" and x.h.broker.sells == [] and x.h.orders() == []
    assert x.h.pos(pid)["state"] == "EXITING"
    assert_execute_blocked(x, oid, contains="OPEN")
    assert_prepare_blocked(x)


def test_partial_fill_and_cancel_in_progress_block(x):
    oid1, oid2 = prep(x), prep(x)
    x.h.add()
    trigger(x.h)
    x.h.broker.fill("1000", 4)
    x.h.tick()
    assert x.h.orders()[0]["state"] == "PARTIAL_FILLED"
    assert_execute_blocked(x, oid1)
    x.h.clock.advance(301)
    x.h.tick()
    assert x.h.orders()[0]["state"] == "CANCEL_PENDING"
    assert_execute_blocked(x, oid2)


def test_replace_waiting_blocks(x):
    oid = prep(x)
    pid = x.h.add()
    trigger(x.h)
    x.h.broker.fill("1000", 4)
    x.h.tick()
    x.h.clock.advance(301)
    x.h.tick()
    x.h.store.set_kill_switch(x.h.clock(), True, actor="test", reason="재주문 대기 유도")
    x.h.broker.fill("1000", 4, state="CANCELLED")
    x.h.tick()
    o = x.h.orders()
    assert [r["state"] for r in o] == ["CANCELLED"] and len(x.h.broker.sells) == 1
    ev = x.h.event(pid)
    assert ev["state"] == "OPEN" and ev["next_order_kind"] == "REPLACE"
    assert_execute_blocked(x, oid)


def test_carry_over_blocks(x):
    oid = prep(x)
    pid = x.h.add()
    x.h.clock.set(ts(2026, 11, 23, 15, 56))
    trigger(x.h)
    assert x.h.event(pid)["state"] == "CARRY_OVER" and x.h.broker.sells == []
    assert_execute_blocked(x, oid, contains="CARRY_OVER")


def test_needs_review_blocks(x):
    oid = prep(x)
    pid = x.h.add()
    x.h.broker.sell_exc = OrderRejected("[1: 거부]")
    trigger(x.h)
    assert x.h.event(pid)["state"] == "NEEDS_REVIEW"
    assert_execute_blocked(x, oid, contains="NEEDS_REVIEW")


def test_exiting_position_alone_blocks(x):
    """이벤트가 끝난 것으로 보이더라도 포지션이 EXITING 이면 막는다."""
    oid = prep(x)
    pid = x.h.add()
    x.mp.setenv("ACCOUNT1_ORDER_ENABLED", "false")
    trigger(x.h)
    sql(x.h.st.journal_path, "UPDATE auto_stop_exit_events SET state='DONE' WHERE position_id=?", (pid,))
    assert x.h.pos(pid)["state"] == "EXITING"
    assert_execute_blocked(x, oid, contains="EXITING")


def test_completed_exit_allows_new_buy(x):
    pid = x.h.add()
    trigger(x.h)
    x.h.broker.fill("1000", 10)
    x.h.tick()
    assert x.h.pos(pid)["state"] == "SOLD" and x.h.event(pid)["state"] == "DONE"
    assert_execute_allowed(x, prep(x))


def test_completed_exit_with_unresolved_order_still_blocks(x):
    pid = x.h.add()
    trigger(x.h)
    x.h.broker.fill("1000", 10)
    x.h.tick()
    assert x.h.pos(pid)["state"] == "SOLD"
    # 청산 완료 후에도 같은 이벤트의 다른 주문이 미확정(UNKNOWN)으로 남아 있는 경우
    ev = x.h.event(pid)
    sql(x.h.st.journal_path,
        "INSERT INTO auto_stop_orders(exit_event_id,mode,account_profile,attempt_no,kind,ticker,exchange,ref_price,"
        "ref_source,limit_price,requested_qty,remaining_order_qty,state,created_at,updated_at)"
        " VALUES(?,'LIVE','account1',9,'REPLACE','T','ND','44','CUR','43.78',1,1,'UNKNOWN',1,1)", (ev["id"],))
    with pytest.raises(ScannerBuyBlocked):
        x.svc.prepare(us(), 1, 101.5)
    oid = _prepare_bypassing_precheck(x)
    assert_execute_blocked(x, oid, contains="UNKNOWN")


def test_completed_exit_with_open_replace_waiting_record_still_blocks(x):
    pid = x.h.add()
    trigger(x.h)
    x.h.broker.fill("1000", 10)
    x.h.tick()
    ev = x.h.event(pid)
    x.h.store.runtime_set(f"replace_waiting:{ev['id']}", {"since": 1, "at": 1, "reason": "test", "ticker": "T",
                                                          "remaining": 1}, x.h.clock())
    oid = _prepare_bypassing_precheck(x)
    assert_execute_blocked(x, oid, contains="replace_waiting")


def _prepare_bypassing_precheck(x):
    """미리보기 이후에 상태가 생긴 경우를 재현하려고 PREPARED 행을 직접 넣는다 (최종 선점 게이트만 검사)."""
    import json
    import uuid
    oid = uuid.uuid4().hex
    sql(x.h.st.journal_path,
        "INSERT INTO scanner_buy_orders (id, account_profile, market, currency, scan_result_id, ticker, name,"
        " exchange, quantity, price, state, created_at, expires_at, updated_at, details)"
        " VALUES (?, 'account1', 'US', 'USD', 7, 'T', 'T', 'ND', 1, '101.50', 'PREPARED', 1000, 1e12, 1000, ?)",
        (oid, json.dumps({})))
    return oid


def test_shadow_only_activity_does_not_block(x):
    oid = prep(x)
    pos = x.h.store.position(x.h.add(mode="SHADOW"))
    eid = x.h.store.create_event(x.h.clock(), pos, state="OPEN", trigger_price=Decimal("44"), trigger_as_of=None,
                                 session_date="2026-11-23")
    sql(x.h.st.journal_path,
        "INSERT INTO auto_stop_orders(exit_event_id,mode,account_profile,attempt_no,kind,ticker,exchange,ref_price,"
        "ref_source,limit_price,requested_qty,remaining_order_qty,state,created_at,updated_at)"
        " VALUES(?,'SHADOW','account1',0,'ORIGINAL','T','ND','44','CUR','43.78',10,10,'SUBMITTED',1,1)", (eid,))
    assert x.h.store.position(pos["id"])["state"] == "EXITING"
    assert_execute_allowed(x, oid)


def test_other_ticker_and_account4_are_not_affected(x):
    oid_u = prep(x, "U")
    oid_kr = x.svc.prepare(kr(), 1, 70000)["id"]
    x.h.add()
    trigger(x.h)                                          # T 청산 진행 중
    assert_execute_allowed(x, oid_u)
    assert x.svc.execute(oid_kr, "005930")["state"] == "SUBMITTED" and len(x.kr.buys) == 1


def test_account4_unaffected_even_when_auto_stop_tables_unreadable(x):
    oid_kr = x.svc.prepare(kr(), 1, 70000)["id"]
    sql(x.h.st.journal_path, "ALTER TABLE auto_stop_orders RENAME COLUMN ticker TO tk")
    assert x.svc.execute(oid_kr, "005930")["state"] == "SUBMITTED"


# ── 3. 스키마·저널 이상 ─────────────────────────────────────────
@pytest.mark.parametrize("mode", ["OFF", "SHADOW"])
def test_pre_migration_journal_without_tables_allows_when_live_not_enabled(tmp_path, monkeypatch, mode):
    monkeypatch.setenv("AUTO_STOP_US_MODE", mode)
    svc, brokers = scanner_for(tmp_path / "plain.sqlite")
    oid = svc.prepare(us(), 1, 101.5)["id"]
    assert svc.execute(oid, "T")["state"] == "SUBMITTED" and len(brokers["US"].buys) == 1


def test_live_enabled_without_auto_stop_tables_blocks(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTO_STOP_US_MODE", "OFF")
    svc, brokers = scanner_for(tmp_path / "plain.sqlite")
    oid = svc.prepare(us(), 1, 101.5)["id"]
    monkeypatch.setenv("AUTO_STOP_US_MODE", "LIVE")
    with pytest.raises(ScannerBuyBlocked):
        svc.execute(oid, "T")
    with pytest.raises(ScannerBuyBlocked):
        svc.prepare(us(), 1, 101.5)
    assert brokers["US"].buys == []


def test_partial_auto_stop_schema_blocks(x):
    oid = prep(x)
    sql(x.h.st.journal_path, "DROP TABLE auto_stop_fill_ledger")
    sql(x.h.st.journal_path, "DROP TABLE auto_stop_orders")
    assert_execute_blocked(x, oid)


def test_auto_stop_query_error_fails_closed(x):
    oid = prep(x)
    sql(x.h.st.journal_path, "ALTER TABLE auto_stop_orders RENAME COLUMN ticker TO tk")
    assert_execute_blocked(x, oid)


def test_auto_stop_object_not_a_table_fails_closed(x):
    oid = prep(x)
    db = sqlite3.connect(x.h.st.journal_path)
    db.execute("PRAGMA foreign_keys=OFF")
    db.execute("ALTER TABLE auto_stop_runtime RENAME TO auto_stop_runtime_real")
    db.execute("CREATE VIEW auto_stop_runtime AS SELECT * FROM auto_stop_runtime_real")
    db.commit()
    db.close()
    assert_execute_blocked(x, oid)


def test_journal_lock_error_blocks_without_sending(x):
    oid = prep(x)
    x.mp.setattr(sbo, "DB_TIMEOUT_SECONDS", 0.2, raising=False)
    holder = sqlite3.connect(x.h.st.journal_path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(ScannerBuyBlocked):
            x.svc.execute(oid, "T")
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert x.us.buys == [] and x.svc.status(oid)["state"] == "PREPARED"


def test_unresolved_exit_survives_restart(x):
    oid = prep(x)
    pid = x.h.add()
    x.mp.setenv("ACCOUNT1_ORDER_ENABLED", "false")
    trigger(x.h)
    # 프로세스 재시작: 저장소·엔진·Scanner 서비스를 새로 만든다 (상태는 저널에만 있음).
    x.h.store = AutoStopStore(x.h.st.journal_path)
    x.h.engine = x.h.new_engine("w2")
    x.svc, brokers = scanner_for(x.h.st.journal_path)
    x.us = brokers["US"]
    x.h.tick()
    assert x.h.event(pid)["state"] == "OPEN"
    assert_execute_blocked(x, oid)


# ── 4. API 응답·로그 ────────────────────────────────────────────
def test_api_returns_409_with_block_details_and_logs(x, monkeypatch, caplog):
    from fastapi import HTTPException

    from web import scanner_order_api as api
    oid = prep(x)
    pid = x.h.add()
    trigger(x.h)
    ev = x.h.event(pid)
    monkeypatch.setattr(api, "_service", lambda: x.svc)
    monkeypatch.setattr(api, "disabled_reason", lambda market: None)
    with caplog.at_level("WARNING", logger="trading.scanner_buy_orders"):
        with pytest.raises(HTTPException) as e:
            api.execute_buy(oid, api.BuyConfirmRequest(confirmation_ticker="T"))
    assert e.value.status_code == 409
    assert f"청산 이벤트 {ev['id']} (OPEN)" in e.value.detail and "account1" in e.value.detail
    assert x.us.buys == []
    view = api.buy_status(oid)
    assert view["state"] == "BLOCKED" and view["details"]["auto_stop_block"]["event_id"] == ev["id"]
    log = " ".join(r.getMessage() for r in caplog.records)
    assert f"event_id={ev['id']}" in log and "account=account1" in log and "ticker=T" in log


# ── 5. 리뷰 반영 (PR #17 1차 리뷰) ─────────────────────────────
def test_preview_expiring_while_waiting_for_journal_lock_is_never_sent(x):
    """P1: 잠금 대기 중 미리보기 유효기간이 지나면, 잠금을 얻은 뒤의 시각으로 판단해 전송하지 않는다."""
    svc, brokers = scanner_for(x.h.st.journal_path)
    svc.preview_ttl = 120
    oid = svc.prepare(us(), 1, 101.5)["id"]
    capacity_before = len(brokers["US"].capacity_calls)    # 미리보기 때의 수량 조회
    holder = sqlite3.connect(x.h.st.journal_path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    result = {}

    def run():
        try:
            result["row"] = svc.execute(oid, "T")
        except ScannerBuyBlocked as exc:
            result["blocked"] = str(exc)

    t = threading.Thread(target=run)
    t.start()
    time.sleep(0.5)                                       # execute 가 시각을 읽고 잠금을 기다리는 중
    svc.clock.now += 121                                  # 대기 중 미리보기 만료
    holder.execute("ROLLBACK")
    holder.close()
    t.join(30)
    assert brokers["US"].buys == [] and len(brokers["US"].capacity_calls) == capacity_before
    assert "만료" in result.get("blocked", "") and svc.status(oid)["state"] == "PREPARED"


def test_released_wait_record_does_not_block_after_completed_exit(x):
    """P2: 대기 기록 생성 → 해제(JSON null) → 전량 체결 → 같은 종목 재매수 허용."""
    pid = x.h.add()
    x.mp.setenv("ACCOUNT1_ORDER_ENABLED", "false")
    trigger(x.h)                                          # 매도 보류 → order_block 대기 기록
    ev = x.h.event(pid)
    key = f"order_block:{ev['id']}"
    assert (x.h.store.runtime_get(key) or {}).get("reason")
    x.mp.setenv("ACCOUNT1_ORDER_ENABLED", "true")
    x.h.tick()                                            # 전송 허용 → 대기 기록 해제
    assert len(x.h.broker.sells) == 1
    db = sqlite3.connect(x.h.st.journal_path)
    raw = db.execute("SELECT value FROM auto_stop_runtime WHERE key=?", (key,)).fetchone()
    db.close()
    assert raw is not None and raw[0] == "null"           # 저장소는 해제된 기록을 JSON null 로 보존
    x.h.broker.fill("1000", 10)
    x.h.tick()
    assert x.h.pos(pid)["state"] == "SOLD" and x.h.event(pid)["state"] == "DONE"
    assert_execute_allowed(x, prep(x))


@pytest.mark.parametrize("value", ['{"status": "waiting"}', '{"since": 1}', '{"status": "result_unknown"}'])
def test_open_wait_record_still_blocks_after_completed_exit(x, value):
    pid = x.h.add()
    trigger(x.h)
    x.h.broker.fill("1000", 10)
    x.h.tick()
    ev = x.h.event(pid)
    sql(x.h.st.journal_path, "INSERT OR REPLACE INTO auto_stop_runtime(key,value,updated_at) VALUES(?,?,1)",
        (f"order_block:{ev['id']}", value))
    assert_execute_blocked(x, _prepare_bypassing_precheck(x), contains="order_block")


@pytest.mark.parametrize("value", ["{not json", "[1, 2]", '"text"'])
def test_unparseable_wait_record_fails_closed(x, value):
    pid = x.h.add()
    trigger(x.h)
    x.h.broker.fill("1000", 10)
    x.h.tick()
    ev = x.h.event(pid)
    sql(x.h.st.journal_path, "INSERT OR REPLACE INTO auto_stop_runtime(key,value,updated_at) VALUES(?,?,1)",
        (f"replace_waiting:{ev['id']}", value))
    assert_execute_blocked(x, _prepare_bypassing_precheck(x), contains="auto_stop_journal_unreadable")
