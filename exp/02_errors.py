import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pydantic import ValidationError

from app.config import Settings
from app.llm.client import LLMClient, LLMHTTPError
from app.llm.errors import classify

MESSAGES = [{"role": "user", "content": "用一句话介绍杭州西湖。"}]
LONG_PROMPT = "西湖" * 100_000  # 20 万字符


def _one_line(text: str, limit: int = 120) -> str:
    return " ".join(text.split())[:limit]


def run_case(label: str, call) -> int | None:
    """执行一次必失败的调用，打印 HTTP 状态/异常类型 → 决策 + 原因；返回生效的 HTTP 状态码。"""
    try:
        call()
    except Exception as exc:
        decision, reason = classify(exc)
        if isinstance(exc, LLMHTTPError):
            print(f"[{label}] {exc.status_code} / {type(exc).__name__} → {decision} + {reason}")
            print(f"    body: {_one_line(exc.body)}")
            return exc.status_code
        print(f"[{label}] {type(exc).__name__} → {decision} + {reason}")
        print(f"    detail: {_one_line(str(exc))}")
        return None
    print(f"[{label}] 未触发错误：请求成功（与预期不符）")
    return None


def main() -> int:
    try:
        Settings()
    except ValidationError:
        print("缺少配置 deepseek_api_key，请在 .env 中设置后重试", file=sys.stderr)
        return 1

    def wrong_key() -> None:
        settings = Settings()
        settings.deepseek_api_key = "sk-wrong"
        LLMClient(settings).chat(MESSAGES, max_tokens=16)

    def bad_model() -> None:
        LLMClient(Settings()).chat(MESSAGES, model="no-such-model", max_tokens=16)

    def long_prompt() -> None:
        LLMClient(Settings()).chat([{"role": "user", "content": LONG_PROMPT}], max_tokens=16)

    def bad_base_url() -> None:
        settings = Settings()
        settings.deepseek_base_url = "https://no-such-domain.invalid"
        LLMClient(settings, timeout_s=10.0).chat(MESSAGES, max_tokens=16)

    cases = [
        ("错 key", wrong_key),
        ("不存在的 model", bad_model),
        ("超长 prompt", long_prompt),
        ("错误 base_url", bad_base_url),
    ]

    statuses = {label: run_case(label, call) for label, call in cases}

    if statuses["不存在的 model"] == 401 or statuses["超长 prompt"] == 401:
        print()
        print("注意：当前 .env 里的 key 无效，401 在模型/请求体校验之前返回，")
        print("后两类错误被提前拦截；换成有效 key 重跑，才能看到 404 / 400(413)。")

    return 0


if __name__ == "__main__":
    sys.exit(main())
