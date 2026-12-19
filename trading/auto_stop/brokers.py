"""자동 손절 브로커 어댑터.

LiveStopSellBroker: account1 실계좌. 조회는 기존 조회 클라이언트·주문내역 모듈, 전송은 KiwoomOrderClient
  지정가(ust20001)와 취소(ust20003)만 사용한다. 새 주문 유형을 쓰지 않는다. 주문·취소는 재시도하지 않는다.
ShadowBroker: 시세·잔고는 실계좌에서 읽고, 매도·취소는 가상으로 처리한다. 체결 모델:
  IMMEDIATE  — 조회 시점 현재가 ≥ 지정가면 전량 체결 (주문에 쓴 시세로도 체결될 수 있음)
  NEXT_QUOTE — 주문에 쓴 시세보다 '증권사 시각이 새로운' 유효 시세가 지정가 이상일 때만 전량 체결 (기본)
  STRESS     — 테스트 전용. 원주문은 부분 체결 후 멈추고 취소는 지연 확정된다. 재주문은 NEXT_QUOTE 규칙.
  어떤 모델도 실제 체결률·실현손익이 아니다. STRESS 는 ShadowBroker 안에만 있고 LIVE 경로에는 없다.
"""
from __future__ import annotations

import json
import time
import uuid
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

from trading.auto_stop.first_sell import StopEvidence
from trading.auto_stop.quote_capture import capture_quote
from trading.auto_stop.quotes import Quote, QuoteUnavailable
from trading.auto_stop.us_calendar import NEW_YORK
from trading.kiwoom_allocation_live_broker import KiwoomAllocationLiveBroker, orderbook_side_prices
from trading.kiwoom_execution_evidence import KST, quantity
from trading.kiwoom_orders import KiwoomOrderClient
from trading.auto_stop.settings import MAX_ORDER_HTTP_TIMEOUT_SEC
from trading.kiwoom_readonly import REAL_BASE_URL, KiwoomError, KiwoomReadOnlyClient

US_EXCHANGES = ("ND", "NY", "NA")


STRESS_PARTIAL_AFTER_SEC = 60
STRESS_CANCEL_DELAY_SEC = 90


class BalanceUnavailable(Exception):
    """잔고가 불완전하거나 종목 행을 하나로 확정할 수 없음 (0주로 추정하지 않는다)."""


MIN_HTTP_TIMEOUT_SEC = 1.0      # 예산이 거의 남지 않았을 때도 요청을 보냈다면 최소 이만큼은 응답을 기다린다


class HttpMeter:
    """한 세션의 실제 HTTP 전송 시도 집계와 읽기 조회 시간 예산.

    - 전송 직전에 api-id(토큰 발급은 'token')별로 센다: 실패·timeout·429 로 끝난 요청도 포함, 캐시 사용은 제외.
    - deadline 이 걸려 있으면(읽기 조회 중) 남은 예산이 MIN_HTTP_TIMEOUT_SEC 보다 짧을 때 요청을 보내지 않고
      ReadBudgetExhausted(not_sent) 를 낸다. 보낼 때는 요청 timeout 을 '남은 예산'으로 낮춘다 (예산이 넉넉하면 설정값
      기본 15초 그대로). requests timeout 은 연결·읽기 단위라 응답이 조금씩 늦게 오면 전체 시간 상한은 아니다.
      주문·취소 요청은 읽기 조회 밖에서 보내므로 영향이 없다.
    runner.live_reader 가 토큰 발급 전에 붙이므로 최초 발급 요청도 센다."""

    def __init__(self, session, clock=time.time):
        self.requests, self.http_429, self.deadline, self.clock = {}, 0, None, clock
        post = session.post

        def metered_post(*a, **k):
            api = str((k.get("headers") or {}).get("api-id") or "token")[:16]
            if self.deadline is not None:
                left = self.deadline - self.clock()
                if left < MIN_HTTP_TIMEOUT_SEC:
                    # 남은 예산이 요청 1건보다 짧다: 보내지도 세지도 않는다 (연속조회 페이지·백오프 뒤 재요청·발급 포함)
                    err = ReadBudgetExhausted("조회 시간 예산 소진: 요청을 보내지 않았습니다.")
                    err.not_sent = True
                    raise err
                if isinstance(k.get("timeout"), (int, float)):
                    k["timeout"] = min(float(k["timeout"]), left)
            self.requests[api] = self.requests.get(api, 0) + 1
            response = post(*a, **k)
            # 예외로 끝나는 호출(429 재시도 소진 등)의 429 도 응답 단계에서 센다.
            if getattr(response, "status_code", None) == 429:
                self.http_429 += 1
            return response
        session.post = metered_post
        session._auto_stop_meter = self

    def pop(self) -> dict:
        out, self.requests = dict(self.requests), {}
        return out


