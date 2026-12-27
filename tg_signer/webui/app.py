import asyncio
import json
import logging
import os
import sqlite3
import time
from datetime import datetime
from html import escape
from pathlib import Path
from typing import Callable, Optional

from nicegui import app, run, ui

from tg_signer import __version__
from tg_signer.logger import configure_logger
from tg_signer.netcheck import (
    TELEGRAM_DC_HOST,
    TELEGRAM_DC_PORT,
    probe_telegram_connectivity,
)
from tg_signer.utils import atomic_write_text
from tg_signer.webui import io_guard, state_cache, task_service
from tg_signer.webui.activity import install_activity_tracking, set_active_tab
from tg_signer.webui.auto_leave import auto_leave_block
from tg_signer.webui.changelog import changelog_block
from tg_signer.webui.channel_stats import CHANNEL_STATS_PAGE_PATH
from tg_signer.webui.combo import (
    attach_combo_store,
    combo_block,
    flush_combo_progress,
    hydrate_combo_progress,
)
from tg_signer.webui.common import (
    COPY_LOG_MAX_LINES,
    add_dialog_close_button,
    build_debug_report,
    copy_text_to_clipboard,
    notify_error,
    pretty_json,
    state,
)
from tg_signer.webui.components import (
    LOG_AREA_CLASS,
    LOG_AREA_STYLE,
    classify_log_line,
    copy_log_lines,
)
from tg_signer.webui.data import (
    DEFAULT_LOG_FILE,
    DEFAULT_WORKDIR,
    LOG_DIR,
    export_backup,
    import_backup,
    list_log_files,
    load_logs,
    preload_user_infos,
)
from tg_signer.webui.giveaway import (
    giveaway_block,
    list_known_channels,
    load_giveaway_account_qps,
    load_giveaway_expired_stop_streak,
    load_giveaway_global_qps,
    load_giveaway_max_concurrent,
    load_giveaway_resolve_per_minute,
    load_giveaway_scan_cap,
    load_giveaway_timeout_min,
    load_max_queue_entries,
    load_post_skip_keywords,
    load_reject_account_overlap,
    load_two_way_skip_keywords,
    load_win_extra_bots,
    load_win_filter_texts,
    load_win_forward_targets,
    load_win_sweep_limit,
    save_giveaway_account_qps,
    save_giveaway_expired_stop_streak,
    save_giveaway_global_qps,
    save_giveaway_max_concurrent,
    save_giveaway_resolve_per_minute,
    save_giveaway_scan_cap,
    save_giveaway_timeout_min,
    save_max_queue_entries,
    save_post_skip_keywords,
    save_reject_account_overlap,
    save_two_way_skip_keywords,
    save_win_extra_bots,
    save_win_filter_texts,
    save_win_forward_targets,
    save_win_sweep_limit,
)
from tg_signer.webui.health import (
    install_exception_notifier,
    page_error_page,
    show_panel_error,
)
from tg_signer.webui.messages import message_center_button
from tg_signer.webui.random_chat import (
    load_random_chat_group_exclusive,
    random_chat_block,
    save_random_chat_group_exclusive,
)
from tg_signer.webui.sign import (
    SIGNER_TEMPLATE,
    SignerBlock,
    TaskRunnerBlock,
    flush_task_history,
    user_info_block,
)
from tg_signer.webui.stop_all import running_tabs, stop_all_tasks
from tg_signer.webui.store import runtime as store_runtime
from tg_signer.webui.task_history import (
    DAILY_SIGN_ACCOUNT_TARGET,
    DAILY_SIGN_SUCCESS_TARGET,
    attach_store,
    hydrate_from_store,
    load_task_history,
    today_sign_progress,
)
from tg_signer.webui.task_panel import stop_run_core
from tg_signer.webui.theme import MEMO_SHEET_CSS, MOBILE_DESIGN_CSS

logger = logging.getLogger(__name__)

AUTH_CODE_ENV = "TG_SIGNER_GUI_AUTHCODE"
AUTH_STORAGE_KEY = "tg_signer_gui_auth_code"


def log_block(card: Optional[ui.card] = None) -> Callable[[], None]:
    """日志查看卡片；传入外部弹窗卡片（card）时提供全屏显示切换。"""
    with ui.card().classes("w-full shadow-sm tgs-log-card"):
        ui.label("日志查看").classes("text-md font-semibold")
        ui.label("查看最新日志，可自定义文件与行数。").classes(
            "text-sm text-gray-500 mb-1"
        )

        with ui.row().classes("tgs-log-controls items-end w-full gap-3 flex-wrap"):
            limit_input = ui.number(
                label="日志行数",
                value=state.log_limit,
                min=10,
                max=2000,
                format="%d",
            ).classes("w-32")
            level_toggle = ui.toggle(
                {"all": "全部", "warn": "警告+", "error": "仅错误"},
                value="all",
                on_change=lambda _: refresh(),
            ).props("dense")
            keyword_input = (
                ui.input(label="关键字过滤", placeholder="回车应用")
                .props("clearable dense outlined")
                .classes("min-w-[180px]")
            )
            keyword_input.on("keydown.enter", lambda _: refresh())
            keyword_input.on_value_change(lambda e: refresh() if not e.value else None)
            log_select = ui.select(
                label=f"选择日志文件（{LOG_DIR}/）",
                options=[],
                on_change=lambda e: select_log_file(e.value),
            ).classes("min-w-[220px]")
            log_path_input = ui.input(
                label="自定义日志路径（可选）", value=str(state.log_path)
            ).classes("w-full")
        log_area = ui.scroll_area().classes(LOG_AREA_CLASS)
        log_area.style(LOG_AREA_STYLE)
        with log_area:
            log_list = (
                ui.column()
                .classes("w-full gap-0 p-3 font-mono text-sm")
                .style("white-space: pre;")
            )

        def classify_line(line: str) -> str:
            return classify_log_line(line)

        current_lines: list[str] = []

        def refresh_log_options() -> None:
            options = [str(p) for p in list_log_files(LOG_DIR)]
            current_path = str(log_path_input.value or state.log_path)
            if current_path and current_path not in options:
                options.insert(0, current_path)
            log_select.options = options
            log_select.value = current_path
            log_select.update()

        def select_log_file(path_value: str | None) -> None:
            if not path_value:
                return
            log_path_input.value = path_value
            log_path_input.update()
            refresh()

        def refresh() -> None:
            nonlocal current_lines
            refresh_log_options()
            try:
                state.log_limit = int(limit_input.value or state.log_limit)
            except ValueError:
                state.log_limit = COPY_LOG_MAX_LINES
            state.set_log_path(log_path_input.value or str(DEFAULT_LOG_FILE))

            level = level_toggle.value or "all"
            keyword = (keyword_input.value or "").lower().strip()
            filtering = level != "all" or bool(keyword)
            # 过滤命中会减少可见行数，多读几倍原始行再取最新 limit 行
            fetch_limit = state.log_limit * 4 if filtering else state.log_limit
            path, lines = load_logs(fetch_limit, log_path_input.value)
            if filtering and lines:

                def _match(line: str) -> bool:
                    upper = line.upper()
                    if level == "error" and "ERROR" not in upper:
                        return False
                    if level == "warn" and "ERROR" not in upper and "WARN" not in upper:
                        return False
                    if keyword and keyword not in line.lower():
                        return False
                    return True

                lines = [line for line in lines if _match(line)][-state.log_limit :]

            log_list.clear()
            if not lines:
                current_lines = []
                empty_text = (
                    "没有匹配过滤条件的日志行"
                    if filtering
                    else f"未找到日志文件: {path}"
                )
                with log_list:
                    ui.label(empty_text).classes("w-full text-sm tgs-log-empty").style(
                        "padding: 1rem"
                    )
                log_list.update()
                refresh_status(empty_text)
                return

            # 整段日志用一个 <pre> 渲染：几千行时元素数从「每行一个」降为 1，
            # 显著减少 websocket 序列化与浏览器 DOM 压力
            body = "\n".join(
                f'<span class="{classify_line(line)}">{escape(line)}</span>'
                for line in lines
            )
            with log_list:
                ui.html(f'<pre class="tgs-log-pre">{body}</pre>').classes("w-full")
            current_lines = lines
            log_list.update()
            suffix = "（已过滤）" if filtering else ""
            refresh_status(f"文件: {path} | 显示最新 {len(lines)} 行{suffix}")

        def copy_logs() -> None:
            """把当前显示的日志行复制到剪贴板（最多 500 行，含降级方案）。"""
            copy_log_lines(current_lines)

        def copy_debug_info() -> None:
            """复制调试信息：环境头 + 当前日志文件与显示行 + 任务历史。

            手机端报错后一键复制，粘贴到电脑即可拿到定位/复现所需的上下文。
            """
            sections: list[tuple[str, str]] = [
                ("当前日志文件", str(log_path_input.value or state.log_path))
            ]
            if current_lines:
                sections.append(
                    (
                        "当前显示日志行",
                        "\n".join(current_lines[-COPY_LOG_MAX_LINES:]),
                    )
                )
            hist = load_task_history()
            if hist:
                sections.append(("任务历史（最近10条）", pretty_json(hist[-10:])))
            copy_text_to_clipboard(build_debug_report(state.workdir, sections))
            ui.notify(
                "已复制调试信息（含环境信息），粘贴给电脑即可排查", type="positive"
            )

        fullscreen_on = False

        def toggle_fullscreen() -> None:
            """切换日志弹窗全屏态：卡片撑满视口，日志区占满剩余高度。"""
            nonlocal fullscreen_on
            if card is None:
                return
            fullscreen_on = not fullscreen_on
            if fullscreen_on:
                card.classes(add="tgs-log-fullscreen")
                fullscreen_btn.text = "退出全屏"
            else:
                card.classes(remove="tgs-log-fullscreen")
                fullscreen_btn.text = "全屏显示"
            fullscreen_btn.update()
            log_area.update()

        with ui.row().classes("gap-2 mt-2 items-center justify-between"):
            with ui.row().classes("gap-2 items-center flex-wrap"):
                ui.button("刷新日志", on_click=refresh)
                ui.button("一键复制日志", on_click=copy_logs).props("outline")
                ui.button("复制调试信息", on_click=copy_debug_info).props(
                    "outline"
                ).tooltip("复制环境信息+当前日志+任务历史，粘贴到电脑排查复现")
                if card is not None:
                    fullscreen_btn = ui.button(
                        "全屏显示", on_click=toggle_fullscreen
                    ).props("outline")
            log_status = ui.label("").classes("text-xs text-gray-500")

        def refresh_status(text: str) -> None:
            log_status.text = text
            log_status.update()

        refresh_log_options()

    return refresh


def build_configs_panel(
    refresh_all: Callable[[], None],
    refreshers: list[Callable[[], None]],
    on_close: Optional[Callable[[], None]] = None,
) -> Callable[[], None]:
    """签到配置管理面板：导入导出 + 配置编辑器。

    由「菜单 → 签到配置管理」抽屉调用，与内容构建逻辑集中在这里，
    弹窗与将来可能的其它容器都能复用。返回配置列表刷新函数。
    """
    ui.label("查看、编辑或删除签到配置。").classes("text-sm text-gray-500")

    # ---- 配置导入导出（用于备份或迁移到其他设备） ----
    async def export_configs() -> None:
        try:
            # 打包 zip 是同步磁盘操作，放入线程池避免阻塞事件循环
            data = await run.io_bound(export_backup, state.workdir)
            ui.download(
                data,
                f"tg-signer-backup-{datetime.now():%Y%m%d-%H%M%S}.zip",
                "application/zip",
            )
            ui.notify(
                "备份已导出（不含 session 文件），浏览器已开始下载",
                type="positive",
            )
        except Exception as exc:  # noqa: BLE001
            notify_error(exc)

    async def on_import_file(e) -> None:
        try:
            # NiceGUI 3.13：上传内容在 e.file（FileUpload），read() 为异步
            raw = await e.file.read()
            # 解包 zip 并逐个写配置同样是同步磁盘操作
            counts = await run.io_bound(import_backup, raw, state.workdir)
        except Exception as exc:  # noqa: BLE001
            notify_error(exc)
            return
        ui.notify(
            "导入完成：签到配置 {signer} 个、数据文件 {signer_data_files} 个".format(
                **counts
            ),
            type="positive",
        )
        try:
            refresh_all()
        except Exception as exc:  # noqa: BLE001
            # 导入已成功，仅界面刷新失败时单独提示，避免误报导入失败
            notify_error(exc)

    with ui.row().classes("gap-2 items-center flex-wrap"):
        ui.button("导出全部配置", icon="download", on_click=export_configs)
        ui.button(
            "导入配置", icon="upload", on_click=lambda: import_dlg.open()
        ).props(  # tgs-io-allow: 一次性用户操作路径，单次毫秒级，非周期轮询
            "outline"
        )

    with (
        ui.dialog().props("transition-show=fade transition-hide=fade") as import_dlg,
        ui.card().classes("w-[420px] max-w-full"),
    ):
        add_dialog_close_button(import_dlg)
        ui.label("导入备份").classes("text-lg font-semibold")
        ui.label("覆盖同名配置，不含登录凭据。").classes("text-sm text-gray-600")
        with ui.expansion("备份包含什么", icon="help_outline").classes("w-full"):
            ui.label(
                "支持此前「导出全部配置」生成的 .zip 或 .json。同名配置会被"
                "覆盖，账户状态同步恢复；ZIP 还会还原最近聊天缓存和批量退频道"
                "排除关键字配置。任务历史不随备份迁移；备份不含 session 登录"
                "凭据，迁移账号需另行复制 .session 文件。"
            ).classes("text-xs text-gray-500")
        ui.upload(
            label="选择备份文件",
            on_upload=on_import_file,
            auto_upload=True,
        ).props("accept=.json,.zip").classes("w-full")
        # 短弹窗：右上角 X 与底部「关闭」同动作同作用域，删掉底部这个

    signer_block = SignerBlock(SIGNER_TEMPLATE)
    refreshers.append(signer_block)
    # 块本身只创建空容器并返回 refresh，需立即调用一次填充配置列表
    signer_block()

    if on_close is not None:
        with ui.row().classes("w-full justify-end tgs-dialog-footer"):
            ui.button("关闭", on_click=on_close).props("outline")

    return signer_block.refresh_options


