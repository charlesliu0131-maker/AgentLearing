"""HTTP 网关集成测试（D03 任务 6）。

统一用 ``httpx.AsyncClient(transport=ASGITransport(app))`` 在进程内打 ASGI，
不监听真实端口、不发真实模型请求：``_model_factory`` 被 monkeypatch 换成
ScriptedFakeModel / GateFakeModel。异步体仍由同步测试的 ``asyncio.run`` 驱动。
"""

from __future__ import annotations

import asyncio

import httpx
import pytest
from httpx import ASGITransport

from app.gateway import routes
from app.llm.adapter import ModelStreamEvent
from app.llm.sse import encode_heartbeat
from app.llm.streaming import SSEDecoder
from app.main import app

TERMINAL_EVENT_NAMES = {"run.completed", "run.failed", "run.cancelled"}


class ScriptedFakeModel:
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
    """一直卡住直到 gate 被放行；用于心跳期间保持 Run 非终态。"""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.gate = asyncio.Event()
        self.calls: list[dict] = []

    async def stream(self, messages: list[dict], *, max_tokens: int = 512):
        self.calls.append({"messages": messages, "max_tokens": max_tokens})
        self.started.set()
        await self.gate.wait()
        for event in ():  # pragma: no cover
            yield event


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://d03-test")


async def _create_run(client: httpx.AsyncClient, *, max_tokens: int = 64) -> str:
    resp = await client.post(
        "/v1/runs",
        json={
            "messages": [{"role": "user", "content": "测试"}],
            "max_tokens": max_tokens,
        },
    )
    assert resp.status_code == 202
    body = resp.json()
    assert set(body.keys()) == {"run_id"}
    return body["run_id"]


async def _poll_terminal(client: httpx.AsyncClient, run_id: str, timeout: float = 3.0) -> dict:
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        resp = await client.get(f"/v1/runs/{run_id}")
        assert resp.status_code == 200
        body = resp.json()
        if body["terminal"]:
            return body
        if asyncio.get_running_loop().time() > deadline:
            pytest.fail(f"等待 run 终态超时: {body}")
        await asyncio.sleep(0.01)


async def _collect_sse_until_terminal(
    client: httpx.AsyncClient,
    run_id: str,
    *,
    after_seq: int = 0,
) -> tuple[list[str], list[int], bytes, SSEDecoder]:
    """打开 SSE 订阅，按 D02 解码器增量吃字节，收到终态帧后停止。"""
    decoder = SSEDecoder()
    names: list[str] = []
    seqs: list[int] = []
    raw = bytearray()

    async with client.stream(
        "GET", f"/v1/runs/{run_id}/events?after_seq={after_seq}"
    ) as resp:
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")
        assert resp.headers["cache-control"] == "no-cache"
        async for chunk in resp.aiter_bytes():
            raw.extend(chunk)
            frames = decoder.feed(chunk)
            for frame in frames:
                names.append(frame.event)
                if frame.seq is not None:
                    seqs.append(frame.seq)
            if any(frame.event in TERMINAL_EVENT_NAMES for frame in frames):
                break
    return names, seqs, bytes(raw), decoder


def test_create_run_returns_202_and_run_id(monkeypatch):
    fake = ScriptedFakeModel(
        [
            ModelStreamEvent(type="text_delta", text="ok"),
            ModelStreamEvent(type="finish", finish_reason="stop"),
        ]
    )
    monkeypatch.setattr(routes, "_model_factory", lambda: fake)

    async def body():
        async with _client() as client:
            run_id = await _create_run(client)
            status = await _poll_terminal(client, run_id)
            assert status["status"] == "completed"
            assert status["event_count"] == 3  # started + delta + completed

    asyncio.run(body())


def test_sse_stream_receives_started_deltas_and_completed(monkeypatch):
    fake = ScriptedFakeModel(
        [
            ModelStreamEvent(type="text_delta", text="西湖"),
            ModelStreamEvent(type="text_delta", text="很美"),
            ModelStreamEvent(type="finish", finish_reason="stop"),
            ModelStreamEvent(type="usage", usage={"total_tokens": 7}),
        ]
    )
    monkeypatch.setattr(routes, "_model_factory", lambda: fake)

    async def body():
        async with _client() as client:
            run_id = await _create_run(client)
            names, seqs, _raw, decoder = await _collect_sse_until_terminal(client, run_id)

        assert names[0] == "run.started"
        assert names.count("text.delta") == 2
        assert names[-1] == "run.completed"
        assert seqs == [1, 2, 3, 4]
        assert len(set(seqs)) == len(seqs)
        # 流在终态帧结束，解码器无残帧。
        assert decoder.close() == 0

    asyncio.run(body())


