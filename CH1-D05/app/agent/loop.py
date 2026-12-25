"""Agent Loop（D03 建立三边界，D04 任务 3/4 接入取消恢复与错误协议）。

Loop **不碰 HTTP / SSE 编码**：它消费 :class:`~app.llm.adapter.StreamingModel`
吐出的平台中立 ``ModelStreamEvent``，转换成统一信封 :class:`RunEvent` 写进
:class:`~app.runs.store.RunStore`；Gateway / CLI 只是事实的传输与渲染方。

D04 在 D03 基础上新增四件事：

1. **有限重试（走 D01 的 :func:`classify` / :func:`backoff_seconds`，不另写
   判断）**：``RETRY`` 类故障（429 / 5xx / 超时 / 连接失败）且**尚未发出任何
   业务事件**（``text.delta`` / ``tool.*``）时，按指数退避重试至多
   ``MAX_RETRIES=2`` 次，每次重试写一条 ``run.retrying`` 事件；退避 sleep
   走模块级 :data:`async_sleep` 注入点，测试可 monkeypatch 成 no-op。
2. **CRITICAL CHECK（讲义 P35）**：一旦发出过 ``text.delta`` 等业务事件，
   即使原始异常属于 RETRY 白名单也**不再自动重试**——否则重试会从头再吐一遍
   正文，SSE 客户端得到两份内容；恢复交给事件重放 / Checkpoint（D05/D06）。
3. **错误事件四键协议（讲义 P40）**：``run.failed.data`` 固定且仅含
   ``{code, stage, retryable, hint}``；原始异常 / 供应商状态码 / 内部细节只
   截断存入受控的 ``run.error`` 服务端字段，**绝不**进事件 data。
4. **Checkpoint（讲义 P38）**：Loop 在初始化、``run.started``、每个增量游标、
   重试等待、终态等关键点更新六字段 :class:`Checkpoint`，挂在 ``run.checkpoint``
   上供 GET 观察与 exp/05 落盘；``context_digest`` 只存 messages 的 SHA-256。

取消仍是协作式检查点（启动前 / 每个模型事件之间 / 流耗尽后）；D04 的看门狗
（:mod:`app.agent.watchdog`）在宽限期满后向本任务投递
:class:`asyncio.CancelledError`，本模块的 ``except CancelledError`` 分支读取
``run.force_cancel`` 登记，把 ``reason`` / ``wait_seconds`` 透传进
``run.cancelled`` 事件，清理后**裸 raise** 保留任务取消语义。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

import httpx

from app.llm.client import LLMHTTPError, ResponseParseError
from app.llm.errors import Decision, backoff_seconds, classify
from app.llm.events import make_event
from app.runs.checkpoint import Checkpoint, digest_messages
from app.runs.store import RunStatus, RunStore

#: 截断失败的平台语义错误码（不绑定供应商原始报错文案）。
CODE_OUTPUT_TRUNCATED = "OUTPUT_TRUNCATED"
#: Loop 自身 / 存储未预期异常的兜底错误码（stage=agent.loop）。
CODE_AGENT_LOOP_ERROR = "AGENT_LOOP_ERROR"
#: 上游鉴权失败（401/403）。
CODE_UPSTREAM_AUTH = "UPSTREAM_AUTH"
#: 上游计费 / 余额问题（402）。
CODE_UPSTREAM_BILLING = "UPSTREAM_BILLING"
#: 上游确定性拒绝请求（400/404/422 等）。
CODE_UPSTREAM_REJECTED = "UPSTREAM_REJECTED"
#: 上游暂时不可用（429/5xx/超时/连接失败）。
CODE_UPSTREAM_UNAVAILABLE = "UPSTREAM_UNAVAILABLE"
#: HTTP 200 但响应结构无法解析（ResponseParseError）。
CODE_UPSTREAM_BAD_RESPONSE = "UPSTREAM_BAD_RESPONSE"
#: 未归类的兜底错误码。
CODE_UPSTREAM_UNEXPECTED = "UPSTREAM_UNEXPECTED"

#: 瞬时故障的最大自动重试次数（首次调用之外额外重试 2 次，即最多 3 次调用）。
MAX_RETRIES: int = 2

#: sleep 注入点：测试 monkeypatch ``app.agent.loop.async_sleep`` 记录退避时长，
#: 生产环境就是 :func:`asyncio.sleep`。
async_sleep = asyncio.sleep


@dataclass
class _StreamState:
    """单次模型调用的流式汇总状态；每次重试都新建，避免脏状态跨尝试泄漏。"""

    finish_reason: str | None = None
    usage: dict | None = None
    model_errors: list[str] = field(default_factory=list)
    delta_count: int = 0
    #: 是否已向 Store 产出过业务事件（text.delta / tool.*）；重试闸门依据。
    business_emitted: bool = False


class AgentLoop:
    """一次 Run 的后台执行器：把模型异步流编排成有序 RunEvent 事实。

    每个 ``run_id`` 对应一个 Loop 实例 + 一个 ``asyncio.create_task``
    （由 Gateway 创建）；Loop 不持有 run 字典，状态全部在 :class:`RunStore`。
    """

    def __init__(self, model, store: RunStore) -> None:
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
        后原样 re-raise，保留任务取消语义（看门狗依赖 task 的 cancelled 态）。
        """
        store = self._store

        # Checkpoint 在任何分支之前就位：即使「启动前即取消」，GET / 落盘也有快照。
        checkpoint = Checkpoint(
            loop_step="run.init",
            completed=[],
            next_cursor=0,
            context_digest=digest_messages(messages),
            tool_state=[],  # D04 无 Tool Runtime：工具状态恒为空列表，M2 再扩展
        )
        store.get(run_id).checkpoint = checkpoint

        try:
            # 边界 0：任务被 create_task 调度前取消信号就已到达（CAS 已置 CANCELLING）。
            if store.get(run_id).cancel_requested:
                await self._write_cancelled(run_id, reason="cancel_before_start")
                return

            await store.mark_running(run_id)
            started_event = await store.append(
                run_id,
                make_event(
                    run_id,
                    1,
                    "run.started",
                    {"max_tokens": max_tokens, "messages_count": len(messages)},
                ),
            )
            checkpoint.loop_step = "model.stream"
            checkpoint.completed = ["run.started"]
            checkpoint.next_cursor = started_event.seq

            attempt = 0  # 已完成的失败尝试序号；0=首次调用
            while True:
                # 重试 / 每次调用前的取消检查点。
                if store.get(run_id).cancel_requested:
                    await self._write_cancelled(run_id)
                    return

                # 每次尝试独立状态：上一次失败尝试的 delta/usage 不带入重试。
                state = _StreamState()
                try:
                    cancelled = await self._consume_once(
                        run_id, messages, max_tokens, state, checkpoint
                    )
                except Exception as exc:  # noqa: BLE001 - 分类后决定重试或落 failed
                    decision, classify_reason = classify(exc)

                    # 重试闸门：classify 判 RETRY + 未产出业务事件 + 重试预算未耗尽。
                    if (
                        decision is Decision.RETRY
                        and not state.business_emitted
                        and attempt < MAX_RETRIES
                    ):
                        # 先算延迟（保留 3 位小数），事件 data 与实际 sleep 用同一个值，
                        # 便于测试精确断言退避序列。
                        delay = round(backoff_seconds(attempt), 3)
                        retrying_event = await store.append(
                            run_id,
                            make_event(
                                run_id,
                                1,
                                "run.retrying",
                                {
                                    "attempt": attempt + 1,
                                    "max_retries": MAX_RETRIES,
                                    "backoff_s": delay,
                                    "reason": classify_reason,
                                },
                            ),
                        )
                        checkpoint.loop_step = "model.retry_wait"
                        checkpoint.next_cursor = retrying_event.seq
                        await async_sleep(delay)
                        attempt += 1
                        continue

                    code, retryable, hint = self._protocol_for(
                        exc, decision, state.business_emitted
                    )
                    failed_event = await store.append(
                        run_id,
                        make_event(
                            run_id,
                            1,
                            "run.failed",
                            {
                                "code": code,
                                "stage": "model.stream",
                                "retryable": retryable,
                                "hint": hint,
                            },
                        ),
                    )
                    checkpoint.loop_step = "failed"
                    if "model.stream" not in checkpoint.completed:
                        checkpoint.completed.append("model.stream")
                    checkpoint.completed.append("run.failed")
                    checkpoint.next_cursor = failed_event.seq
                    run = store.get(run_id)
                    if state.usage is not None:
                        run.usage = state.usage
                    await store.finish(
                        run_id,
                        RunStatus.FAILED,
                        error_code=code,
                        error=self._server_error_detail(exc),
                    )
                    return

                # 协作取消已在 _consume_once 内写完终态。
                if cancelled:
                    return

                # 流正常耗尽后的裁决前再检查一次取消（信号可能在最后一个事件处理时到达）。
                if store.get(run_id).cancel_requested:
                    await self._write_cancelled(run_id)
                    return

                # 边界 2：length 截断是失败结局，必须与 stop 的 completed 区分。
                # D04：错误事件统一四键协议；token 账单走 run.usage 元数据。
                if state.finish_reason == "length":
                    failed_event = await store.append(
                        run_id,
                        make_event(
                            run_id,
                            1,
                            "run.failed",
                            {
                                "code": CODE_OUTPUT_TRUNCATED,
                                "stage": "model.stream",
                                "retryable": False,
                                "hint": (
                                    "模型输出达到 max_tokens 上限被截断（finish_reason=length），"
                                    "请调大 max_tokens 或精简问题后重新发起。"
                                ),
                            },
                        ),
                    )
                    checkpoint.loop_step = "failed"
                    checkpoint.completed.append("model.stream")
                    checkpoint.completed.append("run.failed")
                    checkpoint.next_cursor = failed_event.seq
                    if state.usage is not None:
                        store.get(run_id).usage = state.usage
                    await store.finish(
                        run_id,
                        RunStatus.FAILED,
                        error_code=CODE_OUTPUT_TRUNCATED,
                        error=(
                            "模型输出达到 max_tokens 上限被截断（finish_reason=length）；"
                            f"usage={state.usage!r}"
                        ),
                    )
                    return

                terminal_data: dict = {
                    "finish_reason": state.finish_reason,
                    "usage": state.usage,
                    "delta_count": state.delta_count,
                }
                if state.model_errors:
                    terminal_data["model_errors"] = state.model_errors

                completed_event = await store.append(
                    run_id, make_event(run_id, 1, "run.completed", terminal_data)
                )
                if state.usage is not None:
                    store.get(run_id).usage = state.usage
                checkpoint.loop_step = "run.completed"
                checkpoint.completed.append("model.stream")
                checkpoint.completed.append("run.completed")
                checkpoint.next_cursor = completed_event.seq
                await store.finish(run_id, RunStatus.COMPLETED)
                return

        except asyncio.CancelledError:
            # 边界 3 / D04 S4：外部 task.cancel（看门狗强制或循环关停）不是普通失败。
            # 看门狗强制前会在 run.force_cancel 登记 reason / wait_seconds，透传到事件。
            run = store.get(run_id)
            force = run.force_cancel
            if force:
                reason = str(force.get("reason", "watchdog_timeout"))
                extra_data = {"wait_seconds": force.get("wait_seconds")}
            else:
                reason = "asyncio_cancelled"
                extra_data = None
            # 清理写库本身也可能再次收到取消，用 BaseException 兜底，
            # 保证末尾的裸 raise 一定执行、原 CancelledError 一定继续向上传。
            try:
                await self._write_cancelled(
                    run_id, reason=reason, extra_data=extra_data
                )
            except BaseException:  # noqa: BLE001 - 关停路径上任何异常都不能顶替 re-raise
                pass
            raise
        except Exception as exc:  # noqa: BLE001 - 后台任务需把未预期异常落成 run.failed
            # Loop / Store 自身的未预期异常：落 run.failed，避免 create_task
            # 的异常无人取回而静默消失。
            await self._write_agent_error(run_id, exc)

    async def _consume_once(
        self,
        run_id: str,
        messages: list[dict],
        max_tokens: int,
        state: _StreamState,
        checkpoint: Checkpoint,
    ) -> bool:
        """消费一次模型流式调用并把事实写入 Store。

        :returns: ``True`` 表示在事件边界观察到取消信号并已写完 ``run.cancelled``；
            ``False`` 表示流自然耗尽（调用方继续做终态裁决）。
        """
        store = self._store
        # 显式持有异步生成器：finally 里 aclose() 保证重试 / 取消时上游连接立即释放。
        agen = self._model.stream(messages, max_tokens=max_tokens)
        try:
            async for model_event in agen:
                # 协作式取消检查点（事件之间）：信号位由 POST /cancel 的 CAS 置位。
                if store.get(run_id).cancel_requested:
                    await self._write_cancelled(run_id)
                    return True

                if model_event.type == "text_delta" and model_event.text:
                    state.delta_count += 1
                    # CRITICAL CHECK 闸门：第一条 text.delta 起即视为业务事件已发出。
                    state.business_emitted = True
                    delta_event = await store.append(
                        run_id,
                        make_event(
                            run_id, 1, "text.delta", {"delta": model_event.text}
                        ),
                    )
                    # 流式期间 next_cursor 始终等于最后分配的事件 seq（重放起点）。
                    checkpoint.next_cursor = delta_event.seq
                elif model_event.type == "usage" and isinstance(model_event.usage, dict):
                    # token 账先汇总进状态 / Run 元数据，随终态事件一次性落（避免小事件放大）。
                    state.usage = model_event.usage
                    store.get(run_id).usage = model_event.usage
                elif model_event.type == "finish":
                    state.finish_reason = model_event.finish_reason
                elif model_event.type == "error":
                    # D02 契约：坏 JSON 行 / 单帧供应商错误只转 error 事件，流继续；
                    # Loop 同样「记录后继续」，不因此立刻判整个 Run 失败。
                    state.model_errors.append(
                        model_event.error or "unknown model stream error"
                    )
                # 未知模型事件类型静默忽略：协议前向兼容，不因新类型崩掉旧 Loop。
            return False
        finally:
            # 正常耗尽时 aclose() 是幂等空操作；取消 / 异常 / 重试路径上确保连接释放。
            await agen.aclose()

    def _protocol_for(
        self,
        exc: Exception,
        decision: Decision,
        business_emitted: bool,
    ) -> tuple[str, bool, str]:
        """把异常映射为 ``(稳定错误码, retryable, 中文 hint)`` 四键协议的后三键。

        ``retryable`` 表示**此刻之后**是否还允许服务端自动重试：瞬时故障且尚未
        发出业务事件才为 True；已出正文后即使故障属于 RETRY 白名单也为 False。
        ``decision`` 来自 D01 的 :func:`classify`，本方法不重新发明分类。
        """
        if isinstance(exc, LLMHTTPError):
            status = exc.status_code
            if status in (401, 403):
                return (
                    CODE_UPSTREAM_AUTH,
                    False,
                    "模型服务鉴权失败（API Key 无效、过期或权限不足），请检查密钥配置后重新发起 Run。",
                )
            if status == 402:
                return (
                    CODE_UPSTREAM_BILLING,
                    False,
                    "模型账户余额不足或计费受限（HTTP 402），请充值或更换账户后重新发起 Run。",
                )
            if status in (400, 404, 422):
                return (
                    CODE_UPSTREAM_REJECTED,
                    False,
                    f"模型服务拒绝了请求（HTTP {status}），请检查模型名、请求参数与消息格式后重新发起。",
                )
            # 429 / 5xx / 未列举状态：classify 已判定 RETRY（预算内已重试）。
            if business_emitted:
                return (
                    CODE_UPSTREAM_UNAVAILABLE,
                    False,
                    "模型服务在正文输出中途不可用（限流或服务端错误）；为避免重复正文不自动重试，请依据事件流与 Checkpoint 恢复。",
                )
            return (
                CODE_UPSTREAM_UNAVAILABLE,
                True,
                "模型服务暂时不可用（限流或服务端错误）；服务端已按指数退避自动重试 2 次仍失败，请稍后重新发起 Run。",
            )

        if isinstance(exc, ResponseParseError):
            return (
                CODE_UPSTREAM_BAD_RESPONSE,
                False,
                "模型返回了无法解析的响应结构，服务端不自动重试；请稍后重试或检查模型 / 接入通道。",
            )

        if isinstance(exc, (httpx.TimeoutException, httpx.ConnectError)):
            if business_emitted:
                return (
                    CODE_UPSTREAM_UNAVAILABLE,
                    False,
                    "与模型服务的连接在正文输出中途中断；为避免重复正文不自动重试，请依据事件流与 Checkpoint 恢复。",
                )
            return (
                CODE_UPSTREAM_UNAVAILABLE,
                True,
                "连接模型服务超时或失败，属于可重试的瞬时故障；服务端已按指数退避自动重试 2 次仍失败，请稍后重新发起。",
            )

        # classify 对未知异常兜底 GIVE_UP；错误码仍给稳定的平台语义码。
        return (
            CODE_UPSTREAM_UNEXPECTED,
            False,
            f"模型调用出现未预期错误（分类={decision.value}），服务端已记录详情；请稍后重新发起或联系管理员。",
        )

    def _server_error_detail(self, exc: Exception) -> str:
        """生成只存入 ``run.error`` 的服务端详情（截断 500 字，绝不进事件 data）。"""
        if isinstance(exc, LLMHTTPError):
            detail = (
                f"LLMHTTPError(status_code={exc.status_code}, "
                f"body={getattr(exc, 'body', None)!r})"
            )
        else:
            detail = f"{type(exc).__name__}: {exc}"
        return detail[:500]

    async def _write_cancelled(
        self,
        run_id: str,
        *,
        reason: str = "cancel_requested",
        extra_data: dict | None = None,
    ) -> None:
        """写 ``run.cancelled`` 事件 + CANCELLED 终态；已是终态则幂等返回。"""
        store = self._store
        run = store.get(run_id)
        if run.status in {
            RunStatus.COMPLETED,
            RunStatus.FAILED,
            RunStatus.CANCELLED,
        }:
            return

        data: dict = {"reason": reason}
        if extra_data:
            data.update(extra_data)
        cancelled_event = await store.append(
            run_id, make_event(run_id, 1, "run.cancelled", data)
        )

        checkpoint = run.checkpoint
        if checkpoint is not None:
            # 在模型流 / 重试等待阶段被取消：该阶段在安全边界中断，补一个阶段锚点。
            if checkpoint.loop_step in ("model.stream", "model.retry_wait"):
                if "model.stream" not in checkpoint.completed:
                    checkpoint.completed.append("model.stream")
            checkpoint.loop_step = "cancelled"
            if "run.cancelled" not in checkpoint.completed:
                checkpoint.completed.append("run.cancelled")
            checkpoint.next_cursor = cancelled_event.seq

        await store.finish(run_id, RunStatus.CANCELLED)

    async def _write_agent_error(self, run_id: str, exc: Exception) -> None:
        """兜底：把 Loop 未预期异常写成四键 ``run.failed``（写库再失败则放弃）。"""
        try:
            run = self._store.get(run_id)
            if run.status in {
                RunStatus.COMPLETED,
                RunStatus.FAILED,
                RunStatus.CANCELLED,
            }:
                return
            failed_event = await self._store.append(
                run_id,
                make_event(
                    run_id,
                    1,
                    "run.failed",
                    {
                        "code": CODE_AGENT_LOOP_ERROR,
                        "stage": "agent.loop",
                        "retryable": False,
                        "hint": "Agent 执行循环出现内部错误，服务端已记录详情；请重新发起 Run。",
                    },
                ),
            )
            checkpoint = run.checkpoint
            if checkpoint is not None:
                checkpoint.loop_step = "failed"
                if "run.failed" not in checkpoint.completed:
                    checkpoint.completed.append("run.failed")
                checkpoint.next_cursor = failed_event.seq
            message = f"{type(exc).__name__}: {exc}"[:500]
            await self._store.finish(
                run_id,
                RunStatus.FAILED,
                error_code=CODE_AGENT_LOOP_ERROR,
                error=message,
            )
        except Exception:  # noqa: BLE001 - 终态落库失败不能掩盖原始异常
            pass