async def _apply_paths(workdir_input, on_refresh: Callable[[], None]) -> None:
    try:
        state.set_workdir(workdir_input.value or str(DEFAULT_WORKDIR))
        ui.notify(f"已切换工作目录: {state.workdir}", type="positive")
    except Exception as exc:  # noqa: BLE001
        notify_error(exc)
        return
    # 先把旧目录的防抖写落盘再切库，避免记录写到已关闭的连接
    await asyncio.to_thread(flush_task_history)
    await asyncio.to_thread(flush_combo_progress)
    await asyncio.to_thread(state_cache.flush_state)
    store = await store_runtime.rebind(state.workdir)
    await hydrate_from_store(store)
    await hydrate_combo_progress(store)
    await state_cache.hydrate_from_store(store)
    # 新工作目录的用户信息缓存是冷的：在线程里预热，切目录后首屏不冻结
    await asyncio.to_thread(preload_user_infos, state.workdir)
    on_refresh()


def _build_dashboard(container) -> None:
    # 页面回调异常统一走轻量弹窗（5 秒去重），避免只留在服务端日志里
    install_exception_notifier()
    # 跟踪浏览器会话的可见性与当前 tab，供各面板轮询门控使用
    install_activity_tracking()
    with container:
        refreshers: list[Callable[[], None]] = []

        def refresh_all() -> None:
            # 单个刷新器失败不应影响其余面板的首屏渲染
            for refresh in refreshers:
                try:
                    refresh()
                except Exception:
                    logger.exception("界面刷新失败: %r", refresh)

        # ---- 预创建"数据查看"对话框（内容首次打开时才构建，减少首屏负载） ----
        with (
            ui.dialog().props(
                "transition-show=fade transition-hide=fade"
            ) as users_dialog,
            ui.card().classes("w-full max-w-4xl") as users_card,
        ):
            pass
        add_dialog_close_button(users_dialog)

        with (
            ui.dialog().props(
                "transition-show=fade transition-hide=fade"
            ) as logs_dialog,
            ui.card().classes("w-full max-w-4xl") as logs_card,
        ):
            pass
        add_dialog_close_button(logs_dialog)

        with (
            ui.dialog().props(
                "transition-show=fade transition-hide=fade"
            ) as configs_dialog,
            ui.card().classes("w-full max-w-4xl tgs-dialog-flex") as configs_card,
        ):
            pass
        add_dialog_close_button(configs_dialog)

        with (
            ui.dialog().props(
                "transition-show=fade transition-hide=fade"
            ) as changelog_dialog,
            ui.card().classes("w-full max-w-2xl tgs-dialog-card") as changelog_card,
        ):
            pass
        add_dialog_close_button(changelog_dialog)

        _users_built = False
        _logs_built = False
        _configs_built = False
        _changelog_built = False

        def _ensure_users() -> None:
            """用户信息对话框内容懒构建（仅首次）。"""
            nonlocal _users_built
            if _users_built:
                return
            _users_built = True
            with users_card:
                ui.label("用户信息").classes("text-lg font-semibold")
                ui.label("当前已登录账号与限流状态。").classes("text-sm text-gray-500")
                users_refresh = user_info_block()
                refreshers.append(users_refresh)
                # 块本身只创建空容器并返回 refresh，需立即调用一次填充内容
                users_refresh()
                # 底部「关闭」与右上角 X 同作用域，删掉这个：它吸底时会盖住
                # 最后一张账户卡片，也让弹窗多出一条操作栏占高

        def _ensure_logs() -> None:
            """日志对话框内容懒构建（仅首次）。"""
            nonlocal _logs_built
            if _logs_built:
                return
            _logs_built = True
            with logs_card:
                ui.label("日志").classes("text-lg font-semibold")
                logs_refresh = log_block(logs_card)
                refreshers.append(logs_refresh)
                logs_refresh()
                with ui.row().classes("w-full justify-end tgs-dialog-footer"):
                    ui.button("关闭", on_click=logs_dialog.close).props("outline")

        def _ensure_changelog() -> None:
            """更新日志对话框内容懒构建（仅首次）。"""
            nonlocal _changelog_built
            if _changelog_built:
                return
            _changelog_built = True
            with changelog_card:
                changelog_block(__version__)
                with ui.row().classes("w-full justify-end tgs-dialog-footer"):
                    ui.button("关闭", on_click=changelog_dialog.close).props("outline")

        async def open_settings() -> (
            None
        ):  # tgs-io-allow: 用户显式打开面板/弹窗时一次性读取
            # 扫描各账号最近会话（list_known_channels）与读取多个状态文件都是磁盘
            # 密集操作，放到线程池执行，避免卡住事件循环里的其他轮询/请求
            target_options = {"me": "收藏夹 (me)"}
            target_options.update(
                await run.io_bound(list_known_channels, state.workdir)
            )
            current_targets = await run.io_bound(
                load_win_forward_targets, state.workdir
            )
            sweep_limit = await run.io_bound(load_win_sweep_limit, state.workdir)
            extra_bots = await run.io_bound(load_win_extra_bots, state.workdir)
            timeout_min = await run.io_bound(load_giveaway_timeout_min, state.workdir)
            scan_cap = await run.io_bound(load_giveaway_scan_cap, state.workdir)
            expired_streak = await run.io_bound(
                load_giveaway_expired_stop_streak, state.workdir
            )
            skip_keywords = await run.io_bound(load_post_skip_keywords, state.workdir)
            win_filter_texts = await run.io_bound(load_win_filter_texts, state.workdir)
            two_way_keywords = await run.io_bound(
                load_two_way_skip_keywords, state.workdir
            )
            global_qps = await run.io_bound(load_giveaway_global_qps, state.workdir)
            max_concurrent = await run.io_bound(
                load_giveaway_max_concurrent, state.workdir
            )
            account_qps = await run.io_bound(load_giveaway_account_qps, state.workdir)
            resolve_per_minute = await run.io_bound(
                load_giveaway_resolve_per_minute, state.workdir
            )
            max_queue = await run.io_bound(load_max_queue_entries, state.workdir)
            reject_overlap = await run.io_bound(
                load_reject_account_overlap, state.workdir
            )
            group_exclusive = await run.io_bound(
                load_random_chat_group_exclusive, state.workdir
            )
            with (
                ui.dialog().props(
                    "transition-show=fade transition-hide=fade"
                ) as dialog,
                ui.card().classes("w-full max-w-xl tgs-dialog-card tgs-settings-card"),
            ):
                add_dialog_close_button(dialog)
                ui.label("设置").classes("text-lg font-semibold")
                # 分两组：通用（工作目录）+ 自动抽奖参数（9 项，默认折叠）。
                # 抽奖参数原先平铺 9 个区块，移动端打开设置就要滚动约 1 屏；
                # 收进折叠区后首屏只剩工作目录，找单项的路径不再经过长滚动
                with ui.expansion("通用", icon="settings", value=True).classes(
                    "w-full"
                ):
                    workdir_input = ui.input(
                        label="工作目录",
                        value=str(state.workdir),
                        placeholder=".signer",
                    ).classes("w-full")
                    # 账号冲突处理：默认排队等待；开启后新任务与运行中任务
                    # 账号重叠时直接报错，不再进入排队
                    ui.label("账号冲突处理").classes("text-lg font-semibold mt-2")
                    ui.label(
                        "关闭=账号被占用时排队等待（默认）；开启=新任务选中账号"
                        "与运行中任务重叠时直接报错、不启动"
                    ).classes("text-xs text-gray-500")
                    reject_overlap_switch = ui.switch(
                        "账号被占用时直接报错（不排队）",
                        value=reject_overlap,
                    ).classes("w-full")
                    # 随机发言同群限制：控制不同账号能否在同一群组同时执行
                    ui.label("随机发言同群限制").classes("text-lg font-semibold mt-2")
                    ui.label(
                        "关闭=不同账号可在同一群组同时发言（默认）；开启=同一群组"
                        "只允许一个账号发言，其余账号按顺序轮流执行，其它任务使用"
                        "该群组时排队等待。对之后启动的发言任务生效。"
                    ).classes("text-xs text-gray-500")
                    group_exclusive_switch = ui.switch(
                        "同一群组只允许一个账号发言",
                        value=group_exclusive,
                    ).classes("w-full")
                with ui.expansion(
                    "自动抽奖参数",
                    caption="11 项 · 转发目标、回扫、限流与跳过规则",
                    icon="casino",
                    value=False,
                ).classes("w-full"):
                    # 中奖消息转发目标（全局设置，对所有抽奖任务生效）：
                    # 多选，选项 = 收藏夹 + 各账号最近会话中的群组/频道
                    ui.label("中奖消息转发目标").classes("text-lg font-semibold mt-2")
                    ui.label("转发到账号已加入的群组/频道，新启动任务生效。").classes(
                        "text-xs text-gray-500"
                    )
                    for tid in current_targets:
                        if tid not in target_options:
                            target_options[tid] = tid
                    target_select = (
                        ui.select(
                            target_options,
                            value=current_targets,
                            label="转发目标（可多选）",
                            multiple=True,
                            with_input=True,
                        )
                        .classes("w-full")
                        .props("use-chips clearable")
                    )
                    # 中奖回扫条数：首次记录某 bot 时的初始基线，之后增量扫描
                    ui.label("中奖回扫条数").classes("text-lg font-semibold mt-2")
                    ui.label("首次回扫条数（默认 50），之后按新消息增量扫描。").classes(
                        "text-xs text-gray-500"
                    )
                    sweep_input = ui.number(
                        label="回扫条数",
                        value=sweep_limit,
                        min=1,
                        max=1000,
                        precision=0,
                    ).classes("w-full")
                    # 中奖扫描额外机器人（全局）：除抽奖任务扫到的 bot 外也回扫这些 bot
                    ui.label("中奖扫描额外机器人").classes("text-lg font-semibold mt-2")
                    ui.label("额外回扫的机器人，逗号分隔，可带 @。").classes(
                        "text-xs text-gray-500"
                    )
                    extra_bots_input = ui.input(
                        label="额外机器人（逗号分隔）",
                        value="，".join(extra_bots),
                        placeholder="如：@yujie_lottery_bot, @LotteryBestBot",
                    ).classes("w-full")
                    # 抽奖任务超时（全局）：单独运行与组合子任务共用
                    ui.label("抽奖任务超时（分钟）").classes(
                        "text-lg font-semibold mt-2"
                    )
                    ui.label("到时自动停止；0=不限，默认 10 分钟。").classes(
                        "text-xs text-gray-500"
                    )
                    timeout_input = ui.number(
                        label="超时（分钟，0=不限）",
                        value=timeout_min,
                        min=0,
                        max=10080,
                        precision=0,
                    ).classes("w-full")
                    # 单频道扫描上限（全局）：关键词未命中时也按该条数截断
                    ui.label("单频道扫描上限（条）").classes(
                        "text-lg font-semibold mt-2"
                    )
                    ui.label("每轮最多回溯条数，默认 500。").classes(
                        "text-xs text-gray-500"
                    )
                    scan_cap_input = ui.number(
                        label="扫描上限（条）",
                        value=scan_cap,
                        min=1,
                        max=10000,
                        precision=0,
                    ).classes("w-full")
                    # 连续已开奖止损（全局）：任务启动时读取，修改后立即生效
                    ui.label("连续已开奖止损（条）").classes(
                        "text-lg font-semibold mt-2"
                    )
                    ui.label(
                        "扫描连续遇到 N 条已开奖的抽奖帖即停止该频道；默认 5，"
                        "对之后新启动的抽奖任务与组合任务立即生效，无需重新保存任务。"
                    ).classes("text-xs text-gray-500")
                    expired_streak_input = ui.number(
                        label="连续已开奖条数",
                        value=expired_streak,
                        min=1,
                        max=100,
                        precision=0,
                    ).classes("w-full")
                    # 全局调用节奏（全局）：跨账号共享的 API 速率与并发账号数
                    ui.label("全局调用上限与同时扫描账号数").classes(
                        "text-lg font-semibold mt-2"
                    )
                    ui.label(
                        "合计限速，用于规避 429；单账号上限防止某个账号独自"
                        "猛冲，解析上限压住用户名解析频率。同时账号数对签到、"
                        "发言、更新统计、退频道、抽奖生效。0=不限，默认 8/秒、"
                        "4 账号、1/秒、12 次/分钟。"
                    ).classes("text-xs text-gray-500")
                    global_qps_input = ui.number(
                        label="全局调用上限（次/秒，0=不限）",
                        value=global_qps,
                        min=0,
                        max=100,
                        precision=0,
                    ).classes("w-full")
                    max_concurrent_input = ui.number(
                        label="同时扫描账号数（0=不限）",
                        value=max_concurrent,
                        min=0,
                        max=100,
                        precision=0,
                    ).classes("w-full")
                    with ui.row().classes("w-full gap-2 no-wrap"):
                        account_qps_input = ui.number(
                            label="单账号调用上限（次/秒，0=不限）",
                            value=account_qps,
                            min=0,
                            max=50,
                            step=0.5,
                            precision=1,
                        ).classes("flex-1")
                        resolve_per_minute_input = ui.number(
                            label="单账号解析上限（次/分钟，0=不限）",
                            value=resolve_per_minute,
                            min=0,
                            max=300,
                            precision=0,
                        ).classes("flex-1")
                    ui.label("最大排队账号条目（0=不限）").classes(
                        "text-lg font-semibold mt-2"
                    )
                    ui.label(
                        "不同任务选中同一账号时按账号排队；等待条目超过上限将"
                        "拒绝新任务。默认 20，0=不限。"
                    ).classes("text-xs text-gray-500")
                    max_queue_input = ui.number(
                        label="最大排队账号条目（0=不限）",
                        value=max_queue,
                        min=0,
                        max=500,
                        precision=0,
                    ).classes("w-full")
                    # 抽奖贴跳过关键字（全局）：扫描时命中的抽奖帖不参与
                    ui.label("抽奖贴跳过关键字").classes("text-lg font-semibold mt-2")
                    ui.label("命中任一关键字即跳过，留空不过滤。").classes(
                        "text-xs text-gray-500"
                    )
                    skip_kw_input = ui.input(
                        label="跳过关键字（逗号分隔）",
                        value="，".join(skip_keywords),
                        placeholder="如：嫩妹币，仅限新用户",
                    ).classes("w-full")
                    # 中奖消息过滤文本（全局）：中奖私信正文命中任一条即跳过
                    ui.label("中奖消息过滤文本").classes("text-lg font-semibold mt-2")
                    ui.label(
                        "中奖扫描时，私信正文包含任一文本即跳过："
                        "不转发、不推送、不入消息中心（逗号分隔，留空不过滤）。"
                    ).classes("text-xs text-gray-500")
                    win_filter_texts_input = ui.input(
                        label="中奖过滤文本（逗号分隔）",
                        value="，".join(win_filter_texts),
                        placeholder="如：鼠来运转，灯笼喵",
                    ).classes("w-full")
                    # 双向账号跳过关键字（全局）：仅对标记为「双向」的账号生效
                    ui.label("双向账号跳过关键字").classes("text-lg font-semibold mt-2")
                    ui.label(
                        "标记为「双向」的账号，扫描到的帖子包含任一关键字即跳过、"
                        "不参与（逗号分隔，留空不过滤）；非双向账号不受影响。"
                    ).classes("text-xs text-gray-500")
                    two_way_kw_input = ui.input(
                        label="双向账号跳过关键字（逗号分隔）",
                        value="，".join(two_way_keywords),
                        placeholder="如：私聊，关注公众号",
                    ).classes("w-full")

                    # 参数细节统一收进折叠区：首屏只保留「做什么 + 关键限制」，
                    # 技术含义与风险说明仍可展开查看，不改变任何保存逻辑
                    with ui.expansion("参数说明与风险", icon="help_outline").classes(
                        "w-full"
                    ):
                        ui.label(
                            "转发目标：各账号把中奖原消息转发到所选目标，目标需为该账号"
                            "已加入的群组/频道；修改后对新启动的任务生效。\n"
                            "回扫条数：首次记录某个 bot 时回扫最近 50 条；之后按水位线"
                            "增量扫描，该值不再参与日常回扫。\n"
                            "额外机器人：除抽奖任务扫到的 bot 外，也回扫这里填写的机器人"
                            "私聊中奖通知（逗号分隔，可带 @）。\n"
                            "超时：单独运行的抽奖任务与组合任务中的抽奖子任务共用；"
                            "0=不限。\n"
                            "扫描上限：每轮每频道最多回溯条数；达到上限会写入消息中心提醒。\n"
                            "连续已开奖止损：每频道从新到旧扫描，连续命中该数量的"
                            "已开奖帖即停止该频道，默认 5；修改后对之后启动的抽奖"
                            "任务与组合任务里的抽奖子任务立即生效，已在运行的任务"
                            "保持不变。\n"
                            "全局调用：按所有同时运行的抽奖任务与全部账号合计生效，同目录"
                            "任务共用一个限速队列；用于规避 429 Transport flood（按出口 IP"
                            "计数），0=不限。\n"
                            "同时扫描账号数：签到、随机发言、更新统计、批量退频道（含组合"
                            "任务里的退频道子任务）都按此上限同时处理账号，超出的账号排队"
                            "等待空位；0=不限。\n"
                            "跳过关键字：扫描到的帖子包含任一字符串时直接跳过、不参与"
                            "（逗号分隔，留空不过滤）。\n"
                            "中奖过滤文本：逗号分隔（中英文逗号均可），"
                            "中奖扫描时私信正文包含任一条即跳过——不转发、不推送、"
                            "不入消息中心；留空表示不过滤。\n"
                            "双向账号跳过关键字：仅对账户列表中标记「双向」的账号"
                            "生效，帖文包含任一关键字即跳过、不参与（逗号分隔，"
                            "留空不过滤）。"
                        ).classes("text-xs text-gray-500").style(
                            "white-space: pre-line"
                        )

                async def apply_settings() -> None:
                    # 先切换工作目录并刷新界面，再在后台线程落盘各项设置
                    await _apply_paths(workdir_input, refresh_all)
                    try:
                        await run.io_bound(
                            save_win_forward_targets,
                            state.workdir,
                            list(target_select.value or []),
                        )
                        await run.io_bound(
                            save_win_sweep_limit, state.workdir, sweep_input.value
                        )
                        await run.io_bound(
                            save_win_extra_bots,
                            state.workdir,
                            extra_bots_input.value,
                        )
                        await run.io_bound(
                            save_giveaway_timeout_min,
                            state.workdir,
                            timeout_input.value,
                        )
                        await run.io_bound(
                            save_giveaway_scan_cap, state.workdir, scan_cap_input.value
                        )
                        await run.io_bound(
                            save_giveaway_expired_stop_streak,
                            state.workdir,
                            expired_streak_input.value,
                        )
                        await run.io_bound(
                            save_giveaway_global_qps,
                            state.workdir,
                            global_qps_input.value,
                        )
                        await run.io_bound(
                            save_giveaway_max_concurrent,
                            state.workdir,
                            max_concurrent_input.value,
                        )
                        await run.io_bound(
                            save_giveaway_account_qps,
                            state.workdir,
                            account_qps_input.value,
                        )
                        await run.io_bound(
                            save_giveaway_resolve_per_minute,
                            state.workdir,
                            resolve_per_minute_input.value,
                        )
                        await run.io_bound(
                            save_max_queue_entries,
                            state.workdir,
                            max_queue_input.value,
                        )
                        await run.io_bound(
                            save_reject_account_overlap,
                            state.workdir,
                            reject_overlap_switch.value,
                        )
                        await run.io_bound(
                            save_random_chat_group_exclusive,
                            state.workdir,
                            group_exclusive_switch.value,
                        )
                        await run.io_bound(
                            save_post_skip_keywords,
                            state.workdir,
                            skip_kw_input.value,
                        )
                        await run.io_bound(
                            save_win_filter_texts,
                            state.workdir,
                            win_filter_texts_input.value,
                        )
                        await run.io_bound(
                            save_two_way_skip_keywords,
                            state.workdir,
                            two_way_kw_input.value,
                        )
                    except Exception as exc:  # noqa: BLE001
                        notify_error(exc)
                        return
                    # 设置写入是 0.5 秒防抖：这里立即落库，避免用户马上启动
                    # 任务时子进程仍读到旧值（表现为「改了设置没生效」）
                    await run.io_bound(state_cache.flush_state)
                    ui.notify("设置已保存，新启动的抽奖任务生效", type="positive")
                    dialog.close()

                with ui.row().classes("w-full justify-end gap-2 tgs-dialog-footer"):
                    ui.button("取消", on_click=dialog.close).props("outline")
                    ui.button("应用并刷新", color="primary", on_click=apply_settings)
            dialog.open()
            # 说明文字在移动端折两行，完整内容挂到 title，长按/悬停可看
            ui.run_javascript(
                "setTimeout(()=>{document.querySelectorAll("
                "'.tgs-settings-card .text-xs.text-gray-500').forEach(el=>{"
                "if(!el.title)el.title=el.textContent.trim();});},80);"
            )

        async def _stop_all_tasks() -> None:
            """一键停止所有面板运行中的任务，释放会话/数据库占用。"""
            counts = await stop_all_tasks(state.workdir)
            total = sum(counts.values())
            if total <= 0:
                ui.notify("当前没有运行中的任务", type="info")
                return
            detail = "，".join(f"{name} {n} 个" for name, n in counts.items() if n)
            ui.notify(
                f"已停止 {total} 个任务（{detail}），会话/数据库占用已释放",
                type="positive",
            )

        with ui.row().classes(
            "w-full items-center justify-between gap-2 no-wrap tgs-header-row"
        ):
            with (
                ui.tabs()
                .classes("flex-1 min-w-0 main-tabs")
                .props("align=left") as tabs
            ):
                tab_run = ui.tab("run", "签到")
                tab_combo = ui.tab("combo", "组合任务")
                tab_random = ui.tab("random", "随机发言")
                tab_leave = ui.tab("leave", "批量退频道")
                tab_giveaway = ui.tab("giveaway", "自动抽奖")

            # 版本号 + 消息中心 + 菜单按钮，与主标签栏同行（下拉项在下方绑定）
            with ui.row().classes("items-center gap-0 no-wrap tgs-header-actions"):
                ui.label(f"v{__version__}").classes(
                    "text-xs text-gray-500 select-none mr-1 tgs-header-version"
                )
                # 消息中心：铃铛按钮 + 未读数徽标 + 消息弹窗（加入失败提醒/待完成发言任务）
                refreshers.append(message_center_button())
                header_btn = ui.button(icon="more_vert").props("flat round dense")

        # 网络自检提示条挂在 header 之后：普通块级元素，不遮挡导航也不拦截
        # tab 点击（此前常驻 ui.notify 会盖住整个 header，自动化点 tab 直接超时）
        net_banner = ui.column().classes("w-full gap-0")

        # 存储层降级横幅：与网络提示条同位置，仅降级时出现，可关闭
        store_banner = ui.column().classes("w-full gap-0")
        refreshers.append(lambda: _render_store_banner(store_banner))
        _render_store_banner(store_banner)

        async def _run_net_probe() -> None:
            await _probe_telegram_connectivity(net_banner)

        # 注意：必须传协程函数本身，传 lambda 返回协程不会被 NiceGUI await
        ui.timer(0.5, _run_net_probe, once=True)

        # 默认选中「签到」：未选中任何 tab（首次访问、localStorage 无记录或值失效）时，
        # 面板区域不显示任何内容，这里显式设为 run 保证默认面板有内容
        tabs.value = "run"
        set_active_tab("run", tabs.client)

        # 「运行/排队」面板：跨任务账号租约与等待队列（2 秒刷新一次）
        queue_panel_ref: dict = {}

        def open_queue_panel() -> (
            None
        ):  # tgs-io-allow: 用户显式打开面板/弹窗时一次性读取
            dlg = queue_panel_ref.get("dlg")
            if dlg is None:
                with (
                    ui.dialog().props(
                        "transition-show=fade transition-hide=fade"
                    ) as dlg,
                    ui.card().classes("w-full max-w-3xl tgs-dialog-card"),
                ):
                    add_dialog_close_button(dlg)
                    ui.label("运行 / 排队").classes("text-lg font-semibold")
                    summary = ui.label("").classes("text-sm text-gray-600")
                    columns = [
                        {"name": "account", "label": "账号", "field": "account"},
                        {"name": "task", "label": "任务", "field": "task"},
                        {"name": "type", "label": "类型", "field": "type"},
                        {"name": "state", "label": "状态", "field": "state"},
                        {"name": "holder", "label": "占用者", "field": "holder"},
                        {"name": "seconds", "label": "时长", "field": "seconds"},
                        {
                            "name": "actions",
                            "label": "操作",
                            "field": "actions",
                            "align": "center",
                        },
                    ]
                    table = (
                        ui.table(columns=columns, rows=[], row_key="key")
                        .classes("w-full")
                        .props("dense flat")
                    )
                    # 操作列：排队中可单独取消该账号的等待，运行中可停止整个任务
                    # （仅签到/组合任务可由这里管理，其它任务走各自面板的停止按钮）
                    table.add_slot(
                        "body-cell-actions",
                        '<q-td :props="props" class="col-actions">'
                        "<q-btn v-if=\"props.row.kind === 'queued' && "
                        'props.row.cancelable" flat dense color="grey-8" '
                        'label="取消" @click="$parent.$emit(\'cancelQueue\', '
                        'props.row)" />'
                        "<q-btn v-if=\"props.row.kind === 'running' && "
                        'props.row.cancelable" flat dense color="negative" '
                        'label="停止" @click="$parent.$emit(\'stopQueue\', '
                        'props.row)" />'
                        "</q-td>",
                    )
                    # 无运行/排队条目时隐藏空表，改用统一虚线空态（此前是英文
                    # No data available），避免全站唯一一处英文占位
                    queue_empty = ui.label("暂无运行中的账号").classes(
                        "w-full text-sm tgs-empty"
                    )
                    queue_empty.set_visibility(False)

                    def refresh() -> None:
                        snap = task_service.TaskService.snapshot()
                        cap = task_service.TaskService.queue_cap(state.workdir)
                        summary.text = (
                            f"运行中账号 {snap['running']} 个 · "
                            f"排队 {snap['waiting']} 个 · "
                            f"涉及任务 {snap['tasks']} 个 · "
                            f"排队上限 {cap if cap else '不限'}"
                        )
                        summary.update()
                        rows = []
                        for entry in snap["entries"]:
                            queued = entry["kind"] == "queued"
                            rows.append(
                                {
                                    "key": (
                                        f"{entry['kind']}|{entry['task_id']}"
                                        f"|{entry['account']}"
                                    ),
                                    "kind": entry["kind"],
                                    "task_id": entry["task_id"],
                                    "account": entry["account"],
                                    # 只有签到/组合任务的运行记录能在这里安全地
                                    # 取消排队或停止；其它任务由各自面板管理
                                    "cancelable": (
                                        entry["task_id"] in TaskRunnerBlock.runs
                                    ),
                                    "task": entry["task_name"],
                                    "type": entry["task_type"],
                                    "state": (
                                        f"排队中（第 {entry['position']} 位）"
                                        if queued
                                        else "运行中"
                                    ),
                                    "holder": entry["holder"] or "—",
                                    "seconds": f"{entry['seconds']} 秒",
                                }
                            )
                        table.rows = rows
                        table.update()
                        table.visible = bool(rows)
                        queue_empty.visible = not rows

                    def _queue_row(e) -> dict:
                        return TaskRunnerBlock._event_row(e) or {}

                    async def _on_cancel_queue(e) -> None:
                        row = _queue_row(e)
                        task_id = str(row.get("task_id") or "")
                        account = str(row.get("account") or "")
                        if not task_id or not account:
                            return
                        if TaskRunnerBlock.cancel_queued_account(task_id, account):
                            ui.notify(f"已取消 {account} 的排队", type="positive")
                        else:
                            ui.notify("该排队已结束", type="info")
                        refresh()

                    async def _on_stop_queue(e) -> None:
                        row = _queue_row(e)
                        task_id = str(row.get("task_id") or "")
                        if not task_id:
                            return
                        outcome = await asyncio.to_thread(stop_run_core, task_id)
                        refresh()
                        if outcome[0] == "orphan":
                            ui.notify(
                                "任务启动于上次服务期间，需在系统任务管理器结束进程",
                                type="warning",
                            )
                        elif outcome[0] == "stopped":
                            ui.notify("已停止该任务", type="positive")
                        else:
                            ui.notify("任务已结束", type="info")

                    table.on("cancelQueue", _on_cancel_queue)
                    table.on("stopQueue", _on_stop_queue)

                    ui.timer(2.0, refresh)
                    refresh()
                queue_panel_ref["dlg"] = dlg
            dlg.open()

        # 「菜单」按钮的下拉项（点击按钮展开）
        with header_btn:
            with ui.menu():
                # 版本号：移动端右上角空间不足已隐藏，统一在菜单顶部展示
                with (
                    ui.row()
                    .classes("w-full items-center justify-center no-wrap")
                    .style("padding: 4px 12px 2px")
                ):
                    ui.label(f"v{__version__}").classes(
                        "text-xs text-gray-400 select-none"
                    )
                ui.separator()
                ui.menu_item(
                    "签到配置管理",
                    on_click=lambda: (
                        _ensure_configs(),
                        configs_dialog.open(),
                    ),  # tgs-io-allow: 一次性用户操作路径，单次毫秒级，非周期轮询
                )
                ui.menu_item("运行 / 排队", on_click=open_queue_panel)
                ui.menu_item("设置", on_click=open_settings)
                ui.menu_item(
                    "用户信息", on_click=lambda: (_ensure_users(), users_dialog.open())
                )
                ui.menu_item(
                    "频道统计",
                    on_click=lambda: ui.navigate.to(CHANNEL_STATS_PAGE_PATH),
                )
                ui.menu_item(
                    "日志", on_click=lambda: (_ensure_logs(), logs_dialog.open())
                )
                ui.menu_item(
                    "更新日志",
                    on_click=lambda: (
                        _ensure_changelog(),
                        changelog_dialog.open(),
                    ),
                )
                ui.separator()
                ui.menu_item("停止所有任务并解锁数据库", on_click=_stop_all_tasks)

        # 移动端 tab 短标签：宽度<=640px 时把 label 文本换成两字短名，
        # 宽屏恢复全名（桌面端不受影响）。直接改写文本节点而不是用
        # font-size:0 + ::before 伪元素，避免部分浏览器把伪元素内容渲染成
        # 空心方块；matchMedia 监听保证旋转/缩放时即时切换。
        # 全名缓存在 window 上而不是写进 DOM 的 data-* 属性：data-full 是
        # 卡片字段的点击展开标记，tab 标签若也带 data-full 会被点击监听器
        # 当成字段，点一下 tab 就弹出一个深色蒙层。
        # 注意：q-tab 的 name 属性不会反映到 DOM（getAttribute('name') 为 null），
        # 因此按索引匹配而非按 name
        _short_tab_names = ["签到", "组合", "发言", "退频道", "抽奖"]
        ui.run_javascript(
            "const shortNames = " + __import__("json").dumps(_short_tab_names) + ";"
            "const tabMq = window.matchMedia('(max-width: 640px)');"
            "window.__tgsTabFullNames=window.__tgsTabFullNames||[];"
            # 带重试：Quasar 渲染 q-tab 标签可能晚于脚本执行，未全部处理则 200ms 后重试
            "(function(){let tries=0;const apply=()=>{"
            "  const labels=document.querySelectorAll('.main-tabs .q-tab .q-tab__label');"
            "  let done=0;"
            "  labels.forEach((label,i)=>{"
            "    if(!shortNames[i])return;"
            "    if(!window.__tgsTabFullNames[i])"
            "      window.__tgsTabFullNames[i]=label.textContent.trim();"
            "    label.textContent=tabMq.matches"
            "      ?shortNames[i]:window.__tgsTabFullNames[i];"
            "    done++;"
            "  });"
            "  if(done<labels.length&&tries++<30)setTimeout(apply,200);"
            "};apply();"
            "if(!window.__tgsTabLabelMq){window.__tgsTabLabelMq=true;"
            "  tabMq.addEventListener('change',()=>{"
            "    document.querySelectorAll('.main-tabs .q-tab .q-tab__label')"
            "      .forEach((label,i)=>{"
            "        if(!window.__tgsTabFullNames[i])return;"
            "        label.textContent=tabMq.matches"
            "          ?shortNames[i]:window.__tgsTabFullNames[i];"
            "      });"
            "  });"
            "}})();"
        )
        # 移动端点击卡片里的单行字段（账号/监控对象等）弹出完整内容
        ui.run_javascript(
            "(function(){"
            "  if(window.__tgsFieldClickBound)return;"
            "  window.__tgsFieldClickBound=true;"
            "  const close=()=>{"
            "    const mask=document.getElementById('tgs-field-mask');"
            "    if(!mask)return;"
            "    mask.classList.remove('is-open');"
            "    document.body.style.overflow='';"
            "    setTimeout(()=>mask.remove(),180);"
            "  };"
            "  const show=(el)=>{"
            "    const text=el.getAttribute('data-full')||'';if(!text)return;"
            # 带 data-reason 的字段内容不会被截断（如「11/36」），但点击要能
            # 打开说明弹层，因此不再按溢出判断，直接展示
            "    const force=el.hasAttribute('data-reason');"
            "    const needMore=force||el.scrollWidth>el.clientWidth+1"
            "      ||el.scrollHeight>el.clientHeight+1;"
            "    if(!needMore)return;"
            "    let mask=document.getElementById('tgs-field-mask');"
            "    if(!mask){"
            "      mask=document.createElement('div');mask.id='tgs-field-mask';"
            "      mask.className='tgs-field-mask';"
            '      mask.innerHTML=\'<div class="tgs-field-box" role="dialog" aria-modal="true">\''
            '        +\'<button type="button" class="tgs-field-close" aria-label="关闭">×</button>\''
            "        +'<div class=\"tgs-field-text\"></div></div>';"
            "      mask.addEventListener('click',(ev)=>{if(ev.target===mask)close();});"
            "      mask.querySelector('.tgs-field-close').addEventListener('click',close);"
            "      document.body.appendChild(mask);"
            "    }"
            "    mask.querySelector('.tgs-field-text').textContent=text;"
            "    document.body.style.overflow='hidden';"
            "    requestAnimationFrame(()=>mask.classList.add('is-open'));"
            "  };"
            "  document.addEventListener('click',(e)=>{"
            # 只匹配卡片字段的值节点（.tgs-field-v），避免把其他带 data-full
            # 的元素（例如将来新增的组件）误当成可展开字段而弹出蒙层
            "    const el=e.target&&e.target.closest"
            "      ?e.target.closest('.tgs-field-v[data-full]'):null;"
            "    if(!el)return;"
            "    e.preventDefault();show(el);"
            "  });"
            "  document.addEventListener('keydown',(e)=>{if(e.key==='Escape')close();});"
            "})();"
        )

        valid_tabs = {"run", "combo", "random", "leave", "giveaway"}

        def _tab_name(value) -> str:
            if isinstance(value, str):
                return value
            return str(getattr(value, "name", "") or "")

        # 上次选中的 tab 保存在浏览器 localStorage（key: tg_signer_tab），
        # 不依赖 cookie / 服务端存储，刷新页面、重启服务、重开浏览器都能恢复；
        # 切换 tab 时同时懒构建对应面板内容
        def _on_tab_change(e) -> None:
            name = _tab_name(e.value)
            if name in valid_tabs:
                # 记录当前激活 tab：非激活 tab 的轮询会跳过，切回时自动恢复
                set_active_tab(name, tabs.client)
                _ensure_panel(name)
                ui.run_javascript(
                    f'localStorage.setItem("tg_signer_tab", {json.dumps(name)})'
                )

        tabs.on_value_change(_on_tab_change)

        # 页面加载后从 localStorage 恢复上次选中的 tab（带重试，等待 Quasar 渲染完成）
        # 注意 NiceGUI 元素 .id 是纯数字，DOM 中的 id 带 "c" 前缀
        _tab_ids = {
            "run": f"c{tab_run.id}",
            "combo": f"c{tab_combo.id}",
            "random": f"c{tab_random.id}",
            "leave": f"c{tab_leave.id}",
            "giveaway": f"c{tab_giveaway.id}",
        }
        ui.run_javascript(
            f"""
            (function() {{
                const map = {json.dumps(_tab_ids)};
                const stored = localStorage.getItem("tg_signer_tab");
                // 无记录/记录失效时兜底到「签到」；服务端 tabs.value 设值在部分
                // Quasar 版本下不生效，这里统一用点击保证选中态与面板一致
                const name = stored && Object.prototype.hasOwnProperty.call(map, stored) ? stored : "run";
                let tries = 0;
                const restore = () => {{
                    const active = document.querySelector('.main-tabs .q-tab--active');
                    if (name === "run" && active) return;  // 已有选中项则不打扰
                    const el = document.getElementById(map[name]);
                    if (el) el.click();
                    else if (tries++ < 30) setTimeout(restore, 100);
                }};
                restore();
            }})();
            """
        )

        # 除默认「签到」tab 外全部懒构建：首次切到对应 tab 才创建内容元素，
        # 大幅减少手机端首屏的元素数量与序列化传输量
        with ui.tab_panels(tabs).classes("w-full"):
            panel_run = ui.tab_panel(tab_run)
            panel_combo = ui.tab_panel(tab_combo)
            panel_random = ui.tab_panel(tab_random)
            panel_leave = ui.tab_panel(tab_leave)
            panel_giveaway = ui.tab_panel(tab_giveaway)

        runner: Optional[TaskRunnerBlock] = None

        def _build_run_panel() -> None:
            nonlocal runner
            with panel_run:
                runner = TaskRunnerBlock()
                refreshers.append(runner)

        def _build_combo_panel() -> None:
            with panel_combo:
                # 组合任务区块自带标题与说明，这里不再重复一段提示文案
                refreshers.append(combo_block(runner, state.workdir))

        def _build_random_panel() -> None:
            with panel_random:
                refreshers.append(random_chat_block(state.workdir))

        def _build_leave_panel() -> None:
            with panel_leave:
                refreshers.append(auto_leave_block(state.workdir))

        def _build_giveaway_panel() -> None:
            with panel_giveaway:
                refreshers.append(giveaway_block(state.workdir))

        def _ensure_configs() -> None:
            """配置管理对话框内容懒构建（仅首次）。"""
            nonlocal _configs_built
            if _configs_built:
                return
            _configs_built = True
            with configs_card:
                ui.label("签到配置管理").classes("text-lg font-semibold")
                build_configs_panel(refresh_all, refreshers)

        _panel_builders = {
            "run": _build_run_panel,
            "combo": _build_combo_panel,
            "random": _build_random_panel,
            "leave": _build_leave_panel,
            "giveaway": _build_giveaway_panel,
        }
        _panel_panels = {
            "run": panel_run,
            "combo": panel_combo,
            "random": panel_random,
            "leave": panel_leave,
            "giveaway": panel_giveaway,
        }
        _panel_titles = {
            "run": "签到",
            "combo": "组合任务",
            "random": "随机发言",
            "leave": "批量退频道",
            "giveaway": "自动抽奖",
        }
        _panel_built: set = set()

        def _ensure_panel(name: str) -> None:
            """首次激活 tab 时构建对应面板（幂等）。

            构建失败时回滚已创建的元素与刷新器，只在该面板内显示
            「加载失败 / 重试」，其它面板与首屏渲染不受影响。
            """
            if name in _panel_built:
                return
            builder = _panel_builders.get(name)
            if builder is None:
                return
            refresh_mark = len(refreshers)
            panel = _panel_panels[name]
            # 首次构建前面板为空；失败后再次进入（tab 切换/重试）时先清掉失败占位
            panel.clear()
            try:
                builder()
            except Exception:
                logger.exception("面板 %s 构建失败", name)
                del refreshers[refresh_mark:]
                panel.clear()
                show_panel_error(
                    panel, _panel_titles[name], lambda: _ensure_panel(name)
                )
                return
            _panel_built.add(name)

        # 默认 tab（run/签到）立即构建，保证首屏可用
        _ensure_panel("run")

        refresh_all()

        # 有任务正在执行的 tab 突出展示：运行状态登记在各面板模块里，
        # 这里按固定周期汇总后同步到主标签（不依赖面板是否构建、当前停在哪个 tab）
        _tab_elements = {
            "run": tab_run,
            "combo": tab_combo,
            "random": tab_random,
            "leave": tab_leave,
            "giveaway": tab_giveaway,
        }
        _tab_running_seen: dict = {}

        def _sync_running_tabs() -> None:
            try:
                running = running_tabs(state.workdir)
            except Exception:
                logger.exception("统计运行中的任务失败，跳过本轮 tab 高亮同步")
                return
            for name, tab in _tab_elements.items():
                want = name in running
                if _tab_running_seen.get(name) == want:
                    continue  # 状态未变化不动元素，避免每轮无效 update
                _tab_running_seen[name] = want
                if want:
                    tab.classes(add="tgs-tab-running")
                else:
                    tab.classes(remove="tgs-tab-running")

        ui.timer(2.0, _sync_running_tabs)
        _sync_running_tabs()

        # 当天签到未完成提醒：执行账号数不足 5 个且成功频道数不足 150 时，
        # 在「签到」tab 上常驻橙色高亮与「待签到」角标；达标后自动恢复。
        # 与运行态高亮共用同一轮询周期，不依赖当前停在哪个 tab
        _sign_pending_seen: dict[str, bool] = {}

        def _sync_sign_pending() -> None:
            try:
                accounts, success = today_sign_progress()
            except Exception:
                logger.exception("统计今日签到进度失败，跳过本轮 tab 提醒")
                return
            pending = (
                accounts < DAILY_SIGN_ACCOUNT_TARGET
                and success < DAILY_SIGN_SUCCESS_TARGET
            )
            if _sign_pending_seen.get("run") == pending:
                return  # 状态未变化不动元素，避免每轮无效 update
            _sign_pending_seen["run"] = pending
            if pending:
                tab_run.classes(add="tgs-tab-sign-pending")
            else:
                tab_run.classes(remove="tgs-tab-sign-pending")

        ui.timer(2.0, _sync_sign_pending)
        _sync_sign_pending()