def test_sse_bytes_survive_byte_by_byte_and_fixed_chunk_split(monkeypatch):
    fake = ScriptedFakeModel(
        [
            ModelStreamEvent(type="text_delta", text="逐字节"),
            ModelStreamEvent(type="finish", finish_reason="stop"),
        ]
    )
    monkeypatch.setattr(routes, "_model_factory", lambda: fake)

    async def body():
        async with _client() as client:
            run_id = await _create_run(client)
            await _poll_terminal(client, run_id)

            # 终态后订阅：服务端补发全部历史并关闭，普通 GET 即可拿完整响应体。
            resp = await client.get(f"/v1/runs/{run_id}/events?after_seq=0")
            assert resp.status_code == 200
            data = resp.content

        # 切法 A：逐字节喂 D02 增量解码器（最坏拆包）。
        decoder_a = SSEDecoder()
        frames_a = []
        for one_byte in data:
            frames_a.extend(decoder_a.feed(bytes([one_byte])))
        assert decoder_a.close() == 0

        # 切法 B：固定 7 字节块（制造跨块 \r\n\r\n 与多字节中文切断）。
        decoder_b = SSEDecoder()
        frames_b = []
        for i in range(0, len(data), 7):
            frames_b.extend(decoder_b.feed(data[i : i + 7]))
        assert decoder_b.close() == 0

        assert [f.seq for f in frames_a] == [1, 2, 3]
        assert [f.event for f in frames_a] == [
            "run.started",
            "text.delta",
            "run.completed",
        ]
        assert [f.seq for f in frames_b] == [f.seq for f in frames_a]
        # 中文载荷经 UTF-8 跨块重组后不丢字。
        assert "逐字节" in frames_a[1].data

    asyncio.run(body())


def test_cancel_endpoint_sets_signal_and_sse_receives_run_cancelled(monkeypatch):
    fake = ScriptedFakeModel(
        [ModelStreamEvent(type="text_delta", text=f"d{i}") for i in range(60)],
        delay=0.02,
    )
    monkeypatch.setattr(routes, "_model_factory", lambda: fake)

    async def body():
        async with _client() as client:
            run_id = await _create_run(client)

            # 先挂上订阅收集器（后台 task 并发消费同一 AsyncClient）。
            collector = asyncio.create_task(
                _collect_sse_until_terminal(client, run_id)
            )

            # 等到至少 started + 2 条 delta 落库，确认流确实在跑。
            deadline = asyncio.get_running_loop().time() + 3.0
            while True:
                status = (await client.get(f"/v1/runs/{run_id}")).json()
                if status["event_count"] >= 3:
                    break
                if asyncio.get_running_loop().time() > deadline:
                    pytest.fail("取消前未观察到 delta 落库")
                await asyncio.sleep(0.01)

            cancel_resp = await client.post(f"/v1/runs/{run_id}/cancel")
            assert cancel_resp.status_code == 202
            assert cancel_resp.json() == {"run_id": run_id, "status": "cancelling"}

            names, seqs, _raw, _decoder = await asyncio.wait_for(collector, timeout=5.0)
            status = await _poll_terminal(client, run_id)

        assert names[-1] == "run.cancelled"
        assert "run.completed" not in names
        assert status["status"] == "cancelled"
        assert status["terminal"] is True
        assert status["cancel_requested"] is True
        # 取消事件同样占 seq，且全流 seq 严格递增无重号。
        assert seqs == sorted(seqs)
        assert len(seqs) == len(set(seqs))

    asyncio.run(body())


def test_after_seq_one_replays_starting_at_seq_two(monkeypatch):
    fake = ScriptedFakeModel(
        [
            ModelStreamEvent(type="text_delta", text="A"),
            ModelStreamEvent(type="text_delta", text="B"),
            ModelStreamEvent(type="finish", finish_reason="stop"),
        ]
    )
    monkeypatch.setattr(routes, "_model_factory", lambda: fake)

    async def body():
        async with _client() as client:
            run_id = await _create_run(client)
            await _poll_terminal(client, run_id)

            resp = await client.get(f"/v1/runs/{run_id}/events?after_seq=1")
            assert resp.status_code == 200
            decoder = SSEDecoder()
            frames = decoder.feed(resp.content)
            assert decoder.close() == 0

        # after_seq=1：seq=1 的 run.started 不补发。
        # 本用例事件 = started(1) + delta A(2) + delta B(3) + completed(4)，
        # finish 模型事件只更新终态 data，不单独占 RunEvent seq。
        assert [f.seq for f in frames] == [2, 3, 4]
        assert frames[0].event == "text.delta"
        assert frames[-1].event == "run.completed"
        assert all(f.seq > 1 for f in frames)

    asyncio.run(body())


