import json
import time
from dataclasses import dataclass

import httpx

from app.config import Settings


@dataclass
class ChatResult:
    text: str
    prompt_tokens: int
    completion_tokens: int
    latency_ms: float
    model: str
    finish_reason: str


class LLMHTTPError(Exception):
    status_code: int
    body: str
    retry_after: str | None

    def __init__(self, status_code: int, body: str, retry_after: str | None = None):
        self.status_code = status_code
        self.body = body
        self.retry_after = retry_after
        super().__init__(f"HTTP {status_code}: {body}")


class ResponseParseError(Exception):
    """响应体不是预期的 Chat Completions 结构（内容错误，不是 HTTP 错误）。"""


class LLMClient:
    def __init__(self, settings: Settings, timeout_s: float = 30.0):
        self._settings = settings
        self._timeout_s = timeout_s
        self._url = f"{settings.deepseek_base_url.rstrip('/')}/chat/completions"
        self._headers = {"Authorization": f"Bearer {settings.deepseek_api_key}"}

    @property
    def settings(self) -> Settings:
        return self._settings

    @property
    def url(self) -> str:
        """Chat Completions 端点。"""
        return self._url

    @property
    def headers(self) -> dict[str, str]:
        """请求头（含 Authorization，**不要打印**）。"""
        return self._headers

    @property
    def timeout_s(self) -> float:
        return self._timeout_s

    def chat(self, messages: list[dict], *, temperature: float = 0.0,
             max_tokens: int = 512, model: str | None = None) -> ChatResult:
        payload = {
            "model": model or self._settings.default_model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }

        start = time.perf_counter()
        response = httpx.post(
            self._url,
            json=payload,
            headers=self._headers,
            timeout=self._timeout_s,
        )
        latency_ms = (time.perf_counter() - start) * 1000

        if not response.is_success:
            raise LLMHTTPError(
                response.status_code,
                response.text[:500],
                response.headers.get("retry-after"),
            )

        try:
            data = response.json()
            choice = data["choices"][0]
            text = choice["message"].get("content") or ""
            finish_reason = choice.get("finish_reason") or ""
        except (json.JSONDecodeError, KeyError, IndexError, TypeError, AttributeError) as exc:
            raise ResponseParseError(f"响应结构异常: {response.text[:300]}") from exc

        usage = data.get("usage") or {}

        return ChatResult(
            text=text,
            prompt_tokens=usage.get("prompt_tokens", 0),
            completion_tokens=usage.get("completion_tokens", 0),
            latency_ms=latency_ms,
            model=data.get("model") or payload["model"],
            finish_reason=finish_reason,
        )