"""D02 任务 6 · DeepSeekStreamAdapter 测试。

用 httpx.MockTransport 注入**假 SSE 字节流**，不发起真实网络调用。
pytest-asyncio 未安装，因此异步生成器统一在普通同步测试里用
``asyncio.run(...)`` 驱动。

覆盖 P17 的 4 类边界 + 请求装配 + 字节级拆包穿透 + [DONE] 标记。
"""

import asyncio
import json

import httpx
import pytest

from app.config import Settings
from app.llm.adapter import (
    DeepSeekStreamAdapter,
    ModelStreamEvent,
    normalize_vendor_frame,
)
from app.llm.client import LLMHTTPError

# 仅用于构造 Settings 的假 key；不含真实密钥前缀，满足提交 grep 扫描。
FAKE_KEY = "unit-test-fake-key-d02"


def _settings(**overrides) -> Settings:
    return Settings(deepseek_api_key=FAKE_KEY, **overrides)


def _vendor_bytes(frames: list) -> bytes:
    """把 dict（自动 JSON）/ str（原样 data）/ bytes 帧拼成供应商 SSE 字节。"""
    parts: list[bytes] = []
    for frame in frames:
        if isinstance(frame, (bytes, bytearray)):
            parts.append(bytes(frame))
        elif isinstance(frame, str):
            parts.append(f"data: {frame}\n\n".encode("utf-8"))
        else:
            parts.append(
                f"data: {json.dumps(frame, ensure_ascii=False)}\n\n".encode("utf-8")
            )
    return b"".join(parts)


async def _collect(body: bytes, *, status: int = 200, split: int | None = None,
                   handler=None):
    """通过 MockTransport 跑完整 adapter.stream，收集全部归一化事件。"""

    if handler is None:
        def handler(request: httpx.Request) -> httpx.Response:
            if split is None:
                content: object = body
            else:
                # 用异步字节生成器模拟网络上的任意小块到达（拆包）。
                async def content():
                    for i in range(0, len(body), split):
                        await asyncio.sleep(0)
                        yield body[i : i + split]

                content = content()
            return httpx.Response(
                status,
                content=content,  # type: ignore[arg-type]
                headers={"content-type": "text/event-stream"},
            )

    adapter = DeepSeekStreamAdapter(_settings(), transport=httpx.MockTransport(handler))
    return [
        event
        async for event in adapter.stream(
            [{"role": "user", "content": "hi"}], max_tokens=16
        )
    ]


def _run(body: bytes, **kwargs) -> list[ModelStreamEvent]:
    return asyncio.run(_collect(body, **kwargs))


