from app.llm.streaming import iter_sse_events


def _collect(chunks):
    return list(iter_sse_events(chunks))


def test_single_complete_event():
    events = _collect([b'event: message\nid: 7\ndata: {"a": 1}\n\n'])

    assert len(events) == 1
    assert events[0].event == "message"
    assert events[0].id == "7"
    assert events[0].data == '{"a": 1}'


def test_half_frame_split_across_chunks():
    chunks = [b"data: hel", b"lo\n", b"\n"]

    events = _collect(chunks)

    assert len(events) == 1
    assert events[0].data == "hello"


def test_multiline_data_is_joined_with_newline():
    events = _collect([b"data: line1\ndata: line2\ndata: line3\n\n"])

    assert len(events) == 1
    assert events[0].data == "line1\nline2\nline3"


def test_comment_lines_are_ignored():
    chunks = [b": ping\n\ndata: real\n\n"]

    events = _collect(chunks)

    assert len(events) == 1
    assert events[0].data == "real"


def test_comment_inside_frame_does_not_break_data():
    events = _collect([b": keep-alive\ndata: payload\n: trailing\n\n"])

    assert len(events) == 1
    assert events[0].data == "payload"


def test_done_terminates_iteration():
    chunks = [b"data: first\n\ndata: [DONE]\n\ndata: ignored\n\n"]

    events = _collect(chunks)

    assert [event.data for event in events] == ["first"]


def test_crlf_frames_are_split_correctly():
    chunks = [b"data: a\r\n\r\ndata: b\r\n\r\n"]

    events = _collect(chunks)

    assert [event.data for event in events] == ["a", "b"]


def test_crlf_split_between_chunks_is_normalized():
    chunks = [b"data: a\r", b"\ndata: b\r", b"\n\r\n"]

    events = _collect(chunks)

    assert len(events) == 1
    assert events[0].data == "a\nb"
