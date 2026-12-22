"""HTTP 网关三接口分离（D03 任务 4，对应讲义 P21）。

四个端点各司其职，**创建任务 / 订阅事实 / 请求取消 / 查询状态**互不混合：

- ``POST /v1/runs``               创建 Run 并 ``create_task`` 后台执行，立即 202
- ``GET  /v1/runs/{id}/events``    SSE 订阅：先补发历史，再实时推，15s 心跳
- ``POST /v1/runs/{id}/cancel``    只设置取消信号位，立即 202 ``cancelling``
- ``GET  /v1/runs/{id}``           查询状态 JSON（未知 id → 404）

关键纪律（P21/P22）：

- **订阅不重新发起模型请求**：SSE 端点只读 RunStore 并编码已有 / 新增事件，
  模型调用只在 POST 创建时由后台 AgentLoop 发起一次；
- **订阅断开不取消任务**：客户端断开只结束 SSE 生成器，后台 task 继续跑，
  取消必须显式调用 cancel 接口；
- 模型通过模块级 :func:`_model_factory` 获取，测试用 monkeypatch 替换为
  Fake 模型，**测试全程不发真实网络请求**。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.agent.loop import AgentLoop
from app.config import Settings
from app.llm.adapter import DeepSeekStreamAdapter, StreamingModel
from app.llm.sse import encode_heartbeat, encode_sse
from app.runs.store import TERMINAL_STATUSES, RunStatus, RunStore

#: SSE 心跳间隔（秒）。模块级常量，测试用 monkeypatch 改小，避免真等 15 秒。
HEARTBEAT_INTERVAL: float = 15.0

#: 进程内单例 Store；测试通过 ASGITransport 打同一个 app，run_id 用 uuid 隔离。
store = RunStore()

#: 强引用后台任务，避免 create_task 的任务被 GC 中途回收；完成后自动移出。
_background_tasks: set[asyncio.Task[None]] = set()

router = APIRouter()


def _model_factory() -> StreamingModel:
    """真实模型工厂：每次创建 Run 时构造一个 DeepSeek 流式适配器。

    测试用 ``monkeypatch.setattr("app.gateway.routes._model_factory", ...)``
    换成返回 Fake 模型的 lambda。
    """
    return DeepSeekStreamAdapter(Settings())


class CreateRunRequest(BaseModel):
    """``POST /v1/runs`` 请求体：消息列表 + 可选 max_tokens（默认 512）。"""

    messages: list[dict] = Field(min_length=1)
    max_tokens: int = Field(default=512, ge=1)


@router.post("/v1/runs", status_code=202)
async def create_run(body: CreateRunRequest) -> dict[str, str]:
    """创建 Run、启动后台 AgentLoop，立即返回 ``202 {"run_id": ...}``。

    注意：响应返回时任务可能还没开始（也可能已经跑完），这正是异步任务的
    正常形态；客户端通过 events 订阅或状态查询获取进展。
    """
    run = store.create()
    loop = AgentLoop(_model_factory(), store)
    task = asyncio.create_task(
        loop.run(run.run_id, body.messages, max_tokens=body.max_tokens)
    )
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return {"run_id": run.run_id}


async def event_stream(run_id: str, after_seq: int) -> AsyncIterator[bytes]:
    """SSE 帧异步生成器（端点与单元测试共用）。

    流程：① 先同步补发 ``seq > after_seq`` 的历史事件（断线重连）；
    ② 进入「等通知 → 拉增量 → 编码推送」循环；③ 等待超过
    :data:`HEARTBEAT_INTERVAL` 没有新事件则推一个心跳注释帧；
    ④ 见到终态且补发完残余事件后正常关闭流。

    提为模块级函数（而非端点内闭包）有两个原因：

    - 心跳 / 补发逻辑可以被测试直接 ``__anext__`` 驱动——httpx 的
      ``ASGITransport`` 会缓冲完整响应体、等 ASGI 应用结束才返回 Response，
      无法在进程内观测「未终态长连接」上的增量帧与心跳；
    - 真实 TCP 下的逐帧行为由 ``exp/04_cli_consume.py`` 与手动 uvicorn 验收。
    """
    # 阶段 1：补发历史（含客户端断线期间错过的事件）。
    last_seq = after_seq
    for event in store.events_after(run_id, last_seq):
        last_seq = event.seq
        yield encode_sse(event)

    # 阶段 2：实时循环。闹钟被 set 后不依赖唤醒次数，直接按 seq 拉全量增量。
    while True:
        run = store.get(run_id)
        if run.status in TERMINAL_STATUSES:
            # 终态后再 drain 一次：终态事件可能与 finish 状态存在先后窗口。
            for event in store.events_after(run_id, last_seq):
                last_seq = event.seq
                yield encode_sse(event)
            return

        try:
            await asyncio.wait_for(
                store.wait_notify(run_id),
                timeout=HEARTBEAT_INTERVAL,
            )
        except asyncio.TimeoutError:
            # 超时不是错误：推 SSE 注释心跳（不占 seq、不产生业务事件）。
            yield encode_heartbeat()
            continue

        for event in store.events_after(run_id, last_seq):
            last_seq = event.seq
            yield encode_sse(event)


@router.get("/v1/runs/{run_id}/events")
async def subscribe_events(
    run_id: str,
    after_seq: int = Query(default=0, ge=0),
) -> StreamingResponse:
    """SSE 订阅端点（text/event-stream）；帧逻辑见 :func:`event_stream`。"""
    try:
        store.get(run_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"未知 run_id: {run_id}") from None

    return StreamingResponse(
        event_stream(run_id, after_seq),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            # 禁 Nginx 等反向代理缓冲，保证低延迟逐帧到达（P21）。
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/v1/runs/{run_id}/cancel", status_code=202)
async def cancel_run(run_id: str) -> dict[str, str]:
    """受理取消：只设置信号位，立即返回 ``202 {"status": "cancelling"}``。

    ``cancelling`` ≠ 已停止：Loop 在下一个检查点写 ``run.cancelled`` 后，
    客户端才会在事件流里收到终态事实。
    """
    try:
        store.request_cancel(run_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"未知 run_id: {run_id}") from None
    return {"run_id": run_id, "status": "cancelling"}


@router.get("/v1/runs/{run_id}")
async def get_run(run_id: str) -> dict[str, object]:
    """查询 Run 状态：status / 事件数 / 是否终态 / 时间戳 / 失败码。"""
    try:
        run = store.get(run_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"未知 run_id: {run_id}") from None
    return {
        "run_id": run.run_id,
        "status": run.status.value if isinstance(run.status, RunStatus) else str(run.status),
        "event_count": len(run.events),
        "terminal": run.status in TERMINAL_STATUSES,
        "cancel_requested": run.cancel_requested,
        "created_at": run.created_at.isoformat(),
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
        "error_code": run.error_code,
        "error": run.error,
    }
