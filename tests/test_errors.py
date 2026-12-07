import httpx

from app.llm.client import LLMHTTPError, ResponseParseError
from app.llm.errors import Decision, classify


def test_401_is_fatal():
    decision, reason = classify(LLMHTTPError(401, "unauthorized"))
    assert decision is Decision.FATAL
    assert "401" in reason


def test_429_is_retry_and_reason_contains_retry_after():
    decision, reason = classify(LLMHTTPError(429, "slow down", retry_after="12"))
    assert decision is Decision.RETRY
    assert "Retry-After" in reason
    assert "12" in reason


def test_429_without_retry_after_is_retry():
    decision, reason = classify(LLMHTTPError(429, "slow down"))
    assert decision is Decision.RETRY
    assert "429" in reason


def test_500_is_retry():
    decision, reason = classify(LLMHTTPError(500, "internal error"))
    assert decision is Decision.RETRY


def test_timeout_is_retry():
    decision, reason = classify(httpx.TimeoutException("timed out"))
    assert decision is Decision.RETRY


def test_length_finish_reason_is_fallback():
    exc = Exception("truncated")
    exc.finish_reason = "length"
    decision, reason = classify(exc)
    assert decision is Decision.FALLBACK


def test_parse_error_is_fallback():
    decision, _ = classify(ResponseParseError("响应结构异常"))
    assert decision is Decision.FALLBACK


def test_plain_value_error_is_fatal():
    decision, _ = classify(ValueError("boom"))
    assert decision is Decision.FATAL


def test_unknown_exception_is_fatal():
    decision, reason = classify(RuntimeError("boom"))
    assert decision is Decision.FATAL
