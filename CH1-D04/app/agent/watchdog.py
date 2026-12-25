"""取消看门狗（D04 任务 5，对应讲义 P29/P31 的 S1–S5 取消升级）。

取消升级阶梯：

- **S1** 客户端 ``POST /cancel``：Store CAS 把状态推进到 ``cancelling``（同步、立即）；
- **S2** 给协作式 Loop 一个宽限期 :data:`CANCEL_GRACE`（默认 10s），等它在
  检查点自行收尾（写完 ``run.cancelled``、关闭上游连接）；
- **S3** 宽限期满 task 仍未结束 → ``task.cancel()`` 投递 ``CancelledError`` 强制打断；
- **S4** Loop 的 ``except CancelledError`` 分支落 ``run.cancelled`` 后裸 raise；
- **S5** 强制前 :meth:`RunStore.mark_force_cancel` 登记
  ``reason="watchdog_timeout"`` 与实际等待秒数，最终事件 data 可观测。

设计要点：

- 看门狗**不直接写事件 / 状态**，强制取消的终态仍由 Loop 自己写，保持
  「Loop 是唯一业务事实生产者」的边界（P41：看门狗也不碰 HTTP / SSE 编码）；
- 用 ``asyncio.wait_for(shield(task), timeout=grace)`` 等待：task 在宽限期内
  正常结束（协作取消成功）时看门狗立即返回，不空等满 10s；
- 看门狗自身被事件循环关停取消时静默退出，不影响被 shield 的业务 task。
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.runs.store import RunStore

#: 协作取消宽限期（秒）；测试 monkeypatch 模块属性或显式传 grace 调小。
CANCEL_GRACE: float = 10.0


async def watch_cancel(
    store: RunStore,
    run_id: str,
    task: asyncio.Task[None],
    *,
    grace: float = CANCEL_GRACE,
) -> str:
    """等待 ``grace`` 秒，task 仍存活则强制取消。

    :returns: 结局标记：
        - ``"cooperative"``：宽限期内 task 已结束（协作取消或正常跑完）；
        - ``"forced"``：宽限期满仍存活，已执行 ``task.cancel()`` 并等待其收尾；
        - ``"watchdog_cancelled"``：看门狗自身在等待期间被取消（关停路径）。
    """
    loop = asyncio.get_running_loop()
    started_at = loop.time()
    try:
        # shield：wait_for 超时时只取消外层等待，不取消业务 task；
        # 是否真正 cancel 由我们在下面显式决定（S3）。
        # 整个`watch_cancel` 协程本身也被`create_task` 包成了「看门狗 task」（routes.py L190）。它不是这行里的对象，但它是这行`await` 的持有者。
        await asyncio.wait_for(asyncio.shield(task), timeout=grace)
   
    except asyncio.TimeoutError:
        pass  # 宽限期满，进入强制流程
    except asyncio.CancelledError:
        # 看门狗自己被取消（如测试 asyncio.run 收尾 / 进程关停）：不强制业务 task。
        return "watchdog_cancelled"
    except Exception:  # noqa: BLE001 - task 内异常已由 Loop 落 run.failed，这里只看存活
        return "cooperative"

    if task.done():
        return "cooperative"

    waited_seconds = loop.time() - started_at
    store.mark_force_cancel(
        run_id,
        reason="watchdog_timeout",
        waited_seconds=waited_seconds,
    )
    task.cancel()
    try:
        await task
     # `await` 一个被取消的 task，`CancelledError` 会重新抛给等待者 。
    except asyncio.CancelledError:
        # 预期：Loop 写完 run.cancelled 后裸 raise，task 以 CancelledError 收尾。
        pass
    except Exception:  # noqa: BLE001 - 强制路径上的收尾异常不应反噬看门狗
        pass
    return "forced"
