"""스캐너 후보 지정가 매수: 미국 → 자유투자(account1), 국내 → ISA(account4).

한 번의 사용자 확인으로 한 건의 지정가 매수만 보낸다. 상세 설계와 남은 제한은
docs/scanner_buy_orders.md를 따른다.

- 미리보기(PREPARED)는 영속 SQLite 저널에 먼저 기록하고 짧은 유효기간을 둔다.
- 전송 직전 같은 종목·지정가의 주문가능수량을 다시 확인한다.
- 전송 전 SENDING을 커밋한다. 응답 유실은 UNKNOWN으로 남기고 재전송하지 않는다.
- 같은 계좌·종목에 SENDING/UNKNOWN 주문이 있으면 새 주문을 받지 않는다(유일 인덱스).
- 접수(SUBMITTED)는 체결이 아니다. 체결 여부는 주문내역 대조로 따로 확인한다.
- account1 미국: 같은 종목의 자동손절 청산이 진행 중이면(트리거~청산 완료·미확정 해소) 매수하지 않는다.
  최종 선점(PREPARED→SENDING)은 BEGIN IMMEDIATE 쓰기 잠금 안에서 자동손절 상태 확인과 함께 커밋한다
  (trading/auto_stop/buy_guard.py, docs/auto_stop_sell.md "반대 방향 경쟁").
"""
from __future__ import annotations

import json
import logging
import sqlite3
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_HALF_UP
from zoneinfo import ZoneInfo

from trading.auto_stop.buy_guard import (
    AutoStopJournalUnreadable,
    auto_stop_buy_block_db,
    unreadable_block,
)
from trading.kiwoom_allocation_live_broker import KiwoomAllocationLiveBroker
from trading.kiwoom_domestic_execution_evidence import DomesticExecutionEvidence
from trading.kiwoom_domestic_execution_evidence import order_number as kr_order_number
from trading.kiwoom_execution_evidence import ExecutionEvidence
from trading.kiwoom_orders import KiwoomOrderClient, OrderRejected
from trading.kiwoom_readonly import REAL_BASE_URL, KiwoomError, KiwoomReadOnlyClient
from trading.order_permissions import OrderPermissionDenied, require_scanner_buy

NEW_YORK = ZoneInfo("America/New_York")
US_EXCHANGES = ("ND", "NY", "NA")
# 시장별 대상 계좌. web/kiwoom_sizing.TARGET_ACCOUNT_BY_MARKET과 같다.
MARKETS = {
    "US": {"account_profile": "account1", "account_name": "자유투자", "currency": "USD"},
    "KR": {"account_profile": "account4", "account_name": "ISA", "currency": "KRW"},
}
IN_FLIGHT_STATES = ("SENDING", "UNKNOWN")
PREVIEW_TTL_SECONDS = 120
# 매수 지정가가 현재가보다 이만큼 높으면 오입력으로 보고 차단한다.
MAX_ABOVE_CURRENT_PCT = Decimal("10")
LOW_LIMIT_WARN_PCT = Decimal("10")
STALE_QUOTE_WARN_SECONDS = 120
# 실행 중인 요청과 겹치지 않도록 SENDING은 이 시간이 지난 뒤에만 수동 정리할 수 있다.
SENDING_RESOLVE_AFTER_SECONDS = 120
# 저널 잠금 대기 상한(초). 넘으면 주문을 보내지 않고 거부한다.
DB_TIMEOUT_SECONDS = 15

logger = logging.getLogger(__name__)


def _auto_stop_live_from_env() -> bool:
    """자동손절 LIVE 활성 여부 (AUTO_STOP_US_MODE, 호출 시점에 다시 읽는다)."""
    from trading.auto_stop.settings import Settings
    return Settings.from_env().mode == "LIVE"


class ScannerBuyBlocked(Exception):
    """주문을 보내지 않았거나 보낼 수 없는 상태. 메시지는 사용자에게 보여준다."""


def kr_tick_size(price) -> int:
    """KRX 주식 호가단위(2023-01 개편 기준).

    ETF·ETN의 호가단위(2,000원 미만 1원, 이상 5원)는 같은 가격대 주식 호가단위의
    약수라서, 이 단위에 맞는 가격은 ETF·ETN에서도 유효하다.
    """
    for upper, tick in ((2_000, 1), (5_000, 5), (20_000, 10), (50_000, 50),
                        (200_000, 100), (500_000, 500)):
        if price < upper:
            return tick
    return 1_000


