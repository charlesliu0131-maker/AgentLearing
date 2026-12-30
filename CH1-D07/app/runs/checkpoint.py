"""Checkpoint 6 字段快照（D04 任务 4，对应讲义 P38）。

Checkpoint 保存的是**可恢复状态**，不是把全部历史 messages 再塞回 Prompt
（P38 CORE：Checkpoint 不是历史快照）。六个字段：

1. ``loop_step``       当前 Loop 步骤（如 ``model.stream`` / ``run.completed``）
2. ``completed``       已完成的阶段 / 事实锚点列表
3. ``next_cursor``     下一步位置（流式期间 = 最后分配的事件 seq）
4. ``context_digest``  上下文摘要（messages 的 SHA-256，**不是全文**）
5. ``tool_state``      工具状态（call_id / 是否已发出等；D04 无 Tool Runtime，恒为 ``[]``）
6. ``version``         Checkpoint 结构版本（默认 1）

提供 ``to_json`` / ``from_json`` / ``save`` / ``load`` 四个序列化入口，
``exp/05_partial_save.py`` 在取消终态后把快照落盘成 JSON。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

#: Checkpoint 结构版本；未来字段演进时 +1，from_dict 按版本兼容。
CHECKPOINT_VERSION = 1


def digest_messages(messages: list[dict]) -> str:
    """对 messages 内容计算 SHA-256 摘要（十六进制 64 字符）。

    先做 ``sort_keys`` 的规范 JSON 编码，保证键顺序不同但内容相同的 messages
    得到同一摘要；摘要**不可逆**，不泄露 prompt 原文（P40 精神）。
    """
    canonical = json.dumps(
        messages,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass
class Checkpoint:
    """一次 Run 的可恢复检查点（内存对象 + 可落盘 JSON）。"""

    loop_step: str
    completed: list[str] = field(default_factory=list)
    next_cursor: int = 0
    context_digest: str = ""
    tool_state: list[dict[str, Any]] = field(default_factory=list)
    version: int = CHECKPOINT_VERSION

    def to_dict(self) -> dict[str, Any]:
        """转为普通 dict（深拷贝由 ``dataclasses.asdict`` 保证）。"""
        return asdict(self)

    def to_json(self) -> str:
        """序列化为缩进 2 的 UTF-8 JSON 字符串（中文不转义）。"""
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=2)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Checkpoint:
        """从 dict 恢复；只取已知字段，缺失字段走默认值，多余字段忽略（前向兼容）。"""
        if not isinstance(data, dict):
            raise TypeError(f"Checkpoint.from_dict 期望 dict，收到 {type(data).__name__}")
        known = {
            "loop_step",
            "completed",
            "next_cursor",
            "context_digest",
            "tool_state",
            "version",
        }
        filtered = {key: value for key, value in data.items() if key in known}
        return cls(**filtered)

    @classmethod
    def from_json(cls, text: str) -> Checkpoint:
        """从 JSON 字符串恢复。"""
        return cls.from_dict(json.loads(text))

    def save(self, path: str | Path) -> Path:
        """把快照以 UTF-8 JSON 写入 ``path``（父目录不存在时自动创建），返回实际路径。"""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(self.to_json(), encoding="utf-8")
        return target

    @classmethod
    def load(cls, path: str | Path) -> Checkpoint:
        """从 ``path`` 读取 JSON 并恢复为 :class:`Checkpoint`。"""
        target = Path(path)
        return cls.from_json(target.read_text(encoding="utf-8"))
