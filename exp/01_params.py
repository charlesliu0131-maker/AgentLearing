import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx

from app.config import Settings
from app.llm.client import LLMClient, LLMHTTPError

PROMPT = "用一句话介绍杭州西湖。"


def _first_30(text: str) -> str:
    return text.replace("\n", " ")[:30]


def main() -> int:
    settings = Settings()
    client = LLMClient(settings)
    messages = [{"role": "user", "content": PROMPT}]

    runs = [
        ("temperature=0 (第1次)", {"temperature": 0.0}),
        ("temperature=0 (第2次)", {"temperature": 0.0}),
        ("temperature=0.7 (第1次)", {"temperature": 0.7}),
        ("temperature=0.7 (第2次)", {"temperature": 0.7}),
        ("temperature=1.5 (第1次)", {"temperature": 1.5}),
        ("temperature=1.5 (第2次)", {"temperature": 1.5}),
        ("max_tokens=20", {"temperature": 0.0, "max_tokens": 20}),
    ]

    results: dict[str, str] = {}
    rows: list[tuple[str, int, str, str]] = []

    try:
        for label, kwargs in runs:
            result = client.chat(messages, **kwargs)
            results[label] = result.text
            rows.append((label, len(result.text), result.finish_reason, _first_30(result.text)))
    except LLMHTTPError as exc:
        print(f"请求失败: HTTP {exc.status_code}: {exc.body}", file=sys.stderr)
        return 1
    except httpx.HTTPError as exc:
        print(f"请求失败: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    print(f"prompt: {PROMPT}")
    print()
    print(f"{'参数':<22} | {'长度':>4} | {'finish_reason':<13} | 前 30 字")
    print(f"{'-' * 22}-+-{'-' * 4}-+-{'-' * 13}-+-{'-' * 30}")
    for label, length, finish_reason, preview in rows:
        print(f"{label:<22} | {length:>4} | {finish_reason:<13} | {preview}")

    print()
    same = results["temperature=0 (第1次)"] == results["temperature=0 (第2次)"]
    if same:
        print("两次相同只说明本次调用路径一致，不能据此认为 temperature=0 是确定的；"
              "同一请求在批处理/多副本下仍可能漂移。")
    else:
        print("两次不同，直接证明 temperature=0 不代表可复现：浮点累加顺序与批处理依赖会影响 logits。")

    return 0


if __name__ == "__main__":
    sys.exit(main())
