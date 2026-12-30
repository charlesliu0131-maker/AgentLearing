"""D04 任务 6 · 取消后的部分保存与 Checkpoint 六字段快照（**真跑**真实 DeepSeek）。

题面允许「真跑 uvicorn（或直调 loop）+ 后 cancel」。本脚本选择**同进程直调
AgentLoop + 真实 DeepSeekStreamAdapter**，比 HTTP 更便于直接拿 Store 内存记录
落盘；HTTP / SSE 链路由 tests/test_cancel_state_machine.py 与人工 uvicorn 验收
覆盖。流程：

1. 用 ``Coding/.env`` 的真实 key 构造 :class:`Settings` 与流式 Adapter，
   ``asyncio.create_task`` 启动一次长文 Run（max_tokens=2048，制造取消窗口）；
2. 轮询 Store，直到至少收到 1 个 ``text.delta``（再留 0.6s 积累一小段正文），
   确保取消发生在「已有业务事实」之后，快照里的部分输出非空；
3. ``store.request_cancel`` 发起 CAS 取消，随后复用生产看门狗
   :func:`watch_cancel`（grace=8s）等 Loop 协作收尾；若模型卡住不协作，
   看门狗会强制 ``task.cancel()``，终态 ``run.cancelled`` 的 reason 可能是
   ``watchdog_timeout``（两条路径都符合验收）；
4. 断言终态为 ``cancelled`` 且事件中存在 ``run.cancelled``，把题面要求的
   **6 类观察项**汇总成一个 JSON 快照：已输出全文 / last_seq / Loop 步骤
   （Checkpoint 六字段）/ 工具状态（[] + 中文说明）/ token 用量 / cancelled_at，
   另附 run_id、取消时间戳、reason、force_cancel、耗时与事件计数；
5. 快照同时打印到 stdout 并落盘到 ``exp/05_partial_snapshot.json``。

运行：cd Coding/CH1-D04 && ../.venv/bin/python exp/05_partial_save.py
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))

from app.agent.loop import AgentLoop  # noqa: E402
from app.agent.watchdog import watch_cancel  # noqa: E402
from app.config import Settings  # noqa: E402
from app.llm.adapter import DeepSeekStreamAdapter  # noqa: E402
from app.runs.store import RunStatus, RunStore  # noqa: E402

# 长文 prompt：刻意要求长输出，保证取消时模型仍在持续吐 text.delta。
PROMPT = (
    "请写一篇约八百字的中文科普短文，主题是「深海热泉生态系统为什么不依赖阳光」，"
    "要求分四个自然段，先讲热泉的发现，再讲化能合成细菌、管状蠕虫与共生关系，"
    "最后讲对生命起源研究的启发。直接输出文章正文，不要列提纲。"
)
MAX_TOKENS = 2048
# 等到首个 text.delta 的最长时间（deepseek-flash 默认先思考，TTFT 可能约 1-3s）。
FIRST_DELTA_TIMEOUT_S = 90.0
# 首个 delta 后再积累多久的正文，让「部分保存」更有内容。
ACCUMULATE_S = 0.6
# 看门狗宽限：真实模型在持续出 delta，正常应在亚秒级协作取消；8s 仅作兜底。
WATCHDOG_GRACE_S = 8.0
# 整个收尾（含看门狗强制路径）的硬超时。
FINISH_TIMEOUT_S = 30.0

SNAPSHOT_PATH = Path(__file__).resolve().parent / "05_partial_snapshot.json"


def _event_counts(record) -> dict[str, int]:
    counts: dict[str, int] = {}
    for event in record.events:
        counts[event.type] = counts.get(event.type, 0) + 1
    return counts


async def _run() -> dict:
    settings = Settings()  # 显式不传 key：从共享 Coding/.env 读取（脚本不打印密钥）
    store = RunStore()
    messages = [{"role": "user", "content": PROMPT}]
    run = store.create()
    run_id = run.run_id

    model = DeepSeekStreamAdapter(settings)
    agent_loop = AgentLoop(model, store)
    task = asyncio.create_task(
        agent_loop.run(run_id, messages, max_tokens=MAX_TOKENS)
    )

    started_perf = time.perf_counter()
    loop = asyncio.get_running_loop()

    # 1) 等待首个 text.delta —— 取消窗口必须建立在「已有部分正文」之上。
    deadline = loop.time() + FIRST_DELTA_TIMEOUT_S
    first_delta_at: float | None = None
    while True:
        if task.done():
            # 任务提前结束（通常是真实 API 报错）：带出服务端记录便于定位。
            record = store.get(run_id)
            raise RuntimeError(
                f"Run 在取消前已结束：status={record.status} "
                f"error_code={record.error_code} error={record.error}"
            )
        record = store.get(run_id)
        if any(e.type == "text.delta" for e in record.events):
            first_delta_at = time.perf_counter() - started_perf
            break
        if loop.time() > deadline:
            raise TimeoutError("等待首个 text.delta 超时（真实 API / 网络异常？）")
        await asyncio.sleep(0.05)

    # 2) 再积累一小段正文。
    await asyncio.sleep(ACCUMULATE_S)

    # 3) CAS 取消 + 看门狗升级（与 routes.cancel_run 启动的是同一个看门狗）。
    cancel_perf = time.perf_counter()
    changed = store.request_cancel(run_id)
    assert changed is True, "running 状态下首次 request_cancel 必须 CAS 成功"
    assert store.get(run_id).status is RunStatus.CANCELLING

    watchdog_outcome = await asyncio.wait_for(
        watch_cancel(store, run_id, task, grace=WATCHDOG_GRACE_S),
        timeout=FINISH_TIMEOUT_S,
    )
    total_ms = round((time.perf_counter() - started_perf) * 1000, 1)
    cancel_to_terminal_ms = round((time.perf_counter() - cancel_perf) * 1000, 1)

    # 4) 终态与事件断言。
    record = store.get(run_id)
    assert task.done(), "看门狗返回后 Loop task 必须已结束"
    assert record.status is RunStatus.CANCELLED, (
        f"期望 cancelled 终态，实际 {record.status}"
    )
    cancelled_events = [e for e in record.events if e.type == "run.cancelled"]
    assert len(cancelled_events) == 1, "必须恰好有一条 run.cancelled 事件"
    cancelled_event = cancelled_events[0]

    assembled = "".join(
        e.data.get("delta", "") for e in record.events if e.type == "text.delta"
    )
    delta_count = sum(1 for e in record.events if e.type == "text.delta")
    assert assembled.strip(), "取消时应已积累非空的部分正文"

    checkpoint = record.checkpoint
    assert checkpoint is not None, "Loop 必须在 run 上挂 Checkpoint"

    snapshot = {
        # —— 运行标识与时间 ——
        "run_id": run_id,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "prompt_chars": len(PROMPT),
        "max_tokens": MAX_TOKENS,
        # —— 题面观察项 1：已输出全文（取消前的部分正文，按 seq 拼接）——
        "partial_output": {
            "text": assembled,
            "chars": len(assembled),
            "text_delta_events": delta_count,
        },
        # —— 题面观察项 2：last_seq（最后一条 RunEvent 的权威 seq）——
        "last_seq": record.events[-1].seq,
        "event_counts": _event_counts(record),
        # —— 题面观察项 3：Loop 步骤 + Checkpoint 六字段 ——
        "checkpoint": checkpoint.to_dict(),
        "loop_step": checkpoint.loop_step,
        "completed_stages": checkpoint.completed,
        "next_cursor": checkpoint.next_cursor,
        "context_digest": checkpoint.context_digest,
        "context_digest_note": "messages 规范 JSON 的 SHA-256，只存摘要不存 prompt 全文",
        # —— 题面观察项 4：工具状态（D04 无 Tool Runtime，恒为 []）——
        "tool_state": checkpoint.tool_state,
        "tool_state_note": (
            "D04 未实现 Tool Runtime / 工具层取消，tool_state 恒为空列表 []；"
            "工具调用状态（call_id、是否已发出、副作用）留待 M2 工具运行时扩展。"
        ),
        # —— 题面观察项 5：token 用量（取消可能发生在 usage 末帧之前，如实可为 null）——
        "token_usage": record.usage,
        # —— 题面观察项 6：cancelled_at（终态时间戳）——
        "cancel": {
            "cancel_requested_at": (
                record.cancel_requested_at.isoformat()
                if record.cancel_requested_at
                else None
            ),
            "cancelled_at": (
                record.finished_at.isoformat() if record.finished_at else None
            ),
            "cancelled_event_data": cancelled_event.data,
            "reason": cancelled_event.data.get("reason"),
            "force_cancel": record.force_cancel,
            "watchdog_outcome": watchdog_outcome,
        },
        # —— 耗时取证 ——
        "timing_ms": {
            "first_text_delta_ms": (
                round(first_delta_at * 1000, 1) if first_delta_at is not None else None
            ),
            "cancel_to_terminal_ms": cancel_to_terminal_ms,
            "total_ms": total_ms,
            "watchdog_grace_s": WATCHDOG_GRACE_S,
        },
    }

    SNAPSHOT_PATH.write_text(
        json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    print("== exp/05 取消后部分保存快照（真实 DeepSeek 真跑） ==")
    print(json.dumps(snapshot, ensure_ascii=False, indent=2))
    print("-" * 72)
    print(f"快照已落盘：{SNAPSHOT_PATH}")

    # 硬断言：六字段齐全、取消事实齐全。
    cp_dict = snapshot["checkpoint"]
    assert list(cp_dict.keys()) == [
        "loop_step",
        "completed",
        "next_cursor",
        "context_digest",
        "tool_state",
        "version",
    ]
    assert cp_dict["version"] == 1
    assert len(cp_dict["context_digest"]) == 64
    assert snapshot["last_seq"] == cancelled_event.seq
    assert snapshot["cancel"]["cancelled_at"] is not None
    return snapshot


def main() -> int:
    try:
        asyncio.run(_run())
    except Exception as exc:  # noqa: BLE001 - exp 脚本需要非零退出 + 清晰取证
        print(f"exp/05 失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print("\n断言通过：CAS cancelling 中间态 -> run.cancelled 终态；"
          "部分正文 / last_seq / Checkpoint 六字段 / tool_state=[] / "
          "token 用量 / cancelled_at 均已落盘 JSON。")
    return 0


if __name__ == "__main__":
    sys.exit(main())

# 结论1（2026-12-22 按验收命令真跑，run_id=581fab57bf614c6c9685963ae7c64244；
#   每次真跑的 run_id / 字数 / 耗时会波动）：63 个 text.delta 拼出 87 字部分
#   正文，last_seq=65（started=1 + delta 2..64 + cancelled=65），
#   run.cancelled.data={"reason": "cancel_requested"}，checkpoint 六字段齐全
#   （loop_step=cancelled、completed=[run.started, model.stream, run.cancelled]、
#   next_cursor=65、context_digest=7077c75c...85967 为 64 位 SHA-256、
#   tool_state=[]、version=1）；同一 prompt 多次运行 context_digest 恒定。
#   token_usage=null——取消早于供应商末尾 usage 帧，脚本如实落 null 而不伪造账单。
# 结论2（同次真跑）：首个 text.delta 耗时 4822.7ms（deepseek-flash 先思考），
#   request_cancel -> 终态仅 6.2ms，看门狗结局 cooperative（force_cancel=null，
#   8s 宽限未触发），总耗时 5430.9ms；快照落盘 exp/05_partial_snapshot.json。
#   另经真实 uvicorn+TCP 验证（run_id=6100a157...）：思考窗内取消，高频 GET
#   抓到状态序列 cancelling -> cancelled，终态后再 cancel 得 409，未知 id 得 404，
#   终态后 GET events 补发的 SSE 含 event: run.cancelled 帧。