def _resolve_auth_code(explicit: Optional[str]) -> str:
    """解析 WebUI 访问授权码：显式参数优先，其次 TG_SIGNER_GUI_AUTHCODE 环境变量，空白视为未配置。"""
    return (explicit or (os.environ.get(AUTH_CODE_ENV) or "")).strip()


def _check_auth_code(input_code: str, auth_code: str) -> tuple[bool, str]:
    """校验验证页输入的授权码，返回 (是否通过, 提示消息)；通过时消息为空串。"""
    code = (input_code or "").strip()
    if not code:
        return False, "请输入授权码"
    if code != auth_code:
        return False, "授权码错误，请重试"
    return True, ""


# —— 页面初始化科学上网检查 ——
# 所有任务功能（签到/抽奖等）都依赖能连上 Telegram，
# 页面初始化时通过 TG_PROXY（未配置则直连）对 Telegram DC 握手并发送一次
# 真实 RPC：只验证握手会在链路拥塞时误报「网络正常」（RPC 仍会超时）。
_NETWORK_CHECK_TIMEOUT = 8.0


def _render_store_banner(slot: ui.element) -> None:
    """存储层降级横幅：不可用或部分迁移失败时提示，可关闭。"""
    slot.clear()
    status = store_runtime.status()
    if status is not None and status.available and not status.degraded:
        return
    if status is None:
        message = "存储层未初始化，任务历史/提醒等继续使用旧文件路径，数据不会丢失。"
        background, border_color, icon_name = "#fdecea", "#f5c2c0", "error_outline"
    else:
        detail = status.detail or "无详情"
        message = (
            f"存储层已降级（{status.reason or '未知原因'}）：{detail}。"
            "相关数据继续使用旧文件路径，功能不受影响。"
        )
        background, border_color, icon_name = "#fff8e6", "#f0d9a8", "warning_amber"
    with slot:
        with (
            ui.row()
            .classes("w-full items-start no-wrap gap-2 px-3 py-2 tgs-net-banner")
            .style(
                f"background: {background}; border: 1px solid {border_color};"
                " border-radius: 12px;"
            )
        ):
            ui.icon(icon_name).classes("text-amber-600 mt-1")
            ui.label(message).classes("text-sm flex-1")
            ui.button(icon="close", on_click=lambda: slot.clear()).props(
                'flat round dense aria-label="关闭提示"'
            ).classes("tgs-banner-close").tooltip("关闭提示")


