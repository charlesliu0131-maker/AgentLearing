"""Agent Loop（D03 任务 3，对应讲义 P20）——只负责生产业务事实。

Loop **不碰 HTTP**：它消费 :class:`~app.llm.adapter.StreamingModel` 吐出的
平台中立 ``ModelStreamEvent``，转换成统一信封 :class:`RunEvent` 写进
:class:`~app.runs.store.RunStore`；Gateway / CLI 只是事实的传输与渲染方。

P20 三个不能混淆的边界全部在本模块落地：

1. **模型事件 ≠ Run 事件**：``text_delta`` → ``text.delta``（载荷
   ``{"delta": text}``），``usage`` / ``finish`` 不直接转发，而是汇总进
   终态事件的 ``data``；供应商原始字段依旧不穿过 D02 的 Adapter 边界。
2. **流结束 ≠ 任务成功**：``finish_reason == "length"`` 表示输出被
   max_tokens 截断，写 ``run.failed`` 且 ``data.code="OUTPUT_TRUNCATED"``，
   不能当成完整答案走 ``run.completed``。
3. **取消不是普通异常**：外部打进任务的 :class:`asyncio.CancelledError`
   是控制信号，单独捕获 → 写 ``run.cancelled`` → **必须 re-raise**；
   它继承 :class:`BaseException`，``except Exception`` 本来也吞不到。

D03 的取消是**协作式信号位**：Loop 在启动前、每个模型事件之间、流耗尽后
检查 ``store.cancel_requested``；取消穿透模型 / 工具四层是 D04 的内容。
"""

from __future__ import annotations

import asyncio

from app.llm.adapter import StreamingModel
from app.llm.events import make_event
from app.runs.store import RunStatus, RunStore

#: 截断失败的平台语义错误码（不绑定供应商原始报错文案）。
CODE_OUTPUT_TRUNCATED = "OUTPUT_TRUNCATED"
#: Loop 自身 / 存储未预期异常的兜底错误码。
CODE_AGENT_LOOP_ERROR = "AGENT_LOOP_ERROR"


