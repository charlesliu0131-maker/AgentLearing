"""LLM Gateway —— 统一模型调用入口与出口（D06 任务 3/4，本天主件）。

对上（HTTP 路由 / Agent）只暴露：

- :meth:`LLMGateway.complete`：非流式，返回 :class:`ChatResponse`；
- :meth:`LLMGateway.stream`：流式，逐块 yield 平台中立事件 dict；
- :class:`TraceStore` / 模块单例 ``trace_store``：内存 trace 表，成功失败都留痕。

对下统一编排六件事（全部在本文件可见、可测）：

1. **协议校验**（Pydantic，在路由 / 请求对象层完成）；
2. **Prompt 模板渲染**：显式版本（D05 fail-closed）+ 只传变量，模板内容不可覆盖；
3. **Provider 转换**：平台名 → :class:`~app.llm.models.ModelConfig` → EnvProvider，
   httpx / SDK 对象不越过 Provider；
4. **显式重试**：只用 D01 的 :func:`app.llm.errors.classify` 判定，
   包一层 :func:`is_retryable`，同模型最多重试 :data:`MAX_RETRIES` 次 + 指数退避；
   不另写状态码判断，不依赖 SDK 隐式重试（本项目用 httpx，Client 不做任何自动重试，
   等价于 SDK 的 ``max_retries=0``）；
5. **主备 fallback 与流式分界**：
   - 非流式：主模型重试耗尽 / 不可重试错误后切 ``backup-model``，trace 记
     ``requested_model`` 与 ``model_used`` 不同；
   - 流式：**首块发出前**可以重试 / 切备用；**首块一旦发出**禁止静默切模型重放
     （不变量 2），直接发 ``error`` 事件并留失败 trace；
6. **结构化二次校验**：原生 response_format 返回 200 也不代表业务合法，
   本地再用 Pydantic 校验 JSON（不变量 1），失败抛 ``schema_validation_failed``，
   输出绝不进 Agent Loop。

trace 七字段（视频 P10）：模型（请求/实际分开）、Prompt 名+版本、token、成本、
延迟、尝试次数、状态；另记 fallback 来源与错误码，回答「哪个模型 / 哪个 Prompt
版本 / 重试几次 / 花多少钱」。
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Awaitable, Callable

from pydantic import ValidationError

from app.gateway.llm_schemas import (
    STRUCTURED_MODELS,
    ChatRequest,
    ChatResponse,
    GatewayError,
    GatewayErrorCode,
    Message,
    Usage,
)
from app.llm.errors import Decision, backoff_seconds, classify
from app.llm.models import ProviderResult, get_model, get_provider
from app.prompts import library
from app.prompts.template import MissingVariableError

#: 同一模型最多**额外**重试次数（即最坏 1 + 2 = 3 次调用）。
MAX_RETRIES = 2

#: 主 → 备 的固定 fallback 顺序（仅 fast-model 配置了备用；直接请求 backup 不回切）。
FALLBACK_CHAIN: dict[str, list[str]] = {
    "fast-model": ["fast-model", "backup-model"],
}

#: 演示用成本表（USD / 1K tokens，hardcode 估算；实际以供应商账单为准）。
#: 键为平台名；找不到时按上游真实模型名退一档，再找不到用零成本并在 trace 标注。
PRICING_USD_PER_1K: dict[str, dict[str, float]] = {
    "fast-model": {"input": 0.00003, "output": 0.00012},
    "backup-model": {"input": 0.00010, "output": 0.00040},
    "deepseek-flash": {"input": 0.00003, "output": 0.00012},
    "deepseek-chat": {"input": 0.00027, "output": 0.00110},
}


def is_retryable(exc: BaseException) -> bool:
    """显式重试判定：直接复用 D01 :func:`classify`，不另写状态码表。"""
    decision, _reason = classify(exc)
    return decision is Decision.RETRY


def estimate_cost_usd(platform_model: str, upstream_model: str, usage: Usage) -> float:
    """按 hardcode 单价表估算成本（USD，保留 6 位小数）；未知模型按 0 处理。"""
    price = PRICING_USD_PER_1K.get(platform_model) or PRICING_USD_PER_1K.get(upstream_model)
    if price is None:
        return 0.0
    cost = (
        usage.prompt_tokens / 1000.0 * price["input"]
        + usage.completion_tokens / 1000.0 * price["output"]
    )
    return round(cost, 6)


def _strip_code_fence(text: str) -> str:
    """剥掉模型常输出的 ```json ... ``` 包裹，返回内部原文（不做其它清洗）。"""
    stripped = text.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        # 去掉首行 ```json（或 ```）与末行 ```。
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        stripped = "\n".join(lines).strip()
    return stripped


# ---------------------------------------------------------------------------
# Trace（内存表；成功与失败都记）
# ---------------------------------------------------------------------------


@dataclass
class TraceRecord:
    """一次网关调用的完整留痕（字段即验收要求的「trace 七条」）。"""

    trace_id: str
    status: str                                  # success / failed
    requested_model: str
    model_used: str | None = None                # 实际产出平台名（失败可能为 None）
    upstream_model: str = ""
    fallback_from: str | None = None
    prompt_name: str | None = None
    prompt_version: str | None = None
    prompt_variables: list[str] = field(default_factory=list)
    attempts: int = 0
    retries: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cost_usd: float = 0.0
    latency_ms: float = 0.0
    finish_reason: str | None = None
    error_code: str | None = None
    error_hint: str | None = None
    attempt_log: list[dict[str, Any]] = field(default_factory=list)
    stream: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "trace_id": self.trace_id,
            "status": self.status,
            "requested_model": self.requested_model,
            "model_used": self.model_used,
            "upstream_model": self.upstream_model,
            "fallback_from": self.fallback_from,
            "prompt": (
                {"name": self.prompt_name, "version": self.prompt_version}
                if self.prompt_name
                else None
            ),
            "prompt_variables": self.prompt_variables,
            "attempts": self.attempts,
            "retries": self.retries,
            "tokens": {
                "prompt": self.prompt_tokens,
                "completion": self.completion_tokens,
                "total": self.total_tokens,
            },
            "cost_usd": self.cost_usd,
            "latency_ms": round(self.latency_ms, 2),
            "finish_reason": self.finish_reason,
            "error_code": self.error_code,
            "error_hint": self.error_hint,
            "attempt_log": self.attempt_log,
            "stream": self.stream,
        }


class TraceStore:
    """进程内 trace 表（list + 简单过滤）。

    D06 单进程演示足够；不加锁：非流式端点由 FastAPI 丢进线程池，list.append
    在 CPython 下是原子的，且本项目不做多 worker 部署。
    """

    def __init__(self) -> None:
        self._rows: list[TraceRecord] = []

    def add(self, record: TraceRecord) -> None:
        self._rows.append(record)

    def query(
        self,
        *,
        model: str | None = None,
        run_id: str | None = None,  # 兼容验收口径；D06 无 Run 概念时等同 trace_id
        trace_id: str | None = None,
        status: str | None = None,
    ) -> list[TraceRecord]:
        rows = list(self._rows)
        if model:
            rows = [
                r
                for r in rows
                if model in (r.requested_model, r.model_used, r.fallback_from)
            ]
        tid = run_id or trace_id
        if tid:
            rows = [r for r in rows if r.trace_id == tid]
        if status:
            rows = [r for r in rows if r.status == status]
        return rows

    def all(self) -> list[TraceRecord]:
        return list(self._rows)

    def clear(self) -> None:
        self._rows.clear()


#: 模块级单例：路由与 exp 都通过它查同一张内存表。
trace_store = TraceStore()


# ---------------------------------------------------------------------------
# Gateway 主件
# ---------------------------------------------------------------------------


class LLMGateway:
    """统一入口：complete（非流式）/ stream（流式）。

    依赖均可注入，测试因此全程不发真实请求：

    :param provider_factory: ``ModelConfig -> Provider``，默认 :func:`get_provider`
    :param store: trace 表，默认模块单例 :data:`trace_store`
    :param sleep: 重试退避睡眠（同步 complete 用），测试可换 no-op
    :param async_sleep: 重试退避睡眠（异步 stream 用），测试可换 no-op
    """

    def __init__(
        self,
        *,
        provider_factory: Callable[[Any], Any] | None = None,
        store: TraceStore | None = None,
        sleep: Callable[[float], None] | None = None,
        async_sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self._provider_factory = provider_factory or get_provider
        self.store = store or trace_store
        self._sleep = sleep or time.sleep
        self._async_sleep = async_sleep or asyncio.sleep
        self._providers: dict[str, Any] = {}

    # -- 内部工具 -----------------------------------------------------------

    def _provider(self, platform_name: str) -> Any:
        """平台名 → 缓存的 Provider；未知平台抛 UNKNOWN_MODEL 网关错误。"""
        try:
            cfg = get_model(platform_name)
        except KeyError as exc:
            raise GatewayError(
                GatewayErrorCode.UNKNOWN_MODEL,
                str(exc),
                hint=f"模型 {platform_name!r} 未在网关注册",
            ) from exc
        if platform_name not in self._providers:
            self._providers[platform_name] = self._provider_factory(cfg)
        return self._providers[platform_name]

    def _prepare_messages(
        self, req: ChatRequest
    ) -> tuple[list[dict], str | None, str | None, list[str]]:
        """渲染模板或转换裸消息；返回 (messages, prompt_name, version, variables)。"""
        if req.template:
            # ChatRequest 校验器已保证 template_version 非空（显式版本，fail-closed）。
            try:
                template = library.get(req.template, req.template_version or "")
            except KeyError as exc:
                raise GatewayError(
                    GatewayErrorCode.UNKNOWN_PROMPT_TEMPLATE,
                    str(exc),
                    hint=f"Prompt 模板 {req.template}@{req.template_version} 不存在，"
                    "请先在 app/prompts 注册或改用已注册版本",
                ) from exc
            try:
                messages = template.render(req.variables)
            except MissingVariableError as exc:
                raise GatewayError(
                    GatewayErrorCode.MISSING_PROMPT_VARIABLE,
                    str(exc),
                    details={"missing": exc.missing, "template": req.template},
                    hint=f"模板 {req.template}@{req.template_version} 缺少变量："
                    + ", ".join(exc.missing),
                ) from exc
            return (
                messages,
                template.name,
                template.version,
                sorted(req.variables.keys()),
            )

        return [m.model_dump() for m in req.messages], None, None, []

    @staticmethod
    def _validate_structured(schema_name: str, text: str) -> dict[str, Any]:
        """不变量 1 的第二道校验：完整 JSON → Pydantic 模型；失败抛网关错误。"""
        model_cls = STRUCTURED_MODELS.get(schema_name)
        if model_cls is None:
            raise GatewayError(
                GatewayErrorCode.SCHEMA_VALIDATION_FAILED,
                f"未知结构化 Schema {schema_name!r}",
                hint=f"已注册 schema：{sorted(STRUCTURED_MODELS)}",
            )
        try:
            data = json.loads(_strip_code_fence(text))
        except (ValueError, TypeError) as exc:
            raise GatewayError(
                GatewayErrorCode.SCHEMA_VALIDATION_FAILED,
                f"模型输出不是合法 JSON：{exc}",
                stage="structured_validation",
                hint="要求模型只输出符合 Schema 的 JSON；本次输出不会进入 Agent Loop",
                details={"raw_preview": text[:300]},
            ) from exc
        try:
            obj = model_cls.model_validate(data)
        except ValidationError as exc:
            # 保留结构化定位（字段 / 类型 / 枚举），方便调用方修 Prompt 或重试。
            raise GatewayError(
                GatewayErrorCode.SCHEMA_VALIDATION_FAILED,
                "模型 JSON 未通过本地 Pydantic 二次校验",
                stage="structured_validation",
                hint="JSON 合法但不满足业务 Schema（字段缺失 / 类型或枚举不符）",
                details={"validation_errors": exc.errors(include_url=False)},
            ) from exc
        return obj.model_dump()

    @staticmethod
    def _normalize_usage(raw: dict[str, Any] | None) -> Usage:
        if not raw:
            return Usage()
        prompt = int(raw.get("prompt_tokens", 0) or 0)
        completion = int(raw.get("completion_tokens", 0) or 0)
        total = int(raw.get("total_tokens", 0) or 0) or (prompt + completion)
        return Usage(
            prompt_tokens=prompt,
            completion_tokens=completion,
            total_tokens=total,
        )

    def _record_failure(
        self,
        *,
        trace_id: str,
        started: float,
        req: ChatRequest,
        ctx: dict[str, Any],
        error: GatewayError,
        stream: bool,
    ) -> TraceRecord:
        record = TraceRecord(
            trace_id=trace_id,
            status="failed",
            requested_model=req.model,
            model_used=ctx.get("model_used"),
            upstream_model=ctx.get("upstream_model", ""),
            fallback_from=ctx.get("fallback_from"),
            prompt_name=ctx.get("prompt_name"),
            prompt_version=ctx.get("prompt_version"),
            prompt_variables=ctx.get("prompt_variables", []),
            attempts=ctx.get("attempts", 0),
            retries=ctx.get("retries", 0),
            latency_ms=(time.perf_counter() - started) * 1000.0,
            error_code=error.code.value,
            error_hint=error.hint,
            attempt_log=ctx.get("attempt_log", []),
            stream=stream,
        )
        self.store.add(record)
        return record

    # -- 非流式主入口 -------------------------------------------------------

    def complete(self, req: ChatRequest) -> ChatResponse:
        trace_id = uuid.uuid4().hex
        started = time.perf_counter()
        ctx: dict[str, Any] = {
            "attempts": 0,
            "retries": 0,
            "attempt_log": [],
            "model_used": None,
            "upstream_model": "",
            "fallback_from": None,
        }

        try:
            messages, prompt_name, prompt_version, prompt_vars = self._prepare_messages(req)
            ctx.update(
                prompt_name=prompt_name,
                prompt_version=prompt_version,
                prompt_variables=prompt_vars,
            )

            chain = FALLBACK_CHAIN.get(req.model, [req.model])
            last_exc: BaseException | None = None
            result: ProviderResult | None = None

            for chain_index, platform_name in enumerate(chain):
                provider = self._provider(platform_name)
                same_model_retries = 0

                while True:
                    ctx["attempts"] += 1
                    ctx["model_used"] = platform_name
                    try:
                        pr: ProviderResult = provider.complete(messages)
                    except GatewayError:
                        # 协议类错误（如 OUTPUT_TRUNCATED 由结果判定抛出）直接外抛，
                        # 不参与 classify / fallback。
                        raise
                    except Exception as exc:  # noqa: BLE001 - 边界统一翻译
                        decision, reason = classify(exc)
                        ctx["attempt_log"].append(
                            {
                                "model": platform_name,
                                "attempt": ctx["attempts"],
                                "decision": str(decision),
                                "reason": reason[:200],
                            }
                        )
                        last_exc = exc

                        if decision is Decision.RETRY and same_model_retries < MAX_RETRIES:
                            delay = backoff_seconds(same_model_retries)
                            ctx["retries"] += 1
                            same_model_retries += 1
                            self._sleep(delay)
                            continue
                        # 同模型重试耗尽，或判定为 FALLBACK / GIVE_UP：
                        # 跳出 while，交给外层 for 切下一个平台（若有）。
                        break

                    # HTTP 成功：检查 finish_reason=length（沿用 D03 口径，不重试）。
                    if pr.finish_reason == "length":
                        raise GatewayError(
                            GatewayErrorCode.OUTPUT_TRUNCATED,
                            "模型返回 finish_reason=length，输出被 max_tokens 截断",
                            stage="finish_check",
                            retryable=False,
                            hint="调大 max_tokens 或精简 Prompt 后重新发起；截断输出不进入 Loop",
                            details={"model": platform_name},
                        )

                    result = pr
                    ctx["upstream_model"] = pr.model
                    if chain_index > 0:
                        ctx["fallback_from"] = chain[0]
                    break

                if result is not None:
                    break

            if result is None:
                # 主备全部失败：统一翻译成 UPSTREAM_UNAVAILABLE（保留最后一次原因）。
                reason = str(last_exc) if last_exc else "无可用模型"
                raise GatewayError(
                    GatewayErrorCode.UPSTREAM_UNAVAILABLE,
                    f"主备模型均不可用：{reason}",
                    stage="provider_call",
                    hint="已按 D01 分类完成显式重试与主备切换仍失败；请检查供应商状态 / 额度 / 网络",
                    details={"last_error": reason[:300]},
                )

            # 不变量 1：即使 200 + 原生 schema 通过，也要本地 Pydantic 二次校验。
            structured: dict[str, Any] | None = None
            if req.schema_name:
                structured = self._validate_structured(req.schema_name, result.text)

            usage = Usage(
                prompt_tokens=result.prompt_tokens,
                completion_tokens=result.completion_tokens,
                total_tokens=result.prompt_tokens + result.completion_tokens,
            )
            cost = estimate_cost_usd(platform_name, result.model, usage)
            latency_ms = (time.perf_counter() - started) * 1000.0

            record = TraceRecord(
                trace_id=trace_id,
                status="success",
                requested_model=req.model,
                model_used=platform_name,
                upstream_model=result.model,
                fallback_from=ctx["fallback_from"],
                prompt_name=prompt_name,
                prompt_version=prompt_version,
                prompt_variables=prompt_vars,
                attempts=ctx["attempts"],
                retries=ctx["retries"],
                prompt_tokens=usage.prompt_tokens,
                completion_tokens=usage.completion_tokens,
                total_tokens=usage.total_tokens,
                cost_usd=cost,
                latency_ms=latency_ms,
                finish_reason=result.finish_reason,
                attempt_log=ctx["attempt_log"],
                stream=False,
            )
            self.store.add(record)

            return ChatResponse(
                trace_id=trace_id,
                requested_model=req.model,
                model=platform_name,
                upstream_model=result.model,
                fallback_from=ctx["fallback_from"],
                content=result.text,
                finish_reason=result.finish_reason,
                usage=usage,
                prompt_name=prompt_name,
                prompt_version=prompt_version,
                attempts=ctx["attempts"],
                latency_ms=latency_ms,
                cost_usd=cost,
                structured=structured,
            )

        except GatewayError as error:
            self._record_failure(
                trace_id=trace_id,
                started=started,
                req=req,
                ctx=ctx,
                error=error,
                stream=False,
            )
            raise
        except Exception as exc:  # noqa: BLE001 - 兜底：任何意外都留下失败 trace
            error = GatewayError(
                GatewayErrorCode.UPSTREAM_UNAVAILABLE,
                f"网关内部错误：{exc}",
                stage="gateway",
            )
            self._record_failure(
                trace_id=trace_id,
                started=started,
                req=req,
                ctx=ctx,
                error=error,
                stream=False,
            )
            raise error from exc

    # -- 流式主入口 ---------------------------------------------------------

    async def stream(
        self, req: ChatRequest
    ) -> AsyncIterator[dict[str, Any]]:
        """逐块 yield 事件 dict：

        - ``{"type":"content.delta","delta":str,"model":str}``
        - ``{"type":"usage","usage":{...}}``
        - ``{"type":"done","response":{...留痕摘要...}}``
        - ``{"type":"error","error":{四键错误体}}``

        流式与 schema_name 的互斥已在 ChatRequest 入口校验（422）。
        """
        trace_id = uuid.uuid4().hex
        started = time.perf_counter()
        ctx: dict[str, Any] = {
            "attempts": 0,
            "retries": 0,
            "attempt_log": [],
            "model_used": None,
            "upstream_model": "",
            "fallback_from": None,
        }

        try:
            messages, prompt_name, prompt_version, prompt_vars = self._prepare_messages(req)
        except GatewayError as error:
            self._record_failure(
                trace_id=trace_id, started=started, req=req, ctx=ctx,
                error=error, stream=True,
            )
            yield {"type": "error", "error": error.error_body(), "trace_id": trace_id}
            return

        ctx.update(
            prompt_name=prompt_name,
            prompt_version=prompt_version,
            prompt_variables=prompt_vars,
        )

        chain = FALLBACK_CHAIN.get(req.model, [req.model])
        emitted = False  # 不变量 2 的闸门：是否已向客户端发出过首块文本
        collected: list[str] = []
        usage = Usage()
        finish_reason = ""

        for chain_index, platform_name in enumerate(chain):
            try:
                provider = self._provider(platform_name)
            except GatewayError as error:
                self._record_failure(
                    trace_id=trace_id, started=started, req=req, ctx=ctx,
                    error=error, stream=True,
                )
                yield {"type": "error", "error": error.error_body(), "trace_id": trace_id}
                return

            same_model_retries = 0
            while True:
                ctx["attempts"] += 1
                ctx["model_used"] = platform_name

                try:
                    async for event in provider.stream(messages):
                        etype = getattr(event, "type", None)
                        if etype == "text_delta":
                            text = getattr(event, "text", "") or ""
                            if text:
                                if not emitted:
                                    # 首块发出：此后任何错误都不允许静默切模型。
                                    emitted = True
                                    if chain_index > 0:
                                        ctx["fallback_from"] = chain[0]
                                collected.append(text)
                                yield {
                                    "type": "content.delta",
                                    "delta": text,
                                    "model": platform_name,
                                    "trace_id": trace_id,
                                }
                        elif etype == "usage":
                            usage = self._normalize_usage(getattr(event, "usage", None))
                            yield {
                                "type": "usage",
                                "usage": usage.model_dump(),
                                "model": platform_name,
                                "trace_id": trace_id,
                            }
                        elif etype == "finish":
                            finish_reason = getattr(event, "finish_reason", "") or finish_reason
                        elif etype == "error":
                            # Provider 边界的错误事件（非异常），按异常路径统一处理。
                            raise RuntimeError(
                                getattr(event, "error", None) or "stream error event"
                            )

                except GatewayError as error:
                    # 协议类错误直接终止（流式下同样不切换）。
                    self._record_failure(
                        trace_id=trace_id, started=started, req=req, ctx=ctx,
                        error=error, stream=True,
                    )
                    yield {"type": "error", "error": error.error_body(), "trace_id": trace_id}
                    return
                except Exception as exc:  # noqa: BLE001 - 边界统一翻译
                    decision, reason = classify(exc)
                    ctx["attempt_log"].append(
                        {
                            "model": platform_name,
                            "attempt": ctx["attempts"],
                            "decision": str(decision),
                            "reason": reason[:200],
                            "after_first_chunk": emitted,
                        }
                    )

                    # 不变量 2 红灯：首块已发 → 禁止重试 / 切模型重放，直接失败。
                    if emitted:
                        error = GatewayError(
                            GatewayErrorCode.UPSTREAM_UNAVAILABLE,
                            f"首块发出后上游中断，按流式分界不切换模型：{reason}",
                            stage="stream_after_first_chunk",
                            retryable=False,
                            hint="已向客户端发送部分内容，不能静默换模型重写；"
                            "请客户端基于 trace_id 决定是否整体重试",
                            details={"reason": reason[:300]},
                        )
                        self._record_failure(
                            trace_id=trace_id, started=started, req=req, ctx=ctx,
                            error=error, stream=True,
                        )
                        yield {"type": "error", "error": error.error_body(), "trace_id": trace_id}
                        return

                    # 首块之前（不变量 2 的另一侧）：还没向客户端写出任何内容，
                    # 因此可以安全地在同一模型上重建流（continue），或跳出 while
                    # 交给外层 for 切到 backup-model；已发出首块的分支在上面直接 return。
                    if decision is Decision.RETRY and same_model_retries < MAX_RETRIES:
                        delay = backoff_seconds(same_model_retries)
                        ctx["retries"] += 1
                        same_model_retries += 1
                        await self._async_sleep(delay)
                        continue
                    break

                # 正常消费完整个流。
                if finish_reason == "length":
                    error = GatewayError(
                        GatewayErrorCode.OUTPUT_TRUNCATED,
                        "流式返回 finish_reason=length，输出被截断",
                        stage="finish_check",
                        retryable=False,
                    )
                    self._record_failure(
                        trace_id=trace_id, started=started, req=req, ctx=ctx,
                        error=error, stream=True,
                    )
                    yield {"type": "error", "error": error.error_body(), "trace_id": trace_id}
                    return

                content = "".join(collected)
                cost = estimate_cost_usd(platform_name, ctx.get("upstream_model", ""), usage)
                latency_ms = (time.perf_counter() - started) * 1000.0
                record = TraceRecord(
                    trace_id=trace_id,
                    status="success",
                    requested_model=req.model,
                    model_used=platform_name,
                    upstream_model=ctx.get("upstream_model", ""),
                    fallback_from=ctx["fallback_from"],
                    prompt_name=prompt_name,
                    prompt_version=prompt_version,
                    prompt_variables=prompt_vars,
                    attempts=ctx["attempts"],
                    retries=ctx["retries"],
                    prompt_tokens=usage.prompt_tokens,
                    completion_tokens=usage.completion_tokens,
                    total_tokens=usage.total_tokens,
                    cost_usd=cost,
                    latency_ms=latency_ms,
                    finish_reason=finish_reason or "stop",
                    attempt_log=ctx["attempt_log"],
                    stream=True,
                )
                self.store.add(record)
                yield {
                    "type": "done",
                    "trace_id": trace_id,
                    "requested_model": req.model,
                    "model": platform_name,
                    "fallback_from": ctx["fallback_from"],
                    "content": content,
                    "finish_reason": finish_reason or "stop",
                    "usage": usage.model_dump(),
                    "attempts": ctx["attempts"],
                    "retries": ctx["retries"],
                    "cost_usd": cost,
                    "latency_ms": round(latency_ms, 2),
                }
                return

        # 所有平台都在首块前失败。
        error = GatewayError(
            GatewayErrorCode.UPSTREAM_UNAVAILABLE,
            "首块发出前主备模型均失败，未向客户端写出任何内容",
            stage="stream_before_first_chunk",
            hint="可安全整体重试；详见 trace attempt_log",
            details={"attempt_log": ctx["attempt_log"][-5:]},
        )
        self._record_failure(
            trace_id=trace_id, started=started, req=req, ctx=ctx,
            error=error, stream=True,
        )
        yield {"type": "error", "error": error.error_body(), "trace_id": trace_id}
