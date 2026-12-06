"""UST20001_SELL 1주 실매도 검증 스크립트 (trading/auto_stop/sell_verify.py). 모의 브로커만, 네트워크·실주문 없음."""
from __future__ import annotations

import os
import stat
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace

import pytest

from tests.auto_stop_fakes import FakeBroker, Clock, migrated_journal, settings as make_settings, ts
from trading.auto_stop import sell_verify as V
from trading.auto_stop.brokers import LiveStopSellBroker
from trading.auto_stop.store import AutoStopStore, ScannerJournalUnreadable
from trading.kiwoom_orders import KiwoomOrderClient, OrderRejected, OrderUnknown
from trading.kiwoom_readonly import REAL_BASE_URL, KiwoomError

SWITCHES = {"KIWOOM_WEB_ENABLED": "true", "KIWOOM_TRADING_ENABLED": "true", "ACCOUNT1_ORDER_ENABLED": "true"}


class Env:
    def __init__(self, tmp_path, monkeypatch, *, switches=True):
        for k, v in SWITCHES.items():
            if switches:
                monkeypatch.setenv(k, v)
            else:
                monkeypatch.delenv(k, raising=False)
        self.clock = Clock()
        self.st = replace(make_settings(tmp_path), mode="OFF")
        migrated_journal(self.st.journal_path)
        self.store = AutoStopStore(self.st.journal_path)
        self.journal = V.VerifyJournal(V.default_journal_path(self.st.journal_path),
                                       operational_path=self.st.journal_path)
        self.broker = FakeBroker(self.clock, price="50.00", qty=3)
        self.broker.orders = object()          # 주문 가능한 브로커 표시 (실제 주문 객체 아님)

    def preflight(self, ticker="T"):
        return V.preflight(broker=self.broker, store=self.store, journal=self.journal, settings=self.st,
                           ticker=ticker, now=self.clock)

    def execute(self, ticker="T", price="49.75", approval=None):
        return V.execute(broker=self.broker, store=self.store, journal=self.journal, settings=self.st,
                         ticker=ticker, price=price, approval=approval or V.approval_text(ticker, price),
                         now=self.clock)

    def reconcile(self, **kw):
        return V.reconcile(broker=self.broker, journal=self.journal, now=self.clock, **kw)


@pytest.fixture
def env(tmp_path, monkeypatch):
    return Env(tmp_path, monkeypatch)


# ── 사전 점검 ──────────────────────────────────────────────────────
def test_preflight_plans_one_share_limit_without_side_effects(env):
    plan = env.preflight()
    assert plan["qty"] == 1 and plan["account"] == "account1" and plan["exchange"] == "ND"
    assert plan["ref_price"] == "50.00" and plan["limit_price"] == "49.75"     # 50bps 슬리피지, 엔진과 같은 계산
    assert plan["approval"] == "SELL:T:1@49.75:account1"
    assert plan["held"] == 3 and plan["sellable"] == 3
    assert env.broker.sells == [] and env.journal.attempts() == []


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


def _stub_store(**kw):
    base = dict(positions=lambda states=None: [], orders=lambda states=None: [],
                scanner_buy_in_flight=lambda t: False)
    base.update(kw)
    return SimpleNamespace(**base)


def test_unresolved_auto_stop_order_refused(env):
    env.store = _stub_store(orders=lambda states=None: [{"id": 7, "ticker": "T", "state": "UNKNOWN"}])
    with pytest.raises(V.VerifyRefused, match="미확정 주문"):
        env.preflight()


def test_scanner_in_flight_or_unreadable_refused(env):
    env.store = _stub_store(scanner_buy_in_flight=lambda t: True)
    with pytest.raises(V.VerifyRefused, match="Scanner 미확정"):
        env.preflight()

    def boom(t):
        raise ScannerJournalUnreadable("열 누락")
    env.store = _stub_store(scanner_buy_in_flight=boom)
    with pytest.raises(V.VerifyRefused, match="Scanner 저널"):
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
    env.broker.holding["T"]["sellable"] = 0                # 미체결 매도 등으로 매도가능 0
    with pytest.raises(V.VerifyRefused, match="매도가능 0주"):
        env.preflight()
    env.broker.holding = {}
    with pytest.raises(V.VerifyRefused, match="잔고에 없습니다"):
        env.preflight()


