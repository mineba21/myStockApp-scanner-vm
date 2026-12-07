"""UST20001_SELL 1주 실매도 계약 검증 (일회성). docs/auto_stop_sell.md "1주 실매도 검증 스크립트".

자동 손절 LIVE 와 같은 매도 경로(LiveStopSellBroker.sell → KiwoomOrderClient.sell_us_limit, ust20001)로 account1
미국 지정가 1주 매도를 한 번 보내고, 접수·체결·잔고 변화를 대조해 증거를 남긴다. 검증 플래그
(AUTO_STOP_US_VERIFIED_CONTRACTS)는 이 모듈이 바꾸지 않는다. 결과를 사람이 확인한 뒤 별도 승인으로 운영자가 추가한다.

저장 위치 (2026-12-07 Codex 통합 리뷰 반영: 별도 검증 저널 폐지)
- 모든 검증 상태는 **운영 저널**(SCANNER_ORDER_JOURNAL_PATH)의 auto_stop_runtime 키에 둔다 (DDL 없음, 저널 전용 Migration 그대로).
    verify:journal_identity      init 이 한 번만 만든 저널 식별자 {id, path, created_at}
    verify:issued:<nonce>        preflight 가 발급한 승인 (일회용, 실행 선점 때 소진)
    verify:approval:<approval>   사용된 승인 문자열 (PRIMARY KEY 로 재사용 거부)
    verify:attempt:<n>           시도 기록
    verify:lock:account1         계좌 단위 영속 선점 (trading/auto_stop/verify_lock.py) — 엔진·Scanner 매수와 공유
- 증거 디렉터리(<저널>.ust20001_verify/, 0700)의 identity.json 이 저널 식별자와 같아야 한다. 저널이 바뀌거나 지워져 다시
  만들어지면 식별자가 달라 실행하지 않는다. 증거 파일과 저널 기록이 어긋나도 실행하지 않는다.

안전 규칙
- 수량 1주 고정, account1 실계좌, 미국 지정가 매도만. 취소·정정·재주문 API 는 부르지 않는다. 자동 재전송 없음.
- 실행 선점은 운영 저널 BEGIN IMMEDIATE 한 트랜잭션에서 (잠금 획득 후 시각으로) 저널 식별·긴급 중지·주문 스위치·잠금·
  시도 이력·승인(발급·미사용)·자동손절 관리/미확정/이벤트·Scanner 미확정·정규장 cutoff·시세 유효·사전 점검 신선도·
  전송 가격(기준가 이하, 계산 지정가 1% 이내, 금액 상한)·보유/매도가능을 모두 다시 확인한 뒤 시도·승인·잠금을 함께 쓴다.
  커밋 직후 다른 DB·API 작업 없이 전송한다.
- 응답 불명(OrderUnknown·예외·주문번호 없음)은 UNKNOWN 으로 두고 잠금을 유지한다. 사람이 증권사 주문내역으로 확인한다.
- 대조는 전송 시각의 미국 거래일 주문내역에서 주문번호가 정확히 하나, 사전 점검 때 없던 번호, 종목·방향·수량·가격·계좌·
  시각이 모두 일치해야 하며, 최종 상태와 체결·잔량 수량이 모순되면 REVIEW 다.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3
import tempfile
import uuid
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation
from pathlib import Path

import inspect
from datetime import datetime

from trading.auto_stop import order_consistency as OC
from trading.auto_stop.buy_guard import AutoStopJournalUnreadable, auto_stop_buy_block_db
from trading.auto_stop.quotes import (MIN_AUTO_PRICE, Quote, QuoteUnavailable, consistent, limit_price,
                                      reference_price, validate_detail)
from trading.auto_stop.schema import schema_block_reason
from trading.auto_stop.store import (EVENT_OPEN_STATES, POSITION_LIVE_STATES, UNRESOLVED, AutoStopStore,
                                     ScannerJournalUnreadable, _in)
from trading.auto_stop.us_calendar import market_clock, ny_date
from trading.auto_stop.verify_lock import VERIFY_LOCK_KEY, VerifyLockUnreadable, verify_lock_db
from trading.kiwoom_execution_evidence import KST
from trading.kiwoom_execution_evidence import order_number as normalize_order_number
from trading.kiwoom_orders import OrderRejected, OrderUnknown
from trading.kiwoom_readonly import KiwoomError

CONTRACT = "UST20001_SELL"
ACCOUNT = "account1"
VERIFY_QTY = 1
EXCLUDED_TICKERS = frozenset({"CINF", "EVRG"})       # 사용자 지정: 관리 중 종목은 검증 대상에서 제외
PRICE_TOLERANCE_PCT = Decimal("1")                    # 승인 가격과 전송 직전 계산 지정가의 허용 차이
MAX_ATTEMPTS = 3
SNAPSHOT_MAX_AGE_SEC = 30                             # 잔고·주문내역의 가장 오래된 관측 시각 → 최종 확인 시각 허용 차이
APPROVAL_MAX_AGE_SEC = 3600                           # preflight 발급 승인의 유효 시간 (같은 정규장 세션 안)
SEND_WINDOW = (-1, 120)                               # 대조: 주문내역 시각 - sent_at 허용 범위 (초)
# 증권사에 살아 있는 주문이 없음이 확정된 종료 상태: 이것만 있을 때 새 승인으로 다시 시도할 수 있다.
RETRYABLE = ("NOT_SENT", "REJECTED", "CANCELLED")
# 잠금 유지: 검증 주문이 증권사에 살아 있거나 결과를 확정할 수 없음. 잠금 해제: 그 밖의 종결 상태.
LOCK_HELD = ("SENDING", "SUBMITTED", "UNKNOWN", "REVIEW")
LOCK_RELEASED = RETRYABLE + ("FILLED", "VERIFIED")
STATES = LOCK_HELD + LOCK_RELEASED
TICKER_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")
CENT = Decimal("0.01")

IDENTITY_KEY = "verify:journal_identity"
ISSUED_PREFIX = "verify:issued:"
APPROVAL_PREFIX = "verify:approval:"
ATTEMPT_PREFIX = "verify:attempt:"
APPROVAL_RE = re.compile(r"^SELL:(?P<ticker>[A-Z][A-Z0-9.\-]{0,9}):1@(?P<price>\d+\.\d{2}):account1:"
                         r"J(?P<journal>[0-9a-f]{8}):N(?P<nonce>[0-9a-f]{8})$")


class VerifyRefused(Exception):
    """검증 매도를 보내지 않는다 (사전 조건 불충족). 증권사 상태는 바뀌지 않았다."""


def approval_text(ticker, price, journal_id, nonce) -> str:
    return f"SELL:{ticker}:{VERIFY_QTY}@{_price(price)}:{ACCOUNT}:J{str(journal_id)[:8]}:N{nonce}"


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


def parse_approval(approval, ticker, price) -> dict:
    m = APPROVAL_RE.match(str(approval or ""))
    if not m or m["ticker"] != ticker or m["price"] != price:
        raise VerifyRefused("승인 문자열이 일치하지 않습니다. preflight 가 발급한 문자열(종목·1주·가격·account1·저널·"
                            "일회용 번호)을 그대로 쓰세요.")
    return m.groupdict()


def order_switch_block_reason() -> str | None:
    """주문 경로 공통 스위치 (다른 주문 경로와 같은 기준). 자동 손절 MODE·검증 플래그는 보지 않는다."""
    for name in ("KIWOOM_WEB_ENABLED", "KIWOOM_TRADING_ENABLED", "ACCOUNT1_ORDER_ENABLED"):
        if os.getenv(name, "false").strip().lower() != "true":
            return f"{name}가 꺼져 있습니다."
    return None


def _j(value) -> str:
    return json.dumps(value, default=str, ensure_ascii=False)


def _rt(db, key):
    r = db.execute("SELECT value FROM auto_stop_runtime WHERE key=?", (key,)).fetchone()
    if r is None or r[0] is None:
        return None
    try:
        return json.loads(r[0])
    except (TypeError, ValueError) as exc:
        raise VerifyRefused(f"검증 기록 {key} 를 해석할 수 없습니다 (fail closed).") from exc


def _put(db, key, value, now):
    db.execute("INSERT OR REPLACE INTO auto_stop_runtime(key,value,updated_at) VALUES(?,?,?)", (key, _j(value), now))


def _set_lock(db, now, attempt):
    if attempt["state"] in LOCK_HELD:
        _put(db, VERIFY_LOCK_KEY, {"attempt": attempt["id"], "ticker": attempt["ticker"], "state": attempt["state"],
                                   "at": now}, now)
    else:
        cur = verify_lock_db(db)
        if cur and cur.get("attempt") == attempt["id"]:
            _put(db, VERIFY_LOCK_KEY, None, now)              # 해제 (JSON null 보존)


def write_evidence(path, payload) -> Path:
    """증거 JSON (권한 600, 원자적 교체). 토큰·계좌번호는 넣지 않는다."""
    path = Path(path)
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


class VerifyJournal:
    """운영 저널(SCANNER_ORDER_JOURNAL_PATH) 위의 검증 기록. 파일을 만들지 않고(mode=rw), DDL 을 실행하지 않는다.

    expected_path: 설정상 운영 저널 경로. 다르면 거부한다. require_identity=False 는 init·status 용."""

    def __init__(self, path, *, expected_path, require_identity=True):
        if not path or not expected_path:
            raise VerifyRefused("SCANNER_ORDER_JOURNAL_PATH가 설정되지 않았습니다.")
        self.path = Path(path).expanduser().resolve()
        if self.path != Path(expected_path).expanduser().resolve():
            raise VerifyRefused("검증은 설정된 운영 저널(SCANNER_ORDER_JOURNAL_PATH)에서만 합니다.")
        if not self.path.is_file():
            raise VerifyRefused(f"운영 저널이 없습니다: {self.path} (새로 만들지 않습니다).")
        reason = schema_block_reason(str(self.path))
        if reason:
            raise VerifyRefused("운영 저널 스키마 미준비: " + reason)
        self.store = AutoStopStore(str(self.path))
        self.evidence_dir = self.path.with_name(self.path.name + ".ust20001_verify")
        with self.tx() as db:
            try:
                ok = db.execute("PRAGMA quick_check").fetchone()[0]
            except sqlite3.Error as exc:
                raise VerifyRefused(f"운영 저널 무결성 확인 실패: {exc}") from exc
            if ok != "ok":
                raise VerifyRefused(f"운영 저널 무결성 확인 실패: {ok}")
            self.identity = self._identity(db, required=require_identity)

    @contextmanager
    def tx(self):
        try:
            with self.store.tx() as db:
                yield db
        except sqlite3.DatabaseError as exc:
            raise VerifyRefused(f"운영 저널을 읽을 수 없습니다: {exc}") from exc

    # ── 저널 식별 ──────────────────────────────────────────────────
    def _marker(self) -> Path:
        return self.evidence_dir / "identity.json"

    def _identity(self, db, *, required=True):
        ident = _rt(db, IDENTITY_KEY)
        if ident is None:
            if required:
                raise VerifyRefused("운영 저널에 검증 식별자가 없습니다. 검증 이력을 확인할 수 없어 실행하지 않습니다 "
                                    "(처음이면 init 을 먼저 실행).")
            return None
        if not isinstance(ident, dict) or not re.fullmatch(r"[0-9a-f]{32}", str(ident.get("id") or "")):
            raise VerifyRefused("검증 식별자 형식이 올바르지 않습니다 (fail closed).")
        if ident.get("path") != str(self.path):
            raise VerifyRefused(f"검증 식별자의 저널 경로({ident.get('path')})가 현재 저널({self.path})과 다릅니다. "
                                "복사·이동된 저널에서는 실행하지 않습니다.")
        if self.evidence_dir.is_symlink() or not self.evidence_dir.is_dir():
            raise VerifyRefused(f"증거 디렉터리가 없거나 정상 디렉터리가 아닙니다: {self.evidence_dir}")
        try:
            marker = json.loads(self._marker().read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise VerifyRefused(f"증거 디렉터리 식별 파일을 읽을 수 없습니다: {exc}") from exc
        if marker.get("id") != ident["id"] or marker.get("path") != ident["path"]:
            raise VerifyRefused("증거 디렉터리 식별 파일이 운영 저널 식별자와 다릅니다 (저널 교체·재생성 의심).")
        return ident

    def init(self, now) -> dict:
        """검증 식별자 생성 (한 번만). 기존 식별자·시도·승인 기록이나 비어 있지 않은 증거 디렉터리가 있으면 거부."""
        with self.tx() as db:
            if _rt(db, IDENTITY_KEY) is not None:
                raise VerifyRefused("검증 식별자가 이미 있습니다. 다시 만들지 않습니다.")
            used = db.execute("SELECT key FROM auto_stop_runtime WHERE substr(key,1,7)='verify:' LIMIT 1").fetchone()
            if used:
                raise VerifyRefused(f"식별자 없이 검증 기록({used[0]})이 있습니다. 이력을 확인할 수 없어 초기화하지 않습니다.")
            if self.evidence_dir.exists() or self.evidence_dir.is_symlink():
                if self.evidence_dir.is_symlink() or not self.evidence_dir.is_dir() or any(self.evidence_dir.iterdir()):
                    raise VerifyRefused(f"증거 디렉터리에 기존 파일이 있습니다: {self.evidence_dir}. 이전 검증 이력일 수 "
                                        "있어 새 식별자를 만들지 않습니다.")
            self.evidence_dir.mkdir(mode=0o700, exist_ok=True)
            os.chmod(self.evidence_dir, 0o700)
            ident = {"id": uuid.uuid4().hex, "path": str(self.path), "created_at": now}
            write_evidence(self._marker(), ident)
            _put(db, IDENTITY_KEY, ident, now)
        self.identity = ident
        return ident

    # ── 기록 ───────────────────────────────────────────────────────
    @staticmethod
    def _attempts_db(db) -> list[dict]:
        out = []
        for key, value in db.execute("SELECT key, value FROM auto_stop_runtime WHERE substr(key,1,15)=?",
                                     (ATTEMPT_PREFIX,)):
            try:
                a = json.loads(value)
                n = int(key[len(ATTEMPT_PREFIX):])
            except (TypeError, ValueError) as exc:
                raise VerifyRefused(f"검증 시도 기록 {key} 를 해석할 수 없습니다 (fail closed).") from exc
            if not isinstance(a, dict) or a.get("id") != n or a.get("state") not in STATES:
                raise VerifyRefused(f"검증 시도 기록 {key} 형식이 올바르지 않습니다 (fail closed).")
            out.append(a)
        return sorted(out, key=lambda a: a["id"])

    def attempts(self) -> list[dict]:
        with self.tx() as db:
            return self._attempts_db(db)

    def attempt(self, attempt_id) -> dict | None:
        return next((a for a in self.attempts() if a["id"] == attempt_id), None)

    def lock(self):
        with self.tx() as db:
            return verify_lock_db(db)

    def evidence_path(self, attempt_id) -> Path:
        return self.evidence_dir / f"auto_stop_ust20001_verify_attempt{attempt_id}.json"

    def history_problem(self, attempts) -> str | None:
        """증거 파일과 저널 기록 대조. 어긋나면 이력을 확정할 수 없다."""
        by_id = {a["id"]: a for a in attempts}
        for f in sorted(self.evidence_dir.glob("auto_stop_ust20001_verify_attempt*.json")):
            m = re.fullmatch(r"auto_stop_ust20001_verify_attempt(\d+)\.json", f.name)
            if not m:
                return f"알 수 없는 증거 파일: {f.name}"
            try:
                doc = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return f"증거 파일을 읽을 수 없습니다: {f.name}"
            n = int(m[1])
            if doc.get("journal_id") != self.identity["id"]:
                return f"증거 파일 {f.name} 의 저널 식별자가 현재 저널과 다릅니다"
            if n not in by_id:
                return f"증거 파일 {f.name} 의 시도 #{n} 가 운영 저널에 없습니다"
            if (doc.get("attempt") or {}).get("state") == "VERIFIED" and by_id[n]["state"] != "VERIFIED":
                return f"증거 파일은 시도 #{n} VERIFIED 인데 저널은 {by_id[n]['state']} 입니다"
        return None

    def check_history_db(self, db) -> list[dict]:
        ident = self._identity(db)
        if ident != self.identity:
            raise VerifyRefused("검증 식별자가 바뀌었습니다 (fail closed).")
        attempts = self._attempts_db(db)
        problem = self.history_problem(attempts)
        if problem:
            raise VerifyRefused(f"검증 이력을 확인할 수 없습니다: {problem}")
        return attempts

    @staticmethod
    def block_reason(attempts, lock=None) -> str | None:
        if any(a["state"] == "VERIFIED" for a in attempts):
            return "UST20001_SELL 검증이 이미 완료되었습니다. 재실행하지 않습니다."
        if lock:
            return (f"검증 잠금: 시도 #{lock.get('attempt')} ({lock.get('ticker')}, {lock.get('state')}) 가 진행 중이거나 "
                    "결과가 불명입니다. reconcile 로 대조하고, UNKNOWN·REVIEW 는 증권사 주문내역을 사람이 확인하세요.")
        live = [a for a in attempts if a["state"] not in RETRYABLE]
        if live:
            a = live[-1]
            return (f"검증 시도 #{a['id']} ({a['ticker']}) 상태 {a['state']}: 종결되지 않았거나 결과가 불명이라 새 주문을 "
                    "보내지 않습니다. reconcile 로 대조하세요.")
        if len(attempts) >= MAX_ATTEMPTS:
            return f"검증 시도 한도 {MAX_ATTEMPTS}회를 모두 썼습니다."
        return None

    def gate_db(self, db, ticker) -> list[dict]:
        """식별·이력·긴급 중지·잠금·시도 한도·자동손절/Scanner 경합. 통과 시 시도 목록, 아니면 VerifyRefused."""
        attempts = self.check_history_db(db)
        kill = AutoStopStore._kill(db)
        if kill:
            raise VerifyRefused(f"전체 긴급 중지 중이라 검증 매도를 보내지 않습니다: {kill.get('reason') or ''}")
        try:
            lock = verify_lock_db(db)
        except VerifyLockUnreadable as exc:
            raise VerifyRefused(f"{exc} (fail closed)") from exc
        reason = self.block_reason(attempts, lock)
        if reason:
            raise VerifyRefused(reason)
        managed = db.execute(f"SELECT id, mode, state FROM auto_stop_positions WHERE upper(trim(ticker))=? AND "
                             f"state IN {_in(POSITION_LIVE_STATES)}", (ticker,)).fetchall()
        if managed:
            raise VerifyRefused(f"{ticker}: 자동 손절 관리 중 포지션이 있습니다 "
                                f"({', '.join('#%s %s %s' % tuple(r) for r in managed)}).")
        pending = db.execute(f"SELECT id, mode, state FROM auto_stop_orders WHERE upper(trim(ticker))=? AND "
                             f"state IN {_in(UNRESOLVED)}", (ticker,)).fetchall()
        if pending:
            raise VerifyRefused(f"{ticker}: 자동 손절 미확정 주문이 있습니다 ({', '.join('#%s' % r[0] for r in pending)}).")
        events = db.execute(f"SELECT e.id FROM auto_stop_exit_events e JOIN auto_stop_positions p ON p.id=e.position_id "
                            f"WHERE upper(trim(p.ticker))=? AND e.state IN {_in(EVENT_OPEN_STATES + ('NEEDS_REVIEW',))}",
                            (ticker,)).fetchall()
        if events:
            raise VerifyRefused(f"{ticker}: 자동 손절 청산 이벤트가 열려 있습니다 ({', '.join('#%s' % r[0] for r in events)}).")
        try:
            block = auto_stop_buy_block_db(db, account_profile=ACCOUNT, ticker=ticker, live_enabled=True)
        except AutoStopJournalUnreadable as exc:
            raise VerifyRefused(f"자동 손절 저널 상태를 확인할 수 없습니다: {exc}") from exc
        if block:
            raise VerifyRefused(f"{ticker}: 자동 손절 청산 진행 중 ({block.reason}).")
        try:
            if AutoStopStore.scanner_buy_in_flight_db(db, ticker):
                raise VerifyRefused(f"{ticker}: Scanner 미확정·미체결 매수가 있습니다.")
        except ScannerJournalUnreadable as exc:
            raise VerifyRefused(f"Scanner 저널을 확인할 수 없습니다: {exc}") from exc
        return attempts

    def gate(self, ticker) -> list[dict]:
        with self.tx() as db:
            return self.gate_db(db, ticker)

    # ── 승인 발급 ──────────────────────────────────────────────────
    def issue(self, plan, now) -> str:
        """preflight 계획에 일회용 승인 문자열을 발급한다 (주문 없음)."""
        nonce = secrets.token_hex(4)
        approval = approval_text(plan["ticker"], plan["limit_price"], self.identity["id"], nonce)
        with self.tx() as db:
            self.check_history_db(db)
            _put(db, ISSUED_PREFIX + nonce, {"approval": approval, "ticker": plan["ticker"],
                                             "price": plan["limit_price"], "journal_id": self.identity["id"],
                                             "session_day": plan["session_day"], "issued_at": now}, now)
        return approval

    def approval_problem_db(self, db, approval, parsed, now, session_day) -> str | None:
        if parsed["journal"] != self.identity["id"][:8]:
            return "승인 문자열의 저널 식별자가 현재 운영 저널과 다릅니다."
        if db.execute("SELECT 1 FROM auto_stop_runtime WHERE key=?", (APPROVAL_PREFIX + approval,)).fetchone():
            return "이미 사용된 승인 문자열입니다. 다시 쓰지 않습니다 (preflight 로 새 승인을 받으세요)."
        issued = _rt(db, ISSUED_PREFIX + parsed["nonce"])
        if not isinstance(issued, dict) or issued.get("approval") != approval:
            return "preflight 가 발급하지 않았거나 이미 소진된 승인 문자열입니다."
        if session_day is not None and issued.get("session_day") != session_day:
            return "다른 정규장 세션에 발급된 승인 문자열입니다."
        if not 0 <= now - float(issued.get("issued_at") or 0) <= APPROVAL_MAX_AGE_SEC:
            return f"승인 문자열 발급 후 {APPROVAL_MAX_AGE_SEC}초가 지났습니다. preflight 로 새 승인을 받으세요."
        return None

    def approval_problem(self, approval, parsed, now) -> str | None:
        with self.tx() as db:
            return self.approval_problem_db(db, approval, parsed, now, None)

    # ── 상태 전이 ──────────────────────────────────────────────────
    def transition(self, attempt_id, now, *, frm, to, evidence=None, **fields) -> bool:
        if to not in STATES:
            raise ValueError(to)
        with self.tx() as db:
            a = _rt(db, ATTEMPT_PREFIX + str(attempt_id))
            if a is None or a["state"] not in ((frm,) if isinstance(frm, str) else tuple(frm)):
                return False
            for key, value in (evidence or []):
                a["details"].setdefault(key, []).append({"at": now, **value} if isinstance(value, dict) else
                                                        {"at": now, "value": value})
            a.update(fields, state=to, updated_at=now)
            _put(db, ATTEMPT_PREFIX + str(attempt_id), a, now)
            _set_lock(db, now, a)
            return True

    def add_evidence(self, attempt_id, now, key, value) -> None:
        with self.tx() as db:
            a = _rt(db, ATTEMPT_PREFIX + str(attempt_id))
            a["details"].setdefault(key, []).append({"at": now, **value})
            a["updated_at"] = now
            _put(db, ATTEMPT_PREFIX + str(attempt_id), a, now)

    def write_attempt_evidence(self, attempt_id, payload) -> Path:
        return write_evidence(self.evidence_path(attempt_id), {"journal_id": self.identity["id"], **payload})


# ── 사전 점검 ──────────────────────────────────────────────────────────
def _us_day(t) -> str:
    return ny_date(t).strftime("%Y%m%d")


def _order_key(row) -> list:
    return ["".join(ch for ch in str(row.get("order_date") or "") if ch.isdigit()), str(row.get("order_number") or "")]


def _kst_day(t) -> str:
    return datetime.fromtimestamp(t, KST).strftime("%Y%m%d")


def _history_days(t) -> list:
    """조회할 주문내역 날짜: 미국 거래일(ord_dt 계약 가정)과, 다르면 KST 날짜도 (계약이 다를 때 충돌을 드러내기 위함)."""
    us, kst = _us_day(t), _kst_day(t)
    return [us] if us == kst else [us, kst]


def attribution_window_problem(t) -> str | None:
    """주문 귀속이 날짜 계약과 무관하게 확정되는 전송 시각인지 (2026-12-08 Codex 재리뷰 d1908a4 P1).

    ust21150 의 ord_dt 가 미국 거래일인지 KST 날짜인지 실데이터로 검증되지 않았다 (어댑터의 day_orders 는 KST 날짜,
    order_history 는 미국 거래일로 가정해 같은 API 를 부른다). KST 날짜와 미국 거래일이 다르면 '미국 거래일 D 의
    ord_time T' 행은 (미국 거래일 계약) 현재 주문일 수도, (KST 계약) 정확히 하루 전 같은 시각의 주문일 수도 있어
    주문번호·시각·종목·방향·가격·수량이 모두 같아도 구분할 수 없다. 두 날짜가 같은 구간(정규장 시작 ~ KST 자정 전)에
    보낸 주문은 어느 계약이든 같은 (날짜, 시각) 으로 보이므로 귀속이 확정된다. 주문내역 시각 허용 범위(SEND_WINDOW)
    전체가 이 구간 안이어야 한다."""
    us = _us_day(t)
    kst = {_kst_day(t + SEND_WINDOW[0]), _kst_day(t + SEND_WINDOW[1])}
    if kst != {us}:
        return (f"전송 시각의 미국 거래일({us})과 KST 날짜({'/'.join(sorted(kst))})가 달라, 주문내역 날짜 계약이 검증되기 "
                "전에는 주문내역 행을 이 주문으로 귀속할 수 없습니다. KST 날짜와 미국 거래일이 같은 구간"
                "(정규장 시작 ~ KST 자정 2분 전)에만 검증 매도를 보냅니다.")
    return None


def send_window_problem(t) -> str | None:
    """전송 허용 시각 (사전 점검·실행 선점). 대조의 귀속 판정(attribution_window_problem)과 같은 기준이다."""
    return attribution_window_problem(t)


def _normalized_shift(t, us_day) -> float:
    """ExecutionEvidence.normalize 의 ordered_at = ord_dt(미국 거래일) + ord_time(KST). 전송 시각 t 의 주문이 가질 정규화 시각과
    t 의 차이 (KST 자정 이후 접수면 -86400, 아니면 0). 정확히 이 차이만 보정한다 (임의의 하루 차이 허용 금지)."""
    hhmmss = datetime.fromtimestamp(t, KST).strftime("%H:%M:%S")
    expected = datetime.strptime(us_day + " " + hhmmss, "%Y%m%d %H:%M:%S").replace(tzinfo=KST).timestamp()
    return expected - int(t)


def preflight(*, broker, journal: VerifyJournal, settings, ticker, now) -> dict:
    """증권사 조회 전용 점검. 통과하면 전송 계획(dict), 아니면 VerifyRefused. 주문·저널 쓰기 없음 (승인 발급은 journal.issue)."""
    ticker = _ticker(ticker)
    attempts = journal.gate(ticker)

    mc = market_clock(now(), settings)
    if not mc.before_cutoff:
        raise VerifyRefused("정규장 개장 중(마감 cutoff 이전)이 아닙니다.")
    problem = send_window_problem(now())
    if problem:
        raise VerifyRefused(problem)

    # 관측 시각: 조회마다 요청 시작 시각을 기록한다 (응답 데이터는 그 시각보다 오래되지 않았다고 확정할 수 없으므로
    # 가장 이른 값으로 본다). 신선도는 전체 완료 시각이 아니라 가장 오래된 필수 관측 시각으로 판단한다.
    observed = {}
    # 잔고: 완전한 조회에서 정확히 한 행, 보유·매도가능 1주 이상 (불완전하면 0주로 추정하지 않는다)
    try:
        observed["holdings"] = now()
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

    # 주문내역: 당일·전일(day_orders)과 미국 거래일 전체 내역. 미체결·불명 주문, 같은 종목 매도 이력이 있으면 거부한다
    # (검증 주문의 체결·잔고 변화를 다른 매도와 구분할 수 없음). 사전 점검 시점에 있던 주문번호는 대조에서 제외한다.
    days = _history_days(now())
    try:
        observed["day_orders"] = now()
        recent = broker.day_orders(ticker)
        day_rows = []
        for d in days:
            observed[f"order_history:{d}"] = now()
            day_rows += [r for r in broker.order_history(d) if r.get("ticker") == ticker]
    except Exception as exc:
        raise VerifyRefused(f"주문내역 조회 실패: {exc}") from exc
    rows = recent + day_rows
    # 상태·수량 공통 판정 (자동손절 외부 주문 판정과 같은 규칙): 종결(closed)이 아닌 행은 방향과 무관하게 거부한다.
    # 무효주문·취소완료라도 잔여가 남은 모순 행, 해석 불가 행도 여기서 거부된다 (fail closed).
    open_rows = [(r, OC.classify(r)) for r in rows]
    open_rows = [(r, c) for r, c in open_rows if c[0] != OC.CLOSED]
    if open_rows:
        raise VerifyRefused(f"{ticker}: 미체결·상태 불명·상태 수량 모순 주문이 있습니다 ("
                            + ", ".join(f"{r.get('order_number')} {c[0]}: {c[1]}" for r, c in open_rows) + ").")
    # 이전 검증 시도: 새 승인이 있어도, 주문번호가 있는 이전 시도는 증권사 주문내역에서 그 주문의 체결 0주 종결을
    # 다시 확인해야 새로 보낸다 (저널 CANCELLED·REJECTED 만으로 브로커에 살아 있는 주문이 없다고 보지 않는다).
    own_closed = _prior_attempts_closed(broker, attempts, observed, now, rows)
    sells = [r for r in rows if r.get("side") != "BUY" and tuple(_order_key(r)) not in own_closed]
    if sells:
        raise VerifyRefused(f"{ticker}: 당일·전일 같은 종목 매도(또는 방향 불명) 주문 이력이 있어 검증 주문의 체결·잔고를 "
                            f"구분할 수 없습니다 ({', '.join(str(r['order_number']) for r in sells)}).")
    preexisting = sorted({tuple(_order_key(r)) for r in rows})

    # 시세: 거래소를 하나로 확정한 응답과 재조회 응답이 모두 유효하고 서로 일치해야 한다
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

    # 지정가: 자동 손절 LIVE 와 같은 기준가·슬리피지 계산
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
        "observed_at": observed, "oldest_observed_at": min(observed.values()),
        "us_day": _us_day(now()), "history_days": days, "preexisting_orders": [list(k) for k in preexisting],
        "journal_id": journal.identity["id"],
        "attempts_seen": _attempts_snapshot(attempts),
    }


def _attempts_snapshot(attempts) -> list:
    return [[a["id"], a["state"], a.get("order_number")] for a in attempts]


def _prior_attempts_closed(broker, attempts, observed, now, seen_rows) -> set:
    """주문번호가 있는 이전 시도마다 그 거래일 주문내역에서 귀속 행 하나를 찾고, 그 키의 **모든 관측**(그 거래일 내역 +
    사전 점검의 당일 주문·주문내역 조회)이 식별·저널과 같은 종결 상태·체결 0주를 보여야 한다. 하나라도 확인하지 못하면
    VerifyRefused (빈 응답·반영 지연을 종결 증거로 쓰지 않고, 한 조회의 취소 행으로 다른 조회의 체결 행을 가리지 않는다).
    확인된 키 집합."""
    keys = set()
    for a in attempts:
        if not a.get("order_number"):
            continue                                            # 전송 전 거부·미전송: 증권사 주문 없음
        try:
            number = normalize_order_number(a["order_number"])
            day = _us_day(a["sent_at"])
            observed.setdefault(f"order_history:{day}", now())
            rows = [r for r in broker.order_history(day) if r.get("order_number") == number]
        except Exception as exc:
            raise VerifyRefused(f"이전 검증 시도 #{a['id']} 주문내역 조회 실패: {exc}") from exc
        why = None
        if a["state"] not in ("CANCELLED", "REJECTED"):
            why = f"저널 상태 {a['state']}"
        elif attribution_window_problem(a["sent_at"]):
            why = "날짜 경계 구간 전송이라 귀속 불명"
        elif len(rows) != 1:
            why = f"그 거래일 같은 번호 행 {len(rows)}개"
        else:
            for r in rows + [r for r in seen_rows if tuple(_order_key(r)) == (day, number)]:
                kind, detail = OC.classify(r)
                why = _identity_problem(r, a)
                if not why and (kind != OC.CLOSED or r.get("state") != a["state"]
                                or (OC.quantities(r) or (0, 1, 0))[1]):
                    why = f"저널 {a['state']} 과 다른 브로커 상태: {detail}"
                if why:
                    break
        if why:
            raise VerifyRefused(f"이전 검증 시도 #{a['id']} 의 체결 0주 종결을 증권사 주문내역으로 다시 확인할 수 없습니다"
                                f" ({why}). 새 승인이 있어도 추가 매도를 보내지 않습니다.")
        keys.add((day, number))
    return keys


def _price_problem(approved: Decimal, plan, settings) -> str | None:
    current = Decimal(plan["limit_price"])
    if approved > Decimal(plan["ref_price"]):
        return (f"승인 가격 {approved} 가 현재 기준가 {plan['ref_price']} 보다 높아 체결 검증이 되지 않습니다. "
                "preflight 를 다시 실행해 새 가격으로 승인받으세요.")
    if abs(approved - current) / current * 100 > PRICE_TOLERANCE_PCT:
        return (f"승인 가격 {approved} 와 현재 계산 지정가 {current} 차이가 {PRICE_TOLERANCE_PCT}% 를 넘습니다. "
                "preflight 를 다시 실행해 새 가격으로 승인받으세요.")
    if approved * VERIFY_QTY > settings.max_order_notional_usd:     # 실제 전송 가격·수량 기준
        return f"전송 금액 {approved * VERIFY_QTY} 가 주문 금액 상한 {settings.max_order_notional_usd} 를 넘습니다."
    return None


# ── 실행 ───────────────────────────────────────────────────────────────
def execute(*, broker, journal: VerifyJournal, settings, ticker, price, approval, now) -> dict:
    """승인 확인 → 사전 점검 재실행 → 선점 트랜잭션에서 전 조건 재확인·시도/승인/잠금 커밋 → ust20001 1회 전송."""
    ticker, price = _ticker(ticker), _price(price)
    parsed = parse_approval(approval, ticker, price)
    problem = journal.approval_problem(approval, parsed, now())
    if problem:
        raise VerifyRefused(problem)
    reason = order_switch_block_reason()
    if reason:
        raise VerifyRefused(reason)
    if getattr(broker, "orders", None) is None:
        raise VerifyRefused("주문 가능한 브로커가 아닙니다 (조회 전용).")
    plan = preflight(broker=broker, journal=journal, settings=settings, ticker=ticker, now=now)
    approved = Decimal(price)
    problem = _price_problem(approved, plan, settings)
    if problem:
        raise VerifyRefused(problem)
    attempt = _claim(journal, settings, plan, approved, approval, parsed, now)
    # 선점 커밋 직후 전송한다: 이 사이에 다른 조회·DB 작업을 두지 않는다.
    aid = attempt["id"]
    try:
        res = broker.sell(ticker, plan["exchange"], VERIFY_QTY, approved)
    except OrderRejected as exc:
        journal.transition(aid, now(), frm="SENDING", to="REJECTED", evidence=[("reject", str(exc)[:200])])
    except OrderUnknown as exc:
        journal.transition(aid, now(), frm="SENDING", to="UNKNOWN", evidence=[("unknown", str(exc)[:200])])
    except KiwoomError as exc:            # 전송 전 입력 검증 실패: 증권사로 나가지 않음
        journal.transition(aid, now(), frm="SENDING", to="NOT_SENT", evidence=[("not_sent", str(exc)[:200])])
    except Exception as exc:              # 전송 여부 불명
        journal.transition(aid, now(), frm="SENDING", to="UNKNOWN",
                           evidence=[("unknown", f"{type(exc).__name__}: {str(exc)[:200]}")])
    else:
        number = str((res or {}).get("order_number") or "").strip()
        if number:
            journal.transition(aid, now(), frm="SENDING", to="SUBMITTED", order_number=number,
                               order_date=plan["us_day"], evidence=[("submitted", {"order_number": number})])
        else:
            journal.transition(aid, now(), frm="SENDING", to="UNKNOWN",
                               evidence=[("unknown", "접수 응답에 주문번호가 없습니다")])
    attempt = journal.attempt(aid)
    journal.write_attempt_evidence(aid, {"phase": "execute", "attempt": attempt})
    return attempt


def _claim(journal: VerifyJournal, settings, plan, approved: Decimal, approval, parsed, now) -> dict:
    ticker = plan["ticker"]
    with journal.tx() as db:
        attempts = journal.gate_db(db, ticker)                      # 식별·이력(파일)·긴급 중지·잠금·한도·경합
        if _attempts_snapshot(attempts) != plan.get("attempts_seen"):
            # 사전 점검이 브로커와 대조한 시도 이력과 다르다 (그 사이 다른 실행이 보내거나 대조함). 다시 사전 점검.
            raise VerifyRefused("사전 점검 이후 검증 시도 이력이 바뀌었습니다. preflight 부터 다시 실행하세요.")
        # 최종 확인 시각: 쓰기 잠금 대기와 저널·증거 파일 확인을 모두 끝낸 뒤 현재 시각을 다시 읽는다. 이 아래의 시각
        # 의존 조건(cutoff·세션·승인 만료·관측 신선도·시세 나이)은 모두 이 시각으로 판단하고, 이후에는 기록·커밋만 한다.
        t = now()
        kill = AutoStopStore._kill(db)
        if kill:
            raise VerifyRefused(f"전체 긴급 중지 중이라 검증 매도를 보내지 않습니다: {kill.get('reason') or ''}")
        reason = order_switch_block_reason()
        if reason:
            raise VerifyRefused(reason)
        mc = market_clock(t, settings)
        if not mc.before_cutoff:
            raise VerifyRefused("정규장 마감 cutoff 이 지나 검증 매도를 보내지 않습니다.")
        problem = send_window_problem(t)
        if problem:
            raise VerifyRefused(problem)
        if mc.session.day.isoformat() != plan["session_day"]:
            raise VerifyRefused("사전 점검과 다른 정규장 세션입니다.")
        problem = journal.approval_problem_db(db, approval, parsed, t, plan["session_day"])
        if problem:
            raise VerifyRefused(problem)
        observed = plan.get("observed_at") or {}
        if not {"holdings", "day_orders"} <= set(observed):
            raise VerifyRefused("잔고·주문내역 관측 시각 기록이 없습니다 (fail closed).")
        oldest = min(float(v) for v in observed.values())
        if not 0 <= t - oldest <= SNAPSHOT_MAX_AGE_SEC:
            raise VerifyRefused(f"사전 점검 잔고·주문내역의 가장 오래된 관측({oldest:.0f})이 {t - oldest:.0f}초 전입니다 "
                                f"(한도 {SNAPSHOT_MAX_AGE_SEC}초). 다시 실행하세요.")
        q = Quote(ticker, plan["exchange"], Decimal(plan["quote_price"]), plan["quote_as_of"], plan["quote_source"])
        found = validate_detail(q, t, mc, settings, expect=(ticker, plan["exchange"]))
        if found:
            raise VerifyRefused(f"{ticker}: 전송 직전 시세가 유효하지 않습니다 ({found[0]}: {found[1]}).")
        problem = _price_problem(approved, plan, settings)
        if problem:
            raise VerifyRefused(problem)
        if int(plan["held"]) < VERIFY_QTY or int(plan["sellable"]) < VERIFY_QTY:
            raise VerifyRefused(f"{ticker}: 보유·매도가능 1주 미만입니다.")
        n = max((a["id"] for a in attempts), default=0) + 1
        attempt = {"id": n, "contract": CONTRACT, "account_profile": ACCOUNT, "ticker": ticker,
                   "exchange": plan["exchange"], "qty": VERIFY_QTY, "limit_price": str(approved),
                   "approval": approval, "state": "SENDING", "order_number": None, "order_date": None,
                   "created_at": t, "sent_at": t, "updated_at": t, "preflight": plan, "details": {}}
        try:
            db.execute("INSERT INTO auto_stop_runtime(key,value,updated_at) VALUES(?,?,?)",
                       (APPROVAL_PREFIX + approval, _j({"attempt": n, "at": t}), t))
            db.execute("INSERT INTO auto_stop_runtime(key,value,updated_at) VALUES(?,?,?)",
                       (ATTEMPT_PREFIX + str(n), _j(attempt), t))
        except sqlite3.IntegrityError as exc:
            raise VerifyRefused("이미 사용된 승인 문자열이거나 같은 시도 번호가 있습니다.") from exc
        _put(db, ISSUED_PREFIX + parsed["nonce"], None, t)          # 발급 승인 소진
        _set_lock(db, t, attempt)
        return attempt


# ── 대조 ───────────────────────────────────────────────────────────────
def _identity_problem(row, a) -> str | None:
    if row.get("ticker") != a["ticker"]:
        return f"종목 불일치 ({row.get('ticker')})"
    if row.get("side") != "SELL":
        return f"방향 불일치 ({row.get('side')})"
    if row.get("account") != ACCOUNT:
        return f"계좌 불일치 ({row.get('account')})"
    try:
        if int(row.get("quantity")) != VERIFY_QTY:
            return f"수량 불일치 ({row.get('quantity')})"
        if Decimal(str(row.get("price"))) != Decimal(a["limit_price"]):
            return f"가격 불일치 ({row.get('price')})"
        at = float(row["ordered_at"])
    except (TypeError, ValueError, KeyError, InvalidOperation):
        return "주문내역 필드를 해석할 수 없습니다"
    lo, hi = a["sent_at"] + SEND_WINDOW[0], a["sent_at"] + SEND_WINDOW[1]
    # ord_dt 는 미국 거래일, ord_time 은 KST 라 KST 자정 이후 접수분은 하루 앞선 시각으로 정규화된다. 그 차이만 보정한다.
    shift = _normalized_shift(a["sent_at"], _us_day(a["sent_at"]))
    if not lo <= at - shift <= hi:
        return "주문 시각이 전송 시각과 맞지 않습니다"
    return None


def reconcile(*, broker, journal: VerifyJournal, now, attempt_id=None) -> dict:
    """주문내역(ust21150)·잔고로 접수·체결·잔고 변화를 대조한다. 증권사 조회만(주문·취소 없음), 저널에 상태·증거 기록."""
    with journal.tx() as db:
        rows = journal.check_history_db(db)
    if not rows:
        raise VerifyRefused("검증 시도 기록이 없습니다.")
    a = next((r for r in rows if r["id"] == attempt_id), None) if attempt_id else rows[-1]
    if a is None:
        raise VerifyRefused(f"검증 시도 #{attempt_id} 가 없습니다.")
    aid, ticker, t = a["id"], a["ticker"], now()
    pre = {tuple(k) for k in a["preflight"].get("preexisting_orders", [])}
    us_day = _us_day(a["sent_at"])
    report = {"phase": "reconcile", "attempt_id": aid, "checked_at": t, "state_before": a["state"], "us_day": us_day}

    if a["state"] in ("SENDING", "UNKNOWN"):
        # 주문번호가 없어 자동 채택하지 않는다. 사람이 확인할 수 있게 후보만 기록한다 (상태·잠금 불변).
        try:
            cands = [r for d in _history_days(a["sent_at"]) for r in broker.order_history(d)
                     if r.get("ticker") == ticker and r.get("side") != "BUY" and tuple(_order_key(r)) not in pre]
        except Exception as exc:
            cands, report["lookup_error"] = [], str(exc)[:200]
        report.update(candidates=cands, verdict="manual_review",
                      note="결과 불명 주문은 자동 채택·재전송하지 않습니다. 증권사 앱 주문내역으로 확인하세요.")
        journal.add_evidence(aid, t, "reconcile", {"verdict": "manual_review", "candidates": len(cands)})
    elif a["state"] in ("SUBMITTED", "FILLED"):
        target, verdict, extra = _judge(broker, a, pre, us_day, report, now)
        report["verdict"] = verdict
        if target is not None and target != a["state"]:
            ok = journal.transition(aid, now(), frm=a["state"], to=target, evidence=extra)
            if not ok:
                # 다른 대조가 먼저 상태를 바꿨다. 이 호출의 판정은 확정되지 않았으므로 확정된 저널 상태를 그대로 보고한다.
                final = journal.attempt(aid)
                report.update(verdict="concurrent_change", intended=verdict,
                              note=f"다른 대조가 상태를 {final['state']} 로 바꿔 이 판정({verdict})을 기록하지 않았습니다. "
                                   "저널 상태 기준으로 다시 대조하세요.")
        journal.add_evidence(aid, now(), "reconcile", {"verdict": report["verdict"]})
    else:
        report["verdict"] = {"VERIFIED": "verified"}.get(a["state"], "terminal")
    report["attempt"] = journal.attempt(aid)
    if report["verdict"] == "verified" and report["attempt"]["state"] != "VERIFIED":
        report.update(verdict="concurrent_change", note="저널 확정 상태가 VERIFIED 가 아닙니다.")
    report["lock"] = journal.lock()
    report["contract_flag"] = ("검증 플래그(AUTO_STOP_US_VERIFIED_CONTRACTS 에 UST20001_SELL)는 이 스크립트가 바꾸지 "
                               "않습니다. 증거 확인 후 별도 승인으로 운영자가 추가합니다.")
    journal.write_attempt_evidence(aid, report)
    return report


def _own_signature(r):
    """같은 주문으로 귀속한 관측끼리 비교하는 전체 신원·상태: 어느 하나라도 다르면 같은 관측이라고 보지 않는다."""
    try:
        price = Decimal(str(r.get("price")))                 # 수치 비교 (49.75 == 49.750)
        if not price.is_finite():
            raise InvalidOperation
    except (InvalidOperation, ValueError):
        price = ("unparseable", repr(r.get("price")))        # 해석 불가 값은 어떤 유효 가격과도 같지 않다
    try:
        at = float(r.get("ordered_at"))
    except (TypeError, ValueError):
        at = repr(r.get("ordered_at"))
    return (str(r.get("order_number")), str(r.get("ticker")), str(r.get("side")), str(r.get("account")), price, at,
            str(r.get("state")), OC.quantities(r))


def _ticker_signature(rows, ticker):
    return sorted((tuple(_order_key(r)), str(r.get("side")), str(r.get("state")), OC.quantities(r))
                  for r in rows if r.get("ticker") == ticker)


def _judge(broker, a, pre, us_day, report, now):
    """대조 판정 (읽기만). 반환 (목표 상태 | None, verdict, 전이 증거). 모든 관측을 모은 뒤 충돌을 확인하고 나서만
    FILLED·VERIFIED·CANCELLED·REJECTED 같은 잠금 해제 상태를 정한다. 불확실·모순은 REVIEW (잠금 유지).

    공통 원칙 (2026-12-08 Codex 재리뷰 d1908a4): 귀속 불명·상태 충돌·수량 불일치·조회 기간 누락 → 잠금 해제 금지,
    체결 증거 부족 → 검증 보류, 빈 응답·반영 지연 → 종결 증거 아님."""
    target, verdict, extra = _judge_rows(broker, a, pre, us_day, report, now)
    amb = attribution_window_problem(a["sent_at"])
    if amb and target is not None and target != "REVIEW":
        # 날짜 경계 구간에 보낸 주문: 어느 날짜 행도 현재 주문으로 귀속할 수 없다 (하루 전 같은 시각·번호 주문과 구분 불가).
        report.update(intended=verdict, note=f"{amb} — 사람이 증권사 주문내역을 확인해야 합니다. 잠금을 유지합니다.")
        return "REVIEW", "review", [("review", {"reason": "attribution_window", "intended": verdict})]
    return target, verdict, extra


def _judge_rows(broker, a, pre, us_day, report, now):
    ticker, t = a["ticker"], report["checked_at"]

    def review(why, rows=None):
        report["note"] = f"{why} — 사람이 증권사 주문내역을 확인해야 합니다. 잠금을 유지합니다."
        return "REVIEW", "review", [("review", {"reason": why, "rows": rows})]

    # 조회 기간: 전송 시각과 대조 시각 각각의 미국 거래일·KST 날짜 (날짜 계약이 어느 쪽이든 그 사이 주문을 모두 포함).
    days = sorted(set(_history_days(a["sent_at"])) | set(_history_days(t)))

    def read(partial=None):
        """조회별 결과를 partial 에 쌓으며 읽는다 (중간 실패 시 이미 읽은 행을 버리지 않기 위함)."""
        partial = {} if partial is None else partial
        paged = "sink" in inspect.signature(broker.order_history).parameters
        for d in days:
            page_sink = partial.setdefault(f"{d}:partial", [])  # 페이지 단위로 받은 행 (중간 실패 시에도 남음)
            partial[d] = broker.order_history(d, sink=page_sink) if paged else broker.order_history(d)
        sink = partial.setdefault("day_orders:partial", [])
        if "sink" in inspect.signature(broker.day_orders).parameters:
            recent = broker.day_orders(ticker, sink=sink)       # 날짜별 결과를 받는 즉시 sink 에 남긴다
        else:
            recent = broker.day_orders(ticker)                  # sink 미지원 조회기 (모의)
        partial["day_orders"] = recent
        return {d: partial[d] for d in days}, recent

    key, new = None, (lambda r: tuple(_order_key(r)) not in pre)          # noqa: E731
    # 이미 FILLED 인 시도: 저널에 저장한 체결 근거 행이 기준이다. 새 관측은 그 서명(접수 시각 포함)과 같아야 한다.
    stored = {_own_signature(f["row"]) for f in (a.get("details") or {}).get("fill", []) if f.get("row")}
    anchor = next(iter(stored)) if len(stored) == 1 else None
    partial = {}
    try:
        number = normalize_order_number(a["order_number"])
        key = (us_day, number)
        history, recent = read(partial)
    except Exception as exc:
        report["lookup_error"] = str(exc)[:200]
        if a["state"] == "FILLED" and key is not None:
            # 이미 FILLED(잠금 해제)인 시도: 중간 실패 전에 읽은 원주문 번호 행이 전량 체결과 충돌하면 조회 실패와 무관하게
            # REVIEW 로 다시 잠근다. SUBMITTED 는 잠금이 유지되므로 상태를 바꾸지 않는다.
            bad = [r for rows in partial.values() for r in rows if r.get("order_number") == number and (
                (tuple(_order_key(r)) != key and new(r)) or (tuple(_order_key(r)) == key and (
                    _identity_problem(r, a) or OC.classify(r)[0] != OC.CLOSED or str(r.get("state")) != "FILLED"
                    or anchor is None or _own_signature(r) != anchor)))]
            if bad:
                return review("FILLED 기록 뒤 조회(일부)에서 전량 체결과 충돌하는 관측이 있습니다", bad)
        return None, "unmatched", None
    report["history_days"] = days

    def own(history, recent):
        """원주문 관측: (주 조회 행, 같은 키 다른 조회 행, 다른 거래일 같은 번호 행, 전체 행)."""
        everything = [r for rows in history.values() for r in rows] + list(recent)
        primary = [r for r in history[us_day] if r.get("order_number") == number]
        mirror = [r for r in recent if tuple(_order_key(r)) == key]
        other = [r for r in everything if r.get("order_number") == number and tuple(_order_key(r)) != key and new(r)]
        return primary, mirror, other, everything

    def own_problem(primary, mirror, other):
        """원주문 귀속·식별·관측 일치 문제 (없으면 None). 첫 조회와 잔고 확인 뒤 재조회에 같은 판정을 쓴다."""
        if not primary:
            return "미국 거래일 주문내역에는 없는 주문번호가 다른 조회에서 보입니다", mirror + other
        if len(primary) > 1:
            return "같은 거래일·주문번호 행이 여러 개입니다", primary
        if key in pre:
            return "사전 점검 때 이미 있던 거래일·주문번호입니다", primary
        if other:
            return "같은 주문번호가 다른 거래일 행으로도 보입니다 (주문내역 거래일 계약 불명확)", other
        for r in primary + mirror:
            problem = _identity_problem(r, a)
            if problem:
                return f"주문 식별 불일치: {problem}", [r]
        if len({_own_signature(r) for r in primary + mirror}) > 1:
            return "같은 거래일·주문번호의 조회 결과(상태·수량·가격·계좌·시각)가 서로 다릅니다", primary + mirror
        return None

    primary, mirror, other_date, everything = own(history, recent)
    report.update(order_rows=primary, mirror_rows=mirror, other_date_rows=other_date)
    if not primary and not mirror and not other_date:
        return None, "unmatched", None                                     # 빈 응답은 종결 증거가 아니다
    found = own_problem(primary, mirror, other_date)
    if found:
        return review(*found)
    row = primary[0]
    if a["state"] == "FILLED" and (anchor is None or _own_signature(row) != anchor):
        return review("FILLED 로 기록한 체결 근거 행과 지금 관측(상태·수량·가격·계좌·접수 시각)이 다릅니다",
                      [row] + [f.get("row") for f in (a.get("details") or {}).get("fill", [])])
    kind, why = OC.classify(row)
    state = str(row.get("state"))
    if kind in (OC.CONTRADICTION, OC.UNRESOLVED):
        return review(f"주문 상태를 확정할 수 없습니다: {why}", [row])
    if state == "FILLED":
        fill = [("fill", {"row": row})]
        if _us_day(t) != us_day:
            # 검증 완료 가능 기간: 전송과 같은 미국 거래일. 그 뒤에는 중간 거래일 전체의 주문·체결을 확정해 잔고 변화를
            # 귀속할 수 없으므로 VERIFIED 로 만들지 않는다 (체결 자체는 FILLED 로 기록, 사람이 증거 확인).
            report["note"] = (f"체결은 확인됐지만 대조일({_us_day(t)})이 전송 거래일({us_day})과 달라 그 사이 거래 전체로 "
                              "잔고 변화를 귀속할 수 없습니다. VERIFIED 로 만들지 않습니다 (FILLED 유지, 사람이 증거 확인).")
            return "FILLED", "verify_window_passed", fill
        others = [r for r in everything if r.get("ticker") == ticker and tuple(_order_key(r)) != key and new(r)]
        if others:
            report.update(other_orders=others,
                          note="검증 주문 외 같은 종목 주문이 있어 잔고 변화를 검증 주문으로 귀속할 수 없습니다.")
            return "FILLED", "balance_unattributable", fill
        bal = _balance_check(broker, a)
        report.update(bal)
        if bal["verdict"] != "verified":
            return "FILLED", bal["verdict"], fill
        # 잔고 조회 뒤 주문내역을 다시 읽는다. 원주문은 첫 조회와 같은 판정(귀속·식별·관측 일치)을 다시 통과하고 여전히
        # 같은 전량 체결이어야 한다. 아니면 체결 증거가 흔들린 것이므로 REVIEW (잠금 유지).
        partial = {}
        try:
            history2, recent2 = read(partial)
        except Exception as exc:
            # 재조회가 불완전하면 체결 증거와 충돌하는지 판단할 수 없다. 이미 읽은 원주문 행이 충돌하면 REVIEW, 아니면
            # 상태를 바꾸지 않는다 (잠금 유지, 다시 대조).
            seen = [r for k, rows in partial.items() for r in rows if r.get("order_number") == number]
            bad = [r for r in seen if _own_signature(r) != _own_signature(row)]
            if bad:
                return review("잔고 확인 뒤 재조회(일부)에서 검증 주문 관측이 첫 조회와 다릅니다", bad)
            report.update(lookup_error=str(exc)[:200],
                          note="잔고 확인 뒤 주문내역 재조회가 끝나지 않아 체결 증거를 확정하지 않습니다. 상태·잠금 유지, 다시 대조하세요.")
            return None, "reread_incomplete", None
        primary2, mirror2, other2, after = own(history2, recent2)
        found = own_problem(primary2, mirror2, other2)
        if found:
            return review(f"잔고 확인 뒤 재조회: {found[0]}", found[1])
        changed = [r for r in primary2 + mirror2 if _own_signature(r) != _own_signature(row)]
        if changed:
            return review("잔고 확인 뒤 재조회에서 검증 주문 관측(상태·수량·가격·계좌·시각)이 첫 조회와 다릅니다",
                          [row] + changed)
        # 대조가 길어져 거래일·조회 기간이 바뀌었으면 마지막 조회 시각 기준으로 다시 판단한다.
        t_end = now()
        if _us_day(t_end) != us_day:
            report["note"] = "대조 중 미국 거래일이 바뀌어 잔고를 전송 거래일에 귀속할 수 없습니다 — VERIFIED 보류."
            return "FILLED", "verify_window_passed", fill
        if not set(_history_days(t_end)) <= set(days):
            report["note"] = "대조 중 조회해야 할 날짜가 늘었습니다 — VERIFIED 보류, 다시 대조하세요."
            return "FILLED", "balance_unattributable", fill
        if _ticker_signature(after, ticker) != _ticker_signature(everything, ticker):
            report.update(note="잔고 확인 전후 같은 종목 주문내역이 달라 잔고 변화를 귀속할 수 없습니다 — VERIFIED 보류.")
            return "FILLED", "balance_unattributable", fill
        return "VERIFIED", "verified", fill + [("verified", {"balance": bal["balance"], "history_days": days})]
    if a["state"] == "FILLED":
        return review(f"FILLED 기록과 다른 주문 상태: {why}", [row])
    if kind == OC.LIVE:
        report["note"] = "미체결입니다. 스크립트는 취소하지 않습니다. 필요하면 증권사 앱에서 수동 취소 후 다시 대조하세요. 잠금을 유지합니다."
        return None, "open", None
    if state == "CANCELLED":
        return "CANCELLED", "cancelled_unfilled", [("cancelled", {"row": row})]
    if state == "REJECTED":
        return "REJECTED", "rejected", [("rejected", {"row": row})]
    return review(f"검증 주문에 예상하지 못한 상태: {why}", [row])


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
            "note": "체결은 확인됐지만 잔고가 사전 보유 - 1 과 다릅니다. 잔고 반영 후 다시 대조하세요."}


SENT_CLASS = {"SENDING": "전송 여부 불명(선점 후 중단 가능)", "UNKNOWN": "전송 여부 불명", "SUBMITTED": "전송됨(접수)",
              "REVIEW": "전송됨(확인 필요)", "FILLED": "전송됨(체결)", "VERIFIED": "전송됨(검증 완료)",
              "CANCELLED": "전송됨(취소 확정)", "REJECTED": "전송 거부", "NOT_SENT": "미전송"}


def status(journal: VerifyJournal) -> dict:
    """읽기 전용 상태 (긴급 중지 시 이미 전송된 시도와 미전송 시도를 구분해 보여준다)."""
    with journal.tx() as db:
        attempts = journal._attempts_db(db)
        kill = AutoStopStore._kill(db)
        try:
            lock = verify_lock_db(db)
        except VerifyLockUnreadable as exc:
            lock = {"unreadable": str(exc)}
    problem = journal.history_problem(attempts) if journal.identity else "검증 식별자 없음 (init 필요)"
    return {"journal": str(journal.path), "identity": journal.identity, "evidence_dir": str(journal.evidence_dir),
            "kill_switch": kill, "lock": lock, "history_problem": problem,
            "attempts": [{**a, "broker_sent": SENT_CLASS.get(a["state"])} for a in attempts],
            "block_reason": VerifyJournal.block_reason(attempts, lock)}
