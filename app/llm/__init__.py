"""LLM 调用层：统一入口、异常类型、错误分类。"""

from app.llm.adapter import ModelEvent, StreamingModel, create_streaming_model
from app.llm.client import (
    ChatResult,
    LLMClient,
    LLMHTTPError,
    ResponseParseError,
)
from app.llm.errors import Decision, classify

__all__ = [
    "ChatResult",
    "LLMClient",
    "LLMHTTPError",
    "ResponseParseError",
    "Decision",
    "classify",
    "ModelEvent",
    "StreamingModel",
    "create_streaming_model",
]