class AgentLoop:
    """一次 Run 的后台执行器：把模型异步流编排成有序 RunEvent 事实。

    每个 ``run_id`` 对应一个 Loop 实例 + 一个 ``asyncio.create_task``
    （由 Gateway 创建）；Loop 不持有 run 字典，状态全部在 :class:`RunStore`。
    """

    def __init__(self, model: StreamingModel, store: RunStore) -> None:
        self._model = model
        self._store = store

    async def run(
        self,
        run_id: str,
        messages: list[dict],
        *,
        max_tokens: int = 512,
    ) -> None:
        """执行一次后台运行并把终态写入 Store；正常结束 / 失败均不向外抛。

        唯一例外是 :class:`asyncio.CancelledError`：写完 ``run.cancelled``
        后原样 re-raise，保留任务取消语义。
        """
        store = self._store
        try:
            # 边界 0：任务被 create_task 调度前取消信号就已到达。
            if store.get(run_id).cancel_requested:
                await self._write_cancelled(run_id, reason="cancel_before_start")
                return

            await store.mark_running(run_id)
            # seq 统一由 store.append 在锁内分配；这里传满足 ge=1 的占位 seq=1。
            await store.append(
                run_id,
                make_event(
                    run_id,
                    1,
                    "run.started",
                    {"max_tokens": max_tokens, "messages_count": len(messages)},
                ),
            )

            finish_reason: str | None = None
            usage: dict | None = None
            model_errors: list[str] = []
            delta_count = 0

            async for model_event in self._model.stream(messages, max_tokens=max_tokens):
                # 协作式取消检查点（事件之间）：信号位由 POST /cancel 设置。
                if store.get(run_id).cancel_requested:
                    await self._write_cancelled(run_id)
                    return

                if model_event.type == "text_delta" and model_event.text:
                    delta_count += 1
                    # 边界 1：模型增量 -> 平台 text.delta 事件，文本放在 data.delta。
                    await store.append(
                        run_id,
                        make_event(run_id, 1, "text.delta", {"delta": model_event.text}),
                    )
                elif model_event.type == "usage" and isinstance(model_event.usage, dict):
                    # token 账先汇总，随终态事件一次性落（P22 陷阱 04：避免小事件放大）。
                    usage = model_event.usage
                elif model_event.type == "finish":
                    finish_reason = model_event.finish_reason
                elif model_event.type == "error":
                    # D02 契约：坏 JSON 行 / 单帧供应商错误只转 error 事件，流继续；
                    # Loop 同样「记录后继续」，不因此立刻判整个 Run 失败。
                    model_errors.append(model_event.error or "unknown model stream error")
                # 未知模型事件类型静默忽略：协议前向兼容，不因新类型崩掉旧 Loop。

            # 流正常耗尽后的裁决前再检查一次取消（信号可能在最后一个事件处理时到达）。
            if store.get(run_id).cancel_requested:
                await self._write_cancelled(run_id)
                return

            terminal_data: dict = {
                "finish_reason": finish_reason,
                "usage": usage,
                "delta_count": delta_count,
            }
            if model_errors:
                terminal_data["model_errors"] = model_errors

            # 边界 2：length 截断是失败结局，必须与 stop 的 completed 区分。
            if finish_reason == "length":
                terminal_data["code"] = CODE_OUTPUT_TRUNCATED
                await store.append(
                    run_id, make_event(run_id, 1, "run.failed", terminal_data)
                )
                await store.finish(
                    run_id,
                    RunStatus.FAILED,
                    error_code=CODE_OUTPUT_TRUNCATED,
                    error="模型输出达到 max_tokens 上限被截断（finish_reason=length）",
                )
                return

            await store.append(
                run_id, make_event(run_id, 1, "run.completed", terminal_data)
            )
            await store.finish(run_id, RunStatus.COMPLETED)

        except asyncio.CancelledError:
            # 边界 3：外部取消（task.cancel / 循环关停）不是普通失败。
            # 清理写库本身也可能再次收到取消，用 BaseException 兜底，
            # 保证末尾的裸 raise 一定执行、原 CancelledError 一定继续向上传。
            try:
                await self._write_cancelled(run_id, reason="asyncio_cancelled")
            except BaseException:  # noqa: BLE001 - 关停路径上任何异常都不能顶替 re-raise
                pass
            raise
        except Exception as exc:  # noqa: BLE001 - 后台任务需把未预期异常落成 run.failed
            # Loop / Store 自身的未预期异常：落 run.failed，避免 create_task
            # 的异常无人取回而静默消失；不重试（D4/D6 的职责）。
            await self._write_failed(run_id, exc)

    async def _write_cancelled(self, run_id: str, *, reason: str = "cancel_requested") -> None:
        """写 ``run.cancelled`` 事件 + CANCELLED 终态；已取消则幂等返回。"""
        store = self._store
        run = store.get(run_id)
        if run.status is RunStatus.CANCELLED:
            return
        await store.append(
            run_id,
            make_event(run_id, 1, "run.cancelled", {"reason": reason}),
        )
        await store.finish(run_id, RunStatus.CANCELLED)

    async def _write_failed(self, run_id: str, exc: Exception) -> None:
        """兜底：把 Loop 未预期异常写成 ``run.failed``（写库再失败则放弃）。"""
        try:
            run = self._store.get(run_id)
            if run.status in {
                RunStatus.COMPLETED,
                RunStatus.FAILED,
                RunStatus.CANCELLED,
            }:
                return
            message = f"{type(exc).__name__}: {exc}"[:300]
            await self._store.append(
                run_id,
                make_event(
                    run_id,
                    1,
                    "run.failed",
                    {
                        "code": CODE_AGENT_LOOP_ERROR,
                        "error_type": type(exc).__name__,
                        "error": message,
                    },
                ),
            )
            await self._store.finish(
                run_id,
                RunStatus.FAILED,
                error_code=CODE_AGENT_LOOP_ERROR,
                error=message,
            )
        except Exception:  # noqa: BLE001 - 终态落库失败不能掩盖原始异常
            pass