def http_meter(client):
    """client.session 의 HttpMeter (없으면 붙인다). 세션이 없으면 None."""
    session = getattr(client, "session", None)
    if session is None:
        return None
    meter = getattr(session, "_auto_stop_meter", None)
    return meter if meter is not None else HttpMeter(session)


class ReadBudgetExhausted(KiwoomError):
    """읽기 조회 하나의 시간 예산(HTTP·재발급·백오프·재시도 공용)을 다 써서 추가 요청을 보내지 않음."""


def _dec(value) -> Decimal:
    return abs(Decimal(str(value).replace(",", "")))


def _parse_orderbook(raw, ticker, exchange) -> Quote:
    got_ticker = str(raw.get("stk_cd") or "").strip().upper()
    got_exchange = str(raw.get("stex_tp") or "").strip().upper()
    # 응답 종목코드·거래소 값은 민감정보가 아니므로 원인 분류용으로 남긴다 (응답 전문은 남기지 않는다).
    seen = {"response_ticker": got_ticker[:12] or None, "response_exchange": got_exchange[:4] or None}
    if got_ticker != ticker:
        raise QuoteUnavailable(f"{ticker}: 시세 응답의 종목이 일치하지 않습니다.",
                               info={"category": "symbol_mismatch", "field": "stk_cd", **seen})
    if got_exchange != exchange:
        raise QuoteUnavailable(f"{ticker}: 시세 응답의 거래소가 일치하지 않습니다.",
                               info={"category": "exchange_mismatch", "field": "stex_tp", **seen})
    try:
        price = _dec(raw.get("cur_prc")).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
    except Exception as exc:
        raise QuoteUnavailable(f"{ticker}: 현재가를 해석할 수 없습니다.",
                               info={"category": "price_parse", "field": "cur_prc", **seen}) from exc
    try:
        as_of = datetime.strptime(f"{raw['dt']} {raw['bid_tm']}", "%Y%m%d %H:%M").replace(
            tzinfo=NEW_YORK).timestamp()
    except (KeyError, TypeError, ValueError):
        as_of = None
    bid = None
    try:
        _, sell_limit = orderbook_side_prices(raw, price)
        if sell_limit != price:
            bid = Decimal(str(sell_limit))
    except KiwoomError as exc:
        # 1호가 필드를 설정했는데 응답이 비정상이면 주문 근거로 쓰지 않는다 (fail-closed)
        raise QuoteUnavailable(f"{ticker}: {exc}", info={"category": "orderbook_field", "field": "orderbook",
                                                         **seen}) from exc
    return Quote(ticker, exchange, price, as_of, "KIWOOM_USA20101", bid)