def _decimal(value, message) -> Decimal:
    try:
        result = Decimal(str(value).strip().replace(",", ""))
    except (InvalidOperation, ValueError) as exc:
        raise ScannerBuyBlocked(message) from exc
    if not result.is_finite():
        raise ScannerBuyBlocked(message)
    return result


def parse_limit_price(market, value) -> Decimal:
    price = _decimal(value, "지정가 형식이 올바르지 않습니다.")
    if price <= 0:
        raise ScannerBuyBlocked("지정가는 0보다 커야 합니다.")
    if market == "US":
        if price != price.quantize(Decimal("0.01")):
            raise ScannerBuyBlocked("미국주식 지정가는 소수점 둘째 자리까지만 입력할 수 있습니다.")
        return price.quantize(Decimal("0.01"))
    if price != price.to_integral_value():
        raise ScannerBuyBlocked("국내주식 지정가는 원 단위 정수로 입력해야 합니다.")
    tick = kr_tick_size(price)
    if int(price) % tick:
        raise ScannerBuyBlocked(f"국내주식 호가단위({tick:,}원)에 맞지 않는 지정가입니다.")
    return price.quantize(Decimal("1"))


def fmt_price(market, value) -> str:
    value = Decimal(str(value))
    return f"${value:,.2f}" if market == "US" else f"{int(value):,}원"


def _valid_ticker(market, ticker) -> bool:
    if market == "US":
        return bool(ticker) and len(ticker) <= 12 and ticker.isascii() and ticker.replace(".", "").isalnum()
    return len(ticker) == 6 and ticker.isascii() and ticker.isalnum()  # KRX codes may be alphanumeric


class Account1LiveBroker:
    """account1 실계좌 미국주식 조회·매수 어댑터. 주문 TR은 매수만 노출한다."""

    def __init__(self, config, *, client=None, token=None, evidence=None,
                 orders=None, reserve_bps=100):
        if config.mode != "real" or config.base_url != REAL_BASE_URL:
            raise KiwoomError("account1 주문은 실계좌 설정에서만 허용합니다.")
        self.client = client or KiwoomReadOnlyClient(config)
        self.token = str(token or self.client.issue_token()["token"])
        self.evidence = evidence or ExecutionEvidence(self.client, self.token, account="account1")
        self.orders = orders or KiwoomOrderClient(config, self.client.session)
        self.reserve_bps = int(reserve_bps)

    def quote(self, ticker):
        """세 거래소 중 종목·거래소가 정확히 일치하는 호가 응답 하나만 채택한다."""
        matches = []
        failed_exchanges = []
        for exchange in US_EXCHANGES:
            source = "KIWOOM_USA20101"
            try:
                try:
                    quote = KiwoomAllocationLiveBroker._read_retry(
                        lambda: self.client.get_overseas_orderbook(
                            self.token, exchange=exchange, ticker=ticker,
                        )
                    )["quote"]
                except KiwoomError as exc:
                    # Observed usa20101 service failure. Do not substitute cached scan
                    # prices or bypass broker identity checks. usa20100 has no price time.
                    if "[1632]" not in str(exc):
                        raise
                    quote = KiwoomAllocationLiveBroker._read_retry(
                        lambda: self.client.get_overseas_quote(
                            self.token, exchange=exchange, ticker=ticker,
                        )
                    )["quote"]
                    source = "KIWOOM_USA20100"
            except KiwoomError as exc:
                # Only the broker's explicit no-symbol response rules out an exchange.
                # Authentication, throttling and service errors do not mean 'not listed'.
                if "[1903:" not in str(exc):
                    failed_exchanges.append(exchange)
                continue
            if (str(quote.get("stk_cd") or "").strip().upper() != ticker
                    or str(quote.get("stex_tp") or "").strip().upper() != exchange):
                continue
            try:
                price = abs(Decimal(str(quote.get("cur_prc")).replace(",", "")))
                if not price.is_finite():
                    continue
                price = price.quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
            except (InvalidOperation, ValueError):
                continue
            if price <= 0:
                continue
            as_of = None
            if source == "KIWOOM_USA20101":
                try:
                    as_of = datetime.strptime(
                        f"{quote['dt']} {quote['bid_tm']}", "%Y%m%d %H:%M"
                    ).replace(tzinfo=NEW_YORK).timestamp()
                except (KeyError, TypeError, ValueError):
                    pass
            matches.append({"exchange": exchange, "price": price, "as_of": as_of,
                            "source": source})
        if failed_exchanges:
            raise ScannerBuyBlocked(
                f"{ticker}: 키움 시세 조회에 실패해 거래소를 확인하지 못했습니다"
                f"({', '.join(failed_exchanges)}). 잠시 후 현재가를 다시 조회해 주세요."
            )
        if len(matches) != 1:
            raise ScannerBuyBlocked(
                f"{ticker}: 키움에서 거래소를 하나로 확정하지 못했습니다(일치 {len(matches)}건)."
            )
        return matches[0]

    def buy_capacity(self, ticker, exchange, price):
        return self.evidence.buy_capacity(ticker, exchange, str(price), reserve_bps=self.reserve_bps)

    def buy(self, ticker, exchange, quantity, price):
        # 실제 전송 직전 권한 재확인: UI·API 검사와 별개로 서버 전송 경로 자체가 Scanner 미국 매수 스위치를 요구한다.
        # S01 자동손절 LIVE 용 스위치(KIWOOM_TRADING_ENABLED·ACCOUNT1_ORDER_ENABLED)만으로는 열리지 않는다.
        require_scanner_buy("US", "자유투자(account1)")
        return self.orders.buy_us_limit(
            self.token, exchange=exchange, ticker=ticker,
            quantity=int(quantity), price=float(price),
        )

    def lookup(self, intent):
        return self.evidence.lookup(intent)


