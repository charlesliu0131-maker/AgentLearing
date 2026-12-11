"""内存版 Run Store：只记录事实，不做业务判断。

- `run_id + seq` 是事件的唯一定位（P14）：`append` 返回从 1 开始递增的 seq，
  并把它写进事件 dict 的 `seq` 字段；`events_after` 按该游标做补发。
- 状态迁移（何时算 completed / failed / cancelled）由调用方决定，store 只
  如实保存 `status` 和 `cancel_requested`，不替业务下结论。

并发假设
--------
所有方法都是同步的，内部没有任何 `await`。在单个 asyncio 事件循环里，一次
方法调用不会被其他协程打断，因此 `append` 的“算 seq + 追加”天然原子，
**无需 `asyncio.Lock`**。该结论成立的前提：

- 只在事件循环线程内调用（uvicorn 单 worker 的默认用法）；
- 不把同一个 store 交给线程池并发访问——多线程需要自行加锁；
- 多进程不共享内存，持久化归 M9。
"""

from dataclasses import dataclass
from enum import StrEnum
from uuid import uuid4


class RunStatus(StrEnum):
    RUNNING = "running"
    CANCELLING = "cancelling"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"


@dataclass
class Run:
    id: str
    status: RunStatus
    events: list[dict]
    cancel_requested: bool


class RunStore:
    def __init__(self) -> None:
        self._runs: dict[str, Run] = {}

    def create(self) -> Run:
        """新建一个 running 状态的 run（纯事实，不启动任何任务）。"""
        run = Run(
            id=uuid4().hex,
            status=RunStatus.RUNNING,
            events=[],
            cancel_requested=False,
        )
        self._runs[run.id] = run
        return run

    def append(self, run_id: str, event: dict) -> int:
        """追加一条事件，返回它的 seq（从 1 开始）。"""
        run = self._require(run_id)
        seq = len(run.events) + 1
        run.events.append({**event, "seq": seq})
        return seq

    def events_after(self, run_id: str, after_seq: int) -> list[dict]:
        """返回 seq > after_seq 的事件快照（每个 dict 复制一层，隔离外部修改）。"""
        run = self._require(run_id)
        return [dict(event) for event in run.events if event["seq"] > after_seq]

    def request_cancel(self, run_id: str) -> None:
        """记下“已请求取消”这一事实；真正的终止状态由调用方写入。"""
        run = self._require(run_id)
        run.cancel_requested = True
        if run.status is RunStatus.RUNNING:
            run.status = RunStatus.CANCELLING

    def get(self, run_id: str) -> Run | None:
        return self._runs.get(run_id)

    def _require(self, run_id: str) -> Run:
        run = self._runs.get(run_id)
        if run is None:
            raise KeyError(f"unknown run: {run_id}")
        return run