class LiveStopSellBroker:
    """account1 실계좌. orders=None 이면 조회 전용 (SHADOW·OFF 대조용)."""

    def __init__(self, config, *, client=None, token=None, evidence=None, orders=None,
                 allow_orders=False, clock=time.time, token_gen=None):
        if config.mode != "real" or config.base_url != REAL_BASE_URL:
            raise KiwoomError("account1 자동 손절은 실계좌 설정에서만 동작합니다.")
        if allow_orders and not 0 < float(config.timeout_seconds) <= MAX_ORDER_HTTP_TIMEOUT_SEC:
            raise KiwoomError(f"주문 HTTP timeout 은 {MAX_ORDER_HTTP_TIMEOUT_SEC:.0f}초 이하여야 합니다 (KIWOOM_TIMEOUT_SECONDS).")
        self.config = config
        self.client = client or KiwoomReadOnlyClient(config)
        self._auth = None                # AuthRecovery (엔진이 tick 마다 붙인다). 없으면 인증 오류 복구 없이 기존 동작
        self.last_auth = None            # 직전 읽기 호출의 인증 복구 결과 {where, recovered}
        self.read_budget_sec = None      # 읽기 조회 하나의 시간 예산 (엔진이 설정, None 이면 예산 없음)
        self.quote_retry_429 = True      # False: 시세 429 를 조회 안에서 기다리지 않고 바로 실패 (일반 감시·회복 조회)
        self.last_quote_diag = None
        self.sleep = time.sleep
        self.clock = clock
        self._meter = http_meter(self.client)       # runner 가 토큰 발급 전에 붙인 집계를 그대로 쓴다
        if self._meter is not None:
            self._meter.clock = lambda: self.clock()
        if token:
            self.token, self.token_gen = str(token), token_gen
        else:
            self.token, self.token_gen = str(self.client.issue_token()["token"]), None
        # 주문내역·상태 조회의 429 백오프(sleeper)도 조회 시간 예산 안에서만 기다린다 (자동 손절 전용 인스턴스)
        self.evidence = evidence or StopEvidence(self.client, self.token, account="account1",
                                                      sleeper=self._budget_sleep)
        self.orders = (orders or KiwoomOrderClient(config, self.client.session)) if allow_orders else None

    @property
    def http_429(self):
        return self._meter.http_429 if getattr(self, "_meter", None) is not None else 0

    @property
    def http_requests(self):
        return self._meter.requests if getattr(self, "_meter", None) is not None else {}

    _retry = staticmethod(KiwoomAllocationLiveBroker._read_retry)

    def pop_429(self) -> int:
        meter = getattr(self, "_meter", None)
        if meter is None:
            return 0
        n, meter.http_429 = meter.http_429, 0
        return n

    def pop_http(self) -> dict:
        meter = getattr(self, "_meter", None)
        return meter.pop() if meter is not None else {}

    def set_quote_retry_429(self, enabled):
        self.quote_retry_429 = bool(enabled)

    # ── 읽기 조회 시간 예산 ──────────────────────────────────────
    def configure_reads(self, budget_sec):
        self.read_budget_sec = budget_sec

    def _now(self):
        return getattr(self, "clock", time.time)()

    def _budget_left(self):
        deadline = getattr(self, "_deadline", None)
        return None if deadline is None else deadline - self._now()

    def _budget_allows(self, wait=0.0) -> bool:
        """wait 초를 기다린 뒤 요청 1건을 보낼 시간이 남았는지 (최소 MIN_HTTP_TIMEOUT_SEC)."""
        left = self._budget_left()
        return left is None or left - wait >= MIN_HTTP_TIMEOUT_SEC

    def _begin_read(self):
        """논리 조회 하나의 예산 시작. 이미 진행 중이면 (재조회·중첩) 같은 예산을 쓴다. 반환: 이 호출이 시작했는지."""
        budget = getattr(self, "read_budget_sec", None)
        if budget is None or getattr(self, "_deadline", None) is not None:
            return False
        self._deadline = self._now() + float(budget)
        meter = getattr(self, "_meter", None)
        if meter is not None:
            meter.deadline = self._deadline
        return True

    def _end_read(self, started):
        if started:
            self._deadline = None
            meter = getattr(self, "_meter", None)
            if meter is not None:
                meter.deadline = None

    def _budget_sleep(self, delay):
        if not self._budget_allows(delay):
            raise ReadBudgetExhausted("조회 시간 예산 소진 (429 재시도 중단)")
        getattr(self, "sleep", time.sleep)(delay)

    def _read_retry(self, operation):
        """429 만 2/4/8초 백오프 재시도 (기존 정책). 예산이 있으면 남은 예산 안에서만 기다리고 다시 보낸다."""
        last = None
        for delay in (0, 2, 4, 8):
            if delay:
                if not self._budget_allows(delay):
                    raise ReadBudgetExhausted("조회 시간 예산 소진 (429 재시도 중단)") from last
                getattr(self, "sleep", time.sleep)(delay)
            elif not self._budget_allows():
                raise ReadBudgetExhausted("조회 시간 예산 소진")
            try:
                return operation()
            except KiwoomError as exc:
                last = exc
                if "HTTP 오류: 429" not in str(exc):
                    raise
        raise last

    # ── 인증 오류 복구 (읽기 전용 API 만) ────────────────────────
    def attach_auth(self, recovery):
        self._auth = recovery

    def _set_token(self, token, gen=None):
        """토큰 갱신: 시세·잔고 조회(self.token), 주문내역·상태 조회(ExecutionEvidence), 이후 신규 주문이 모두 같은 토큰을
        쓴다 (주문 클라이언트는 호출마다 self.token 을 받는다). 브로커를 새로 만들지 않으므로 HTTP 집계·가상 체결
        상태가 유지되고, 조회 전용(SHADOW) 브로커에 주문 클라이언트가 생기지 않는다."""
        self.token = str(token)
        self.token_gen = gen
        if getattr(self, "evidence", None) is not None and hasattr(self.evidence, "token"):
            self.evidence.token = self.token

    def _auth_read(self, where, call, target=None):
        """읽기 전용 호출. 토큰 무효(8005·401)면 재발급 토큰으로 1회만 다시 부르고, 실제 응답이 와야 복구로 기록한다.
        재발급·재조회도 같은 조회 시간 예산을 쓴다: 남은 예산이 없으면 재발급·재조회를 하지 않고 실패로 끝낸다.
        target: 장애 해제 판단 단위 (시세는 종목별 'quote:CINF', 그 밖은 조회 유형)."""
        from trading.auto_stop.auth_recovery import responded, token_invalid
        target = target or where
        auth = getattr(self, "_auth", None)        # 복구 객체가 없으면 기존 동작 그대로
        self.last_auth = None
        started = self._begin_read()
        try:
            try:
                out = call()
            except Exception as exc:
                if auth is None or not token_invalid(exc):
                    raise
                token = auth.recover(self, target, exc, budget_left=self._budget_left())
                if not token:
                    self.last_auth = {"where": where, "recovered": False, "retried": False}
                    raise
                self._set_token(token.token, token.gen)
                if not self._budget_allows():
                    # 재발급(또는 다른 경로 토큰)은 얻었지만 재조회할 예산이 없다: 인증 복구 미확인
                    auth.result(target, None, note="budget")
                    self.last_auth = {"where": where, "recovered": False, "retried": False}
                    raise
                auth.retried(target)
                try:
                    out = call()
                except Exception as exc2:
                    auth.result(target, True if responded(exc2) else (False if token_invalid(exc2) else None))
                    self.last_auth = {"where": where, "recovered": bool(responded(exc2)), "retried": True}
                    raise
                auth.result(target, True)
                self.last_auth = {"where": where, "recovered": True, "retried": True}
                return out
            if auth is not None:
                auth.note_success(target)
            return out
        finally:
            self._end_read(started)

    def quote(self, ticker, exchange) -> Quote:
        """usa20101 1회 조회 (429 만 2/4/8초 백오프 재시도, 토큰 무효면 재발급 후 1회 재시도). 재시도·재발급은 조회 시간
        예산 안에서만 한다. 실패는 원인 정보를 담은 QuoteUnavailable."""
        diag = {"ticker": ticker, "request_exchange": exchange, "started_at": self.clock(), "attempts": 0,
                "retries": 0, "http_429": 0}
        self.last_quote_diag = diag
        try:
            return self._auth_read("quote", lambda: self._quote_once(ticker, exchange, diag), f"quote:{ticker}")
        except QuoteUnavailable as exc:
            if diag.get("budget_exhausted"):
                exc.info = {**(getattr(exc, "info", None) or {}), "budget_exhausted": True}
            raise
        except ReadBudgetExhausted as exc:
            diag["budget_exhausted"] = True
            info = self._diag_info(diag)
            if diag["http_429"]:
                info["category"] = "rate_limit"
            raise QuoteUnavailable(f"{ticker}: 시세 조회 시간 예산 소진", info=info) from exc
        finally:
            diag["auth"] = self.last_auth
            diag["finished_at"] = self.clock()
            diag["duration_sec"] = round(diag["finished_at"] - diag["started_at"], 3)

    def _quote_once(self, ticker, exchange, diag) -> Quote:
        raw, last, received_at = None, None, None
        for delay in ((0, 2, 4, 8) if getattr(self, "quote_retry_429", True) else (0,)):
            if delay:
                if not self._budget_allows(delay):
                    # 다음 재시도를 기다리면 예산을 넘는다: 이 종목은 여기서 실패로 기록하고 다음 감시 기회를 남긴다
                    diag["budget_exhausted"] = True
                    break
                self.sleep(delay)
                diag["retries"] += 1
            elif not self._budget_allows():
                diag["budget_exhausted"] = True
                break
            diag["attempts"] += 1
            try:
                raw = self.client.get_overseas_orderbook(self.token, exchange=exchange, ticker=ticker)["quote"]
                received_at = time.time()     # G7 기록용 수신 시각 (self.clock 소비 순서는 바꾸지 않는다)
                break
            except KiwoomError as exc:
                if getattr(exc, "http_status", None) == 429 or "HTTP 오류: 429" in str(exc):
                    diag["http_429"] += 1
                    last = exc
                    continue
                raise QuoteUnavailable(f"{ticker}: 시세 조회 실패", info=self._diag_info(diag)) from exc
            except Exception as exc:      # requests 네트워크·timeout 등 (KiwoomError 로 감싸지지 않음)
                raise QuoteUnavailable(f"{ticker}: 시세 조회 실패", info=self._diag_info(diag)) from exc
        if raw is None:
            info = self._diag_info(diag)
            if last is not None:
                info["category"] = "rate_limit"
            if diag.get("budget_exhausted"):
                info["budget_exhausted"] = True
                raise QuoteUnavailable(f"{ticker}: 시세 조회 시간 예산 소진", info=info) from last
            raise QuoteUnavailable(f"{ticker}: 시세 조회 호출 제한(429) 재시도 소진", info=info) from last
        try:
            quote = _parse_orderbook(raw, ticker, exchange)
        except QuoteUnavailable as exc:
            capture_quote(raw, ticker, exchange, received_at, parse_ok=False)
            exc.info = {**self._diag_info(diag), **exc.info}
            exc.responded = True          # 증권사가 응답했다 (인증은 통과, 시세 내용 문제)
            raise
        # G7 일회성 원본 필드 기록 (기본 꺼짐, 예외를 내보내지 않음, 결과 Quote 에 영향 없음). 검증 후 제거.
        capture_quote(raw, ticker, exchange, received_at, parse_ok=True)
        return quote

    @staticmethod
    def _diag_info(diag) -> dict:
        return {"request_exchange": diag["request_exchange"], "attempts": diag["attempts"],
                "retries": diag["retries"], "http_429_in_call": diag["http_429"]}

    def probe_exchange(self, ticker) -> Quote:
        """등록 시 거래소를 확정한다: 세 거래소 중 정확히 하나만 일치해야 한다."""
        found, failed = [], []
        for exchange in US_EXCHANGES:
            try:
                raw = self._retry(lambda: self.client.get_overseas_orderbook(
                    self.token, exchange=exchange, ticker=ticker))["quote"]
            except KiwoomError as exc:
                if "[1903:" not in str(exc):
                    failed.append(exchange)
                continue
            try:
                found.append(_parse_orderbook(raw, ticker, exchange))
            except QuoteUnavailable:
                continue
        if failed or len(found) != 1:
            raise QuoteUnavailable(f"{ticker}: 거래소를 하나로 확정하지 못했습니다.")
        return found[0]

    def holdings(self) -> dict:
        return self._auth_read("balance", self._holdings_once)

    def _holdings_once(self) -> dict:
        try:
            balance = self._read_retry(lambda: self.client.get_overseas_account_balance(self.token))
        except KiwoomError as exc:
            raise BalanceUnavailable("잔고 조회 실패") from exc
        return self._parse_holdings(balance)

    def report_holdings(self):
        """기존 토큰만, 인증 복구·429 재시도 없이 ust21070 한 번. 연속조회도 시간 예산에 포함."""
        if not self.token:
            raise BalanceUnavailable("기존 토큰 없음")
        meter = self._meter
        previous = meter.deadline
        try:
            deadline = self.clock() + 3
            meter.deadline = deadline if previous is None else min(previous, deadline)
            balance = self.client.get_overseas_account_balance(self.token)
            if not isinstance(balance.get("holdings"), list):
                raise BalanceUnavailable("잔고 목록 없음")
            return self._parse_holdings(balance)
        finally:
            meter.deadline = previous

    @staticmethod
    def _parse_holdings(balance):
        if balance.get("complete") is not True:
            raise BalanceUnavailable("잔고 조회가 완전하지 않습니다.")
        out = {}
        for row in balance.get("holdings", []):
            # 종목을 식별할 수 없는 행은 건너뛰지 않는다: 그 행의 보유가 어느 종목인지 모르므로 조회 전체를 불완전으로 본다
            # (2026-12-09 통합 1f0efa7 재리뷰 P1 — 건너뛰면 실제 보유 종목이 0주로 보인다). 완전한 빈 잔고(행 없음)는 정상.
            raw = row.get("stk_cd")
            ticker = raw.strip().upper() if isinstance(raw, str) else ""
            if not ticker or any(ch.isspace() for ch in ticker):
                raise BalanceUnavailable(f"종목을 식별할 수 없는 잔고 행이 있어 잔고를 확정할 수 없습니다 (stk_cd={raw!r}).")
            if ticker in out:
                raise BalanceUnavailable(f"{ticker}: 잔고 행이 여러 개라 확정할 수 없습니다.")
            try:
                held = quantity(row.get("poss_qty"))
                sellable = quantity(row.get("sell_alowq"))
            except Exception as exc:
                raise BalanceUnavailable(f"{ticker}: 보유·매도가능 수량을 해석할 수 없습니다.") from exc
            if held < 0 or sellable < 0:
                raise BalanceUnavailable(f"{ticker}: 보유·매도가능 수량이 음수입니다.")
            try:
                avg = _dec(row.get("frgn_stk_book_uv"))
            except Exception:
                avg = None
            out[ticker] = {"qty": held, "sellable": sellable, "avg_cost": avg}
        return out

    def day_orders(self, ticker) -> list:
        return self._auth_read("orders", lambda: self._day_orders_once(ticker), f"orders:{ticker}")

    def _day_orders_once(self, ticker) -> list:
        now = datetime.fromtimestamp(self.clock(), KST)
        rows = []
        for offset in (0, 1):
            day = (now - timedelta(days=offset)).strftime("%Y%m%d")
            rows += [r for r in self.evidence.history(day) if r["ticker"] == ticker]
        return rows

    def order_history(self, day) -> list:
        """주문내역(ust21150) 하루치 전체 (읽기 전용). day=YYYYMMDD 는 ord_dt (미국 거래일). 불완전 조회는 예외."""
        return self._auth_read("orders", lambda: self.evidence.history(day), f"orders:{day}")

    def sell(self, ticker, exchange, qty, price: Decimal):
        if self.orders is None:
            raise KiwoomError("조회 전용 어댑터로는 주문할 수 없습니다.")
        return self.orders.sell_us_limit(self.token, exchange=exchange, ticker=ticker,
                                         quantity=int(qty), price=float(price))

    def cancel(self, ticker, exchange, order_number):
        if self.orders is None:
            raise KiwoomError("조회 전용 어댑터로는 취소할 수 없습니다.")
        return self.orders.cancel_us_order(self.token, exchange=exchange, ticker=ticker,
                                           original_order_number=str(order_number))

    def status(self, order: dict):
        if not order.get("order_number"):
            return None
        intent = {
            "id": order["id"], "order_number": order["order_number"], "ticker": order["ticker"],
            "side": "SELL", "quantity": order["requested_qty"], "price": order["limit_price"],
            "sent_at": order["sent_at"], "created_at": order["created_at"],
        }
        return self._auth_read("status", lambda: self.evidence.lookup(intent), f"status:{order['id']}")


