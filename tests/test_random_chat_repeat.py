"""随机发言重复执行测试：每轮结束断开连接，等待间隔期间不占用 session 数据库。"""

import asyncio
import sqlite3
from pathlib import Path

import pytest

from tg_signer.webui import account_queue as aq
from tg_signer.webui import random_chat
from tg_signer.webui import task_service as ts


class FakeClient:
    def __init__(self, name: str) -> None:
        self.name = name
        self.connected = False
        self.sent: list[str] = []

    async def connect(self) -> bool:
        self.connected = True
        return True

    async def get_me(self):
        return type("Me", (), {"first_name": "nick"})()


@pytest.mark.asyncio
async def test_repeat_rounds_disconnect_between_rounds(monkeypatch):
    """重复 2 次 = 共 3 轮；每轮结束断开连接，下一轮重新连接。"""
    events: list[str] = []
    clients: list[FakeClient] = []

    def fake_get_client(name, workdir=None):
        events.append("connect")
        client = FakeClient(name)
        clients.append(client)
        return client

    async def fake_safe_disconnect(client):
        client.connected = False
        events.append("disconnect")

    monkeypatch.setattr(random_chat, "get_client", fake_get_client)
    monkeypatch.setattr(random_chat, "safe_disconnect", fake_safe_disconnect)

    engine = random_chat.RandomChatEngine()
    engine._stop = asyncio.Event()
    engine.pool = ["hi"]

    async def fake_account_loop(
        client, account, chat_id, interval, log, delete_after, total_count
    ):
        client.sent.append("hi")
        engine.progress[account] = len(client.sent)

    monkeypatch.setattr(engine, "_account_loop", fake_account_loop)
    logs: list[str] = []

    await engine._loop(
        ["acc"],
        123,
        1,
        Path("."),
        logs.append,
        0,
        1,
        repeat_count=2,
        repeat_interval=1,
    )

    assert events == ["connect", "disconnect"] * 3
    assert all(c.connected is False for c in clients)
    assert sum(len(c.sent) for c in clients) == 3
    assert engine._round == 3
    assert engine._total_sent == 3
    assert any("不占用 session 数据库" in line for line in logs)
    assert any("随机发言任务完成" in line for line in logs)


@pytest.mark.asyncio
async def test_stop_during_wait_ends_task(monkeypatch):
    """等待下一轮期间停止任务：不再连接下一轮。"""
    events: list[str] = []

    def fake_get_client(name, workdir=None):
        events.append("connect")
        return FakeClient(name)

    async def fake_safe_disconnect(client):
        events.append("disconnect")

    async def fake_account_loop(
        client, account, chat_id, interval, log, delete_after, total_count
    ):
        return None

    monkeypatch.setattr(random_chat, "get_client", fake_get_client)
    monkeypatch.setattr(random_chat, "safe_disconnect", fake_safe_disconnect)

    engine = random_chat.RandomChatEngine()
    engine._stop = asyncio.Event()
    monkeypatch.setattr(engine, "_account_loop", fake_account_loop)
    logs: list[str] = []

    task = asyncio.create_task(
        engine._loop(
            ["acc"],
            123,
            1,
            Path("."),
            logs.append,
            0,
            1,
            repeat_count=5,
            repeat_interval=30,
        )
    )
    # 等首轮结束进入等待状态后停止
    for _ in range(100):
        if engine._next_round_at is not None:
            break
        await asyncio.sleep(0.01)
    engine._stop.set()
    await asyncio.wait_for(task, timeout=5)

    assert events == ["connect", "disconnect"]
    assert any("随机发言已停止" in line for line in logs)


