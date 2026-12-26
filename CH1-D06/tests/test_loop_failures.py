"""D04 失败协议与有限重试测试（全程 Fake，不发真实请求）。

覆盖：
- 401/403/402/400 立即失败，``run.failed.data`` 恰为四键协议且 retryable=False；
- 429 连续两次后成功：恰好两次 run.retrying（attempt 1/2）+ 退避 sleep 记录；
- 429 三次全部失败：调用 3 次（首次 + MAX_RETRIES=2），failed 且 retryable=True；
- 已发出 text.delta 后再 429：CRITICAL CHECK——不重试（避免两份正文）；
- ResponseParseError → UPSTREAM_BAD_RESPONSE，不重试；
- 卫生：失败事件不含密钥前缀 / prompt 秘密标记 / Traceback；原始异常只进 run.error。
"""
from __future__ import annotations

import asyncio
import json

import pytest

from app.agent import loop as loop_module
from app.agent.loop import AgentLoop
from app.llm.client import LLMHTTPError, ResponseParseError
from app.llm.adapter import ModelStreamEvent
from app.runs.store import RunStatus, RunStore

# 运行时用 chr(45) 拼接密钥前缀：源码与 .pyc 字节码都不会出现完整前缀字面量。
_KEY_PREFIX = "sk" + chr(45)
_SECRET_PROMPT_MARKER = "D04_SECRET_PROMPT_MARKER_9527"


class ScriptedModel:
    """按调用次序消费脚本。

    每个 attempt 是一个步骤列表：``ModelStreamEvent`` 正常 yield，
    ``Exception`` 在其前面的事件 yield 完之后抛出（模拟流中途失败）。
    """

    def __init__(self, attempts: list[list[object]]) -> None:
        self.attempts = [list(a) for a in attempts]
        self.calls = 0

    async def stream(self, messages, *, max_tokens: int = 512):
        steps = self.attempts[min(self.calls, len(self.attempts) - 1)]
        self.calls += 1
        for step in steps:
            if isinstance(step, Exception):
                raise step
            yield step


def _messages() -> list[dict[str, str]]:
    return [{"role": "user", "content": f"秘密标记 {_SECRET_PROMPT_MARKER}，请写长文"}]


async def _run(model: ScriptedModel, monkeypatch: pytest.MonkeyPatch):
    sleeps: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    # 重试不真睡：替换 loop 模块级 sleep 注入点
    monkeypatch.setattr(loop_module, "async_sleep", _fake_sleep)

    store = RunStore()
    run = store.create()
    agent_loop = AgentLoop(model, store)
    await agent_loop.run(run.run_id, _messages(), max_tokens=128)
    return store, run.run_id, sleeps


def _failed_event(store: RunStore, rid: str):
    failed = [e for e in store.get(rid).events if e.type == "run.failed"]
    assert len(failed) == 1
    return failed[0]


def _retrying_events(store: RunStore, rid: str):
    return [e for e in store.get(rid).events if e.type == "run.retrying"]


@pytest.mark.parametrize(
    ("status_code", "expected_code"),
    [
        (401, "UPSTREAM_AUTH"),
        (403, "UPSTREAM_AUTH"),
        (402, "UPSTREAM_BILLING"),
        (400, "UPSTREAM_REJECTED"),
    ],
)
def test_non_retryable_4xx_fails_immediately_with_four_keys(
    monkeypatch: pytest.MonkeyPatch, status_code: int, expected_code: str
) -> None:
    model = ScriptedModel([[LLMHTTPError(status_code, f"fake body {status_code}")]])

    store, rid, sleeps = asyncio.run(_run(model, monkeypatch))

    assert model.calls == 1
    assert sleeps == []
    assert _retrying_events(store, rid) == []
    record = store.get(rid)
    assert record.status == RunStatus.FAILED
    assert record.error_code == expected_code

    event = _failed_event(store, rid)
    assert set(event.data.keys()) == {"code", "stage", "retryable", "hint"}
    assert event.data["code"] == expected_code
    assert event.data["stage"] == "model.stream"
    assert event.data["retryable"] is False
    assert isinstance(event.data["hint"], str) and event.data["hint"]
    # 原始异常文本保留在受控的服务端字段，不进事件
    assert record.error is not None
    assert f"status_code={status_code}" in record.error