def test_external_open_order_refused(env):
    env.broker.external = [{"order_number": "555", "ticker": "T", "side": "SELL", "state": "OPEN",
                            "quantity": 1, "ordered_at": env.clock()}]
    with pytest.raises(V.VerifyRefused, match="미체결"):
        env.preflight()


def test_invalid_or_inconsistent_quote_refused(env):
    env.broker.quote_age = 600                              # 120초 초과
    with pytest.raises(V.VerifyRefused, match="stale"):
        env.preflight()
    env.broker.quote_age = 30
    env.broker.quotes = ["50.00", "60.00"]                  # 확정 응답과 재조회가 다름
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


# ── 실행 ───────────────────────────────────────────────────────────
def test_execute_records_sending_before_single_send(env):
    seen = []
    original = env.broker.sell

    def sell(ticker, exchange, qty, price):
        seen.append([a["state"] for a in env.journal.attempts()])     # 전송 시점에 이미 커밋된 기록
        return original(ticker, exchange, qty, price)
    env.broker.sell = sell
    a = env.execute()
    assert seen == [["SENDING"]]
    assert env.broker.sells == [{"ticker": "T", "qty": 1, "price": Decimal("49.75"), "number": "1000"}]
    assert a["state"] == "SUBMITTED" and a["order_number"] == "1000" and a["qty"] == 1
    assert a["account_profile"] == "account1" and a["approval"] == "SELL:T:1@49.75:account1"
    path = V.evidence_path(env.journal, a["id"])
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(env.journal.path).st_mode) == 0o600


@pytest.mark.parametrize("approval", ["SELL:T:2@49.75:account1", "SELL:T:1@49.70:account1",
                                      "SELL:T:1@49.75:account2", "SELL:X:1@49.75:account1", "yes"])
def test_approval_must_match_exactly(env, approval):
    with pytest.raises(V.VerifyRefused, match="승인 문자열"):
        env.execute(approval=approval)
    assert env.broker.sells == [] and env.journal.attempts() == []


def test_order_switches_required(tmp_path, monkeypatch):
    e = Env(tmp_path, monkeypatch, switches=False)
    with pytest.raises(V.VerifyRefused, match="KIWOOM_WEB_ENABLED"):
        e.execute()
    monkeypatch.setenv("KIWOOM_WEB_ENABLED", "true")
    monkeypatch.setenv("KIWOOM_TRADING_ENABLED", "true")
    with pytest.raises(V.VerifyRefused, match="ACCOUNT1_ORDER_ENABLED"):
        e.execute()
    assert e.broker.sells == [] and e.journal.attempts() == []


def test_read_only_broker_refused(env):
    env.broker.orders = None
    with pytest.raises(V.VerifyRefused, match="조회 전용"):
        env.execute()


def test_price_drift_since_approval_refused(env):
    with pytest.raises(V.VerifyRefused, match="기준가"):
        env.execute(price="50.10")                          # 현재 기준가보다 높으면 체결 검증 불가
    with pytest.raises(V.VerifyRefused, match="1%"):
        env.execute(price="48.00")                          # 계산 지정가 49.75 와 1% 초과 차이
    env.broker.price = Decimal("52.00")                     # 승인 후 시세 변동
    with pytest.raises(V.VerifyRefused, match="1%"):
        env.execute(price="49.75")
    assert env.broker.sells == [] and env.journal.attempts() == []


def test_execute_reruns_preflight(env):
    env.broker.holding["T"]["sellable"] = 0
    with pytest.raises(V.VerifyRefused, match="매도가능"):
        env.execute()
    assert env.journal.attempts() == []


@pytest.mark.parametrize("exc,state", [
    (OrderUnknown("timeout"), "UNKNOWN"),
    (RuntimeError("boom"), "UNKNOWN"),
    (OrderRejected("[8030] 거부"), "REJECTED"),
    (KiwoomError("입력 검증"), "NOT_SENT"),
])
def test_send_failures_are_never_retried(env, exc, state):
    calls = []

    def sell(*a):
        calls.append(a)
        raise exc
    env.broker.sell = sell
    a = env.execute()
    assert a["state"] == state and len(calls) == 1
    if state == "UNKNOWN":
        with pytest.raises(V.VerifyRefused, match="UNKNOWN"):
            env.execute()
        assert len(calls) == 1


