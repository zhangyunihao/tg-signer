"""随机发言近期语料落盘测试：窗口在内存推进，文件 IO 不落在事件循环上。"""

import asyncio
import json
import threading
from pathlib import Path

import pytest

from tg_signer.webui import account_queue as aq
from tg_signer.webui import random_chat


def test_pick_text_defers_flush_to_batch(monkeypatch):
    """抽语料只推进内存窗口，攒够一批才调度落盘，不再每条都写文件。"""
    engine = random_chat.RandomChatEngine()
    engine._recent_path = Path("random_chat_recent.json")
    engine._recent_key = "1"
    engine.pool = [f"语料{i}" for i in range(50)]

    calls: list[int] = []
    monkeypatch.setattr(engine, "_schedule_recent_flush", lambda: calls.append(1))

    for _ in range(engine.RECENT_FLUSH_EVERY - 1):
        engine._pick_text()
    assert calls == []
    assert len(engine._recent) == engine.RECENT_FLUSH_EVERY - 1

    engine._pick_text()
    assert calls == [1]
    # 窗口内不重复抽取
    assert len(set(engine._recent)) == len(engine._recent)


@pytest.mark.asyncio
async def test_start_reads_recent_in_worker_thread(tmp_path, monkeypatch):
    """启动时读盘在线程里执行，收尾时自动落盘一次。"""
    path = tmp_path / "random_chat_recent.json"
    path.write_text(
        json.dumps({"7": ["旧语料"], "8": ["别的任务"]}, ensure_ascii=False),
        encoding="utf-8",
    )
    engine = random_chat.RandomChatEngine()

    async def fake_loop(*_args, **_kwargs):
        await asyncio.sleep(0.05)

    monkeypatch.setattr(engine, "_loop", fake_loop)

    threads: list[str] = []
    original_load = engine._load_recent

    def spy_load():
        threads.append(threading.current_thread().name)
        return original_load()

    monkeypatch.setattr(engine, "_load_recent", spy_load)

    scheduled: list[int] = []
    original_schedule = engine._schedule_recent_flush

    def spy_schedule():
        scheduled.append(1)
        original_schedule()

    try:
        assert await engine.start(
            ["acc"],
            123,
            1,
            Path("."),
            lambda _msg: None,
            recent_path=path,
            recent_key="7",
        )
        monkeypatch.setattr(engine, "_schedule_recent_flush", spy_schedule)
        assert list(engine._recent) == ["旧语料"]
        assert threads and threads[0] != threading.current_thread().name

        await asyncio.wait_for(engine._task, timeout=5)
        for _ in range(200):
            if scheduled and not engine._recent_flushing:
                break
            await asyncio.sleep(0.01)
        assert scheduled == [1]
    finally:
        engine._lease.release_all()
        aq.reset()


@pytest.mark.asyncio
async def test_flush_merges_other_task_keys(tmp_path):
    """落盘按任务键合并写回，不会覆盖其它任务的最近窗口。"""
    path = tmp_path / "random_chat_recent.json"
    path.write_text(
        json.dumps({"7": ["旧语料"], "8": ["别的任务"]}, ensure_ascii=False),
        encoding="utf-8",
    )
    engine = random_chat.RandomChatEngine()
    engine._recent_path = path
    engine._recent_key = "7"
    engine._recent.append("新语料")

    await engine._flush_recent()

    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["7"] == ["新语料"]
    assert data["8"] == ["别的任务"]