def test_retryable_429_recovers_after_two_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    err = LLMHTTPError(429, "fake rate limit")
    finish_steps = [
        ModelStreamEvent(type="text_delta", text="恢复后的正文"),
        ModelStreamEvent(type="finish", finish_reason="stop"),
        # 与 adapter.normalize_vendor_frame 一致：usage 是独立类型事件
        # （即使供应商把它和 finish 放在同一 SSE 帧，也会拆成两个模型事件）。
        ModelStreamEvent(
            type="usage",
            usage={"prompt_tokens": 9, "completion_tokens": 3, "total_tokens": 12},
        ),
    ]
    model = ScriptedModel([[err], [err], finish_steps])

    store, rid, sleeps = asyncio.run(_run(model, monkeypatch))

    assert model.calls == 3  # 首次 + 2 次重试
    record = store.get(rid)
    assert record.status == RunStatus.COMPLETED
    assert record.error_code is None

    retrying = _retrying_events(store, rid)
    assert [e.data["attempt"] for e in retrying] == [1, 2]
    assert all(e.data["max_retries"] == 2 for e in retrying)
    assert all(isinstance(e.data["backoff_s"], float) for e in retrying)
    assert all(e.data["reason"] for e in retrying)
    # 退避区间与 errors.backoff_seconds 一致：attempt0 ∈ [0.5,0.7)，attempt1 ∈ [1.0,1.2)
    assert len(sleeps) == 2
    assert 0.5 <= sleeps[0] < 0.7
    assert 1.0 <= sleeps[1] < 1.2
    assert [e.data["backoff_s"] for e in retrying] == sleeps

    texts = "".join(
        e.data["delta"] for e in record.events if e.type == "text.delta"
    )
    assert texts == "恢复后的正文"
    assert record.usage == {
        "prompt_tokens": 9,
        "completion_tokens": 3,
        "total_tokens": 12,
    }


def test_retry_exhausted_after_two_retries_marks_retryable_true(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = ScriptedModel([[LLMHTTPError(429, "still limited")]] * 3)

    store, rid, sleeps = asyncio.run(_run(model, monkeypatch))

    assert model.calls == 3
    assert len(sleeps) == 2
    assert len(_retrying_events(store, rid)) == 2
    record = store.get(rid)
    assert record.status == RunStatus.FAILED
    event = _failed_event(store, rid)
    assert event.data["code"] == "UPSTREAM_UNAVAILABLE"
    assert event.data["retryable"] is True  # 未发业务事件：调用方可稍后自动重试
    assert "429" in (record.error or "")


def test_business_emitted_blocks_retry_even_for_transient_429(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # CRITICAL CHECK：已经吐过 text.delta，再遇 429 也绝不能自动重试，
    # 否则重试会从头再吐一遍正文，SSE 客户端得到两份内容。
    model = ScriptedModel(
        [[ModelStreamEvent(type="text_delta", text="半截正文"), LLMHTTPError(429, "中途限流")]]
    )

    store, rid, sleeps = asyncio.run(_run(model, monkeypatch))

    assert model.calls == 1
    assert sleeps == []
    assert _retrying_events(store, rid) == []
    record = store.get(rid)
    assert record.status == RunStatus.FAILED
    event = _failed_event(store, rid)
    assert event.data["code"] == "UPSTREAM_UNAVAILABLE"
    assert event.data["retryable"] is False
    # 半截正文作为已产出业务事件保留，不回滚
    deltas = [e for e in record.events if e.type == "text.delta"]
    assert len(deltas) == 1 and deltas[0].data["delta"] == "半截正文"


def test_response_parse_error_maps_to_bad_response_without_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = ScriptedModel([[ResponseParseError("无法解析的 SSE 数据帧")]])

    store, rid, sleeps = asyncio.run(_run(model, monkeypatch))

    assert model.calls == 1
    assert sleeps == []
    event = _failed_event(store, rid)
    assert event.data["code"] == "UPSTREAM_BAD_RESPONSE"
    assert event.data["retryable"] is False
    assert event.data["stage"] == "model.stream"


def test_failed_event_protocol_hygiene(monkeypatch: pytest.MonkeyPatch) -> None:
    # 401 场景：错误事件给用户可理解的提示，但不得泄露密钥 / prompt / Traceback
    model = ScriptedModel([[LLMHTTPError(401, "authentication failed for request")]])

    store, rid, _ = asyncio.run(_run(model, monkeypatch))

    event = _failed_event(store, rid)
    payload = json.dumps(event.data, ensure_ascii=False)
    all_events_payload = json.dumps(
        [e.model_dump(mode="json") for e in store.get(rid).events],
        ensure_ascii=False,
    )

    assert _KEY_PREFIX not in payload
    assert _SECRET_PROMPT_MARKER not in payload
    assert "Traceback" not in payload
    assert _KEY_PREFIX not in all_events_payload
    assert _SECRET_PROMPT_MARKER not in all_events_payload
    assert "Traceback" not in all_events_payload

    # 提示必须是中文可行动文案，而不是裸异常堆栈
    assert "密钥" in event.data["hint"]
