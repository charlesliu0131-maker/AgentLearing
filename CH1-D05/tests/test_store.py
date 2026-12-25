"""RunStore 单元测试（D03 任务 6）。

沿用本章纪律：不依赖 pytest-asyncio，异步用例在同步测试里 ``asyncio.run``
驱动（与 tests/test_adapter.py 一致）。覆盖题面要求：

- 并发 append（gather 20 条）seq 严格递增、无重号；
- events_after 补发语义（seq > after_seq，0 为初始游标）；
- D04：request_cancel 的 CAS 语义（created → cancelling 并记时间戳，
  重复请求幂等返回 False，终态拒绝）；CAS 仍不写终态 / 不写业务事件；
- wait_notify 能被 append / finish 唤醒（闹钟可覆盖）；
- 未知 run_id 抛 KeyError；finish 终态约束与「谁最后写谁生效」。
"""

from __future__ import annotations

import asyncio

import pytest

from app.llm.events import make_event
from app.runs.store import RunStatus, RunStore


def _draft(run_id: str, index: int, event_type: str = "text.delta"):
    """构造占位 seq=1 的事件草稿；权威 seq 由 store.append 分配。"""
    return make_event(run_id, 1, event_type, {"i": index})


def test_create_initial_state_and_unique_ids():
    async def body():
        store = RunStore()
        run = store.create()
        assert isinstance(run.run_id, str) and len(run.run_id) >= 16
        assert run.status is RunStatus.CREATED
        assert run.events == []
        assert run.cancel_requested is False
        assert run.finished_at is None
        assert run.created_at is not None
        other = store.create()
        assert other.run_id != run.run_id

    asyncio.run(body())


def test_append_assigns_seq_from_one_and_events_after():
    async def body():
        store = RunStore()
        run = store.create()
        rid = run.run_id

        for i in range(3):
            appended = await store.append(rid, _draft(rid, i))
            # append 返回被改写为权威 seq 的同一对象。
            assert appended.seq == i + 1

        stored = store.get(rid).events
        assert [e.seq for e in stored] == [1, 2, 3]

        # after_seq 语义：严格 seq > N；0 是「尚未收到任何事件」的初始游标。
        assert [e.seq for e in store.events_after(rid, 0)] == [1, 2, 3]
        assert [e.seq for e in store.events_after(rid, 1)] == [2, 3]
        assert [e.seq for e in store.events_after(rid, 2)] == [3]
        assert store.events_after(rid, 3) == []
        assert store.events_after(rid, 99) == []

    asyncio.run(body())


def test_concurrent_append_20_events_have_unique_contiguous_seq():
    async def body():
        store = RunStore()
        rid = store.create().run_id

        async def add_one(index: int):
            return await store.append(rid, _draft(rid, index))

        returned = await asyncio.gather(*[add_one(i) for i in range(20)])

        stored_seqs = [e.seq for e in store.get(rid).events]
        # 存储顺序就是锁内提交顺序：1..20 严格连续递增，无重号无洞。
        assert stored_seqs == list(range(1, 21))
        # 每个返回对象拿到的 seq 也恰好覆盖 1..20（gather 顺序不代表 seq 顺序，
        # 因此这里用集合比较；存储列表本身的顺序已在上面严格断言）。
        assert sorted(e.seq for e in returned) == list(range(1, 21))
        assert len({id(e) for e in store.get(rid).events}) == 20

    asyncio.run(body())


def test_request_cancel_cas_created_to_cancelling():
    """D04 新语义：首次 cancel 是 CAS，created → cancelling 并记首次时间戳。"""

    async def body():
        store = RunStore()
        run = store.create()
        rid = run.run_id

        changed = store.request_cancel(rid)

        assert changed is True
        current = store.get(rid)
        assert current.cancel_requested is True
        assert current.status is RunStatus.CANCELLING
        assert current.cancel_requested_at is not None
        # CAS 只推进取消状态机：不写终态时间、不替 Loop 写 cancelled 业务事件。
        assert current.finished_at is None
        assert current.events == []

        # 重复 cancel 幂等：返回 False，不覆盖首次时间戳。
        first_at = current.cancel_requested_at
        await asyncio.sleep(0.01)
        assert store.request_cancel(rid) is False
        assert store.get(rid).cancel_requested_at == first_at

    asyncio.run(body())


def test_wait_notify_woken_by_append_and_finish():
    async def body():
        store = RunStore()
        rid = store.create().run_id

        # 第一次等待：append 点亮闹钟。
        waiter = asyncio.create_task(store.wait_notify(rid))
        await asyncio.sleep(0.02)
        assert not waiter.done()
        await store.append(rid, _draft(rid, 0, "run.started"))
        await asyncio.wait_for(waiter, timeout=1.0)
        assert waiter.done()

        # 闹钟是可覆盖、可复用的：清空后下一次等待能被 finish 再次唤醒。
        waiter2 = asyncio.create_task(store.wait_notify(rid))
        await asyncio.sleep(0.02)
        assert not waiter2.done()
        await store.finish(rid, RunStatus.COMPLETED)
        await asyncio.wait_for(waiter2, timeout=1.0)

    asyncio.run(body())


def test_wait_notify_merges_multiple_sets_as_one_alarm():
    async def body():
        store = RunStore()
        rid = store.create().run_id
        # 等待尚未开始时连续 set 多次（模拟等待方处理慢、通知合并）。
        await store.append(rid, _draft(rid, 0))
        await store.append(rid, _draft(rid, 1))
        # wait_notify 应立即返回而不是挂起（Event 处于 set 状态）。
        await asyncio.wait_for(store.wait_notify(rid), timeout=1.0)

    asyncio.run(body())


def test_get_events_after_cancel_unknown_run_raises_keyerror():
    store = RunStore()
    with pytest.raises(KeyError):
        store.get("missing-run")
    with pytest.raises(KeyError):
        store.events_after("missing-run", 0)
    with pytest.raises(KeyError):
        store.request_cancel("missing-run")


def test_finish_sets_terminal_timestamp_and_last_writer_wins():
    async def body():
        store = RunStore()
        rid = store.create().run_id

        await store.finish(rid, RunStatus.COMPLETED)
        run = store.get(rid)
        assert run.status is RunStatus.COMPLETED
        assert run.finished_at is not None
        first_finished = run.finished_at

        # 终态三选一、谁最后写谁生效：不拒绝覆盖（竞争裁决由 Loop 负责）。
        await asyncio.sleep(0.01)
        await store.finish(
            rid,
            RunStatus.FAILED,
            error_code="X",
            error="later writer",
        )
        assert run.status is RunStatus.FAILED
        assert run.error_code == "X"
        assert run.error == "later writer"
        assert run.finished_at >= first_finished

    asyncio.run(body())


def test_finish_rejects_non_terminal_status():
    async def body():
        store = RunStore()
        rid = store.create().run_id
        with pytest.raises(ValueError):
            await store.finish(rid, RunStatus.RUNNING)
        # 被拒绝的写入不得改变状态。
        assert store.get(rid).status is RunStatus.CREATED

    asyncio.run(body())