@pytest.mark.asyncio
async def test_queued_task_is_stoppable_without_connecting(monkeypatch):
    """排队等账号时 queued=True，停止后无需连接即可收尾（支持排队中直接删除）。"""
    aq.reset()

    def fail_get_client(name, workdir=None):
        raise AssertionError("排队中的任务不应去连接账号")

    monkeypatch.setattr(random_chat, "get_client", fail_get_client)

    engine = random_chat.RandomChatEngine()
    logs: list[str] = []
    # 另一个任务先占住账号，让本任务只能排队
    holder = ts.TaskService.session("holder", "占用任务", ts.TaskService.TASK_SIGN)
    assert holder.request(["acc"]) == (["acc"], [])
    try:
        assert await engine.start(["acc"], 123, 5, Path("."), logs.append)
        for _ in range(200):
            if engine.queued:
                break
            await asyncio.sleep(0.01)
        assert engine.queued is True

        await engine.stop()
        for _ in range(200):
            if not engine.running:
                break
            await asyncio.sleep(0.01)

        assert engine.running is False
        assert any("排队中" in line for line in logs)
        assert any("随机发言已停止" in line for line in logs)
    finally:
        holder.release_all()
        aq.reset()


@pytest.mark.asyncio
async def test_connect_timeout_retries_before_giving_up(monkeypatch):
    """连接超时先重试一次；第二次成功时本轮照常开始，不再直接结束任务。"""
    attempts: list[str] = []

    class SlowClient(FakeClient):
        async def connect(self):
            await asyncio.sleep(5)
            return True

    def fake_get_client(name, workdir=None):
        attempts.append(name)
        return SlowClient(name) if len(attempts) == 1 else FakeClient(name)

    async def fake_safe_disconnect(client):
        return None

    monkeypatch.setattr(random_chat, "get_client", fake_get_client)
    monkeypatch.setattr(random_chat, "safe_disconnect", fake_safe_disconnect)
    monkeypatch.setattr(random_chat.RandomChatEngine, "CONNECT_TIMEOUT", 0.01)
    monkeypatch.setattr(random_chat.RandomChatEngine, "CONNECT_RETRY_DELAY", 0.01)

    engine = random_chat.RandomChatEngine()
    engine._stop = asyncio.Event()
    logs: list[str] = []

    clients, locked = await engine._connect_all(["acc"], Path("."), logs.append)

    assert attempts == ["acc", "acc"]
    assert list(clients) == ["acc"]
    assert locked == []
    assert any("连接超时" in line and "第 1/2 次" in line for line in logs)
    assert any("已连接" in line for line in logs)


def test_session_db_locked_probe_detects_writer(tmp_path):
    """探测能区分 session 数据库是否被其他连接写锁定。"""
    missing = tmp_path / "missing.session"
    assert random_chat.session_db_locked(missing) is False

    path = tmp_path / "acc.session"
    writer = sqlite3.connect(str(path), timeout=0.1)
    try:
        writer.execute("CREATE TABLE t (x INTEGER)")
        writer.commit()
        writer.execute("BEGIN IMMEDIATE")
        try:
            assert random_chat.session_db_locked(path) is True
            writer.rollback()
        except Exception:
            writer.rollback()
            raise
        assert random_chat.session_db_locked(path) is False
    finally:
        writer.close()


@pytest.mark.asyncio
async def test_send_progress_callback_reports_running_count(monkeypatch):
    """每条发送成功都回调累计条数，供界面增量落盘（进程/页面中断也不丢计数）。"""
    counts: list[int] = []

    class SendClient(FakeClient):
        async def send_message(self, chat_id, text):
            self.sent.append(text)
            if len(self.sent) >= 2:
                engine._stop.set()
            return type("Msg", (), {"id": len(self.sent), "chat": None})()

    engine = random_chat.RandomChatEngine()
    engine._stop = asyncio.Event()
    engine.pool = ["hi"]
    engine._on_sent = counts.append
    monkeypatch.setattr(random_chat.random, "uniform", lambda _a, _b: 0.0)

    await engine._account_loop(SendClient("acc"), "acc", 123, 0, lambda _m: None, 0, 0)

    assert counts == [1, 2]
    assert engine.sent_count == 2


