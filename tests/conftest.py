"""테스트 실행 환경 격리.

운영 호스트(VM)의 ``.env`` 는 ``DATABASE_URL`` 을 실제 Neon 으로, 알림
토큰과 ``KIWOOM_TRADING_ENABLED=true`` 를 모두 실값으로 채워 둔다. 그
상태로 그냥 ``pytest`` 를 실행하면

  * ``database.models`` 의 모듈 레벨 엔진이 **운영 DB 에 바인딩**되고
    (``init_db()`` 를 타는 경로가 있으면 운영 스키마에 DDL 이 나간다),
  * 모킹 없이 ``send_slack_message()`` 를 부르는 테스트가 **실제 채널로
    메시지를 보낸다**.

이 파일은 그 격리를 명령줄 대신 자동으로 건다. ``load_dotenv()`` 는
기존 환경변수를 덮어쓰지 않으므로(``override=False``), 여기서 미리
넣어둔 값이 ``.env`` 를 이긴다.

**import 순서가 핵심이다.** pytest 는 테스트 모듈보다 conftest 를 먼저
import 하므로, 아래 모듈 레벨 코드가 ``config`` / ``database.models``
보다 앞서 실행된다.
"""
import atexit
import importlib
import os
import shutil
import sys
import tempfile

import pytest

_TMPDIR = tempfile.mkdtemp(prefix="mystockapp-tests-")
atexit.register(shutil.rmtree, _TMPDIR, ignore_errors=True)

_SQLITE_URL = "sqlite:///" + os.path.join(_TMPDIR, "test.db")

# 운영 값이 새어 들어오지 못하도록 강제한다. 값을 비우는 쪽(알림)은 각
# 전송 함수가 "미설정" 으로 보고 no-op 하도록 만드는 것이 목적이다.
_FORCED = {
    "AGENT_RUNTIME_ENABLED":    "false",
    "AGENT_DELIVERY_ENABLED":   "false",
    "SCANNER_READ_TOKEN":       "",
    "PORTFOLIO_READ_TOKEN":     "",
    "DATABASE_URL":            _SQLITE_URL,
    "DATABASE_DIRECT_URL":     _SQLITE_URL,
    "SLACK_WEBHOOK_URL":       "",
    "TELEGRAM_BOT_TOKEN":      "",
    "TELEGRAM_CHAT_ID":        "",
    "KIWOOM_TRADING_ENABLED":  "false",
    "KIWOOM_WEB_ENABLED":      "false",
    "AUTO_STOP_US_MODE":       "OFF",
    "AUTO_STOP_US_SELL_ALTERNATIVE": "",
    "AUTO_BUY_US_RT_MODE":     "OFF",
    "AUTO_BUY_US_RT_JOURNAL_PATH": "",
    "AUTO_STOP_US_REPLACE_ALTERNATIVE": "",
    "AUTO_STOP_US_REPLACE_ENABLED": "false",
    "ALLOCATION_JOURNAL_PATH": os.path.join(_TMPDIR, "allocation.sqlite"),
    "ALLOCATION_LIQUIDATION_SCOPE": "",
    # 키움 호출 승인기의 공유 상태를 운영 폴더와 섞지 않는다. SHADOW 는 확인 값이 없으면 한 건도 보내지 못한다.
    "KIWOOM_CALL_GATE":        "ON",
    "KIWOOM_CALL_GATE_DIR":    os.path.join(_TMPDIR, "kiwoom_gate"),
    "KIWOOM_GATE_EXCLUSIVE_KEY": "",
    "KIWOOM_GATE_P2_PACING": "",
    # 홈 디렉터리의 실제 캐시/자격증명 파일을 건드리지 않도록.
    "KIWOOM_SELL_CACHE_FILE":  os.path.join(_TMPDIR, "kiwoom_sell_analysis.json"),
    "KIWOOM_PROFILES_FILE":    os.path.join(_TMPDIR, "kiwoom_profiles.json"),
}
os.environ.update(_FORCED)

# conftest 보다 먼저 config 를 읽은 플러그인이 있었다면 지금 값으로 다시 읽는다.
if "config" in sys.modules:
    importlib.reload(sys.modules["config"])


# 승인기의 루프백 포트는 App Key 로 정해진다. 동시에 도는 다른 시험 프로세스·운영 서버와 겹치지 않게 프로세스마다 어긋나게 한다.
from trading import kiwoom_call_gate as _gate  # noqa: E402

_gate_port = _gate._port
_gate._port = lambda key: _gate_port(f"test-{os.getpid()}:{key}")
_made_gates, _gate_init = [], _gate.CallGate.__init__


def _tracked_init(self, *a, **k):
    _gate_init(self, *a, **k)
    _made_gates.append(self)


_gate.CallGate.__init__ = _tracked_init


@pytest.fixture(autouse=True)
def _release_gate_ports():
    """시험이 만든 승인기가 포트를 쥔 채 남아 다음 시험의 SHADOW 를 조용히 막지 않게 한다."""
    yield
    while _made_gates:
        _made_gates.pop().close()


@pytest.fixture(scope="session", autouse=True)
def _assert_not_bound_to_production():
    """엔진이 실제로 SQLite 에 물렸는지 확인한다 (심층 방어).

    격리가 깨지는 경로가 새로 생기면 테스트가 운영 DB 를 건드리기 전에
    여기서 먼저 멈춘다.
    """
    from database.models import engine

    assert engine.dialect.name == "sqlite", (
        f"테스트가 운영 DB 에 연결되려 한다: {engine.dialect.name}"
        f"({engine.url.host}). tests/conftest.py 의 격리가 깨졌다 — "
        "config/database.models 가 conftest 보다 먼저 import 되지 않았는지 확인할 것."
    )
    yield


@pytest.fixture(autouse=True)
def _no_sector_providers(request, monkeypatch):
    """섹터 분류 공급자(KRX-DESC, Yahoo)를 테스트에서 실제로 호출하지 않는다.

    스캔 경로 테스트가 저장 직전 섹터 표시 정보를 붙이면서 외부로 나가는 것을 막는다.
    공급자 동작 자체를 검증하는 테스트는 ``@pytest.mark.sector_providers`` 로 주입 함수를
    직접 넘겨 쓴다. 프로세스 캐시도 테스트마다 비운다.
    """
    from scanner import sector_trends

    sector_trends._cache.clear()
    if request.node.get_closest_marker("sector_providers") is None:
        monkeypatch.setattr(sector_trends, "kr_industry_map", lambda loader=None: None)
        monkeypatch.setattr(sector_trends, "yahoo_gics_sector", lambda ticker, fetcher=None: None)
    yield
    sector_trends._cache.clear()


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "sector_providers: 섹터 분류 공급자 함수를 막지 않는 테스트 (주입 함수 사용)")