def test_missing_order_number_is_unknown(env):
    env.broker.sell = lambda *a: {"order_number": ""}
    assert env.execute()["state"] == "UNKNOWN"


def test_definitive_failures_allow_new_approved_attempt_up_to_limit(env):
    env.broker.sell = lambda *a: (_ for _ in ()).throw(OrderRejected("거부"))
    for _ in range(V.MAX_ATTEMPTS):
        assert env.execute()["state"] == "REJECTED"
    with pytest.raises(V.VerifyRefused, match="한도"):
        env.execute()


def test_submitted_attempt_blocks_duplicate_execution(env):
    env.execute()
    with pytest.raises(V.VerifyRefused, match="SUBMITTED"):
        env.execute()
    with pytest.raises(V.VerifyRefused, match="SUBMITTED"):
        env.preflight()
    assert len(env.broker.sells) == 1


def test_claim_rechecks_inside_write_transaction(env):
    """다른 프로세스가 사전 점검 이후 먼저 선점하면 두 번째 선점은 같은 트랜잭션에서 거부된다."""
    other = V.VerifyJournal(env.journal.path)
    other.claim(env.clock(), ticker="T", exchange="ND", price="49.75", approval="x", preflight={})
    with pytest.raises(V.VerifyRefused, match="SENDING"):
        env.journal.claim(env.clock(), ticker="T", exchange="ND", price="49.75", approval="x", preflight={})


def test_verify_journal_must_differ_from_operational_journal(env):
    with pytest.raises(V.VerifyRefused, match="다른 파일"):
        V.VerifyJournal(env.st.journal_path, operational_path=env.st.journal_path)


def test_operational_journal_untouched(env):
    before = env.store.positions(), env.store.orders()
    env.execute()
    assert (env.store.positions(), env.store.orders()) == before


# ── 대조 ───────────────────────────────────────────────────────────
def test_reconcile_open_order_keeps_state_and_never_cancels(env):
    a = env.execute()
    r = env.reconcile()
    assert r["verdict"] == "open" and env.journal.attempt(a["id"])["state"] == "SUBMITTED"
    assert env.broker.cancels == []


def test_reconcile_fill_and_balance_verifies_and_blocks_rerun(env):
    a = env.execute()
    env.broker.fill(a["order_number"], 1)
    r = env.reconcile()
    assert r["verdict"] == "verified"
    assert r["balance"] == {"before": 3, "after": 2, "expected_after": 2}
    final = env.journal.attempt(a["id"])
    assert final["state"] == "VERIFIED" and "verified" in final["details"] and "fill" in final["details"]
    with pytest.raises(V.VerifyRefused, match="이미 완료"):
        env.execute()
    assert "검증 플래그" in r["contract_flag"]
    assert stat.S_IMODE(os.stat(V.evidence_path(env.journal, a["id"])).st_mode) == 0o600


def test_reconcile_fill_with_balance_mismatch_is_not_verified(env):
    a = env.execute()
    env.broker.fill(a["order_number"], 1)
    env.broker.holding["T"]["qty"] = 3                      # 잔고 미반영·다른 거래
    r = env.reconcile()
    assert r["verdict"] == "balance_mismatch" and env.journal.attempt(a["id"])["state"] == "FILLED"
    with pytest.raises(V.VerifyRefused, match="FILLED"):
        env.execute()
    env.broker.holding["T"]["qty"] = 2
    assert env.reconcile()["verdict"] == "verified"


def test_reconcile_cancelled_unfilled_allows_new_attempt(env):
    a = env.execute()
    env.broker.rows[a["order_number"]].update(state="CANCELLED", remaining_quantity=0)
    assert env.reconcile()["verdict"] == "cancelled_unfilled"
    assert env.journal.attempt(a["id"])["state"] == "CANCELLED"
    assert env.execute()["state"] == "SUBMITTED"


