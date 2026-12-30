"""D02 任务 6 · SSE 协议层测试。

覆盖讲义 P15 的 TC01–TC06 矩阵，外加：
- 心跳注释帧不产生事件、不占 seq；
- close() 残帧丢弃与行数计数；
- CRLF / 多行 data / 未知事件名等协议健壮性；
- RunEvent 的 schema_version 锁与 seq>=0 约束。

全部为纯内存编解码，不发起网络调用。
"""

import json
from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from app.llm.events import RunEvent, make_event
from app.llm.sse import encode_heartbeat, encode_sse
from app.llm.streaming import SSEDecoder, SSEEvent


def _decode_all(raw: bytes, chunk_size: int | None = None) -> list[SSEEvent]:
    """辅助：一次性或按固定字节块喂给解码器，汇总所有完整事件。"""
    decoder = SSEDecoder()
    events: list[SSEEvent] = []
    if chunk_size is None:
        events.extend(decoder.feed(raw))
    else:
        for i in range(0, len(raw), chunk_size):
            events.extend(decoder.feed(raw[i : i + chunk_size]))
    assert decoder.close() == 0
    return events


def test_tc01_chinese_unicode_roundtrip():
    # 含中文 + 4 字节 emoji，验证 UTF-8 往返不丢字。
    event = make_event("run-tc01", 1, "text.delta", {"delta": "你好，西湖！🌊"})
    raw = encode_sse(event)

    # 编码器直接输出 UTF-8 中文，而不是 \uXXXX 转义。
    assert "你好".encode("utf-8") in raw

    frames = _decode_all(raw)
    assert len(frames) == 1
    assert frames[0].seq == 1
    assert frames[0].event == "text.delta"
    assert json.loads(frames[0].data) == {"delta": "你好，西湖！🌊"}

    # 极限拆包：一次只喂 1 字节（emoji 被切成 4 段也必须拼回）。
    one_byte = _decode_all(raw, chunk_size=1)
    assert json.loads(one_byte[0].data)["delta"] == "你好，西湖！🌊"


def test_tc02_newline_escaped_inside_payload():
    tricky = "第一行\n第二行\r\n第三行"
    event = make_event("run-tc02", 3, "text.delta", {"delta": tricky})
    raw = encode_sse(event)

    # 结构帧固定 4 个 LF：id 行 / event 行 / data 行 / 结尾空行。
    # 载荷里的 2 个真实换行必须被 JSON 转义，不能额外产生 LF 切断 SSE 帧。
    assert raw.count(b"\n") == 4
    data_line = next(line for line in raw.split(b"\n") if line.startswith(b"data: "))
    assert b"\\n" in data_line  # JSON 转义序列（反斜杠 + n）

    frames = _decode_all(raw)
    assert len(frames) == 1
    assert json.loads(frames[0].data)["delta"] == tricky


def test_tc03_quotes_and_backslashes_do_not_break_structure():
    tricky = '他说："走 \\ 路"\n路径 C:\\temp\\x'
    event = make_event(
        "run-tc03",
        7,
        "text.delta",
        {"delta": tricky, "quote": '"', "backslash": "\\"},
    )
    raw = encode_sse(event)

    # 引号 / 反斜杠 / 载荷内换行都不能把一帧拆成多帧。
    frames = _decode_all(raw)
    assert len(frames) == 1
    assert frames[0].seq == 7
    assert json.loads(frames[0].data)["delta"] == tricky
    assert json.loads(frames[0].data)["quote"] == '"'

    # 1 字节切分下结构仍然完整。
    assert len(_decode_all(raw, chunk_size=1)) == 1


def test_tc04_empty_delta_does_not_consume_seq():
    """TC04：空字符串 delta 不漂移 seq；心跳夹在中间也不占 seq。

    发布侧纪律：只有非空 delta 才创建并编码 RunEvent、才推进 seq；
    空 delta（"" / None）直接跳过；心跳是注释帧，同样不占业务 seq。
    """
    run_id = "run-tc04"
    seq = 1  # seq 从 1 起（0 是客户端「尚未收到任何事件」的初始游标）
    wire = b""
    for delta in ["你", "", "好", None]:
        if delta is None or delta == "":
            continue  # 空 delta：不产生 RunEvent，seq 不自增
        wire += encode_sse(
            make_event(run_id, seq, "text.delta", {"delta": delta})
        )
        seq += 1
        wire += encode_heartbeat()  # 每个业务事件后夹一个心跳
    wire += encode_heartbeat()

    # 整包解码：业务 seq 必须连续为 [0, 1]，心跳不出现为事件。
    frames = _decode_all(wire)
    assert [f.seq for f in frames] == [1, 2]
    assert [json.loads(f.data)["delta"] for f in frames] == ["你", "好"]
    assert all(f.event == "text.delta" for f in frames)

    # 任意 1 字节切分：seq 依旧不漂移。
    one_byte = _decode_all(wire, chunk_size=1)
    assert [f.seq for f in one_byte] == [1, 2]


