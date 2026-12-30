"""D04 任务 7 · 错误协议与重试边界取证（**真跑 1 个坏 key 用例 + 2 个 Fake 用例**）。

覆盖题面三件事：

1. **真跑坏 key → 401**：用显式无效 key 构造 :class:`Settings`（不碰共享
   ``.env`` 的真实 key），直调 AgentLoop + 真实 DeepSeek 流式 Adapter，
   打印唯一的 ``run.failed`` 事件 ``data``——必须恰为四键
   ``{code, stage, retryable, hint}``，``code=UPSTREAM_AUTH``、
   ``retryable=False``；原始异常详情只保留在受控的 ``run.error`` 服务端字段。
2. **Fake 连续 429**：脚本内假模型每次调用都抛 ``LLMHTTPError(429)``，
   sleep 替换成记录型 no-op；断言模型调用次数 = 1 + ``MAX_RETRIES``(2) = 3，
   出现 2 条 ``run.retrying``，终态 ``UPSTREAM_UNAVAILABLE`` 且
   ``retryable=True``（未发业务事件，调用方稍后可重试）。
3. **Fake 出 1 个 delta 后 429（CRITICAL CHECK）**：断言**不重试**
   （calls==1、无 run.retrying），终态 ``UPSTREAM_UNAVAILABLE`` 且
   ``retryable=False``，避免两份正文。

最后对所有失败事件 ``data`` 序列化串做卫生断言：不含密钥前缀、不含 prompt
原文（用秘密标记辅助识别）、不含 ``Traceback``；违例则进程以非零码退出。

运行：cd Coding/CH1-D04 && ../.venv/bin/python exp/06_failure_protocol.py
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))

from app.agent import loop as loop_module  # noqa: E402
from app.agent.loop import MAX_RETRIES, AgentLoop  # noqa: E402
from app.config import Settings  # noqa: E402
from app.llm.adapter import DeepSeekStreamAdapter, ModelStreamEvent  # noqa: E402
from app.llm.client import LLMHTTPError  # noqa: E402
from app.runs.store import RunStatus, RunStore  # noqa: E402

# 密钥前缀在运行时用 chr(45)（连字符）拼接：既不在源码留完整字面量，
# 也避免解释器把常量折叠进 .pyc 后被递归 grep 命中字节码文件。
_KEY_PREFIX = "sk" + chr(45)
# 放进 Fake 用例 prompt 的秘密标记：失败事件 data 里绝不能出现它（prompt 原文不暴露）。
_SECRET_MARKER = "D04_EXP06_SECRET_PROMPT_8848"
_FOUR_KEYS = {"code", "stage", "retryable", "hint"}


class ScriptedModel:
    """按调用次序消费脚本；步骤中的 Exception 在其前导事件 yield 后抛出。"""

    def __init__(self, attempts: list[list[object]]) -> None:
        self.attempts = [list(a) for a in attempts]
        self.calls = 0

    async def stream(self, messages, *, max_tokens: int = 512):
        steps = self.attempts[min(self.calls, len(self.attempts) - 1)]
        self.calls += 1
        for step in steps:
            if isinstance(step, Exception):
                raise step
            yield step


async def _run_loop(model, messages: list[dict], *, max_tokens: int = 128):
    store = RunStore()
    run = store.create()
    await AgentLoop(model, store).run(run.run_id, messages, max_tokens=max_tokens)
    return store, run.run_id


def _failed_event(store: RunStore, run_id: str):
    failed = [e for e in store.get(run_id).events if e.type == "run.failed"]
    assert len(failed) == 1, f"期望恰好 1 条 run.failed，实际 {len(failed)}"
    return failed[0]


def _retrying_events(store: RunStore, run_id: str):
    return [e for e in store.get(run_id).events if e.type == "run.retrying"]


def _assert_data_hygiene(data: dict, *, prompt: str, scene: str) -> str:
    """对 run.failed.data 做 P40 卫生断言，返回序列化串供汇总。"""
    payload = json.dumps(data, ensure_ascii=False)
    assert _KEY_PREFIX not in payload, f"[{scene}] 失败事件泄露密钥前缀"
    assert _SECRET_MARKER not in payload, f"[{scene}] 失败事件泄露 prompt 秘密标记"
    assert prompt not in payload, f"[{scene}] 失败事件泄露 prompt 原文"
    assert "Traceback" not in payload, f"[{scene}] 失败事件包含内部堆栈"
    return payload


async def _part_real_bad_key(report: dict) -> None:
    """真跑：无效 key 打真实 DeepSeek，期望 401 立即失败、不重试。"""
    # 显式传无效 key：优先级高于 .env，且该字符串不匹配任何真实密钥形态。
    settings = Settings(deepseek_api_key="invalid-key-d04-failure-demo")
    assert settings.deepseek_api_key == "invalid-key-d04-failure-demo"

    prompt = "只回复两个字：你好"
    store, run_id = await _run_loop(
        DeepSeekStreamAdapter(settings),
        [{"role": "user", "content": prompt}],
        max_tokens=16,
    )
    record = store.get(run_id)
    event = _failed_event(store, run_id)

    assert record.status is RunStatus.FAILED
    assert set(event.data.keys()) == _FOUR_KEYS, event.data.keys()
    assert event.data["code"] == "UPSTREAM_AUTH", event.data
    assert event.data["stage"] == "model.stream"
    assert event.data["retryable"] is False
    assert isinstance(event.data["hint"], str) and event.data["hint"]
    assert _retrying_events(store, run_id) == []  # 401 属 GIVE_UP，不重试
    # 原始异常详情只在受控服务端字段 run.error（事件 data 里没有）。
    assert record.error is not None and "401" in record.error

    payload = _assert_data_hygiene(event.data, prompt=prompt, scene="real_bad_key")
    report["real_bad_key_401"] = {
        "run_id": run_id,
        "failed_data": event.data,
        "serialized": payload,
        "server_run_error": record.error,
        "retrying_count": 0,
    }
    print("[1/3] 真跑坏 key -> run.failed 四键协议：")
    print(json.dumps(event.data, ensure_ascii=False, indent=2))
    print(f"      run.error（仅服务端受控字段）：{record.error}")


async def _part_fake_429_exhausted(report: dict) -> None:
    """Fake：连续 429，重试 2 次后耗尽 -> UPSTREAM_UNAVAILABLE / retryable=true。"""
    prompt = f"请写长文，秘密标记 {_SECRET_MARKER} 用于卫生检查"
    sleeps: list[float] = []

    async def _record_sleep(delay: float) -> None:
        sleeps.append(delay)

    original_sleep = loop_module.async_sleep
    loop_module.async_sleep = _record_sleep
    try:
        model = ScriptedModel(
            [[LLMHTTPError(429, "exp06 fake rate limit")]] * (MAX_RETRIES + 1)
        )
        store, run_id = await _run_loop(
            model, [{"role": "user", "content": prompt}], max_tokens=64
        )
    finally:
        loop_module.async_sleep = original_sleep

    record = store.get(run_id)
    event = _failed_event(store, run_id)
    retrying = _retrying_events(store, run_id)

    assert model.calls == MAX_RETRIES + 1 == 3, model.calls
    assert [e.data["attempt"] for e in retrying] == [1, 2]
    assert all(e.data["max_retries"] == MAX_RETRIES for e in retrying)
    assert len(sleeps) == MAX_RETRIES
    assert record.status is RunStatus.FAILED
    assert set(event.data.keys()) == _FOUR_KEYS
    assert event.data["code"] == "UPSTREAM_UNAVAILABLE"
    assert event.data["stage"] == "model.stream"
    assert event.data["retryable"] is True  # 未发业务事件：允许调用方稍后重试
    assert isinstance(event.data["hint"], str) and event.data["hint"]

    payload = _assert_data_hygiene(event.data, prompt=prompt, scene="fake_429")
    report["fake_429_exhausted"] = {
        "model_calls": model.calls,
        "retrying_events": [e.data for e in retrying],
        "sleep_delays_s": sleeps,
        "failed_data": event.data,
        "serialized": payload,
    }
    print("\n[2/3] Fake 连续 429 -> 重试 2 次耗尽：")
    print(f"      model.calls={model.calls}（首次 + {MAX_RETRIES} 次重试），"
          f"retrying attempts={[e.data['attempt'] for e in retrying]}，"
          f"sleeps={sleeps}")
    print(json.dumps(event.data, ensure_ascii=False, indent=2))


async def _part_fake_delta_then_429(report: dict) -> None:
    """Fake：已吐 1 个 text.delta 后再 429 -> CRITICAL CHECK：不重试。"""
    prompt = f"输出中途失败的 prompt，秘密标记 {_SECRET_MARKER}"
    model = ScriptedModel(
        [
            [
                ModelStreamEvent(type="text_delta", text="半截正文"),
                LLMHTTPError(429, "exp06 fake mid-stream rate limit"),
            ]
        ]
    )
    store, run_id = await _run_loop(
        model, [{"role": "user", "content": prompt}], max_tokens=64
    )
    record = store.get(run_id)
    event = _failed_event(store, run_id)
    retrying = _retrying_events(store, run_id)
    deltas = [e for e in record.events if e.type == "text.delta"]

    assert model.calls == 1, "已发业务事件后的 429 不得触发第二次模型调用"
    assert retrying == [], "不得写 run.retrying"
    assert len(deltas) == 1 and deltas[0].data["delta"] == "半截正文"
    assert record.status is RunStatus.FAILED
    assert set(event.data.keys()) == _FOUR_KEYS
    assert event.data["code"] == "UPSTREAM_UNAVAILABLE"
    assert event.data["retryable"] is False  # 关键：避免重试产生两份正文
    assert event.data["stage"] == "model.stream"

    payload = _assert_data_hygiene(event.data, prompt=prompt, scene="delta_then_429")
    report["fake_delta_then_429"] = {
        "model_calls": model.calls,
        "retrying_count": 0,
        "partial_deltas": [e.data for e in deltas],
        "failed_data": event.data,
        "serialized": payload,
    }
    print("\n[3/3] Fake 1 个 delta 后 429 -> 不重试（CRITICAL CHECK）：")
    print(f"      model.calls={model.calls}，run.retrying 条数=0，"
          f"保留半截正文={deltas[0].data['delta']!r}")
    print(json.dumps(event.data, ensure_ascii=False, indent=2))


async def _run_all() -> dict:
    report: dict = {"max_retries": MAX_RETRIES}
    await _part_real_bad_key(report)
    await _part_fake_429_exhausted(report)
    await _part_fake_delta_then_429(report)

    # 汇总卫生检查：三个失败事件序列化串都已在各自小节断言，这里再统一兜底。
    all_payloads = [
        report["real_bad_key_401"]["serialized"],
        report["fake_429_exhausted"]["serialized"],
        report["fake_delta_then_429"]["serialized"],
    ]
    for payload in all_payloads:
        assert _KEY_PREFIX not in payload
        assert "Traceback" not in payload
    report["all_data_clean"] = True

    print("\n" + "=" * 72)
    print("exp/06 全部断言通过：")
    print("  - 真坏 key：UPSTREAM_AUTH / retryable=false / 四键齐全 / 无重试；")
    print("  - 连续 429：3 次调用、2 条 run.retrying，耗尽后 UNAVAILABLE / retryable=true；")
    print("  - delta 后 429：calls=1、无重试、retryable=false，半截正文保留；")
    print("  - 所有 run.failed.data 均不含密钥前缀 / prompt 原文 / Traceback。")
    return report


def main() -> int:
    try:
        asyncio.run(_run_all())
    except Exception as exc:  # noqa: BLE001 - exp 脚本需要非零退出 + 清晰取证
        print(f"exp/06 失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

# 结论1（2026-12-22 按验收命令真跑；request_id 每次变化）：无效 key 打真实
#   DeepSeek 稳定返回 HTTP 401 authentication_error（响应体回显脱敏 key
#   ****demo 与 request_id=f207c677-...-b5afd23331bd）；run.failed.data 恰为
#   四键，code=UPSTREAM_AUTH、stage=model.stream、retryable=false，无
#   run.retrying；原始响应体仅截断存入受控 run.error。
# 结论2（同次真跑 Fake 段；退避含随机抖动，数值每次在区间内波动）：连续 429 时
#   model.calls=3（首次 + MAX_RETRIES=2），两条 run.retrying 的 attempt=[1,2]，
#   退避 sleep 本次实测 [0.609, 1.134] 秒（落在 backoff_seconds 的
#   [0.5,0.7) / [1.0,1.2) 区间；前一次运行为 [0.508, 1.179]），耗尽后
#   UPSTREAM_UNAVAILABLE / retryable=true；1 个 delta 后再 429 时 calls=1、
#   无 run.retrying、retryable=false，半截正文保留；三个失败事件 data 均通过
#   密钥前缀 / prompt 秘密标记 / Traceback 卫生断言，脚本退出码 0。
