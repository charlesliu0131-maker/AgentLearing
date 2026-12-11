"""模型适配层：把 Chat Completions 的 SSE 增量翻译成内部语义事件。

Adapter 只产出 `ModelEvent`，不接触任何 SSE 字符串；把事件装成 SSE 信封是
routes 的职责。HTTP 错误抛 `LLMHTTPError`，由 Harness 决定重试/降级/放弃。
"""

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

from app.llm.client import LLMClient, LLMHTTPError
from app.llm.streaming import SSEDecoder


@dataclass
class ModelEvent:
    type: str            # text_delta | usage | finish | error
    text: str = ""
    usage: dict | None = None
    finish_reason: str | None = None
    error: str | None = None


class StreamingModel(Protocol):
    def stream(self, messages: list[dict], *, max_tokens: int = 512) -> AsyncIterator[ModelEvent]: ...


class DeepSeekStreamAdapter(StreamingModel):
    def __init__(self, client: LLMClient) -> None:
        self._client = client

    async def stream(
        self, messages: list[dict], *, max_tokens: int = 512
    ) -> AsyncIterator[ModelEvent]:
        payload: dict[str, Any] = {
            "model": self._client.settings.default_model,
            "messages": messages,
            "temperature": 0.0,
            "max_tokens": max_tokens,
            "stream": True,
            "stream_options": {"include_usage": True},
        }

        decoder = SSEDecoder()
        usage: dict[str, Any] = {}
        finish_reason: str | None = None

        # retries=0：重试权归 Harness，传输层静默重放会让同一段增量出现两次。
        transport = httpx.AsyncHTTPTransport(retries=0)
        async with httpx.AsyncClient(
            timeout=self._client.timeout_s,
            headers=self._client.headers,
            transport=transport,
        ) as client:
            async with client.stream("POST", self._client.url, json=payload) as response:
                if not response.is_success:
                    body = (await response.aread()).decode("utf-8", "replace")
                    raise LLMHTTPError(
                        response.status_code,
                        body[:500],
                        response.headers.get("retry-after"),
                    )

                async for chunk in response.aiter_bytes():
                    for event in decoder.feed(chunk):
                        try:
                            frame = json.loads(event.data)
                        except json.JSONDecodeError:
                            continue

                        frame_usage = frame.get("usage")
                        if isinstance(frame_usage, dict):
                            usage.update(frame_usage)

                        choices = frame.get("choices") or []
                        if not choices:
                            continue

                        choice = choices[0]
                        content = (choice.get("delta") or {}).get("content")
                        if content:
                            yield ModelEvent(type="text_delta", text=content)

                        reason = choice.get("finish_reason")
                        if reason:
                            finish_reason = reason

                    if decoder.done:
                        break

        if usage:
            yield ModelEvent(type="usage", usage=usage)
        yield ModelEvent(type="finish", finish_reason=finish_reason)


def create_streaming_model(client: LLMClient) -> StreamingModel:
    """装配入口：调用侧只依赖 `StreamingModel`，换实现不改调用代码。"""
    return DeepSeekStreamAdapter(client)
