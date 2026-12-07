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

from trading.auto_stop.buy_guard import AutoStopJournalUnreadable, auto_stop_buy_block_db
from trading.auto_stop.quotes import (MIN_AUTO_PRICE, Quote, QuoteUnavailable, consistent, limit_price,
                                      reference_price, validate_detail)
from trading.auto_stop.schema import schema_block_reason
from trading.auto_stop.store import (EVENT_OPEN_STATES, POSITION_LIVE_STATES, UNRESOLVED, AutoStopStore,
                                     ScannerJournalUnreadable, _in)
from trading.auto_stop.us_calendar import market_clock, ny_date
from trading.auto_stop.verify_lock import VERIFY_LOCK_KEY, VerifyLockUnreadable, verify_lock_db
from trading.kiwoom_execution_evidence import order_number as normalize_order_number
from trading.kiwoom_orders import OrderRejected, OrderUnknown
from trading.kiwoom_readonly import KiwoomError

CONTRACT = "UST20001_SELL"
ACCOUNT = "account1"
VERIFY_QTY = 1
EXCLUDED_TICKERS = frozenset({"CINF", "EVRG"})       # 사용자 지정: 관리 중 종목은 검증 대상에서 제외
PRICE_TOLERANCE_PCT = Decimal("1")                    # 승인 가격과 전송 직전 계산 지정가의 허용 차이
MAX_ATTEMPTS = 3
SNAPSHOT_MAX_AGE_SEC = 30                             # 사전 점검(잔고·주문내역·시세) → 실행 선점까지 허용 시간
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


def preflight(*, broker, journal: VerifyJournal, settings, ticker, now) -> dict:
    """읽기 전용 점검. 통과하면 전송 계획(dict), 아니면 VerifyRefused. 주문·저널 쓰기 없음."""
    ticker = _ticker(ticker)
    attempts = journal.gate(ticker)

    mc = market_clock(now(), settings)
    if not mc.before_cutoff:
        raise VerifyRefused("정규장 개장 중(마감 cutoff 이전)이 아닙니다.")

    # 잔고: 완전한 조회에서 정확히 한 행, 보유·매도가능 1주 이상 (불완전하면 0주로 추정하지 않는다)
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

    # 주문내역: 당일·전일(day_orders)과 미국 거래일 전체 내역. 미체결·불명 주문, 같은 종목 매도 이력이 있으면 거부한다
    # (검증 주문의 체결·잔고 변화를 다른 매도와 구분할 수 없음). 사전 점검 시점에 있던 주문번호는 대조에서 제외한다.
    try:
        recent = broker.day_orders(ticker)
        day_rows = [r for r in broker.order_history(_us_day(now())) if r["ticker"] == ticker]
    except Exception as exc:
        raise VerifyRefused(f"주문내역 조회 실패: {exc}") from exc
    rows = recent + day_rows
    open_rows = [r for r in rows if r["state"] in ("OPEN", "PARTIAL", "UNKNOWN", "MODIFIED")]
    if open_rows:
        raise VerifyRefused(f"{ticker}: 미체결·상태 불명 주문이 있습니다 "
                            f"({', '.join(str(r['order_number']) for r in open_rows)}).")
    # 이전 검증 시도의 주문 중 체결 0주로 취소·거부가 확정된 행만 예외 (잔고에 영향 없음, 대조에서는 제외 대상으로 기록).
    own_closed = set()
    for a in attempts:
        if a["state"] in ("CANCELLED", "REJECTED") and a.get("order_number"):
            try:
                own_closed.add(normalize_order_number(a["order_number"]))
            except KiwoomError:
                pass
    sells = [r for r in rows if r.get("side") != "BUY" and not (
        r.get("order_number") in own_closed and r.get("state") in ("CANCELLED", "REJECTED")
        and _quantities(r) == (0, 0))]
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
        "us_day": _us_day(now()), "preexisting_orders": [list(k) for k in preexisting],
        "journal_id": journal.identity["id"],
    }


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
        t = now()                                                   # 쓰기 잠금 획득 후 시각
        attempts = journal.gate_db(db, ticker)                      # 식별·이력·긴급 중지·잠금·한도·경합
        reason = order_switch_block_reason()
        if reason:
            raise VerifyRefused(reason)
        mc = market_clock(t, settings)
        if not mc.before_cutoff:
            raise VerifyRefused("정규장 마감 cutoff 이 지나 검증 매도를 보내지 않습니다.")
        if mc.session.day.isoformat() != plan["session_day"]:
            raise VerifyRefused("사전 점검과 다른 정규장 세션입니다.")
        problem = journal.approval_problem_db(db, approval, parsed, t, plan["session_day"])
        if problem:
            raise VerifyRefused(problem)
        if not 0 <= t - float(plan["checked_at"]) <= SNAPSHOT_MAX_AGE_SEC:
            raise VerifyRefused(f"사전 점검(잔고·주문내역·시세) 후 {SNAPSHOT_MAX_AGE_SEC}초가 지났습니다. 다시 실행하세요.")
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
    # ord_dt 는 미국 거래일, ord_time 은 KST 라 KST 자정 이후 접수분은 하루 앞선 시각으로 정규화된다.
    if not (lo <= at <= hi or lo <= at + 86400 <= hi):
        return "주문 시각이 전송 시각과 맞지 않습니다"
    return None


