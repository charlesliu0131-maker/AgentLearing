"""D01 任务 1 · Settings 配置测试：绝对路径定位 .env、缺 key fail-fast、脱敏。"""

import pytest
from pydantic import ValidationError

from app.config import ENV_FILE, Settings


def test_env_file_resolves_to_shared_dotenv():
    # 不依赖运行时 cwd：CH1-D01/app/config.py 的 parents[2] 必须指向 Coding/.env
    assert ENV_FILE.name == ".env"
    assert ENV_FILE.as_posix().endswith("Coding/.env")


def test_missing_api_key_fails_at_construction(monkeypatch):
    # 即使真实 .env 存在，也通过 _env_file=None + 清环境变量模拟「完全没配 key」
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("deepseek_api_key", raising=False)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_repr_and_redacted_never_leak_key():
    secret_like = "unit-test-fake-key"
    settings = Settings(deepseek_api_key=secret_like)

    assert secret_like not in repr(settings)
    assert secret_like not in str(settings)
    assert settings.redacted()["deepseek_api_key"] == "***"
    # 非敏感默认值仍可正常展示
    assert settings.default_model == "deepseek-flash"
    assert settings.timeout_s == 30.0
