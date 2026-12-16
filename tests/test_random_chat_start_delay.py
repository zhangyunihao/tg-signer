"""随机发言「启动前等待」测试：等待期间不连接账号、可随时停止、仅在第一轮生效。"""

import asyncio
import time
from pathlib import Path

import pytest

from tg_signer.webui import random_chat
from tg_signer.webui.random_chat import RandomChatEngine


@pytest.mark.asyncio
async def test_start_delay_waits_before_connecting(monkeypatch):
    """等待未结束时不会连接账号；期间点停止立即退出，不等到等待到期。"""
    engine = RandomChatEngine()
    engine._stop = asyncio.Event()
    engine.pool = ["hi"]
    logs: list[str] = []
    connected = {"n": 0}

    def fake_get_client(name, workdir=None):
        connected["n"] += 1
        raise AssertionError("启动前等待期间不应连接账号")

    monkeypatch.setattr(random_chat, "get_client", fake_get_client)

    async def stop_soon() -> None:
        await asyncio.sleep(0.1)
        engine._stop.set()

    stopper = asyncio.create_task(stop_soon())
    started = time.monotonic()
    await engine._loop(["acc"], 123, 1, Path("."), logs.append, 0, 1, send_delay=30)
    elapsed = time.monotonic() - started
    await stopper

    assert elapsed < 5
    assert connected["n"] == 0
    assert any("启动前等待" in line for line in logs)
    assert engine._delay_until is None


@pytest.mark.asyncio
async def test_start_delay_only_applies_to_first_round(monkeypatch):
    """重复多轮时只等一次：第二轮开始前不再进入等待。"""
    engine = RandomChatEngine()
    engine._stop = asyncio.Event()
    engine.pool = ["hi"]
    waits: list[int] = []

    async def fake_wait(delay: int, log) -> bool:
        waits.append(delay)
        return False  # 模拟等待结束

    async def fake_acquire(accounts, log) -> bool:
        return True

    async def fake_connect(accounts, session_dir, log):
        return {name: object() for name in accounts}, []

    async def fake_account_loop(*args, **kwargs) -> None:
        return None

    async def fake_disconnect(client) -> None:
        return None

    async def fake_next_round(wait: int, round_no: int, log) -> bool:
        return False

    engine._wait_start_delay = fake_wait  # type: ignore[method-assign]
    engine._acquire_accounts = fake_acquire  # type: ignore[method-assign]
    engine._connect_all = fake_connect  # type: ignore[method-assign]
    engine._account_loop = fake_account_loop  # type: ignore[method-assign]
    engine._wait_next_round = fake_next_round  # type: ignore[method-assign]
    monkeypatch.setattr(random_chat, "safe_disconnect", fake_disconnect)

    await engine._loop(
        ["acc"], 123, 1, Path("."), lambda *_: None, 0, 0, repeat_count=1, send_delay=8
    )

    assert engine._rounds == 2
    assert waits == [8]


@pytest.mark.asyncio
async def test_progress_text_reports_start_delay():
    """等待期间状态文本显示剩余秒数，便于在任务列表里看到。"""
    engine = RandomChatEngine()
    engine._task = asyncio.create_task(asyncio.sleep(5))
    engine._delay_until = time.monotonic() + 12

    text = engine.progress_text()

    assert text is not None and "启动前等待" in text
    engine._task.cancel()
    try:
        await engine._task
    except asyncio.CancelledError:
        pass
