import sys

import httpx
from pydantic import ValidationError

from app.config import Settings
from app.llm.client import LLMClient, LLMHTTPError


MISSING_CONFIG_MSG = "缺少配置 deepseek_api_key，请在 .env 中设置后重试"


def _read_settings() -> Settings | None:
    """唯一的配置读取入口：缺字段时打印人话，返回 None，不甩 traceback。"""
    try:
        return Settings()
    except ValidationError:
        print(MISSING_CONFIG_MSG, file=sys.stderr)
        return None


def ping() -> int:
    settings = _read_settings()
    if settings is None:
        return 1

    print(f"model={settings.default_model}")
    print(f"base_url={settings.deepseek_base_url}")
    print(f"key={'set' if settings.deepseek_api_key else 'missing'}")
    return 0 if settings.deepseek_api_key else 1


def chat(prompt: str) -> int:
    settings = _read_settings()
    if settings is None:
        return 1
    if not settings.deepseek_api_key:
        print(MISSING_CONFIG_MSG, file=sys.stderr)
        return 1

    client = LLMClient(settings)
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


def main() -> int:
    args = sys.argv[1:]
    if args == ["ping"]:
        return ping()
    if args[:1] == ["chat"]:
        prompt = " ".join(args[1:]).strip()
        if not prompt:
            print("用法: python cli.py chat <消息>", file=sys.stderr)
            return 1
        return chat(prompt)

    print("用法: python cli.py ping | python cli.py chat <消息>", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
