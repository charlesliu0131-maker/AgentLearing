"""D01 任务 4 · 参数实验（真跑，消耗极少量 token）。

两件事：
1. 同一 prompt 在 temperature = 0.0 / 0.2 / 1.0 下各跑 2 次（max_tokens=60），
   打印「两次输出是否完全相同」与文本摘要；
2. 用长文 prompt + max_tokens=16 强制截断，打印 finish_reason（预期 length），
   并断言截断结果不能被当作完整结果。

真实环境注记（2026-12 联调实测）：当前默认模型 deepseek-flash 是「推理 + 回答」
混合模型，响应 message 里除 content 外还有 reasoning_content，usage 里有
completion_tokens_details.reasoning_tokens。同一个简单 prompt 实测：
- 默认思考开启、max_tokens=16：16 个 completion token 全部是 reasoning_tokens，
  content=""，finish_reason="length"；
- 默认思考开启、max_tokens=60：60 个 token 仍全部耗在 reasoning_content 上，
  content=""，温度对比会退化成两个空串「假相同」；
- 传厂商扩展参数 thinking={"type": "disabled"}（经 LLMClient.chat 的
  extra_body 透传，实测 HTTP 200 且 reasoning_tokens=0）后，60/16 的预算才
  真正作用于最终答案。
因此本实验统一关闭思考，以对齐讲义「max_tokens 控制最终回答长度」的前提；
client 仍严格只解析 message.content，不把 reasoning_content 当答案。

运行：cd Coding/CH1-D01 && ../.venv/bin/python exp/01_params.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pydantic import ValidationError

from app.config import Settings
from app.llm.client import LLMClient, LLMHTTPError

PROMPT = "用两句话介绍杭州西湖，每句不超过 25 个字。"
# 明确要求长篇输出，确保 max_tokens=16 时一定在自然结束前撞到输出上限。
LONG_PROMPT = "请写一篇约 500 字的杭州西湖详细导游词，分五个自然段，包含历史、主要景点与交通方式。"

# deepseek-flash 厂商扩展：关闭默认推理链（实测 HTTP 200，reasoning_tokens=0）。
THINK_OFF = {"thinking": {"type": "disabled"}}


def _one(client: LLMClient, temperature: float, max_tokens: int, prompt: str):
    return client.chat(
        [{"role": "user", "content": prompt}],
        max_tokens=max_tokens,
        temperature=temperature,
        extra_body=THINK_OFF,
    )


def main() -> int:
    try:
        settings = Settings()
    except ValidationError:
        print("缺少配置 deepseek_api_key，请在 Coding/.env 中设置后重试", file=sys.stderr)
        return 1

    client = LLMClient(settings)
    print(f"model={settings.default_model}  base_url={settings.deepseek_base_url}")
    print("已通过 extra_body 传 thinking={'type': 'disabled'} 关闭默认推理，"
          "避免小 max_tokens 被 reasoning tokens 占满导致 content 为空。")

    print("\n== 温度对比：同一 prompt 各跑 2 次，max_tokens=60 ==")
    print(f"{'temp':>5} | {'两次完全相同':<12} | {'finish(1/2)':<22} | 第1次摘要 / 第2次摘要")
    print("-" * 108)
    for temp in (0.0, 0.2, 1.0):
        try:
            r1 = _one(client, temp, 60, PROMPT)
            r2 = _one(client, temp, 60, PROMPT)
        except LLMHTTPError as exc:
            print(f"{temp:>5} | 调用失败 HTTP {exc.status_code}: {exc.body[:160]}")
            return 2
        same = r1.text == r2.text
        preview1 = " ".join(r1.text.split())[:24]
        preview2 = " ".join(r2.text.split())[:24]
        finish_pair = f"{r1.finish_reason}/{r2.finish_reason}"
        print(
            f"{temp:>5} | {('是' if same else '否'):<12} | "
            f"{finish_pair:<22} | {preview1!r} / {preview2!r}"
        )

    print("\n== 截断实验：长文 prompt + max_tokens=16 ==")
    try:
        truncated = _one(client, 0.0, 16, LONG_PROMPT)
    except LLMHTTPError as exc:
        print(f"截断实验调用失败 HTTP {exc.status_code}: {exc.body[:200]}")
        return 2

    print(f"finish_reason     = {truncated.finish_reason!r}")
    print(f"completion_tokens = {truncated.completion_tokens}")
    print(f"text 长度         = {len(truncated.text)}")
    print(f"text 片段         = {truncated.text!r}")

    # 验收断言：必须是 length，且 length != 完整结束的 stop（截断结果不得当完整结果）
    assert truncated.finish_reason == "length", (
        f"预期 max_tokens=16 触发 length，实际 {truncated.finish_reason!r}；"
        "可加长 prompt（仍保持 max_tokens=16）"
    )
    assert truncated.finish_reason != "stop", (
        "finish_reason=length 的截断结果不得被当作完整结果"
    )
    print("断言通过：finish_reason == 'length'，该结果只能按截断 / 不完整处理，不能当完整答案解析。")
    return 0


if __name__ == "__main__":
    sys.exit(main())

# 结论1：关闭推理后 temperature=0.0 两次输出通常最稳定但不保证逐字相同（服务端采样/批处理仍可能引入差异），0.2 起出现措辞变化，1.0 发散更明显。
# 结论2：长文 prompt 配 max_tokens=16 稳定触发 finish_reason='length' 且只产出半句；length 是未完成信号，上层必须续写/重试或按失败处理，禁止当成完整结果解析。
