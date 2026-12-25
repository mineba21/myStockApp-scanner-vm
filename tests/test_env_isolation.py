"""운영 호스트의 .env 가 테스트에 섞이지 않는지 확인한다 (tests/conftest.py 의 격리)."""
import os

import pytest

import config
from trading import kiwoom_readonly

KEY = "MYSTOCKAPP_TEST_DOTENV_LEAK"


@pytest.mark.parametrize("module", [config, kiwoom_readonly], ids=lambda m: m.__name__)
def test_dotenv_file_is_not_loaded(module, tmp_path):
    # VM 처럼 .env 가 있어도 앱 모듈의 load_dotenv 가 값을 환경에 넣지 않아야 한다.
    env = tmp_path / ".env"
    env.write_text(f"{KEY}=true\n", encoding="utf-8")
    try:
        module.load_dotenv(env)
    finally:
        leaked = os.environ.pop(KEY, None) is not None
    assert not leaked          # os.environ 을 직접 비교하면 실패 메시지에 환경변수 값이 찍힌다
