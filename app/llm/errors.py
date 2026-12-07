from enum import StrEnum

import httpx

from app.llm.client import LLMHTTPError, ResponseParseError


class Decision(StrEnum):
    RETRY = "retry"
    FALLBACK = "fallback"
    FATAL = "fatal"

def classify(exc: Exception) -> tuple[Decision, str]:
    """把异常映射为 (决策, 一句原因)。纯函数，不发请求、不 sleep。"""
    if getattr(exc, "finish_reason", None) == "length":
        return Decision.FALLBACK, "输出被 max_tokens 截断（finish_reason=length），应加预算或换模型"

    if isinstance(exc, ResponseParseError):
        return Decision.FALLBACK, "响应结构异常（不是 HTTP 错误），应换模型或调大预算"

    if isinstance(exc, LLMHTTPError):
        status = exc.status_code
        if status in (401, 402, 403):
            return Decision.FATAL, f"HTTP {status} 认证/余额/权限问题，重试无益"
        if status == 404:
            return Decision.FATAL, "HTTP 404 模型或接口不存在，重试无益"
        if status == 429:
            retry_after = getattr(exc, "retry_after", None)
            if retry_after:
                return Decision.RETRY, f"HTTP 429 限流，Retry-After={retry_after}，退避后重试"
            return Decision.RETRY, "HTTP 429 限流，无 Retry-After 头，退避后重试"
        if 500 <= status <= 599:
            return Decision.RETRY, f"HTTP {status} 服务端过载/故障，可重试"
        if status in (400, 422):
            return Decision.FATAL, f"HTTP {status} 请求体有误，需本地修复"
        return Decision.FATAL, f"HTTP {status} 未预期状态，默认放弃"

    if isinstance(exc, httpx.TimeoutException):
        return Decision.RETRY, "请求超时，可有限重试"

    if isinstance(exc, httpx.ConnectError):
        return Decision.RETRY, "连接失败，可有限重试"

    return Decision.FATAL, f"未分类异常（{type(exc).__name__}），默认放弃"