def _kr_code(value) -> str:
    code = str(value or "").strip().upper().split("_", 1)[0]
    if len(code) == 7 and code[0] in {"A", "J", "Q"}:
        code = code[1:]
    return code


class Account4LiveBroker:
    """account4(ISA) 실계좌 국내주식 조회·매수 어댑터. KRX 정규장 보통 지정가만 쓴다."""

    exchange = "KRX"

    def __init__(self, config, *, client=None, token=None, evidence=None,
                 orders=None, reserve_bps=100):
        if config.mode != "real" or config.base_url != REAL_BASE_URL:
            raise KiwoomError("account4 주문은 실계좌 설정에서만 허용합니다.")
        self.client = client or KiwoomReadOnlyClient(config)
        self.token = str(token or self.client.issue_token()["token"])
        self.evidence = evidence or DomesticExecutionEvidence(
            self.client, self.token, account_profile="account4")
        self.orders = orders or KiwoomOrderClient(config, self.client.session)
        self.reserve_bps = int(reserve_bps)
        if not 0 <= self.reserve_bps < 10000:
            raise KiwoomError("유효한 여유금 bps가 필요합니다.")

    @staticmethod
    def _won(value):
        try:
            return abs(Decimal(str(value).strip().replace(",", ""))).quantize(Decimal("1"))
        except (InvalidOperation, ValueError):
            return None

    def quote(self, ticker):
        quote = KiwoomAllocationLiveBroker._read_retry(
            lambda: self.client.get_domestic_quote(self.token, ticker=ticker)
        )["quote"]
        if _kr_code(quote.get("stk_cd")) != ticker:
            raise ScannerBuyBlocked(f"{ticker}: 시세 응답의 종목코드가 일치하지 않습니다.")
        price = self._won(quote.get("cur_prc"))
        if not price:
            raise ScannerBuyBlocked(f"{ticker}: 키움 현재가를 확인하지 못했습니다.")
        upper, lower = self._won(quote.get("upl_pric")), self._won(quote.get("lst_pric"))
        return {"exchange": self.exchange, "price": price,
                "upper_limit": upper or None, "lower_limit": lower or None}

    def buy_capacity(self, ticker, exchange, price):
        # kt00001.ord_alow_amt는 미체결 예약금이 이미 빠진 금액이다(모의계좌 검증).
        # 다시 빼지 않고 운영 여유금만 남긴다. 종목별 증거금률은 반영하지 않는다(현금 주문 전제).
        cash = self.evidence.orderable_cash()
        budget = cash * (1 - Decimal(self.reserve_bps) / 10000)
        max_qty = int((budget / Decimal(price)).to_integral_value(rounding=ROUND_DOWN))
        return {"max_quantity_with_reserve": max(0, max_qty), "broker_orderable_cash": str(cash),
                "reserve_bps": self.reserve_bps, "source": "kt00001.ord_alow_amt"}

    def buy(self, ticker, exchange, quantity, price):
        return self.orders.buy_kr_limit(
            self.token, exchange=self.exchange, ticker=ticker,
            quantity=int(quantity), price=int(price),
        )

    def lookup(self, intent):
        number = kr_order_number(intent["order_number"])
        rows = [row for row in self.evidence.history() if row["order_number"] == number]
        if len(rows) != 1:
            return None
        row = rows[0]
        if (row["ticker"] != intent["ticker"] or row["side"] != "BUY"
                or row["quantity"] != intent["quantity"]
                or Decimal(row["price"]) != Decimal(str(intent["price"]))):
            return None
        filled, remaining, qty = row["filled_quantity"], row["remaining_quantity"], row["quantity"]
        if filled == qty and remaining == 0:
            state = "FILLED"
        elif filled + remaining == qty and remaining > 0:
            state = "PARTIAL" if filled else "OPEN"
        else:
            state = "UNKNOWN"
        return {**row, "state": state}


