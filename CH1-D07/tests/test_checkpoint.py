"""D04 Checkpoint 测试：六字段结构、JSON / 文件往返、上下文摘要、Loop 集成。"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

from app.agent.loop import AgentLoop
from app.llm.adapter import ModelStreamEvent
from app.runs.checkpoint import CHECKPOINT_VERSION, Checkpoint, digest_messages
from app.runs.store import RunStore


def test_checkpoint_six_fields_and_defaults() -> None:
    cp = Checkpoint(loop_step="model.stream")
    data = cp.to_dict()

    assert list(data.keys()) == [
        "loop_step",
        "completed",
        "next_cursor",
        "context_digest",
        "tool_state",
        "version",
    ]
    assert data["loop_step"] == "model.stream"
    assert data["completed"] == []
    assert data["next_cursor"] == 0
    assert data["context_digest"] == ""
    assert data["tool_state"] == []
    assert data["version"] == CHECKPOINT_VERSION == 1


def test_checkpoint_json_round_trip_preserves_all_fields() -> None:
    cp = Checkpoint(
        loop_step="model.stream",
        completed=["run.started"],
        next_cursor=7,
        context_digest="a" * 64,
        tool_state=[],  # D04 无 Tool Runtime：恒为空列表
        version=1,
    )

    restored = Checkpoint.from_json(cp.to_json())

    assert restored == cp
    assert restored.to_dict() == cp.to_dict()
    # JSON 文本必须是合法 UTF-8 / ensure_ascii=False 的中文友好格式
    assert json.loads(cp.to_json())["context_digest"] == "a" * 64


def test_checkpoint_save_and_load_file_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "checkpoints" / "run-d04.json"
    cp = Checkpoint(
        loop_step="run.completed",
        completed=["run.started", "model.stream", "run.completed"],
        next_cursor=12,
        context_digest="b" * 64,
    )

    returned_path = cp.save(path)

    assert returned_path == path
    assert path.exists()
    loaded = Checkpoint.load(path)
    assert loaded == cp
    # 文件内容本身是格式化 JSON（老师可直接 cat 观察）
    raw = path.read_text(encoding="utf-8")
    assert "\n" in raw and json.loads(raw)["next_cursor"] == 12


def test_from_dict_ignores_unknown_keys_and_rejects_non_object() -> None:
    cp = Checkpoint.from_dict(
        {
            "loop_step": "model.retry_wait",
            "next_cursor": 3,
            "unknown_future_field": "D05 可能新增",
            "version": 1,
        }
    )
    assert cp.loop_step == "model.retry_wait"
    assert cp.next_cursor == 3
    assert cp.completed == []  # 缺失键走默认值

    try:
        Checkpoint.from_dict(["not", "an", "object"])  # type: ignore[arg-type]
    except TypeError:
        pass
    else:  # pragma: no cover
        raise AssertionError("非 dict 输入必须抛 TypeError")


def test_digest_messages_is_sha256_stable_and_order_insensitive() -> None:
    messages = [
        {"role": "system", "content": "你是测试助手"},
        {"role": "user", "content": "请输出取消协议的观察项"},
    ]
    digest = digest_messages(messages)

    assert isinstance(digest, str)
    assert len(digest) == 64
    assert all(c in "0123456789abcdef" for c in digest)
    assert digest == digest_messages([dict(m) for m in messages])  # 稳定
    assert digest != digest_messages([{"role": "user", "content": "不同内容"}])
    # 摘要不是 prompt 原文，也不泄露中文内容
    assert "取消协议" not in digest
    assert "测试助手" not in digest

    # dict 键插入顺序不同，但语义相同 → sort_keys 保证摘要一致
    reordered = [
        {"content": "你是测试助手", "role": "system"},
        {"content": "请输出取消协议的观察项", "role": "user"},
    ]
    assert digest_messages(reordered) == digest


class HappyModel:
    async def stream(self, messages, *, max_tokens: int = 512):
        yield ModelStreamEvent(type="text_delta", text="第一段")
        yield ModelStreamEvent(type="text_delta", text="第二段")
        yield ModelStreamEvent(
            type="finish",
            finish_reason="stop",
            usage={"prompt_tokens": 5, "completion_tokens": 4, "total_tokens": 9},
        )


def test_loop_updates_checkpoint_through_happy_path() -> None:
    async def body() -> None:
        store = RunStore()
        messages = [{"role": "user", "content": "checkpoint 集成测试"}]
        run = store.create()
        await AgentLoop(HappyModel(), store).run(run.run_id, messages)

        record = store.get(run.run_id)
        cp = record.checkpoint
        assert cp is not None
        assert cp.loop_step == "run.completed"
        assert cp.completed == ["run.started", "model.stream", "run.completed"]
        # next_cursor 精确等于最后一条事件的 seq（断连重放起点）
        assert cp.next_cursor == record.events[-1].seq
        assert cp.next_cursor == 4  # started + 2 delta + completed
        assert cp.context_digest == digest_messages(messages)
        assert cp.tool_state == []
        assert cp.version == 1

    asyncio.run(body())


class GateModel:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.gate = asyncio.Event()

    async def stream(self, messages, *, max_tokens: int = 512):
        self.started.set()
        yield ModelStreamEvent(type="text_delta", text="保留的半截")
        await self.gate.wait()
        yield ModelStreamEvent(type="finish", finish_reason="stop")  # pragma: no cover


def test_loop_checkpoint_on_cancel_path_records_cancel_step() -> None:
    async def body() -> None:
        store = RunStore()
        messages = [{"role": "user", "content": "取消断点测试"}]
        run = store.create()
        model = GateModel()
        task = asyncio.create_task(AgentLoop(model, store).run(run.run_id, messages))
        await asyncio.wait_for(model.started.wait(), timeout=2)
        await asyncio.sleep(0.05)  # 等 delta 落库

        assert store.request_cancel(run.run_id) is True
        model.gate.set()
        await asyncio.wait_for(task, timeout=2)

        record = store.get(run.run_id)
        cp = record.checkpoint
        assert cp is not None
        assert cp.loop_step == "cancelled"
        assert "run.started" in cp.completed
        assert "model.stream" in cp.completed
        assert "run.cancelled" in cp.completed
        assert cp.next_cursor == record.events[-1].seq
        # 已产出的半截正文仍在事件里，Checkpoint 指向取消事件之后
        assert any(e.type == "text.delta" for e in record.events)

    asyncio.run(body())
