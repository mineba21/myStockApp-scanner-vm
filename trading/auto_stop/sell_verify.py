"""UST20001_SELL 1주 실매도 계약 검증 (일회성). docs/auto_stop_sell.md "UST20001 1주 실매도 검증".

자동 손절 LIVE 와 같은 매도 경로(LiveStopSellBroker.sell → KiwoomOrderClient.sell_us_limit, ust20001)로 account1
미국 지정가 1주 매도를 한 번 보내고, 접수·체결·잔고 변화를 대조해 증거를 남긴다. 검증 플래그
(AUTO_STOP_US_VERIFIED_CONTRACTS)는 이 모듈이 바꾸지 않는다. 결과를 사람이 확인한 뒤 별도 승인으로 운영자가 추가한다.

안전 규칙
- 수량 1주 고정, account1 실계좌, 미국 지정가 매도만. 취소·정정·재주문 API 는 부르지 않는다.
- 자동 손절이 관리 중이거나(SHADOW 포함) 자동 손절·Scanner 미확정 주문이 있는 종목, CINF·EVRG 는 거부한다.
- 전송 직전에 같은 시점의 잔고(complete)·매도가능수량·외부 미체결·정규장·유효 시세를 다시 확인한다.
- 종목·수량·가격·계좌를 담은 승인 문자열이 정확히 일치해야 전송한다.
- 전송 전에 별도 검증 저널(SQLite)에 SENDING 을 커밋한다. 미종결·결과 불명·검증 완료 기록이 있으면 새 시도를 거부한다.
- 응답 불명(OrderUnknown·예외)은 UNKNOWN 으로 두고 재시도하지 않는다. 사람이 증권사 주문내역으로 확인한다.

검증 저널은 운영 자동 손절 저널(SCANNER_ORDER_JOURNAL_PATH)과 다른 파일이다. 운영 저널에는 DDL 도 쓰기도 하지 않는다
(관리 종목·미확정 주문 확인용 읽기만 한다).
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import tempfile
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation
from pathlib import Path

from trading.auto_stop.quotes import (MIN_AUTO_PRICE, QuoteUnavailable, consistent, limit_price, reference_price,
                                      validate_detail)
from trading.auto_stop.store import POSITION_LIVE_STATES, UNRESOLVED, ScannerJournalUnreadable
from trading.auto_stop.us_calendar import market_clock, ny_date
from trading.kiwoom_orders import OrderRejected, OrderUnknown
from trading.kiwoom_readonly import KiwoomError

CONTRACT = "UST20001_SELL"
ACCOUNT = "account1"
VERIFY_QTY = 1
EXCLUDED_TICKERS = frozenset({"CINF", "EVRG"})       # 사용자 지정: 관리 중 종목은 검증 대상에서 제외
PRICE_TOLERANCE_PCT = Decimal("1")                    # 승인 가격과 전송 직전 계산 지정가의 허용 차이
MAX_ATTEMPTS = 3
# 증권사에 살아 있는 주문이 없음이 확정된 종료 상태: 이것만 있을 때 새 승인으로 다시 시도할 수 있다.
RETRYABLE = ("NOT_SENT", "REJECTED", "CANCELLED")
STATES = ("SENDING", "SUBMITTED", "UNKNOWN", "REVIEW", "FILLED", "VERIFIED") + RETRYABLE
TICKER_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")
CENT = Decimal("0.01")

SCHEMA = """
CREATE TABLE IF NOT EXISTS ust20001_verify_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    contract TEXT NOT NULL CHECK (contract = 'UST20001_SELL'),
    account_profile TEXT NOT NULL CHECK (account_profile = 'account1'),
    ticker TEXT NOT NULL,
    exchange TEXT NOT NULL,
    qty INTEGER NOT NULL CHECK (qty = 1),
    limit_price TEXT NOT NULL,
    approval TEXT NOT NULL,
    state TEXT NOT NULL,
    order_number TEXT,
    order_date TEXT,
    created_at REAL NOT NULL,
    sent_at REAL,
    updated_at REAL NOT NULL,
    preflight TEXT NOT NULL,
    details TEXT NOT NULL DEFAULT '{}'
)
"""


class VerifyRefused(Exception):
    """검증 매도를 보내지 않는다 (사전 조건 불충족). 저널·증권사 상태는 바뀌지 않았다."""


def approval_text(ticker, price) -> str:
    return f"SELL:{ticker}:{VERIFY_QTY}@{_price(price)}:{ACCOUNT}"


def _price(value) -> str:
    try:
        d = Decimal(str(value))
    except InvalidOperation as exc:
        raise VerifyRefused(f"가격을 해석할 수 없습니다: {value!r}") from exc
    if not d.is_finite() or d <= 0 or d != d.quantize(CENT):
        raise VerifyRefused(f"가격은 0보다 크고 소수 둘째 자리까지여야 합니다: {value!r}")
    return str(d.quantize(CENT))


def _ticker(value) -> str:
    t = str(value or "").strip().upper()
    if not TICKER_RE.match(t):
        raise VerifyRefused(f"종목 코드 형식이 올바르지 않습니다: {value!r}")
    if t in EXCLUDED_TICKERS:
        raise VerifyRefused(f"{t}: 관리 중 종목이라 검증 대상에서 제외합니다 ({', '.join(sorted(EXCLUDED_TICKERS))}).")
    return t


check_ticker = _ticker


def default_journal_path(scanner_journal_path) -> Path:
    base = Path(scanner_journal_path).expanduser().resolve()
    return base.with_name("auto_stop_ust20001_verify.sqlite3")


class VerifyJournal:
    """검증 전용 SQLite. 운영 자동 손절 저널과 같은 파일이면 거부한다."""

    def __init__(self, path, *, operational_path=None):
        self.path = Path(path).expanduser().resolve()
        if operational_path and self.path == Path(operational_path).expanduser().resolve():
            raise VerifyRefused("검증 저널은 운영 자동 손절 저널과 다른 파일이어야 합니다.")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        with self.tx() as db:
            db.execute(SCHEMA)

    @contextmanager
    def tx(self):
        db = sqlite3.connect(str(self.path), timeout=15, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA synchronous=FULL")
        db.execute("BEGIN IMMEDIATE")
        try:
            yield db
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
        finally:
            db.close()

    def attempts(self) -> list[dict]:
        with self.tx() as db:
            return [_decode(r) for r in db.execute("SELECT * FROM ust20001_verify_attempts ORDER BY id")]

    def attempt(self, attempt_id) -> dict | None:
        with self.tx() as db:
            r = db.execute("SELECT * FROM ust20001_verify_attempts WHERE id=?", (attempt_id,)).fetchone()
            return _decode(r) if r else None

    @staticmethod
    def block_reason(rows) -> str | None:
        if any(r["state"] == "VERIFIED" for r in rows):
            return "UST20001_SELL 검증이 이미 완료되었습니다. 재실행하지 않습니다."
        live = [r for r in rows if r["state"] not in RETRYABLE]
        if live:
            r = live[-1]
            return (f"검증 시도 #{r['id']} ({r['ticker']}) 상태 {r['state']}: 종결되지 않았거나 결과가 불명이라 새 주문을 "
                    "보내지 않습니다. reconcile 로 대조하고, UNKNOWN 은 증권사 주문내역을 사람이 확인하세요.")
        if len(rows) >= MAX_ATTEMPTS:
            return f"검증 시도 한도 {MAX_ATTEMPTS}회를 모두 썼습니다."
        return None

    def claim(self, now, *, ticker, exchange, price, approval, preflight) -> int:
        """전송 전 기록. 같은 쓰기 트랜잭션에서 차단 조건을 다시 확인한다 (동시 실행 방지)."""
        with self.tx() as db:
            rows = [_decode(r) for r in db.execute("SELECT * FROM ust20001_verify_attempts ORDER BY id")]
            reason = self.block_reason(rows)
            if reason:
                raise VerifyRefused(reason)
            cur = db.execute(
                "INSERT INTO ust20001_verify_attempts(contract, account_profile, ticker, exchange, qty, limit_price, "
                "approval, state, created_at, sent_at, updated_at, preflight, details) "
                "VALUES(?,?,?,?,?,?,?,'SENDING',?,?,?,?,'{}')",
                (CONTRACT, ACCOUNT, ticker, exchange, VERIFY_QTY, price, approval, now, now, now,
                 json.dumps(preflight, default=str, ensure_ascii=False)))
            return int(cur.lastrowid)

    def transition(self, attempt_id, now, *, frm, to, evidence=None, **fields) -> bool:
        if to not in STATES:
            raise ValueError(to)
        with self.tx() as db:
            r = db.execute("SELECT * FROM ust20001_verify_attempts WHERE id=?", (attempt_id,)).fetchone()
            if r is None or r["state"] not in ((frm,) if isinstance(frm, str) else tuple(frm)):
                return False
            details = json.loads(r["details"] or "{}")
            for key, value in (evidence or []):
                details.setdefault(key, []).append({"at": now, **value} if isinstance(value, dict) else
                                                   {"at": now, "value": value})
            sets = ["state=?", "updated_at=?", "details=?"] + [f"{k}=?" for k in fields]
            args = [to, now, json.dumps(details, default=str, ensure_ascii=False)] + list(fields.values())
            db.execute(f"UPDATE ust20001_verify_attempts SET {', '.join(sets)} WHERE id=?", args + [attempt_id])
            return True

    def add_evidence(self, attempt_id, now, key, value) -> None:
        with self.tx() as db:
            r = db.execute("SELECT details FROM ust20001_verify_attempts WHERE id=?", (attempt_id,)).fetchone()
            details = json.loads(r["details"] or "{}")
            details.setdefault(key, []).append({"at": now, **value})
            db.execute("UPDATE ust20001_verify_attempts SET details=?, updated_at=? WHERE id=?",
                       (json.dumps(details, default=str, ensure_ascii=False), now, attempt_id))


def _decode(r) -> dict:
    d = dict(r)
    for k in ("preflight", "details"):
        d[k] = json.loads(d[k] or "{}")
    return d


def write_evidence(path, payload) -> Path:
    """증거 JSON (권한 600, 원자적 교체). 토큰·계좌번호는 넣지 않는다."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2, default=str)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    return path


