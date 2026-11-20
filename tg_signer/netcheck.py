"""Telegram 连通性探测：确认当前代理（或直连）能否真正完成 Telegram RPC。

WebUI 页面初始化自检与组合任务「开始时间」到达后的检查共用本模块，
避免两处各写一份握手逻辑。

只做 TCP 握手不足以说明网络可用：手机代理/VPN 拥塞时握手照样成功，
但 get_chat_history 这类 MTProto 请求会在 30 秒后超时。因此握手通过后
再用匿名连接发一次 ``help.GetConfig``，RPC 也能往返才算网络可用。
"""

import asyncio
import logging
from urllib.parse import quote

logger = logging.getLogger(__name__)

TELEGRAM_DC_HOST = "149.154.167.51"
TELEGRAM_DC_PORT = 443
DEFAULT_TIMEOUT = 8.0
# 真实 RPC 探测的超时：首次连接需要生成授权密钥（DH 握手），比纯 TCP
# 握手慢，链路拥塞时也要留出足够余量再判定「RPC 不通」
DEFAULT_RPC_TIMEOUT = 12.0


def _route_text(proxy: dict | None) -> str:
    """把代理配置格式化为日志/提示用文本（未配置代理时为「直连」）。"""
    if proxy and proxy.get("hostname"):
        return f"通过代理 {proxy['hostname']}:{proxy['port']}"
    return "直连"


async def _probe_tcp(proxy: dict | None, timeout: float) -> None:
    """打通到 Telegram DC 的 TCP（或经代理）连接；失败抛异常。"""
    if proxy and proxy.get("scheme") in ("socks5", "socks4", "http"):
        from python_socks.async_.asyncio import Proxy as SocksProxy

        auth = ""
        if proxy.get("username"):
            auth = (
                f"{quote(str(proxy['username']))}:"
                f"{quote(str(proxy['password'] or ''))}@"
            )
        proxy_url = f"{proxy['scheme']}://{auth}{proxy['hostname']}:{proxy['port']}"
        sock = await asyncio.wait_for(
            SocksProxy.from_url(proxy_url).connect(
                dest_host=TELEGRAM_DC_HOST, dest_port=TELEGRAM_DC_PORT
            ),
            timeout=timeout,
        )
        sock.close()
    else:
        writer = None
        try:
            _, writer = await asyncio.wait_for(
                asyncio.open_connection(TELEGRAM_DC_HOST, TELEGRAM_DC_PORT),
                timeout=timeout,
            )
        finally:
            if writer is not None:
                writer.close()


async def probe_mtproto_rpc(proxy: dict | None, timeout: float) -> None:
    """用匿名（未登录）连接发一次 help.GetConfig，验证 MTProto 往返。

    只到 connect 为止：不做 start()，避免 pyrogram 因未登录账号去要手机号。
    RPC 抛异常即视为网络不可用（TCP 通了但请求回不来，正是手机代理的典型症状）。
    """
    from pyrogram import Client
    from pyrogram.raw import functions

    from tg_signer.core import get_api_config

    api_id, api_hash = get_api_config()
    client = Client(
        "netcheck_probe",
        api_id=api_id,
        api_hash=api_hash,
        proxy=proxy,
        in_memory=True,
        no_updates=True,
    )
    try:
        await asyncio.wait_for(client.connect(), timeout=timeout)
        await asyncio.wait_for(
            client.invoke(functions.help.GetConfig()), timeout=timeout
        )
    finally:
        try:
            await asyncio.wait_for(client.disconnect(), timeout=5)
        except Exception:  # noqa: BLE001 - 探测收尾失败不影响结论
            logger.debug("关闭探测连接失败", exc_info=True)


async def probe_telegram_connectivity(
    timeout: float = DEFAULT_TIMEOUT,
    rpc_timeout: float = DEFAULT_RPC_TIMEOUT,
) -> tuple[bool, str]:
    """先握手再发真实 RPC，返回 (是否连通, 连接方式或失败原因)。"""
    # 延迟导入：仅导入本模块不应拉起 pyrogram/core 的重依赖
    from tg_signer.core import get_proxy

    route = "直连"
    proxy = None
    try:
        proxy = get_proxy()
        route = _route_text(proxy)
        await _probe_tcp(proxy, timeout)
    except Exception as exc:
        return False, f"{route}连接失败（{type(exc).__name__}: {exc}）"
    try:
        await probe_mtproto_rpc(proxy, rpc_timeout)
    except Exception as exc:
        return False, f"{route}握手成功但 RPC 不通（{type(exc).__name__}: {exc}）"
    return True, f"{route}，RPC 正常"


def check_telegram_connectivity(
    timeout: float = DEFAULT_TIMEOUT,
    rpc_timeout: float = DEFAULT_RPC_TIMEOUT,
) -> tuple[bool, str]:
    """同步版探测，供非 asyncio 子进程（如组合任务）调用。"""
    return asyncio.run(probe_telegram_connectivity(timeout, rpc_timeout))