class ShadowBroker:
    """가상 주문. reader 는 조회 전용 LiveStopSellBroker (또는 테스트 대역)."""

    def __init__(self, reader, model="NEXT_QUOTE", clock=time.time):
        if model not in ("IMMEDIATE", "NEXT_QUOTE", "STRESS"):
            raise ValueError(model)
        self.reader, self.model, self.clock = reader, model, clock

    def attach_auth(self, recovery):
        attach = getattr(self.reader, "attach_auth", None)       # 조회 전용 reader 의 토큰만 갱신 (주문 클라이언트 없음)
        if attach:
            attach(recovery)

    def set_quote_retry_429(self, enabled):
        fn = getattr(self.reader, "set_quote_retry_429", None)
        if fn:
            fn(enabled)

    def configure_reads(self, budget_sec):
        configure = getattr(self.reader, "configure_reads", None)
        if configure:
            configure(budget_sec)

    def pop_429(self):
        pop = getattr(self.reader, "pop_429", None)
        return pop() if pop else 0

    def pop_http(self):
        pop = getattr(self.reader, "pop_http", None)
        return pop() if pop else {}

    @property
    def last_quote_diag(self):
        return getattr(self.reader, "last_quote_diag", None)

    def quote(self, ticker, exchange):
        return self.reader.quote(ticker, exchange)

    def probe_exchange(self, ticker):
        return self.reader.probe_exchange(ticker)

    def holdings(self):
        return self.reader.holdings()

    def day_orders(self, ticker):
        return []          # 가상 주문만 다루므로 실계좌 외부 주문 차단 검사는 LIVE 에서만 한다

    def sell(self, ticker, exchange, qty, price):
        return {"order_number": "V" + uuid.uuid4().hex[:12], "virtual": True}

    def cancel(self, ticker, exchange, order_number):
        return {"order_number": "VC" + uuid.uuid4().hex[:10], "virtual": True}

    def model_for(self, order) -> str:
        """주문을 만든 시점의 모델 (기록이 없으면 현재 모델). 운영 중 모델을 바꿔도 기존 주문 판정은 섞지 않는다."""
        try:
            tags = json.loads(order.get("details") or "{}").get("shadow") or []
            model = tags[0].get("fill_model")
        except (ValueError, TypeError, AttributeError, IndexError):
            model = None
        return model if model in ("IMMEDIATE", "NEXT_QUOTE", "STRESS") else self.model

    def _row(self, order, state, filled, **extra):
        qty = order["requested_qty"]
        return {"order_number": order["order_number"], "ticker": order["ticker"], "side": "SELL",
                "quantity": qty, "price": order["limit_price"], "virtual": True, "model": self.model_for(order),
                "state": state, "filled_quantity": filled,
                "remaining_quantity": 0 if state in ("FILLED", "CANCELLED") else qty - filled, **extra}

    def _fill_quote(self, order):
        """체결 판정용 시세. NEXT_QUOTE 는 주문 근거 시세보다 증권사 시각이 새로워야 한다."""
        try:
            q = self.reader.quote(order["ticker"], order["exchange"])
        except QuoteUnavailable:
            return None
        if q.as_of is None:
            return None
        if self.model_for(order) != "IMMEDIATE" and (order.get("quote_as_of") is None or q.as_of <= order["quote_as_of"]):
            return None
        return q if q.price >= Decimal(order["limit_price"]) else None

    def status(self, order: dict):
        if not order.get("order_number"):
            return None
        qty, filled, now = order["requested_qty"], order["filled_qty"], self.clock()
        open_state = "PARTIAL" if filled else "OPEN"
        model = self.model_for(order)
        if order["state"] in ("CANCEL_PENDING", "CANCEL_UNKNOWN"):
            if model == "STRESS" and now - (order.get("cancel_sent_at") or now) < STRESS_CANCEL_DELAY_SEC:
                return self._row(order, open_state, filled, stress="cancel_delay")
            return self._row(order, "CANCELLED", filled)
        if model == "STRESS" and order.get("attempt_no", 0) == 0:
            sent = order.get("sent_at") or now
            if now - sent >= STRESS_PARTIAL_AFTER_SEC and qty >= 2 and filled == 0:
                return self._row(order, "PARTIAL", qty // 2, stress="partial",
                                 virtual_fill_price=order["limit_price"])
            return self._row(order, open_state, filled, stress="unfilled")
        q = self._fill_quote(order)
        if q is None:
            return self._row(order, open_state, filled)
        # 지정가 매도는 지정가 이상에서 체결되므로 가상 체결가는 보수적으로 지정가로 기록한다.
        return self._row(order, "FILLED", qty, virtual_fill_price=order["limit_price"],
                         virtual_quote_price=str(q.price), virtual_quote_as_of=q.as_of)
