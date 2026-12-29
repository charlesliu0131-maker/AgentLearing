"""LLM Gateway 的请求 / 响应 / 错误协议（D06 任务 2）。

与 D04 的 Run 协议（``app/gateway/schemas.py``）分文件：LLM 统一入口是独立边界，
不允许混进 ``app/gateway/routes.py``（req 明确要求）。

错误体沿用 D04 四键风格 ``{code, stage, retryable, hint}``，由
:meth:`GatewayError.error_body` 产出，保证调用方拿到的错误结构与 Run 侧一致。
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class GatewayErrorCode(StrEnum):
    """LLM 网关六类稳定错误码（调用方按 code 决定下一步，不匹配错误文案）。"""

    UNKNOWN_MODEL = "unknown_model"                       # 平台名未注册
    UNKNOWN_PROMPT_TEMPLATE = "unknown_prompt_template"   # 模板名 / 显式版本不存在
    MISSING_PROMPT_VARIABLE = "missing_prompt_variable"   # 缺模板变量
    SCHEMA_VALIDATION_FAILED = "schema_validation_failed"  # 二次结构化校验失败
    UPSTREAM_UNAVAILABLE = "upstream_unavailable"         # 主备均不可用 / 首块后中断
    OUTPUT_TRUNCATED = "output_truncated"                 # finish_reason=length


#: 每个错误码的默认 HTTP 状态码与是否可重试（重试判定仍以 D01 classify() 为准）。
_DEFAULT_HTTP_STATUS: dict[GatewayErrorCode, int] = {
    GatewayErrorCode.UNKNOWN_MODEL: 404,
    GatewayErrorCode.UNKNOWN_PROMPT_TEMPLATE: 404,
    GatewayErrorCode.MISSING_PROMPT_VARIABLE: 422,
    GatewayErrorCode.SCHEMA_VALIDATION_FAILED: 422,
    GatewayErrorCode.UPSTREAM_UNAVAILABLE: 502,
    GatewayErrorCode.OUTPUT_TRUNCATED: 422,
}

_DEFAULT_RETRYABLE: dict[GatewayErrorCode, bool] = {
    GatewayErrorCode.UNKNOWN_MODEL: False,
    GatewayErrorCode.UNKNOWN_PROMPT_TEMPLATE: False,
    GatewayErrorCode.MISSING_PROMPT_VARIABLE: False,
    GatewayErrorCode.SCHEMA_VALIDATION_FAILED: False,
    GatewayErrorCode.UPSTREAM_UNAVAILABLE: True,
    GatewayErrorCode.OUTPUT_TRUNCATED: False,
}


class GatewayError(Exception):
    """网关边界统一异常；路由层把它转成四键 JSON，不把 SDK / httpx 异常漏给调用方。"""

    def __init__(
        self,
        code: GatewayErrorCode | str,
        message: str = "",
        *,
        status_code: int | None = None,
        stage: str = "llm_gateway",
        retryable: bool | None = None,
        hint: str = "",
        details: dict[str, Any] | None = None,
    ) -> None:
        self.code = (
            code if isinstance(code, GatewayErrorCode) else GatewayErrorCode(code)
        )
        self.status_code = status_code or _DEFAULT_HTTP_STATUS[self.code]
        self.stage = stage
        self.retryable = (
            retryable if retryable is not None else _DEFAULT_RETRYABLE[self.code]
        )
        # hint 面向调用方：说明怎么改 / 下一步做什么；message 作为内部异常文本。
        self.hint = hint or message or self.code.value
        self.details = details or {}
        super().__init__(message or self.code.value)

    def error_body(self) -> dict[str, Any]:
        """D04 风格四键（额外带 details，仅放变量名 / 校验定位等结构化信息）。"""
        body: dict[str, Any] = {
            "code": self.code.value,
            "stage": self.stage,
            "retryable": self.retryable,
            "hint": self.hint[:500],
        }
        if self.details:
            body["details"] = self.details
        return body


class Message(BaseModel):
    """对话消息；``extra="forbid"`` 禁止未声明字段（防止调用方塞越权参数）。"""

    model_config = ConfigDict(extra="forbid")

    role: Literal["system", "user", "assistant", "tool"]
    content: str = Field(min_length=1)


class ChatRequest(BaseModel):
    """``POST /v1/llm/chat`` 与 ``POST /v1/llm/stream`` 共用请求体。

    模板模式与裸消息模式：

    - 给 ``template`` 时必须给显式 ``template_version``（D05 fail-closed），
      且只能通过 ``variables`` 传数据——模板内容 / 版本不允许被请求覆盖；
    - 不给 ``template`` 时使用 ``messages``；
    - ``stream=True`` 与 ``schema_name`` 互斥（流式增量无法可靠做整体二次校验，
      入口直接 422，不静默退化为不校验）。
    """

    model_config = ConfigDict(extra="forbid")

    model: str = Field(min_length=1, description="平台模型名：fast-model / backup-model")
    messages: list[Message] = Field(default_factory=list)

    # Prompt 模板（D05 包）：模板名 + 显式版本 + 变量。
    template: str | None = None
    template_version: str | None = None
    variables: dict[str, str] = Field(default_factory=dict)

    # 结构化二次校验目标（见 STRUCTURED_MODELS）；与 stream 互斥。
    schema_name: str | None = None

    stream: bool = False

    @model_validator(mode="after")
    def _validate_request(self) -> "ChatRequest":
        # 冲突入口显式报错：流式 + 结构化校验无法在增量上做完整 Pydantic 校验。
        if self.stream and self.schema_name:
            raise ValueError(
                "stream=True 与 schema_name 不能同时使用："
                "结构化输出需要完整 JSON 后做本地二次校验，请改用非流式 /v1/llm/chat"
            )
        # 至少要有一个内容来源：模板（带变量）或裸消息。
        if not self.template and not self.messages:
            raise ValueError("必须提供 messages，或提供 template + template_version + variables")
        # 模板必须显式版本（不允许「默认最新版本」这种不可复现行为）。
        if self.template and not self.template_version:
            raise ValueError("使用 template 时必须显式提供 template_version（D05 fail-closed）")
        return self


class Usage(BaseModel):
    """token 账（与 D02/D03 usage 口径一致）。"""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


class ChatResponse(BaseModel):
    """非流式统一响应：留痕所需字段全部回传，调用方不必查 trace 也能看账。"""

    trace_id: str
    requested_model: str                       # 请求里要的平台名
    model: str                                 # 实际产出的平台名（fallback 后可能不同）
    upstream_model: str = ""                   # 供应商返回的真实模型名（仅留痕 / 排查）
    fallback_from: str | None = None           # 发生 fallback 时记录原平台名
    content: str
    finish_reason: str = "stop"
    usage: Usage
    prompt_name: str | None = None
    prompt_version: str | None = None
    attempts: int = 1                          # 总尝试次数（含同模型重试 + 跨模型 fallback）
    latency_ms: float = 0.0
    cost_usd: float = 0.0
    structured: dict[str, Any] | None = None   # schema_name 二次校验通过后的对象


# ---------------------------------------------------------------------------
# 结构化二次校验注册表（不变量 1 的「本地 Pydantic 再校验」目标）
# ---------------------------------------------------------------------------


class CodeReviewStructured(BaseModel):
    """代码评审结构化结果的演示 Schema（业务层示例，可按业务扩展）。

    原生 response_format 即便返回 200 + 合法 JSON，也只保证「像 JSON Schema」；
    这里再用 Pydantic 做一次语法 / 类型 / 业务枚举校验，不过则抛
    ``schema_validation_failed``，输出绝不进入 Agent Loop。
    """

    risk_level: Literal["高", "中", "低", "无明确问题"]
    summary: str = Field(min_length=1)
    issues: list[dict[str, Any]] = Field(default_factory=list)


#: schema_name → Pydantic 模型；gateway 按名字取校验器，未知名字按校验失败处理。
STRUCTURED_MODELS: dict[str, type[BaseModel]] = {
    "code_review_result": CodeReviewStructured,
}
