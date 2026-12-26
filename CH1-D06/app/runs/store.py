"""内存 Run Store（D03 任务 2 建立，D04 任务 2 升级取消状态机）。

Run Store 支撑四件事：① 断线恢复（``events_after`` 按 seq 补发）
② 事件订阅（``wait_notify`` 闹钟唤醒）③ 任务取消（``request_cancel``
在 D04 改为 **CAS 状态推进**：``created/running → cancelling``，重复请求幂等，
终态拒绝）④ 状态查询（``get``）。

D04 新增的 Run 元数据：``cancel_requested_at``（首次受理取消的 UTC 时间）、
``usage``（token 账单，终态时从模型事件汇总到 Run）、``checkpoint``
（六字段可恢复检查点，见 :mod:`app.runs.checkpoint`）、``force_cancel``
（看门狗强制取消的原因与实际等待秒数）。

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
from app.runs.checkpoint import Checkpoint


class RunStatus(StrEnum):
    """Run 生命周期状态；``completed / failed / cancelled`` 为三个互斥终态。

    D04 在 ``running`` 与终态之间加入非终态中间态 :attr:`CANCELLING`：
    取消请求已被 CAS 受理（信号位 + 时间戳已落），但 Loop 尚未在检查点写完
    ``run.cancelled`` 终态。

    终态遵循「谁最后写谁生效」：``finish`` 不拒绝覆盖，由 Loop 保证每条
    结束路径恰好写一次终态。
    """

    CREATED = "created"
    RUNNING = "running"
    CANCELLING = "cancelling"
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
    :param cancel_requested: 取消**信号位**；CAS 受理后置 True，
        不在这里写 ``run.cancelled`` 终态（终态由 Loop 观察信号后写入）
    :param cancel_requested_at: 首次受理取消（CAS 成功）的 UTC 时间；
        重复取消幂等、终态拒绝时都**不**覆盖它
    :param finished_at: 进入任一终态的 UTC 时间；非终态为 None
    :param error_code: 失败语义码（如 ``UPSTREAM_AUTH`` /
        ``OUTPUT_TRUNCATED`` / ``AGENT_LOOP_ERROR``），成功 / 取消时为 None
    :param error: 截断到合理长度的**服务端**失败描述（可能含供应商状态码 /
        异常类型），只通过 GET 受控字段暴露，绝不进 ``run.failed`` 事件 data
    :param usage: 模型 token 账单 dict（从 ``usage`` 模型事件汇总），随终态保留
    :param checkpoint: D04 六字段可恢复检查点，由 Loop 在关键点更新
    :param force_cancel: 看门狗强制取消登记 ``{"reason", "wait_seconds"}``；
        协作取消路径恒为 None
    """

    run_id: str
    status: RunStatus
    events: list[RunEvent]
    cancel_requested: bool = False
    cancel_requested_at: datetime | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    finished_at: datetime | None = None
    error_code: str | None = None
    error: str | None = None
    usage: dict | None = None
    checkpoint: Checkpoint | None = None
    force_cancel: dict | None = None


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

    def request_cancel(self, run_id: str) -> bool:
        """CAS 方式受理取消（D04 任务 2，讲义 P31 状态机）。

        状态推进规则（同步临界区，单事件循环内天然原子）：

        - ``created`` / ``running`` → 置信号位、记 ``cancel_requested_at``、
          状态推进到 :attr:`RunStatus.CANCELLING`、点亮闹钟，返回 ``True``；
        - 已是 ``cancelling`` → **幂等**：返回 ``False``，不覆盖首次时间戳、
          不重复推进（路由据此避免启动多个看门狗）；
        - 已在三个终态（``completed/failed/cancelled``）→ **拒绝**：
          返回 ``False`` 且不改任何字段（路由据此回 409）；
        - 未知 ``run_id`` → 由 :meth:`get` 抛 :class:`KeyError`（路由转 404）。

        本方法仍然**不写** ``run.cancelled`` 事件 / 终态——那是 Loop 在取消
        检查点观察信号后生产的事实；``cancelling`` 只是「取消已受理、进行中」
        的可见中间态（S1）。
        """
        run = self.get(run_id)
        if run.status in (RunStatus.CREATED, RunStatus.RUNNING):
            run.cancel_requested = True
            run.cancel_requested_at = datetime.now(timezone.utc)
            run.status = RunStatus.CANCELLING
            self._notify(run_id)
            return True
        # CANCELLING 重复请求 / 终态拒绝：字段原样保留，CAS 未发生。
        return False

    def mark_force_cancel(
        self,
        run_id: str,
        *,
        reason: str = "watchdog_timeout",
        waited_seconds: float,
    ) -> None:
        """看门狗在强制 ``task.cancel()`` 前登记强制取消的原因与实际等待秒数。

        Loop 的 ``CancelledError`` 分支读取该登记，把 ``reason`` /
        ``wait_seconds`` 透传进 ``run.cancelled`` 事件 data；看门狗自身不写
        业务事件，守住「Loop 是唯一业务事实生产者」的边界。
        """
        run = self.get(run_id)
        run.force_cancel = {
            "reason": reason,
            "wait_seconds": round(float(waited_seconds), 3),
        }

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
