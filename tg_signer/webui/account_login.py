import asyncio
import json
import logging
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List

from nicegui import ui

from tg_signer.core import get_api_config, get_proxy, safe_disconnect
from tg_signer.utils import atomic_write_json
from tg_signer.webui import file_snapshot
from tg_signer.webui.common import (
    add_dialog_close_button,
    copy_text_to_clipboard,
    pretty_json,
    state,
)
from tg_signer.webui.data import (
    account_identities,
    apply_account_order,
    get_workdir,
    invalidate_user_infos,
    load_account_limit_records,
    load_account_limits,
    load_disabled_accounts,
    load_two_way_accounts,
    load_user_infos,
    rename_account_state,
    set_account_enabled,
    set_account_order,
    set_account_two_way,
)
from tg_signer.webui.health import reload_page

logger = logging.getLogger(__name__)


def _sync_me_phone(me) -> None:
    """用在线会话返回的真实手机号修正 me.json。

    pyrogram 把 User 转成 JSON 文本时会把 phone_number 掩码成 *********，
    历史 me.json 里存的可能是掩码值，这里只补 phone_number 字段，不动其他内容。
    """
    phone = str(getattr(me, "phone_number", "") or "").strip()
    user_id = getattr(me, "id", None)
    if not phone or not user_id:
        return
    me_file = get_workdir(state.workdir) / "users" / str(user_id) / "me.json"
    data: dict = {}
    if me_file.is_file():
        try:
            loaded = json.loads(me_file.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - 旧格式/半截文件按空字典处理
            loaded = None
        if isinstance(loaded, dict):
            data = loaded
    if str(data.get("phone_number") or "").strip() == phone:
        return
    data["phone_number"] = phone
    data.setdefault("id", user_id)
    try:
        me_file.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(me_file, data)
    except OSError:
        logger.debug("写入 me.json 手机号失败", exc_info=True)
        return
    invalidate_user_infos(state.workdir)


class AccountLoginSession:
    """在页面上执行 tg-signer CLI 登录：连接 → 发送验证码 → 登录（可选两步验证密码）。

    使用文件模式 Client（与 CLI 一致），登录成功后自动落盘 <账户名>.session。
    """

    def __init__(self, name: str, phone: str) -> None:
        self.name = (name or "").strip()
        self.phone = (phone or "").strip()
        self.client = None
        self.phone_code_hash = None
        self.password_needed = False

    def _check_basic(self) -> None:
        if not self.name:
            raise ValueError("请填写账户名")
        if not self.phone:
            raise ValueError("请填写手机号（国际格式，如 +8613800138000）")

    @staticmethod
    def _save_me(me) -> None:  # tgs-io-allow: 登录成功后一次性落盘 session/配置
        data = {
            "id": me.id,
            "first_name": me.first_name,
            "last_name": me.last_name,
            "username": me.username,
            "phone_number": me.phone_number,
            "is_premium": getattr(me, "is_premium", None),
        }
        user_dir = get_workdir(state.workdir) / "users" / str(me.id)
        user_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_json(user_dir / "me.json", data)
        invalidate_user_infos(state.workdir)

    async def start(self) -> str:
        """连接并发送验证码；若会话已授权则直接完成登录。"""
        self._check_basic()
        from pyrogram import Client

        api_id, api_hash = get_api_config()
        self.client = Client(
            self.name,
            api_id=api_id,
            api_hash=api_hash,
            proxy=get_proxy(),
            workdir=".",
        )
        authorized = await asyncio.wait_for(self.client.connect(), 60)
        if authorized:
            me = await asyncio.wait_for(self.client.get_me(), 30)
            self._save_me(me)
            await safe_disconnect(self.client)
            self.client = None
            return f"该账户已登录：{me.first_name or me.id}"
        sent = await asyncio.wait_for(
            self.client.send_phone_number_code(self.phone), 60
        )
        self.phone_code_hash = sent.phone_code_hash
        return "验证码已发送，请查看 Telegram 官方消息"

    async def complete(self, code: str, password: str) -> str:
        """提交验证码（及可选的两步验证密码）完成登录。"""
        if self.client is None or self.phone_code_hash is None:
            raise ValueError("请先发送验证码")
        from pyrogram.errors import SessionPasswordNeeded

        try:
            if not self.password_needed:
                code = (code or "").strip()
                if not code:
                    raise ValueError("请填写验证码")
                await asyncio.wait_for(
                    self.client.sign_in(self.phone, self.phone_code_hash, code), 60
                )
            else:
                password = (password or "").strip()
                if not password:
                    raise ValueError("请填写两步验证密码")
                await asyncio.wait_for(self.client.check_password(password), 60)
        except SessionPasswordNeeded:
            self.password_needed = True
            hint = await self._fetch_password_hint()
            msg = "该账户开启了两步验证，请填写密码后再次点击登录"
            if hint:
                msg += f"（密码提示：{hint}）"
            else:
                msg += "（该账户未设置密码提示）"
            raise ValueError(msg)
        me = await asyncio.wait_for(self.client.get_me(), 30)
        self._save_me(me)
        await safe_disconnect(self.client)
        self.client = None
        # 清掉该账户可能残留的旧客户端缓存，避免后续任务使用过期会话
        from tg_signer.core import _CLIENT_INSTANCES

        _CLIENT_INSTANCES.pop(str(Path(".").joinpath(self.name).resolve()), None)
        return str(me.first_name or me.id)

    async def _fetch_password_hint(self) -> str:
        """获取账户的两步验证「密码提示」（创建云密码时可选设置的内容）。"""
        if self.client is None:
            return ""
        try:
            from pyrogram.raw import functions

            pwd = await asyncio.wait_for(
                self.client.invoke(functions.account.GetPassword()), 30
            )
            return (getattr(pwd, "hint", "") or "").strip()
        except Exception:
            logger.debug("获取两步验证密码提示失败", exc_info=True)
            return ""

    async def cancel(self) -> None:
        if self.client is not None:
            await safe_disconnect(self.client)
            self.client = None
        self.phone_code_hash = None
        self.password_needed = False


_LIMIT_KIND_LABELS = {
    "peer_flood": "PEER_FLOOD",
    "flood_wait": "FLOOD_WAIT",
    "join_flood": "加群限流",
}


def _format_remaining(seconds: float) -> str:
    sec = max(0, int(seconds))
    if sec >= 3600:
        return f"{sec // 3600} 小时 {sec % 3600 // 60} 分"
    if sec >= 60:
        return f"{sec // 60} 分 {sec % 60} 秒"
    return f"{sec} 秒"


def _format_clock(ts: float) -> str:
    """限流时间点展示：当天只显示时分，跨天补上「月-日」。"""
    dt = datetime.fromtimestamp(ts)
    if dt.date() == datetime.now().date():
        return f"{dt:%H:%M}"
    return f"{dt:%m-%d %H:%M}"


def _limit_text(limits: List[dict]) -> tuple[str, str]:
    """把账号限流记录格式化为（展示文字, CSS 类），已到期的条目忽略。"""
    now = time.time()
    parts: List[str] = []
    kinds = set()
    for item in limits:
        try:
            left = float(item.get("until") or 0) - now
            start = float(item.get("start") or 0)
        except (TypeError, ValueError):
            continue
        if left <= 0:
            continue
        kind = str(item.get("kind") or "")
        kinds.add(kind)
        label = _LIMIT_KIND_LABELS.get(kind, kind or "限流")
        if 0 < start <= now + left:
            piece = (
                f"{label} 剩余 {_format_remaining(left)}"
                f"（开始 {_format_clock(start)} · 至 {_format_clock(now + left)}）"
            )
        else:
            piece = (
                f"{label} 剩余 {_format_remaining(left)}"
                f"（至 {_format_clock(now + left)}）"
            )
        note = str(item.get("note") or "").strip()
        if note:
            piece += f" · {note}"
        parts.append(piece)
    if not parts:
        return "限流：正常", "text-xs text-green-600"
    cls = "text-xs text-red-600" if "peer_flood" in kinds else "text-xs text-orange-600"
    return "限流中：" + "；".join(parts), cls


def _channels_full_text(alert: dict | None) -> tuple[str, str]:
    """账号频道名额已满的提示文字；无提醒时返回空文字与默认样式。"""
    if not alert:
        return "", "text-xs text-gray-500"
    time_str = str(alert.get("time") or "")
    detail = str(alert.get("detail") or "").strip()
    if len(detail) > 60:
        detail = detail[:60] + "…"
    text = "频道名额已满"
    if time_str:
        text += f"（{time_str}）"
    text += "，已自动创建退频道任务"
    if detail:
        text += f" · {detail}"
    return text, "text-xs text-red-600"


def user_info_block() -> Callable[[], None]:
    container = ui.column().classes("w-full gap-2")
    # 账户卡片上的限流标签与快照：定时器每秒刷新剩余时长，每 5 秒重读落盘状态
    limit_labels: Dict[str, object] = {}
    limit_snapshot: Dict[str, List[dict]] = {}
    limit_loaded_at = [0.0]
    # 每个标签上次写入的（文字, 样式），内容未变时不再发 UI 更新
    limit_shown: Dict[str, tuple[str, str]] = {}
    # 频道名额已满标签：来自抽奖任务写入的频道已满提醒，按账号展示
    full_labels: Dict[str, object] = {}
    full_snapshot: Dict[str, dict] = {}
    full_loaded_at = [0.0]
    full_shown: Dict[str, tuple[str, str, bool]] = {}

    # 频道统计 / 频道已满提醒：页面构建时读一次作为首份快照，后续靠订阅刷新
    from tg_signer.webui.channel_stats import STATS_FILE, load_stats
    from tg_signer.webui.giveaway import (
        CHANNELS_FULL_ALERTS_FILE,
        load_channels_full_alerts,
    )

    _base = get_workdir(state.workdir)
    file_snapshot.register(
        "channel_stats",
        _base / STATS_FILE,
        lambda: load_stats(state.workdir),
        initial=load_stats(state.workdir),
    )
    file_snapshot.register(
        "channels_full_alerts",
        _base / CHANNELS_FULL_ALERTS_FILE,
        lambda: load_channels_full_alerts(state.workdir),
        initial=load_channels_full_alerts(state.workdir),
    )

    def _reload_channels_full() -> None:
        """读取频道已满提醒；统计显示名额已恢复宽裕时自动不再展示。

        数据来自内存快照：文件变化由后台线程检测并通过订阅触发本函数，
        事件循环上不再 stat / 读盘。
        """
        alerts = file_snapshot.get("channels_full_alerts") or []
        stats = (file_snapshot.get("channel_stats") or {}).get("accounts") or {}
        stats_mtime = file_snapshot.mtime("channel_stats")
        alerts_mtime = file_snapshot.mtime("channels_full_alerts")
        snapshot: Dict[str, dict] = {}
        for item in alerts:
            name = str(item.get("account") or "")
            if not name:
                continue
            rec = stats.get(name) or {}
            joined, limit = rec.get("joined"), rec.get("limit")
            # 统计比提醒更新，且名额已有空余：退频道任务已释放名额，不再提示
            if (
                stats_mtime > alerts_mtime
                and isinstance(joined, int)
                and isinstance(limit, int)
                and joined < limit
            ):
                continue
            snapshot[name] = item
        full_snapshot.clear()
        full_snapshot.update(snapshot)
        full_loaded_at[0] = time.time()

    limits_loading = {"v": False}

    async def _tick_limits() -> None:
        if not limit_labels:
            return
        now = time.time()
        if now - limit_loaded_at[0] >= 5 and not limits_loading["v"]:
            # sqlite 读取放到线程，避免 1 秒定时器在事件循环上阻塞
            limits_loading["v"] = True
            try:
                limits = await asyncio.to_thread(load_account_limits, state.workdir)
            finally:
                limits_loading["v"] = False
            limit_snapshot.clear()
            limit_snapshot.update(limits)
            limit_loaded_at[0] = now
        if now - full_loaded_at[0] >= 5:
            _reload_channels_full()
        for name, lbl in list(limit_labels.items()):
            text, cls = _limit_text(limit_snapshot.get(name) or [])
            if limit_shown.get(name) == (text, cls):
                continue
            limit_shown[name] = (text, cls)
            try:
                # text/classes 赋值已各自触发更新，无需再无条件 update()：
                # 原先每秒给每个账号标签发一次消息，标签不变时全是空转
                lbl.text = text
                lbl.classes(replace=cls)
            except Exception:  # noqa: BLE001 - 元素已被 refresh 清理
                limit_labels.pop(name, None)
                limit_shown.pop(name, None)
        for name, lbl in list(full_labels.items()):
            text, cls = _channels_full_text(full_snapshot.get(name))
            visible = bool(text)
            if full_shown.get(name) == (text, cls, visible):
                continue
            full_shown[name] = (text, cls, visible)
            try:
                lbl.text = text
                lbl.classes(replace=cls)
                lbl.set_visibility(visible)
            except Exception:  # noqa: BLE001 - 元素已被 refresh 清理
                full_labels.pop(name, None)
                full_shown.pop(name, None)

    ui.timer(1.0, _tick_limits)
    for _snapshot_name in ("channel_stats", "channels_full_alerts"):
        ui.context.client.on_delete(
            file_snapshot.subscribe(_snapshot_name, _reload_channels_full)
        )

    # 增加账户弹窗（CLI 登录流程，只创建一次，refresh 清空 container 不影响它）
    login_session: dict = {"session": None}

    def _reset_login_dialog() -> None:
        async def _cancel() -> None:
            session = login_session.get("session")
            if session is not None:
                await session.cancel()
            login_session["session"] = None

        asyncio.ensure_future(_cancel())
        add_name.value = ""
        add_phone.value = ""
        add_code.value = ""
        add_password.value = ""
        add_status.text = ""
        add_status.classes(replace="text-sm text-gray-500")
        step2.visible = False
        add_password.visible = False
        send_btn.enable()
        login_btn.enable()

    with (
        ui.dialog().props("transition-show=fade transition-hide=fade") as add_dlg,
        ui.card().classes("w-[520px] max-w-full"),
    ):
        add_dialog_close_button(add_dlg)
        ui.label("增加账户（TG 登录）").classes("text-lg font-semibold")
        add_name = ui.input("账户名", placeholder="例如 my_account").classes("w-full")
        add_phone = ui.input(
            "手机号", placeholder="国际格式，如 +8613800138000"
        ).classes("w-full")
        add_status = ui.label("").classes("text-sm text-gray-500")
        # 密码提示常驻显示（放在 step2 外，打开弹窗即可见）
        ui.label("两步验证时才会出现密码框。").classes("text-xs text-gray-400")

        with ui.column().classes("w-full") as step2:
            step2.visible = False
            add_code = ui.input("验证码", placeholder="Telegram 发送的验证码").classes(
                "w-full"
            )
            add_password = ui.input(
                "两步验证密码",
                placeholder="仅开启了两步验证的账户需要填写",
                password=True,
                password_toggle_button=True,
            ).classes("w-full")
            add_password.visible = False

        async def do_send_code() -> None:
            add_status.classes(replace="text-sm text-orange-600")
            add_status.text = "正在连接 Telegram 并发送验证码..."
            add_status.update()
            send_btn.disable()
            try:
                session = login_session.get("session")
                if session is None:
                    session = AccountLoginSession(add_name.value, add_phone.value)
                    login_session["session"] = session
                msg = await session.start()
                add_status.classes(replace="text-sm text-positive")
                add_status.text = msg
                step2.visible = True
                # 密码框保持隐藏，仅当登录提示需要两步验证密码时才出现
            except Exception as exc:  # noqa: BLE001
                add_status.classes(replace="text-sm text-negative")
                add_status.text = f"发送失败：{exc}"
                send_btn.enable()
            add_status.update()

        async def do_login() -> None:
            session = login_session.get("session")
            if session is None:
                add_status.classes(replace="text-sm text-negative")
                add_status.text = "请先发送验证码"
                add_status.update()
                return
            login_btn.disable()
            add_status.classes(replace="text-sm text-orange-600")
            add_status.text = "正在登录..."
            add_status.update()
            try:
                who = await session.complete(add_code.value, add_password.value)
            except ValueError as exc:
                add_status.classes(replace="text-sm text-negative")
                add_status.text = str(exc)
                if "两步验证" in str(exc):
                    add_password.visible = True
                    add_password.update()
                login_btn.enable()
                add_status.update()
                return
            except Exception as exc:  # noqa: BLE001
                add_status.classes(replace="text-sm text-negative")
                add_status.text = f"登录失败：{exc}"
                login_btn.enable()
                add_status.update()
                return
            ui.notify(f"账户登录成功：{who}", type="positive")
            add_dlg.close()
            _reset_login_dialog()
            refresh()

        # 操作按钮固定在弹窗最底部（发送验证码/登录）
        with ui.row().classes("w-full gap-2"):
            send_btn = ui.button("发送验证码", on_click=do_send_code).props("outline")
            login_btn = ui.button("登录", color="primary", on_click=do_login)

    def toggle_account(name: str, enabled: bool) -> None:
        set_account_enabled(name, enabled, state.workdir)
        ui.notify(f"账户 {name} 已{'启用' if enabled else '停用'}", type="positive")

    def toggle_two_way(name: str, two_way: bool) -> None:
        set_account_two_way(name, two_way, state.workdir)
        ui.notify(
            f"账户 {name} 已{'标记为双向（发言数要求类抽奖自动跳过）' if two_way else '取消双向标记'}",
            type="positive",
        )

    # @spambot 批量状态查询：进行中标记（防并发重复触发）
    _spamb_checking = [False]

    def _spamb_set(lbl, text: str, cls: str = "text-xs text-gray-500") -> None:
        try:
            lbl.classes(replace=cls)
            lbl.text = text
            lbl.update()
        except Exception:  # noqa: BLE001 - 元素可能已被 refresh 清理
            logger.debug("更新状态查询标签失败", exc_info=True)

    async def _query_spamb(name: str) -> str:
        """连接 @spambot 查询单个账户状态，返回 bot 回复文本（短暂连接即断）。"""
        from tg_signer.core import get_client

        client = get_client(name, reuse=False)
        try:
            await client.start()
            # 顺手把 me.json 里被掩码的手机号换成真实号码（同样是一次连接，不额外开销）
            try:
                _sync_me_phone(await client.get_me())
            except Exception:  # noqa: BLE001 - 修手机号失败不影响状态查询
                logger.debug("刷新账户手机号失败: %s", name, exc_info=True)
            await client.send_message("spambot", "/start")
            await asyncio.sleep(6)
            async for m in client.get_chat_history("spambot", limit=3):
                if m.from_user and m.from_user.is_bot:
                    return m.text or ""
            return ""
        finally:
            await safe_disconnect(client)

    def check_all_status() -> (
        None
    ):  # tgs-io-allow: 一次性用户操作路径，单次毫秒级，非周期轮询
        """查询所有账户在 @spambot 的限制状态：弹窗内并发 3 逐个展示。"""
        if _spamb_checking[0]:
            ui.notify("状态查询进行中，请稍候", type="warning")
            return
        names = apply_account_order(
            sorted(p.stem for p in Path(".").glob("*.session")),
            state.workdir,
        )
        if not names:
            ui.notify("未发现账户（当前目录无 *.session）", type="warning")
            return
        _spamb_checking[0] = True
        with (
            ui.dialog().props("transition-show=fade transition-hide=fade") as dlg,
            ui.card().classes("w-[560px] max-w-full"),
        ):
            add_dialog_close_button(dlg)
            ui.label("@spambot 账户限制状态").classes("text-lg font-semibold")
            ui.label("逐个连接 Telegram 查询，结果实时刷新").classes(
                "text-xs text-gray-500"
            )
            with ui.column().classes("w-full gap-1"):
                labels: Dict[str, object] = {}
                for n in names:
                    with ui.row().classes("w-full items-center gap-2"):
                        ui.label(n).classes("text-sm font-medium w-28 truncate")
                        labels[n] = ui.label("等待查询…").classes("text-xs")
        dlg.open()

        async def _run() -> None:
            semaphore = asyncio.Semaphore(3)

            async def _one(n: str) -> None:
                async with semaphore:
                    lbl = labels[n]
                    _spamb_set(lbl, "查询中…", "text-xs text-gray-500")
                    try:
                        text = await _query_spamb(n)
                    except Exception as exc:
                        msg = str(exc)[:120]
                        if "locked" in msg.lower():
                            msg = "session 被占用（任务运行中），请停止相关任务后重试"
                        _spamb_set(lbl, f"查询失败: {msg}", "text-xs text-negative")
                        return
                    low = text.lower()
                    if not text:
                        _spamb_set(
                            lbl,
                            "未收到回复，请在 TG 内手动查看",
                            "text-xs text-orange-600",
                        )
                    elif "not limited" in low or "good news" in low:
                        _spamb_set(lbl, "正常：未被限制", "text-xs text-green-600")
                    elif "limited" in low:
                        _spamb_set(
                            lbl,
                            "受限：可在 TG 内打开 @spambot 申诉；"
                            "建议标记「双向」跳过发言类抽奖任务",
                            "text-xs text-negative",
                        )
                    else:
                        _spamb_set(
                            lbl, f"回复：{text.strip()[:120]}", "text-xs text-gray-600"
                        )

            try:
                await asyncio.gather(*(_one(n) for n in names))
            finally:
                _spamb_checking[0] = False

        asyncio.ensure_future(_run())

    def open_limit_records() -> None:  # tgs-io-allow: 一次性用户操作路径，单次毫秒级
        records = load_account_limit_records(state.workdir)
        with (
            ui.dialog().props("transition-show=fade transition-hide=fade") as dlg,
            ui.card().classes("w-[520px] max-w-full"),
        ):
            add_dialog_close_button(dlg)
            ui.label("限流记录").classes("text-lg font-semibold")
            ui.label(
                f"近 7 天 {len(records)} 条：解析目标、加入频道、抽奖机器人等账号级限流；"
                "已解除的记录保留 7 天后自动清理"
            ).classes("text-xs text-gray-500")
            if not records:
                ui.label("近 7 天没有限流记录").classes(
                    "w-full text-center text-sm text-gray-400 tgs-empty py-6"
                )
            else:
                with ui.column().classes(
                    "w-full gap-2 max-h-[60vh] overflow-y-auto pr-1"
                ):
                    for rec in records:
                        active = bool(rec.get("active"))
                        kind = str(rec.get("kind") or "")
                        label = _LIMIT_KIND_LABELS.get(kind, kind or "限流")
                        start = float(rec.get("start") or 0)
                        until = float(rec.get("until") or 0)
                        with ui.column().classes(
                            "w-full gap-1 border rounded-lg px-3 py-2"
                        ):
                            with ui.row().classes("w-full items-center gap-2"):
                                ui.label(str(rec.get("account") or "")).classes(
                                    "text-sm font-semibold"
                                )
                                ui.label(label).classes("text-xs text-gray-500")
                                ui.space()
                                ui.label("生效中" if active else "已解除").classes(
                                    "text-xs px-2 py-0.5 rounded-full "
                                    + (
                                        "bg-orange-100 text-orange-700"
                                        if active
                                        else "bg-gray-100 text-gray-500"
                                    )
                                )
                            if active:
                                time_text = (
                                    f"开始 {_format_clock(start)} · "
                                    f"至 {_format_clock(until)}"
                                    f"（剩余 {_format_remaining(until - time.time())}）"
                                )
                            else:
                                time_text = (
                                    f"开始 {_format_clock(start)} · "
                                    f"已解除 {_format_clock(until)}"
                                )
                            ui.label(time_text).classes("text-xs text-gray-500")
                            note = str(rec.get("note") or "").strip()
                            if note:
                                ui.label(note).classes("text-xs text-gray-500")
            with ui.row().classes("w-full justify-end"):
                ui.button("关闭", on_click=dlg.close).props("flat")
        dlg.open()

    def refresh() -> None:  # tgs-io-allow: 一次性用户操作路径，单次毫秒级，非周期轮询
        limit_labels.clear()
        limit_shown.clear()
        container.clear()
        disabled = load_disabled_accounts(state.workdir)
        two_ways = load_two_way_accounts(state.workdir)
        limit_snapshot.clear()
        limit_snapshot.update(load_account_limits(state.workdir))
        limit_loaded_at[0] = time.time()
        full_labels.clear()
        full_shown.clear()
        _reload_channels_full()
        names = sorted(p.stem for p in Path(".").glob("*.session"))
        env_account = os.environ.get("TG_ACCOUNT")
        if env_account and env_account not in names:
            names.append(env_account)
        names = apply_account_order(names, state.workdir)
        identities = account_identities(names, workdir=state.workdir) if names else {}

        def copy_accounts_info() -> (
            None
        ):  # tgs-io-allow: 一次性用户操作路径，非周期轮询
            """复制全部账号：每行一个，手机号 + 系统账户名 + 飞机用户名 + 名称。"""
            lines = []
            for n in names:
                info = identities.get(n) or {}
                phone = str(info.get("phone") or "").strip()
                if phone and set(phone) == {"*"}:
                    # 旧 me.json 里 pyrogram 写入的掩码值，视为未记录手机号
                    phone = ""
                username = str(info.get("username") or "").strip()
                display = str(info.get("name") or "").strip()
                lines.append(
                    " ".join(
                        [
                            phone if phone else "未知手机号",
                            n,
                            f"@{username}" if username else "无用户名",
                            display if display else "无名称",
                        ]
                    )
                )
            copy_text_to_clipboard("\n".join(lines))
            ui.notify(f"已复制 {len(lines)} 个账号信息", type="positive")

        with container:
            # —— 账户管理 ——
            with ui.card().classes("w-full shadow-sm tgs-account-card"):
                with ui.row().classes(
                    "w-full items-center justify-between flex-wrap gap-1"
                ):
                    with ui.row().classes("items-center gap-1"):
                        ui.label("账户管理").classes("text-lg font-semibold")
                        ui.icon("swap_vert").classes("text-gray-400").tooltip(
                            "用上下箭头调整顺序，保存后各页面账号下拉也按此顺序显示"
                        )
                    with ui.row().classes(
                        "items-center gap-2 flex-wrap tgs-account-actions"
                    ):
                        ui.button(
                            "复制账号",
                            icon="content_copy",
                            on_click=copy_accounts_info,
                        ).props("outline").tooltip(
                            "复制全部账号，一行一个：手机号 账户名 @用户名 名称"
                        )
                        ui.button(
                            "限流记录",
                            icon="history",
                            on_click=open_limit_records,
                        ).props("outline").tooltip(
                            "查看近 7 天各账号的限流记录（含开始与解除时间）"
                        )
                        ui.button(  # tgs-io-allow: 一次性用户操作路径，单次毫秒级，非周期轮询
                            "查询状态",
                            icon="fact_check",
                            on_click=check_all_status,
                        ).props("outline").tooltip("查询所有账户在 @spambot 的限制状态")
                        ui.button(
                            "增加账户",
                            icon="person_add",
                            on_click=lambda: (
                                _reset_login_dialog(),
                                add_dlg.open(),
                            ),  # tgs-io-allow: NiceGUI 对话框 open()，非文件 IO
                        ).props("outline")
                if not names:
                    ui.label(
                        f"会话目录中未找到 *.session（当前目录：{Path('.').resolve()}）"
                    ).classes("text-sm text-gray-500")
                else:
                    # 同一 Telegram 账号可能有多份 session，聚合用于重复标注
                    ids_by_uid: dict = {}
                    for n, info in identities.items():
                        ids_by_uid.setdefault(info["user_id"], []).append(n)

                    def delete_account(name: str) -> None:
                        with (
                            ui.dialog().props(
                                "transition-show=fade transition-hide=fade"
                            ) as dlg,
                            ui.card(),
                        ):
                            add_dialog_close_button(dlg)
                            ui.label(f"确认删除账户 {name}？").classes(
                                "text-lg font-semibold"
                            )
                            ui.label(
                                "删除 session 文件，不可恢复；先停止任务。"
                            ).classes("text-sm text-red-600")
                            with ui.row().classes("w-full justify-end"):
                                ui.button("取消", on_click=dlg.close).props("flat")

                                def do_delete(
                                    n: str = name,
                                ) -> None:  # tgs-io-allow: 一次性用户操作路径，单次毫秒级，非周期轮询
                                    errs = []
                                    for suffix in (".session", ".session_string"):
                                        try:
                                            Path(n + suffix).unlink(missing_ok=True)
                                        except Exception as exc:
                                            errs.append(str(exc))
                                    dlg.close()
                                    if errs:
                                        ui.notify(
                                            f"删除失败（文件可能被运行中的连接占用）: {errs[0]}",
                                            type="negative",
                                        )
                                        return
                                    from tg_signer.core import _CLIENT_INSTANCES

                                    _CLIENT_INSTANCES.pop(
                                        str(Path(".").joinpath(n).resolve()), None
                                    )
                                    ui.notify(f"账户 {n} 已删除", type="positive")
                                    refresh()

                                ui.button("确认删除", on_click=do_delete).props(
                                    "color=negative"
                                )
                        dlg.open()

                    def rename_account(name: str) -> None:
                        with (
                            ui.dialog().props(
                                "transition-show=fade transition-hide=fade"
                            ) as dlg,
                            ui.card().classes("w-[420px] max-w-full"),
                        ):
                            add_dialog_close_button(dlg)
                            ui.label(f"重命名账户 {name}").classes(
                                "text-lg font-semibold"
                            )
                            ui.label(
                                "重命名 session 并同步停用记录；先停止任务。"
                            ).classes("text-sm text-gray-500")
                            new_name = ui.input("新账户名", value=name).classes(
                                "w-full"
                            )
                            err = ui.label("").classes("text-sm text-negative")

                            def do_rename() -> (
                                None
                            ):  # tgs-io-allow: 一次性用户操作路径，单次毫秒级，非周期轮询
                                target = new_name.value.strip()
                                if not target or target == name:
                                    err.text = "请输入与当前不同的新账户名"
                                    err.update()
                                    return
                                if target in (".", "..") or any(
                                    ch in target for ch in '/\\:*?"<>|'
                                ):
                                    err.text = "账户名包含非法字符"
                                    err.update()
                                    return
                                if (
                                    Path(target + ".session").exists()
                                    or Path(target + ".session_string").exists()
                                ):
                                    err.text = f"账户 {target} 已存在"
                                    err.update()
                                    return
                                errs = []
                                for suffix in (".session", ".session_string"):
                                    src = Path(name + suffix)
                                    if src.exists():
                                        try:
                                            src.rename(Path(target + suffix))
                                        except Exception as exc:
                                            errs.append(str(exc))
                                if errs:
                                    err.text = f"重命名失败（文件可能被运行中的连接占用）: {errs[0]}"
                                    err.update()
                                    return
                                rename_account_state(name, target, state.workdir)
                                from tg_signer.core import _CLIENT_INSTANCES

                                _CLIENT_INSTANCES.pop(
                                    str(Path(".").joinpath(name).resolve()), None
                                )
                                dlg.close()
                                ui.notify(
                                    f"账户 {name} 已重命名为 {target}", type="positive"
                                )
                                refresh()

                            with ui.row().classes("w-full justify-end"):
                                ui.button("取消", on_click=dlg.close).props("flat")
                                ui.button("确认重命名", on_click=do_rename).props(
                                    "color=primary"
                                )
                        dlg.open()

                    def move_account(name: str, delta: int) -> None:
                        """上下箭头调整账户顺序：与相邻账户交换位置后持久化。"""
                        idx = names.index(name)
                        new_idx = idx + delta
                        if new_idx < 0 or new_idx >= len(names):
                            return
                        lst = list(names)
                        lst[idx], lst[new_idx] = lst[new_idx], lst[idx]
                        set_account_order(lst, state.workdir)
                        refresh()

                    with ui.grid(columns=3).classes("w-full gap-2 accounts-grid"):
                        for pos, name in enumerate(names):
                            with ui.column().classes("border rounded p-2 gap-1"):
                                with ui.row().classes(
                                    "w-full items-center justify-between no-wrap "
                                    "account-card-head"
                                ):
                                    ui.switch(
                                        name,
                                        value=name not in disabled,
                                        on_change=lambda e, n=name: toggle_account(
                                            n, e.value
                                        ),
                                    )
                                    up_btn = ui.button(
                                        icon="keyboard_arrow_up",
                                        on_click=lambda n=name: move_account(n, -1),
                                    ).props("flat round dense")
                                    up_btn.tooltip("上移")
                                    if pos <= 0:
                                        up_btn.props("disable")
                                    down_btn = ui.button(
                                        icon="keyboard_arrow_down",
                                        on_click=lambda n=name: move_account(n, 1),
                                    ).props("flat round dense")
                                    down_btn.tooltip("下移")
                                    if pos >= len(names) - 1:
                                        down_btn.props("disable")
                                    ui.button(
                                        icon="edit",
                                        on_click=lambda n=name: rename_account(n),
                                    ).props("flat round dense").tooltip("重命名账户")
                                    ui.button(
                                        icon="delete",
                                        on_click=lambda n=name: delete_account(n),
                                    ).props("flat round dense color=negative").tooltip(
                                        "删除账户"
                                    )
                                with ui.row().classes(
                                    "w-full items-center justify-between"
                                ):
                                    ui.switch(
                                        "双向",
                                        value=name in two_ways,
                                        on_change=lambda e, n=name: toggle_two_way(
                                            n, e.value
                                        ),
                                    ).props("dense").tooltip(
                                        "双向账号无法接收陌生人私聊，此类抽奖会跳过"
                                    )
                                info = identities.get(name)
                                if info:
                                    parts = []
                                    if info["name"]:
                                        parts.append(str(info["name"]))
                                    if info["username"]:
                                        parts.append(f"@{info['username']}")
                                    parts.append(f"ID {info['user_id']}")
                                    text = " ".join(parts)
                                    dups = [
                                        n
                                        for n in ids_by_uid.get(info["user_id"], [])
                                        if n != name
                                    ]
                                    if dups:
                                        text += f"（与 {'、'.join(dups)} 为同一账号）"
                                    ui.label(text).classes("text-xs text-gray-500")
                                else:
                                    ui.label(
                                        "未获取到 Telegram 身份（未登录或缺少用户信息）"
                                    ).classes("text-xs text-gray-400")
                                limit_text, limit_cls = _limit_text(
                                    limit_snapshot.get(name) or []
                                )
                                limit_labels[name] = ui.label(limit_text).classes(
                                    limit_cls
                                )
                                full_text, full_cls = _channels_full_text(
                                    full_snapshot.get(name)
                                )
                                full_labels[name] = ui.label(full_text).classes(
                                    full_cls
                                )
                                full_labels[name].set_visibility(bool(full_text))
                ui.label("停用后不出现在各任务的账号下拉中。").classes(
                    "text-xs text-gray-500"
                )

            # —— 用户信息 ——
            entries = load_user_infos(state.workdir)
            if entries is None:
                # 读盘失败与「没有账号」分开提示：磁盘异常时不再显示"未找到用户信息"
                with ui.column().classes(
                    "w-full items-center justify-center gap-3 tgs-empty"
                ):
                    ui.label("用户信息读取失败，请检查文件权限后重试").classes(
                        "text-sm text-gray-500"
                    )
                    ui.button("重新加载", icon="refresh", on_click=reload_page)
                return
            if not entries:
                ui.label("未找到用户信息").classes("text-gray-500")
                return
            # 展开项按需构建：初始只渲染标题，首次展开时才创建 JSON/表格子树，
            # 避免账号多时一次性构建数千个 DOM 节点；折叠后再次展开不会重复构建
            built_expansions: set[int] = set()

            def _build_entry_content(exp, entry) -> None:
                with exp:
                    ui.label(f"文件: {entry.path}")
                    ui.code(pretty_json(entry.data), language="json").classes("w-full")

                    if entry.latest_chats:
                        ui.separator().classes("my-2")
                        ui.label(f"最近聊天 ({len(entry.latest_chats)})").classes(
                            "font-semibold"
                        )

                        chat_rows = []
                        for chat in entry.latest_chats:
                            chat_rows.append(
                                {
                                    "id": chat.get("id"),
                                    "title": chat.get("title")
                                    or chat.get("first_name")
                                    or "N/A",
                                    "type": chat.get("type"),
                                    "username": chat.get("username") or "",
                                }
                            )

                        ui.table(
                            columns=[
                                {
                                    "name": "id",
                                    "label": "ID",
                                    "field": "id",
                                    "align": "left",
                                },
                                {
                                    "name": "title",
                                    "label": "名称",
                                    "field": "title",
                                    "align": "left",
                                },
                                {
                                    "name": "type",
                                    "label": "类型",
                                    "field": "type",
                                    "align": "left",
                                },
                                {
                                    "name": "username",
                                    "label": "用户名",
                                    "field": "username",
                                    "align": "left",
                                },
                            ],
                            rows=chat_rows,
                            pagination=10,
                        ).classes("w-full").props("flat dense")
                    else:
                        ui.label("未找到最近聊天记录").classes(
                            "text-gray-500 text-sm mt-2"
                        )

            def _lazy_build(e, exp, entry) -> None:
                if not e.value or exp.id in built_expansions:
                    return
                built_expansions.add(exp.id)
                _build_entry_content(exp, entry)

            for entry in entries:
                name = entry.data.get("first_name") or ""
                header = f"{entry.user_id} {name}".strip()
                expansion = ui.expansion(header, icon="person")
                expansion.on_value_change(
                    lambda e, exp=expansion, item=entry: _lazy_build(e, exp, item)
                )

    return refresh