class ScannerBuyOrders:
    def __init__(self, path, broker_factory, *, clock=time.time,
                 preview_ttl=PREVIEW_TTL_SECONDS, auto_stop_live=_auto_stop_live_from_env):
        """``broker_factory(market)``는 그 시장의 대상 계좌 어댑터를 돌려준다.

        ``auto_stop_live()``는 자동손절 LIVE 활성 여부다. 자동손절 표가 없는 저널을 Migration 이전으로 허용할지
        판단할 때만 쓴다(LIVE 면 표 없음 = 거부)."""
        self.path = str(path)
        self.broker_factory = broker_factory
        self.clock = clock
        self.preview_ttl = preview_ttl
        self.auto_stop_live = auto_stop_live
        with self.db() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS scanner_buy_orders (
                id TEXT PRIMARY KEY,
                account_profile TEXT NOT NULL,
                market TEXT NOT NULL CHECK(market IN ('US', 'KR')),
                currency TEXT NOT NULL,
                scan_result_id INTEGER,
                ticker TEXT NOT NULL,
                name TEXT,
                exchange TEXT NOT NULL,
                quantity INTEGER NOT NULL CHECK(quantity >= 1),
                price TEXT NOT NULL,
                state TEXT NOT NULL,
                order_number TEXT,
                broker_state TEXT,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                sent_at REAL,
                updated_at REAL NOT NULL,
                details TEXT NOT NULL)''')
            # 같은 계좌·종목의 확인되지 않은 주문은 하나만 존재할 수 있다.
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS scanner_buy_in_flight"
                       " ON scanner_buy_orders(account_profile, ticker)"
                       " WHERE state IN ('SENDING', 'UNKNOWN')")

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=DB_TIMEOUT_SECONDS)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA synchronous=FULL")
        try:
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    @contextmanager
    def _tx(self, begin="BEGIN IMMEDIATE"):
        """명시적 트랜잭션. 최종 선점은 BEGIN IMMEDIATE(쓰기 잠금을 먼저 얻고 확인·갱신을 함께 커밋)로 연다.
        자동손절 저장소(AutoStopStore.tx)와 같은 저널·같은 잠금 방식이다. 브로커 호출은 이 안에서 하지 않는다."""
        db = sqlite3.connect(self.path, timeout=DB_TIMEOUT_SECONDS, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA synchronous=FULL")
            db.execute(begin)
        except BaseException:
            db.close()
            raise
        try:
            yield db
            db.execute("COMMIT")
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise
        finally:
            db.close()

    def _auto_stop_block(self, db, account_profile, market, ticker):
        """같은 트랜잭션의 db 로 자동손절 청산 진행 여부를 확인한다. account1 미국만 해당(그 밖은 저널을 읽지 않음)."""
        if market != "US" or account_profile != MARKETS["US"]["account_profile"]:
            return None
        try:
            return auto_stop_buy_block_db(db, account_profile=account_profile, ticker=ticker,
                                          live_enabled=self.auto_stop_live())
        except AutoStopJournalUnreadable as exc:
            return unreadable_block(account_profile, ticker, exc)

    @staticmethod
    def _log_block(stage, block, order_id=None):
        logger.warning(
            "Scanner 매수 차단(자동손절) stage=%s account=%s ticker=%s reason=%s event_id=%s event_state=%s "
            "position_id=%s position_state=%s auto_stop_order_id=%s auto_stop_order_state=%s scanner_order=%s detail=%s",
            stage, block.account_profile, block.ticker, block.reason, block.event_id, block.event_state,
            block.position_id, block.position_state, block.order_id, block.order_state, order_id, block.detail)

    def status(self, order_id):
        with self.db() as db:
            row = db.execute("SELECT * FROM scanner_buy_orders WHERE id=?", (order_id,)).fetchone()
        if row is None:
            raise ScannerBuyBlocked("주문 기록을 찾을 수 없습니다.")
        result = dict(row)
        result["details"] = json.loads(result["details"])
        return result

    def recent(self, market=None, ticker=None, limit=20):
        query, args = "SELECT * FROM scanner_buy_orders WHERE state NOT IN ('PREPARED', 'ABANDONED')", []
        if market:
            query += " AND market=?"
            args.append(market)
        if ticker:
            query += " AND ticker=?"
            args.append(str(ticker).strip().upper())
        query += " ORDER BY created_at DESC LIMIT ?"
        args.append(int(limit))
        with self.db() as db:
            rows = [dict(r) for r in db.execute(query, args)]
        for row in rows:
            row["details"] = json.loads(row["details"])
        return rows

    def _in_flight(self, account_profile, ticker):
        with self.db() as db:
            return db.execute(
                "SELECT id, state FROM scanner_buy_orders"
                " WHERE account_profile=? AND ticker=? AND state IN (?, ?)",
                (account_profile, ticker, *IN_FLIGHT_STATES),
            ).fetchone()

    def _recent_submitted(self, account_profile, ticker, now):
        with self.db() as db:
            return [dict(r) for r in db.execute(
                "SELECT id, quantity FROM scanner_buy_orders"
                " WHERE account_profile=? AND ticker=? AND state='SUBMITTED' AND sent_at >= ?",
                (account_profile, ticker, now - 86400),
            )]

    def _set_state(self, order_id, state, *, expected, **fields):
        details = fields.pop("details", None)
        sets = ["state=?", "updated_at=?"]
        args = [state, self.clock()]
        for key, value in fields.items():
            sets.append(f"{key}=?")
            args.append(value)
        with self.db() as db:
            if details is not None:
                current = db.execute("SELECT details FROM scanner_buy_orders WHERE id=?",
                                     (order_id,)).fetchone()
                merged = {**json.loads(current["details"]), **details}
                sets.append("details=?")
                args.append(json.dumps(merged, ensure_ascii=False))
            cursor = db.execute(
                f"UPDATE scanner_buy_orders SET {', '.join(sets)} WHERE id=? AND state=?",
                (*args, order_id, expected),
            )
            return cursor.rowcount == 1

    def prepare(self, candidate, quantity, limit_price):
        """스캔 후보 한 건의 매수 미리보기를 만든다. 주문은 보내지 않는다."""
        market = str(candidate.get("market") or "").upper()
        spec = MARKETS.get(market)
        if spec is None:
            raise ScannerBuyBlocked("지원하지 않는 시장입니다.")
        if candidate.get("strict_filter_passed") is not True:
            # False = rejected, None = legacy row never assessed. Neither is a pass.
            raise ScannerBuyBlocked("Strict 필터를 통과한 것으로 확인되지 않은 신호는 매수할 수 없습니다.")
        ticker = str(candidate.get("ticker") or "").strip().upper()
        if not _valid_ticker(market, ticker):
            raise ScannerBuyBlocked("유효한 종목코드가 아닙니다.")
        if type(quantity) is not int or quantity < 1:
            raise ScannerBuyBlocked("수량은 1주 이상의 정수여야 합니다.")
        price = parse_limit_price(market, limit_price)
        account = spec["account_profile"]
        busy = self._in_flight(account, ticker)
        if busy:
            raise ScannerBuyBlocked(
                f"{ticker}에 접수 여부가 확인되지 않은 주문({busy['state']})이 있습니다. 키움에서 확인 후 정리하세요."
            )
        # 사전 안내용 확인(읽기 스냅샷). 최종 판단은 execute()의 선점 트랜잭션에서 다시 한다.
        try:
            with self._tx("BEGIN") as db:
                block = self._auto_stop_block(db, account, market, ticker)
        except sqlite3.OperationalError as exc:
            raise ScannerBuyBlocked("주문 저널을 확인하지 못해 미리보기를 만들지 않았습니다. 잠시 후 다시 시도하세요.") from exc
        if block:
            self._log_block("prepare", block)
            raise ScannerBuyBlocked(block.message())

        broker = self.broker_factory(market)
        quote = broker.quote(ticker)
        exchange, current = quote["exchange"], quote["price"]
        if price > current * (1 + MAX_ABOVE_CURRENT_PCT / 100):
            raise ScannerBuyBlocked(
                f"지정가가 현재가 {fmt_price(market, current)}보다 {MAX_ABOVE_CURRENT_PCT}% 넘게 높습니다. 입력을 확인하세요."
            )
        if quote.get("upper_limit") and price > quote["upper_limit"]:
            raise ScannerBuyBlocked(f"지정가가 상한가 {fmt_price(market, quote['upper_limit'])}를 넘습니다.")
        if quote.get("lower_limit") and price < quote["lower_limit"]:
            raise ScannerBuyBlocked(f"지정가가 하한가 {fmt_price(market, quote['lower_limit'])}보다 낮습니다.")
        warnings = []
        if price < current * (1 - LOW_LIMIT_WARN_PCT / 100):
            warnings.append(f"지정가가 현재가보다 {LOW_LIMIT_WARN_PCT}% 넘게 낮아 체결되지 않을 수 있습니다.")
        now = self.clock()
        # 미국 호가에는 시세 시각이 있다. 국내 ka10001에는 없어 시각 검사를 하지 않는다.
        if "as_of" in quote:
            if quote["as_of"] is None:
                warnings.append("키움 시세 시각을 확인하지 못했습니다.")
            elif now - quote["as_of"] > STALE_QUOTE_WARN_SECONDS:
                warnings.append("시세가 최신이 아닙니다(장 시간 외일 수 있음). 지정가를 다시 확인하세요.")

        stop = candidate.get("stop_loss")
        risk = None
        unit = Decimal("0.01") if market == "US" else Decimal("1")
        if stop is not None:
            stop = Decimal(str(stop)).quantize(unit, rounding=ROUND_HALF_UP)
            if price <= stop:
                raise ScannerBuyBlocked(f"지정가가 손절가 {fmt_price(market, stop)} 이하입니다.")
            risk = {"stop_loss": str(stop),
                    "risk_per_share": str((price - stop).quantize(unit)),
                    "total_risk": str(((price - stop) * quantity).quantize(unit))}
        else:
            warnings.append("이 스캔 결과에는 손절가가 없습니다.")

        try:
            capacity = broker.buy_capacity(ticker, exchange, price)
        except KiwoomError as exc:
            raise ScannerBuyBlocked("키움 주문가능수량을 확인하지 못했습니다.") from exc
        max_qty = int(capacity["max_quantity_with_reserve"])
        if quantity > max_qty:
            raise ScannerBuyBlocked(f"키움 주문가능수량(여유금 적용) {max_qty}주보다 많습니다.")

        recent = self._recent_submitted(account, ticker, now)
        if recent:
            warnings.append(
                f"최근 24시간 안에 이 종목 매수 주문 {len(recent)}건이 접수됐습니다"
                f"({', '.join(str(r['quantity']) + '주' for r in recent)}). 중복 주문인지 확인하세요."
            )

        order_id = uuid.uuid4().hex
        reserve = capacity.get("reserve_bps")
        details = {"current_price": str(current), "quote_as_of": quote.get("as_of"),
                   "quote_source": quote.get("source"),
                   "upper_limit": str(quote["upper_limit"]) if quote.get("upper_limit") else None,
                   "risk": risk, "warnings": warnings,
                   "capacity_at_preview": {"max_quantity_with_reserve": max_qty,
                                           "broker_orderable_cash": capacity.get("broker_orderable_cash"),
                                           "reserve_bps": int(Decimal(str(reserve))) if reserve is not None else None}}
        with self.db() as db:
            db.execute(
                "INSERT INTO scanner_buy_orders (id, account_profile, market, currency,"
                " scan_result_id, ticker, name, exchange, quantity, price, state,"
                " created_at, expires_at, updated_at, details)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PREPARED', ?, ?, ?, ?)",
                (order_id, account, market, spec["currency"], candidate.get("id"), ticker,
                 candidate.get("name"), exchange, quantity, str(price),
                 now, now + self.preview_ttl, now, json.dumps(details, ensure_ascii=False)),
            )
        return self.status(order_id)

    def execute(self, order_id, confirmation_ticker):
        """미리보기 한 건을 한 번만 전송한다. 실패를 재전송으로 메우지 않는다."""
        row = self.status(order_id)
        if str(confirmation_ticker or "").strip().upper() != row["ticker"]:
            raise ScannerBuyBlocked("확인용 종목코드가 일치하지 않습니다.")
        now = self.clock()
        block = None
        try:
            # 최종 선점: 쓰기 잠금(BEGIN IMMEDIATE)을 먼저 얻고, 자동손절 청산 상태 확인과 PREPARED→SENDING 을
            # 한 트랜잭션으로 커밋한다. 자동손절 선점·트리거도 같은 저널에서 같은 잠금으로 커밋하므로 먼저 커밋한
            # 쪽을 나중 쪽이 보고 거부한다. 브로커 호출은 이 트랜잭션 밖(커밋 뒤)에서만 한다.
            with self._tx() as db:
                block = self._auto_stop_block(db, row["account_profile"], row["market"], row["ticker"])
                # 잠금 대기·자동손절 확인 동안 흐른 시간을 반영한다: 만료 판정은 쓰기 잠금을 얻은 뒤 다시 읽은 시각으로
                # 한다 (잠금 전에 읽은 now 를 쓰면 대기 중 만료된 미리보기가 전송될 수 있다).
                now = self.clock()
                if block:
                    current = db.execute("SELECT details FROM scanner_buy_orders WHERE id=? AND state='PREPARED'",
                                         (order_id,)).fetchone()
                    if current is not None:
                        details = json.loads(current["details"] or "{}")
                        details.update(error="자동손절 청산 진행 중 매수 차단", auto_stop_block=block.as_dict())
                        db.execute("UPDATE scanner_buy_orders SET state='BLOCKED', updated_at=?, details=?"
                                   " WHERE id=? AND state='PREPARED'",
                                   (now, json.dumps(details, ensure_ascii=False), order_id))
                    claimed = False
                else:
                    claimed = db.execute(
                        "UPDATE scanner_buy_orders SET state='SENDING', updated_at=?"
                        " WHERE id=? AND state='PREPARED' AND expires_at >= ?",
                        (now, order_id, now),
                    ).rowcount == 1
        except sqlite3.IntegrityError as exc:
            raise ScannerBuyBlocked(
                f"{row['ticker']}에 확인되지 않은 주문이 있어 전송하지 않았습니다."
            ) from exc
        except sqlite3.OperationalError as exc:
            # 잠금 대기 초과·저널 I/O 오류: 선점을 커밋하지 못했으므로 주문을 보내지 않았다.
            logger.warning("Scanner 매수 선점 실패(저널) account=%s ticker=%s scanner_order=%s error=%s",
                           row["account_profile"], row["ticker"], order_id, type(exc).__name__)
            raise ScannerBuyBlocked(
                "주문 저널이 잠겨 있거나 읽을 수 없어 주문을 보내지 않았습니다. 잠시 후 미리보기부터 다시 하세요."
            ) from exc
        if block:
            self._log_block("execute", block, order_id)
            raise ScannerBuyBlocked(block.message())
        if not claimed:
            raise ScannerBuyBlocked("미리보기가 만료되었거나 이미 사용되었습니다. 다시 미리보기하세요.")

        price = Decimal(row["price"])
        try:
            broker = self.broker_factory(row["market"])
            capacity = broker.buy_capacity(row["ticker"], row["exchange"], price)
            max_qty = int(capacity["max_quantity_with_reserve"])
        except Exception as exc:  # 전송 전 검증 실패: 주문을 보내지 않았다.
            self._set_state(order_id, "BLOCKED", expected="SENDING",
                            details={"error": "전송 직전 주문가능수량 확인 실패"})
            raise ScannerBuyBlocked("전송 직전 키움 주문가능수량을 확인하지 못해 주문하지 않았습니다.") from exc
        if row["quantity"] > max_qty:
            self._set_state(order_id, "BLOCKED", expected="SENDING",
                            details={"error": f"주문가능수량 {max_qty}주 초과"})
            raise ScannerBuyBlocked(f"전송 직전 주문가능수량이 {max_qty}주로 줄어 주문하지 않았습니다.")

        sent_at = self.clock()
        with self.db() as db:
            still_sending = db.execute(
                "UPDATE scanner_buy_orders SET sent_at=?, updated_at=? WHERE id=? AND state='SENDING'",
                (sent_at, sent_at, order_id),
            ).rowcount == 1
        if not still_sending:
            # 사전 확인이 지연되는 동안 사용자가 이 요청을 수동 정리했다. 그 뒤의 새 주문과
            # 중복될 수 있으므로 여기서 전송하지 않는다.
            raise ScannerBuyBlocked("이 주문 요청은 이미 수동 정리되어 전송하지 않았습니다.")
        try:
            result = broker.buy(row["ticker"], row["exchange"], row["quantity"], price)
        except OrderPermissionDenied as exc:
            # 증권사 호출 전에 거부됨: 전송하지 않았음이 확실하다 (UNKNOWN 아님).
            self._set_state(order_id, "BLOCKED", expected="SENDING",
                            details={"error": "전송 직전 주문 권한 꺼짐", "permission": str(exc)})
            raise ScannerBuyBlocked(f"{exc} 주문을 보내지 않았습니다.") from exc
        except OrderRejected as exc:
            self._set_state(order_id, "REJECTED", expected="SENDING", details={"error": str(exc)})
            return self.status(order_id)
        except Exception:
            # 요청이 증권사에 닿았을 수 있다. 주문내역 확인 전에는 재전송하지 않는다.
            self._set_state(order_id, "UNKNOWN", expected="SENDING",
                            details={"error": "접수 여부 불명: 키움 주문내역 확인 전 재주문 금지"})
            return self.status(order_id)
        number = str(result["order_number"])
        try:
            self._set_state(order_id, "SUBMITTED", expected="SENDING", order_number=number)
        except Exception as exc:
            # 접수는 됐다. 행은 SENDING으로 남아 종목 잠금이 유지된다.
            raise ScannerBuyBlocked(
                f"키움 접수(주문번호 {number})는 됐지만 기록 저장에 실패했습니다. "
                "다시 주문하지 말고 키움 주문내역을 확인하세요."
            ) from exc
        return self.status(order_id)

    def abandon(self, order_id):
        """아직 전송 선점 전(PREPARED)인 미리보기를 원자적으로 폐기하고 현재 상태를 돌려준다.

        전송 응답을 놓친 화면은 상태 조회만으로 새 주문을 허용하면 안 된다. 원래 execute
        요청이 서버에서 뒤늦게 처리될 수 있기 때문이다. 여기서 ABANDONED로 바꾸면 그 뒤의
        execute는 PREPARED 선점에 실패한다. 이미 선점된 주문은 바꾸지 않고 그대로 돌려준다.
        """
        self.status(order_id)
        self._set_state(order_id, "ABANDONED", expected="PREPARED")
        return self.status(order_id)

    def refresh(self, order_id):
        """접수된 주문을 키움 주문내역과 대조해 체결 상태를 갱신한다. 조회만 한다."""
        row = self.status(order_id)
        if row["state"] != "SUBMITTED" or not row["order_number"]:
            raise ScannerBuyBlocked("주문번호가 있는 접수 주문만 조회할 수 있습니다.")
        intent = {"id": row["id"], "order_number": row["order_number"], "ticker": row["ticker"],
                  "side": "BUY", "quantity": row["quantity"], "price": row["price"],
                  "created_at": row["created_at"], "sent_at": row["sent_at"]}
        try:
            match = self.broker_factory(row["market"]).lookup(intent)
        except KiwoomError as exc:
            raise ScannerBuyBlocked("키움 주문내역을 조회하지 못했습니다.") from exc
        if match is None:
            raise ScannerBuyBlocked("키움 주문내역에서 이 주문을 고유하게 찾지 못했습니다.")
        self._set_state(order_id, "SUBMITTED", expected="SUBMITTED",
                        broker_state=match["state"],
                        details={"filled_quantity": match["filled_quantity"],
                                 "remaining_quantity": match["remaining_quantity"],
                                 "checked_at": self.clock()})
        return self.status(order_id)

    def resolve(self, order_id, confirmation_ticker, note=""):
        """사용자가 키움에서 직접 확인한 SENDING/UNKNOWN 주문의 종목 잠금을 푼다."""
        row = self.status(order_id)
        if str(confirmation_ticker or "").strip().upper() != row["ticker"]:
            raise ScannerBuyBlocked("확인용 종목코드가 일치하지 않습니다.")
        if row["state"] not in IN_FLIGHT_STATES:
            raise ScannerBuyBlocked("확인되지 않은 주문만 수동 정리할 수 있습니다.")
        if (row["state"] == "SENDING"
                and self.clock() - row["updated_at"] < SENDING_RESOLVE_AFTER_SECONDS):
            raise ScannerBuyBlocked("전송 중인 주문입니다. 잠시 후 다시 확인하세요.")
        if not self._set_state(order_id, "RESOLVED_MANUAL", expected=row["state"],
                               details={"resolved_from": row["state"],
                                        "resolved_note": str(note)[:200]}):
            raise ScannerBuyBlocked("주문 상태가 바뀌었습니다. 다시 확인하세요.")
        return self.status(order_id)