def evidence_path(journal: VerifyJournal, attempt_id) -> Path:
    return journal.path.with_name(f"auto_stop_ust20001_verify_attempt{attempt_id}.json")


# ── 사전 점검 ──────────────────────────────────────────────────────────
def preflight(*, broker, store, journal: VerifyJournal, settings, ticker, now) -> dict:
    """읽기 전용 점검. 통과하면 전송 계획(dict), 아니면 VerifyRefused. 주문·저널 쓰기 없음."""
    ticker = _ticker(ticker)
    reason = journal.block_reason(journal.attempts())
    if reason:
        raise VerifyRefused(reason)

    # 1) 자동 손절 관리·미확정 (운영 저널 읽기만). SHADOW 관리 종목도 잔고 대조가 깨지므로 제외한다.
    managed = [p for p in store.positions(states=POSITION_LIVE_STATES) if p["ticker"].upper() == ticker]
    if managed:
        raise VerifyRefused(f"{ticker}: 자동 손절 관리 중 포지션이 있습니다 "
                            f"({', '.join('#%s %s %s' % (p['id'], p['mode'], p['state']) for p in managed)}).")
    pending = [o for o in store.orders(states=UNRESOLVED) if o["ticker"].upper() == ticker]
    if pending:
        raise VerifyRefused(f"{ticker}: 자동 손절 미확정 주문이 있습니다 ({', '.join('#%s' % o['id'] for o in pending)}).")
    try:
        if store.scanner_buy_in_flight(ticker):
            raise VerifyRefused(f"{ticker}: Scanner 미확정·미체결 매수가 있습니다.")
    except ScannerJournalUnreadable as exc:
        raise VerifyRefused(f"Scanner 저널을 확인할 수 없습니다: {exc}") from exc

    # 2) 정규장 (자동 손절과 같은 개장 오프셋·마감 전 cutoff)
    mc = market_clock(now(), settings)
    if not mc.before_cutoff:
        raise VerifyRefused("정규장 개장 중(마감 cutoff 이전)이 아닙니다.")

    # 3) 잔고: 완전한 조회에서 정확히 한 행, 보유·매도가능 1주 이상 (불완전하면 0주로 추정하지 않는다)
    try:
        holdings = broker.holdings()
    except Exception as exc:
        raise VerifyRefused(f"잔고 조회 실패: {exc}") from exc
    row = holdings.get(ticker)
    if not row:
        raise VerifyRefused(f"{ticker}: account1 잔고에 없습니다.")
    held, sellable = int(row["qty"]), int(row["sellable"])
    if held < VERIFY_QTY or sellable < VERIFY_QTY:
        raise VerifyRefused(f"{ticker}: 보유 {held}주 / 매도가능 {sellable}주 — 1주 이상이어야 합니다.")
    if sellable > held:
        raise VerifyRefused(f"{ticker}: 매도가능 {sellable}주가 보유 {held}주보다 많습니다 (잔고 해석 불명).")

    # 4) 외부 미체결: 당일·전일 주문내역에 이 종목의 열린 주문·상태 불명 주문이 없어야 한다
    try:
        rows = broker.day_orders(ticker)
    except Exception as exc:
        raise VerifyRefused(f"주문내역 조회 실패: {exc}") from exc
    open_rows = [r for r in rows if r["state"] in ("OPEN", "PARTIAL", "UNKNOWN", "MODIFIED")]
    if open_rows:
        raise VerifyRefused(f"{ticker}: 미체결·상태 불명 주문이 있습니다 "
                            f"({', '.join(str(r['order_number']) for r in open_rows)}).")

    # 5) 시세: 거래소를 하나로 확정한 응답과 재조회 응답이 모두 유효하고 서로 일치해야 한다
    try:
        q1 = broker.probe_exchange(ticker)
        q2 = broker.quote(ticker, q1.exchange)
    except QuoteUnavailable as exc:
        raise VerifyRefused(f"시세를 확정할 수 없습니다: {exc}") from exc
    for q in (q1, q2):
        found = validate_detail(q, now(), mc, settings, expect=(ticker, q1.exchange))
        if found:
            raise VerifyRefused(f"{ticker}: 시세를 주문 근거로 쓸 수 없습니다 ({found[0]}: {found[1]}).")
    if not consistent(q1.price, q2.price, settings):
        raise VerifyRefused(f"{ticker}: 연속 시세가 일치하지 않습니다 ({q1.price} / {q2.price}).")

    # 6) 지정가: 자동 손절 LIVE 와 같은 기준가·슬리피지 계산
    ref, src = reference_price(q2, allow_bid=settings.verified("USA20101_BID"))
    if ref < MIN_AUTO_PRICE:
        raise VerifyRefused(f"{ticker}: 기준가 {ref} < $1 — 호가 단위 미검증 구간입니다.")
    price = limit_price(ref, settings.slip_bps)
    if price <= 0 or price * VERIFY_QTY > settings.max_order_notional_usd:
        raise VerifyRefused(f"{ticker}: 지정가 {price} 가 유효하지 않거나 주문 금액 상한을 넘습니다.")
    return {
        "ticker": ticker, "exchange": q1.exchange, "qty": VERIFY_QTY, "account": ACCOUNT,
        "limit_price": str(price), "ref_price": str(ref), "ref_source": src, "slip_bps": settings.slip_bps,
        "quote_price": str(q2.price), "quote_as_of": q2.as_of, "quote_source": q2.source,
        "held": held, "sellable": sellable, "checked_at": now(), "session_day": mc.session.day.isoformat(),
        "approval": approval_text(ticker, price),
    }