def test_tc05_large_payload_over_64kb_single_event():
    big_text = "断桥残雪" * 9000  # 36000 汉字 ≈ 108KB UTF-8，远超 64KB
    event = make_event("run-tc05", 42, "text.delta", {"delta": big_text})
    raw = encode_sse(event)
    assert len(raw) > 64 * 1024

    frames = _decode_all(raw)
    assert len(frames) == 1
    assert frames[0].seq == 42
    assert json.loads(frames[0].data)["delta"] == big_text

    # 大 payload 逐字节喂也能完整恢复（状态机缓冲不能有大小假设）。
    one_byte = _decode_all(raw, chunk_size=1)
    assert len(one_byte) == 1
    assert json.loads(one_byte[0].data)["delta"] == big_text


def _tc06_wire() -> bytes:
    events = [
        make_event("run-tc06", i, "text.delta", {"delta": text})
        for i, text in enumerate(["春风", "Summer 雨", "秋\\月", '冬"雪'], start=1)
    ]
    # 前后各放一个心跳，验证注释帧在多帧流里也不干扰成帧。
    return encode_heartbeat() + b"".join(encode_sse(e) for e in events) + encode_heartbeat()


def _expected_tc06() -> list[tuple[int | None, str, str]]:
    return [
        (e.seq, e.type, json.dumps(e.data, ensure_ascii=False))
        for e in [
            make_event("run-tc06", i, "text.delta", {"delta": text})
            for i, text in enumerate(["春风", "Summer 雨", "秋\\月", '冬"雪'], start=1)
        ]
    ]


def test_tc06_arbitrary_single_byte_split_recovers():
    wire = _tc06_wire()
    expected = _expected_tc06()

    # 整包基线
    whole = SSEDecoder()
    whole_events = whole.feed(wire)
    assert [(f.seq, f.event, f.data) for f in whole_events] == expected
    assert whole.close() == 0

    # 极限拆包：逐字节 feed（拆包到最小粒度）。
    decoder = SSEDecoder()
    got: list[SSEEvent] = []
    for i in range(len(wire)):
        got.extend(decoder.feed(wire[i : i + 1]))
    assert [(f.seq, f.event, f.data) for f in got] == expected
    assert decoder.close() == 0


@pytest.mark.parametrize("chunk_size", [2, 3, 7, 13, 64, 4096])
def test_tc06_various_chunk_sizes(chunk_size):
    # 不同块大小模拟 TCP 拆包 / 粘包的各种到达形态。
    frames = _decode_all(_tc06_wire(), chunk_size=chunk_size)
    assert [(f.seq, f.event, f.data) for f in frames] == _expected_tc06()


def test_heartbeat_frame_is_comment_without_event_or_seq():
    assert encode_heartbeat() == b": heartbeat\n\n"
    decoder = SSEDecoder()
    # 单个心跳、连续两个心跳都不产事件。
    assert decoder.feed(encode_heartbeat()) == []
    assert decoder.feed(encode_heartbeat() + encode_heartbeat()) == []
    assert decoder.close() == 0


def test_close_discards_unterminated_residual_and_counts_lines():
    decoder = SSEDecoder()
    # 三行字段但没有结尾空行：这是一截「残帧」，不能补空行硬解。
    residual = b'id: 9\nevent: text.delta\ndata: {"delta": "half"}'
    assert decoder.feed(residual) == []

    assert decoder.close() == 3  # id / event / data 三行
    # close 后缓冲已清空，重复关闭返回 0。
    assert decoder.close() == 0

    # 复位后仍可正常解码完整帧，残帧没有以任何形式混入。
    frames = decoder.feed(encode_sse(make_event("run-r", 1, "run.started", {})))
    assert len(frames) == 1
    assert frames[0].event == "run.started"


def test_decoder_crlf_and_multiple_data_lines():
    raw = (
        b"id: 5\r\n"
        b"event: note\r\n"
        b"data: line1\r\n"
        b"data: line2\r\n"
        b"\r\n"
    )
    frames = _decode_all(raw)
    assert len(frames) == 1
    assert frames[0].seq == 5
    assert frames[0].event == "note"
    # 多行 data 按 SSE 规范用 \n 拼接。
    assert frames[0].data == "line1\nline2"


def test_decoder_ignores_unknown_fields_and_event_names():
    # retry 等未知字段忽略；未知事件名原样保留（消费端可选择忽略/降级，不崩）。
    raw = b"retry: 5000\nevent: future.event\ndata: {\"ok\": true}\n\n"
    frames = _decode_all(raw)
    assert len(frames) == 1
    assert frames[0].event == "future.event"
    assert json.loads(frames[0].data) == {"ok": True}


def test_run_event_schema_version_locked_and_seq_non_negative():
    event = make_event("r1", 1, "run.started")
    assert event.schema_version == "1"
    assert event.data == {}
    assert isinstance(event.created_at, datetime)
    # make_event 打的是带时区的 UTC 时间。
    assert event.created_at.tzinfo is not None

    # seq 从 1 起：负数与 0 都不允许（Field(ge=1)）。
    for bad_seq in (-1, 0):
        with pytest.raises(ValidationError):
            RunEvent(
                run_id="r1",
                seq=bad_seq,
                type="text.delta",
                created_at=datetime.now(timezone.utc),
            )

    # type 必须是 EventType 八值之一，拼错在构造期即失败。
    with pytest.raises(ValidationError):
        make_event("r1", 0, "not.a.real.event")  # type: ignore[arg-type]
