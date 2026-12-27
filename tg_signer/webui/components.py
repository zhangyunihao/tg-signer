"""WebUI 共用交互组件：统一日志窗口、进度条与停止按钮反馈。

签到、自动抽奖、批量退频道、组合任务此前各自实现日志区容器、全屏切换与
停止按钮，外观和行为不一致。这里集中定义一套可复用实现：

- ``LOG_AREA_CLASS`` / ``LOG_AREA_STYLE``：统一日志区外观（等宽、浅底、
  圆角、边框、限高）
- ``classify_log_line``：按日志级别返回文字颜色（原先在 app.py 与
  task_panel.py 各复制了一份）
- ``apply_log_fullscreen`` / ``LogFullscreen``：统一的页面内嵌全屏切换
- ``LogPanel``：统一日志面板（标题栏按钮 + 日志区 + 空态 + 全屏），
  各页面只是数据来源与渲染模式不同
- ``copy_log_lines``：统一的复制提示
- ``progress_summary``：统一的进度行（标题 + 百分比 + 进度条）
- ``stop_with_feedback``：统一的「停止中…」等待反馈
"""

from __future__ import annotations

import asyncio
from html import escape
from itertools import count
from typing import Callable, Optional, Sequence

from nicegui import ui

from tg_signer.webui.common import COPY_LOG_MAX_LINES, copy_text_to_clipboard

# 日志区统一外观与限高；页面可在其后追加自己的类（如 sign-log-area 的移动端限高）
LOG_AREA_CLASS = "w-full bg-gray-50 rounded-lg border border-gray-200 tgs-log-area"
LOG_AREA_STYLE = "max-height: 320px"

# 停止任务时先展示的过渡状态，避免用户重复点击
STOPPING_STATUS = "停止中"

# 日志面板实例编号：用于把全屏筛选栏与对应日志区关联起来
_LOG_PANEL_SEQ = count(1)


def _log_search_html(panel_id: int) -> str:
    """全屏日志筛选栏：关键词输入 + 匹配计数 + 上一个/下一个。"""
    return (
        f'<div class="tgs-log-search-inner" data-log-panel="{panel_id}">'
        '<input type="search" class="tgs-log-search-input" '
        'placeholder="筛选日志关键词" autocomplete="off" spellcheck="false" '
        'aria-label="筛选日志关键词" />'
        '<span class="tgs-log-search-count" aria-live="polite"></span>'
        '<button type="button" class="tgs-log-search-btn" data-dir="prev" '
        'title="上一个（Shift+Enter）" aria-label="上一个">上一个</button>'
        '<button type="button" class="tgs-log-search-btn" data-dir="next" '
        'title="下一个（Enter）" aria-label="下一个">下一个</button>'
        "</div>"
    )


def classify_log_line(line: str) -> str:
    """按日志级别返回文字颜色类（ERROR 红、WARN 黄、INFO 蓝、其余灰）。"""
    upper = line.upper()
    if "ERROR" in upper:
        return "text-red-700"
    if "WARN" in upper:
        return "text-amber-700"
    if "INFO" in upper:
        return "text-blue-700"
    return "text-gray-800"


def apply_log_fullscreen(
    target, active: bool, exit_button=None, search_bar=None
) -> None:
    """把日志容器切换为铺满视口的全屏态，并显隐退出按钮与筛选栏。

    ``target`` 为日志区本身（ui.log / scroll_area / column 均可），
    ``exit_button`` 为退出全屏的悬浮按钮（可为 None），
    ``search_bar`` 为全屏筛选栏（可为 None）。
    """
    if active:
        target.classes(add="tgs-page-log-fullscreen")
        if exit_button is not None:
            exit_button.classes(add="tgs-log-exit-visible")
        if search_bar is not None:
            search_bar.classes(add="tgs-log-search-visible")
    else:
        target.classes(remove="tgs-page-log-fullscreen")
        if exit_button is not None:
            exit_button.classes(remove="tgs-log-exit-visible")
        if search_bar is not None:
            search_bar.classes(remove="tgs-log-search-visible")
    target.update()
    if exit_button is not None:
        exit_button.update()
    if search_bar is not None:
        search_bar.update()


class LogFullscreen:
    """页面内嵌日志区的全屏切换状态机（各页面复用同一套 CSS 与行为）。"""

    def __init__(self, target, exit_button=None, search_bar=None) -> None:
        self.target = target
        self.exit_button = exit_button
        self.search_bar = search_bar
        self.active = False

    def toggle(self) -> bool:
        self.apply(not self.active)
        return self.active

    def apply(self, active: bool) -> None:
        self.active = bool(active)
        apply_log_fullscreen(
            self.target, self.active, self.exit_button, self.search_bar
        )


