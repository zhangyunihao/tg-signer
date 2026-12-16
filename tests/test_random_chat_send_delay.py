"""随机发言「发送延迟」测试：延迟期间不连接账号、可随时停止。"""

import asyncio
import time
from pathlib import Path

import pytest

from tg_signer.webui import random_chat
from tg_signer.webui.random_chat import RandomChatEngine


@pytest.mark.asyncio
async def test_send_delay_waits_before_connecting(monkeypatch):
    """延迟未结束时不会连接账号；期间点停止立即退出，不等到延迟到期。"""
    engine = RandomChatEngine()
    engine._stop = asyncio.Event()
    engine.pool = ["hi"]
    logs: list[str] = []
    connected = {"n": 0}

    def fake_get_client(name, workdir=None):
        connected["n"] += 1
        raise AssertionError("发送延迟期间不应连接账号")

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
    assert any("发送延迟" in line for line in logs)
    assert engine._delay_until is None


@pytest.mark.asyncio
async def test_progress_text_reports_send_delay():
    """等待延迟期间状态文本显示剩余秒数，便于在任务列表里看到。"""
    engine = RandomChatEngine()
    engine._task = asyncio.create_task(asyncio.sleep(5))
    engine._delay_until = time.monotonic() + 12

    text = engine.progress_text()

    assert text is not None and "延迟发送" in text
    engine._task.cancel()
    try:
        await engine._task
    except asyncio.CancelledError:
        pass
