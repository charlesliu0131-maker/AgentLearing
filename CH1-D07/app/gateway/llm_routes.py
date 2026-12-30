"""LLM Gateway 的三个 HTTP 入口（D06 任务 5）。

与 D04 的 Run 路由（``app/gateway/routes.py``）**分文件**：LLM 统一入口是独立
边界，不把 ``/v1/llm/*`` 混进 Run 路由，Run 侧代码保持不动。

三个入口：

- ``POST /v1/llm/chat``   非流式，返回 :class:`ChatResponse`（含 trace 账）；
- ``POST /v1/llm/stream`` SSE 逐块转发 ``content.delta`` / ``usage`` /
  ``response.completed`` / ``response.failed``；
- ``GET  /v1/llm/trace``  内存 trace 表查询，可按 ``model`` / ``trace_id`` 过滤。

错误协议：``GatewayError`` 在此边界统一转成 ``{"error": {code, stage,
retryable, hint, details?}}`` + 对应 HTTP 状态码；Pydantic 入口校验失败
（stream+schema 冲突、Message 多字段等）由 FastAPI 自动返回 422。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, AsyncIterator

from fastapi import APIRouter
from fastapi.responses import JSONResponse, StreamingResponse

from app.gateway.llm_schemas import ChatRequest, ChatResponse, GatewayError
from app.llm.gateway import LLMGateway

router = APIRouter(prefix="/v1/llm", tags=["llm-gateway"])

#: 模块级网关单例：三个入口与 GET /trace 共享同一张内存 trace 表。
gateway = LLMGateway()


def _error_response(exc: GatewayError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content={"error": exc.error_body()})


def _sse_frame(event: str, data: dict[str, Any]) -> bytes:
    """编码单个 SSE 命名事件帧（data 单行 JSON，UTF-8，事件以空行收尾）。"""
    payload = json.dumps(data, ensure_ascii=False)
    return f"event: {event}\ndata: {payload}\n\n".encode("utf-8")


@router.post("/chat", response_model=ChatResponse)
async def llm_chat(req: ChatRequest) -> ChatResponse | JSONResponse:
    """非流式统一调用；同步 httpx 调用丢到线程池，避免阻塞事件循环。"""
    try:
        return await asyncio.to_thread(gateway.complete, req)
    except GatewayError as exc:
        return _error_response(exc)


@router.post("/stream")
async def llm_stream(req: ChatRequest) -> StreamingResponse:
    """SSE 流式入口：逐块转发，绝不缓冲成「假流式」。"""

    async def event_source() -> AsyncIterator[bytes]:
        async for event in gateway.stream(req):
            etype = event.get("type")
            if etype == "content.delta":
                yield _sse_frame(
                    "content.delta",
                    {
                        "delta": event.get("delta", ""),
                        "model": event.get("model"),
                        "trace_id": event.get("trace_id"),
                    },
                )
            elif etype == "usage":
                yield _sse_frame(
                    "usage",
                    {
                        "usage": event.get("usage"),
                        "model": event.get("model"),
                        "trace_id": event.get("trace_id"),
                    },
                )
            elif etype == "done":
                yield _sse_frame(
                    "response.completed",
                    {
                        "trace_id": event.get("trace_id"),
                        "requested_model": event.get("requested_model"),
                        "model": event.get("model"),
                        "fallback_from": event.get("fallback_from"),
                        "content": event.get("content", ""),
                        "finish_reason": event.get("finish_reason"),
                        "usage": event.get("usage"),
                        "attempts": event.get("attempts"),
                        "retries": event.get("retries"),
                        "cost_usd": event.get("cost_usd"),
                        "latency_ms": event.get("latency_ms"),
                    },
                )
            elif etype == "error":
                yield _sse_frame(
                    "response.failed",
                    {
                        "trace_id": event.get("trace_id"),
                        "error": event.get("error"),
                    },
                )

    return StreamingResponse(
        event_source(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            # 告诉中间代理（nginx 等）不要缓冲 SSE。
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/trace")
async def llm_trace(
    model: str | None = None,
    trace_id: str | None = None,
    status: str | None = None,
) -> dict[str, Any]:
    """查询内存 trace 表（成功 / 失败都在）；可按平台模型、trace_id、状态过滤。"""
    records = gateway.store.query(model=model, trace_id=trace_id, status=status)
    return {"count": len(records), "traces": [r.to_dict() for r in records]}