def test_reconcile_unmatched_and_unexpected_states(env):
    a = env.execute()
    env.broker.rows.clear()
    assert env.reconcile()["verdict"] == "unmatched"
    assert env.journal.attempt(a["id"])["state"] == "SUBMITTED"
    env.broker.rows[a["order_number"]] = {"order_number": a["order_number"], "state": "MODIFIED",
                                          "filled_quantity": 0, "remaining_quantity": 1}
    assert env.reconcile()["verdict"] == "review"
    assert env.journal.attempt(a["id"])["state"] == "REVIEW"
    with pytest.raises(V.VerifyRefused, match="REVIEW"):
        env.execute()


def test_reconcile_unknown_lists_candidates_without_adopting(env):
    env.broker.sell = lambda *a: (_ for _ in ()).throw(OrderUnknown("timeout"))
    a = env.execute()
    env.broker.external = [{"order_number": "777", "ticker": "T", "side": "SELL", "quantity": 1,
                            "state": "FILLED", "ordered_at": env.clock()}]
    r = env.reconcile()
    assert r["verdict"] == "manual_review" and [c["order_number"] for c in r["candidates"]] == ["777"]
    assert env.journal.attempt(a["id"])["state"] == "UNKNOWN"


def test_reconcile_status_uses_intent_identity(env):
    a = env.execute()
    seen = []
    env.broker.status = lambda order: seen.append(order) or None
    env.reconcile()
    assert seen[0]["order_number"] == a["order_number"] and seen[0]["ticker"] == "T"
    assert seen[0]["requested_qty"] == 1 and seen[0]["limit_price"] == "49.75"
    assert seen[0]["sent_at"] == a["sent_at"]


# ── 자동 손절과 같은 전송 경로 ────────────────────────────────────
def test_send_goes_through_live_broker_ust20001_limit_sell(env):
    posted = []
    orders = KiwoomOrderClient.__new__(KiwoomOrderClient)
    orders._post = lambda token, api_id, payload, **k: posted.append((api_id, payload, k)) or {"ord_no": "123"}
    cfg = SimpleNamespace(mode="real", base_url=REAL_BASE_URL, timeout_seconds=15)
    live = LiveStopSellBroker(cfg, client=SimpleNamespace(session=None), token="t", evidence=object(),
                              orders=orders, allow_orders=True)
    env.broker.sell = live.sell                             # 조회는 대역, 전송만 실제 어댑터 경로
    a = env.execute()
    assert a["state"] == "SUBMITTED" and a["order_number"] == "123"
    api_id, payload, k = posted[0]
    assert api_id == "ust20001" and len(posted) == 1
    assert payload == {"stex_tp": "ND", "stk_cd": "T", "ord_qty": "1", "ord_uv": "49.75", "trde_tp": "00"}


# ── CLI: 거부 가능한 조건은 토큰 발급·브로커 생성 전에 끝낸다 ───────────
@pytest.fixture
def cli(tmp_path, monkeypatch, env):
    from scripts import auto_stop_ust20001_verify as cli_mod
    monkeypatch.setenv("SCANNER_ORDER_JOURNAL_PATH", env.st.journal_path)
    built = []
    monkeypatch.setattr(cli_mod, "_broker", lambda allow_orders: built.append(allow_orders) or env.broker)
    return cli_mod, built


def test_cli_refuses_before_building_broker(cli, capsys):
    mod, built = cli
    assert mod.main(["preflight", "--ticker", "CINF"]) == 2
    assert mod.main(["execute", "--ticker", "T", "--price", "49.75", "--confirm", "SELL:T:1@49.70:account1"]) == 2
    assert built == []
    assert "거부" in capsys.readouterr().err


def test_cli_status_and_completed_verification_block(cli, env, capsys):
    mod, built = cli
    assert mod.main(["status"]) == 0
    a = env.execute()
    env.broker.fill(a["order_number"], 1)
    env.reconcile()
    assert mod.main(["execute", "--ticker", "T", "--price", "49.75",
                     "--confirm", "SELL:T:1@49.75:account1"]) == 2
    assert built == [] and "이미 완료" in capsys.readouterr().err
