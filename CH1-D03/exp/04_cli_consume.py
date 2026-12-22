"""D03 任务 5 · CLI 第三端：真实 HTTP/SSE 消费 Run（真跑，消耗极少量 token）。

与 tests/test_routes.py 的进程内 ASGI 测试互补，本脚本走**真实 TCP**：

1. 在随机空闲端口上自举一个 ``uvicorn app.main:app`` 子进程（cwd=CH1-D03，
   自动复用 ``Coding/.env`` 里的 ``DEEPSEEK_API_KEY``，无需手动开服务）；
2. ``POST /v1/runs`` 创建后台 Run，拿到 ``run_id``（断言 202 且仅返回 run_id）；
3. ``GET /v1/runs/{id}/events?after_seq=0`` 以 ``timeout=None`` 长连订阅，
   用 D02 的 :class:`SSEDecoder` 增量解帧，**按 seq 去重**（``seq <= last_seq``
   的帧丢弃并计数），``text.delta`` 用 ``print(delta, end="", flush=True)``
   逐块流式打印；
4. 直到收到 ``run.completed`` / ``run.failed`` / ``run.cancelled`` 终态帧，
   随后再 ``GET /v1/runs/{id}`` 核对服务端最终状态；
5. 打印事件类型计数、心跳帧数、重复帧数、TTFT、总耗时、正文字符数与 token 账。

TTFT 口径（本脚本自定义，写进报告）：从 ``POST /v1/runs`` **之前**的
``perf_counter()`` 打点，到客户端解码器产出第一个 ``text.delta`` SSE 事件的
毫秒数——包含 POST 往返、服务端排队、Loop/Adapter 建连与供应商首 token。

运行：cd Coding/CH1-D03 && ../.venv/bin/python exp/04_cli_consume.py
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))

from app.llm.sse import encode_heartbeat  # noqa: E402
from app.llm.streaming import SSEDecoder  # noqa: E402

PROMPT = "请用三句话介绍杭州西湖，每句不超过30字，直接给答案。"
MAX_TOKENS = 1024
HEALTH_WAIT_S = 20.0
TERMINAL_EVENTS = {"run.completed", "run.failed", "run.cancelled"}


def _free_port() -> int:
    """向 OS 申请一个当前空闲的 127.0.0.1 端口（取完即释放，存在微小竞争）。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def _wait_health(
    client: httpx.AsyncClient, base_url: str, proc: subprocess.Popen, log_path: Path
) -> None:
    """轮询 /health 直到 200；子进程提前退出或超时则带出 uvicorn 日志尾部。"""
    deadline = time.monotonic() + HEALTH_WAIT_S
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            tail = log_path.read_text(encoding="utf-8", errors="replace")[-2000:]
            raise RuntimeError(f"uvicorn 子进程提前退出 code={proc.returncode}\n{tail}")
        try:
            resp = await client.get(f"{base_url}/health")
            if resp.status_code == 200 and resp.json().get("ok") is True:
                return
        except httpx.HTTPError:
            pass
        await asyncio.sleep(0.2)
    tail = log_path.read_text(encoding="utf-8", errors="replace")[-2000:] if log_path.exists() else ""
    raise TimeoutError(f"等待 {base_url}/health 就绪超时\n{tail}")


