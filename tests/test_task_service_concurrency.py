"""六类任务并发上限链路的专项用例。

覆盖签到、组合（含退频道子任务）、随机发言、更新统计、批量退频道、自动抽奖
共用 ``TaskService`` / ``LeaseSession`` 时的：

- 并发上限 0 / 1 / 2 边界（0=不限，超过上限拒绝登记且不留下半授予租约）；
- 释放后按 FIFO 补位，后来任务不能插队；
- 停止时取消等待条目并释放已持有租约；
- 组合任务与退频道子任务互相占用同一账号时的排队与补位。

底层状态源仍是 ``account_queue``，这里只经由任务各自的 TaskService 入口操作。
"""

import asyncio

import pytest

from tg_signer.webui import account_queue as aq
from tg_signer.webui import task_service as ts

SIX_KINDS = (
    ts.TaskService.TASK_SIGN,
    ts.TaskService.TASK_COMBO,
    ts.TaskService.TASK_RANDOM_CHAT,
    ts.TaskService.TASK_STATS,
    ts.TaskService.TASK_LEAVE,
    ts.TaskService.TASK_GIVEAWAY,
)


@pytest.fixture(autouse=True)
def _clean_queue():
    aq.reset()
    yield
    aq.reset()


def _session(
    kind: str, task_id: str, *, cap: int = 0, name: str = ""
) -> ts.LeaseSession:
    return ts.TaskService.session(
        task_id, name or f"{kind}任务{task_id}", kind, queue_cap=cap
    )


@pytest.mark.parametrize("kind", SIX_KINDS)
def test_zero_cap_means_unlimited_for_task_kind(kind):
    """上限 0：同一账号可以登记任意多个等待任务。"""
    holder = _session(kind, "holder", cap=0)
    assert holder.request(["acct"]) == (["acct"], [])

    for index in range(3):
        waiter = _session(kind, f"w{index}", cap=0)
        assert waiter.request(["acct"]) == ([], ["acct"])

    assert aq.waiting_count() == 3
    assert aq.blocked_by("acct") == f"{kind}任务holder（{kind}）"


@pytest.mark.parametrize("kind", SIX_KINDS)
def test_cap_one_rejects_second_waiter_without_partial_lease(kind):
    """上限 1：第 1 个等待条目放行，第 2 个直接拒绝且不授予任何账号。"""
    holder = _session(kind, "holder", cap=1)
    holder.request(["acct"])
    first = _session(kind, "w1", cap=1)
    assert first.request(["acct"]) == ([], ["acct"])

    second = _session(kind, "w2", cap=1)
    with pytest.raises(ts.QueueLimitError) as exc:
        second.request(["acct", "free-acct"])
    assert exc.value.limit == 1 and exc.value.waiting == 1
    # 拒绝后不能留下半授予租约，也不能新增等待条目
    assert aq.blocked_by("free-acct") is None
    assert aq.waiting_count() == 1
    assert second.state()["queued"] == []


@pytest.mark.parametrize("kind", SIX_KINDS)
def test_cap_two_allows_two_waiters_and_rejects_third(kind):
    """上限 2：前两个等待条目可登记，第三个越界。"""
    holder = _session(kind, "holder", cap=2)
    holder.request(["acct"])
    for index in (1, 2):
        assert _session(kind, f"w{index}", cap=2).request(["acct"]) == (
            [],
            ["acct"],
        )
    assert aq.waiting_count() == 2
    with pytest.raises(ts.QueueLimitError):
        _session(kind, "w3", cap=2).request(["acct"])
    assert aq.waiting_count() == 2