async def _probe_telegram_connectivity(slot: ui.element) -> None:
    """通过当前代理配置连一次 Telegram DC，失败时在头部下方显示页内提示条。

    不用顶层 ui.notify：常驻通知固定覆盖页面顶部，会遮住 77px 高的吸顶
    header 并拦截 tab 点击。改成插在 header 之后的普通块级元素，不参与
    悬浮层，关掉后立即释放空间。
    """
    dest = f"{TELEGRAM_DC_HOST}:{TELEGRAM_DC_PORT}"
    logger.info("网络自检开始（目标 %s，超时 %.0f 秒）", dest, _NETWORK_CHECK_TIMEOUT)
    ok, detail = await probe_telegram_connectivity(_NETWORK_CHECK_TIMEOUT)
    if not ok:
        logger.warning("网络自检失败：%s", detail)
        slot.clear()
        with slot:
            with (
                ui.row()
                .classes("w-full items-start no-wrap gap-2 px-3 py-2 tgs-net-banner")
                .style(
                    "background: #fff8e6; border: 1px solid #f0d9a8;"
                    " border-radius: 12px;"
                )
            ):
                ui.icon("wifi_off").classes("text-amber-600 mt-1")
                ui.label(
                    f"科学上网不可用：{detail}（TCP 握手或 Telegram RPC 往返未"
                    "在限定时间内成功）。所有任务功能都无法正常使用，请检查代理/"
                    "VPN 后刷新页面重试。"
                ).classes("text-sm flex-1")
                ui.button(icon="close", on_click=lambda: slot.clear()).props(
                    'flat round dense aria-label="关闭提示"'
                ).classes("tgs-banner-close").tooltip("关闭提示")
        return
    logger.info("网络自检通过：可连上 Telegram（%s，%s）", dest, detail)


