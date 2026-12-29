"""D06 LLM Gateway 测试（全 mock，不发真实网络请求；要求 ≥12 条，本文件 18 条）。

覆盖验收块三条不变量与留痕要求：

- 不变量 1：合法 JSON 但不符业务 Schema → ``schema_validation_failed``，不返回结果；
- 不变量 2：流式**首块发出后**失败 → 直接失败，禁止切备用模型重写；
  另一侧：**首块之前**失败 → 同模型显式重试耗尽后可切备用并成功；
- 不变量 3：主备走同一 Provider 协议（同一个 EnvProvider / complete+stream 契约，
  本文件用同一套 FakeProvider 模拟），trace 把 requested_model 与 model_used 分开；
- 显式重试复用 D01 ``classify``（ConnectError→RETRY，401→GIVE_UP），同模型 ≤2 次；
- 模板必须显式版本、缺变量报错且列出变量名；
- 成功与失败调用都能在内存 trace 表查到（模型 / Prompt 版本 / 重试 / 成本）；
- HTTP 入口：stream+schema 冲突 422、Message 未声明字段 422、/chat + /trace 联通。

异步测试沿用本仓库既有约定：同步 ``def test_*`` 内 ``asyncio.run(...)``，
不引入 pytest-asyncio。
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from httpx import ASGITransport
from pydantic import ValidationError

from app.gateway import llm_routes
from app.gateway.llm_schemas import ChatRequest, GatewayError, Message
from app.llm.client import LLMHTTPError
from app.llm.gateway import LLMGateway, TraceStore
from app.llm.models import ProviderResult
from app.main import app
from app.prompts import library


# ---------------------------------------------------------------------------
# 测试替身
# ---------------------------------------------------------------------------


def make_result(
    text: str = "备用模型的回答",
    *,
    prompt_tokens: int = 12,
    completion_tokens: int = 8,
    finish_reason: str = "stop",
    model: str = "deepseek-flash",
) -> ProviderResult:
    return ProviderResult(
        text=text,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        finish_reason=finish_reason,
        model=model,
    )


def d_text(text: str):
    return SimpleNamespace(type="text_delta", text=text, usage=None, finish_reason=None)


def d_usage(usage: dict):
    return SimpleNamespace(type="usage", text="", usage=usage, finish_reason=None)


def d_finish(reason: str = "stop"):
    return SimpleNamespace(type="finish", text="", usage=None, finish_reason=reason)


class FakeProvider:
    """同时模拟 complete / stream 两个协议出口（主备同协议，不变量 3）。"""

    def __init__(
        self,
        name: str,
        *,
        result: ProviderResult | None = None,
        exc: BaseException | None = None,
        events: list | None = None,
        stream_exc: BaseException | None = None,
    ) -> None:
        self.name = name
        self.result = result
        self.exc = exc
        self.events = events or []
        self.stream_exc = stream_exc
        self.complete_calls = 0
        self.stream_calls = 0
        self.captured_messages: list[list[dict]] = []

    def complete(self, messages: list[dict], *, max_tokens: int = 512, json_schema=None):
        self.complete_calls += 1
        self.captured_messages.append(messages)
        if self.exc is not None:
            raise self.exc
        assert self.result is not None
        return self.result

    async def stream(self, messages: list[dict], *, max_tokens: int = 512):
        self.stream_calls += 1
        self.captured_messages.append(messages)
        if self.stream_exc is not None:
            raise self.stream_exc
        for event in self.events:
            yield event


class FlakyAfterFirstChunk:
    """首块文本正常发出后立刻断连——专门触发不变量 2 的红灯分支。"""

    def __init__(self) -> None:
        self.stream_calls = 0

    async def stream(self, messages: list[dict], *, max_tokens: int = 512):
        self.stream_calls += 1
        yield d_text("已经发给客户端的一半内容")
        raise httpx.ConnectError("connection reset after first chunk")


def build_gateway(providers: dict[str, object], *, sleeps: list[float] | None = None):
    store = TraceStore()
    sleep_log = sleeps if sleeps is not None else []

    def factory(cfg):
        return providers[cfg.name]

    async def fake_async_sleep(_delay: float) -> None:
        return None

    gw = LLMGateway(
        provider_factory=factory,
        store=store,
        sleep=lambda delay: sleep_log.append(delay),
        async_sleep=fake_async_sleep,
    )
    return gw, store, sleep_log


def user_request(model: str = "fast-model", content: str = "你好") -> ChatRequest:
    return ChatRequest(model=model, messages=[{"role": "user", "content": content}])


async def collect_stream(gw: LLMGateway, req: ChatRequest) -> list[dict]:
    events: list[dict] = []
    async for event in gw.stream(req):
        events.append(event)
    return events


# ---------------------------------------------------------------------------
# 1) 模型 / 模板 / 变量错误
# ---------------------------------------------------------------------------


def test_01_unknown_model_raises_and_records_failed_trace():
    gw, store, _ = build_gateway({})
    with pytest.raises(GatewayError) as ei:
        gw.complete(user_request(model="ghost-model"))
    assert ei.value.code.value == "unknown_model"
    assert ei.value.status_code == 404
    rows = store.all()
    assert len(rows) == 1 and rows[0].status == "failed"
    assert rows[0].error_code == "unknown_model"
    assert rows[0].requested_model == "ghost-model"


def test_02_unknown_prompt_template_name_and_version():
    gw, store, _ = build_gateway({})
    # 未知模板名
    req = ChatRequest(
        model="fast-model",
        template="no_such_template",
        template_version="1.0.0",
        variables={"code": "x"},
    )
    with pytest.raises(GatewayError) as ei:
        gw.complete(req)
    assert ei.value.code.value == "unknown_prompt_template"

    # 模板名存在但版本不存在（显式版本 fail-closed）
    req2 = ChatRequest(
        model="fast-model",
        template="code_review",
        template_version="9.9.9",
        variables={"code": "x"},
    )
    with pytest.raises(GatewayError) as ei2:
        gw.complete(req2)
    assert ei2.value.code.value == "unknown_prompt_template"
    assert store.all()[-1].error_code == "unknown_prompt_template"


def test_03_template_requires_explicit_version_at_entry():
    with pytest.raises(ValidationError):
        ChatRequest(model="fast-model", template="code_review", variables={"code": "x"})


def test_04_missing_prompt_variable_lists_variable_name():
    gw, store, _ = build_gateway({})
    req = ChatRequest(
        model="fast-model",
        template="code_review",
        template_version="1.0.0",
        variables={},
    )
    with pytest.raises(GatewayError) as ei:
        gw.complete(req)
    assert ei.value.code.value == "missing_prompt_variable"
    assert "code" in ei.value.details["missing"]
    assert "code" in ei.value.hint
    assert store.all()[0].error_code == "missing_prompt_variable"


def test_05_template_rendered_explicit_version_and_recorded_in_trace():
    fast = FakeProvider("fast", result=make_result("评审结论"))
    gw, store, _ = build_gateway({"fast-model": fast})
    req = ChatRequest(
        model="fast-model",
        template="code_review",
        template_version="1.0.0",
        variables={"code": "def f():\n    return []"},
    )
    resp = gw.complete(req)

    tpl = library.get("code_review", "1.0.0")
    sent = fast.captured_messages[0]
    assert sent[0]["role"] == "system"
    assert sent[0]["content"] == tpl.system          # system 原样、不可覆盖
    assert "<data>" in sent[1]["content"] and "def f()" in sent[1]["content"]

    assert resp.prompt_name == "code_review"
    assert resp.prompt_version == "1.0.0"
    row = store.all()[0]
    assert row.status == "success"
    assert row.prompt_name == "code_review" and row.prompt_version == "1.0.0"
    assert row.prompt_variables == ["code"]


# ---------------------------------------------------------------------------
# 2) 不变量 1：结构化二次校验
# ---------------------------------------------------------------------------


def test_06_valid_json_passes_local_second_validation():
    payload = json.dumps(
        {"risk_level": "低", "summary": "未见明显风险", "issues": []},
        ensure_ascii=False,
    )
    fast = FakeProvider("fast", result=make_result(payload))
    gw, _, _ = build_gateway({"fast-model": fast})
    req = ChatRequest(
        model="fast-model",
        messages=[{"role": "user", "content": "输出 JSON"}],
        schema_name="code_review_result",
    )
    resp = gw.complete(req)
    assert resp.structured is not None
    assert resp.structured["risk_level"] == "低"


def test_07_invalid_json_fails_schema_and_never_returns_content():
    # 不变量 1：200 返回了文本，但不是合法 JSON → schema_validation_failed，
    # 网关不返回 ChatResponse（输出不进 Agent Loop），并留失败 trace。
    fast = FakeProvider("fast", result=make_result("抱歉，我倾向于直接闲聊而不是给 JSON"))
    gw, store, _ = build_gateway({"fast-model": fast})
    req = ChatRequest(
        model="fast-model",
        messages=[{"role": "user", "content": "输出 JSON"}],
        schema_name="code_review_result",
    )
    with pytest.raises(GatewayError) as ei:
        gw.complete(req)
    assert ei.value.code.value == "schema_validation_failed"
    row = store.all()[0]
    assert row.status == "failed" and row.error_code == "schema_validation_failed"


def test_08_valid_json_but_wrong_enum_fails_business_schema():
    payload = json.dumps({"risk_level": "致命", "summary": "x"})  # 不在枚举内
    fast = FakeProvider("fast", result=make_result(payload))
    gw, _, _ = build_gateway({"fast-model": fast})
    req = ChatRequest(
        model="fast-model",
        messages=[{"role": "user", "content": "输出 JSON"}],
        schema_name="code_review_result",
    )
    with pytest.raises(GatewayError) as ei:
        gw.complete(req)
    assert ei.value.code.value == "schema_validation_failed"
    assert ei.value.details["validation_errors"]


# ---------------------------------------------------------------------------
# 3) 重试 + 主备 fallback（非流式）
# ---------------------------------------------------------------------------


def test_09_primary_retries_then_fallback_succeeds_with_split_trace():
    # 主模型连续连接失败（RETRY）：同模型重试 2 次（共 3 次调用）后切备用，成功。
    fast = FakeProvider("fast", exc=httpx.ConnectError("connection refused"))
    backup = FakeProvider("backup", result=make_result("备用答案"))
    gw, store, sleeps = build_gateway(
        {"fast-model": fast, "backup-model": backup}
    )

    resp = gw.complete(user_request())

    assert fast.complete_calls == 3
    assert backup.complete_calls == 1
    assert len(sleeps) == 2  # 两次退避
    # 出口与留痕：requested 与实际 model_used 分开，fallback 来源可追溯。
    assert resp.requested_model == "fast-model"
    assert resp.model == "backup-model"
    assert resp.fallback_from == "fast-model"
    assert resp.attempts == 4 and resp.usage.completion_tokens == 8
    assert resp.cost_usd > 0

    row = store.all()[0]
    assert row.status == "success"
    assert row.requested_model == "fast-model"
    assert row.model_used == "backup-model"
    assert row.fallback_from == "fast-model"
    assert row.attempts == 4 and row.retries == 2
    assert len(row.attempt_log) == 3  # 主模型三次失败都留痕


def test_10_non_retryable_401_does_not_retry_but_falls_back():
    fast = FakeProvider("fast", exc=LLMHTTPError(401, "invalid key", None))
    backup = FakeProvider("backup", result=make_result("备用答案"))
    gw, _, sleeps = build_gateway({"fast-model": fast, "backup-model": backup})

    resp = gw.complete(user_request())

    assert fast.complete_calls == 1       # 401 确定性错误：同模型不重试
    assert backup.complete_calls == 1
    assert sleeps == []
    assert resp.model == "backup-model"


def test_11_all_models_fail_records_failed_trace():
    fast = FakeProvider("fast", exc=httpx.ConnectError("down"))
    backup = FakeProvider("backup", exc=httpx.ConnectError("down too"))
    gw, store, sleeps = build_gateway(
        {"fast-model": fast, "backup-model": backup}
    )

    with pytest.raises(GatewayError) as ei:
        gw.complete(user_request())
    assert ei.value.code.value == "upstream_unavailable"

    assert fast.complete_calls == 3 and backup.complete_calls == 3
    assert len(sleeps) == 4  # 每个模型各 2 次退避
    row = store.all()[0]
    assert row.status == "failed"
    assert row.error_code == "upstream_unavailable"
    assert row.attempts == 6


def test_12_length_finish_is_output_truncated_and_not_retried():
    fast = FakeProvider("fast", result=make_result("被截断的输出", finish_reason="length"))
    gw, store, _ = build_gateway({"fast-model": fast})

    with pytest.raises(GatewayError) as ei:
        gw.complete(user_request())
    assert ei.value.code.value == "output_truncated"
    assert fast.complete_calls == 1  # length 是确定性结果，不重试 / 不切备用
    assert store.all()[0].error_code == "output_truncated"


# ---------------------------------------------------------------------------
# 4) 流式：首块分界（不变量 2）+ 逐块 + usage
# ---------------------------------------------------------------------------


def test_13_stream_error_after_first_chunk_must_not_switch_model():
    # 不变量 2 核心：首块已发出，随后断连 → 直接失败，备用模型一次都不许被调用。
    fast = FlakyAfterFirstChunk()
    backup = FakeProvider("backup", result=make_result("不应出现"))
    gw, store, _ = build_gateway(
        {"fast-model": fast, "backup-model": backup}
    )

    events = asyncio.run(collect_stream(gw, user_request()))

    types = [e["type"] for e in events]
    assert types[0] == "content.delta"
    assert events[0]["delta"] == "已经发给客户端的一半内容"
    assert "error" in types and "done" not in types
    err = next(e for e in events if e["type"] == "error")
    assert err["error"]["code"] == "upstream_unavailable"

    assert fast.stream_calls == 1
    assert backup.stream_calls == 0  # 红灯：禁止静默切模型重写
    row = store.all()[0]
    assert row.status == "failed"
    assert row.attempt_log[-1]["after_first_chunk"] is True


def test_14_stream_before_first_chunk_retries_then_fallback_succeeds():
    # 首块之前主模型连不上：重试 2 次（3 次流调用）后切备用，逐块成功。
    fast = FakeProvider("fast", stream_exc=httpx.ConnectError("down"))
    backup = FakeProvider(
        "backup",
        events=[
            d_text("你"),
            d_text("好"),
            d_usage({"prompt_tokens": 20, "completion_tokens": 7, "total_tokens": 27}),
            d_finish("stop"),
        ],
    )
    gw, store, _ = build_gateway(
        {"fast-model": fast, "backup-model": backup}
    )

    events = asyncio.run(collect_stream(gw, user_request()))
    types = [e["type"] for e in events]

    deltas = [e["delta"] for e in events if e["type"] == "content.delta"]
    assert deltas == ["你", "好"]  # 逐块转发，不是攒一整块的假流式
    assert types.count("content.delta") == 2
    assert "usage" in types and "done" in types

    done = next(e for e in events if e["type"] == "done")
    assert done["model"] == "backup-model"
    assert done["fallback_from"] == "fast-model"
    assert done["attempts"] == 4
    assert done["usage"]["total_tokens"] == 27

    assert fast.stream_calls == 3 and backup.stream_calls == 1
    row = store.all()[0]
    assert row.status == "success" and row.model_used == "backup-model"


def test_15_stream_forwards_usage_event_and_keeps_deltas_separate():
    fast = FakeProvider(
        "fast",
        events=[
            d_text("第一段"),
            d_text("第二段"),
            d_usage({"prompt_tokens": 5, "completion_tokens": 9, "total_tokens": 14}),
            d_finish("stop"),
        ],
    )
    gw, store, _ = build_gateway({"fast-model": fast})

    events = asyncio.run(collect_stream(gw, user_request(model="fast-model")))
    deltas = [e for e in events if e["type"] == "content.delta"]
    assert [e["delta"] for e in deltas] == ["第一段", "第二段"]
    usage_event = next(e for e in events if e["type"] == "usage")
    assert usage_event["usage"]["completion_tokens"] == 9
    done = next(e for e in events if e["type"] == "done")
    assert done["content"] == "第一段第二段"
    assert store.all()[0].total_tokens == 14


# ---------------------------------------------------------------------------
# 5) HTTP 入口：422 冲突 / 额外字段 / /chat + /trace 联通
# ---------------------------------------------------------------------------


def test_16_http_stream_and_schema_conflict_returns_422():
    async def body() -> int:
        transport = ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://d06-test") as client:
            resp = await client.post(
                "/v1/llm/chat",
                json={
                    "model": "fast-model",
                    "messages": [{"role": "user", "content": "x"}],
                    "stream": True,
                    "schema_name": "code_review_result",
                },
            )
            return resp.status_code

    assert asyncio.run(body()) == 422


def test_17_message_forbids_undeclared_field_at_protocol_layer():
    with pytest.raises(ValidationError):
        Message(role="user", content="x", unexpected_field=1)  # type: ignore[call-arg]


def test_18_http_chat_and_trace_endpoints_work_with_injected_gateway(monkeypatch):
    fast = FakeProvider("fast", result=make_result("HTTP 通了"))
    backup = FakeProvider("backup", result=make_result("备用 HTTP"))
    gw, store, _ = build_gateway(
        {"fast-model": fast, "backup-model": backup}
    )
    # 只替换 llm_routes 模块的网关单例；Run 路由与 app.main 不受影响。
    monkeypatch.setattr(llm_routes, "gateway", gw)

    async def body():
        transport = ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://d06-test") as client:
            chat = await client.post(
                "/v1/llm/chat",
                json={"model": "fast-model", "messages": [{"role": "user", "content": "hi"}]},
            )
            assert chat.status_code == 200, chat.text
            payload = chat.json()
            assert payload["model"] == "fast-model"
            assert payload["content"] == "HTTP 通了"
            assert payload["trace_id"]

            trace = await client.get("/v1/llm/trace")
            assert trace.status_code == 200
            data = trace.json()
            assert data["count"] == 1
            assert data["traces"][0]["model_used"] == "fast-model"

            filtered = await client.get("/v1/llm/trace", params={"model": "fast-model"})
            assert filtered.json()["count"] == 1
            missing = await client.get("/v1/llm/trace", params={"model": "backup-model"})
            assert missing.json()["count"] == 0

    asyncio.run(body())
