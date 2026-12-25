"""키움 호출 승인기 성능 비교용 가상 시간 모의 (테스트 전용). 실제 키움·네트워크 호출 없음.

실제 제품 코드(S01 runner·Engine·LiveStopSellBroker·저널, 토큰 발급 모듈, SHADOW CallBudget·build_market_data)를 그대로 돌리고,
HTTP 전송(`HTTPAdapter.send`)과 시간만 가짜로 바꾼다. 작업마다 실제 스레드를 쓰되 한 번에 하나만 실행하므로 결과가 결정적이다.

서버 모형의 한도(최근 1초 조회 5건, 주문 10건)는 전달받은 수치를 넣은 **가정**이다. 실제 산정 방식은 미검증이다.
응답 지연은 (seed, 주체, 30초 구간, TR, 종목, 그 구간에서 몇 번째)로 정한다: 다른 주체의 호출이나 429 재시도가 늘어도
S01 이 나머지 호출에서 겪는 지연은 바뀌지 않아 환경끼리 짝지어 비교할 수 있다.
"""
from __future__ import annotations

import functools
import hashlib
import heapq
import itertools
import json
import os
import random
import sqlite3
import threading
import time
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

import requests
from requests.adapters import HTTPAdapter
from requests.structures import CaseInsensitiveDict

NY, KST = ZoneInfo("America/New_York"), ZoneInfo("Asia/Seoul")
START = datetime(2026, 11, 23, 10, 0, tzinfo=NY).timestamp()       # 월요일 정규장
APP_KEY = "sim-app-key"
ORDER_APIS = {"ust20000", "ust20001", "ust20003"}
_REAL = (time.time, time.sleep, time.monotonic)


class Stop(BaseException):
    pass


class Kernel:
    """협력형 가상 시간. 등록된 스레드만 가상 시각을 본다."""

    def __init__(self, start=START):
        self.t, self.end = start, start
        self._heap, self._seq = [], itertools.count()
        self._main = threading.Semaphore(0)
        self.names, self._sems, self.errors, self._stopping = {}, {}, [], False
        self._threads = []

    def now(self):
        return self.t

    def me(self):
        return self.names.get(threading.get_ident())

    def spawn(self, name, fn, at=None):
        sem = threading.Semaphore(0)

        def body():
            sem.acquire()
            self.names[threading.get_ident()] = name
            self._sems[threading.get_ident()] = sem
            try:
                if not self._stopping:
                    fn()
            except Stop:
                pass
            except BaseException:
                self.errors.append((name, traceback.format_exc()))
            finally:
                self._main.release()
        th = threading.Thread(target=body, daemon=True)
        th.start()
        self._threads.append(th)
        heapq.heappush(self._heap, (self.t if at is None else at, next(self._seq), sem))

    def sleep(self, sec):
        sem = self._sems[threading.get_ident()]
        heapq.heappush(self._heap, (self.t + max(0.0, sec), next(self._seq), sem))
        self._main.release()
        sem.acquire()
        if self._stopping:
            raise Stop()

    def run(self, until):
        while self._heap and self._heap[0][0] <= until:
            self.t, _, sem = heapq.heappop(self._heap)
            sem.release()
            self._main.acquire()
        self.t = until
        self._stopping = True
        while self._heap:
            _, _, sem = heapq.heappop(self._heap)
            sem.release()
            self._main.acquire()
        for th in self._threads:
            th.join(5)

    def patched_time(self):
        def pick(virtual, real):
            return lambda *a: (virtual if self.me() else real)(*a)
        return [mock.patch.object(time, "time", pick(self.now, _REAL[0])),
                mock.patch.object(time, "sleep", pick(self.sleep, _REAL[1])),
                mock.patch.object(time, "monotonic", pick(self.now, _REAL[2]))]


