"""随机发言「临时语库」测试：按行解析、留空回退内置语库、启动时装配任务语库。"""

import asyncio
from pathlib import Path

import pytest

from tg_signer.phrases import PHRASES, parse_custom_phrases, phrase_pool_label
from tg_signer.webui import account_queue as aq
from tg_signer.webui.random_chat import RandomChatEngine


def test_parse_custom_phrases_trims_and_drops_blank_lines():
    """逐行去空白、丢弃空行，保留原有顺序。"""
    assert parse_custom_phrases(" 今天天气不错 \n\n群里挺热闹\n   ") == [
        "今天天气不错",
        "群里挺热闹",
    ]


def test_parse_custom_phrases_empty_means_builtin():
    """空文本/纯空白都表示使用内置语库。"""
    assert parse_custom_phrases("") == []
    assert parse_custom_phrases("\n  \n") == []
    assert parse_custom_phrases(None) == []


def test_phrase_pool_label_shows_source():
    """任务列表展示语库来源：有临时语库显示条数，否则显示内置条数。"""
    assert phrase_pool_label({"custom_phrases": ["a", "b"]}) == "临时 2 条"
    assert phrase_pool_label({}) == f"内置 {len(PHRASES)} 条"


@pytest.mark.asyncio
async def test_start_uses_custom_phrases_when_provided(monkeypatch):
    """任务配置了临时语库时，引擎使用该语库且标记为临时语库。"""
    engine = RandomChatEngine()
    captured: dict = {}

    async def fake_loop(*_args, **_kwargs):
        captured["pool"] = list(engine.pool)
        captured["custom"] = engine.using_custom_pool
        await asyncio.sleep(0)

    monkeypatch.setattr(engine, "_loop", fake_loop)
    try:
        assert await engine.start(
            ["acc"],
            123,
            1,
            Path("."),
            lambda _msg: None,
            phrases=["测试语料一", "测试语料二"],
        )
        await asyncio.wait_for(engine._task, timeout=5)
    finally:
        engine._lease.release_all()
        aq.reset()

    assert captured == {"pool": ["测试语料一", "测试语料二"], "custom": True}


@pytest.mark.asyncio
async def test_start_falls_back_to_builtin_phrases(monkeypatch):
    """临时语库留空时回退内置语库。"""
    engine = RandomChatEngine()
    captured: dict = {}

    async def fake_loop(*_args, **_kwargs):
        captured["pool"] = list(engine.pool)
        captured["custom"] = engine.using_custom_pool
        await asyncio.sleep(0)

    monkeypatch.setattr(engine, "_loop", fake_loop)
    try:
        assert await engine.start(
            ["acc"],
            123,
            1,
            Path("."),
            lambda _msg: None,
            phrases=[],
        )
        await asyncio.wait_for(engine._task, timeout=5)
    finally:
        engine._lease.release_all()
        aq.reset()

    assert captured == {"pool": list(PHRASES), "custom": False}