def _auth_gate(container, auth_code: str, on_success: Callable[[], None]) -> None:
    with container:
        ui.label("TG Signer Web 控制台").classes(
            "text-2xl font-semibold tracking-wide mb-2 tgs-auth-title"
        )
        ui.label("已启用访问控制，请输入 Auth Code 继续使用 Web 控制台。").classes(
            "text-gray-600 tgs-auth-sub"
        )
        with ui.column().classes("w-full items-center"):
            with ui.card().classes("w-full max-w-xl shadow-md tgs-auth-card"):
                ui.label("Auth Code 验证").classes("text-lg font-semibold")
                ui.label("检测到auth_code环境变量已配置，首次访问需验证。").classes(
                    "text-sm text-gray-500"
                )
                code_input = ui.input(
                    label="Auth Code",
                    placeholder="请输入授权码",
                    password=True,
                    password_toggle_button=True,
                ).classes("w-full")
                status = ui.label("").classes("text-sm text-negative")

                def verify() -> None:
                    code = (code_input.value or "").strip()
                    ok, message = _check_auth_code(code, auth_code)
                    if not ok:
                        if code:
                            status.text = message
                            status.update()
                            code_input.set_value("")
                        ui.notify(message, type="warning" if not code else "negative")
                        return
                    app.storage.user[AUTH_STORAGE_KEY] = auth_code
                    ui.notify("认证成功", type="positive")
                    container.clear()
                    on_success()

                ui.button("验证并进入", color="primary", on_click=verify).classes(
                    "w-full mt-2"
                )