class VirtualLock:
    """발급 잠금 대역. 누가 얼마나 기다렸고 그동안 누가 쥐고 있었는지 남긴다."""

    def __init__(self, kernel):
        self.k, self.owner, self.waits = kernel, None, []

    def acquire(self, blocking=True, timeout=-1):
        started, holder = self.k.now(), self.owner
        while self.owner is not None:
            if not blocking or (timeout >= 0 and self.k.now() - started >= timeout):
                self.waits.append((self.k.me(), holder, self.k.now() - started))
                return False
            self.k.sleep(0.005)
        if self.k.now() > started:
            self.waits.append((self.k.me(), holder, self.k.now() - started))
        self.owner = self.k.me() or "main"
        return True

    def release(self):
        self.owner = None

    def locked(self):
        return self.owner is not None

    __enter__ = lambda self: self.acquire()

    def __exit__(self, *a):
        self.release()


@dataclass
class Order:
    no: str
    ticker: str
    qty: int
    price: str
    at: float
    filled: int = 0
    cancelled: int = 0
    cancel_at: float | None = None        # 서버가 취소를 확정하는 시각

    @property
    def remaining(self):
        return self.qty - self.filled - self.cancelled


@dataclass
class Call:
    at: float
    who: str
    api: str
    ticker: str
    status: int = 0
    done: float | None = None
    body: dict = field(default_factory=dict)
    level: int | None = None              # 승인기 등급 (호출 흐름의 값)


def _level():
    try:
        from trading.kiwoom_call_gate import _LEVEL
    except ImportError:
        return None
    return _LEVEL.get()