def order_switch_block_reason() -> str | None:
    """주문 경로 공통 스위치 (다른 주문 경로와 같은 기준). 자동 손절 MODE·검증 플래그는 보지 않는다."""
    for name in ("KIWOOM_WEB_ENABLED", "KIWOOM_TRADING_ENABLED", "ACCOUNT1_ORDER_ENABLED"):
        if os.getenv(name, "false").strip().lower() != "true":
            return f"{name}가 꺼져 있습니다."
    return None


# ── 실행 ───────────────────────────────────────────────────────────────
def execute(*, broker, store, journal: VerifyJournal, settings, ticker, price, approval, now) -> dict:
    """승인 확인 → 사전 점검 재실행 → 저널 SENDING 커밋 → ust20001 1회 전송. 재시도하지 않는다."""
    ticker, price = _ticker(ticker), _price(price)
    expected = approval_text(ticker, price)
    if approval != expected:
        raise VerifyRefused(f"승인 문자열이 일치하지 않습니다. 필요: {expected}")
    reason = order_switch_block_reason()
    if reason:
        raise VerifyRefused(reason)
    if getattr(broker, "orders", None) is None:
        raise VerifyRefused("주문 가능한 브로커가 아닙니다 (조회 전용).")
    plan = preflight(broker=broker, store=store, journal=journal, settings=settings, ticker=ticker, now=now)
    approved, current = Decimal(price), Decimal(plan["limit_price"])
    if approved > Decimal(plan["ref_price"]):
        raise VerifyRefused(f"승인 가격 {approved} 가 현재 기준가 {plan['ref_price']} 보다 높아 체결 검증이 되지 않습니다. "
                            "preflight 를 다시 실행해 새 가격으로 승인받으세요.")
    if abs(approved - current) / current * 100 > PRICE_TOLERANCE_PCT:
        raise VerifyRefused(f"승인 가격 {approved} 와 현재 계산 지정가 {current} 차이가 {PRICE_TOLERANCE_PCT}% 를 넘습니다. "
                            "preflight 를 다시 실행해 새 가격으로 승인받으세요.")
    attempt_id = journal.claim(now(), ticker=ticker, exchange=plan["exchange"], price=price,
                               approval=approval, preflight=plan)
    # 선점 커밋 직후 전송한다: 이 사이에 다른 조회를 두지 않는다.
    try:
        res = broker.sell(ticker, plan["exchange"], VERIFY_QTY, approved)
    except OrderRejected as exc:
        journal.transition(attempt_id, now(), frm="SENDING", to="REJECTED", evidence=[("reject", str(exc)[:200])])
    except OrderUnknown as exc:
        journal.transition(attempt_id, now(), frm="SENDING", to="UNKNOWN", evidence=[("unknown", str(exc)[:200])])
    except KiwoomError as exc:            # 전송 전 입력 검증 실패: 증권사로 나가지 않음
        journal.transition(attempt_id, now(), frm="SENDING", to="NOT_SENT", evidence=[("not_sent", str(exc)[:200])])
    except Exception as exc:              # 전송 여부 불명
        journal.transition(attempt_id, now(), frm="SENDING", to="UNKNOWN",
                           evidence=[("unknown", f"{type(exc).__name__}: {str(exc)[:200]}")])
    else:
        number = str((res or {}).get("order_number") or "").strip()
        if number:
            journal.transition(attempt_id, now(), frm="SENDING", to="SUBMITTED", order_number=number,
                               order_date=ny_date(journal.attempt(attempt_id)["sent_at"]).isoformat(),
                               evidence=[("submitted", {"order_number": number})])
        else:
            journal.transition(attempt_id, now(), frm="SENDING", to="UNKNOWN",
                               evidence=[("unknown", "접수 응답에 주문번호가 없습니다")])
    attempt = journal.attempt(attempt_id)
    write_evidence(evidence_path(journal, attempt_id), {"phase": "execute", "attempt": attempt})
    return attempt