def _quantities(row):
    try:
        return int(row.get("filled_quantity")), int(row.get("remaining_quantity"))
    except (TypeError, ValueError):
        return None, None


def reconcile(*, broker, journal: VerifyJournal, now, attempt_id=None) -> dict:
    """주문내역(ust21150)·잔고로 접수·체결·잔고 변화를 대조한다. 읽기 전용 조회만, 주문·취소 없음."""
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

    def review(why, row=None):
        journal.transition(aid, now(), frm=("SUBMITTED", "FILLED"), to="REVIEW",
                           evidence=[("review", {"reason": why, "row": row})])
        report.update(verdict="review", note=f"{why} — 사람이 증권사 주문내역을 확인해야 합니다. 잠금을 유지합니다.")

    if a["state"] in ("SENDING", "UNKNOWN"):
        # 주문번호가 없어 자동 채택하지 않는다. 사람이 확인할 수 있게 후보만 기록한다 (상태·잠금 불변).
        try:
            cands = [r for r in broker.order_history(us_day) if r["ticker"] == ticker and r.get("side") == "SELL"
                     and tuple(_order_key(r)) not in pre]
        except Exception as exc:
            cands, report["lookup_error"] = [], str(exc)[:200]
        report.update(candidates=cands, verdict="manual_review",
                      note="결과 불명 주문은 자동 채택·재전송하지 않습니다. 증권사 앱 주문내역으로 확인하세요.")
        journal.add_evidence(aid, t, "reconcile", {"verdict": "manual_review", "candidates": len(cands)})
    elif a["state"] in ("SUBMITTED", "FILLED"):
        try:
            history = broker.order_history(us_day)
            number = normalize_order_number(a["order_number"])
        except Exception as exc:
            history, number, report["lookup_error"] = None, None, str(exc)[:200]
        if history is None:
            report["verdict"] = "unmatched"
        else:
            cands = [r for r in history if r.get("order_number") == number]
            report["order_rows"] = cands
            if not cands:
                report["verdict"] = "unmatched"
            elif len(cands) > 1:
                review("같은 주문번호 행이 여러 개입니다")
            else:
                row = cands[0]
                problem = ("사전 점검 때 이미 있던 주문번호입니다" if tuple(_order_key(row)) in pre
                           else _identity_problem(row, a))
                filled, remaining = _quantities(row)
                state = row.get("state")
                if problem:
                    review(f"주문 식별 불일치: {problem}", row)
                elif state == "FILLED" and filled == 1 and remaining == 0:
                    if a["state"] == "SUBMITTED":
                        journal.transition(aid, t, frm="SUBMITTED", to="FILLED", evidence=[("fill", {"row": row})])
                    others = [r for r in history if r.get("ticker") == ticker and r.get("order_number") != number
                              and tuple(_order_key(r)) not in pre]
                    try:
                        others += [r for r in broker.day_orders(ticker) if r.get("order_number") != number
                                   and tuple(_order_key(r)) not in pre]
                    except Exception as exc:
                        report["lookup_error"] = str(exc)[:200]
                        others = None
                    if others is None:
                        report["verdict"] = "attribution_unavailable"
                    elif others:
                        report.update(verdict="balance_unattributable", other_orders=others,
                                      note="검증 주문 외 같은 종목 주문이 있어 잔고 변화를 검증 주문으로 귀속할 수 없습니다.")
                    else:
                        report.update(_balance_check(broker, a))
                    if report["verdict"] == "verified":
                        journal.transition(aid, now(), frm="FILLED", to="VERIFIED",
                                           evidence=[("verified", {"balance": report["balance"]})])
                elif a["state"] == "FILLED":
                    review(f"FILLED 기록과 다른 주문 상태({state}, 체결 {filled}, 잔량 {remaining})", row)
                elif state == "OPEN" and filled == 0 and remaining == 1:
                    report.update(verdict="open", note="미체결입니다. 스크립트는 취소하지 않습니다. 필요하면 증권사 앱에서 "
                                                       "수동 취소 후 다시 대조하세요. 잠금을 유지합니다.")
                elif state == "CANCELLED" and filled == 0 and remaining == 0:
                    journal.transition(aid, t, frm="SUBMITTED", to="CANCELLED", evidence=[("cancelled", {"row": row})])
                    report["verdict"] = "cancelled_unfilled"
                elif state == "REJECTED" and filled == 0 and remaining == 0:
                    journal.transition(aid, t, frm="SUBMITTED", to="REJECTED", evidence=[("rejected", {"row": row})])
                    report["verdict"] = "rejected"
                else:
                    review(f"최종 상태와 수량이 맞지 않거나 예상하지 못한 상태({state}, 체결 {filled}, 잔량 {remaining})",
                           row)
        journal.add_evidence(aid, now(), "reconcile", {"verdict": report["verdict"]})
    else:
        report["verdict"] = {"VERIFIED": "verified"}.get(a["state"], "terminal")
    report["attempt"] = journal.attempt(aid)
    report["lock"] = journal.lock()
    report["contract_flag"] = ("검증 플래그(AUTO_STOP_US_VERIFIED_CONTRACTS 에 UST20001_SELL)는 이 스크립트가 바꾸지 "
                               "않습니다. 증거 확인 후 별도 승인으로 운영자가 추가합니다.")
    journal.write_attempt_evidence(aid, report)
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