@pytest.mark.parametrize("kind", SIX_KINDS)
def test_release_refills_waiters_in_fifo_order(kind):
    """释放后按登记顺序补位，后来任务不能插队。"""
    holder = _session(kind, "holder", cap=2)
    holder.request(["acct"])
    first = _session(kind, "w1", cap=2)
    second = _session(kind, "w2", cap=2)
    first.request(["acct"])
    second.request(["acct"])

    holder.release()
    assert first.poll("acct") is True
    assert second.poll("acct") is False  # 非队首不能抢先
    assert second.state()["queued"][0]["position"] == 1

    first.release()
    assert second.poll("acct") is True
    assert aq.task_state("w2")["queued"] == []


@pytest.mark.parametrize("kind", SIX_KINDS)
def test_try_acquire_returns_false_when_queue_full(kind):
    """单账号非阻塞申请在队列满时返回 False，不登记等待条目。"""
    holder = _session(kind, "holder", cap=1)
    holder.request(["acct"])
    _session(kind, "w1", cap=1).request(["acct"])

    assert _session(kind, "w2", cap=1).try_acquire("acct") is False
    assert aq.waiting_count() == 1
    assert aq.blocked_by("acct") == f"{kind}任务holder（{kind}）"


@pytest.mark.parametrize("kind", SIX_KINDS)
def test_stop_cancels_wait_and_releases_lease(kind):
    """停止等待：取消排队条目并返回 False；任务自身的 release_all 释放租约。"""
    holder = _session(kind, "holder", cap=0)
    holder.request(["acct"])
    waiter = _session(kind, "w1", cap=0)
    stopped = {"v": False}

    async def _wait() -> bool:
        return await waiter.wait(
            "acct",
            should_stop=lambda: stopped["v"],
            poll_interval=0.02,
        )

    async def _driver() -> bool:
        task = asyncio.create_task(_wait())
        await asyncio.sleep(0.05)
        stopped["v"] = True
        return await asyncio.wait_for(task, timeout=2)

    assert asyncio.run(_driver()) is False
    assert aq.waiting_count() == 0
    assert holder.blocked_by("acct") == f"{kind}任务holder（{kind}）"

    holder.release_all()
    assert aq.blocked_by("acct") is None


def test_combo_and_leave_subtask_share_account_queue():
    """组合任务与退频道子任务占用同一账号：按 FIFO 排队，组合结束后补位。"""
    combo = _session(ts.TaskService.TASK_COMBO, "combo", cap=2, name="组合A")
    leave = _session(ts.TaskService.TASK_LEAVE, "leave", cap=2, name="退频道B")
    stats = _session(ts.TaskService.TASK_STATS, "stats", cap=2, name="统计C")

    assert combo.request(["acct"]) == (["acct"], [])
    assert leave.request(["acct"]) == ([], ["acct"])
    assert stats.request(["acct"]) == ([], ["acct"])
    assert aq.blocked_by("acct") == "组合A（组合）"

    combo.release_all()
    assert leave.poll("acct") is True
    assert aq.blocked_by("acct") == "退频道B（批量退频道）"
    assert stats.poll("acct") is False

    leave.release_all()
    assert stats.poll("acct") is True
    assert aq.blocked_by("acct") == "统计C（更新统计）"
    stats.release_all()
    assert aq.snapshot()["running"] == 0
    assert aq.waiting_count() == 0


def test_headroom_reports_cap_boundary():
    """启动前预检：排队已满时 headroom 返回不可登记，并给出已等待数与上限。"""
    holder = _session(ts.TaskService.TASK_SIGN, "holder", cap=1)
    holder.request(["acct"])
    _session(ts.TaskService.TASK_GIVEAWAY, "w1", cap=1).request(["acct"])

    ok, waiting, cap = _session(ts.TaskService.TASK_COMBO, "probe", cap=1).headroom(
        ["acct"]
    )
    assert (ok, waiting, cap) == (False, 1, 1)

    # 上限 0 时不拦
    ok0, _, cap0 = _session(ts.TaskService.TASK_COMBO, "probe0", cap=0).headroom(
        ["acct"]
    )
    assert (ok0, cap0) == (True, 0)
