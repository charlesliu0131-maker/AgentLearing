"""D01 任务 5 · 失败分类实验（真跑 + mock，打印分类表）。

覆盖：
- 真跑：坏 key → HTTP 状态码 → classify()；不存在的模型名 → 状态码 → classify()；
- mock：httpx.MockTransport 模拟 429（带 Retry-After）与连接超时 → classify()。

打印表：case | status | decision | reason。

运行：cd Coding/CH1-D01 && ../.venv/bin/python exp/02_failures.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx
from pydantic import ValidationError

from app.config import Settings
from app.llm.client import LLMClient, LLMHTTPError
from app.llm.errors import classify

MESSAGES = [{"role": "user", "content": "ping"}]

# 故意无效的 key（仅本脚本内联使用）；字符串本身不含真实密钥前缀。
BAD_KEY = "invalid-key-for-failure-demo"
MOCK_KEY = "unit-test-fake-key"


def _run(call) -> tuple[str, str, str]:
    """执行一次预期失败的调用，返回 (status, decision, reason)。"""
    try:
        call()
    except Exception as exc:  # 实验脚本的职责就是展示各类异常如何被分类
        decision, reason = classify(exc)
        status = str(exc.status_code) if isinstance(exc, LLMHTTPError) else "-"
        return status, decision.value, reason
    return "-", "UNEXPECTED", "调用竟然成功，与预期不符"


def main() -> int:
    try:
        Settings()  # 仅用于确认 .env 里有真实 key（「坏模型」用例需要有效 key）
    except ValidationError:
        print("缺少配置 deepseek_api_key，请在 Coding/.env 中设置后重试", file=sys.stderr)
        return 1

    # 1) 真跑：坏 key。显式传入无效 key，覆盖 .env 中的真实 key；任何输出都不打印 key。
    def bad_key() -> None:
        LLMClient(Settings(deepseek_api_key=BAD_KEY)).chat(MESSAGES, max_tokens=16)

    # 2) 真跑：不存在的模型名（真实 key + 故意写错的 default_model）。
    def bad_model() -> None:
        LLMClient(Settings(default_model="no-such-model-d01")).chat(MESSAGES, max_tokens=16)

    # 3) mock：429 + Retry-After 头（不触网）。
    def mock_429() -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                429,
                json={"error": {"message": "rate limited"}},
                headers={"Retry-After": "2"},
            )

        LLMClient(
            Settings(deepseek_api_key=MOCK_KEY),
            transport=httpx.MockTransport(handler),
        ).chat(MESSAGES, max_tokens=16)

    # 4) mock：连接超时（不触网）。
    def mock_timeout() -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectTimeout("simulated connect timeout", request=request)

        LLMClient(
            Settings(deepseek_api_key=MOCK_KEY),
            transport=httpx.MockTransport(handler),
        ).chat(MESSAGES, max_tokens=16)

    rows = [
        ("真·坏 key", _run(bad_key)),
        ("真·不存在模型", _run(bad_model)),
        ("mock·429", _run(mock_429)),
        ("mock·连接超时", _run(mock_timeout)),
    ]

    print(f"{'case':<18} | {'status':<7} | {'decision':<9} | reason")
    print("-" * 86)
    for case, (status, decision, reason) in rows:
        print(f"{case:<18} | {status:<7} | {decision:<9} | {reason}")

    # 附加证据：429 的 Retry-After 确实被读进异常对象（再跑一次纯内存 mock）
    try:
        mock_429()
    except LLMHTTPError as exc:
        print(f"\nRetry-After 读取证据：status={exc.status_code} retry_after={exc.retry_after!r}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
