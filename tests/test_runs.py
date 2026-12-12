"""Run 生命周期：断连不取消、取消停上游、按 seq 补发。

全部走 `app.gateway.routes` 的真实路由函数；假上游替换模块级 `_model`，
不访问真实 API。用 `asyncio.run` 驱动（项目未引入 pytest-asyncio）。
"""

import asyncio
import json

import pytest

from app.gateway import routes
from app.llm.adapter import ModelEvent
from app.runs.store import RunStore


class StubModel:
    """逐帧产出 text_delta 的假上游，记录已产出帧数，可选无限产出。"""

    def __init__(self, frames: int, *, delay: float = 0.0, infinite: bool = False) -> None:
        self.frames = frames
        self.delay = delay
        self.infinite = infinite
        self.produced = 0
        self.closed = False

    async def stream(self, messages, *, max_tokens: int = 512):
        try:
            i = 0
            while self.infinite or i < self.frames:
                if self.delay:
                    await asyncio.sleep(self.delay)
                self.produced += 1
                yield ModelEvent(type="text_delta", text=f"t{i}")
                i += 1
            yield ModelEvent(type="finish", finish_reason="stop")
        finally:
            self.closed = True


class StalledModel:
    """既不出帧也不断开：stream() 永远停在下一次等待上。"""

    async def stream(self, messages, *, max_tokens: int = 512):
        while True:
            await asyncio.sleep(0.05)
        yield  # 不可达，只为把函数变成异步生成器


@pytest.fixture(autouse=True)
def gateway_state(monkeypatch):
    """每个用例独立 store / notifier / task 集合，避免模块级单例串味。"""
    monkeypatch.setattr(routes, "_store", RunStore())
    monkeypatch.setattr(routes, "_notifier", routes._Notifier())
    monkeypatch.setattr(routes, "_tasks", set())
    monkeypatch.setattr(routes, "_model", None)


async def _create(prompt: str = "hi") -> str:
    resp = await routes.create_run(routes.RunCreate(prompt=prompt))
    assert resp["status"] == "running"
    return resp["run_id"]


async def _collect_events(run_id: str, after_seq: int) -> list[dict]:
    response = await routes.stream_run_events(run_id, after_seq=after_seq)
    events = []
    async for chunk in response.body_iterator:
        for line in chunk.splitlines():
            if line.startswith("data:"):
                events.append(json.loads(line[len("data:"):].strip()))
    return events


def test_disconnect_does_not_cancel(monkeypatch):
    stub = StubModel(frames=10, delay=0.05)  # 约 0.5s 才能跑完
    monkeypatch.setattr(routes, "_model", stub)

    async def scenario():
        run_id = await _create()
        response = await routes.stream_run_events(run_id, after_seq=0)
        iterator = response.body_iterator

        first = await iterator.__anext__()  # 订阅已建立并收到首帧
        assert first.startswith("id:")

        await asyncio.sleep(0.2)
        await iterator.aclose()  # 订阅者断开，Run 不应因此取消

        await asyncio.sleep(1.0)
        return await routes.get_run(run_id)

    body = asyncio.run(scenario())

    assert body["status"] != "cancelled"
    assert stub.closed is True  # 后台任务确实把假上游跑完了


def test_cancel_stops_upstream(monkeypatch):
    stub = StubModel(frames=0, delay=0.05, infinite=True)
    monkeypatch.setattr(routes, "_model", stub)

    async def scenario():
        run_id = await _create()
        await asyncio.sleep(0.15)  # 先让上游产几帧
        started = stub.produced
        assert started > 0

        resp = await routes.cancel_run(run_id)
        assert resp["status"] == "cancelling"

        await asyncio.sleep(1.0)  # cancel 后 1s 内应停止产出
        stopped_at = stub.produced
        await asyncio.sleep(0.3)
        later = stub.produced

        body = await routes.get_run(run_id)
        return started, stopped_at, later, body

    started, stopped_at, later, body = asyncio.run(scenario())

    assert stopped_at <= started + 2  # 最多一帧在途
    assert later == stopped_at  # 之后不再产出
    assert body["status"] == "cancelled"


def test_cancel_with_stalled_upstream(monkeypatch):
    stub = StalledModel()  # 上游卡住：不产帧、也不结束
    monkeypatch.setattr(routes, "_model", stub)

    async def scenario():
        run_id = await _create()
        await asyncio.sleep(0.2)

        resp = await routes.cancel_run(run_id)
        assert resp["status"] == "cancelling"

        await asyncio.sleep(1.5)
        body = await routes.get_run(run_id)
        events = routes._store.events_after(run_id, 0)
        return body, events

    body, events = asyncio.run(scenario())

    assert body["status"] == "cancelling"
    assert not any(event["type"] == "run.cancelled" for event in events)


def test_replay_after_seq(monkeypatch):
    stub = StubModel(frames=5)  # 无延迟，尽快写完
    monkeypatch.setattr(routes, "_model", stub)

    async def scenario():
        run_id = await _create()
        for _ in range(100):
            body = await routes.get_run(run_id)
            if body["status"] != "running":
                break
            await asyncio.sleep(0.02)
        return await _collect_events(run_id, after_seq=2)

    events = asyncio.run(scenario())
    seqs = [event["seq"] for event in events]

    assert seqs  # 确实有补发
    assert all(seq > 2 for seq in seqs)
    assert seqs == list(range(3, seqs[-1] + 1))  # 从 3 起连续，无重复无缺口
