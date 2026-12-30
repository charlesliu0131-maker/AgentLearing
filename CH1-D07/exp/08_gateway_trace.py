"""D06 任务 7 · LLM Gateway 三接口真跑 + trace 留痕取证（**真打上游**）。

脚本自己起一个 uvicorn 子进程（随机本地端口，cwd=CH1-D06，复用当前解释器），
轮询 ``/health`` 就绪后，真实调用：

1. ``POST /v1/llm/chat``   带 template=code_review@1.0.0 + variables 的非流式调用；
2. ``POST /v1/llm/stream`` 流式调用，逐块打印 content.delta，统计 usage；
3. ``POST /v1/llm/chat``   指定 backup-model 的非流式调用；
4. ``GET  /v1/llm/trace``  拉取内存 trace 表，打印三条记录的
   请求模型 / 实际模型 / fallback / Prompt 版本 / 尝试次数 / token / 成本 / 延迟。

任一关键断言失败则以非零码退出；无论成败最后关闭 uvicorn 子进程。

运行：cd Coding/CH1-D06 && ../.venv/bin/python exp/08_gateway_trace.py
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))

# 导入即把 Coding/.env 与 CH1-D06/.env 注入 os.environ（子进程也会自行加载，双保险）。
import app.llm.models  # noqa: E402,F401

import httpx  # noqa: E402

UVICORN_LOG = Path("/tmp/d06_exp08_uvicorn.log")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_health(base_url: str, timeout_s: float = 40.0) -> None:
    deadline = time.time() + timeout_s
    last_err: Exception | None = None
    while time.time() < deadline:
        try:
            resp = httpx.get(f"{base_url}/health", timeout=1.5)
            if resp.status_code == 200 and resp.json().get("ok") is True:
                return
        except Exception as exc:  # noqa: BLE001 - 启动期连接拒绝属正常
            last_err = exc
        time.sleep(0.4)
    raise RuntimeError(f"uvicorn 在 {timeout_s}s 内未就绪：{last_err}；见 {UVICORN_LOG}")


def _start_server(port: int) -> subprocess.Popen:
    log_fh = UVICORN_LOG.open("wb")
    cmd = [
        sys.executable,
        "-m",
        "uvicorn",
        "app.main:app",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--log-level",
        "warning",
    ]
    proc = subprocess.Popen(
        cmd,
        cwd=str(PROJECT_DIR),
        stdout=log_fh,
        stderr=subprocess.STDOUT,
        env={**os.environ},
    )
    return proc


def _stop_server(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=8)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


def _stream_once(client: httpx.Client, url: str, payload: dict) -> dict:
    """消费 SSE，逐块打印文本，返回统计（delta 数 / 文本 / usage / completed）。"""
    delta_count = 0
    pieces: list[str] = []
    usage: dict | None = None
    completed: dict | None = None
    failed: dict | None = None
    current_event = ""

    with client.stream("POST", url, json=payload, timeout=180.0) as resp:
        assert resp.status_code == 200, f"stream HTTP {resp.status_code}: {resp.read()!r}"
        for raw_line in resp.iter_lines():
            if not raw_line:
                current_event = ""
                continue
            if raw_line.startswith("event:"):
                current_event = raw_line.split(":", 1)[1].strip()
                continue
            if not raw_line.startswith("data:"):
                continue
            data = json.loads(raw_line.split(":", 1)[1].strip())

            if current_event == "content.delta":
                delta_count += 1
                chunk = data.get("delta", "")
                pieces.append(chunk)
                print(chunk, end="", flush=True)
            elif current_event == "usage":
                usage = data.get("usage")
            elif current_event == "response.completed":
                completed = data
            elif current_event == "response.failed":
                failed = data

    print()  # 逐块打印结束后换行
    return {
        "delta_count": delta_count,
        "text": "".join(pieces),
        "usage": usage,
        "completed": completed,
        "failed": failed,
    }


def main() -> int:
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    print(f"[exp08] 启动 uvicorn：{base_url} （日志 {UVICORN_LOG}）")
    proc = _start_server(port)
    try:
        _wait_health(base_url)
        print("[exp08] /health 就绪\n")

        with httpx.Client(base_url=base_url) as client:
            # ---- ① 非流式：模板 + 显式版本 + 变量 -------------------------
            print("=" * 72)
            print("[①] POST /v1/llm/chat  template=code_review@1.0.0")
            code_sample = (
                "def append_item(item, lst=[]):\n"
                "    lst.append(item)\n"
                "    return lst\n"
            )
            r1 = client.post(
                "/v1/llm/chat",
                json={
                    "model": "fast-model",
                    "template": "code_review",
                    "template_version": "1.0.0",
                    "variables": {"code": code_sample},
                    "messages": [{"role": "user", "content": "请按模板审查这段代码"}],
                },
                timeout=180.0,
            )
            assert r1.status_code == 200, f"①失败 {r1.status_code}: {r1.text}"
            chat1 = r1.json()
            print(f"  requested={chat1['requested_model']}  model={chat1['model']}"
                  f"  upstream={chat1['upstream_model']}  fallback={chat1['fallback_from']}")
            print(f"  prompt={chat1['prompt_name']}@{chat1['prompt_version']}"
                  f"  attempts={chat1['attempts']}  cost=${chat1['cost_usd']}"
                  f"  latency={chat1['latency_ms']:.0f}ms")
            print(f"  usage={chat1['usage']}")
            print(f"  content 前 240 字：\n{chat1['content'][:240]}")
            assert chat1["prompt_version"] == "1.0.0"
            assert chat1["usage"]["total_tokens"] > 0
            assert chat1["content"].strip()

            # ---- ② 流式：逐块 + usage ------------------------------------
            print("\n" + "=" * 72)
            print("[②] POST /v1/llm/stream （逐块打印）")
            stats = _stream_once(
                client,
                "/v1/llm/stream",
                {
                    "model": "fast-model",
                    "messages": [{"role": "user", "content": "用三句话介绍杭州西湖"}],
                },
            )
            print(f"  收到 content.delta 块数={stats['delta_count']}（>1 证明真流式）")
            print(f"  usage={stats['usage']}")
            assert stats["failed"] is None, f"流式返回失败事件：{stats['failed']}"
            assert stats["delta_count"] >= 2, "块数过少，疑似假流式 / 被缓冲"
            assert stats["text"].strip()
            assert stats["usage"] and stats["usage"]["total_tokens"] > 0, "缺少 usage 末帧"
            assert stats["completed"] is not None, "缺少 response.completed"
            print(f"  completed: model={stats['completed']['model']} "
                  f"attempts={stats['completed']['attempts']} "
                  f"cost=${stats['completed']['cost_usd']}")

            # ---- ③ 非流式：直接指定 backup-model --------------------------
            print("\n" + "=" * 72)
            print("[③] POST /v1/llm/chat  model=backup-model")
            r3 = client.post(
                "/v1/llm/chat",
                json={
                    "model": "backup-model",
                    "messages": [{"role": "user", "content": "只回复两个字：你好"}],
                },
                timeout=120.0,
            )
            assert r3.status_code == 200, f"③失败 {r3.status_code}: {r3.text}"
            chat3 = r3.json()
            print(f"  requested={chat3['requested_model']}  model={chat3['model']}"
                  f"  upstream={chat3['upstream_model']}  attempts={chat3['attempts']}")
            print(f"  content={chat3['content'][:80]!r}  usage={chat3['usage']}")
            assert chat3["requested_model"] == "backup-model"
            assert chat3["model"] == "backup-model"

            # ---- ④ GET /v1/llm/trace：三条留痕 ---------------------------
            print("\n" + "=" * 72)
            print("[④] GET /v1/llm/trace")
            rt = client.get("/v1/llm/trace", timeout=30.0)
            assert rt.status_code == 200
            trace_data = rt.json()
            traces = trace_data["traces"]
            print(f"  trace 记录数={trace_data['count']}")
            assert trace_data["count"] >= 3, "三次成功调用应至少留下三条 trace"
            for i, t in enumerate(traces, 1):
                prompt = t["prompt"] or {}
                print(
                    f"  #{i} [{t['status']}] {t['requested_model']} -> {t['model_used']}"
                    + (f" (fallback_from={t['fallback_from']})" if t["fallback_from"] else "")
                    + f" | prompt={prompt.get('name')}@{prompt.get('version')}"
                    + f" | attempts={t['attempts']} retries={t['retries']}"
                    + f" | tokens p/c/t={t['tokens']['prompt']}/{t['tokens']['completion']}"
                    f"/{t['tokens']['total']}"
                    + f" | cost=${t['cost_usd']} | {t['latency_ms']}ms"
                    + (f" | error={t['error_code']}" if t["error_code"] else "")
                )

            first = traces[0]
            assert first["prompt"]["name"] == "code_review"
            assert first["prompt"]["version"] == "1.0.0"
            assert first["tokens"]["total"] > 0 and first["cost_usd"] >= 0
            assert all(t["status"] == "success" for t in traces[:3])

            # 过滤能力顺带验证：按模型过滤应能命中 backup 直连那条。
            rb = client.get("/v1/llm/trace", params={"model": "backup-model"})
            assert rb.status_code == 200 and rb.json()["count"] >= 1

        print("\n[exp08] PASS：三接口真跑成功，trace 完整回答"
              "「哪个模型 / 哪个 Prompt 版本 / 重试几次 / 花多少钱」。")
        return 0
    except AssertionError as exc:
        print(f"\n[exp08] ASSERT-FAIL: {exc}")
        print(f"[exp08] uvicorn 日志末尾（{UVICORN_LOG}）：")
        try:
            print(UVICORN_LOG.read_text(encoding="utf-8")[-2000:])
        except OSError:
            pass
        return 1
    except Exception as exc:  # noqa: BLE001
        print(f"\n[exp08] ERROR: {type(exc).__name__}: {exc}")
        try:
            print(UVICORN_LOG.read_text(encoding="utf-8")[-2000:])
        except OSError:
            pass
        return 1
    finally:
        _stop_server(proc)
        print("[exp08] uvicorn 子进程已关闭。")


if __name__ == "__main__":
    raise SystemExit(main())
