"""D02 任务 5 · 真实供应商流式观察实验（真跑，消耗极少量 token）。

与 tests/test_adapter.py 的 MockTransport 不同，本脚本直连 DeepSeek 真实 SSE
端点，并用当天新写的 ``app.llm.streaming.SSEDecoder`` 逐块解帧，回答讲义 P16
的观察清单：

- 总 chunk 数（可解析 JSON）、``text.delta``（非空 content）数；
- **空 content chunk** 数（首帧 role / content=None / content="" —— Adapter
  按设计不会把它们变成 ModelStreamEvent，但观察脚本必须能看见并分类）；
- **usage-only chunk** 数（``choices`` 缺失或为空、只有 usage 的末帧）；
- ``finish_reason``（stop / length 原样记录）；
- **TTFT**：从发起请求到收到第一个非空 content 的毫秒数；总耗时；
- 打印前 5 帧**原始 data 字符串**（截断到 120 字，不做美化重序列化）。

真实环境注记沿用 D01：deepseek-flash 默认开思考，小 max_tokens 会被
reasoning tokens 吃光导致 content 为空，因此本实验固定透传
``thinking={"type": "disabled"}``。另尝试 ``stream_options={"include_usage": True}``
索取 usage 末帧；若供应商对该参数返回 400，则打印精确错误并自动降级为不带
stream_options 重跑一次（这是**实验脚本**的一次性探测；Adapter 内部仍然
不重试 / 不重连 / sleep）。

运行：cd Coding/CH1-D02 && ../.venv/bin/python exp/03_vendor_stream.py
"""

import asyncio
import json
import sys
import time
from pathlib import Path

import httpx
from pydantic import ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import Settings  # noqa: E402
from app.llm.streaming import SSEDecoder  # noqa: E402

PROMPT = (
    "请分三点介绍杭州西湖的四季景色（春游苏堤、夏赏荷花、秋看月与冬观雪），"
    "每点约 50 字，总字数 150 字以上，用中文回答。"
)
MAX_TOKENS = 320
# D01 已实测 HTTP 200 的厂商扩展：关闭 flash 默认推理链，避免预算被 reasoning 吃光。
THINK_OFF = {"type": "disabled"}
# 索取 OpenAI 兼容协议的 usage-only 末帧；是否被接受以真实运行为准。
USAGE_OPTION = {"include_usage": True}

PREVIEW_FRAMES = 5
DATA_TRUNCATE = 120