# ── 대조 ───────────────────────────────────────────────────────────────
def reconcile(*, broker, journal: VerifyJournal, now, attempt_id=None) -> dict:
    """주문내역(ust21150)·잔고로 접수·체결·잔고 변화를 대조한다. 읽기 전용 조회만, 주문·취소 없음.

    VERIFIED: 주문번호·종목·방향·수량·가격·시각이 고유 대조되고 FILLED 1/1, 잔고가 사전 보유 - 1 과 일치.
    """
    rows = journal.attempts()
    if not rows:
        raise VerifyRefused("검증 시도 기록이 없습니다.")
    a = journal.attempt(attempt_id) if attempt_id else rows[-1]
    if a is None:
        raise VerifyRefused(f"검증 시도 #{attempt_id} 가 없습니다.")
    aid, ticker, t = a["id"], a["ticker"], now()
    report = {"phase": "reconcile", "attempt_id": aid, "checked_at": t, "state_before": a["state"]}

    if a["state"] in ("SENDING", "UNKNOWN"):
        # 주문번호가 없어 자동 채택하지 않는다. 사람이 확인할 수 있게 후보만 기록한다 (상태 불변).
        try:
            cands = [r for r in broker.day_orders(ticker) if r["side"] == "SELL" and r["quantity"] == VERIFY_QTY
                     and r["ordered_at"] >= a["created_at"] - 60]
        except Exception as exc:
            cands, report["lookup_error"] = [], str(exc)[:200]
        report["candidates"] = cands
        report["verdict"] = "manual_review"
        report["note"] = "결과 불명 주문은 자동 채택·재전송하지 않습니다. 증권사 앱 주문내역으로 확인하세요."
        journal.add_evidence(aid, t, "reconcile", {"verdict": "manual_review", "candidates": len(cands)})
    elif a["state"] in ("SUBMITTED", "FILLED"):
        intent = {"id": f"verify-{aid}", "order_number": a["order_number"], "ticker": ticker, "side": "SELL",
                  "requested_qty": VERIFY_QTY, "limit_price": a["limit_price"], "sent_at": a["sent_at"],
                  "created_at": a["created_at"]}
        try:
            row = broker.status(intent)
        except Exception as exc:
            row, report["lookup_error"] = None, str(exc)[:200]
        report["order_row"] = row
        state = (row or {}).get("state")
        if row is None:
            report["verdict"] = "unmatched"
        elif state == "FILLED" and int(row["filled_quantity"]) == VERIFY_QTY and int(row["remaining_quantity"]) == 0:
            if a["state"] == "SUBMITTED":
                journal.transition(aid, t, frm="SUBMITTED", to="FILLED", evidence=[("fill", {"row": row})])
            report.update(_balance_check(broker, a))
            if report["verdict"] == "verified":
                journal.transition(aid, now(), frm="FILLED", to="VERIFIED",
                                   evidence=[("verified", {"balance": report["balance"]})])
        elif state == "CANCELLED" and int(row["filled_quantity"]) == 0 and a["state"] == "SUBMITTED":
            journal.transition(aid, t, frm="SUBMITTED", to="CANCELLED", evidence=[("cancelled", {"row": row})])
            report["verdict"] = "cancelled_unfilled"
        elif state == "REJECTED" and int(row["filled_quantity"]) == 0 and a["state"] == "SUBMITTED":
            journal.transition(aid, t, frm="SUBMITTED", to="REJECTED", evidence=[("rejected", {"row": row})])
            report["verdict"] = "rejected"
        elif state == "OPEN":
            report["verdict"] = "open"
            report["note"] = "미체결입니다. 스크립트는 취소하지 않습니다. 필요하면 증권사 앱에서 수동 취소 후 다시 대조하세요."
        else:
            journal.transition(aid, t, frm=("SUBMITTED", "FILLED"), to="REVIEW", evidence=[("review", {"row": row})])
            report["verdict"] = "review"
            report["note"] = f"예상하지 못한 주문 상태({state})입니다. 사람이 확인해야 합니다."
        journal.add_evidence(aid, now(), "reconcile", {"verdict": report["verdict"]})
    else:
        report["verdict"] = {"VERIFIED": "verified"}.get(a["state"], "terminal")
    report["attempt"] = journal.attempt(aid)
    report["contract_flag"] = ("검증 플래그(AUTO_STOP_US_VERIFIED_CONTRACTS 에 UST20001_SELL)는 이 스크립트가 바꾸지 "
                               "않습니다. 증거 확인 후 별도 승인으로 운영자가 추가합니다.")
    write_evidence(evidence_path(journal, aid), report)
    return report


def _balance_check(broker, a) -> dict:
    before = int(a["preflight"]["held"])
    try:
        holdings = broker.holdings()
    except Exception as exc:
        return {"verdict": "balance_unavailable", "balance": {"before": before, "error": str(exc)[:200]}}
    row = holdings.get(a["ticker"])
    after = int(row["qty"]) if row else 0
    bal = {"before": before, "after": after, "expected_after": before - VERIFY_QTY}
    if after == before - VERIFY_QTY:
        return {"verdict": "verified", "balance": bal}
    return {"verdict": "balance_mismatch", "balance": bal,
            "note": "체결은 확인됐지만 잔고 변화가 1주와 다릅니다 (다른 거래·반영 지연). 잠시 후 다시 대조하세요."}
