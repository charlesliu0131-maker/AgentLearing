"""AgentLoop 单元测试（D03 任务 3 的 P20 三边界）。

Fake 模型实现 :class:`~app.llm.adapter.StreamingModel` 协议：按脚本逐个
yield ``ModelStreamEvent``，或卡在 :class:`asyncio.Event` 上模拟长流。
全部内存驱动，不发网络请求。
"""

from __future__ import annotations

import asyncio

import pytest

from app.agent.loop import CODE_OUTPUT_TRUNCATED, AgentLoop
from app.llm.adapter import ModelStreamEvent
from app.runs.store import RunStatus, RunStore


class ScriptedFakeModel:
    """按固定脚本产出事件的假模型；记录收到的调用参数。"""

    def __init__(self, script: list[ModelStreamEvent], *, delay: float = 0.0) -> None:
        self._script = list(script)
        self._delay = delay
        self.calls: list[dict] = []

    async def stream(self, messages: list[dict], *, max_tokens: int = 512):
        self.calls.append({"messages": messages, "max_tokens": max_tokens})
        for event in self._script:
            if self._delay:
                await asyncio.sleep(self._delay)
            yield event


class GateFakeModel:
    """卡在 gate 上的假模型：测试可精确控制「模型一直不出下一帧」的时刻。"""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.gate = asyncio.Event()
        self.calls: list[dict] = []

    async def stream(self, messages: list[dict], *, max_tokens: int = 512):
        self.calls.append({"messages": messages, "max_tokens": max_tokens})
        self.started.set()
        await self.gate.wait()
        # gate 放行后流直接结束（取消信号由 Loop 在流耗尽后检查）。
        for event in ():  # pragma: no cover - 空迭代仅为保留 async generator 形态
            yield event


async def _run_to_end(model, *, max_tokens: int = 512, pre_cancel: bool = False):
    """建 store/run 并同步跑完一次 loop.run（用于快速终态用例）。"""
    store = RunStore()
    run = store.create()
    if pre_cancel:
        store.request_cancel(run.run_id)
    loop = AgentLoop(model, store)
    messages = [{"role": "user", "content": "测试消息"}]
    await loop.run(run.run_id, messages, max_tokens=max_tokens)
    return store, run.run_id, messages


def test_happy_path_event_sequence_and_usage_in_terminal_data():
    script = [
        ModelStreamEvent(type="text_delta", text="你"),
        ModelStreamEvent(type="text_delta", text="好"),
        ModelStreamEvent(type="finish", finish_reason="stop"),
        ModelStreamEvent(
            type="usage",
            usage={"prompt_tokens": 11, "completion_tokens": 2, "total_tokens": 13},
        ),
    ]

    async def body():
        store, rid, _ = await _run_to_end(ScriptedFakeModel(script))
        run = store.get(rid)

        assert [e.type for e in run.events] == [
            "run.started",
            "text.delta",
            "text.delta",
            "run.completed",
        ]
        # seq 由 store 分配，严格 1..4。
        assert [e.seq for e in run.events] == [1, 2, 3, 4]
        assert run.events[1].data == {"delta": "你"}
        assert run.events[2].data == {"delta": "好"}

        terminal = run.events[-1]
        assert terminal.type == "run.completed"
        assert terminal.data["finish_reason"] == "stop"
        assert terminal.data["delta_count"] == 2
        # 边界 1：usage 不单独成 RunEvent，汇总进终态 data。
        assert terminal.data["usage"]["total_tokens"] == 13
        assert run.status is RunStatus.COMPLETED
        assert run.finished_at is not None

    asyncio.run(body())


def test_finish_length_becomes_run_failed_output_truncated():
    script = [
        ModelStreamEvent(type="text_delta", text="未完待续"),
        ModelStreamEvent(type="finish", finish_reason="length"),
        ModelStreamEvent(
            type="usage",
            usage={"prompt_tokens": 5, "completion_tokens": 512, "total_tokens": 517},
        ),
    ]

    async def body():
        store, rid, _ = await _run_to_end(ScriptedFakeModel(script))
        run = store.get(rid)

        assert [e.type for e in run.events][-1] == "run.failed"
        failed_event = run.events[-1]
        # D04 错误协议：run.failed.data 固定且仅含四键，不再堆 finish_reason/usage。
        assert set(failed_event.data.keys()) == {
            "code",
            "stage",
            "retryable",
            "hint",
        }
        # 边界 2：length 必须是带稳定语义码的失败，不能误判 completed。
        assert failed_event.data["code"] == CODE_OUTPUT_TRUNCATED
        assert failed_event.data["stage"] == "model.stream"
        assert failed_event.data["retryable"] is False
        assert isinstance(failed_event.data["hint"], str) and failed_event.data["hint"]
        # token 账单作为 Run 元数据保留（不进事件 data）。
        assert run.usage is not None
        assert run.usage["completion_tokens"] == 512
        assert run.status is RunStatus.FAILED
        assert run.error_code == CODE_OUTPUT_TRUNCATED
        assert run.error is not None and "length" in run.error

    asyncio.run(body())


