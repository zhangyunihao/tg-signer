"""随机发言账号授权检测：失败后冷却，避免页面重连反复探测被占用的 session。"""

import pytest

from tg_signer.webui import random_chat


def _reset_authz_state() -> None:
    random_chat._AUTHZ_CACHE.clear()
    random_chat._AUTHZ_PENDING.clear()
    random_chat._AUTHZ_RETRY_AFTER.clear()


@pytest.mark.asyncio
async def test_failed_authz_check_backs_off(monkeypatch, tmp_path):
    _reset_authz_state()
    calls: list[str] = []

    async def fake_check(account, session_dir):
        calls.append(account)
        return None

    monkeypatch.setattr(random_chat, "_check_account_authorized", fake_check)
    try:
        random_chat.schedule_auth_checks(tmp_path, ["a"])
        await random_chat._AUTHZ_TASK["task"]
        # 冷却期内再次刷新页面不应重新探测同一个失败账号
        random_chat.schedule_auth_checks(tmp_path, ["a"])
        await random_chat._AUTHZ_TASK["task"]
        assert calls == ["a"]
    finally:
        _reset_authz_state()


@pytest.mark.asyncio
async def test_successful_authz_check_is_cached(monkeypatch, tmp_path):
    _reset_authz_state()
    calls: list[str] = []

    async def fake_check(account, session_dir):
        calls.append(account)
        return True

    monkeypatch.setattr(random_chat, "_check_account_authorized", fake_check)
    try:
        random_chat.schedule_auth_checks(tmp_path, ["a"])
        await random_chat._AUTHZ_TASK["task"]
        random_chat.schedule_auth_checks(tmp_path, ["a"])
        await random_chat._AUTHZ_TASK["task"]
        assert calls == ["a"]
        assert random_chat.authz_cached(tmp_path, "a") is True
    finally:
        _reset_authz_state()
