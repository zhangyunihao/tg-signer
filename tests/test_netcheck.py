"""netcheck 探测语义：TCP 通了但真实 RPC 回不来时也必须判定为网络不可用。"""

import asyncio

from tg_signer import netcheck


def test_probe_ok_requires_rpc(monkeypatch):
    calls = []

    async def _tcp(proxy, timeout):
        calls.append("tcp")

    async def _rpc(proxy, timeout):
        calls.append("rpc")

    monkeypatch.setattr(netcheck, "_probe_tcp", _tcp)
    monkeypatch.setattr(netcheck, "probe_mtproto_rpc", _rpc)

    ok, detail = asyncio.run(netcheck.probe_telegram_connectivity())
    assert ok is True
    assert "RPC 正常" in detail
    assert calls == ["tcp", "rpc"]


def test_handshake_ok_but_rpc_timeout_is_unavailable(monkeypatch):
    """手机代理拥塞时 TCP 握手照样成功，此时不能再报「网络正常」。"""

    async def _tcp(proxy, timeout):
        return None

    async def _rpc(proxy, timeout):
        raise TimeoutError("Request timed out")

    monkeypatch.setattr(netcheck, "_probe_tcp", _tcp)
    monkeypatch.setattr(netcheck, "probe_mtproto_rpc", _rpc)

    ok, detail = asyncio.run(netcheck.probe_telegram_connectivity())
    assert ok is False
    assert "RPC 不通" in detail
    assert "TimeoutError" in detail


def test_handshake_failure_reports_connect_error(monkeypatch):
    async def _tcp(proxy, timeout):
        raise OSError("network unreachable")

    async def _rpc(proxy, timeout):  # pragma: no cover - 不应被调用
        raise AssertionError("握手失败时不应再发 RPC")

    monkeypatch.setattr(netcheck, "_probe_tcp", _tcp)
    monkeypatch.setattr(netcheck, "probe_mtproto_rpc", _rpc)

    ok, detail = asyncio.run(netcheck.probe_telegram_connectivity())
    assert ok is False
    assert "连接失败" in detail
    assert "network unreachable" in detail