def test_model_error_events_are_recorded_but_stream_continues():
    script = [
        ModelStreamEvent(type="error", error="供应商 data 不是合法 JSON：boom"),
        ModelStreamEvent(type="text_delta", text="续上了"),
        ModelStreamEvent(type="finish", finish_reason="stop"),
    ]

    async def body():
        store, rid, _ = await _run_to_end(ScriptedFakeModel(script))
        run = store.get(rid)

        # 单帧错误不终止 Run：后续 delta 与 completed 照常产出。
        assert [e.type for e in run.events] == [
            "run.started",
            "text.delta",
            "run.completed",
        ]
        terminal = run.events[-1].data
        assert terminal["delta_count"] == 1
        assert terminal["model_errors"] == ["供应商 data 不是合法 JSON：boom"]
        assert run.status is RunStatus.COMPLETED

    asyncio.run(body())


def test_cancel_signal_between_events_writes_run_cancelled():
    # 大量慢速 delta，保证测试有充足窗口在中途设置信号位。
    script = [ModelStreamEvent(type="text_delta", text=f"d{i}") for i in range(60)]
    model = ScriptedFakeModel(script, delay=0.02)

    async def body():
        store = RunStore()
        rid = store.create().run_id
        task = asyncio.create_task(
            AgentLoop(model, store).run(rid, [{"role": "user", "content": "x"}])
        )

        # 等到 started + 至少 2 条 delta 落库后再取消。
        deadline = asyncio.get_running_loop().time() + 3.0
        while len(store.get(rid).events) < 3:
            if asyncio.get_running_loop().time() > deadline:
                pytest.fail("等待 delta 落库超时")
            await asyncio.sleep(0.01)

        store.request_cancel(rid)
        await asyncio.wait_for(task, timeout=3.0)

        types = [e.type for e in store.get(rid).events]
        assert types[0] == "run.started"
        assert types[-1] == "run.cancelled"
        assert "run.completed" not in types
        assert "run.failed" not in types
        assert store.get(rid).status is RunStatus.CANCELLED
        assert store.get(rid).finished_at is not None

    asyncio.run(body())


def test_external_cancelled_error_writes_cancelled_and_is_reraised():
    model = GateFakeModel()

    async def body():
        store = RunStore()
        rid = store.create().run_id
        task = asyncio.create_task(
            AgentLoop(model, store).run(rid, [{"role": "user", "content": "x"}])
        )
        await asyncio.wait_for(model.started.wait(), timeout=1.0)

        # 边界 3：外部 task.cancel() -> CancelledError -> 写 cancelled 后必须 re-raise。
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        run = store.get(rid)
        assert run.status is RunStatus.CANCELLED
        assert run.events[-1].type == "run.cancelled"
        assert run.events[-1].data["reason"] == "asyncio_cancelled"

    asyncio.run(body())


def test_cancel_before_run_start_writes_cancelled_without_calling_model():
    model = ScriptedFakeModel([ModelStreamEvent(type="text_delta", text="不该出现")])

    async def body():
        store, rid, _ = await _run_to_end(model, pre_cancel=True)
        run = store.get(rid)
        assert [e.type for e in run.events] == ["run.cancelled"]
        assert run.status is RunStatus.CANCELLED
        # 信号在调度前已存在：Loop 不得发起模型调用。
        assert model.calls == []

    asyncio.run(body())


def test_loop_passes_messages_and_max_tokens_to_model():
    model = ScriptedFakeModel(
        [
            ModelStreamEvent(type="text_delta", text="ok"),
            ModelStreamEvent(type="finish", finish_reason="stop"),
        ]
    )

    async def body():
        messages = [
            {"role": "system", "content": "你是测试助手"},
            {"role": "user", "content": "hi"},
        ]
        store = RunStore()
        rid = store.create().run_id
        await AgentLoop(model, store).run(rid, messages, max_tokens=77)

        assert len(model.calls) == 1
        assert model.calls[0]["max_tokens"] == 77
        assert model.calls[0]["messages"] == messages

    asyncio.run(body())