async def _consume(base_url: str) -> dict:
    """创建 Run、订阅 SSE 到终态，返回全部统计与证据。"""
    stats: dict = {
        "run_id": None,
        "event_counts": {},
        "seqs": [],
        "duplicate_frames": 0,
        "heartbeat_frames": 0,
        "ttft_ms": None,
        "total_ms": None,
        "text_chars": 0,
        "assembled": "",
        "terminal_name": None,
        "terminal_data": None,
        "final_status": None,
        "residual_lines": None,
    }

    # SSE 是长连接：读超时必须为 None（讲义 P26），其余超时保留以便快速失败。
    timeout = httpx.Timeout(connect=10.0, read=None, write=10.0, pool=10.0)
    t0 = time.perf_counter()

    async with httpx.AsyncClient(base_url=base_url, timeout=timeout) as client:
        # 1) 创建 Run -------------------------------------------------------
        create_resp = await client.post(
            "/v1/runs",
            json={
                "messages": [{"role": "user", "content": PROMPT}],
                "max_tokens": MAX_TOKENS,
            },
        )
        assert create_resp.status_code == 202, (
            f"POST /v1/runs 期望 202，实际 {create_resp.status_code}: "
            f"{create_resp.text[:500]}"
        )
        create_body = create_resp.json()
        assert set(create_body.keys()) == {"run_id"}, create_body
        run_id = create_body["run_id"]
        stats["run_id"] = run_id
        print(f"POST /v1/runs -> 202 {create_body}")
        print(f"GET  /v1/runs/{run_id}/events?after_seq=0（timeout=None 长连）")
        print("-" * 72)
        print("流式正文（text.delta 逐块 print, end=\"\", flush=True）：")

        # 2) 订阅 SSE -------------------------------------------------------
        decoder = SSEDecoder()
        last_seq = 0
        assembled: list[str] = []
        raw_all = bytearray()

        async with client.stream(
            "GET", f"/v1/runs/{run_id}/events?after_seq=0"
        ) as resp:
            assert resp.status_code == 200, resp.status_code
            assert resp.headers["content-type"].startswith("text/event-stream")
            assert resp.headers["cache-control"] == "no-cache"

            async for chunk in resp.aiter_bytes():
                raw_all.extend(chunk)
                events = decoder.feed(chunk)
                for event in events:
                    # 按 seq 去重：重连补发 / 重复投递时 seq 不会倒退处理。
                    if event.seq is not None:
                        if event.seq <= last_seq:
                            stats["duplicate_frames"] += 1
                            continue
                        last_seq = event.seq
                        stats["seqs"].append(event.seq)

                    name = event.event or "<空>"
                    stats["event_counts"][name] = stats["event_counts"].get(name, 0) + 1

                    if event.event == "text.delta":
                        data = json.loads(event.data)
                        delta = data.get("delta", "")
                        if stats["ttft_ms"] is None:
                            stats["ttft_ms"] = round((time.perf_counter() - t0) * 1000, 1)
                        print(delta, end="", flush=True)
                        assembled.append(delta)
                    elif event.event in TERMINAL_EVENTS:
                        stats["terminal_name"] = event.event
                        stats["terminal_data"] = json.loads(event.data)
                        break
                if stats["terminal_name"] is not None:
                    break

        print()  # 正文流式打印结束，补一个换行
        print("-" * 72)

        # 注释心跳不进 SSEEvent（解码器按 SSE 规范忽略），从完整原始字节计数。
        stats["heartbeat_frames"] = bytes(raw_all).count(encode_heartbeat())
        stats["residual_lines"] = decoder.close()
        stats["total_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        stats["assembled"] = "".join(assembled)
        stats["text_chars"] = len(stats["assembled"])

        # 3) 再查一次状态：CLI 第三端也能用查询接口核对事实 ------------------
        status_resp = await client.get(f"/v1/runs/{run_id}")
        assert status_resp.status_code == 200
        stats["final_status"] = status_resp.json()

    return stats


def _print_summary(stats: dict) -> None:
    terminal_data = stats["terminal_data"] or {}
    final = stats["final_status"] or {}
    print("== CLI 消费汇总（真实 uvicorn + 真实 DeepSeek） ==")
    rows = [
        ("run_id", stats["run_id"]),
        ("收到终态事件", stats["terminal_name"]),
        ("各事件类型计数", json.dumps(stats["event_counts"], ensure_ascii=False)),
        ("seq 序列", stats["seqs"]),
        ("重复丢弃帧数（seq<=last_seq）", stats["duplicate_frames"]),
        ("心跳注释帧数（: heartbeat，不占 seq）", stats["heartbeat_frames"]),
        ("TTFT 首个 text.delta (ms，口径见模块 docstring)", stats["ttft_ms"]),
        ("端到端总耗时 (ms，POST 前到终态帧)", stats["total_ms"]),
        ("流式拼装正文字符数", stats["text_chars"]),
        ("终态 data.finish_reason", terminal_data.get("finish_reason")),
        ("终态 data.delta_count", terminal_data.get("delta_count")),
        ("终态 data.usage token 账", json.dumps(terminal_data.get("usage"), ensure_ascii=False)),
        ("GET /runs/{id} 最终 status", final.get("status")),
        ("GET /runs/{id} event_count", final.get("event_count")),
        ("GET /runs/{id} terminal", final.get("terminal")),
        ("SSEDecoder.close() 残帧行数", stats["residual_lines"]),
    ]
    width = max(len(name) for name, _ in rows)
    for name, value in rows:
        print(f"  {name:<{width}} : {value}")
    print(f"  流式拼装正文全文              : {stats['assembled']!r}")


async def _run() -> int:
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    log_path = Path(tempfile.gettempdir()) / "d03_exp04_uvicorn.log"
    log_file = log_path.open("wb")

    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    cmd = [
        sys.executable,
        "-m",
        "uvicorn",
        "app.main:app",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
    ]
    print(f"启动服务子进程：{' '.join(cmd)}")
    print(f"cwd={PROJECT_DIR}  uvicorn 日志={log_path}")
    proc = subprocess.Popen(
        cmd,
        cwd=str(PROJECT_DIR),
        stdout=log_file,
        stderr=subprocess.STDOUT,
        env=env,
    )
    try:
        async with httpx.AsyncClient(timeout=2.0) as health_client:
            await _wait_health(health_client, base_url, proc, log_path)
        print(f"服务就绪：GET {base_url}/health -> 200 {{'ok': True}}\n")

        stats = await _consume(base_url)
        _print_summary(stats)

        # 硬断言：真跑必须拿到 completed 且 seq 严格连续、无重复、无残帧。
        assert stats["terminal_name"] == "run.completed", (
            f"未收到 run.completed：{stats['terminal_name']} "
            f"data={stats['terminal_data']}"
        )
        assert stats["event_counts"].get("text.delta", 0) > 0, "没有任何 text.delta"
        assert stats["assembled"].strip(), "流式拼装正文为空"
        assert stats["ttft_ms"] is not None
        seqs = stats["seqs"]
        assert seqs == list(range(1, len(seqs) + 1)), f"seq 不是从 1 严格连续: {seqs}"
        assert stats["duplicate_frames"] == 0
        assert stats["residual_lines"] == 0
        final = stats["final_status"]
        assert final["status"] == "completed" and final["terminal"] is True
        assert final["event_count"] == len(seqs)
        print("\n断言通过：202 建 run、SSE 流式正文非空、终态 run.completed、"
              "seq 1..N 严格连续、无重复帧/残帧、查询接口状态一致。")
        return 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        log_file.close()
        print(f"\nuvicorn 子进程已回收（exit={proc.returncode}）；完整服务日志：{log_path}")


def main() -> int:
    return asyncio.run(_run())


if __name__ == "__main__":
    sys.exit(main())

# 结论1：本次真跑（2026-12-21 23:16，run_id=124b3e412b044da898f8663413064cd8）
# POST /v1/runs -> 202 仅含 run_id；真实 TCP SSE 共 32 个占 seq 帧
# （run.started seq=1 + 30 个 text.delta seq=2..31 + run.completed seq=32），
# seq 从 1 严格连续、重复帧 0、SSEDecoder.close() 残帧 0；流式拼装正文 45 个汉字
# （三句西湖介绍），finish_reason=stop，delta_count=30；GET /v1/runs/{id}
# 复核 status=completed、event_count=32，与流内事实一致。
# 结论2：TTFT（POST 前 perf_counter 到客户端解码出首个 text.delta，含服务端排队/
# 建连/供应商首 token）约 1099.7ms，端到端总耗时约 1165.8ms——TTFT 占掉绝大
# 部分耗时是因为 AgentLoop 按协议只以 max_tokens 调 stream()、不传 extra_body，
# deepseek-flash 默认先输出 reasoning（本次 usage：prompt=48、completion=260
# 其中 reasoning_tokens=229、total=308），可见正文在思考结束后才开始，30 个正文
# delta 仅用约 66ms 即推完；15s 心跳在本次短流中为 0 帧（心跳不占 seq、
# 解码器按 SSE 注释行忽略，脚本另从原始字节统计），心跳/取消/补发的长连接
# 行为由 tests/test_routes.py 与真实 uvicorn 临时验收覆盖（见 内容更新.md）。
