"""HTTP 网关：Run 的创建、订阅、取消与查询。

Run 的生命周期独立于 HTTP 连接：`POST /v1/runs` 只建事实并在后台消费 adapter，
SSE 订阅断开不影响 Run 继续执行；外部终止信号只有 `POST /cancel`。

分工：adapter 产出语义事件，本模块负责装 SSE 信封、维护订阅通知与终态。
store 只存事实（事件 + status + cancel_requested），不做业务判断。
"""

import asyncio
import json
from collections.abc import AsyncIterator, Coroutine

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.config import Settings
from app.llm.adapter import StreamingModel, create_streaming_model
from app.llm.client import LLMClient
from app.runs.store import RunStatus, RunStore

router = APIRouter(prefix="/v1")

_store = RunStore()
_model: StreamingModel | None = None
_tasks: set[asyncio.Task] = set()

_TERMINAL = {RunStatus.COMPLETED, RunStatus.CANCELLED, RunStatus.FAILED}


class RunCreate(BaseModel):
    prompt: str = Field(min_length=1)


class _Notifier:
    """把 store 的新事件变化通知给订阅者；store 本身不感知协程。

    `notify` 先 set 当前的 Event，再换一个新的：订阅者若已拿到旧 Event，
    `wait()` 会立刻返回并重新读取事件，不会丢通知。
    """

    def __init__(self) -> None:
        self._waiting: dict[str, asyncio.Event] = {}

    def waiter(self, run_id: str) -> asyncio.Event:
        return self._waiting.setdefault(run_id, asyncio.Event())

    def notify(self, run_id: str) -> None:
        self.waiter(run_id).set()
        self._waiting[run_id] = asyncio.Event()


_notifier = _Notifier()


def _get_model() -> StreamingModel:
    """懒装配：只有真正跑 Run 时才读配置，import 本模块不需要 .env。"""
    global _model
    if _model is None:
        _model = create_streaming_model(LLMClient(Settings()))
    return _model


def _emit(run_id: str, event: dict) -> bool:
    """append 前检查取消信号；已请求取消则写 `run.cancelled` 终态并返回 False。"""
    run = _store.get(run_id)
    if run is None:
        return False
    if run.cancel_requested:
        _terminal(run_id, RunStatus.CANCELLED, {"type": "run.cancelled"})
        return False
    _store.append(run_id, event)
    _notifier.notify(run_id)
    return True


def _terminal(run_id: str, status: RunStatus, event: dict) -> None:
    """写终态事件 + 状态；取消请求优先于“正常完成”。"""
    run = _store.get(run_id)
    if run is None:
        return
    if run.cancel_requested:
        status, event = RunStatus.CANCELLED, {"type": "run.cancelled"}
    _store.append(run_id, event)
    run.status = status
    _notifier.notify(run_id)


async def _drive(run_id: str, prompt: str) -> None:
    """后台消费 adapter，把 ModelEvent 翻译成 Run 事件并落终态。

    取消是**协作式**的：`_emit` 只在下一帧到达（或流结束）时检查
    `cancel_requested`。所以 POST /cancel → 真正停机的延迟上界 =
    上游下一帧的到达间隔；模型卡住不出帧时没有确定上界（讲义 P29
    的固有取舍）。需要硬上界就得改用强制 Task.cancel 并接受中断点
    不确定、副作用未保存的代价。
    """
    messages = [{"role": "user", "content": prompt}]
    try:
        async for event in _get_model().stream(messages):
            if event.type == "text_delta":
                if not _emit(run_id, {"type": "text.delta", "text": event.text}):
                    return
            elif event.type == "usage":
                if not _emit(run_id, {"type": "usage", "usage": event.usage}):
                    return
            elif event.type == "error":
                _terminal(
                    run_id,
                    RunStatus.FAILED,
                    {"type": "run.failed", "error": event.error},
                )
                return
            elif event.type == "finish":
                _terminal(
                    run_id,
                    RunStatus.COMPLETED,
                    {"type": "run.completed", "finish_reason": event.finish_reason},
                )
                return
        _terminal(
            run_id,
            RunStatus.COMPLETED,
            {"type": "run.completed", "finish_reason": None},
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # 上游/配置错误：Run 失败而不是让任务静默消失
        _terminal(
            run_id,
            RunStatus.FAILED,
            {"type": "run.failed", "error": f"{type(exc).__name__}: {exc}"},
        )


def _spawn(coro: Coroutine[object, object, None]) -> None:
    task = asyncio.create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


def _sse(event: dict) -> str:
    return (
        f"id: {event['seq']}\n"
        f"event: {event['type']}\n"
        f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
    )


async def _event_stream(run_id: str, after_seq: int) -> AsyncIterator[str]:
    """先补发 after_seq 之后的历史，再跟实时；终态且追平后关闭。"""
    cursor = after_seq
    while True:
        waiter = _notifier.waiter(run_id)  # 先注册再读，避免读与等之间丢通知
        for event in _store.events_after(run_id, cursor):
            cursor = event["seq"]
            yield _sse(event)

        run = _store.get(run_id)
        if run is None:
            return
        last_seq = run.events[-1]["seq"] if run.events else 0
        if run.status in _TERMINAL and cursor >= last_seq:
            return
        await waiter.wait()


@router.post("/runs", status_code=202)
async def create_run(body: RunCreate) -> dict:
    run = _store.create()
    _spawn(_drive(run.id, body.prompt))
    return {"run_id": run.id, "status": run.status.value}


@router.get("/runs/{run_id}/events")
async def stream_run_events(run_id: str, after_seq: int = Query(0, ge=0)) -> StreamingResponse:
    if _store.get(run_id) is None:
        raise HTTPException(status_code=404, detail=f"unknown run: {run_id}")
    return StreamingResponse(
        _event_stream(run_id, after_seq),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/runs/{run_id}/cancel", status_code=202)
async def cancel_run(run_id: str) -> dict:
    run = _store.get(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail=f"unknown run: {run_id}")
    _store.request_cancel(run_id)
    return {"run_id": run.id, "status": run.status.value}


@router.get("/runs/{run_id}")
async def get_run(run_id: str) -> dict:
    run = _store.get(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail=f"unknown run: {run_id}")
    return {"run_id": run.id, "status": run.status.value}
