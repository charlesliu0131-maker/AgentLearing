"""D01 任务 6 · LLMClient 解析与错误路径测试。

全部通过 httpx.MockTransport 注入固定响应，不发起任何真实网络调用、不花钱。
用 ``python -m pytest`` 从 CH1-D01 目录运行（cwd 进入 sys.path[0]，``import app``
解析到当天的 CH1-D01/app）。
"""

import json

import httpx
import pytest

from app.config import Settings
from app.llm.client import (
    ChatResult,
    LLMClient,
    LLMHTTPError,
    ResponseParseError,
)

# 仅用于构造 Settings 的假 key；刻意不含真实密钥前缀，满足提交 grep 要求。
FAKE_KEY = "unit-test-fake-key"


def _settings(**overrides) -> Settings:
    return Settings(deepseek_api_key=FAKE_KEY, **overrides)


def _client(handler, **settings_overrides) -> LLMClient:
    transport = httpx.MockTransport(handler)
    return LLMClient(_settings(**settings_overrides), transport=transport)


def _payload() -> dict:
    return {
        "id": "chatcmpl-d01",
        "object": "chat.completion",
        "model": "deepseek-flash",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "你好，西湖。"},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
    }


def test_chat_returns_parsed_fields():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["authorization"] = request.headers.get("authorization")
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=_payload())

    result = _client(handler).chat(
        [{"role": "user", "content": "介绍西湖"}], max_tokens=60, temperature=0.0
    )

    # 契约要求的字段全部按 Chat Completions 路径解析正确
    assert isinstance(result, ChatResult)
    assert result.text == "你好，西湖。"
    assert result.prompt_tokens == 11
    assert result.completion_tokens == 7
    assert result.finish_reason == "stop"
    assert result.model == "deepseek-flash"
    assert result.latency_ms >= 0.0

    # 请求装配正确：端点、模型、采样参数、鉴权头
    assert seen["url"].endswith("/chat/completions")
    assert seen["body"]["model"] == "deepseek-flash"
    assert seen["body"]["messages"] == [{"role": "user", "content": "介绍西湖"}]
    assert seen["body"]["max_tokens"] == 60
    assert seen["body"]["temperature"] == 0.0
    assert seen["body"]["stream"] is False
    assert seen["authorization"] == f"Bearer {FAKE_KEY}"


def test_finish_reason_length_is_preserved():
    payload = _payload()
    payload["choices"][0]["finish_reason"] = "length"
    payload["choices"][0]["message"]["content"] = "西湖是"  # 被截断的半句

    result = _client(lambda request: httpx.Response(200, json=payload)).chat(
        [{"role": "user", "content": "写长文"}], max_tokens=16
    )

    # finish_reason 必须原样带出，client 不把 length 改写成 stop
    assert result.finish_reason == "length"
    assert result.text == "西湖是"
    # length 是未完成信号，不能被当作完整结果
    assert result.finish_reason != "stop"


def test_http_error_raises_with_status():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401, json={"error": {"message": "Authentication Fails"}}
        )

    with pytest.raises(LLMHTTPError) as exc_info:
        _client(handler).chat([{"role": "user", "content": "hi"}])

    assert exc_info.value.status_code == 401
    assert "Authentication Fails" in exc_info.value.body


def test_retry_after_header_is_read():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            json={"error": {"message": "rate limited"}},
            headers={"Retry-After": "2"},
        )

    with pytest.raises(LLMHTTPError) as exc_info:
        _client(handler).chat([{"role": "user", "content": "hi"}])

    assert exc_info.value.status_code == 429
    assert exc_info.value.retry_after == "2"


def test_bad_body_raises_response_parse_error():
    # 情况一：200 但缺少 choices
    with pytest.raises(ResponseParseError):
        _client(lambda request: httpx.Response(200, json={"unexpected": {}})).chat(
            [{"role": "user", "content": "hi"}]
        )

    # 情况二：200 但响应体根本不是 JSON（如网关 HTML 错误页）
    with pytest.raises(ResponseParseError):
        _client(
            lambda request: httpx.Response(200, text="<html>bad gateway</html>")
        ).chat([{"role": "user", "content": "hi"}])


def test_extra_body_is_merged_into_payload():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=_payload())

    _client(handler).chat(
        [{"role": "user", "content": "hi"}],
        max_tokens=60,
        extra_body={"thinking": {"type": "disabled"}},
    )

    # 厂商扩展键透传进请求体（exp/01 用它关闭 deepseek-flash 默认推理）
    assert seen["body"]["thinking"] == {"type": "disabled"}
    # 契约规定的默认键一个不少、不被透传覆盖
    assert seen["body"]["model"] == "deepseek-flash"
    assert seen["body"]["messages"] == [{"role": "user", "content": "hi"}]
    assert seen["body"]["max_tokens"] == 60
    assert seen["body"]["stream"] is False
