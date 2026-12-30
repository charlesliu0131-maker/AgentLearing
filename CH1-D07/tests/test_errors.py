"""D01 任务 6 · classify 三分类与 backoff 区间测试（不发请求）。"""

import httpx
import pytest

from app.llm.client import LLMHTTPError, ResponseParseError
from app.llm.errors import Decision, backoff_seconds, classify


def test_classify_429_retry():
    decision, reason = classify(LLMHTTPError(429, "too many requests"))
    assert decision is Decision.RETRY
    assert decision.value == "retry"
    assert "429" in reason


@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
def test_classify_retry_status_codes(status):
    assert classify(LLMHTTPError(status, "server error"))[0] is Decision.RETRY


@pytest.mark.parametrize("status", [400, 401, 402, 403, 404, 422])
def test_classify_give_up_status_codes(status):
    assert classify(LLMHTTPError(status, "client error"))[0] is Decision.GIVE_UP


def test_classify_401_give_up():
    decision, reason = classify(LLMHTTPError(401, "bad key"))
    assert decision is Decision.GIVE_UP
    assert decision.value == "give_up"
    assert "401" in reason


def test_classify_timeout_retry():
    # 纯读 / 通用超时
    decision, reason = classify(httpx.TimeoutException("timed out"))
    assert decision is Decision.RETRY
    assert "超时" in reason

    # 连接被拒
    assert classify(httpx.ConnectError("connection refused"))[0] is Decision.RETRY
    # ConnectTimeout 同时属于超时与连接错误，也必须判 RETRY
    assert classify(httpx.ConnectTimeout("connect timed out"))[0] is Decision.RETRY


def test_classify_response_parse_is_fallback():
    # 响应结构异常在 D01 枚举里已有归属：FALLBACK（后续降级链路消费）
    decision, _ = classify(ResponseParseError("missing choices"))
    assert decision is Decision.FALLBACK


def test_backoff_attempt_bounds(monkeypatch):
    import app.llm.errors as errors

    # 固定抖动为 0：验证指数基值与 8 秒封顶
    monkeypatch.setattr(errors.random, "uniform", lambda low, high: 0.0)
    assert backoff_seconds(0) == pytest.approx(0.5)
    assert backoff_seconds(1) == pytest.approx(1.0)
    assert backoff_seconds(2) == pytest.approx(2.0)
    assert backoff_seconds(3) == pytest.approx(4.0)
    assert backoff_seconds(4) == pytest.approx(8.0)
    assert backoff_seconds(10) == pytest.approx(8.0)  # min(8, ...) 封顶

    # 抖动确实叠加在基值之上：uniform 固定返回区间上界 0.2
    monkeypatch.setattr(errors.random, "uniform", lambda low, high: 0.2)
    assert backoff_seconds(0) == pytest.approx(0.7)
    assert backoff_seconds(2) == pytest.approx(2.2)