def test_normal_delta_stream_parsed_in_order():
    body = _vendor_bytes(
        [
            # 首帧通常带 role 且 content 为空字符串 -> 不产事件
            {"choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}}]},
            {"choices": [{"index": 0, "delta": {"content": "你"}}]},
            {"choices": [{"index": 0, "delta": {"content": "好"}}]},
            # 结束帧：空 delta + finish_reason
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
            # usage-only 末帧：choices 为空列表
            {
                "choices": [],
                "usage": {"prompt_tokens": 11, "completion_tokens": 3, "total_tokens": 14},
            },
            "[DONE]",
        ]
    )

    events = _run(body)
    assert [e.type for e in events] == [
        "text_delta",
        "text_delta",
        "finish",
        "usage",
    ]
    assert "".join(e.text for e in events if e.type == "text_delta") == "你好"

    finish = next(e for e in events if e.type == "finish")
    assert finish.finish_reason == "stop"  # 原样带出

    usage = next(e for e in events if e.type == "usage")
    assert usage.usage is not None
    assert usage.usage["completion_tokens"] == 3


def test_chunk_without_choices_is_usage_only():
    body = _vendor_bytes(
        [{"usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3}}]
    )
    events = _run(body)
    assert len(events) == 1
    assert events[0].type == "usage"
    assert events[0].usage == {
        "prompt_tokens": 1,
        "completion_tokens": 2,
        "total_tokens": 3,
    }


def test_none_and_empty_content_produce_no_text_delta():
    body = _vendor_bytes(
        [
            {"choices": [{"delta": {"role": "assistant"}}]},  # 无 content 键
            {"choices": [{"delta": {"content": None}}]},       # 显式 None
            {"choices": [{"delta": {"content": ""}}]},          # 空字符串
        ]
    )
    # 三类空 delta 都被静默跳过；没有 finish / usage，因此零事件。
    assert _run(body) == []


def test_finish_reason_length_preserved_verbatim():
    body = _vendor_bytes(
        [
            {"choices": [{"delta": {"content": "西湖是"}}]},
            {"choices": [{"delta": {}, "finish_reason": "length"}]},
        ]
    )
    events = _run(body)
    assert "".join(e.text for e in events if e.type == "text_delta") == "西湖是"

    finishes = [e for e in events if e.type == "finish"]
    assert len(finishes) == 1
    assert finishes[0].finish_reason == "length"  # 截断信号不得改写成 stop
    assert finishes[0].finish_reason != "stop"


def test_usage_chunk_with_empty_choices_list():
    body = _vendor_bytes(
        [{"choices": [], "usage": {"prompt_tokens": 9, "completion_tokens": 16}}]
    )
    events = _run(body)
    assert [e.type for e in events] == ["usage"]
    assert events[0].usage == {"prompt_tokens": 9, "completion_tokens": 16}


def test_invalid_json_line_emits_error_and_stream_continues():
    body = _vendor_bytes(
        [
            {"choices": [{"delta": {"content": "前"}}]},
            "{not-valid-json",  # 坏 data 帧：不得炸掉整条流
            {"choices": [{"delta": {"content": "后"}}]},
            {"choices": [{"delta": {}, "finish_reason": "stop"}]},
        ]
    )
    events = _run(body)

    errors = [e for e in events if e.type == "error"]
    assert len(errors) == 1
    assert "合法 JSON" in (errors[0].error or "")

    # 坏帧之后的好帧照常到达：不崩、不断流。
    assert "".join(e.text for e in events if e.type == "text_delta") == "前后"
    assert any(e.type == "finish" and e.finish_reason == "stop" for e in events)


def test_http_error_raises_llm_http_error_like_sync_client():
    """流式错误形态与同步 client 统一：非 2xx 抛 LLMHTTPError（含 Retry-After）。"""
    body = json.dumps({"error": {"message": "Authentication Fails"}}, ensure_ascii=False)

    with pytest.raises(LLMHTTPError) as exc_info:
        _run(body.encode("utf-8"), status=401)

    assert exc_info.value.status_code == 401
    assert "Authentication Fails" in exc_info.value.body
    assert exc_info.value.retry_after is None


def test_http_error_429_carries_retry_after():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            json={"error": {"message": "rate limited"}},
            headers={"Retry-After": "2"},
        )

    with pytest.raises(LLMHTTPError) as exc_info:
        _run(b"unused", status=429, handler=handler)

    assert exc_info.value.retry_after == "2"


def test_byte_split_through_full_adapter_pipeline():
    # 1 字节异步块穿过 aiter_bytes -> SSEDecoder -> normalize 全链路。
    body = _vendor_bytes(
        [
            {"choices": [{"delta": {"content": "拆"}}]},
            {"choices": [{"delta": {"content": "包"}}]},
            {"choices": [{"delta": {}, "finish_reason": "stop"}]},
        ]
    )
    events = _run(body, split=1)
    assert "".join(e.text for e in events if e.type == "text_delta") == "拆包"
    assert [e.type for e in events][-1] == "finish"


def test_request_is_stream_chat_completions_with_bearer_and_extra():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["authorization"] = request.headers.get("authorization")
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            content=_vendor_bytes(
                [{"choices": [{"delta": {}, "finish_reason": "stop"}]}]
            ),
        )

    adapter = DeepSeekStreamAdapter(_settings(), transport=httpx.MockTransport(handler))

    async def go():
        return [
            e
            async for e in adapter.stream(
                [{"role": "user", "content": "x"}],
                max_tokens=32,
                extra_body={"thinking": {"type": "disabled"}},
            )
        ]

    events = asyncio.run(go())

    assert seen["url"].endswith("/chat/completions")
    assert seen["authorization"] == f"Bearer {FAKE_KEY}"
    assert seen["body"]["model"] == "deepseek-flash"
    assert seen["body"]["stream"] is True
    assert seen["body"]["max_tokens"] == 32
    assert seen["body"]["thinking"] == {"type": "disabled"}
    assert [e.type for e in events] == ["finish"]


def test_done_marker_and_empty_data_produce_nothing():
    assert normalize_vendor_frame("[DONE]") == []
    assert normalize_vendor_frame("   ") == []
    assert normalize_vendor_frame("") == []
