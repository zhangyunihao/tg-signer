"""随机发言「同一群组只允许一个账号发言」全局设置测试。"""

import asyncio
import json
from pathlib import Path

import pytest

from tg_signer.webui import account_queue as aq
from tg_signer.webui import random_chat


class FakeClient:
    def __init__(self, name: str) -> None:
        self.name = name
        self.sent: list[str] = []

    async def connect(self) -> bool:
        return True

    async def get_me(self):
        return type("Me", (), {"first_name": "nick"})()


async def _fake_disconnect(client) -> None:
    return None


def test_group_exclusive_setting_roundtrip(tmp_path):
    """全局设置默认关闭，写入后读到开启，可再次关闭。"""
    assert random_chat.load_random_chat_group_exclusive(tmp_path) is False
    random_chat.save_random_chat_group_exclusive(tmp_path, True)
    assert random_chat.load_random_chat_group_exclusive(tmp_path) is True
    data = json.loads(
        (Path(tmp_path) / "webui_win_settings.json").read_text(encoding="utf-8")
    )
    assert data["random_chat_group_exclusive"] is True
    random_chat.save_random_chat_group_exclusive(tmp_path, False)
    assert random_chat.load_random_chat_group_exclusive(tmp_path) is False


def _install_fakes(monkeypatch):
    monkeypatch.setattr(
        random_chat, "get_client", lambda name, workdir=None: FakeClient(name)
    )
    monkeypatch.setattr(random_chat, "safe_disconnect", _fake_disconnect)


@pytest.mark.asyncio
async def test_group_exclusive_serializes_accounts(monkeypatch):
    """开启后同一群组内的多个账号按顺序执行，任意时刻只有一个账号在发言。"""
    aq.reset()
    _install_fakes(monkeypatch)
    active = 0
    peak = 0
    pairs: list[tuple[str, str]] = []

    engine = random_chat.RandomChatEngine()
    engine._stop = asyncio.Event()
    engine._group_exclusive = True

    async def fake_account_loop(
        client,
        account,
        chat_id,
        interval,
        log,
        delete_after,
        total_count,
        on_send_done=None,
    ):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        pairs.append(("start", account))
        await asyncio.sleep(0.05)
        pairs.append(("end", account))
        active -= 1
        if on_send_done is not None:
            on_send_done()
        engine.progress[account] = 1

    monkeypatch.setattr(engine, "_account_loop", fake_account_loop)
    logs: list[str] = []
    try:
        await engine._loop(["a", "b", "c"], 123, 1, Path("."), logs.append, 0, 1)
    finally:
        aq.reset()

    assert peak == 1
    assert [kind for kind, _ in pairs] == ["start", "end"] * 3
    assert any("同一群组只允许一个账号发言" in line for line in logs)


@pytest.mark.asyncio
async def test_group_exclusive_off_keeps_parallel(monkeypatch):
    """默认关闭时保持原有并发行为（不同账号同时发言）。"""
    aq.reset()
    _install_fakes(monkeypatch)
    active = 0
    peak = 0

    engine = random_chat.RandomChatEngine()
    engine._stop = asyncio.Event()

    async def fake_account_loop(
        client, account, chat_id, interval, log, delete_after, total_count
    ):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.05)
        active -= 1
        engine.progress[account] = 1

    monkeypatch.setattr(engine, "_account_loop", fake_account_loop)
    logs: list[str] = []
    try:
        await engine._loop(["a", "b", "c"], 456, 1, Path("."), logs.append, 0, 1)
    finally:
        aq.reset()

    assert peak == 3
    assert not any("同一群组只允许一个账号发言" in line for line in logs)


@pytest.mark.asyncio
async def test_two_tasks_same_group_do_not_overlap(monkeypatch):
    """两个任务使用同一群组（不同账号）时，开启后也按顺序执行。"""
    aq.reset()
    _install_fakes(monkeypatch)
    active = 0
    peak = 0

    def make_engine():
        engine = random_chat.RandomChatEngine()
        engine._stop = asyncio.Event()
        engine._group_exclusive = True

        async def fake_account_loop(client, account, *args, **kwargs):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.05)
            active -= 1
            engine.progress[account] = 1

        monkeypatch.setattr(engine, "_account_loop", fake_account_loop)
        return engine

    engine1 = make_engine()
    engine2 = make_engine()
    logs: list[str] = []
    try:
        await asyncio.gather(
            engine1._loop(["a"], 789, 1, Path("."), logs.append, 0, 1),
            engine2._loop(["b"], 789, 1, Path("."), logs.append, 0, 1),
        )
    finally:
        aq.reset()

    assert peak == 1
    assert any("等待本群其它账号结束发言" in line for line in logs)


@pytest.mark.asyncio
async def test_waiting_for_group_slot_can_be_stopped():
    """等待本群其它账号期间停止任务：立即返回 False，不持有槽位。"""
    lock = random_chat._group_lock(999)
    await lock.acquire()
    engine = random_chat.RandomChatEngine()
    engine._stop = asyncio.Event()
    logs: list[str] = []
    try:
        task = asyncio.create_task(engine._wait_group_slot(lock, "a", logs.append))
        for _ in range(100):
            if engine._group_wait == "a":
                break
            await asyncio.sleep(0.01)
        engine._stop.set()
        assert await asyncio.wait_for(task, timeout=5) is False
        assert engine._group_wait is None
    finally:
        lock.release()


@pytest.mark.asyncio
async def test_waiting_status_text(monkeypatch):
    """等待群组槽位时状态列展示等待信息，而不是普通运行中。"""
    engine = random_chat.RandomChatEngine()
    engine._task = asyncio.ensure_future(asyncio.sleep(10))
    engine._group_wait = "acc"
    try:
        assert engine.progress_text() == "运行中 (等待本群其它账号发言：acc)"
    finally:
        engine._task.cancel()
        try:
            await engine._task
        except asyncio.CancelledError:
            pass
        engine._task = None