def exit_fullscreen_button(on_click) -> ui.button:
    """右上角退出全屏悬浮按钮：默认隐藏，全屏时由 LogFullscreen 显示。"""
    return (
        ui.button(icon="close", on_click=on_click)
        .props("flat round dense unelevated")
        .classes("tgs-log-exit-full")
    )


def tail_log_lines(lines: Sequence[str], limit: int = COPY_LOG_MAX_LINES) -> list[str]:
    """取日志末尾最多 limit 行，所有复制入口共用同一上限。"""
    return list(lines)[-limit:]


def copy_log_lines(lines: Sequence[str]) -> None:
    """统一复制提示：最多复制末尾 500 行，无日志时警告。"""
    lines = tail_log_lines(lines)
    if not lines:
        ui.notify("暂无可复制的日志", type="warning")
        return
    copy_text_to_clipboard("\n".join(lines))
    ui.notify(f"已复制 {len(lines)} 行日志", type="positive")


class LogPanel:
    """统一日志面板：标题栏（复制/清空/全屏）+ 日志区 + 空态 + 全屏切换。

    各页面只有数据来源与渲染方式不同，按需选择模式：

    - ``mode="log"``：``ui.log`` 追加模式，调用 :meth:`push` 推送新行
    - ``mode="pre"``：单个 ``<pre>`` 整段就地更新，调用 :meth:`set_lines`
    - ``mode="lines"``：滚动容器 + 内层列，调用方自行追加带样式的行

    空态统一使用 ``.tgs-log-empty``；点击清空时先执行页面的 ``on_clear``
    （清理内存缓冲/落盘日志），再重置日志区为空态。
    """

    def __init__(
        self,
        title: str,
        *,
        mode: str = "log",
        max_lines: int = 1000,
        height: Optional[int] = 320,
        empty_text: str = "暂无日志输出",
        empty_min_height: int = 120,
        title_classes: str = "font-semibold text-sm",
        row_classes: str = "w-full items-center justify-between mt-1",
        box_classes: str = "",
        box_style: str = "",
        extra_buttons: Optional[Callable[[], None]] = None,
        copy: bool = True,
        on_copy: Optional[Callable[[], None]] = None,
        on_clear: Optional[Callable[[], None]] = None,
        fullscreen: bool = True,
    ) -> None:
        if mode not in ("log", "pre", "lines"):
            raise ValueError(f"未知日志面板模式: {mode}")
        self.mode = mode
        self.max_lines = max_lines
        self.empty_text = empty_text
        self.lines: list[str] = []
        self._pre_body = ""
        self._has_content = False
        self._visibility_applied = False
        style = "; ".join(
            part
            for part in (
                f"height: {height}px" if height else "",
                box_style,
            )
            if part
        )
        classes = f"{LOG_AREA_CLASS} {box_classes}".strip()

        with ui.row().classes(row_classes):
            self.title_label = ui.label(title).classes(title_classes)
            with ui.row().classes("gap-1 items-center"):
                if extra_buttons is not None:
                    extra_buttons()
                if copy:
                    ui.button(
                        icon="content_copy",
                        on_click=on_copy or (lambda: copy_log_lines(self.lines)),
                    ).props("flat round dense").tooltip("一键复制日志")
                if on_clear is not None:
                    ui.button(
                        icon="delete_outline",
                        on_click=lambda: self._clear(on_clear),
                    ).props("flat round dense").tooltip("清空日志")
                self._fullscreen_btn = (
                    ui.button(icon="fullscreen")
                    .props("flat round dense")
                    .tooltip("全屏显示")
                    if fullscreen
                    else None
                )

        self.empty = None
        if mode == "log":
            self.body = ui.log(max_lines=max_lines).classes(classes)
            if style:
                self.body.style(style)
        elif mode == "pre":
            self.body = ui.column().classes(f"{classes} gap-0 p-2 font-mono text-sm")
            self.body.style(
                "white-space: pre-wrap; overflow-wrap: anywhere; overflow-y: auto;"
                + (f" {style}" if style else "")
            )
            with self.body:
                self._pre = (
                    ui.html(self._empty_html()).classes("w-full").style("margin: 0")
                )
        else:
            self.scroll = ui.scroll_area().classes(classes)
            if style:
                self.scroll.style(style)
            with self.scroll:
                self.body = (
                    ui.column()
                    .classes("w-full gap-0 p-3 font-mono text-sm")
                    .style("white-space: pre;")
                )

        if mode != "pre":
            # 空态与日志区互斥：无日志时不留一个大空框
            self.empty = (
                ui.column()
                .classes("w-full items-center justify-center gap-1 tgs-log-empty")
                .style(f"min-height: {empty_min_height}px")
            )
            with self.empty:
                ui.icon("article").classes("text-2xl text-gray-400")
                ui.label(empty_text).classes("text-sm text-gray-500")

        self.fullscreen = None
        self._search_bar = None
        if fullscreen:
            target = self.scroll if mode == "lines" else self.body
            panel_id = next(_LOG_PANEL_SEQ)
            # 给日志区打上面板编号类名，筛选栏脚本据此找到当前全屏的日志区
            target.classes(add=f"tgs-log-panel-{panel_id}")
            self._exit_btn = exit_fullscreen_button(self.toggle_fullscreen)
            self._search_bar = ui.html(_log_search_html(panel_id)).classes(
                "tgs-log-search"
            )
            self.fullscreen = LogFullscreen(target, self._exit_btn, self._search_bar)
            self._fullscreen_btn.on_click(self.toggle_fullscreen)

        self.set_has_content(self._has_content)

    def _empty_html(self) -> str:
        return (
            '<div class="tgs-log-empty" style="padding:1rem">'
            f"{escape(self.empty_text)}</div>"
        )

    def set_has_content(self, has_content: bool) -> None:
        """切换日志区与空态的显隐（lines 模式控制外层滚动容器）。"""
        has_content = bool(has_content)
        changed = has_content != self._has_content or not self._visibility_applied
        self._has_content = has_content
        if self.empty is None or not changed:
            return
        self._visibility_applied = True
        target = self.scroll if self.mode == "lines" else self.body
        target.set_visibility(has_content)
        self.empty.set_visibility(not has_content)

    def push(self, line: str) -> None:
        """追加一行（log 模式），同步复制缓存并自动退出空态。"""
        self.body.push(line)
        self.lines.append(str(line))
        if len(self.lines) > self.max_lines:
            del self.lines[: len(self.lines) - self.max_lines]
        if not self._has_content:
            self.set_has_content(True)

    def set_lines(self, lines: Sequence[str]) -> None:
        """整段替换日志内容（pre 模式）；内容未变化时不触发 DOM 更新。"""
        rows = [str(x) for x in lines][-self.max_lines :]
        body = "\n".join(escape(line) for line in rows)
        self.lines = rows
        if body == self._pre_body:
            return
        self._pre_body = body
        self._pre.set_content(f"<pre>{body}</pre>" if body else self._empty_html())
        self._pre.update()

    def clear_display(self) -> None:
        """清空日志区并回到空态（不触碰页面的数据源）。"""
        if self.mode == "pre":
            self.set_lines([])
            return
        self.body.clear()
        self.lines.clear()
        self.body.update()
        self.set_has_content(False)

    def _clear(self, callback: Callable[[], None]) -> None:
        callback()
        self.clear_display()

    def set_title(self, text: str) -> None:
        self.title_label.set_text(text)
        self.title_label.update()

    def toggle_fullscreen(self) -> None:
        """切换日志区全屏态（右上角退出按钮由 LogFullscreen 维护）。"""
        if self.fullscreen is not None:
            self.fullscreen.toggle()


