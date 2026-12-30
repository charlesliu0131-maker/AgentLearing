"""SSE 编码器（D02 任务 2，对应讲义 P15）。

只做一件事：把 :class:`~app.llm.events.RunEvent` 编码成符合
``text/event-stream`` 成帧约定的字节。两个函数都是**纯函数**——无 IO、无时钟、
无随机数、不做任何业务解释，因此可以用任意输入做表驱动测试（TC01–TC06）。

帧格式（UTF-8、``\\n`` 行结束、事件以一个空行收尾）::

    id: {seq}
    event: {type}
    data: {event.data 的单行 JSON}
    <空行>

心跳帧固定为 SSE 注释行 ``: heartbeat\\n\\n``。按 SSE 语义，以 ``:`` 开头的
行是注释、不会派发给业务监听器，因此心跳**不产生业务事件、也不占用 seq**。
"""

import json

from app.llm.events import RunEvent

#: 心跳注释帧的唯一字节形态；注释行在 SSE 中不触发 message / 命名事件。
HEARTBEAT_FRAME: bytes = b": heartbeat\n\n"


def encode_sse(event: RunEvent) -> bytes:
    """把一个 :class:`RunEvent` 编码成**一个完整** SSE 事件帧（以空行结尾）。

    设计细节：

    - ``data:`` 行只放业务载荷 ``event.data``（seq/type 已分别落在 ``id:`` 与
      ``event:`` 行；run 维度由订阅路径 ``/runs/{run_id}/events`` 承载）；
    - ``ensure_ascii=False``：中文 / emoji 直接以 UTF-8 字节输出，而不是
      ``\\uXXXX`` 转义，保证中文往返不丢字（TC01）；
    - ``json.dumps`` 会把载荷内部的真实换行 / 引号 / 反斜杠转义成 JSON 转义
      序列（如 ``\\n`` 两个字符），因此 ``data:`` 在物理上始终是**单行**，
      载荷里的换行不会插入真正的空行而提前切断 SSE 帧（TC02/TC03）。
    """
    data_json = json.dumps(event.data, ensure_ascii=False)
    frame = (
        f"id: {event.seq}\n"
        f"event: {event.type}\n"
        f"data: {data_json}\n"
        "\n"
    )
    return frame.encode("utf-8")


def encode_heartbeat() -> bytes:
    """返回固定心跳注释帧 ``b": heartbeat\\n\\n"``（纯函数，常量字节）。"""
    return HEARTBEAT_FRAME