def build_ui(auth_code: str = None) -> None:
    # 固定浅色模式：NiceGUI 默认跟随系统主题，系统深色时页面会整体变黑
    ui.dark_mode(False)
    # 整页灰底渐变，卡片区域白色
    ui.add_head_html(
        """
        <style>
            body {
                background: linear-gradient(180deg, #eef1f5 0%, #e3e7ee 100%) fixed !important;
            }
            .q-layout, .q-page, .q-page-container, .nicegui-content {
                background: transparent !important;
            }
            .q-card {
                background: #ffffff;
                border-radius: 12px;
                box-shadow: 0 1px 4px rgba(0, 0, 0, 0.08);
            }
            /* 弹窗右上角悬浮关闭按钮（移动端友好），不占布局空间 */
            .dialog-close-fab {
                position: absolute !important;
                top: 6px !important;
                right: 6px !important;
                z-index: 30;
                min-width: 40px !important;
                min-height: 40px !important;
                color: #666 !important;
                background: rgba(0, 0, 0, 0.05) !important;
                border-radius: 50% !important;
            }
            /* 日志弹窗全屏态：卡片撑满视口，日志区占满剩余高度（标题/过滤/按钮行保持原样） */
            .tgs-log-fullscreen {
                width: 96vw !important;
                max-width: 96vw !important;
                height: 92vh !important;
                max-height: 92vh !important;
                display: flex !important;
                flex-direction: column;
            }
            .tgs-log-fullscreen > * { flex-shrink: 0; }
            /* 日志整段渲染：保留换行与等宽字体，去掉 pre 默认外边距 */
            .tgs-log-pre {
                margin: 0;
                font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
                font-size: 13px;
                line-height: 1.5;
                /* 保留缩进的换行与空格，超长行自动折行，避免手机端横向滚动 */
                white-space: pre-wrap;
                overflow-wrap: anywhere;
            }
            .tgs-log-fullscreen .tgs-log-area {
                flex: 1 1 auto !important;
                min-height: 0;
                height: auto !important;
                max-height: none !important;
            }
            /* 页面内嵌日志区（自动抽奖共用日志）全屏态：fixed 铺满视口 */
            .tgs-page-log-fullscreen {
                position: fixed !important;
                inset: 12px !important;
                width: calc(100vw - 24px) !important;
                height: calc(100vh - 24px) !important;
                max-height: none !important;
                z-index: 9000;
                background: #ffffff;
                border: 1px solid #e5e7eb;
                border-radius: 12px;
                box-shadow: 0 4px 24px rgba(0, 0, 0, 0.18);
                padding: 8px;
            }
            /* 弹窗内的日志区全屏态：移动端 `.q-dialog .tgs-log-area` 有 42dvh
               限高，优先级高于 `.tgs-page-log-fullscreen`，此处用更高优先级覆盖，
               否则弹窗里的日志全屏后仍被截断 */
            .q-dialog .tgs-log-area.tgs-page-log-fullscreen {
                width: calc(100vw - 24px) !important;
                height: calc(100vh - 24px) !important;
                max-height: none !important;
            }
            /* 退出全屏悬浮按钮：默认隐藏，全屏时显示在视口右上角 */
            .tgs-log-exit-full { display: none !important; }
            .tgs-log-exit-full.tgs-log-exit-visible {
                display: inline-flex !important;
                position: fixed;
                top: 16px;
                right: 16px;
                z-index: 9001;
            }
            /* 全局通知消息回到页面最顶部（最早的摆放位置）：默认底部弹出会遮挡
               弹窗底部的「确定」按钮；贴顶弹出不压任何操作栏，点右上角 × 即可关闭 */
            .q-notifications__list--bottom {
                top: 8px !important;
                bottom: auto !important;
            }
            /* 提示条关闭按钮：默认「关闭」文字在绿色底上对比度很低，改成灰色 ×
               并加浅色胶囊底，一眼就能看到关闭入口；文案由调用方传入 "×" */
            .q-notification__actions .q-btn {
                color: #374151 !important;
                background: rgba(255, 255, 255, 0.92) !important;
                border-radius: 999px !important;
                min-width: 28px !important;
                min-height: 28px !important;
                padding: 0 8px !important;
                font-size: 18px !important;
                font-weight: 700 !important;
                line-height: 1 !important;
            }
            /* 弹窗整卡限高可滚动：桌面端内容超高的弹窗（如签到配置管理里的
               JSON 编辑器）会溢出视口且无法滚动，统一限高在视口内并允许滚动；
               移动端媒体查询里有更细的规则（宽度/内边距/安全区），此处不重复 */
            .q-dialog__inner {
                max-height: 100dvh;
            }
            .q-dialog .q-card {
                max-height: calc(100dvh - 32px);
                overflow-y: auto;
                -webkit-overflow-scrolling: touch;
            }
            /* 上面的限高与滚动选择器会连带命中弹窗里嵌套的子卡片
               （如用户信息里的账户管理卡）：子卡片各自限高并长出第二个滚动条，
               最后一张账户卡片被裁在子卡片可视区外，整卡滚到底也看不到。
               子卡片改成随内容撑高、不裁切，滚动只由最外层弹窗卡承担 */
            .q-dialog .q-card .q-card {
                max-height: none !important;
                overflow: visible !important;
            }
            /* 退频道任务明细弹窗：卡片顶部内边距改由标题承担，吸顶操作条
               才能贴住弹窗顶边；否则滚动时卡片内边距区域会透出已滚过的频道行。
               操作条下方才是滚动列表，标题与「退出所选」始终停在弹窗顶部 */
            .q-dialog .q-card.tgs-detail-card { padding-top: 0 !important; }
            .tgs-detail-title { padding-top: 1.5rem; }
            .tgs-detail-topbar {
                position: sticky;
                top: 0;
                z-index: 6;
                padding: 4px 0;
                background: #ffffff;
                border-bottom: 1px solid rgba(0, 0, 0, 0.06);
            }
            /* 内含 tab 面板的弹窗（如签到配置管理）：卡片 flex 列布局并让
               tab 面板占据剩余高度，内部 .q-panel.scroll 才能在限高内滚动。
               否则面板高度会被内容撑开（数千 px），外层卡片滚不动 */
            .tgs-dialog-flex {
                display: flex;
                flex-direction: column;
            }
            .tgs-dialog-flex .q-tab-panels {
                flex: 1 1 auto;
                min-height: 0;
            }
            /* 五个 tab 顶部操作行共用：统一上下留白，保证各页按钮区域高度一致 */
            .tgs-tab-actions {
                margin-top: 4px;
                margin-bottom: 8px;
            }
            /* 更新日志弹窗：Markdown 的 h3/列表默认字号偏大，压到正文层级，
               移动端一屏能看到更多版本 */
            .tgs-changelog h3 {
                font-size: 0.95rem;
                font-weight: 600;
                line-height: 1.4;
                margin: 10px 0 4px;
            }
            .tgs-changelog ul {
                margin: 0 0 4px;
                padding-left: 1.25rem;
            }
            .tgs-changelog li {
                font-size: 0.85rem;
                line-height: 1.5;
                margin: 2px 0;
            }
            /* 该 tab 有任务正在执行：主色加粗 + 底部通栏高亮条。
               高亮条与选中态的胶囊底色是两种不同标记，且选中 tab 也保留高亮条，
               这样停在运行中的 tab 上时仍能看出它正在执行 */
            .main-tabs .q-tab.tgs-tab-running {
                box-shadow: inset 0 -3px 0 0 var(--tgs-brand-strong);
            }
            .main-tabs .q-tab.tgs-tab-running .q-tab__label {
                color: var(--tgs-brand-strong) !important;
                font-weight: 700;
            }
            /* 当天签到未达标（执行账号数 < 5 且成功频道数 < 150）：深橙高亮 +
               右上角小圆点；达标后脚本移除该类自动恢复普通样式。
               用圆点替代 9px「待签到」文字，避免小字与 tab 标签互相挤压 */
            .main-tabs .q-tab.tgs-tab-sign-pending {
                position: relative;
                box-shadow: inset 0 -3px 0 0 #c2410c;
            }
            .main-tabs .q-tab.tgs-tab-sign-pending .q-tab__label {
                color: #c2410c !important;
                font-weight: 700;
            }
            .main-tabs .q-tab.tgs-tab-sign-pending::after {
                content: "";
                position: absolute;
                top: 8px;
                right: 10px;
                width: 6px;
                height: 6px;
                border-radius: 50%;
                background: #f97316;
                box-shadow: 0 0 0 2px #ffffff;
                pointer-events: none;
            }
            /* 选中态：沿用浅色胶囊底，只把底色加深一档（--tgs-brand-tint），
               原来那层 #e9f1fd 在白底上几乎看不出选中；文字仍用品牌主色加粗。
               选中的 tab 若有任务在跑，底部通栏高亮条照常保留，两者不互相遮挡 */
            .main-tabs .q-tab.q-tab--active,
            .main-tabs .q-tab.q-tab--active:hover,
            .main-tabs .q-tab.q-tab--active:focus {
                background: var(--tgs-brand-tint) !important;
            }
            .main-tabs .q-tab.q-tab--active .q-tab__label {
                color: var(--tgs-brand-strong) !important;
                font-weight: 700;
            }
            /* 卡片字段「查看全文」弹层：与全站卡片同一套变量与圆角，
               移动端为底部抽屉，桌面端为居中弹窗 */
            .tgs-field-one .tgs-field-v[data-more] {
                cursor: pointer;
                text-decoration: underline dotted var(--tgs-line-strong, #cbd5e1);
                text-underline-offset: 3px;
            }
            /* 未发满计划条数的「已发送」：红字加下划线，点击查看提前结束原因 */
            .tgs-field-v[data-reason] {
                color: #dc2626;
                font-weight: 600;
                text-decoration: underline;
                text-underline-offset: 3px;
                cursor: pointer;
            }
            .tgs-field-mask {
                position: fixed;
                inset: 0;
                z-index: 99999;
                display: flex;
                align-items: center;
                justify-content: center;
                padding: 24px;
                background: rgba(15, 23, 42, 0.45);
                opacity: 0;
                transition: opacity 0.16s ease;
            }
            .tgs-field-mask.is-open { opacity: 1; }
            .tgs-field-box {
                position: relative;
                width: min(92vw, 440px);
                max-height: 70vh;
                overflow: auto;
                padding: 16px;
                border-radius: var(--tgs-radius, 12px);
                background: var(--tgs-surface, #ffffff);
                color: var(--tgs-text, #374151);
                box-shadow: 0 16px 40px rgba(15, 23, 42, 0.24);
            }
            .tgs-field-close {
                position: absolute;
                top: 4px;
                right: 4px;
                width: 40px;
                height: 40px;
                border: 0;
                border-radius: 50%;
                background: transparent;
                color: var(--tgs-text-3, #6b7280);
                font-size: 22px;
                line-height: 1;
                cursor: pointer;
            }
            .tgs-field-close:hover { background: rgba(15, 23, 42, 0.06); }
            .tgs-field-text {
                padding-right: 28px;
                font-size: 14px;
                line-height: 1.6;
                white-space: pre-wrap;
                overflow-wrap: anywhere;
            }
            /* 配置弹窗：桌面端用树形编辑器，移动端改显只读预览 */
            .tgs-config-preview { display: none; }
            /* 子任务明细：状态用胶囊标色，频道名最多两行，失败原因单独一行灰字 */
            .tgs-detail-row {
                padding: 4px 2px;
                border-bottom: 1px dashed var(--tgs-line, #e5e7eb);
            }
            .tgs-detail-row:last-child { border-bottom: 0; }
            .tgs-detail-check {
                min-width: 44px;
                min-height: 44px;
                align-items: center;
                justify-content: center;
            }
            .tgs-detail-main {
                display: -webkit-box;
                -webkit-line-clamp: 2;
                -webkit-box-orient: vertical;
                overflow: hidden;
                overflow-wrap: anywhere;
            }
            .tgs-detail-note {
                margin-top: 2px;
                overflow-wrap: anywhere;
            }
            @media (max-width: 640px) {
                .tgs-field-mask {
                    align-items: flex-end;
                    padding: 0;
                }
                .tgs-field-box {
                    width: 100%;
                    max-height: 70dvh;
                    padding: 20px 16px calc(20px + env(safe-area-inset-bottom));
                    border-radius: 16px 16px 0 0;
                }
                /* 配置管理：移动端隐藏树形编辑器，改显只读 JSON 预览；
                   编辑走「文本编辑」全屏文本域 */
                .tgs-config-preview {
                    display: block;
                    max-height: 30dvh;
                    margin: 4px 0;
                    padding: 8px;
                    overflow: auto;
                    border: 1px solid var(--tgs-line, #e5e7eb);
                    border-radius: 10px;
                    font-size: 11px;
                    line-height: 1.5;
                }
                .q-dialog .jsoneditor { display: none !important; }
                .tgs-json-editor { display: none !important; }
                .q-dialog .tgs-dialog-flex { max-height: 92dvh; }
                .tgs-json-edit-card { height: 100dvh; }
                .tgs-json-textarea { flex: 1 1 auto; min-height: 0; }
                .tgs-json-textarea textarea {
                    min-height: 55dvh;
                    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
                    font-size: 12px;
                    line-height: 1.5;
                }
            }
            /* 桌面端（>640px）：所有列表最右的「操作」列固定在右侧（粘性列），
               横向滚动时始终可见。移动端表格整体隐藏改用卡片列表，无需生效；
               th/td 均需不透明底色，否则横向滚动时下层单元格内容会透出来，
               左侧投影用于提示该列右侧还有被遮挡的内容 */
            @media (min-width: 641px) {
                .tgs-desktop-table th.col-actions,
                .tgs-desktop-table td.col-actions {
                    position: sticky;
                    right: 0;
                    z-index: 1;
                    background: #ffffff;
                    box-shadow: -6px 0 6px -6px rgba(0, 0, 0, 0.25);
                }
            }
        </style>
        """
    )
    # 移动端竖屏适配（红米 K80 等宽度 <=640px 的设备）；所有规则限定在媒体查询内，
    # 桌面端（>640px）布局与间距完全不变。
    ui.add_head_html(
        """
        <style>
            /* 桌面端：隐藏移动端卡片列表（<=640px 时才显示）。
               注意类名不可用 mobile-only/desktop-only——那是 Quasar 框架自带、
               按 body.mobile/body.desktop 设备类（而非视口宽度）生效的可见性类 */
            .tgs-mobile-cards { display: none !important; }
            @media (max-width: 640px) {
                .nicegui-content { padding: 8px !important; }
                /* 触控目标：移动端按钮统一至少 40px 高（Quasar dense 默认 32~36px，
                   低于可点面积建议值），纯图标按钮同时补足宽度 */
                .q-btn { min-height: 40px !important; }
                .q-btn--round { min-width: 40px !important; }
                /* 输入框字号提升到 16px：低于 16px 时 iOS Safari 聚焦会自动放大整页 */
                .q-field__native,
                .q-field__input { font-size: 16px !important; }
                /* 移动端排版压缩：说明文字与页面标题各缩一档，区块间距收紧 */
                .nicegui-content .text-sm {
                    font-size: 12.5px;
                    line-height: 1.5;
                }
                .nicegui-content .text-lg { font-size: 17px; line-height: 1.4; }
                .q-dialog .text-lg { font-size: 17px; }
                .nicegui-content .gap-3 { gap: 8px !important; }
                /* 弹窗内各区块间距由 16px 收到 10px，一屏能看到更多设置项 */
                .q-dialog .q-card { gap: 10px; }
                /* 弹窗里嵌套的卡片去掉阴影与内边距，直接铺在弹窗白底上 */
                .q-dialog .tgs-log-card,
                .q-dialog .tgs-account-card {
                    box-shadow: none !important;
                    background: transparent !important;
                    border: 0 !important;
                    padding: 0 !important;
                }
                /* 顶部与区块内说明重复，移动端隐藏 tab 级提示，省出首屏空间 */
                .tgs-tab-intro { display: none !important; }
                /* 子任务明细行：移动端允许换行，长群名/ID 不再横向截断 */
                .tgs-detail-line {
                    white-space: pre-wrap !important;
                    overflow-wrap: anywhere;
                    line-height: 1.4;
                }
                /* 日志控件全部整行铺开，输入框与级别按钮不再挤在一起 */
                .tgs-log-controls {
                    display: grid !important;
                    grid-template-columns: minmax(0, 1fr);
                    gap: 6px !important;
                    align-items: stretch;
                }
                .tgs-log-controls > * { width: 100% !important; min-width: 0 !important; }
                .tgs-log-controls .q-btn-group { width: 100%; }
                .tgs-log-controls .q-btn-group > .q-btn {
                    flex: 1 1 0;
                    padding: 0 2px;
                    font-size: 12px;
                }
                /* 日志弹窗内日志区随视口收缩，让操作按钮尽量留在首屏 */
                .q-dialog .tgs-log-area { max-height: 42dvh !important; }
                /* 账户卡片首行不换行：名称可省略，图标按钮固定在右侧 */
                .account-card-head { gap: 2px; }
                .account-card-head .q-toggle { flex: 1 1 auto; min-width: 0; }
                .account-card-head .q-toggle__label {
                    overflow: hidden;
                    text-overflow: ellipsis;
                    white-space: nowrap;
                }
                .account-card-head > .q-btn { flex: 0 0 auto; }
                .accounts-grid .q-btn {
                    min-width: 36px;
                    min-height: 36px;
                    padding: 3px;
                }
                .accounts-grid > div { padding: 6px 8px !important; gap: 2px !important; }
                /* 移动端：隐藏横滑宽表，改显纵向卡片列表 */
                .tgs-desktop-table { display: none !important; }
                .tgs-mobile-cards { display: flex !important; }
                /* 卡片式列表统一样式：信息竖排、按钮大而易点 */
                .mobile-list-card { gap: 3px; padding: 10px 12px; }
                .mobile-list-card .q-card__section { padding: 0; }
                .mobile-card-actions { gap: 6px; }
                .mobile-card-actions .q-btn { flex: 1 1 0; min-width: 0; }
                /* 卡片字段网格：短字段两列并排、长字段整行，标签定宽供上下对齐 */
                .tgs-fields {
                    display: grid;
                    width: 100%;
                    grid-template-columns: repeat(2, minmax(0, 1fr));
                    column-gap: 12px;
                    row-gap: 1px;
                }
                .tgs-field {
                    display: flex;
                    align-items: flex-start;
                    gap: 6px;
                    min-width: 0;
                    font-size: 12px;
                    line-height: 1.45;
                }
                .tgs-field-full { grid-column: 1 / -1; }
                .tgs-field-k { flex: 0 0 52px; color: #6b7280; }
                .tgs-field-v {
                    flex: 1 1 auto;
                    min-width: 0;
                    color: #374151;
                    overflow-wrap: anywhere;
                }
                .tgs-field-pre { white-space: pre-line; }
                /* 账号/监控对象等长列表：单行省略，超出行宽以省略号收尾，
                   悬停 title、点击弹层查看完整内容（文本本身已带「N 个：」数量） */
                .tgs-field-one { align-items: center; }
                .tgs-field-one .tgs-field-v {
                    white-space: nowrap;
                    overflow: hidden;
                    text-overflow: ellipsis;
                    cursor: pointer;
                }
                .mobile-card-actions { margin-top: 2px; }
                /* 顶部主标签：恢复旧版密度，单行满宽贴顶。
                   去掉圆角容器/阴影/内边距，tab 与右侧铃铛/菜单之间留 8px 间隙 */
                .tgs-header-version { display: none; }
                /* 提高一级选择器权重，保证与 theme.py 的同类规则冲突时样式稳定：
                   内容区左右各 12px 内边距，头部用等量负边距 + 2×12px 宽度
                   正好铺满视口（不再多出 4px 造成横向滚动） */
                .nicegui-content > .tgs-header-row {
                    margin: -12px -12px 0 !important;
                    width: calc(100% + 24px) !important;
                    padding: 4px 8px 6px !important;
                    gap: 8px !important;
                    background: rgba(246, 248, 252, 0.92);
                    border-bottom: 1px solid rgba(227, 232, 240, 0.8);
                }
                /* 铃铛/菜单保持 44×44 命中区，图标本身仍用小尺寸视觉 */
                .tgs-header-actions .q-btn {
                    min-width: 44px !important;
                    min-height: 44px !important;
                    padding: 0 !important;
                }
                /* 网络自检提示条的关闭按钮：视觉小图标，命中区仍是 44×44 */
                .tgs-banner-close {
                    min-width: 44px !important;
                    min-height: 44px !important;
                }
                .main-tabs {
                    background: transparent !important;
                    border: 0 !important;
                    border-radius: 0 !important;
                    box-shadow: none !important;
                    padding: 0 !important;
                    min-height: 44px !important;
                    overflow: visible !important;
                }
                .main-tabs .q-tabs__content { width: 100%; }
                .main-tabs .q-tab {
                    min-height: 44px !important;
                    padding: 0 !important;
                    border-radius: 10px !important;
                }
                /* 选中态底色由全局样式块统一定义，此处不重复 */
                /* 浏览器会把 0 宽度的 .q-focus-helper 当作可聚焦元素画出描边，
                   安卓上表现为标签左侧的空心小方块；直接移除该元素，并禁用
                   点击高亮/伪元素内容，保证 tab 内不再出现任何方框 */
                .main-tabs .q-focus-helper { display: none !important; }
                .main-tabs .q-tab,
                .main-tabs .q-tab * {
                    outline: none !important;
                    -webkit-tap-highlight-color: transparent !important;
                }
                .main-tabs .q-tab__label::before,
                .main-tabs .q-tab__label::after { content: none !important; }
                /* tab 文字由页面脚本按断点改写为两字短名（data-full 保存全名），
                   五个 tab 一屏放下；360px 下 13px 保证「退频道」不溢出 */
                .main-tabs .q-tab .q-tab__label { font-size: 13px; }
                /* 随机发言新增任务弹窗：字段标签放大一档并加深，避免标签明显
                   比 16px 的输入值小一截；只作用于该弹窗，不影响其它表单 */
                .tgs-rc-form .q-field__label { font-size: 15px; }
                .tgs-rc-form .q-field:not(.q-field--focused) .q-field__label {
                    color: var(--tgs-text-2);
                }
                /* 弹窗：利用几乎全部宽度，高度限制在可视区内（dvh 适配地址栏伸缩），
                   整卡可滚动，并预留底部手势条安全区 */
                .q-dialog__inner { padding: 8px; }
                .q-dialog .q-card {
                    width: 100%;
                    max-width: 100% !important;
                    max-height: calc(100dvh - 16px);
                    overflow-y: auto;
                    -webkit-overflow-scrolling: touch;
                    border-radius: 10px;
                    padding-bottom: calc(12px + env(safe-area-inset-bottom));
                }
                /* 长弹窗的底部操作栏：内容随整卡滚动，按钮吸底始终可见可点。
                   padding-bottom 交给底栏统一处理（含手势条安全区），
                   底栏位于文档流末尾，滚到底时不会压住最后一行内容 */
                .q-dialog .q-card.tgs-dialog-card { padding-bottom: 0; }
                /* 明细弹窗标题承担卡片顶部留白（卡片本身 padding-top 已归零） */
                .tgs-detail-title { padding-top: 1.125rem; }
                /* 明细弹窗筛选行：搜索框独占一行，账号/类型下拉等分第二行 */
                .tgs-detail-filters > * {
                    flex: 1 1 0 !important;
                    min-width: 0 !important;
                }
                .tgs-detail-filters > :first-child {
                    flex: 1 1 100% !important;
                }
                .tgs-dialog-footer {
                    position: sticky;
                    bottom: 0;
                    z-index: 6;
                    width: calc(100% + 32px);
                    margin: 0 -16px;
                    padding: 10px 16px calc(10px + env(safe-area-inset-bottom));
                    background: #fff;
                    border-top: 1px solid rgba(0, 0, 0, 0.08);
                    box-shadow: 0 -4px 10px rgba(0, 0, 0, 0.04);
                }
                /* 窄屏下两个按钮等分宽度，高度仍由 .q-btn 的 min-height: 40px 保证 */
                .tgs-dialog-footer .q-btn { flex: 1 1 0; min-width: 0; }
                /* 用户信息弹窗：账户卡片由 3 列改为单列，避免窄列里文字竖排 */
                .accounts-grid {
                    grid-template-columns: minmax(0, 1fr) !important;
                }
                /* 账户管理顶部操作：窄屏 2×2 网格，避免三个按钮挤出标题行 */
                .tgs-account-actions {
                    display: grid !important;
                    width: 100%;
                    grid-template-columns: 1fr 1fr;
                    gap: 6px !important;
                }
                .tgs-account-actions .q-btn {
                    width: 100%;
                    min-width: 0 !important;
                    padding: 0 4px !important;
                    font-size: 0.75rem;
                }
                /* 设置弹窗：说明文字最多两行，完整内容走 title，压缩首屏高度 */
                .tgs-settings-card .text-xs.text-gray-500 {
                    display: -webkit-box;
                    -webkit-line-clamp: 2;
                    -webkit-box-orient: vertical;
                    overflow: hidden;
                    font-size: 11px;
                    line-height: 1.35;
                }
                /* 抽奖新增表单：两列网格在手机上改单列，开关与输入不再互相错位 */
                .tgs-form-grid {
                    grid-template-columns: minmax(0, 1fr) !important;
                }
                .tgs-channel-pick-row { flex-wrap: wrap !important; }
                .tgs-channel-pick-row > * {
                    width: 100% !important;
                    min-width: 0 !important;
                }
                .tgs-channel-pick-row .q-btn-group { width: 100%; }
                /* 运行状态一行最多两行，避免任务名/账号把首屏顶下去 */
                .tgs-run-status {
                    display: -webkit-box;
                    -webkit-line-clamp: 2;
                    -webkit-box-orient: vertical;
                    overflow: hidden;
                    overflow-wrap: anywhere;
                }
                /* 签到实时日志区压缩高度，把屏幕优先让给任务历史表格 */
                .sign-log-area { max-height: 220px !important; }
                /* 页面内嵌日志区全屏态在移动端解除 sign-log-area 等限高（本查询内规则
                   源码顺序在后，可覆盖第一段样式块中的同权重规则） */
                .tgs-page-log-fullscreen {
                    width: calc(100vw - 24px) !important;
                    height: calc(100vh - 24px) !important;
                    max-height: none !important;
                }
                /* 批量退频道工具栏：天数框收窄，争取与两个复选项排在同一行 */
                .leave-days { width: 104px; min-width: 104px; }
                /* 表格底部分页栏字号略缩，避免拥挤 */
                .q-table__bottom { font-size: 13px; }
                /* 任务进度弹窗（tgs-log-fullscreen）：移动端铺满几乎整个视口 */
                .tgs-log-fullscreen {
                    width: calc(100vw - 16px) !important;
                    height: calc(100dvh - 16px) !important;
                }
                /* 进度内容行移动端允许换行，长参数名/任务名不挤压值区 */
                .tgs-prog-head-row,
                .tgs-prog-sub-row { flex-wrap: wrap; row-gap: 2px; }
                .tgs-prog-sub-row .tgs-prog-sub-title {
                    flex: 1 1 0;
                    min-width: 0;
                    overflow-wrap: anywhere;
                }
                /* 参数行改为上下两行：参数名占整行，值换行展示 */
                .tgs-prog-param-row { flex-wrap: wrap; }
                .tgs-prog-param-row .tgs-prog-param-label {
                    flex: 0 0 100%;
                    min-width: 0;
                    max-width: none;
                }
                .tgs-prog-param-row .tgs-prog-param-value { flex: 1 1 100%; }
            }
        </style>
        """
    )
    # 设计语言单独成文件，消息中心 / 组合进度等独立页面复用同一份
    ui.add_head_html(MOBILE_DESIGN_CSS)
    # 备忘录表格样式与拖拽脚本：只在主控台使用，独立注入避免进全站样式
    ui.add_head_html(MEMO_SHEET_CSS)
    ui.page_title("TG Signer Web 控制台")
    root = ui.column().classes("w-full gap-3")

    def render_dashboard() -> None:
        root.clear()
        _build_dashboard(root)

    auth_code = _resolve_auth_code(auth_code)
    if not auth_code:
        render_dashboard()
        return

    if app.storage.user.get(AUTH_STORAGE_KEY) == auth_code:
        render_dashboard()
        return

    root.clear()
    _auth_gate(root, auth_code, render_dashboard)