@pytest.mark.asyncio
async def test_stop_marks_run_as_stopped():
    """停止请求记录在引擎上：页面重连后新会话再停止也能判为「已停止」。"""
    engine = random_chat.RandomChatEngine()
    engine._stop = asyncio.Event()
    assert engine.stop_requested is False

    await engine.stop()

    assert engine.stop_requested is True


def test_format_wait():
    assert random_chat.format_wait(0) == "0秒"
    assert random_chat.format_wait(30) == "30秒"
    assert random_chat.format_wait(600) == "10分钟"
    assert random_chat.format_wait(7200) == "2小时"


@pytest.mark.asyncio
async def test_db_locked_postpones_and_retries(monkeypatch):
    """到点执行时数据库被占用：不结束任务，延后后重试同一轮。"""
    attempts: list[str] = []

    def fake_get_client(name, workdir=None):
        attempts.append(name)
        if len(attempts) == 1:
            raise sqlite3.OperationalError("database is locked")
        return FakeClient(name)

    async def fake_safe_disconnect(client):
        return None

    monkeypatch.setattr(random_chat, "get_client", fake_get_client)
    monkeypatch.setattr(random_chat, "safe_disconnect", fake_safe_disconnect)

    engine = random_chat.RandomChatEngine()
    engine._stop = asyncio.Event()
    engine.pool = ["hi"]
    monkeypatch.setattr(engine, "LOCK_RETRY_SECONDS", 0.01)

    async def fake_account_loop(
        client, account, chat_id, interval, log, delete_after, total_count
    ):
        client.sent.append("hi")
        engine.progress[account] = len(client.sent)

    monkeypatch.setattr(engine, "_account_loop", fake_account_loop)
    logs: list[str] = []

    await engine._loop(
        ["acc"], 123, 1, Path("."), logs.append, 0, 1, repeat_count=0, repeat_interval=0
    )

    assert attempts == ["acc", "acc"]
    assert any("数据库被其他任务占用" in line and "重试" in line for line in logs)
    assert engine._total_sent == 1
    assert any("随机发言任务完成" in line for line in logs)
    assert engine._lock_wait_until is None


@pytest.mark.asyncio
async def test_db_locked_gives_up_after_max_retries(monkeypatch):
    """数据库一直被占用：达到最大重试次数后结束任务，不无限等待。"""
    attempts: list[str] = []

    def fake_get_client(name, workdir=None):
        attempts.append(name)
        raise sqlite3.OperationalError("database is locked")

    async def fake_safe_disconnect(client):
        return None

    monkeypatch.setattr(random_chat, "get_client", fake_get_client)
    monkeypatch.setattr(random_chat, "safe_disconnect", fake_safe_disconnect)

    engine = random_chat.RandomChatEngine()
    engine._stop = asyncio.Event()
    monkeypatch.setattr(engine, "LOCK_RETRY_SECONDS", 0.01)
    monkeypatch.setattr(engine, "LOCK_MAX_RETRIES", 2)
    logs: list[str] = []

    await engine._loop(["acc"], 123, 1, Path("."), logs.append, 0, 1)

    # 首次连接 + 2 次重试后放弃
    assert len(attempts) == 3
    assert any("数据库持续被占用" in line and "已重试 2 次" in line for line in logs)
    assert not any("随机发言任务完成" in line for line in logs)


@pytest.mark.asyncio
async def test_db_locked_retry_can_be_stopped(monkeypatch):
    """数据库占用等待期间可立即停止任务，不再重连。"""
    attempts: list[str] = []

    def fake_get_client(name, workdir=None):
        attempts.append(name)
        raise sqlite3.OperationalError("database is locked")

    async def fake_safe_disconnect(client):
        return None

    monkeypatch.setattr(random_chat, "get_client", fake_get_client)
    monkeypatch.setattr(random_chat, "safe_disconnect", fake_safe_disconnect)

    engine = random_chat.RandomChatEngine()
    engine._stop = asyncio.Event()
    monkeypatch.setattr(engine, "LOCK_RETRY_SECONDS", 60)
    logs: list[str] = []

    task = asyncio.create_task(
        engine._loop(["acc"], 123, 1, Path("."), logs.append, 0, 1)
    )
    for _ in range(100):
        if engine._lock_wait_until is not None:
            break
        await asyncio.sleep(0.01)
    engine._stop.set()
    await asyncio.wait_for(task, timeout=5)

    assert attempts == ["acc"]
    assert any("随机发言已停止" in line for line in logs)


