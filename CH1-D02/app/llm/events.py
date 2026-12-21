"""RunEvent 事件协议（D02 任务 1，对应讲义 P14）。

这是「平台内部」的统一事件信封：无论上游供应商是 DeepSeek 还是以后的其它
模型，穿过 Adapter 边界后都归一成 ``RunEvent``，再交给 SSE 编码 / 事件存储 /
Web 转发，下游不直接依赖任何厂商的原始 chunk 字段。

设计要点：

- ``schema_version`` 锁死字面量 ``"1"``：协议演进时，老消费端遇到未知
  ``type`` / 更高版本应忽略或降级，而不是让进程崩溃；
- ``seq`` **从 1 开始**且 ``Field(ge=1)``（2026-12-20 定版；Last-Event-ID /
  ``after_seq`` 语义：客户端带已收到的最大 seq，服务端补发 ``seq > after_seq``）：
  它是单条 run 内的稳定位置，SSE 的 ``id:`` 行与断线重连都以它为准；
- ``created_at`` 只在 :func:`make_event` 生产侧打 UTC 时间戳，数据模型本身
  不主动调时钟，便于测试构造固定时间。
"""

from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, Field

EventType = Literal[
    "run.started",
    "text.delta",
    "tool.started",
    "tool.completed",
    "run.retrying",
    "run.completed",
    "run.failed",
    "run.cancelled",
]

#: 当前事件协议版本；RunEvent.schema_version 只接受这一个值。
SCHEMA_VERSION = "1"


class RunEvent(BaseModel):
    """所有运行时事件的统一信封（schema_version=1）。"""

    schema_version: Literal["1"] = "1"
    run_id: str
    seq: int = Field(ge=1)  # 从 1 起；0 表示「还没有收到任何事件」的初始游标
    type: EventType
    created_at: datetime
    data: dict[str, Any] = Field(default_factory=dict)


def make_event(
    run_id: str,
    seq: int,
    type: EventType,
    data: dict | None = None,
) -> RunEvent:
    """构造一个带 UTC 时间戳的 :class:`RunEvent`（事件生产侧统一入口）。

    ``data`` 为 None 时落为空 dict（Pydantic 也有 default_factory，这里显式
    归一，避免调用方拿到 None）。
    """
    return RunEvent(
        run_id=run_id,
        seq=seq,
        type=type,
        created_at=datetime.now(timezone.utc),
        data=data or {},
    )
