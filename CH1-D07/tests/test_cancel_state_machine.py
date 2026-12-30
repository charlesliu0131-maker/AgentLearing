"""取消状态机测试（D04 任务 2/8，讲义 P31）。

覆盖 Store 层 CAS 语义 + HTTP 层「中途 GET 见 cancelling 中间态」：

- created / running → request_cancel CAS 成功，进入 cancelling 并记时间戳；
- cancelling 重复请求幂等（返回 False，不覆盖首次时间）；
- 三个终态拒绝 CAS（返回 False，状态原样）；
- 未知 run_id 抛 KeyError（路由转 404）；
- ASGI 端到端：模型卡住期间 POST cancel → GET 立刻看到 ``status=cancelling``，
  且重复 cancel 幂等、终态后再 cancel 返回 409。

全程 Fake 模型，不发真实网络请求。
"""

from __future__ import annotations

import asyncio

import httpx
import pytest
from httpx import ASGITransport

from app.gateway import routes
from app.main import app
from app.runs.store import RunStatus, RunStore


def test_cas_created_to_cancelling_records_timestamp():
    async def body():
        store = RunStore()
        run = store.create()

        changed = store.request_cancel(run.run_id)

        assert changed is True
        current = store.get(run.run_id)
        assert current.status is RunStatus.CANCELLING
        assert current.cancel_requested is True
        assert current.cancel_requested_at is not None
        # 只推进状态机：不写终态时间、不写事件。
        assert current.finished_at is None
        assert current.events == []

    asyncio.run(body())


def test_cas_running_to_cancelling():
    async def body():
        store = RunStore()
        run = store.create()
        await store.mark_running(run.run_id)
        assert store.get(run.run_id).status is RunStatus.RUNNING

        changed = store.request_cancel(run.run_id)

        assert changed is True
        assert store.get(run.run_id).status is RunStatus.CANCELLING

    asyncio.run(body())


def test_cas_cancelling_is_idempotent_and_keeps_first_timestamp():
    async def body():
        store = RunStore()
        rid = store.create().run_id

        assert store.request_cancel(rid) is True
        first_at = store.get(rid).cancel_requested_at
        # 让出事件循环，确保若错误地重新打时间戳，时间会不同。
        await asyncio.sleep(0.01)
        assert store.request_cancel(rid) is False
        assert store.request_cancel(rid) is False

        current = store.get(rid)
        assert current.status is RunStatus.CANCELLING
        assert current.cancel_requested_at == first_at

    asyncio.run(body())


@pytest.mark.parametrize(
    "terminal_status",
    [RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED],
)
def test_cas_rejected_on_terminal_states(terminal_status):
    async def body():
        store = RunStore()
        rid = store.create().run_id
        await store.finish(rid, terminal_status)

        changed = store.request_cancel(rid)

        assert changed is False
        current = store.get(rid)
        assert current.status is terminal_status
        # 终态拒绝时不补取消时间戳 / 信号位。
        assert current.cancel_requested is False
        assert current.cancel_requested_at is None

    asyncio.run(body())


def test_cas_unknown_run_raises_keyerror():
    store = RunStore()
    with pytest.raises(KeyError):
        store.request_cancel("does-not-exist")


class _GateFakeModel:
    """卡在 gate 上的假模型：用于稳定观察 cancelling 中间态。"""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.gate = asyncio.Event()

    async def stream(self, messages, *, max_tokens: int = 512):
        self.started.set()
        await self.gate.wait()
        for event in ():  # pragma: no cover - 空迭代仅为保留 async generator 形态
            yield event


def test_route_get_sees_cancelling_and_terminal_cancel_returns_409(monkeypatch):
    fake = _GateFakeModel()
    monkeypatch.setattr(routes, "_model_factory", lambda: fake)
    # 本用例走协作取消；把门狗宽限期调大，避免测试期间被强制 cancel 干扰断言。
    monkeypatch.setattr(routes, "CANCEL_GRACE", 30.0)

    async def body():
        transport = ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://d04-test") as client:
            created = await client.post(
                "/v1/runs",
                json={
                    "messages": [{"role": "user", "content": "请写一篇很长的文章"}],
                    "max_tokens": 2048,
                },
            )
            assert created.status_code == 202
            rid = created.json()["run_id"]

            await asyncio.wait_for(fake.started.wait(), timeout=2.0)

            cancel_resp = await client.post(f"/v1/runs/{rid}/cancel")
            assert cancel_resp.status_code == 202
            assert cancel_resp.json() == {"run_id": rid, "status": "cancelling"}

            # S1 之后、Loop 检查点之前：GET 必须能观察到 cancelling 中间态。
            mid = await client.get(f"/v1/runs/{rid}")
            assert mid.status_code == 200
            mid_body = mid.json()
            assert mid_body["status"] == "cancelling"
            assert mid_body["terminal"] is False
            assert mid_body["cancel_requested"] is True
            assert isinstance(mid_body["cancel_requested_at"], str)

            # 重复 POST cancel：幂等 202（不启动第二个看门狗）。
            again = await client.post(f"/v1/runs/{rid}/cancel")
            assert again.status_code == 202
            assert again.json()["status"] == "cancelling"

            # 放行卡住的模型，Loop 在流耗尽后检查点收尾为 cancelled。
            fake.gate.set()
            deadline = asyncio.get_running_loop().time() + 3.0
            final_body = None
            while asyncio.get_running_loop().time() < deadline:
                poll = await client.get(f"/v1/runs/{rid}")
                final_body = poll.json()
                if final_body["terminal"]:
                    break
                await asyncio.sleep(0.01)
            assert final_body is not None and final_body["status"] == "cancelled"

            # 终态之后再取消：CAS 拒绝 → 409。
            late = await client.post(f"/v1/runs/{rid}/cancel")
            assert late.status_code == 409
            assert "终态" in late.json()["detail"]

    asyncio.run(body())
