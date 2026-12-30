"""统一 LLM 调用入口（D01 任务 2）。

设计约束（对应 req_CH1 D01）：

- 用 **httpx 直接 POST** ``{base_url}/chat/completions``，不引 openai SDK；
- 严格按 Chat Completions 路径取值：``choices[0].message.content`` /
  ``finish_reason`` / ``usage.prompt_tokens`` / ``usage.completion_tokens`` /
  ``model``；
- 非 2xx → 抛 :class:`LLMHTTPError`（保留 ``status_code``、截断到 500 字的
  ``body``、响应头 ``Retry-After``）；
- 响应体不是预期结构（非 JSON / 缺 ``choices`` / 字段类型错）→ 抛
  :class:`ResponseParseError`，**绝不静默返回空文本**；
- 允许注入 ``httpx.MockTransport``（``transport=`` 仅限关键字），测试全 mock、
  不花钱；
- 本层**不重试、不 sleep**：失败分类在 :mod:`app.llm.errors`，重试 / 降级是
  后续 D06 的职责。
"""

import time
from dataclasses import dataclass

import httpx

from app.config import Settings


@dataclass(frozen=True)
class ChatResult:
    """一次成功调用的规范化结果（平台内部形状，与供应商原始 JSON 解耦）。

    字段顺序即 D01 契约顺序，位置参数构造时需与此一致。
    """

    text: str
    prompt_tokens: int
    completion_tokens: int
    finish_reason: str
    model: str
    latency_ms: float


class LLMHTTPError(Exception):
    """非 2xx 响应；保留状态码、截断后的响应体与 ``Retry-After`` 头。"""

    def __init__(self, status_code: int, body: str, retry_after: str | None = None):
        self.status_code = status_code
        self.body = body
        self.retry_after = retry_after
        super().__init__(f"HTTP {status_code}: {body}")


class ResponseParseError(Exception):
    """响应体不是预期的 Chat Completions 结构（非 JSON / 缺 choices / 类型不符）。"""


class LLMClient:
    """DeepSeek（OpenAI 兼容）Chat Completions 的同步薄封装。"""

    def __init__(self, settings: Settings, *, transport: httpx.BaseTransport | None = None):
        self._settings = settings
        # 仅测试注入：httpx.MockTransport；生产传 None，由 httpx 建真实 transport。
        self._transport = transport
        self._url = f"{settings.deepseek_base_url.rstrip('/')}/chat/completions"
        self._headers = {
            "Authorization": f"Bearer {settings.deepseek_api_key}",
            "Content-Type": "application/json",
        }

    def chat(
        self,
        messages: list[dict],
        *,
        max_tokens: int = 512,
        temperature: float = 0.2,
        extra_body: dict | None = None,
    ) -> ChatResult:
        payload = {
            "model": self._settings.default_model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "stream": False,
        }
        # 厂商扩展参数透传（D01 真实联调产物）：deepseek-flash 默认开启推理，
        # 小 max_tokens 会被 reasoning tokens 占满、message.content 为空；
        # exp/01 用 extra_body={"thinking": {"type": "disabled"}} 关闭推理，
        # 让 60/16 的 token 预算作用于最终答案。默认 None 时请求体与 D01 契约
        # 完全一致，既有调用方与 mock 断言不受影响。
        if extra_body:
            payload.update(extra_body)

        start = time.perf_counter()
        # 每次调用一个短生命周期 Client；注入 transport 时请求被 MockTransport 截获。
        with httpx.Client(
            timeout=self._settings.timeout_s,
            transport=self._transport,
        ) as http:
            response = http.post(self._url, headers=self._headers, json=payload)
        latency_ms = (time.perf_counter() - start) * 1000.0

        # 非 2xx：保留诊断信息后抛领域异常（不在这里 classify / retry）。
        if not (200 <= response.status_code < 300):
            raise LLMHTTPError(
                response.status_code,
                response.text[:500],
                retry_after=response.headers.get("Retry-After"),
            )

        # 2xx 也可能拿到非 JSON（网关错误页等）：显式转 ResponseParseError。
        try:
            data = response.json()
        except ValueError as exc:  # json.JSONDecodeError 是 ValueError 子类
            raise ResponseParseError(
                f"响应不是合法 JSON：{response.text[:200]}"
            ) from exc

        # 严格按契约路径取值；任何缺字段 / 越界 / 类型错都判为结构异常。
        try:
            choice = data["choices"][0]
            text = choice["message"]["content"]
            finish_reason = choice.get("finish_reason") or ""
            usage = data.get("usage") or {}
            prompt_tokens = int(usage.get("prompt_tokens", 0))
            completion_tokens = int(usage.get("completion_tokens", 0))
            model = data.get("model") or self._settings.default_model
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise ResponseParseError(
                "响应结构不符合 Chat Completions 契约："
                f"{type(exc).__name__}: {exc}; body={response.text[:200]}"
            ) from exc

        # content 为 None / 非字符串时不静默当成空成功。
        if not isinstance(text, str):
            raise ResponseParseError(
                f"choices[0].message.content 不是字符串：{type(text).__name__}"
            )

        return ChatResult(
            text=text,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            finish_reason=finish_reason,
            model=model,
            latency_ms=latency_ms,
        )