@pytest.mark.asyncio
async def test_busy_account_does_not_block_free_accounts(monkeypatch):
    """只等被占用的账号：空闲账号先发，被占用的账号空闲后再加入本轮。"""
    aq.reset()
    aq.request("other-task", "其它任务", "自动抽奖", ["acc2"])
    started: list[str] = []
    acc1_started = asyncio.Event()
    both_done = asyncio.Event()
    logs: list[str] = []

    monkeypatch.setattr(
        random_chat, "get_client", lambda name, workdir=None: FakeClient(name)
    )

    async def fake_safe_disconnect(client):
        return None

    monkeypatch.setattr(random_chat, "safe_disconnect", fake_safe_disconnect)

    engine = random_chat.RandomChatEngine()
    engine._stop = asyncio.Event()

    async def fake_account_loop(
        client, account, chat_id, interval, log, delete_after, total_count
    ):
        started.append(account)
        engine.progress[account] = 1
        if account == "acc1":
            acc1_started.set()
        if len(started) >= 2:
            both_done.set()
        await asyncio.sleep(0.05)

    monkeypatch.setattr(engine, "_account_loop", fake_account_loop)
    task = asyncio.create_task(
        engine._loop(["acc1", "acc2"], 123, 1, Path("."), logs.append, 0, 1)
    )
    engine._task = task
    try:
        await asyncio.wait_for(acc1_started.wait(), timeout=5)
        # acc1 空闲立即开跑并持有租约；acc2 仍被其它任务占用，只等它
        assert started == ["acc1"]
        assert aq.blocked_by("acc1") is not None
        assert aq.blocked_by("acc2") == "其它任务（自动抽奖）"
        assert engine.queued is False
        assert engine.progress_text().startswith("运行中")
        assert "等待 1 个账号空闲" in engine.progress_text()

        aq.release("other-task", ["acc2"])
        await asyncio.wait_for(both_done.wait(), timeout=5)
        await asyncio.wait_for(task, timeout=5)

        assert started == ["acc1", "acc2"]
        assert aq.blocked_by("acc1") is None
        assert aq.blocked_by("acc2") is None
        assert any("加入本轮发言" in line for line in logs)
    finally:
        if not task.done():
            engine._stop.set()
            await asyncio.wait_for(task, timeout=5)
        engine._task = None
        aq.reset()


@pytest.mark.asyncio
async def test_acquire_account_waits_fifo_and_cancels_on_stop():
    """单账号租约等待：被占用时登记排队，停止时取消等待条目。"""
    aq.reset()
    aq.request("other-task", "其它任务", "签到", ["acc"])
    engine = random_chat.RandomChatEngine()
    engine._stop = asyncio.Event()
    engine._lease = ts.TaskService.session(
        "random_chat|test-acquire", "随机发言", ts.TaskService.TASK_RANDOM_CHAT
    )
    logs: list[str] = []
    task = asyncio.create_task(engine._acquire_account("acc", logs.append))
    for _ in range(100):
        if engine._queue_text:
            break
        await asyncio.sleep(0.01)
    assert engine._queue_text
    assert aq.waiting_count() == 1
    engine._stop.set()
    assert await asyncio.wait_for(task, timeout=5) is False
    assert aq.waiting_count() == 0
    assert aq.blocked_by("acc") == "其它任务（签到）"
    aq.reset()