class Server:
    """가짜 키움. 최근 1초 전송 수가 한도를 넘으면 429."""

    def __init__(self, kernel, seed, *, read_limit=5, order_limit=10, retry_after=None):
        self.k, self.seed = kernel, seed
        self.read_limit, self.order_limit, self.retry_after = read_limit, order_limit, retry_after
        self.seen, self.calls, self.orders, self.hold = {}, [], [], {}
        self.stops, self.drop_at, self.token, self.expire_at = {}, {}, "T1", []
        self.fill_plan = {}               # 주문 순번 → [(지연, 수량)]
        self.confirm_delay = {}
        self.stall = None                 # fn(Call) → 추가 정체 초 (timeout 과 무관하게 응답이 늘어진다)
        self.break_response = None        # fn(Call) → True 면 처리 뒤 연결이 끊긴 것처럼 예외
        self.force_status = None          # fn(Call) → 상태 코드 | None
        self._ord = itertools.count(1000)

    def _latency(self, call):
        key = (call.who, int((call.at - START) // 30), call.api, call.ticker)
        n = self.seen[key] = self.seen.get(key, 0) + 1
        return min(1.5, max(0.05, random.Random(f"{self.seed}:{key}:{n}").lognormvariate(-1.2, 0.4)))

    def _settle(self):
        """지금까지 도래한 체결·취소 확정을 반영한다."""
        for i, o in enumerate(self.orders):
            for delay, qty in self.fill_plan.get(i, ()):
                due, qty = o.at + delay, min(qty, o.qty)
                if due <= self.k.now() and (o.cancel_at is None or due < o.cancel_at) and qty > o.filled:
                    self.hold[o.ticker] -= qty - o.filled
                    o.filled = qty
            if o.cancel_at is not None and o.cancel_at <= self.k.now() and not o.cancelled:
                o.cancelled = o.qty - o.filled

    def price(self, ticker):
        stop = self.stops[ticker]
        return stop * 0.99 if self.k.now() >= self.drop_at.get(ticker, float("inf")) else stop * 1.05

    def send(self, adapter, request, **kw):
        api = request.headers.get("api-id") or "oauth"
        body = json.loads(request.body) if request.body else {}
        call = Call(self.k.now(), self.k.me() or "?", api, body.get("stk_cd", ""), body=body, level=_level())
        self.calls.append(call)
        latency = self._latency(call)
        group = [c for c in self.calls if (c.api in ORDER_APIS) == (api in ORDER_APIS)
                 and call.at - 1.0 < c.at <= call.at]
        limited = len(group) > (self.order_limit if api in ORDER_APIS else self.read_limit)
        self.k.sleep(latency / 2)
        self._settle()
        status, payload = 200, None
        forced = self.force_status(call) if self.force_status else None
        if forced or limited:
            status, payload = forced or 429, {"return_code": 5, "return_msg": "limit"}
        else:
            while self.expire_at and self.expire_at[0] <= self.k.now():
                self.expire_at.pop(0)
                self.token = f"T{int(self.token[1:]) + 1}"
            auth = request.headers.get("authorization", "")
            if api != "oauth" and auth != f"Bearer {self.token}":
                payload = {"return_code": 3, "return_msg": "인증에 실패했습니다[8005:Token이 유효하지 않습니다]"}
            else:
                payload = getattr(self, "_" + api, self._default)(body)
        call.status = status
        self.k.sleep(latency / 2 + (self.stall(call) if self.stall else 0.0))
        call.done = self.k.now()
        if self.break_response and self.break_response(call):
            raise requests.exceptions.ReadTimeout("sim: 응답 유실")
        r = requests.Response()
        r.status_code, r._content, r.url, r.request, r.encoding = (
            status, json.dumps(payload).encode(), request.url, request, "utf-8")
        r.headers = CaseInsensitiveDict({"Content-Type": "application/json"})
        if status == 429 and self.retry_after is not None:
            r.headers["Retry-After"] = str(self.retry_after)
        return r

    # ── TR ──────────────────────────────────────────────────
    def _default(self, body):
        return {"return_code": 0, "result_list": []}

    def _oauth(self, body):
        # 만료 해석은 실제 시각(datetime.now) 기준이다
        return {"return_code": 0, "token": self.token, "token_type": "Bearer",
                "expires_dt": (datetime.now(timezone.utc).astimezone(KST) + timedelta(hours=24)).strftime("%Y%m%d%H%M%S")}

    def _usa20101(self, body):
        t = datetime.fromtimestamp(self.k.now(), NY)
        price = self.price(body["stk_cd"]) if body["stk_cd"] in self.stops else 100.0
        return {"return_code": 0, "stk_cd": body["stk_cd"], "stex_tp": body["stex_tp"], "cur_prc": f"{price:.2f}",
                "dt": t.strftime("%Y%m%d"), "bid_tm": t.strftime("%H:%M")}

    def _ust21070(self, body):
        rows = []
        for ticker, qty in self.hold.items():
            live = sum(o.remaining for o in self.orders if o.ticker == ticker)
            if qty:
                rows.append({"stk_cd": ticker, "poss_qty": str(qty), "sell_alowq": str(qty - live),
                             "frgn_stk_book_uv": "60"})
        return {"return_code": 0, "result_list": rows}

    def _ust21150(self, body):
        rows = []
        for o in self.orders:
            if datetime.fromtimestamp(o.at, NY).strftime("%Y%m%d") != body["ord_dt"]:
                continue
            state = "취소완료" if o.cancelled else "체결완료" if o.filled == o.qty else "접수"
            rows.append({"crnc_code": "USD", "slby_tp_nm": "매도", "stk_cd": o.ticker, "ord_qty": str(o.qty),
                         "cntr_qty": str(o.filled), "ord_remnq": str(o.remaining), "cncl_qty": str(o.cancelled),
                         "mdfy_qty": "0", "ord_time": datetime.fromtimestamp(o.at, KST).strftime("%H:%M:%S"),
                         "ord_stat_nm": state, "ord_no": o.no.zfill(9), "ord_uv": o.price})
        return {"return_code": 0, "result_list": rows} if rows else {"return_code": 20, "return_msg": "체결내역이 없습니다"}

    def _ust20001(self, body):
        o = Order(str(next(self._ord)), body["stk_cd"], int(body["ord_qty"]), body["ord_uv"], self.k.now())
        self.orders.append(o)
        return {"return_code": 0, "ord_no": o.no}

    def _ust20003(self, body):
        o = next(o for o in self.orders if int(o.no) == int(body["orig_ord_no"]))
        o.cancel_at = self.k.now() + self.confirm_delay.get(self.orders.index(o), 5.0)
        return {"return_code": 0, "ord_no": str(next(self._ord))}


TICKERS = ("AAA", "BBB", "CCC", "DDD", "EEE", "FFF")
ENVS = ("s01_only", "gate_off", "gate_shadow", "gate_off_paced", "gate_shadow_paced", "legacy_shadow")


class Sim:
    """한 번의 모의. env: s01_only(승인기 끔·SHADOW 없음) / gate_off(승인기·자동매수 OFF) / gate_shadow(승인기·SHADOW)
    / *_paced(P2 조회를 S01 과 겹칠 때 늦추는 선택 기능까지 켬) / legacy_shadow(승인기 없이 SHADOW: 승인기 도입 전 코드에서만 뜻이 있다)."""

    def __init__(self, env, seed, workdir, *, positions=6, triggers=2, p2=True, shadow_tickers=20, fixed_screen=False,
                 screen=(40, 80), faults=False):
        assert env in ENVS
        self.env, self.seed = env, seed
        self.dir = Path(workdir) / f"{env}-{seed}"
        self.dir.mkdir(parents=True)
        self.k = Kernel()
        self.srv = Server(self.k, seed)
        self.rng = random.Random(f"{seed}:scenario")
        self.tickers, self.shadow_tickers, self.p2 = TICKERS[:positions], shadow_tickers, p2
        self.triggered = self.tickers[:triggers]
        self.ticks, self.alerts, self.shadow_log = [], [], []
        self.lock = VirtualLock(self.k)
        self.on_tick = None
        self.screen = screen                 # 화면 조회 간격(초). 기본값이 기준 모델이고 다른 값은 추가 스트레스에만 쓴다
        self.lost_orders = 0                 # 응답을 잃어 UNKNOWN 이 된 주문 수
        self.fixed_screen = fixed_screen     # True: 화면 조회 시작 시각이 앞 조회가 걸린 시간과 무관하다
        self.trouble = {"read_budget": 0, "lease_lost": 0}      # C8: 조회 예산 소진, lease 상실 (예외가 만들어진 횟수)
        for i, t in enumerate(self.tickers):
            self.srv.stops[t], self.srv.hold[t] = 45.0 + i, 10
        for t in self.triggered:
            self.srv.drop_at[t] = START + self.rng.uniform(60, 180)
        for i in range(triggers):
            self.srv.fill_plan[i] = [(self.rng.uniform(20, 200), self.rng.randint(1, 6))]
            self.srv.confirm_delay[i] = self.rng.uniform(2, 40)
        for i in range(triggers, 2 * triggers):
            self.srv.fill_plan[i] = [(self.rng.uniform(20, 60), 10 ** 6)]
        if faults:
            self._faults()

    def _faults(self):
        """세 환경에 똑같이 거는 장애: 토큰 만료, 매도 주문 응답 유실(UNKNOWN), S01 조회 응답 유실, S01·화면의 429(Retry-After 90초),
        SHADOW 응답 정체. 언제 거는지는 seed 로만 정해진다."""
        rng = random.Random(f"{self.seed}:faults")
        srv, done = self.srv, set()
        at = {n: START + rng.uniform(60, 600) for n in ("expire", "read", "s01_429", "p2_429")}
        srv.expire_at, srv.retry_after = [at["expire"]], 90

        def once(name, hit):
            if name in done or not hit:
                return False
            done.add(name)
            return True

        def lost(c):
            # 짝수 seed 만: UNKNOWN 이 남으면 S01 이 SHADOW 를 끝까지 허가하지 않으므로, 홀수 seed 에서 SHADOW 가 도는 상태의 장애를 본다
            if self.seed % 2 == 0 and once("order", c.who == "S01" and c.api == "ust20001" and c.ticker == self.tickers[0]):
                self.lost_orders += 1
                return True
            return once("read", c.who == "S01" and c.api == "usa20101" and c.at >= at["read"])

        def limited(c):
            return 429 if (once("s01_429", c.who == "S01" and c.api == "usa20101" and c.at >= at["s01_429"])
                           or once("p2_429", c.who == "P2" and c.api != "oauth" and c.at >= at["p2_429"])) else None
        slow = random.Random(f"{self.seed}:stall")
        srv.break_response, srv.force_status = lost, limited
        srv.stall = lambda c: slow.uniform(2, 20) if c.who == "SHADOW" and slow.random() < 0.1 else 0.0

    # ── 환경 ────────────────────────────────────────────────
    def _env(self):
        from trading.auto_stop.settings import CONTRACTS
        env = {"KIWOOM_WEB_ENABLED": "true", "KIWOOM_TRADING_ENABLED": "true", "ACCOUNT1_ORDER_ENABLED": "true",
               "AUTO_STOP_US_MODE": "LIVE", "AUTO_STOP_US_REPLACE_ENABLED": "true",
               "AUTO_STOP_US_VERIFIED_CONTRACTS": ",".join(CONTRACTS),
               "SCANNER_ORDER_JOURNAL_PATH": str(self.dir / "s01.sqlite"),
               "AUTO_BUY_US_RT_MODE": "SHADOW" if "shadow" in self.env else "OFF",
               "KIWOOM_CALL_GATE": "ON" if self.env.startswith("gate") else "OFF",
               "KIWOOM_GATE_P2_PACING": "ON" if "paced" in self.env else "OFF",
               "KIWOOM_CALL_GATE_DIR": str(self.dir / "gate"),
               "KIWOOM_GATE_EXCLUSIVE_KEY": hashlib.sha256(APP_KEY.encode()).hexdigest()[:16]}
        return mock.patch.dict(os.environ, env)

    def _patches(self):
        from trading.auto_buy_us import limiter, runner as buy_runner
        from trading.auto_stop import runner
        from trading.auto_stop.brokers import LiveStopSellBroker, ReadBudgetExhausted
        from trading.auto_stop.engine import Engine
        from trading.auto_stop.store import LeaseLost
        from trading.kiwoom_readonly import KiwoomConfig
        from web import kiwoom_holdings as kh
        now = self.k.now
        config = KiwoomConfig(APP_KEY, "sim-secret", "real")
        srv = self.srv

        def counted(name):
            def init(exc, *a, **k):
                self.trouble[name] += 1
                Exception.__init__(exc, *a, **k)
            return init
        out = [mock.patch.object(ReadBudgetExhausted, "__init__", counted("read_budget")),
               mock.patch.object(LeaseLost, "__init__", counted("lease_lost")), self._env(), *self.k.patched_time(),
               mock.patch.object(HTTPAdapter, "send", lambda adapter, req, **kw: srv.send(adapter, req, **kw)),
               mock.patch.object(KiwoomConfig, "from_profile", classmethod(lambda cls, p, f=None: config)),
               mock.patch.object(runner, "Engine", functools.partial(Engine, clock=now)),
               mock.patch.object(runner, "LiveStopSellBroker", functools.partial(LiveStopSellBroker, clock=now)),
               mock.patch.object(runner, "notifier", lambda sev, text: self.alerts.append((now(), sev, text)) or True),
               mock.patch.object(runner, "_LOCK", threading.Lock()),
               mock.patch.object(buy_runner, "_BUDGET", None),
               mock.patch.object(buy_runner, "CallBudget",
                                 functools.partial(limiter.CallBudget, clock=now, sleep=self.k.sleep)),
               mock.patch.object(kh, "_TOKEN_LOCK", self.lock)]
        from trading import kiwoom_call_gate as G
        if hasattr(G, "in_background"):       # 뒤쪽 스레드의 일은 같은 가상 시각에 별도 작업으로 돈다
            real = G.in_background
            out.append(mock.patch.object(G, "in_background",
                                         lambda job: self.k.spawn("GATE", job) or True if self.k.me() else real(job)))
        out += [mock.patch.object(kh, n, {}) for n in
                ("_TOKEN_CACHE", "_TOKEN_GEN", "_TOKEN_ATTEMPTS", "_TOKEN_LAST_ATTEMPT", "_LAST_TOKEN")]
        return out

    # ── 작업 ────────────────────────────────────────────────
    def _s01(self):
        from trading.auto_stop import runner
        rng = random.Random(f"{self.seed}:jitter")
        due = START
        while True:
            self.k.sleep(max(0.0, due + rng.uniform(0, 0.05) - self.k.now()))
            began = self.k.now()
            out = runner.auto_stop_us_tick()
            self.ticks.append((began, self.k.now(), out))
            if self.on_tick:
                self.on_tick(self)
            due += 30
            while due < self.k.now():           # APScheduler coalesce: 지나간 실행은 건너뛴다
                due += 30

    def _shadow(self):
        from trading.auto_buy_us import market, runner as buy_runner
        from trading.auto_buy_us.limiter import BudgetExhausted, RateLimited
        from trading.auto_buy_us.settings import Settings
        due, force = START + 15, False
        while True:
            self.k.sleep(max(0.0, due - self.k.now()))
            budget = buy_runner._budget(Settings.from_env())
            budget.start_tick()
            got, end = 0, "done"
            try:
                md = market.build_market_data(budget.settings, budget, force_token=force)
                for i in range(self.shadow_tickers):
                    got += md.quote(f"S{i:02d}", "ND").valid
                force = md.token_invalid
            except (BudgetExhausted, RateLimited) as exc:
                end = type(exc).__name__
            except market.AuthFailed:
                force, end = True, "AuthFailed"
            except requests.RequestException as exc:
                end = type(exc).__name__
            self.shadow_log.append((self.k.now(), got, end))
            due += 30
            while due < self.k.now():
                due += 30

    def _screen(self):
        """사용자 화면·MCP 조회 (P2): 40~80초마다 연속 6건."""
        from trading.kiwoom_readonly import KiwoomConfig, KiwoomError, KiwoomReadOnlyClient
        from web import kiwoom_holdings as kh
        rng = random.Random(f"{self.seed}:screen")
        due = START
        while True:
            due = (due if self.fixed_screen else self.k.now()) + rng.uniform(*self.screen)
            self.k.sleep(due - self.k.now())
            config = KiwoomConfig.from_profile("account1")
            c = KiwoomReadOnlyClient(config)
            try:
                token = kh._get_token("account1", config, c, reason="holdings")
                for call in (c.get_overseas_deposit, c.get_overseas_currency_valuation, c.get_overseas_valuation,
                             c.get_overseas_account_balance, c.get_overseas_deposit, c.get_overseas_valuation):
                    call(str(token))
            except (KiwoomError, requests.RequestException):
                pass

    def run(self, seconds=720, setup=None):
        from decimal import Decimal
        from tests.auto_stop_fakes import migrated_journal
        from trading.auto_stop.store import AutoStopStore
        patches = self._patches()
        for p in patches:
            p.start()
        try:
            self.store = AutoStopStore(migrated_journal(self.dir / "s01.sqlite"))
            self.ids = {t: self.store.insert_position(
                START - 60, mode="LIVE", ticker=t, exchange="ND", source="MANUAL_LINK", scan_result_id=i + 1,
                signal_snapshot={}, stop_price=Decimal(str(self.srv.stops[t])), qty=10, broker_qty=10, avg_cost="60",
                max_active=20) for i, t in enumerate(self.tickers)}
            if setup:
                setup(self)
            self.k.spawn("S01", self._s01)
            if self.p2:
                self.k.spawn("P2", self._screen)
            if "shadow" in self.env:
                self.k.spawn("SHADOW", self._shadow)
            self.k.run(START + seconds)
            self.orders = self.store.orders()
            from trading import kiwoom_call_gate as G
            self.p2_waits = [w for g in G._GATES.values() if str(self.dir) in g.directory
                             for w in getattr(g, "_stats", {}).get(2, {}).get("waited", ())]
            stuck = [g.claim_error for g in G._GATES.values() if str(self.dir) in g.directory and getattr(g, "claim_error", None)]
            assert not stuck, stuck                           # 권한을 얻지 못하면 SHADOW 없이 통과하는 빈 모의가 된다
            with sqlite3.connect(self.dir / "s01.sqlite") as db:
                self.trouble["quote_stale"] = sum(line.count("quote_stale") for line in db.iterdump()
                                                  if line.startswith("INSERT"))
        finally:
            for p in reversed(patches):
                p.stop()
        if self.k.errors:
            raise AssertionError("\n".join(f"{n}: {e}" for n, e in self.k.errors))
        return self

    # ── 측정 ────────────────────────────────────────────────
    def sent(self, who=None, api=None):
        return [c for c in self.srv.calls if (who is None or c.who == who) and (api is None or c.api == api)]

    def result(self):
        """단계별 시각과 지연, 감시 간격, 429, 토큰, 안전 집계."""
        stages, clock = {}, {}
        for t in self.triggered:
            sells = [c for c in self.sent("S01", "ust20001") if c.ticker == t]
            cancels = [c for c in self.sent("S01", "ust20003") if c.ticker == t]
            first = next((o for o in self.srv.orders if o.ticker == t), None)
            for name, rows in (("first_sell", sells[:1]), ("cancel_request", cancels[:1]), ("replace", sells[1:2])):
                clock.update({f"{t}:{name}": c.at - START for c in rows})
            if sells:
                stages[f"{t}:first_sell"] = sells[0].at - self.srv.drop_at[t]
            if cancels:
                stages[f"{t}:cancel_request"] = cancels[0].at - (sells[0].done + 300)
            if first is not None and first.cancelled:
                seen = [c.done for c in self.sent("S01", "ust21150") if c.done and c.at >= first.cancel_at]
                if seen:
                    stages[f"{t}:cancel_confirm"] = seen[0] - first.cancel_at
                if len(sells) > 1:
                    stages[f"{t}:replace"] = sells[1].at - first.cancel_at
        gaps = {}
        for t in self.tickers:
            # 청산이 시작된 종목은 더 감시하지 않으므로 하락 시각까지만 본다
            at = [c.at for c in self.sent("S01", "usa20101") if c.ticker == t and c.at < self.srv.drop_at.get(t, 1e18)]
            gaps[t] = [b - a for a, b in zip(at, at[1:])]
        s01_429 = sum(c.status == 429 for c in self.sent("S01"))
        return {"stages": stages, "at": clock, "trouble": self.trouble, "gaps": gaps, "s01_429": s01_429,
                "p2_429": sum(c.status == 429 for c in self.sent("P2")),
                # 429 를 받은 호출의 최근 1초 창에 SHADOW 가 들어 있던 건수: SHADOW 가 직접 더한 429 노출
                "exposed_429": sum(any(x.who == "SHADOW" and c.at - 1.0 < x.at <= c.at for x in self.srv.calls)
                                   for c in self.srv.calls if c.status == 429 and c.who != "SHADOW"),
                "shadow_429": sum(c.status == 429 for c in self.sent("SHADOW")),
                "calls": {w: len(self.sent(w)) for w in ("S01", "P2", "SHADOW")},
                "token": {w: len(self.sent(w, "oauth")) for w in ("S01", "P2", "SHADOW")},
                "token_wait": [w for w in self.lock.waits if w[0] == "S01"],
                "tick_sec": [e - b for b, e, _ in self.ticks], "tick_status": sorted({o["status"] for *_, o in self.ticks}),
                "oversold": self.oversold(), "shadow_orders": sum(c.api in ORDER_APIS for c in self.sent("SHADOW")),
                "early_replace": self.early_replace(), "lost_orders": self.lost_orders,
                "shadow_at_once": self.shadow_at_once(), "p2_waits": self.p2_waits,
                "shadow_ticks": sum(got > 0 for _, got, _ in self.shadow_log)}

    def shadow_at_once(self):
        """동시에 응답을 기다린 SHADOW 요청의 최대 수."""
        marks = sorted((t, d) for c in self.sent("SHADOW") for t, d in ((c.at, 1), (c.done or c.at, -1)))
        now = most = 0
        for _, d in marks:
            now += d
            most = max(most, now)
        return most

    def oversold(self):
        """종목별로 (체결 + 살아 있을 수 있는 잔량)이 처음 보유 10주를 넘은 순간이 있었는지."""
        bad = 0
        for t in self.tickers:
            rows = [o for o in self.srv.orders if o.ticker == t]
            for o in rows:
                live = sum((p.qty if p.cancel_at is None or p.cancel_at > o.at else p.filled) for p in rows if p.at <= o.at)
                bad += live > 10
        return bad

    def early_replace(self):
        """취소가 서버에서 확정되기 전에 같은 종목을 다시 매도한 건수."""
        bad = 0
        for t in self.tickers:
            rows = [o for o in self.srv.orders if o.ticker == t]
            bad += sum(1 for a, b in zip(rows, rows[1:]) if a.cancel_at is None or b.at < a.cancel_at)
        return bad