# NiceGUI 每个浏览器会话会在 .nicegui/ 下生成一个 storage-user-*.json，
# 长期运行会无限累积，启动时清理超过保留期的旧会话文件。
_NICEGUI_STORAGE_DIR = Path(".nicegui")
_SESSION_CLEANUP_DAYS = 30


def cleanup_stale_sessions(max_age_days: int = _SESSION_CLEANUP_DAYS) -> int:
    """删除超过 max_age_days 未更新的 NiceGUI 会话缓存文件，返回删除数量。"""
    if not _NICEGUI_STORAGE_DIR.is_dir():
        return 0
    cutoff = time.time() - max_age_days * 86400
    removed = 0
    for f in _NICEGUI_STORAGE_DIR.glob("storage-user-*.json"):
        try:
            if f.stat().st_mtime < cutoff:
                f.unlink()
                removed += 1
        except OSError:
            continue
    return removed


def _load_or_create_storage_secret() -> str:
    """读取或生成固定的 storage secret，保证服务重启后浏览器会话存储（记住的 tab、访问码）不失效。"""
    secret_file = _NICEGUI_STORAGE_DIR / "storage_secret.txt"
    try:
        if secret_file.is_file():
            secret = secret_file.read_text(encoding="utf-8").strip()
            if secret:
                return secret
        _NICEGUI_STORAGE_DIR.mkdir(parents=True, exist_ok=True)
        secret = os.urandom(16).hex()
        atomic_write_text(secret_file, secret)
        return secret
    except OSError:
        return os.urandom(16).hex()