def progress_summary(
    done: int,
    total: int,
    failed: int = 0,
    *,
    label: str = "整体进度",
    unit: str = "步",
) -> None:
    """统一进度行：标题 + 完成数/百分比 + 线性进度条。

    失败优先标红，全部完成标绿，其余为主题色。
    """
    ratio = (done / total) if total else 0.0
    if failed:
        color = "negative"
    elif total and done >= total:
        color = "positive"
    else:
        color = "primary"
    with ui.row().classes("w-full items-center gap-2 mt-1"):
        ui.label(label).classes("text-sm font-semibold text-gray-800")
        ui.space()
        ui.label(f"{done}/{total} {unit} · {int(ratio * 100)}%").classes(
            "text-xs text-gray-600"
        )
    ui.linear_progress(value=ratio, show_value=False).props(
        f"rounded color={color}"
    ).classes("w-full").style("height: 8px")


async def stop_with_feedback(
    stop_call: Optional[Callable[[], object]] = None,
    *,
    stop_async: Optional[Callable] = None,
    on_busy: Optional[Callable[[bool], None]] = None,
) -> object:
    """统一停止反馈：先通知界面进入「停止中」态，再执行停止逻辑。

    ``stop_call`` 为阻塞函数，放入线程执行以免卡住事件循环（原先同步
    terminate + wait 最多阻塞 5 秒/进程，多账号时页面会假死）；
    ``stop_async`` 为协程工厂，直接 await。
    """
    if on_busy is not None:
        on_busy(True)
    try:
        if stop_async is not None:
            return await stop_async()
        if stop_call is None:
            return None
        return await asyncio.to_thread(stop_call)
    finally:
        if on_busy is not None:
            on_busy(False)
