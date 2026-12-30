"""D04 看门狗测试：协作取消立即返回；宽限后强制 task.cancel 并登记 force_cancel。"""
from __future__ import annotations

import asyncio

import pytest

from app.agent.loop import AgentLoop
from app.agent.watchdog import watch_cancel
from app.llm.adapter import ModelStreamEvent
from app.runs.store import RunStatus, RunStore


class ForeverModel:
    """收到取消也不主动退出的模型：流永远卡在 gate 上，模拟不协作的上游。"""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.gate = asyncio.Event()

    async def stream(self, messages, *, max_tokens: int = 512):
        self.started.set()
        await self.gate.wait()  # 测试期间不 set：只能靠 task.cancel 打断
        yield ModelStreamEvent(type="finish", finish_reason="stop")


class QuickCancelModel:
    """入口即检查取消位的模拟（Loop 检查点 0/1 会在进入流之前收尾）。"""

    async def stream(self, messages, *, max_tokens: int = 512):
        await asyncio.sleep(0)
        yield ModelStreamEvent(type="text_delta", text="不应到达")  # pragma: no cover


def _messages() -> list[dict[str, str]]:
    return [{"role": "user", "content": "看门狗测试"}]


def test_watchdog_forces_non_cooperative_task_after_grace() -> None:
    async def body() -> None:
        store = RunStore()
        run = store.create()
        model = ForeverModel()
        loop = AgentLoop(model, store)
        task = asyncio.create_task(loop.run(run.run_id, _messages()))

        await asyncio.wait_for(model.started.wait(), timeout=2)
        assert store.request_cancel(run.run_id) is True

        outcome = await watch_cancel(store, run.run_id, task, grace=0.05)

        # 看门狗返回 forced；Loop 清理落库后裸 raise，task 本身为 cancelled 态
        assert outcome == "forced"
        assert task.done()
        assert task.cancelled() is True
        record = store.get(run.run_id)
        assert record.status == RunStatus.CANCELLED
        assert record.force_cancel is not None
        assert record.force_cancel["reason"] == "watchdog_timeout"
        assert record.force_cancel["wait_seconds"] >= 0.05

        cancelled_events = [e for e in record.events if e.type == "run.cancelled"]
        assert len(cancelled_events) == 1
        assert cancelled_events[0].data["reason"] == "watchdog_timeout"
        assert cancelled_events[0].data["wait_seconds"] >= 0.05
        assert record.checkpoint is not None
        assert record.checkpoint.loop_step == "cancelled"

    asyncio.run(body())


def test_watchdog_cooperative_task_returns_immediately() -> None:
    async def body() -> None:
        store = RunStore()
        run = store.create()
        model = QuickCancelModel()
        loop = AgentLoop(model, store)
        task = asyncio.create_task(loop.run(run.run_id, _messages()))

        # 先置取消位再启动：Loop 在检查点 0 即收尾，task 很快正常结束
        assert store.request_cancel(run.run_id) is True
        outcome = await watch_cancel(store, run.run_id, task, grace=5.0)

        assert outcome == "cooperative"
        record = store.get(run.run_id)
        assert record.status == RunStatus.CANCELLED
        assert record.force_cancel is None  # 协作路径不得登记强制取消

    asyncio.run(body())


def test_watchdog_returns_when_itself_cancelled() -> None:
    async def body() -> None:
        store = RunStore()
        run = store.create()
        model = ForeverModel()
        loop = AgentLoop(model, store)
        task = asyncio.create_task(loop.run(run.run_id, _messages()))
        await asyncio.wait_for(model.started.wait(), timeout=2)

        watcher = asyncio.create_task(watch_cancel(store, run.run_id, task, grace=30))
        await asyncio.sleep(0.02)
        watcher.cancel()  # 看门狗自身被关停（如服务关闭）

        assert await watcher == "watchdog_cancelled"
        # 不能误伤业务任务
        assert not task.done()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(body())