async def _attempt(settings: Settings, *, include_usage_option: bool) -> dict:
    """发起一次真实流式调用并完成分类统计；返回统计 / 错误记录。"""
    url = f"{settings.deepseek_base_url.rstrip('/')}/chat/completions"
    headers = {
        "Authorization": f"Bearer {settings.deepseek_api_key}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
    }
    payload = {
        "model": settings.default_model,
        "messages": [{"role": "user", "content": PROMPT}],
        "max_tokens": MAX_TOKENS,
        "stream": True,
        "thinking": THINK_OFF,
    }
    if include_usage_option:
        payload["stream_options"] = USAGE_OPTION

    stats = {
        "ok": False,
        "include_usage_option": include_usage_option,
        "frames_total": 0,
        "json_chunks": 0,
        "text_deltas": 0,
        "text_chars": 0,
        "empty_content_chunks": 0,
        "reasoning_chunks": 0,
        "usage_only_chunks": 0,
        "usage_frames": 0,
        "other_no_choice_chunks": 0,
        "done_markers": 0,
        "bad_json_frames": 0,
        "finish_reasons": [],
        "usage": None,
        "ttft_ms": None,
        "total_ms": None,
        "dropped_residual_lines": 0,
        "assembled_preview": "",
    }
    first_frames: list[str] = []
    assembled: list[str] = []

    decoder = SSEDecoder()
    t0 = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=settings.timeout_s) as client:
            async with client.stream(
                "POST", url, headers=headers, json=payload
            ) as response:
                if response.status_code != 200:
                    body = (await response.aread()).decode("utf-8", "replace")
                    stats["status"] = response.status_code
                    stats["body"] = body[:400]
                    stats["total_ms"] = round((time.perf_counter() - t0) * 1000, 1)
                    return stats

                async for raw_chunk in response.aiter_bytes():
                    for frame in decoder.feed(raw_chunk):
                        stats["frames_total"] += 1
                        data = frame.data

                        if len(first_frames) < PREVIEW_FRAMES:
                            first_frames.append(data)
                            one_line = data.replace("\r", "\\r").replace("\n", "\\n")
                            print(
                                f"  帧{len(first_frames)} (seq={frame.seq}, "
                                f"event={frame.event or '<空>'}): "
                                f"{one_line[:DATA_TRUNCATE]}"
                            )
                            # 原始 JSON 的键顺序把 choices 放在长信封字段之后，
                            # 120 字截断可能还看不到 delta；补一行同帧解析摘要，
                            # 不改变上面「原始 data 截断 120 字」的要求。
                            try:
                                preview_obj = json.loads(data)
                                preview_choices = preview_obj.get("choices")
                                if (
                                    isinstance(preview_choices, list)
                                    and preview_choices
                                    and isinstance(preview_choices[0], dict)
                                ):
                                    preview_delta = preview_choices[0].get("delta")
                                    preview_delta = (
                                        preview_delta
                                        if isinstance(preview_delta, dict)
                                        else {}
                                    )
                                    summary = (
                                        f"content={preview_delta.get('content')!r} "
                                        f"finish={preview_choices[0].get('finish_reason')!r} "
                                        f"usage={preview_obj.get('usage')!r}"
                                    )
                                else:
                                    summary = f"无 choices，usage={preview_obj.get('usage')!r}"
                            except (ValueError, TypeError):
                                summary = "非 JSON data（如 [DONE] 标记）"
                            print(f"      └ 解析摘要: {summary[:180]}")

                        stripped = data.strip()
                        if not stripped:
                            stats["bad_json_frames"] += 0  # 空 data 帧不计坏 JSON
                            continue
                        if stripped == "[DONE]":
                            stats["done_markers"] += 1
                            continue
                        try:
                            chunk = json.loads(stripped)
                        except (ValueError, TypeError):
                            stats["bad_json_frames"] += 1
                            continue
                        if not isinstance(chunk, dict):
                            stats["bad_json_frames"] += 1
                            continue

                        stats["json_chunks"] += 1
                        # usage 可能独立成帧，也可能像 DeepSeek 这样挂在 finish
                        # 同帧（该帧 choices 仍在）；两种位置都如实记录。
                        frame_usage = chunk.get("usage")
                        if isinstance(frame_usage, dict) and frame_usage:
                            stats["usage_frames"] += 1
                            stats["usage"] = frame_usage
                        choices = chunk.get("choices")
                        choice = (
                            choices[0]
                            if isinstance(choices, list) and choices
                            and isinstance(choices[0], dict)
                            else None
                        )

                        if choice is not None:
                            delta = choice.get("delta")
                            delta = delta if isinstance(delta, dict) else {}
                            content = delta.get("content")
                            if isinstance(content, str) and content != "":
                                if stats["ttft_ms"] is None:
                                    stats["ttft_ms"] = round(
                                        (time.perf_counter() - t0) * 1000, 1
                                    )
                                stats["text_deltas"] += 1
                                stats["text_chars"] += len(content)
                                assembled.append(content)
                            else:
                                # 首帧 role / content=None / content="" 都落这里。
                                stats["empty_content_chunks"] += 1

                            reasoning = delta.get("reasoning_content")
                            if isinstance(reasoning, str) and reasoning != "":
                                # 只计数、不把推理内容当正文拼接（D01 纪律延续）。
                                stats["reasoning_chunks"] += 1

                            finish_reason = choice.get("finish_reason")
                            if finish_reason:
                                stats["finish_reasons"].append(str(finish_reason))
                        else:
                            # choices 缺失或为空列表：只有此时才计为严格意义的
                            # usage-only chunk（usage 独立末帧）。
                            if isinstance(frame_usage, dict) and frame_usage:
                                stats["usage_only_chunks"] += 1
                            else:
                                stats["other_no_choice_chunks"] += 1
    except httpx.HTTPError as exc:
        stats["transport_error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
        stats["total_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        return stats

    stats["dropped_residual_lines"] = decoder.close()
    stats["total_ms"] = round((time.perf_counter() - t0) * 1000, 1)
    text = "".join(assembled)
    stats["assembled_preview"] = " ".join(text.split())[:100]
    stats["ok"] = True
    stats["first_frames"] = first_frames
    return stats


def _print_stats(stats: dict) -> None:
    print("\n== 流式统计（真实 DeepSeek SSE） ==")
    rows = [
        ("总 SSE 帧数", stats["frames_total"]),
        ("总 chunk 数（可解析 JSON）", stats["json_chunks"]),
        ("text.delta 数（非空 content）", stats["text_deltas"]),
        ("空 content chunk 数", stats["empty_content_chunks"]),
        ("usage-only chunk 数（无 choices）", stats["usage_only_chunks"]),
        ("携带 usage 的 chunk 数（含与 finish 同帧）", stats["usage_frames"]),
        ("含 reasoning_content 的 chunk 数（仅计数）", stats["reasoning_chunks"]),
        ("无 choices 且无 usage 的 chunk 数", stats["other_no_choice_chunks"]),
        ("[DONE] 标记数", stats["done_markers"]),
        ("坏 JSON data 帧数", stats["bad_json_frames"]),
        ("finish_reason", stats["finish_reasons"]),
        ("TTFT 首个非空 text.delta (ms)", stats["ttft_ms"]),
        ("总耗时 (ms)", stats["total_ms"]),
        ("组装正文总字符数", stats["text_chars"]),
        ("close() 丢弃残帧行数", stats["dropped_residual_lines"]),
    ]
    width = max(len(name) for name, _ in rows)
    for name, value in rows:
        print(f"  {name:<{width}} : {value}")
    if stats["usage"] is not None:
        print(f"  usage 账单原样记录            : {json.dumps(stats['usage'], ensure_ascii=False)}")
    print(f"  正文预览                      : {stats['assembled_preview']!r}")


async def _run(settings: Settings) -> int:
    print(f"model={settings.default_model}  base_url={settings.deepseek_base_url}  key=***")
    print(f"请求参数：stream=True, max_tokens={MAX_TOKENS}, thinking={THINK_OFF}")

    print("\n== 前 5 帧原始 data（截断 120 字，换行转义显示） ==")
    stats = await _attempt(settings, include_usage_option=True)

    # 实验脚本的一次性探测：stream_options 若不被接受（400），记录后降级重跑。
    if (
        not stats["ok"]
        and stats.get("status") == 400
        and "stream_options" in stats.get("body", "")
    ):
        print(
            f"\n[降级] 带 stream_options 的请求被拒 HTTP 400："
            f"{stats.get('body', '')[:200]}"
        )
        print("[降级] 去掉 stream_options（保留 thinking=disabled）重跑一次……")
        print("\n== 前 5 帧原始 data（降级重跑，截断 120 字） ==")
        stats = await _attempt(settings, include_usage_option=False)
        stats["usage_option_accepted"] = False
    else:
        stats["usage_option_accepted"] = stats["ok"] and stats["usage_only_chunks"] > 0

    if not stats["ok"]:
        if "status" in stats:
            print(f"\n流式调用失败 HTTP {stats['status']}: {stats.get('body', '')}")
        else:
            print(f"\n流式传输失败：{stats.get('transport_error')}")
        return 2

    if stats["usage_only_chunks"] > 0:
        usage_position = "usage 以独立 usage-only 末帧返回"
    elif stats["usage_frames"] > 0:
        usage_position = (
            "无独立 usage-only 帧；usage 挂在 finish_reason 所在的结束帧上"
            "（choices 仍在，Adapter 会在同一帧产出 finish + usage 两个事件）"
        )
    else:
        usage_position = "未在任何帧观察到非空 usage"
    print(f"\nstream_options.include_usage 请求未被拒绝（HTTP 200）；usage 位置实测：{usage_position}")
    _print_stats(stats)

    # 硬观察断言：关闭思考后这次流必须真的有正文 delta，避免「空流假成功」。
    assert stats["text_deltas"] > 0, (
        "没有任何非空 content delta：检查 thinking 是否关闭、max_tokens 是否过小"
    )
    assert stats["ttft_ms"] is not None
    assert stats["finish_reasons"], "未观察到 finish_reason 结束帧"
    assert stats["dropped_residual_lines"] == 0, "完整流结束不应留下残帧"
    print("\n断言通过：存在非空 text.delta、TTFT 已测、收到 finish_reason、无残帧丢弃。")
    return 0


def main() -> int:
    try:
        settings = Settings()
    except ValidationError:
        print("缺少配置 deepseek_api_key，请在 Coding/.env 中设置后重试", file=sys.stderr)
        return 1
    return asyncio.run(_run(settings))


if __name__ == "__main__":
    sys.exit(main())

# 结论1：真实 DeepSeek flash 流是标准 OpenAI 兼容 SSE（每帧 data: {json}，末尾 data: [DONE]）；本次 187 字答案被切成 160 个非空 content delta（多为每帧 1 字/1 token），TTFT（首个非空 content）约 440.5ms、总耗时约 1459.2ms；另有恰好 2 个空 content chunk（首帧 role 帧 content="" 与 finish 结束帧 delta.content=""），它们必须被跳过且不分配业务 seq。
# 结论2：stream_options.include_usage=true 未被拒绝（HTTP 200），但 DeepSeek 不发独立 usage-only 末帧——usage（prompt_tokens=51/completion_tokens=160/total_tokens=211）挂在带 finish_reason="stop" 的结束帧上（该帧 choices 仍在、content 为空），Adapter 需在同一帧产出 finish+usage 两个事件；供应商信封字段 id/object/created/system_fingerprint 与 reasoning_content（本次为 0 帧，thinking 已关闭）一律不得透传成正文或 RunEvent，完整流结束时 SSEDecoder.close() 残帧行数为 0。
