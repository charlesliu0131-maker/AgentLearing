"""供应商流式适配层（D02 任务 4，对应讲义 P17/P18、CP-12）。

数据流边界::

    httpx 原始 SSE 字节流
        -> SSEDecoder 成帧（app.llm.streaming，纯协议层）
        -> normalize_vendor_frame 解析并归一化供应商 JSON chunk（本模块）
        -> ModelStreamEvent（平台中立的 4 类事件：text_delta/usage/finish/error）

供应商原始字段（``id`` / ``object`` / ``created`` / ``system_fingerprint`` 等）
**不**穿过本边界，上层只看得到 ``type/text/usage/finish_reason/error``。

错误形态与非流式 ``LLMClient.chat()`` **统一**（2026-12-20 定版）：

- 非 2xx → 抛 :class:`~app.llm.client.LLMHTTPError`（含 ``status_code`` /
  ``body[:500]`` / ``Retry-After``），与同步 client 同一种异常；
- 传输层异常（``httpx.TimeoutException`` / ``ConnectError`` 等）**原样传播**，
  交给 :func:`app.llm.errors.classify` 分类；
- 只有「HTTP 200 但某一帧 data 不是合法 JSON」这种**流内坏帧**仍以 ``error``
  事件带外报告（坏帧不该中断整条流，后续好帧继续）。

纪律：

- 用 ``httpx.AsyncClient.stream`` 手动解析 SSE，**不引 openai SDK**；
- 本层**不重试、不重连、不 sleep**（httpx 本身也没有隐式重试，天然满足
  P16 的 ``max_retries=0``；重试 / 退避是 D04/D06 的职责）；
- 换模型 / 换供应商时新增一个 Adapter 类实现 :class:`StreamingModel` 即可，
  下游消费代码不动（CP-12 可替换性）。
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Protocol

import httpx

from app.config import Settings
from app.llm.client import LLMHTTPError
from app.llm.streaming import SSEDecoder


@dataclass(frozen=True)
class ModelStreamEvent:
    """供应商 chunk 归一化后的平台中立流式事件。

    :param type: 事件类别，取值 ``text_delta`` / ``usage`` / ``finish`` / ``error``
    :param text: ``text_delta`` 的增量文本（其它类型为 ``""``）
    :param usage: ``usage`` 事件的 token 账单 dict（其它类型为 None）
    :param finish_reason: ``finish`` 事件原样带出的结束原因（如 ``stop``/``length``）
    :param error: ``error`` 事件的人类可读错误描述（其它类型为 None）
    """

    type: str
    text: str = ""
    usage: dict | None = None
    finish_reason: str | None = None
    error: str | None = None


class StreamingModel(Protocol):
    """下游依赖的流式模型端口（面向协议编程，不绑定 DeepSeek 具体类）。

    实现方负责把各家供应商的流归一成 :class:`ModelStreamEvent` 异步迭代器。
    """

    def stream(
        self,
        messages: list[dict],
        *,
        max_tokens: int = 512,
    ) -> AsyncIterator[ModelStreamEvent]:
        """发起一次流式聊天调用，逐块 yield 归一化事件。"""
        ...


def normalize_vendor_frame(data: str) -> list[ModelStreamEvent]:
    """把一帧 SSE 的 ``data`` 字符串归一化为 0~N 个 :class:`ModelStreamEvent`。

    设计成**纯函数**便于表驱动测试，覆盖 P17 的 4 类边界：

    1. chunk 没有 ``choices``（usage-only 末帧，``choices`` 为 ``[]`` 或键缺失）
       -> 产出一个 ``usage`` 事件；
    2. ``delta.content`` 为 None / ``""``（首帧 role、finish 前的空 delta）
       -> **不**产 ``text_delta``；
    3. ``choice.finish_reason`` 非空 -> 原样产出 ``finish`` 事件，
       ``stop`` / ``length`` 都不改写；
    4. ``data`` 不是合法 JSON -> 产出一个 ``error`` 事件，**不抛异常**，
       调用方继续消费后续帧（不崩、不断流）。

    非 2xx 与传输层错误**不**在此归一：直接抛 ``LLMHTTPError`` / 传播 httpx
    异常，与 ``LLMClient.chat()`` 的错误形态统一（见模块 docstring）。

    另外 ``data == "[DONE]"`` 是供应商终止标记：finish 事件已由结束帧给出，
    因此 ``[DONE]`` 本身不产事件。
    """
    stripped = (data or "").strip()
    if not stripped:
        return []
    if stripped == "[DONE]":
        return []

    try:
        chunk = json.loads(stripped)
    except (ValueError, TypeError) as exc:
        # 边界 4：坏 JSON 只转 error 事件；循环在调用方继续，后续好帧不丢。
        return [
            ModelStreamEvent(
                type="error",
                error=(
                    "供应商 data 不是合法 JSON："
                    f"{type(exc).__name__}: {exc}; raw={stripped[:120]}"
                ),
            )
        ]

    if not isinstance(chunk, dict):
        return [
            ModelStreamEvent(type="error", error="供应商 chunk 顶层不是 JSON 对象")
        ]

    events: list[ModelStreamEvent] = []

    choices = chunk.get("choices")
    choice: dict | None = None
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        choice = choices[0]

    if choice is not None:
        delta = choice.get("delta")
        if isinstance(delta, dict):
            content = delta.get("content")
            # 边界 2：只接受**非空字符串** content；None / "" / 缺失都静默跳过。
            if isinstance(content, str) and content != "":
                events.append(ModelStreamEvent(type="text_delta", text=content))

        finish_reason = choice.get("finish_reason")
        # 边界 3：finish_reason 原样带出（包含 "length" 这种截断信号）。
        if finish_reason is not None and finish_reason != "":
            events.append(
                ModelStreamEvent(type="finish", finish_reason=str(finish_reason))
            )

    # 边界 1：usage 可能独立成帧（choices=[] / 缺失，需 include_usage），
    # 也可能与 finish 出现在同一帧；只要是非空 dict 就产出 usage 事件。
    usage = chunk.get("usage")
    if isinstance(usage, dict) and usage:
        events.append(ModelStreamEvent(type="usage", usage=usage))

    return events


class DeepSeekStreamAdapter:
    """DeepSeek（OpenAI 兼容）Chat Completions 的流式适配器。

    用法::

        adapter = DeepSeekStreamAdapter(settings)
        async for event in adapter.stream(messages, max_tokens=64):
            if event.type == "text_delta":
                print(event.text, end="")

    :param settings: 当天的 :class:`~app.config.Settings`（base_url / key / timeout）
    :param transport: 仅限关键字，测试注入 ``httpx.MockTransport``；生产传 None
    """

    def __init__(
        self,
        settings: Settings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._settings = settings
        self._transport = transport
        self._url = f"{settings.deepseek_base_url.rstrip('/')}/chat/completions"
        self._headers = {
            "Authorization": f"Bearer {settings.deepseek_api_key}",
            "Content-Type": "application/json",
        }

    async def stream(
        self,
        messages: list[dict],
        *,
        max_tokens: int = 512,
        extra_body: dict | None = None,
    ) -> AsyncIterator[ModelStreamEvent]:
        """发起流式 POST 并把 SSE 逐帧归一化为 :class:`ModelStreamEvent`。

        ``extra_body`` 用于厂商扩展透传（与 D01 同步 client 保持一致），例如
        ``{"thinking": {"type": "disabled"}}`` 关闭 deepseek-flash 默认推理、
        ``{"stream_options": {"include_usage": True}}`` 请求 usage 末帧。
        """
        payload = {
            "model": self._settings.default_model,
            "messages": messages,
            "max_tokens": max_tokens,
            "stream": True,
        }
        if extra_body:
            payload.update(extra_body)

        decoder = SSEDecoder()
        # 每次调用一个短生命周期 AsyncClient；注入 transport 时请求被 Mock 截获。
        async with httpx.AsyncClient(
            timeout=self._settings.timeout_s,
            transport=self._transport,
        ) as client:
            async with client.stream(
                "POST",
                self._url,
                headers=self._headers,
                json=payload,
            ) as response:
                # 流式响应同样先处理非 2xx：读完整错误体后抛 LLMHTTPError，
                # 与 LLMClient.chat() 的错误形态统一（classify 可直接消费）。
                if not (200 <= response.status_code < 300):
                    body = (await response.aread()).decode("utf-8", "replace")
                    raise LLMHTTPError(
                        response.status_code,
                        body[:500],
                        retry_after=response.headers.get("Retry-After"),
                    )

                # aiter_bytes 给出的是任意网络块（拆包/粘包），必须经
                # SSEDecoder 成帧后再做 JSON 归一化。
                async for raw_chunk in response.aiter_bytes():
                    for frame in decoder.feed(raw_chunk):
                        for event in normalize_vendor_frame(frame.data):
                            yield event
        # 传输层异常（连接失败 / 读超时 / 流中途断开）不做任何捕获：
        # httpx.HTTPError 原样传播给消费方，与同步 client 的错误形态一致。
        # GeneratorExit（消费方提前关闭）属于 BaseException，async with 正常释放。
