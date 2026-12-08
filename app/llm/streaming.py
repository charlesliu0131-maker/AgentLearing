"""SSE 翻译层：把字节流切成事件，再把 Chat Completions 的增量拼成文本。"""

import codecs
import json
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Any

import httpx

from app.llm.client import LLMClient, LLMHTTPError


@dataclass
class SSEEvent:
    event: str | None
    data: str
    id: str | None
    retry: int | None


def iter_sse_events(chunks: Iterable[bytes]) -> Iterator[SSEEvent]:
    """按空行切帧，返回解析后的 SSE 事件；`[DONE]` 终止迭代。

    使用增量解码器，UTF-8 多字节字符被切在 chunk 边界时也能正确还原。
    """
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    buffer = ""

    for chunk in chunks:
        # 整段做 CRLF 归一化：chunk 恰好切在 "\r" 与 "\n" 之间时也能拼回。
        buffer = (buffer + decoder.decode(chunk)).replace("\r\n", "\n")

        while True:
            idx = buffer.find("\n\n")
            if idx < 0:
                break
            frame, buffer = buffer[:idx], buffer[idx + 2:]
            event = _parse_frame(frame)
            if event is None:
                continue
            if event.data.strip() == "[DONE]":
                return
            yield event

    # 收尾：最后一段没以空行结束时也要处理。
    tail = (buffer + decoder.decode(b"", final=True)).replace("\r\n", "\n").strip()
    if tail:
        event = _parse_frame(tail)
        if event is not None and event.data.strip() != "[DONE]":
            yield event


def _parse_frame(frame: str) -> SSEEvent | None:
    """解析单帧；空帧或纯注释（心跳）返回 None。"""
    event: str | None = None
    event_id: str | None = None
    retry: int | None = None
    data_lines: list[str] = []

    for line in frame.split("\n"):
        if not line or line.startswith(":"):
            continue

        field, sep, value = line.partition(":")
        if sep and value.startswith(" "):
            value = value[1:]

        if field == "data":
            data_lines.append(value)
        elif field == "event":
            event = value
        elif field == "id":
            event_id = value
        elif field == "retry":
            try:
                retry = int(value)
            except ValueError:
                retry = None

    if not data_lines:
        return None

    return SSEEvent(event=event, data="\n".join(data_lines), id=event_id, retry=retry)


class ChatStream(Iterator[str]):
    """流式内容迭代器；完整消费后可读 `usage`（末帧的 token 统计）。"""

    def __init__(self, source: Iterator[str], usage: dict[str, Any]) -> None:
        self._source = source
        self.usage = usage

    def __iter__(self) -> "ChatStream":
        return self

    def __next__(self) -> str:
        return next(self._source)


def stream_chat(client: LLMClient, messages: list[dict], **kw) -> ChatStream:
    """流式请求 Chat Completions，逐段产出 delta.content。

    返回的 `ChatStream` 带 `usage` 属性（dict），完整消费后可读到末帧的 token 统计。
    """
    payload: dict[str, Any] = {
        "model": kw.pop("model", None) or client._settings.default_model,
        "messages": messages,
        "temperature": kw.pop("temperature", 0.0),
        "max_tokens": kw.pop("max_tokens", 512),
    }
    payload.update(kw)
    payload["stream"] = True
    payload["stream_options"] = {"include_usage": True}

    usage: dict[str, Any] = {}

    def _iter() -> Iterator[str]:
        with httpx.stream(
            "POST",
            client._url,
            json=payload,
            headers=client._headers,
            timeout=client._timeout_s,
        ) as response:
            if not response.is_success:
                body = response.read().decode("utf-8", "replace")
                raise LLMHTTPError(
                    response.status_code,
                    body[:500],
                    response.headers.get("retry-after"),
                )

            for event in iter_sse_events(response.iter_bytes()):
                try:
                    frame = json.loads(event.data)
                except json.JSONDecodeError:
                    continue

                frame_usage = frame.get("usage")
                if isinstance(frame_usage, dict):
                    usage.update(frame_usage)

                choices = frame.get("choices") or []
                if choices:
                    content = (choices[0].get("delta") or {}).get("content")
                    if content:
                        yield content

    return ChatStream(_iter(), usage)
