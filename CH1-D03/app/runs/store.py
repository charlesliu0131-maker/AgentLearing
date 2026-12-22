"""内存 Run Store（D03 任务 2，对应讲义 P19 的四种能力）。

Run Store 支撑四件事：① 断线恢复（``events_after`` 按 seq 补发）
② 事件订阅（``wait_notify`` 闹钟唤醒）③ 任务取消（``request_cancel``
只设信号位）④ 状态查询（``get``）。

本实现是**进程内内存版**：方法形状刻意与未来的 PostgreSQL（事实数据）+
Redis Stream/PubSub（实时通知）保持一致，替换基础设施时上层 Loop / Gateway
不动（P19：先以内存 Run Store 打通事件协议）。

两个关键并发约定
----------------

1. **seq 由 Store 统一分配**：``append`` 在 ``asyncio.Lock`` 内执行
   ``event.seq = len(run.events) + 1``，同一 run 内严格递增、无重号、无洞。
   调用方构造 :class:`RunEvent` 时 seq 传满足 ``ge=1`` 的占位值 ``1`` 即可，
   追加后传入的同一对象会被改写为权威 seq（``append`` 也把它返回）。
2. **通知只是「有新事实了」的可覆盖闹钟**：每 run 一个 ``asyncio.Event``，
   ``set()`` 是幂等的——通知合并/丢失一次都没关系，唤醒后订阅方自己按
   ``after_seq`` 从 Store 拉全量。**不是单槽 Queue，也不是 sleep 轮询**。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from uuid import uuid4

from app.llm.events import RunEvent


class RunStatus(StrEnum):
    """Run 生命周期状态；``completed / failed / cancelled`` 为三个互斥终态。

    终态遵循「谁最后写谁生效」：``finish`` 不拒绝覆盖，由 Loop 保证每条
    结束路径恰好写一次终态。
    """

    CREATED = "created"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


#: 三个终态；Gateway 订阅循环见到终态并补发完残余事件后关闭 SSE。
TERMINAL_STATUSES: frozenset[RunStatus] = frozenset(
    {RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED}
)


@dataclass
class Run:
    """一次后台运行的内存记录（事实数据 + 取消信号位）。

    :param events: 已追加的全部 :class:`RunEvent`，顺序即 seq 顺序
    :param cancel_requested: 取消**信号位**；``request_cancel`` 只置位，
        不在这里写 ``run.cancelled`` 终态（终态由 Loop 观察信号后写入）
    :param finished_at: 进入任一终态的 UTC 时间；非终态为 None
    :param error_code: 失败语义码（如 ``OUTPUT_TRUNCATED`` /
        ``AGENT_LOOP_ERROR``），成功 / 取消时为 None
    :param error: 截断到合理长度的人类可读失败描述
    """

    run_id: str
    status: RunStatus
    events: list[RunEvent]
    cancel_requested: bool = False
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    finished_at: datetime | None = None
    error_code: str | None = None
    error: str | None = None


class RunStore:
    """进程内字典 + 单写锁 + 每 run 闹钟的 Run Store 实现。"""

    def __init__(self) -> None:
        self._runs: dict[str, Run] = {}
        self._alarms: dict[str, asyncio.Event] = {}
        # 单事件循环内临界区虽无 await（天然原子），仍显式加锁：
        # ① 满足「append 加 asyncio.Lock，并发写不重号」的契约；
        # ② 未来替换为 PG 等会在临界区内 await 的实现时，边界已经就位。
        self._write_lock = asyncio.Lock()

    def create(self) -> Run:
        """创建一个 ``created`` 状态的空 Run 并分配 ``run_id``（uuid4 hex）。"""
        run_id = uuid4().hex
        run = Run(run_id=run_id, status=RunStatus.CREATED, events=[])
        self._runs[run_id] = run
        self._alarms[run_id] = asyncio.Event()
        return run

    def get(self, run_id: str) -> Run:
        """按 id 取 Run；未知 ``run_id`` 直接抛 :class:`KeyError`（路由转 404）。"""
        return self._runs[run_id]

    async def append(self, run_id: str, event: RunEvent) -> RunEvent:
        """在锁内分配权威 seq 并追加事件，随后点亮闹钟。

        :returns: 被改写过 ``seq`` 的同一个 ``event`` 对象（调用方可直接读取
            权威 seq；Store 列表里持有的也是它）。
        """
        run = self.get(run_id)  # 未知 run 先抛 KeyError，不进锁
        async with self._write_lock:
            event.seq = len(run.events) + 1
            run.events.append(event)
        self._notify(run_id)
        return event

    def events_after(self, run_id: str, after_seq: int) -> list[RunEvent]:
        """返回 ``seq > after_seq`` 的事件（断线重连补发；``after_seq=0`` 全量）。"""
        run = self.get(run_id)
        return [event for event in run.events if event.seq > after_seq]

    def request_cancel(self, run_id: str) -> None:
        """只设置取消信号位；**不**写终态、**不**动事件列表（P21：202 只是受理）。"""
        run = self.get(run_id)
        run.cancel_requested = True

    async def wait_notify(self, run_id: str) -> None:
        """阻塞到该 run 有新事件 / 状态变化；被唤醒后清闹钟，等待下一次。

        闹钟是「可覆盖」的：等待期间多次 ``set()`` 会合并成一次唤醒，
        不会形成队列堆积；调用方醒来后应按 seq 自行拉取，不依赖唤醒次数。
        """
        alarm = self._alarms[run_id]  # 未知 run 抛 KeyError
        await alarm.wait()
        alarm.clear()

    async def mark_running(self, run_id: str) -> None:
        """Loop 真正开始执行时把状态从 ``created`` 推进到 ``running``。"""
        run = self.get(run_id)
        if run.status is RunStatus.CREATED:
            run.status = RunStatus.RUNNING
        self._notify(run_id)

    async def finish(
        self,
        run_id: str,
        status: RunStatus | str,
        *,
        error_code: str | None = None,
        error: str | None = None,
    ) -> Run:
        """写三个终态之一并盖 ``finished_at`` 时间戳，随后点亮闹钟。

        遵循「终态三选一，谁最后写谁生效」：不拒绝终态覆盖（取消与失败的
        竞争由 Loop 的检查顺序裁决），但 ``status`` 必须是终态，否则
        抛 :class:`ValueError`（防止误把 running 当终态写）。
        """
        if status not in TERMINAL_STATUSES:
            raise ValueError(f"finish() 只接受终态 {sorted(TERMINAL_STATUSES)}，收到 {status!r}")
        run = self.get(run_id)
        async with self._write_lock:
            run.status = RunStatus(status)
            run.finished_at = datetime.now(timezone.utc)
            if error_code is not None:
                run.error_code = error_code
            if error is not None:
                run.error = error
        self._notify(run_id)
        return run

    def _notify(self, run_id: str) -> None:
        """点亮该 run 的闹钟；run 已不存在时静默（正常路径不会发生）。"""
        alarm = self._alarms.get(run_id)
        if alarm is not None:
            alarm.set()