def test_unknown_run_returns_404_for_status_events_and_cancel():
    async def body():
        async with _client() as client:
            status_resp = await client.get("/v1/runs/does-not-exist")
            events_resp = await client.get("/v1/runs/does-not-exist/events")
            cancel_resp = await client.post("/v1/runs/does-not-exist/cancel")

        assert status_resp.status_code == 404
        assert events_resp.status_code == 404
        assert cancel_resp.status_code == 404
        assert "未知 run_id" in status_resp.json()["detail"]

    asyncio.run(body())


def test_heartbeat_frame_sent_when_interval_short_and_run_stalled(monkeypatch):
    # 心跳间隔改到 50ms，避免测试真等 15 秒。
    monkeypatch.setattr(routes, "HEARTBEAT_INTERVAL", 0.05)
    holder: dict = {}

    def factory():
        return holder["model"]

    monkeypatch.setattr(routes, "_model_factory", factory)

    async def body():
        holder["model"] = GateFakeModel()
        async with _client() as client:
            run_id = await _create_run(client)
            await asyncio.wait_for(holder["model"].started.wait(), timeout=1.0)

            # httpx 0.29 的 ASGITransport 会缓冲完整 ASGI 响应（等应用返回后
            # 才给出 Response），无法经 client.stream 观测未终态长连接上的帧，
            # 因此这里直接驱动端点同款生成器 routes.event_stream；
            # 真实 TCP 心跳由 exp/04 真跑与手动 uvicorn 验收覆盖。
            agen = routes.event_stream(run_id, 0)

            # 第一帧：补发 run.started（seq=1）。
            first = await asyncio.wait_for(agen.__anext__(), timeout=1.0)
            assert b"event: run.started" in first
            assert b"id: 1" in first

            # Run 仍卡住：50ms 等待超时后必须 yield 心跳注释帧，且不占 seq。
            heartbeat = await asyncio.wait_for(agen.__anext__(), timeout=1.0)
            assert heartbeat == encode_heartbeat()
            assert b"id:" not in heartbeat

            # 清理：请求取消并放行假模型，后台 task 走到 run.cancelled 终态。
            cancel_resp = await client.post(f"/v1/runs/{run_id}/cancel")
            assert cancel_resp.status_code == 202
            holder["model"].gate.set()

            # 继续拉帧直到 run.cancelled（取消写入前若又到 50ms 边界，可能先
            # 再出现心跳，故循环读取而不是写死下一帧）。
            cancelled_frame: bytes | None = None
            while cancelled_frame is None:
                frame = await asyncio.wait_for(agen.__anext__(), timeout=2.0)
                if b"event: run.cancelled" in frame:
                    cancelled_frame = frame
            # 只有 started(1) + cancelled(2) 占 seq；心跳不占号。
            assert b"id: 2" in cancelled_frame

            # 终态残余 drain 完毕，生成器自然关闭。
            with pytest.raises(StopAsyncIteration):
                await asyncio.wait_for(agen.__anext__(), timeout=2.0)

            status = await _poll_terminal(client, run_id)
            assert status["status"] == "cancelled"
            assert status["event_count"] == 2

    asyncio.run(body())


def test_subscribe_does_not_invoke_model_again(monkeypatch):
    fake = ScriptedFakeModel(
        [
            ModelStreamEvent(type="text_delta", text="一次"),
            ModelStreamEvent(type="finish", finish_reason="stop"),
        ]
    )
    monkeypatch.setattr(routes, "_model_factory", lambda: fake)

    async def body():
        async with _client() as client:
            run_id = await _create_run(client)
            await _poll_terminal(client, run_id)

            # 反复订阅（含全量补发）都只读 Store，不重新发起模型请求。
            await client.get(f"/v1/runs/{run_id}/events?after_seq=0")
            await client.get(f"/v1/runs/{run_id}/events?after_seq=1")
            await client.get(f"/v1/runs/{run_id}/events?after_seq=2")

        assert len(fake.calls) == 1

    asyncio.run(body())


def test_create_run_rejects_empty_messages_with_422():
    async def body():
        async with _client() as client:
            resp = await client.post("/v1/runs", json={"messages": []})
        assert resp.status_code == 422

    asyncio.run(body())
