import sys
import time

import httpx
from pydantic import ValidationError

from app.config import Settings
from app.llm.client import LLMClient, LLMHTTPError
from app.llm.streaming import stream_chat


MISSING_CONFIG_MSG = "缺少配置 deepseek_api_key，请在 .env 中设置后重试"


def _read_settings() -> Settings | None:
    """唯一的配置读取入口：缺字段时打印人话，返回 None，不甩 traceback。"""
    try:
        return Settings()
    except ValidationError:
        print(MISSING_CONFIG_MSG, file=sys.stderr)
        return None


def _make_client() -> LLMClient | None:
    settings = _read_settings()
    if settings is None:
        return None
    if not settings.deepseek_api_key:
        print(MISSING_CONFIG_MSG, file=sys.stderr)
        return None
    return LLMClient(settings)


def ping() -> int:
    settings = _read_settings()
    if settings is None:
        return 1

    print(f"model={settings.default_model}")
    print(f"base_url={settings.deepseek_base_url}")
    print(f"key={'set' if settings.deepseek_api_key else 'missing'}")
    return 0 if settings.deepseek_api_key else 1


def chat(prompt: str) -> int:
    client = _make_client()
    if client is None:
        return 1

    try:
        result = client.chat([{"role": "user", "content": prompt}])
    except LLMHTTPError as exc:
        print(f"请求失败: HTTP {exc.status_code}: {exc.body}", file=sys.stderr)
        return 1
    except httpx.HTTPError as exc:
        print(f"请求失败: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    print(result.text)
    print(
        f"tokens={result.prompt_tokens}+{result.completion_tokens}"
        f" / latency={result.latency_ms:.0f}ms"
        f" / model={result.model}"
        f" / finish={result.finish_reason}"
    )
    return 0


def chat_stream(prompt: str) -> int:
    client = _make_client()
    if client is None:
        return 1

    start = time.perf_counter()
    try:
        stream = stream_chat(client, [{"role": "user", "content": prompt}])
        for chunk in stream:
            print(chunk, end="", flush=True)
    except LLMHTTPError as exc:
        print(f"\n请求失败: HTTP {exc.status_code}: {exc.body}", file=sys.stderr)
        return 1
    except httpx.HTTPError as exc:
        print(f"\n请求失败: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    latency_ms = (time.perf_counter() - start) * 1000

    print()
    usage = stream.usage
    print(
        f"tokens={usage.get('prompt_tokens', 0)}+{usage.get('completion_tokens', 0)}"
        f" / latency={latency_ms:.0f}ms"
    )
    return 0


def main() -> int:
    args = sys.argv[1:]
    if args == ["ping"]:
        return ping()
    if args[:1] == ["chat"]:
        rest = args[1:]
        streaming = "--stream" in rest
        prompt = " ".join(arg for arg in rest if arg != "--stream").strip()
        if not prompt:
            print("用法: python cli.py chat [--stream] <消息>", file=sys.stderr)
            return 1
        return chat_stream(prompt) if streaming else chat(prompt)

    print("用法: python cli.py ping | python cli.py chat [--stream] <消息>", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