def _install_loop_exception_handler() -> None:
    """给运行中的事件循环安装兜底异常处理器。

    pyrogram 的 Session.restart() 在会话断线重连时若撞上已关闭的 sqlite 存储，
    会产生「Task exception was never retrieved」级噪音堆栈
    （Cannot operate on a closed database / Client has not been started yet 等），
    这类异常无法在调用侧捕获，属于关闭/重连竞态的良性残留，降级为 debug 日志。
    """
    loop = asyncio.get_running_loop()
    default_handler = loop.get_exception_handler()

    def _handler(loop: asyncio.AbstractEventLoop, context: dict) -> None:
        exc = context.get("exception")
        if isinstance(exc, sqlite3.ProgrammingError) and "closed database" in str(exc):
            logger.debug("忽略会话重连竞态异常（已关闭数据库）: %s", exc)
            return
        # 未检索任务异常的上下文键是 future（部分场景为 task），取任务对象的字符串做来源判断
        task_obj = context.get("future") or context.get("task")
        if (
            isinstance(exc, (ConnectionError, TimeoutError))
            and "pyrogram" in str(task_obj).lower()
        ):
            logger.debug("忽略 pyrogram 会话重连网络异常: %s", exc)
            return
        if default_handler is not None:
            default_handler(loop, context)
        else:
            loop.default_exception_handler(context)

    loop.set_exception_handler(_handler)


class _EarlyDisconnectGuard:
    """吞掉 engineio 在客户端提前断开时抛出的 ``KeyError('REQUEST_METHOD')``。

    engineio 的 ASGI ``translate_request`` 只有首个事件是 ``http.request`` /
    ``websocket.connect`` 时才构造 environ；手机切网、页面刷新、socket.io 轮询
    被取消时 ``receive()`` 直接拿到 ``http.disconnect``，于是返回空字典，随后
    ``handle_request`` 取 ``environ['REQUEST_METHOD']`` 抛 KeyError。此时客户端
    已经离开，没有任何可发送的响应；不拦截只会让 uvicorn 每次断开都打印整段
    异常堆栈。这里仅忽略该特定异常，其余异常照常抛出。
    """

    def __init__(self, asgi_app: Callable) -> None:
        self._app = asgi_app

    async def __call__(self, scope, receive, send) -> None:
        try:
            await self._app(scope, receive, send)
        except KeyError as exc:
            if exc.args != ("REQUEST_METHOD",) or scope.get("type") not in (
                "http",
                "websocket",
            ):
                raise


def main(host: str = None, port: int = None, storage_secret: str = None) -> None:
    # WebUI 主进程此前没有配置 logging，告警/异常只走 logging.lastResort：
    # 没有时间/级别前缀，也不写日志文件（关掉终端即丢失）。这里把
    # tg_signer.* 模块日志统一到控制台与 logs/tg-signer.log。
    configure_logger(
        name="tg_signer",
        log_level=os.environ.get("TG_SIGNER_LOG_LEVEL", "INFO"),
        log_dir=LOG_DIR,
        log_file=DEFAULT_LOG_FILE,
    )
    io_guard.install_from_env()

    removed = cleanup_stale_sessions()
    if removed:
        print(
            f"已清理 {removed} 个过期会话缓存文件（保留 {_SESSION_CLEANUP_DAYS} 天内）"
        )

    # 上次 WebUI 退出（崩溃/关终端/被系统杀后台）时 Linux 上的任务子进程不会
    # 跟着结束：它们继续扫描 Telegram 并长期占着 session 文件，界面上一没有
    # 任务就跑出「session 数据库被其他进程占用」。启动时先把这些残留进程回收。
    try:
        from tg_signer import procs

        reaped = procs.reap_orphan_task_processes(state.workdir)
        if reaped:
            print(
                f"已结束 {len(reaped)} 个上次未退出的任务进程，"
                "释放被占用的 session 文件"
            )
    except Exception:
        logging.getLogger(__name__).debug("回收残留任务进程失败", exc_info=True)

    # 存储层只在 ui.run 之前打开/迁移一次；失败降级为旧文件路径，UI 继续可用
    store = store_runtime.open_at_startup(state.workdir)
    attach_store(store)
    attach_combo_store(store)
    # 设置与账号状态同样在启动窗口读入内存，运行/排队面板不再逐次读文件
    state_cache.attach_store(store)
    # 用户信息（账号 me.json / latest_chats.json）也在启动窗口预热一次：
    # 首个页面请求的未读徽标与抽奖 tab 频道名映射都要读它，冷解析 200 个账号
    # 约 1.5-2.4 秒，落在事件循环上会表现为首屏冻结
    preload_user_infos(state.workdir)

    @app.on_startup
    async def _setup_loop_handler() -> None:
        _install_loop_exception_handler()
        io_guard.start_lag_monitor_from_env()
        # 常驻卡顿抓栈：事件循环停顿超过 1 秒就把全部线程栈追加到 logs 下，
        # 用于定位「服务端卡顿 → socket 心跳超时 → 页面连接丢失」的具体阻塞点
        io_guard.start_stall_watchdog(LOG_DIR / "loop_stall.log")
        store_runtime.bind_loop()
        # 服务端常驻补位：任务启动后由后台任务定期拉起待启动账号，不再依赖
        # 浏览器会话（手机锁屏/切后台/页面关闭时也能继续补位）
        from tg_signer.webui.task_panel import TaskRunnerBlock

        TaskRunnerBlock.start_pending_scheduler()

    @app.on_shutdown
    async def _flush_pending_writes() -> None:
        # 退出前先停掉全部任务：Linux 上子进程不会随主进程退出，残留进程会
        # 继续扫描并占着 session，下次启动就会看着「没有任务却被占用」
        try:
            from tg_signer.webui.stop_all import stop_all_tasks

            await stop_all_tasks(state.workdir)
        except Exception:
            logging.getLogger(__name__).debug("退出前停止任务失败", exc_info=True)
        # 任务历史/组合进度为防抖写盘，退出前强制落盘，避免最后一条记录丢失
        await asyncio.to_thread(flush_task_history)
        await asyncio.to_thread(flush_combo_progress)
        await asyncio.to_thread(state_cache.flush_state)
        await asyncio.to_thread(store_runtime.shutdown)
        await asyncio.to_thread(io_guard.dump_stats_from_env)

    # 页面构建失败时展示可读错误页 + 「重新加载」按钮，替换 NiceGUI 默认 500
    app.on_page_exception(page_error_page)

    # GZip 压缩：NiceGUI 静态资源约 6MB（Vue/Quasar/字体等），gzip 后约 1.5MB，
    # 显著降低手机等弱网环境的首次加载耗时。
    # ui.run 默认还会再加一层 GZip，这里显式关闭，避免重复中间件与重复 Vary 头
    from starlette.middleware.gzip import GZipMiddleware

    app.add_middleware(GZipMiddleware, minimum_size=1024)
    # 兜底 engineio 的「客户端提前断开 → KeyError('REQUEST_METHOD')」竞态：
    # 后添加的中间件在最外层，异常不会再传到 Starlette 的 ServerErrorMiddleware
    # 和 uvicorn，避免手机端每次切网/刷新都在终端刷一整段堆栈。
    app.add_middleware(_EarlyDisconnectGuard)

    ui.run(
        build_ui,
        title="TG Signer WebUI",
        favicon="⚙️",
        # 使用中文 Quasar 语言包：分页区「Records per page / of」等组件默认文案
        # 否则是英文，与全站中文界面不一致
        language="zh-CN",
        reload=False,
        host=host,
        port=port,
        show=False,
        gzip_middleware_factory=None,
        # 断线后服务端保留 client 的窗口从默认 3 秒放宽到 10 秒：
        # 心跳随之变为 ping_interval=max(0.8*reconnect_timeout, 4)=8 秒、
        # ping_timeout=max(0.4*reconnect_timeout, 2)=4 秒，可容忍手机锁屏/切后台
        # 或事件循环短暂卡顿（<4 秒不回心跳）不被判死，代价是真断线发现更慢。
        reconnect_timeout=10.0,
        storage_secret=storage_secret or _load_or_create_storage_secret(),
        # 会话 cookie 持久化 30 天（与过期会话清理策略一致），浏览器重开/服务重启后仍能记住上次选中的 tab
        session_middleware_kwargs={"max_age": 30 * 86400},
    )
