"""SSE 增量解码器状态机（D02 任务 3，对应讲义 P9/P10）。

协议层职责**只**做「字节 → 成帧 → SSEEvent」，不解释 JSON 业务、不处理重试：

- **增量 UTF-8 解码**：用 :func:`codecs.getincrementaldecoder` 缓存没凑齐的
  多字节字符，一个汉字（3 字节）甚至一个 emoji（4 字节）被切到任意两次
  ``feed()`` 都能拼回（TC06 的字节级切分）；
- **空行分帧**：``\\n\\n`` 是一帧结束，兼容 ``\\r\\n\\r\\n`` 与混合换行；
  一次 ``feed`` 可含多帧（粘包），一帧也可拆到多次 ``feed``（拆包）；
- **注释 / 心跳**：以 ``:`` 开头的行（如 ``: heartbeat``）直接忽略，**不产生
  SSEEvent、不占 seq**；
- **多行 data**：同一帧内多个 ``data:`` 行按 SSE 规范用 ``\\n`` 拼接；
- **残帧处理**：:meth:`SSEDecoder.close` 时缓冲里仍没有等到空行收尾的内容
  直接丢弃并返回其物理行数，**不补空行硬解**半截 JSON。
"""

from __future__ import annotations

import codecs
import re
from dataclasses import dataclass

# 帧分隔：两个连续行结束（兼容 \n\n、\r\n\r\n、\r\n\n、\n\r\n）。
_FRAME_SEP_RE = re.compile(r"\r?\n\r?\n")
# 帧内切行：兼容 \r\n / \n / \r。
_LINE_SPLIT_RE = re.compile(r"\r?\n|\r")


@dataclass(frozen=True)
class SSEEvent:
    """解码后的一个 SSE 帧（协议形状，**不是**业务 RunEvent）。

    - ``seq`` 来自 ``id:`` 行，解析失败或供应商没发 id 时为 None；
    - ``event`` 来自 ``event:`` 行，缺省为空字符串（供应商原始流通常只有 data）；
    - ``data`` 是一帧内所有 ``data:`` 行按 ``\\n`` 拼接后的原始字符串（通常是 JSON）。
    """

    seq: int | None
    event: str
    data: str


class SSEDecoder:
    """有状态的增量 SSE 解码器；一个流对应一个实例。

    用法::

        decoder = SSEDecoder()
        for chunk in response.iter_bytes():       # 或 async for
            for event in decoder.feed(chunk):
                handle(event)
        dropped = decoder.close()                 # 流结束，丢弃残帧并计数
    """

    def __init__(self) -> None:
        # errors="strict"：非法 UTF-8 序列直接抛 UnicodeDecodeError，不静默替换；
        # 增量解码器会自己持有「尚未凑齐一个字符」的尾部字节。
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="strict")
        # 已解码成 str、但还没遇到帧分隔符的残余文本（每次 feed 末尾压缩，
        # 只保留最后一个分隔符之后的部分，因此缓冲长度约等于一个未完成帧）。
        self._buffer = ""
        # 下一次 feed 做正则搜索的起始位置。上一次 feed 已确认该位置之前不
        # 存在完整分隔符；保留末尾少量重叠即可覆盖跨 feed 边界的 \r\n\r\n。
        self._scan_from = 0

    def feed(self, raw: bytes) -> list[SSEEvent]:
        """喂入任意长度的原始字节，返回本次**新完整成帧**的事件列表（可能为空）。

        复杂度为 O(本次新增字节 + 本次产出帧)：不会因为一个大帧被切成几万次
        小块而反复从头重扫整个缓冲（低延迟转发路径上的关键实现纪律）。
        """
        old_len = len(self._buffer)
        if raw:
            self._buffer += self._decoder.decode(raw)

        events: list[SSEEvent] = []
        # 帧文本永远从上一个分隔符结尾（首次为缓冲起点 0）切到本次匹配起点。
        frame_start = 0
        # 新分隔符必然包含至少一个新追加字符；最长分隔符 \r\n\r\n 只有 4 个
        # 字符，其起点距旧缓冲末尾不会超过 3，故从 old_len-3 附近搜起即可。
        cursor = min(self._scan_from, old_len)
        while True:
            match = _FRAME_SEP_RE.search(self._buffer, cursor)
            if match is None:
                break
            frame_text = self._buffer[frame_start:match.start()]
            event = self._parse_frame(frame_text)
            if event is not None:
                events.append(event)
            frame_start = match.end()
            cursor = match.end()

        # 已完整消费的帧移出缓冲；frame_start 之后是尚未成帧的尾部。
        self._buffer = self._buffer[frame_start:]
        # 最长帧分隔符为 4 字符，留末尾 3 字符重叠，防止分隔符被拆在两次 feed
        # 边界（如旧尾 "\r\n\r" + 新头 "\n"）时漏检。
        self._scan_from = max(0, len(self._buffer) - 3)
        return events

    def close(self) -> int:
        """宣告流结束：丢弃未以空行收尾的残帧，返回残帧中的非空物理行数。

        计数口径：把残余文本按换行切开，``strip()`` 后非空的行都计入（字段行、
        半截 data、注释行都算残帧行）。没有残帧返回 0。调用后缓冲与增量解码器
        复位，重复调用安全（第二次必然返回 0）。
        """
        residual = self._buffer
        dropped = 0
        if residual.strip():
            dropped = sum(
                1 for line in _LINE_SPLIT_RE.split(residual) if line.strip()
            )
        self._buffer = ""
        self._scan_from = 0
        # 丢弃增量解码器内部可能缓存的半个多字节字符，完成整体复位。
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="strict")
        return dropped

    @staticmethod
    def _parse_frame(frame: str) -> SSEEvent | None:
        """把一个已去掉尾部空行的帧文本解析成 :class:`SSEEvent`。

        纯函数式静态方法：注释帧 / 空帧返回 None；未知字段（如 ``retry:``）忽略；
        ``id:`` 不是整数时保守置 None，不让一帧坏 id 炸掉整条流。
        """
        data_lines: list[str] = []
        event_name = ""
        seq: int | None = None
        recognized = False

        for line in _LINE_SPLIT_RE.split(frame):
            if not line:
                continue
            if line.startswith(":"):
                # SSE 注释 / 心跳（例如 ": heartbeat"）：不产生事件。
                continue

            if ":" in line:
                field, _, raw_value = line.partition(":")
                # SSE 规范：冒号后若**恰好**有一个空格，吃掉这一个前导空格。
                value = raw_value[1:] if raw_value.startswith(" ") else raw_value
            else:
                # 没有冒号的字段行，按「字段名 + 空值」处理。
                field, value = line, ""

            if field == "data":
                data_lines.append(value)
                recognized = True
            elif field == "event":
                event_name = value
                recognized = True
            elif field == "id":
                try:
                    seq = int(value)
                except (TypeError, ValueError):
                    seq = None
                recognized = True
            # 其它字段（retry 等）：协议层不认识也不报错，忽略即可。

        if not recognized:
            # 纯注释帧（心跳）或纯空帧：不产生 SSEEvent。
            return None
        return SSEEvent(seq=seq, event=event_name, data="\n".join(data_lines))
