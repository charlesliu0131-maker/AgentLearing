import pytest
from pydantic import ValidationError

from app.config import Settings


def test_missing_key_raises(monkeypatch, tmp_path):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)

    with pytest.raises(ValidationError) as exc_info:
        Settings()

    assert "deepseek_api_key" in str(exc_info.value)
