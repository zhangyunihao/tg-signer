"""组合任务 tab：只展示历史任务列表；模板配置与新增任务均在弹窗中完成。

模板（命名组合）持久化在工作目录 ``webui_composite_tasks.json``；新增任务时
选择一个模板和账号（可空，留空则各子任务用其绑定账号）立即执行，执行复用
TaskRunnerBlock 的 _launch（task_type="组合任务"），历史统一记录在任务历史里。
"""

import asyncio
import functools
import json
import logging
import os
import re
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Callable

from nicegui import app, ui

from tg_signer.giveaway_state import GiveawayState
from tg_signer.utils import atomic_write_json
from tg_signer.webui.activity import (
    install_activity_tracking,
    is_client_alive,
    should_poll,
)
from tg_signer.webui.auto_leave import (
    _leave_rows,
    _patch_leave_task,
    load_leave_tasks,
)
from tg_signer.webui.common import (
    SOURCE_ROOT,
    _assign_to_job,
    add_dialog_close_button,
    attach_select_all,
    format_duration,
    list_field_summary,
    mobile_card_fields,
    mobile_card_result,
    state,
    with_select_all,
)
from tg_signer.webui.components import (
    LOG_AREA_STYLE,
    LogPanel,
    copy_log_lines,
    progress_summary,
    stop_with_feedback,
)
from tg_signer.webui.data import get_workdir, load_config
from tg_signer.webui.giveaway import (
    channel_title_map,
    giveaway_type_label,
    load_giveaway_account_qps,
    load_giveaway_global_qps,
    load_giveaway_max_concurrent,
    load_giveaway_resolve_per_minute,
    load_giveaway_timeout_min,
    load_task_store,
)
from tg_signer.webui.health import reload_page
from tg_signer.webui.store import runtime as store_runtime
from tg_signer.webui.task_history import subscribe_task_history
from tg_signer.webui.theme import MOBILE_DESIGN_CSS

logger = logging.getLogger(__name__)

COMPOSITE_TASKS_FILE = "webui_composite_tasks.json"

# 中奖扫描任务的「有记录频道」缓存（秒）：进度页每 2 秒重绘，避免反复读库
_RECORD_CHANNELS_TTL = 60.0
_RECORD_CHANNELS_CACHE: dict[tuple, tuple[float, list[str]]] = {}

# 组合任务的子任务类型（组合任务不可嵌套组合）
# 已移除的类型及原因：自动化/监控（常驻型任务，放入组合会永久阻塞后续子任务）、
# 签到 run 定时（同样是常驻等待定时的任务，会阻塞组合）；批量退频道使用
# 「批量退频道」tab 的任务配置；自动抽奖：选择「自动抽奖」tab 里已保存的任务
COMBO_SUB_TYPES = [
    "签到 (run-once)",
    "自动抽奖 (giveaway run)",
    "批量退频道 (auto leave)",
]


def _composite_tasks_path(workdir: Path | str | None = None) -> Path:
    return get_workdir(workdir) / COMPOSITE_TASKS_FILE


def load_composite_tasks(
    workdir: Path | str | None = None,
) -> list[dict] | None:  # tgs-io-allow: 一次性用户操作路径，单次毫秒级，非周期轮询
    """读取组合任务列表；文件缺失返回空列表，读取失败返回 None。

    返回 None 用于区分「读盘失败」与「本来就没有任务」：调用侧据此显示
    读取失败提示，而不是把损坏/不可读的文件当成空列表静默忽略。
    """
    path = _composite_tasks_path(workdir)
    if not path.is_file():
        return []
    try:
        with open(path, "r", encoding="utf-8") as fp:
            data = json.load(fp)
    except (json.JSONDecodeError, OSError):
        logger.warning("读取组合任务列表失败: %s", path, exc_info=True)
        return None
    return data if isinstance(data, list) else []


def save_composite_tasks(
    items: list[dict], workdir: Path | str | None = None
) -> None:  # tgs-io-allow: 一次性用户操作路径，单次毫秒级，非周期轮询
    atomic_write_json(_composite_tasks_path(workdir), items)


# 组合任务进度快照：运行中每 2 秒落盘一次，任务停止/结束后仍可查看
# 子任务明细与运行日志（内存 runs 已清理、甚至服务重启后也不丢）
COMBO_PROGRESS_FILE = "webui_combo_progress.json"
COMBO_PROGRESS_LIMIT = 30
COMBO_PROGRESS_LOG_LINES = 500
# 「一键复制」上限：与进度快照保持一致，统一最多 500 行
COMBO_COPY_LOG_LINES = 500

# Store 接入：快照在内存里是唯一事实来源，落盘由防抖线程整表替换写回
COMBO_PROGRESS_DOMAIN = "combo_progress"
COMBO_PROGRESS_DEBOUNCE_SEC = 0.5

_progress_lock = threading.Lock()
_progress_store = None  # Store | None：非 None 时不再读写进度文件
_progress_memory: dict[str, dict] | None = None
_progress_timer: threading.Timer | None = None


def _composite_progress_path(workdir: Path | str | None = None) -> Path:
    return get_workdir(workdir) / COMBO_PROGRESS_FILE


# ---- Store 接入 / 订阅 ----


def attach_combo_store(store) -> None:
    """启动窗口（``ui.run`` 之前）调用：把进度快照读入内存。

    之后轮询只读内存；持久化由防抖写线程走 Store。该来源导入失败或读取
    出错时保持旧文件路径，避免丢数据。
    """
    global _progress_store, _progress_memory
    if store is None or not getattr(store, "available", False):
        detach_combo_store()
        return
    if COMBO_PROGRESS_FILE in (store.status.failed_sources or []):
        logger.warning("组合任务进度导入失败，继续使用旧文件路径")
        detach_combo_store()
        return
    try:
        data = store.list_combo_progress_blocking(COMBO_PROGRESS_LIMIT)
    except Exception:  # noqa: BLE001 - 读取失败只降级
        logger.warning("读取组合任务进度失败，继续使用旧文件路径", exc_info=True)
        detach_combo_store()
        return
    entries = {
        str(rid): snap for rid, snap in (data or {}).items() if isinstance(snap, dict)
    }
    with _progress_lock:
        _progress_store = store
        _progress_memory = entries


async def hydrate_combo_progress(store) -> None:
    """运行期切换工作目录：在线程里读库后替换内存快照。"""
    await asyncio.to_thread(attach_combo_store, store)


def detach_combo_store() -> None:
    """回到旧文件路径（切目录失败 / Store 降级时）。"""
    global _progress_store, _progress_memory, _progress_timer
    with _progress_lock:
        _progress_store = None
        _progress_memory = None
        timer = _progress_timer
        _progress_timer = None
    if timer is not None:
        timer.cancel()


def subscribe_combo_progress(callback: Callable[[], None]) -> Callable[[], None]:
    """订阅组合进度变更（回调在事件循环线程执行），返回退订函数。"""
    return store_runtime.subscribe(COMBO_PROGRESS_DOMAIN, callback)


def _notify_combo_progress() -> None:
    store_runtime.notify(COMBO_PROGRESS_DOMAIN)


def _persist_combo_progress(snapshot: dict[str, dict]) -> None:
    """防抖定时器回调（独立线程）：整表写回 Store，旧快照不覆盖新快照。"""
    global _progress_timer
    with _progress_lock:
        store = _progress_store
        if store is None or snapshot is not _progress_memory:
            return
        _progress_timer = None
    try:
        store.replace_combo_progress_blocking(snapshot)
    except Exception:  # noqa: BLE001 - 写失败不能影响 UI
        logger.warning("写入组合任务进度失败", exc_info=True)


def flush_combo_progress() -> None:
    """立即把内存中的进度快照落盘（退出/切目录前在线程里调用）。"""
    global _progress_timer
    with _progress_lock:
        timer = _progress_timer
        _progress_timer = None
        snapshot = _progress_memory
    if timer is not None:
        timer.cancel()
    if snapshot is not None:
        _persist_combo_progress(snapshot)


def load_combo_progress(
    workdir: Path | str | None = None,
) -> dict[str, dict] | None:  # tgs-io-allow: 一次性用户操作路径，单次毫秒级，非周期轮询
    """读取组合任务进度快照；文件缺失返回空字典，读取失败返回 None（同列表）。

    Store 可用时直接返回内存快照（零 IO、零解析）。
    """
    with _progress_lock:
        memory = _progress_memory
    if memory is not None:
        return dict(memory)
    path = _composite_progress_path(workdir)
    if not path.is_file():
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fp:
            data = json.load(fp)
    except (json.JSONDecodeError, OSError):
        logger.warning("读取组合任务进度失败: %s", path, exc_info=True)
        return None
    return data if isinstance(data, dict) else {}


def save_combo_progress(
    store: dict, workdir: Path | str | None = None
) -> None:  # tgs-io-allow: 一次性用户操作路径，单次毫秒级，非周期轮询
    global _progress_memory, _progress_timer
    timer = None
    with _progress_lock:
        if _progress_memory is not None and _progress_store is not None:
            _progress_memory = dict(store)
            snapshot = _progress_memory
            old_timer = _progress_timer
            timer = threading.Timer(
                COMBO_PROGRESS_DEBOUNCE_SEC, _persist_combo_progress, args=(snapshot,)
            )
            timer.daemon = True
            _progress_timer = timer
        else:
            old_timer = None
    if timer is not None:
        if old_timer is not None:
            old_timer.cancel()
        timer.start()
        _notify_combo_progress()
        return
    # 旧路径：单写者假设（只由 WebUI 主进程轮询写入），不加文件锁
    atomic_write_json(_composite_progress_path(workdir), store)
    # 降级路径也广播变更，进度页与列表统一走订阅刷新
    _notify_combo_progress()


# 组合任务进度独立页面路由（替代原「查看进度」弹窗），?record_id=任务记录ID
COMBO_PROGRESS_PAGE_PATH = "/combo-progress"

# 进度页重绘时保存/恢复页面滚动位置：整块内容重建会把移动端滚动条拉回顶部
_SCROLL_CAPTURE_JS = """
(() => {
  let el = document.querySelector('.nicegui-content');
  while (el) {
    if (/(auto|scroll)/.test(getComputedStyle(el).overflowY)) break;
    el = el.parentElement;
  }
  return [Math.round(window.scrollY || 0), el ? Math.round(el.scrollTop || 0) : 0];
})()
"""

_SCROLL_RESTORE_JS = """
(() => {
  const winTop = %d, elTop = %d;
  window.scrollTo(0, winTop);
  let el = document.querySelector('.nicegui-content');
  while (el) {
    if (/(auto|scroll)/.test(getComputedStyle(el).overflowY)) break;
    el = el.parentElement;
  }
  if (el) { el.scrollTop = elTop; }
})()
"""


class _SharedRunner:
    """进度独立页面访问服务进程级运行状态（不依赖某个浏览器标签页的实例）。"""

    @property
    def runs(self) -> dict:
        # 延迟导入避免与 task_panel 循环依赖（task_panel 也会导入本模块的常量）
        from tg_signer.webui.task_panel import TaskRunnerBlock

        return TaskRunnerBlock.runs

    @property
    def output_lines(self):
        from tg_signer.webui.task_panel import TaskRunnerBlock

        return TaskRunnerBlock.output_lines

    @staticmethod
    def clear_output_lines(prefix: str) -> None:
        """清空共享输出缓冲中指定前缀的行（进度页只清本任务的日志）。"""
        from tg_signer.webui.task_panel import TaskRunnerBlock

        buf = TaskRunnerBlock.output_lines
        kept = [line for line in buf if not line.startswith(prefix)]
        if len(kept) == len(buf):
            return
        buf.clear()
        buf.extend(kept)
        # 缓冲被重排，主控台日志区的行序号映射失效：通知各页面全量重绘
        TaskRunnerBlock._clear_seq += 1

    @staticmethod
    def drain_output() -> None:
        """收集服务进程内各运行任务的输出（与主控台是否打开无关）。"""
        from tg_signer.webui.task_panel import TaskRunnerBlock

        TaskRunnerBlock.drain_output()

    @staticmethod
    def finalize_finished_runs(*, combo_only: bool = False) -> list[str]:
        """收尾子进程已结束的运行：进度页不依赖主控台轮询也能落终态。

        主控台轮询在页面切走 / 客户端断开后停止，任务在这里结束时由本页
        收尾，否则进度页一直显示「运行中」，失败项重试会一直排队等待。
        """
        from tg_signer.webui.task_panel import TaskRunnerBlock

        # 进度页同样负责补位排队账号：主控台关闭后，剩余账号不能停在上限之外
        TaskRunnerBlock.start_pending_accounts_all()
        return TaskRunnerBlock.finalize_finished_runs(combo_only=combo_only)

    @staticmethod
    def _stop_run(record_id: str):
        from tg_signer.webui.task_panel import stop_run_core

        return stop_run_core(record_id)


# ---- 失败子任务重试：进度页直接重跑失败项，不重跑已成功项、不新增历史记录 ----
# 重试任务按「原记录 id」注册在进程级注册表中，页面刷新/重建后仍能看到
# 排队与重试中状态；服务重启后注册表丢失，但快照中的失败项仍可再次重试。
COMBO_RETRY_QUEUED = "排队重试中"
COMBO_RETRY_RUNNING = "重试中"
# 可重试的单元状态：手动停止留下的「中断」与失败/未完成同等对待
RETRYABLE_UNIT_STATES = ("失败", "未完成", "中断")
# 组合任务「失败自动重试次数」：任务因失败结束后，自动重试失败的
# 「子任务 × 账号」；0=不自动重试，默认 1 次。按模板配置并随运行记录保存。
COMBO_AUTO_RETRY_DEFAULT = 1
COMBO_AUTO_RETRY_MAX = 20


def normalize_auto_retry_times(value) -> int:
    """归一化自动重试次数：非法值回退默认 1，越界夹到 0..COMBO_AUTO_RETRY_MAX。"""
    try:
        times = int(value)
    except (TypeError, ValueError):
        return COMBO_AUTO_RETRY_DEFAULT
    return max(0, min(COMBO_AUTO_RETRY_MAX, times))


def _optional_override(widget) -> float | None:
    """可选覆盖输入（同时执行账号数 / 最大 QPS）。

    留空返回 None 表示沿用全局设置；非空但无法转成数字时抛 ValueError，
    由调用方提示用户（不静默忽略，避免以为覆盖已生效）。
    """
    raw = widget.value
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    return float(raw)


# 组合任务启动页「最大 QPS」的预填规则：每个账号按 4 次/秒估算，
# 选 N 个账号就预填 N×4（选 2 个 → 8），只做预填，提交时以输入框为准。
QPS_PER_ACCOUNT = 4.0


_RETRY_NOTE_MAX = 180
# 失败项重试的输出日志：任务结束后共享缓冲可能被清理或服务重启，
# 单独按记录缓存一份，进度页在任务结束后仍能继续展示重试日志。
_RETRY_LOG_LINES = 400
_RETRY_LOG_RECORDS = 30
_retry_lock = threading.RLock()
_retry_jobs: dict[str, dict] = {}
_retry_logs: dict[str, list[str]] = {}

# 重试等待原组合任务结束的上限（秒）。组合子任务（签到 run-once / 抽奖 /
# 退频道）正常在秒级到数分钟内结束，10 分钟留足余量；超过后不再让按钮
# 永久停在「重试进行中」，直接把在途单元标失败、清理注册表。
_RETRY_WAIT_RUN_TIMEOUT = 600
# 单账号重试子进程的「无输出」上限（秒）：只跑失败项通常很快，但账号多、
# 频道多时整体耗时可能远超 5 分钟。这里按「连续多久没有新日志」判定卡死，
# 只要子进程还在持续输出就一直等待；真正卡死后终止整棵进程树并把该账号的
# 单元标失败，避免单元长期停在 RUNNING，也避免把仍在正常执行的重试误杀。
_RETRY_ACCOUNT_TIMEOUT = 300
# 终止子进程时 terminate/kill 各自等待上限（秒），保证清理本身有界。
_RETRY_KILL_GRACE_SEC = 5.0
_RETRY_WAIT_EXIT_NOTE = "等待原任务结束超时"
_RETRY_BATCH_TIMEOUT_NOTE = "重试执行超时"
# 看门狗轮询间隔上限（秒）：按无输出超时的 1/4 取值，保证及时发现卡死
_RETRY_WATCH_MAX_INTERVAL = 1.0
# 与 giveaway/auto_leave 各自的持久化文件名保持一致，仅用于缺失原因提示
_GIVEAWAY_TASKS_FILE = "giveaway_tasks.json"
_LEAVE_TASKS_FILE = "webui_leave_tasks.json"

# 抽奖子进程输出的单频道结果标记：[频道完成] [3/5] 频道名称
# （未完成＝网络中断没扫到，既不算成功也不算失败）
_GIVEAWAY_CHAT_MARKER_RE = re.compile(
    r"\[频道(完成|失败|未完成)\]\s*\[(\d+)/(\d+)\]\s*(.*)$"
)


def parse_giveaway_chat_marker(line: str):
    """解析抽奖子进程的频道级结果标记，返回 (状态, 序号, 总数, 频道名)。"""
    match = _GIVEAWAY_CHAT_MARKER_RE.search(str(line or ""))
    if not match:
        return None
    label = match.group(4).strip()
    if not label:
        return None
    return match.group(1), int(match.group(2)), int(match.group(3)), label


# 频道扫描失败原因：抽奖子进程在打「[频道失败]」标记之前会先输出一行
# 「扫描 X 失败: 原因」或「网络连续超时，暂停置顶扫描 X」，据此把原因
# 归到紧随其后的失败频道上，供进度页点击红格查看
_CHAT_SCAN_FAIL_RE = re.compile(r"扫描 \S+ 失败[:：]\s*(.+)$")
_CHAT_PINNED_PAUSE = "网络连续超时，暂停置顶扫描"
_CHAT_ERROR_MAX = 200


def parse_chat_error_reason(line: str) -> str:
    """从抽奖频道扫描日志中提取失败原因；非错误行返回空串。"""
    text = str(line or "").strip()
    if _CHAT_PINNED_PAUSE in text:
        return "网络连续超时，置顶扫描未完成"
    match = _CHAT_SCAN_FAIL_RE.search(text)
    if not match:
        return ""
    return match.group(1).strip()[:_CHAT_ERROR_MAX]


def giveaway_progress_text(row: dict, joined: int = 0, rounds: int = 0) -> str:
    """明细备注：频道级数字进度 + 参与数/扫描轮数（有哪个展示哪个）。"""
    parts: list[str] = []
    try:
        total = int(row.get("chat_total") or 0)
    except (TypeError, ValueError):
        total = 0
    if total:
        try:
            done = int(row.get("chat_done") or 0)
        except (TypeError, ValueError):
            done = 0
        failed = row.get("failed_chats") or []
        unfinished = row.get("unfinished_chats") or []
        # 失败清单同时驱动重试范围（含未完成对象），展示时把未完成单列，
        # 避免把网络抖动说成「扫描失败」
        failed_only = [c for c in failed if c not in unfinished]
        text = f"频道 {done}/{total}"
        if failed_only:
            text += f"（失败 {len(failed_only)}）"
        if unfinished:
            text += f"（未完成 {len(unfinished)}）"
        parts.append(text)
    if joined:
        parts.append(f"已参与 {joined} 个")
    if rounds:
        parts.append(f"扫描 {rounds} 轮")
    return " · ".join(parts)


def giveaway_channel_totals(details) -> dict[str, int]:
    """抽奖子任务的频道级汇总（跨账号求和）：完成/总数/失败/未完成。"""
    done = total = failed = unfinished = 0
    for row in details or []:
        if "抽奖" not in str(row.get("chat") or ""):
            continue
        try:
            total += int(row.get("chat_total") or 0)
            done += int(row.get("chat_done") or 0)
        except (TypeError, ValueError):
            continue
        unf = row.get("unfinished_chats") or []
        unfinished += len(unf)
        failed += len([c for c in (row.get("failed_chats") or []) if c not in unf])
    return {
        "done": done,
        "total": total,
        "failed": failed,
        "unfinished": unfinished,
    }


def giveaway_channel_summary_text(details) -> str:
    """频道级汇总文案：「成功 41 / 共 99 个频道（失败 34）（未完成 1）」。

    失败的任务同样展示成功数与总频道数，方便判断这一轮实际做成了多少。
    """
    totals = giveaway_channel_totals(details)
    if not totals["total"]:
        return ""
    text = f"成功 {totals['done']} / 共 {totals['total']} 个频道"
    if totals["failed"]:
        text += f"（失败 {totals['failed']}）"
    if totals["unfinished"]:
        text += f"（未完成 {totals['unfinished']}）"
    return text


class RetryUpdate(tuple):
    """失败项重试结果：保持 (状态, 备注) 二元组兼容，附带频道级进度。

    进度字段用于回写明细致「频道 3/5（失败 1）」，并让下一轮自动重试
    只重跑仍失败的频道。
    """

    def __new__(
        cls,
        status: str,
        note: str,
        *,
        chat_done: int | None = None,
        chat_total: int | None = None,
        failed_chats: list[str] | None = None,
        chat_errors: dict[str, str] | None = None,
        unfinished_chats: list[str] | None = None,
    ):
        obj = super().__new__(cls, (status, note))
        obj.chat_done = chat_done
        obj.chat_total = chat_total
        obj.failed_chats = failed_chats
        obj.chat_errors = chat_errors
        obj.unfinished_chats = unfinished_chats
        return obj


def narrow_giveaway_built(built: dict, chats) -> dict:
    """把抽奖子任务 spec 的监控对象收窄到失败频道；其他类型原样返回。"""
    selected = [str(c) for c in (chats or []) if str(c).strip()]
    if not selected or str(built.get("module") or "") != "tg_signer.giveaway_runner":
        return built
    spec = dict(built.get("spec") or {})
    spec["chats"] = selected
    return {**built, "spec": spec}


def _append_retry_log(record_id: str, line: str) -> None:
    """追加一条重试日志（带任务名前缀，与共享缓冲中的格式一致）。"""
    if not record_id:
        return
    with _retry_lock:
        logs = _retry_logs.pop(record_id, None)
        if logs is None:
            while len(_retry_logs) >= _RETRY_LOG_RECORDS:
                _retry_logs.pop(next(iter(_retry_logs)), None)
            logs = []
        # 重新插入，保证超出上限时淘汰的是最久未更新的记录
        _retry_logs[record_id] = logs
        logs.append(line)
        if len(logs) > _RETRY_LOG_LINES:
            del logs[: len(logs) - _RETRY_LOG_LINES]


def combo_retry_log_lines(
    record_id: str, limit: int = COMBO_PROGRESS_LOG_LINES
) -> list[str]:
    """该记录失败项重试产生的日志（最近的 limit 行）。"""
    with _retry_lock:
        return list(_retry_logs.get(record_id) or [])[-limit:]


def clear_combo_retry_logs(record_id: str) -> None:
    """清空该记录的重试日志缓存（进度页「清空日志」使用）。"""
    if not record_id:
        return
    with _retry_lock:
        _retry_logs.pop(record_id, None)


def _combo_run_active(record_id: str) -> bool:
    """该记录是否仍有组合任务进程在本服务内运行。"""
    from tg_signer.webui.task_panel import TaskRunnerBlock

    return record_id in TaskRunnerBlock.runs


def _safe_notify(client, message: str, type_: str = "info") -> None:
    """后台线程通知页面；页面已关闭或断连时静默跳过，不影响重试流程。"""
    if client is None:
        return
    try:
        if not getattr(client, "has_socket_connection", True):
            return
        with client:
            ui.notify(message, type=type_)
    except Exception:
        logger.debug("发送失败项重试通知失败", exc_info=True)


def _combo_account_available(account: str) -> bool:
    """账号是否仍可用（会话文件存在；环境变量注入的账号不做文件校验）。"""
    if not account:
        return False
    if os.environ.get("TG_ACCOUNT") == account:
        return True
    try:
        return (Path(".") / f"{account}.session").is_file()
    except OSError:
        return False


def combo_failed_units(
    details: list[dict], combo_subs: list[dict]
) -> list[tuple[str, str]]:
    """从明细中取出仍失败/未完成/被中断的「子任务标签 × 账号」，按首次出现顺序去重。"""
    label_set = {f"{s.get('type')} · {s.get('task')}" for s in combo_subs if s}
    units: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for d in details or []:
        if str(d.get("status") or "") not in ("失败", "未完成", "中断"):
            continue
        label = str(d.get("chat") or "")
        account = str(d.get("account") or "")
        if not account or label not in label_set:
            continue
        key = (label, account)
        if key in seen:
            continue
        seen.add(key)
        units.append(key)
    return units


def combo_sub_expected_accounts(run: dict, label: str) -> list[str]:
    """某子任务应参与的账号：进程 sub_labels 优先，快照映射补齐未启动账号。"""
    accounts = [
        str(p.get("account") or "")
        for p in run.get("procs") or []
        if label in (p.get("sub_labels") or [])
    ]
    mapped = (run.get("sub_account_sets") or {}).get(label)
    if mapped is not None:
        for acc in mapped:
            name = str(acc or "")
            if name and name not in accounts:
                accounts.append(name)
    elif not accounts:
        accounts = [
            str(d.get("account") or "")
            for d in run.get("details") or []
            if str(d.get("chat") or "") == label
        ]
    return list(dict.fromkeys(a for a in accounts if a))


def _account_queue_holder(account: str) -> str:
    """占用该账号的任务展示文本（无占用/读取失败返回空串）。"""
    try:
        from tg_signer.webui import task_service

        return task_service.TaskService.blocked_by(account) or ""
    except Exception:
        return ""


def combo_cell_status(run: dict, acc: str, label: str) -> str:
    """某账号在某子任务上的状态：有明细按明细，否则区分「排队中」与「未开始」。"""
    rows = [
        d
        for d in run.get("details") or []
        if d.get("chat") == label and str(d.get("account") or "") == acc
    ]
    for st in ("进行中", "中断", "失败", "未完成", "成功"):
        if any(d.get("status") == st for d in rows):
            return st
    if acc in (run.get("waiting") or []) or acc in (run.get("pending") or []):
        return "排队中"
    return "未开始"


def combo_unstarted_units(run: dict, combo_subs: list[dict]) -> list[tuple[str, str]]:
    """尚未开始（明细里没有执行记录）的「子任务标签 × 账号」。

    手动停止后，没轮到的单元不会写明细，进度矩阵把它们显示为「未开始」；
    这些同样属于还没跑的工作，重试时一并提交。
    """
    units: list[tuple[str, str]] = []
    for sub in combo_subs or []:
        if not sub:
            continue
        label = f"{sub.get('type')} · {sub.get('task')}"
        for acc in combo_sub_expected_accounts(run, label):
            if combo_cell_status(run, acc, label) == "未开始":
                units.append((label, acc))
    return units


def combo_retryable_units(run: dict, combo_subs: list[dict]) -> list[tuple[str, str]]:
    """可重试单元：失败/未完成/中断项，任务结束后还包括尚未开始的单元。

    运行中的任务不纳入「未开始」：它们只是还没轮到，原任务会自己跑；
    提前提交要等原任务结束，只会把同一批工作重复执行一遍。
    """
    details = run.get("details") or []
    units = combo_failed_units(details, combo_subs)
    record = run.get("record") or {}
    if str(record.get("status") or "") == "运行中":
        return units
    seen = set(units)
    for key in combo_unstarted_units({**run, "details": details}, combo_subs):
        if key not in seen:
            seen.add(key)
            units.append(key)
    return units


def combo_unit_retryable(run: dict, status: str) -> bool:
    """单元能否单独重试：失败/未完成/中断，以及已结束任务的「未开始」单元。"""
    if status in RETRYABLE_UNIT_STATES:
        return True
    record = run.get("record") or {}
    return status == "未开始" and str(record.get("status") or "") != "运行中"


def combo_apply_retry_results(
    details: list[dict], updates: dict[tuple[str, str], tuple[str, str]]
) -> int:
    """把重试结果写回原明细：只改仍为「失败/未完成/中断」的匹配行，成功行不受影响。

    停止后重试的「未开始」单元没有明细行，这里补一条，重试结果才能在进度矩阵
    与子任务卡片里体现；已有成功/进行中等行时不追加、不覆盖。

    重试结果附带频道级进度时，同步更新 ``chat_done`` / ``chat_total`` 与
    失败频道列表，下一轮重试据此只重跑仍失败的频道。
    """
    if not isinstance(details, list):
        return 0
    changed = 0
    for (label, account), update in updates.items():
        status, note = update[0], update[1]
        meta_failed = getattr(update, "failed_chats", None)
        meta_done = getattr(update, "chat_done", None)
        meta_total = getattr(update, "chat_total", None)
        meta_errors = getattr(update, "chat_errors", None)
        meta_unfinished = getattr(update, "unfinished_chats", None)
        row = None
        exists = False
        for candidate in details:
            if (
                str(candidate.get("chat") or "") != label
                or str(candidate.get("account") or "") != account
            ):
                continue
            exists = True
            if str(candidate.get("status") or "") in ("失败", "未完成", "中断"):
                row = candidate
                break
        if row is None:
            if exists:
                continue
            row = {"chat": label, "account": account}
            details.append(row)
        row["status"] = status
        row["note"] = note
        if meta_total is not None:
            row["chat_total"] = meta_total
        if meta_done is not None:
            row["chat_done"] = meta_done
        if meta_failed is not None:
            row["failed_chats"] = list(meta_failed)
        if meta_unfinished is not None:
            row["unfinished_chats"] = list(meta_unfinished)
        if meta_errors is not None:
            # 重试后失败原因以本轮为准，避免点击红格仍显示上一轮的错误
            row["chat_errors"] = dict(meta_errors)
        changed += 1
    return changed


# 结果文本开头的进度片段：「进度 76/77 · 失败 1」
_RESULT_PROGRESS_RE = re.compile(r"^进度 (\d+)/(\d+) · 失败 (\d+)")


def combo_progress_adjusted_result(record: dict) -> str:
    """按明细状态校正结果文本里的「进度 a/b · 失败 n」（不改动入参）。"""
    result = str(record.get("result") or "")
    match = _RESULT_PROGRESS_RE.match(result)
    if not match:
        return result
    total = int(match.group(2))
    failed = sum(
        1
        for d in record.get("details") or []
        if str(d.get("status") or "") in ("失败", "未完成", "中断")
    )
    failed = min(failed, total)
    head = f"进度 {total - failed}/{total} · 失败 {failed}"
    return head + result[match.end() :] if head != match.group(0) else result


def combo_refresh_result_progress(record: dict) -> None:
    """失败项重试后按明细实际状态校正结果里的「进度 a/b · 失败 n」。

    任务收尾时写下的进度是重试前的快照：全部重试成功后卡片仍显示
    「76/77 · 失败 1」，与「已完成」和「失败项重试后全部成功」自相矛盾。
    这里以明细里仍处于失败/未完成/中断的单元数重算，成功后变为 y/y · 失败 0。
    """
    adjusted = combo_progress_adjusted_result(record)
    if adjusted != str(record.get("result") or ""):
        record["result"] = adjusted


def combo_refresh_record_status(record: dict) -> None:
    """失败/中断项全部重试成功后，把记录状态校正为「已完成」。

    手动停止的任务（记录状态「已停止」）里的「中断」子任务也能重试，
    全部跑通后同样收尾为「已完成」。
    """
    if str(record.get("status") or "") not in ("失败", "已停止"):
        return
    details = record.get("details") or []
    if any(str(d.get("status") or "") in ("失败", "未完成", "中断") for d in details):
        return
    record["status"] = "已完成"
    result = str(record.get("result") or "").strip()
    suffix = "失败项重试后全部成功"
    if suffix not in result:
        record["result"] = f"{result}，{suffix}" if result else suffix


def combo_failure_reason(lines: list[str]) -> str:
    """从重试进程输出中提取失败原因（优先错误关键词，否则取最后一行）。"""
    cleaned = [
        str(line).strip()
        for line in lines
        if str(line).strip() and not str(line).lstrip().startswith(">>>")
    ]
    keywords = (
        "error",
        "exception",
        "traceback",
        "timeout",
        "failed",
        "失败",
        "错误",
        "异常",
        "超时",
        "未授权",
        "无法",
        "flood",
    )
    for line in reversed(cleaned):
        lower = line.lower()
        if any(word in lower for word in keywords):
            return line[:_RETRY_NOTE_MAX]
    return cleaned[-1][:_RETRY_NOTE_MAX] if cleaned else ""


def combo_retry_signature(record_id: str) -> tuple:
    """当前重试状态指纹，供进度页轮询判断是否需要重绘。"""
    with _retry_lock:
        job = _retry_jobs.get(record_id)
        if not job:
            return ()
        return tuple(
            sorted(
                (label, account, str(unit.get("state") or ""))
                for (label, account), unit in job["units"].items()
                if str(unit.get("state") or "")
                in (COMBO_RETRY_QUEUED, COMBO_RETRY_RUNNING)
            )
        )


def combo_retry_unit_state(record_id: str, label: str, account: str) -> str:
    """某失败项的重试状态；不在重试队列时返回空串（可显示「重试」按钮）。"""
    with _retry_lock:
        job = _retry_jobs.get(record_id)
        if not job:
            return ""
        unit = job["units"].get((label, account))
        state = str((unit or {}).get("state") or "")
        return state if state in (COMBO_RETRY_QUEUED, COMBO_RETRY_RUNNING) else ""


def combo_retry_unit_display(
    record_id: str, label: str, account: str, status: str
) -> str:
    """单元展示状态：失败/未完成/中断/未开始项在重试队列里时返回「重试中」。

    进度矩阵、子任务卡片与账号行共用同一套判断，避免手动停止产生的
    「中断」或停止后补重试的「未开始」单元重试时仍显示原状态（看不到重试进度）。
    """
    if record_id and status in (*RETRYABLE_UNIT_STATES, "未开始"):
        return combo_retry_unit_state(record_id, label, account) or status
    return status


def _set_retry_unit_state(record_id: str, key: tuple[str, str], state: str) -> None:
    """更新单个失败项的重试状态（排队重试中 ↔ 重试中），供进度矩阵实时展示。"""
    with _retry_lock:
        job = _retry_jobs.get(record_id)
        if not job:
            return
        unit = job["units"].get(key)
        if unit is not None:
            unit["state"] = state


def combo_retry_active_count(record_id: str) -> int:
    with _retry_lock:
        job = _retry_jobs.get(record_id)
        if not job:
            return 0
        return sum(
            1
            for unit in job["units"].values()
            if str(unit.get("state") or "") in (COMBO_RETRY_QUEUED, COMBO_RETRY_RUNNING)
        )


def combo_retry_jobs_active() -> bool:
    """是否有组合任务的失败项重试在排队/执行（供 tab 运行高亮）。"""
    with _retry_lock:
        return bool(_retry_jobs)


def combo_retry_cancelled(record_id: str) -> bool:
    """该记录的失败项重试是否已被手动停止（无重试任务时返回 False）。"""
    with _retry_lock:
        job = _retry_jobs.get(record_id)
        cancel = (job or {}).get("cancel")
        return bool(cancel is not None and cancel.is_set())


def cancel_combo_retry(record_id: str) -> bool:
    """停止该记录的失败项重试，返回是否确有重试任务在执行。

    先置取消标记并结束在途子进程（含 combo_runner 拉起的孙进程），再把
    排队/执行中的单元按失败收尾并清理注册表，「重试全部失败项」按钮随之恢复。
    """
    with _retry_lock:
        job = _retry_jobs.get(record_id)
        if not job:
            return False
        cancel = job.get("cancel")
        if cancel is not None:
            cancel.set()
        task_name = str(job.get("task_name") or "")
        procs = list((job.get("procs") or {}).values())
    for proc in procs:
        _terminate_retry_proc(proc)
    if task_name:
        _append_retry_log(record_id, f"[{task_name}] 已手动停止失败项重试")
    _abort_retry_units(record_id, "已手动停止重试", "")
    return True


def _build_retry_sub(
    sub: dict,
    account: str,
    workdir,
    chats: list[str] | None = None,
    chat_total: int | None = None,
    chat_done: int | None = None,
    global_qps: float | None = None,
    account_qps: float | None = None,
) -> dict | None:
    """复用组合任务原有的子任务 spec 构建逻辑；配置已删除时返回 None。

    ``chats`` 非空时把抽奖子任务收窄到这些失败频道，重试不再全量重扫；
    ``chat_total`` / ``chat_done`` 记录收窄前的总频道数与已成功数，重试
    完成后仍能展示整体数字进度。``global_qps`` / ``account_qps`` 为启动页
    的限速覆盖值，重试沿用同一次运行的限速口径。
    """
    from tg_signer.webui.task_panel import build_combo_sub_spec

    try:
        built = build_combo_sub_spec(
            account,
            sub,
            workdir,
            chats=chats,
            global_qps=global_qps,
            account_qps=account_qps,
        )
    except Exception:
        logger.debug("构建失败项重试子任务失败: %s", sub, exc_info=True)
        return None
    if built and chats:
        if chat_total is not None:
            built["retry_chat_total"] = int(chat_total)
        if chat_done is not None:
            built["retry_chat_base_done"] = int(chat_done)
    return built


def _merge_retry_updates(
    record_id: str, updates: dict[tuple[str, str], tuple[str, str]]
) -> bool:
    """把重试结果回写到运行中明细、任务历史与进度快照（加锁，幂等）。

    返回是否至少完成一次写回；异常只记日志，由调用方给出可见提示。
    """
    if not updates:
        return True
    try:
        with _retry_lock:
            from tg_signer.webui.task_history import (
                load_task_history,
                update_task_history,
            )
            from tg_signer.webui.task_panel import TaskRunnerBlock

            def _details_of(container: dict) -> list:
                """取可写的明细列表；缺失时补一个空列表，保证新增行能落地。"""
                details = container.get("details")
                if not isinstance(details, list):
                    details = []
                    container["details"] = details
                return details

            store = load_combo_progress(state.workdir) or {}
            snap = store.get(record_id)
            run = TaskRunnerBlock.runs.get(record_id)
            if run is not None:
                combo_apply_retry_results(_details_of(run), updates)
            items = load_task_history()
            rec = next((r for r in items if str(r.get("id") or "") == record_id), None)
            if rec is not None:
                rec_details = _details_of(rec)
                combo_apply_retry_results(rec_details, updates)
                combo_refresh_result_progress(rec)
                # 仍有「未开始」单元时不能收尾为已完成：停止后只重试了一部分，
                # 剩下的单元还等着用户继续重试
                remaining = combo_unstarted_units(
                    {
                        "details": rec_details,
                        "procs": (snap or {}).get("procs") or [],
                        "sub_account_sets": (snap or {}).get("sub_account_sets") or {},
                    },
                    (snap or {}).get("combo_subs") or [],
                )
                if not remaining:
                    combo_refresh_record_status(rec)
                update_task_history(rec)
            if snap is not None:
                combo_apply_retry_results(_details_of(snap), updates)
                snap_rec = snap.get("record") or {}
                if rec is not None:
                    snap_rec["status"] = rec.get("status")
                    snap_rec["result"] = rec.get("result")
                    snap["record"] = snap_rec
                snap["updated_at"] = time.time()
                save_combo_progress(store, state.workdir)
            job = _retry_jobs.get(record_id)
            if job is not None:
                for key in updates:
                    job["units"].pop(key, None)
                    job["spawned"].pop(key, None)
        return True
    except Exception:
        logger.exception("回写失败项重试结果失败: %s", record_id)
        return False


def combo_retry_history_sig(record: dict) -> tuple:
    """重试历史指纹：轮数或某轮结果变化时，进度页据此重绘。"""
    return tuple(
        (
            str(h.get("time") or ""),
            int(h.get("total") or 0),
            int(h.get("success") or 0),
            int(h.get("failed") or 0),
        )
        for h in (record or {}).get("retry_history") or []
        if isinstance(h, dict)
    )


_RETRY_HISTORY_LIMIT = 50


def _append_retry_history(
    record_id: str, total: int, success: int, failed: int
) -> None:
    """把本轮重试结果追加到任务记录的「重试历史」并持久化。

    每轮（手动或自动）重试结束后记一条：时间、提交数、成功数、失败数，
    重开进度页或服务重启后仍能看到历次重试各成功了多少个子任务。
    """
    entry = {
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "total": int(total),
        "success": int(success),
        "failed": int(failed),
    }
    try:
        with _retry_lock:
            from tg_signer.webui.task_history import (
                load_task_history,
                update_task_history,
            )
            from tg_signer.webui.task_panel import TaskRunnerBlock

            items = load_task_history()
            rec = next((r for r in items if str(r.get("id") or "") == record_id), None)
            if rec is None:
                return
            history = rec.setdefault("retry_history", [])
            if not isinstance(history, list):
                history = rec["retry_history"] = []
            history.append(dict(entry))
            if len(history) > _RETRY_HISTORY_LIMIT:
                del history[: len(history) - _RETRY_HISTORY_LIMIT]
            update_task_history(rec)
            frozen = [dict(e) for e in history if isinstance(e, dict)]
            run = TaskRunnerBlock.runs.get(record_id)
            if run is not None:
                run.setdefault("record", {})["retry_history"] = [
                    dict(e) for e in frozen
                ]
            store = load_combo_progress(state.workdir) or {}
            snap = store.get(record_id)
            if snap is not None:
                snap_rec = dict(snap.get("record") or {})
                snap_rec["retry_history"] = [dict(e) for e in frozen]
                snap["record"] = snap_rec
                snap["updated_at"] = time.time()
                save_combo_progress(store, state.workdir)
    except Exception:
        logger.exception("写入失败项重试历史失败: %s", record_id)


def _requeue_auto_retry(
    record_id: str,
    updates: dict[tuple[str, str], tuple[str, str]],
    built_by_key: dict[tuple[str, str], dict],
    accounts_by_key: dict[tuple[str, str], str],
) -> int:
    """自动重试：把本轮仍失败的单元重新排入同一重试任务。

    只在自动重试预算（``auto_left``）大于 0 时生效，每次重排扣减 1 次预算；
    返回实际重排的单元数。成功项、预算耗尽或注册表已清理时返回 0。
    """
    failed_keys = [
        key for key, (status, _) in (updates or {}).items() if status == "失败"
    ]
    if not failed_keys:
        return 0
    with _retry_lock:
        job = _retry_jobs.get(record_id)
        if job is None:
            return 0
        left = int(job.get("auto_left") or 0)
        if left <= 0:
            return 0
        requeued = 0
        for key in failed_keys:
            built = built_by_key.get(key)
            account = accounts_by_key.get(key)
            if not built or not account:
                continue
            update = (updates or {}).get(key)
            # 抽奖子任务只重跑本轮仍失败的频道，已成功的频道不再重复扫描
            failed_chats = getattr(update, "failed_chats", None)
            narrowed = narrow_giveaway_built(built, failed_chats)
            if narrowed is not built:
                # 保留收窄前的总频道数与已成功数，下一轮进度仍按整体统计
                if getattr(update, "chat_total", None) is not None:
                    narrowed["retry_chat_total"] = int(update.chat_total)
                if getattr(update, "chat_done", None) is not None:
                    narrowed["retry_chat_base_done"] = int(update.chat_done)
            built = narrowed
            built_by_key[key] = built
            job["units"][key] = {"state": COMBO_RETRY_QUEUED, "account": account}
            job["spawned"][key] = built
            job["pending"].append(key)
            requeued += 1
        if requeued:
            job["auto_left"] = left - 1
        return requeued


def _run_account_retry(
    record_id: str,
    task_name: str,
    account: str,
    items: list[tuple[tuple[str, str], dict]],
    procs: dict[str, subprocess.Popen] | None = None,
    heartbeat: dict[str, float] | None = None,
) -> dict[tuple[str, str], tuple[str, str]]:
    """单账号重试进程：只执行该账号仍失败的子任务，返回逐项结果。

    ``heartbeat`` 按账号记录最近一次收到子进程输出的时间，供批次看门狗判断
    该账号是否真的卡死（有输出就继续等，长时间无输出才终止）。
    """
    updates: dict[tuple[str, str], tuple[str, str]] = {}
    spec_subs = [built for _, built in items]

    def _channel_state(built: dict) -> dict | None:
        """抽奖子任务的频道级进度容器；其他类型或非频道来源返回 None。"""
        if str(built.get("module") or "") != "tg_signer.giveaway_runner":
            return None
        spec = built.get("spec") or {}
        if str(spec.get("source_type") or "channel") != "channel":
            return None
        chats = [str(c) for c in (spec.get("chats") or [])]
        if not chats:
            return None
        # 收窄重试时携带原总频道数与已成功数，进度仍按整体展示
        try:
            total = int(built.get("retry_chat_total") or len(chats))
        except (TypeError, ValueError):
            total = len(chats)
        try:
            base_done = int(built.get("retry_chat_base_done") or 0)
        except (TypeError, ValueError):
            base_done = 0
        return {
            "all": chats,
            "ok": [],
            "failed": [],
            "unfinished": [],
            # 失败频道 → 本轮错误原因（来自紧邻 [频道失败] 之前的日志行）
            "errors": {},
            "done": base_done,
            "base_done": base_done,
            "total": max(total, len(chats)),
        }

    # 每个失败项各自的频道进度：重试结果只保留真正失败的频道供下一轮收窄
    progress = {key: _channel_state(built) for key, built in items}

    def _channel_note(
        state: dict | None, base: str
    ) -> tuple[str, list[str] | None, dict[str, str] | None]:
        """把频道进度拼到备注末尾，返回 (备注, 失败频道列表, 失败原因)。"""
        if state is None:
            return base, None, None
        failed = [
            c for c in state["all"] if c not in state["ok"]
        ]  # 未完整扫描的频道也算失败
        if not failed:
            failed = list(state["failed"])
        text = giveaway_progress_text(
            {
                "chat_total": state["total"],
                "chat_done": state["done"],
                "failed_chats": failed,
            }
        )
        errors = {
            str(k): str(v)
            for k, v in (state.get("errors") or {}).items()
            if k in failed and v
        }
        return (f"{base}（{text}）" if text else base), failed, errors

    def _failure_update(key: tuple[str, str], base: str):
        """失败结果：抽奖子任务附带已扫描频道与剩余失败频道。"""
        state = progress.get(key)
        if state is None:
            return ("失败", base)
        note, failed, errors = _channel_note(state, base)
        return RetryUpdate(
            "失败",
            note,
            chat_done=state["done"],
            chat_total=state["total"],
            failed_chats=failed,
            chat_errors=errors,
        )

    payload = {"subs": spec_subs}
    cmd = [
        sys.executable,
        "-m",
        "tg_signer.combo_runner",
        json.dumps(payload, ensure_ascii=False),
    ]
    env = os.environ.copy()
    env["PYTHONPATH"] = str(SOURCE_ROOT)
    if heartbeat is not None:
        heartbeat[account] = time.monotonic()
    # 非 Windows 平台放进独立进程组：终止时按进程组结束，连 combo_runner 拉起的
    # 孙进程（抽奖/签到/退频道）一起杀掉，避免 UI 已判失败而它们还在跑
    popen_kwargs: dict = {}
    if os.name != "nt":
        popen_kwargs["start_new_session"] = True
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
            **popen_kwargs,
        )
        _assign_to_job(proc)
        if procs is not None:
            # 供看门狗超时或手动停止时终止该账号的进程；登记与快照共用
            # _retry_lock，避免「停止」遍历时恰好有新进程登记导致字典迭代异常
            with _retry_lock:
                procs[account] = proc
    except Exception as exc:
        logger.exception("启动失败项重试进程失败: %s", account)
        reason = f"重试启动失败：{exc}"[:_RETRY_NOTE_MAX]
        return {key: ("失败", reason) for key, _ in items}

    from tg_signer.webui.task_panel import TaskRunnerBlock

    prefix = f"[{task_name}:{account}] "
    pos = 0
    current_key: tuple[str, str] | None = None
    reasons: list[str] = []
    # 紧邻 [频道失败] 标记之前的错误行，归到该频道上
    pending_chat_error = {"text": ""}
    try:
        for line in proc.stdout:
            if heartbeat is not None:
                heartbeat[account] = time.monotonic()
            text = prefix + line.rstrip("\r\n")
            TaskRunnerBlock._append_output_line(text)
            _append_retry_log(record_id, text)
            stripped = line.lstrip()
            if stripped.startswith(">>> 子任务开始"):
                # 标记行顺序与 spec_subs 一致，用下标映射避免标签格式差异
                current_key = items[pos][0] if pos < len(items) else None
                pos += 1
                reasons = []
                pending_chat_error["text"] = ""
                # 只有真正轮到这一项执行时才切到「重试中」，其余保持「排队重试中」
                if current_key is not None:
                    _set_retry_unit_state(record_id, current_key, COMBO_RETRY_RUNNING)
            elif stripped.startswith(">>> 子任务结束"):
                tail = stripped.rsplit("退出码", 1)[-1].strip()
                code_ok = tail.isdigit() and int(tail) == 0
                key = current_key
                if key is not None:
                    state = progress.get(key)
                    pending_unfinished = (
                        [
                            c
                            for c in (state.get("unfinished") or [])
                            if c not in state["ok"]
                        ]
                        if state is not None
                        else []
                    )
                    if state is not None and code_ok and not pending_unfinished:
                        # 全部频道都已完成：清空失败列表，进度按整体总数收尾
                        state["done"] = min(
                            state["total"],
                            state["base_done"] + len(state["all"]),
                        )
                        progress_text = giveaway_progress_text(
                            {
                                "chat_total": state["total"],
                                "chat_done": state["done"],
                            }
                        )
                        updates[key] = RetryUpdate(
                            "成功",
                            f"重试成功（{progress_text}）"
                            if progress_text
                            else "重试成功",
                            chat_done=state["done"],
                            chat_total=state["total"],
                            failed_chats=[],
                            chat_errors={},
                        )
                    elif state is not None and code_ok:
                        # 进程正常结束但仍有频道没扫到（如账号加入被限流、数字 id
                        # 无法解析）：既不算成功也不算失败，恢复后可再次重试
                        state["done"] = min(
                            state["total"],
                            state["base_done"] + len(state["ok"]),
                        )
                        progress_text = giveaway_progress_text(
                            {
                                "chat_total": state["total"],
                                "chat_done": state["done"],
                                "failed_chats": [],
                                "unfinished_chats": pending_unfinished,
                            }
                        )
                        updates[key] = RetryUpdate(
                            "未完成",
                            f"重试未完成（{progress_text}）：账号加入被限流，"
                            "恢复后可再次重试"
                            if progress_text
                            else "重试未完成：账号加入被限流，恢复后可再次重试",
                            chat_done=state["done"],
                            chat_total=state["total"],
                            failed_chats=[],
                            chat_errors={},
                            unfinished_chats=pending_unfinished,
                        )
                    elif state is not None:
                        state["done"] = min(
                            state["total"],
                            state["base_done"] + len(state["ok"]),
                        )
                        reason = combo_failure_reason(reasons) or (
                            f"退出码 {tail}" if tail else "进程退出码非 0"
                        )
                        note, failed, errors = _channel_note(
                            state, f"重试失败：{reason}"
                        )
                        updates[key] = RetryUpdate(
                            "失败",
                            note,
                            chat_done=state["done"],
                            chat_total=state["total"],
                            failed_chats=failed,
                            chat_errors=errors,
                        )
                    elif code_ok:
                        updates[key] = ("成功", "重试成功")
                    else:
                        reason = combo_failure_reason(reasons) or (
                            f"退出码 {tail}" if tail else "进程退出码非 0"
                        )
                        updates[key] = ("失败", f"重试失败：{reason}")
                    # 单项结束立即回写并退出「重试中」，矩阵不必等整批收尾才更新
                    _merge_retry_updates(record_id, {key: updates[key]})
                current_key = None
            elif current_key is not None:
                marker = parse_giveaway_chat_marker(stripped)
                state = progress.get(current_key)
                if marker and state is not None:
                    chat_status, idx, total, chat_label = marker
                    state["total"] = max(state["total"], total)
                    unfinished = state.setdefault("unfinished", [])
                    if chat_status == "完成":
                        if chat_label not in state["ok"]:
                            state["ok"].append(chat_label)
                        if chat_label in state["failed"]:
                            state["failed"].remove(chat_label)
                        if chat_label in unfinished:
                            unfinished.remove(chat_label)
                        state["done"] = state["base_done"] + len(state["ok"])
                        state.setdefault("errors", {}).pop(chat_label, None)
                    elif chat_status == "未完成":
                        # 网络中断没扫到：不算失败（重试仍会重跑该频道）
                        if chat_label not in unfinished:
                            unfinished.append(chat_label)
                        if chat_label in state["failed"]:
                            state["failed"].remove(chat_label)
                        state.setdefault("errors", {}).pop(chat_label, None)
                    else:
                        if chat_label not in state["failed"]:
                            state["failed"].append(chat_label)
                        if pending_chat_error["text"]:
                            state.setdefault("errors", {})[chat_label] = (
                                pending_chat_error["text"]
                            )
                    pending_chat_error["text"] = ""
                else:
                    reason = parse_chat_error_reason(stripped)
                    if reason:
                        pending_chat_error["text"] = reason
                reasons.append(line.strip())
        proc.wait()
    except Exception as exc:
        logger.exception("读取失败项重试进程输出失败: %s", account)
        reason = f"重试异常：{exc}"[:_RETRY_NOTE_MAX]
        for key, _ in items:
            updates.setdefault(key, _failure_update(key, reason))
    finally:
        try:
            if proc.stdout is not None:
                proc.stdout.close()
        except OSError:
            logger.debug("关闭重试进程输出失败", exc_info=True)
    cancelled = combo_retry_cancelled(record_id)
    for key, _ in items:
        if key not in updates:
            if cancelled:
                # 手动停止时子进程是被强行结束的，不能报成异常退出
                updates[key] = ("失败", "已手动停止重试")
                continue
            code = proc.returncode
            updates[key] = _failure_update(key, f"重试进程提前退出（返回码 {code}）")
    return updates


def _terminate_retry_proc(proc) -> None:
    """有界地结束重试子进程及其子进程：terminate → 等待 → kill。

    重试进程是 combo_runner，它会再拉起抽奖/签到/退频道的孙进程。只 terminate
    combo_runner 的话孙进程会继续持有同一个输出管道跑下去，出现「页面已经按
    超时判失败、日志却还在刷新」的割裂状态，所以这里按进程树结束。
    """
    if proc is None:
        return
    try:
        if proc.poll() is None:
            if os.name == "nt":
                subprocess.call(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            else:
                # 独立进程组：按组结束，连孙进程一起带走
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                except (OSError, AttributeError):
                    proc.terminate()
    except OSError:
        logger.debug("终止重试子进程失败", exc_info=True)
    try:
        proc.wait(timeout=_RETRY_KILL_GRACE_SEC)
        return
    except subprocess.TimeoutExpired:
        pass
    except OSError:
        return
    try:
        if os.name == "nt":
            proc.kill()
        else:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except (OSError, AttributeError):
                proc.kill()
    except OSError:
        logger.debug("强制结束重试子进程失败", exc_info=True)
    try:
        proc.wait(timeout=_RETRY_KILL_GRACE_SEC)
    except (subprocess.TimeoutExpired, OSError):
        logger.warning("重试子进程超时后仍未退出: pid=%s", getattr(proc, "pid", "?"))


def _run_retry_batch(
    record_id: str,
    task_name: str,
    groups: dict[str, list[tuple[tuple[str, str], dict]]],
) -> dict[tuple[str, str], tuple[str, str]]:
    """多账号并发执行重试子进程，汇总所有失败项的结果。

    看门狗按「最近一次输出」判定卡死：只要账号还有新日志就继续执行，不会被
    固定时长误杀（账号多、频道多时整批耗时可能远超 5 分钟）。连续
    ``_RETRY_ACCOUNT_TIMEOUT`` 秒无输出才终止该账号的整棵进程树并按失败回写，
    保证重试单元不会长期停在 RUNNING、重试按钮不会永久禁用。
    """
    results: dict[tuple[str, str], tuple[str, str]] = {}
    results_lock = threading.Lock()
    procs: dict[str, subprocess.Popen] = {}
    with _retry_lock:
        job = _retry_jobs.get(record_id)
        cancel = (job or {}).get("cancel")
        if job is not None:
            # 供「停止」直接终止在途子进程，而不必等看门狗下一轮
            job["procs"] = procs
    # 每个账号最近一次收到子进程输出的时间；线程启动时先记一次，
    # 保证「刚启动就卡死」也能被判超时
    heartbeat: dict[str, float] = {account: time.monotonic() for account in groups}
    threads: list[tuple[str, threading.Thread]] = []

    def _worker(account: str, items) -> None:
        try:
            update = _run_account_retry(
                record_id, task_name, account, items, procs, heartbeat
            )
        except Exception as exc:
            logger.exception("重试账号 %s 失败", account)
            reason = f"重试异常：{exc}"[:_RETRY_NOTE_MAX]
            update = dict.fromkeys((key for key, _ in items), ("失败", reason))
        with results_lock:
            results.update(update)

    for account, items in groups.items():
        thread = threading.Thread(
            target=_worker,
            args=(account, items),
            daemon=True,
            name=f"combo-retry-{account}",
        )
        thread.start()
        threads.append((account, thread))
    timed_out: dict[str, str] = {}
    watch_interval = max(
        0.05, min(_RETRY_WATCH_MAX_INTERVAL, _RETRY_ACCOUNT_TIMEOUT / 4)
    )
    while True:
        alive = [
            (account, thread)
            for account, thread in threads
            if account not in timed_out and thread.is_alive()
        ]
        if not alive:
            break
        if cancel is not None and cancel.is_set():
            # 手动停止：结束所有在途进程树后立即收尾，不再等无输出超时
            with _retry_lock:
                running = list(procs.values())
            for proc in running:
                _terminate_retry_proc(proc)
            break
        now = time.monotonic()
        for account, _thread in alive:
            if now - heartbeat.get(account, now) < _RETRY_ACCOUNT_TIMEOUT:
                continue
            timed_out[account] = (
                f"{_RETRY_BATCH_TIMEOUT_NOTE}"
                f"（连续 {int(_RETRY_ACCOUNT_TIMEOUT)} 秒无输出）"
            )
            _terminate_retry_proc(procs.get(account))
        time.sleep(watch_interval)
    cancelled = cancel is not None and cancel.is_set()
    # 终止后给线程一点收尾时间；仍未退出的守护线程不影响本批结果
    for account, thread in threads:
        if account in timed_out or cancelled:
            thread.join(timeout=_RETRY_KILL_GRACE_SEC)
    if cancelled:
        # 收尾期间才登记上的进程再扫一遍，避免停止后仍有子进程在跑
        with _retry_lock:
            leftover = list(procs.values())
        for proc in leftover:
            _terminate_retry_proc(proc)
    with results_lock:
        final = dict(results)
    for account, reason in timed_out.items():
        for key, _ in groups.get(account, []):
            final[key] = ("失败", reason)
    if cancelled:
        for items in groups.values():
            for key, _ in items:
                # 已成功的单元保留真实结果，其余统一按「手动停止」写回
                if final.get(key, ("", ""))[0] != "成功":
                    final[key] = ("失败", "已手动停止重试")
    return final


def _abort_retry_units(
    record_id: str, reason: str, message: str, type_: str = "warning"
) -> None:
    """清空该记录的重试注册，并把在途单元按失败写回。

    这是所有「重试没能真正执行」路径的统一出口：注册表不能留下 QUEUED/
    RUNNING 单元，否则按钮会永久停在「重试进行中」；失败原因写回明细后，
    按钮重新可用并显示最新失败数。
    """
    with _retry_lock:
        job = _retry_jobs.pop(record_id, None)
        keys = list((job or {}).get("units") or {})
        client = (job or {}).get("client")
    if keys:
        _merge_retry_updates(
            record_id, dict.fromkeys(keys, ("失败", reason[:_RETRY_NOTE_MAX]))
        )
    if message:
        _safe_notify(client, message, type_=type_)


def _retry_worker(record_id: str) -> None:
    """重试任务后台线程：原组合任务结束后按批次执行失败项并回写结果。"""
    try:
        waited = False
        deadline = time.monotonic() + _RETRY_WAIT_RUN_TIMEOUT
        while _combo_run_active(record_id):
            waited = True
            with _retry_lock:
                if record_id not in _retry_jobs:
                    # 等待原任务期间被手动停止：清理已由 cancel_combo_retry 完成
                    return
            if time.monotonic() >= deadline:
                _abort_retry_units(
                    record_id,
                    f"{_RETRY_WAIT_EXIT_NOTE}（{int(_RETRY_WAIT_RUN_TIMEOUT)} 秒）",
                    f"等待原组合任务结束超过 {int(_RETRY_WAIT_RUN_TIMEOUT)} 秒，"
                    "失败项重试未执行，请稍后重新点击重试",
                )
                return
            time.sleep(2)
        # 原任务刚结束：等轮询收尾把终态明细写入任务历史，避免覆盖回写结果
        if waited:
            time.sleep(2)
        while True:
            with _retry_lock:
                job = _retry_jobs.get(record_id)
                if job is None:
                    return
                if not job["pending"]:
                    _retry_jobs.pop(record_id, None)
                    return
                keys = list(job["pending"])
                job["pending"] = []
                task_name = str(job.get("task_name") or "")
                client = job.get("client")
                groups: dict[str, list[tuple[tuple[str, str], dict]]] = {}
                built_by_key: dict[tuple[str, str], dict] = {}
                accounts_by_key: dict[tuple[str, str], str] = {}
                for key in keys:
                    built = job["spawned"].get(key)
                    unit = job["units"].get(key)
                    if built is None or unit is None:
                        continue
                    # 保持「排队重试中」：等子进程真正开始执行该项
                    # （输出「>>> 子任务开始」）时再切成「重试中」
                    account = str(unit.get("account") or "")
                    groups.setdefault(account, []).append((key, built))
                    built_by_key[key] = built
                    accounts_by_key[key] = account
                groups.pop("", None)
            if not groups:
                continue
            updates = _run_retry_batch(record_id, task_name, groups)
            merged = _merge_retry_updates(record_id, updates)
            with _retry_lock:
                job_alive = record_id in _retry_jobs
            if not job_alive or combo_retry_cancelled(record_id):
                # 执行期间被手动停止：结果已写回，不再提示「重试完成」或自动重试
                return
            ok = sum(1 for status, _ in updates.values() if status == "成功")
            unfinished = sum(1 for status, _ in updates.values() if status == "未完成")
            bad = len(updates) - ok - unfinished
            # 本轮结果留痕：记录提交数与成功/失败数，供进度页「重试历史」展示
            if merged:
                _append_retry_history(record_id, len(updates), ok, bad)
            msg = f"失败项重试完成：成功 {ok}，失败 {bad}"
            if unfinished:
                msg += f"，未完成 {unfinished}（账号加入被限流，恢复后可再重试）"
            if not merged:
                msg += "（结果写回失败，请刷新页面后重试）"
            if bad:
                first_reason = next(
                    (
                        note
                        for status, note in updates.values()
                        if status == "失败" and note
                    ),
                    "",
                )
                if first_reason:
                    msg += f"；失败原因：{first_reason[:120]}"
            _safe_notify(client, msg, type_="positive" if not bad else "warning")
            # 自动重试：本轮仍失败且预算未用完时，把失败项重新排入下一轮；
            # 写回失败时不再自动重排，避免结果未落地就重复执行
            requeued = (
                _requeue_auto_retry(record_id, updates, built_by_key, accounts_by_key)
                if merged and bad
                else 0
            )
            if requeued:
                with _retry_lock:
                    job = _retry_jobs.get(record_id) or {}
                    left = int(job.get("auto_left") or 0)
                    total = int(job.get("auto_total") or 0)
                round_no = total - left if total else 0
                _safe_notify(
                    client,
                    f"自动重试：仍失败 {requeued} 项，继续第 {round_no}/{total}"
                    " 次自动重试",
                    "warning",
                )
    except Exception as exc:
        logger.exception("失败项重试线程异常: %s", record_id)
        _abort_retry_units(
            record_id,
            f"重试异常：{exc}",
            f"失败项重试异常：{exc}",
            type_="negative",
        )


def _retry_account_skip_reason(account: str) -> str:
    """账号不可重试的具体原因：明确账号名与其期望的会话文件路径。"""
    session_path = Path(".").resolve() / f"{account}.session"
    return f"账号 {account} 的会话文件 {session_path} 不存在（可能已删除或未登录）"


def _retry_sub_skip_reason(sub: dict, workdir) -> str:
    """子任务配置无法构建时的具体原因：指出任务名与对应配置文件。"""
    sub_type = str(sub.get("type") or "")
    task_name = str(sub.get("task") or "")
    if "抽奖" in sub_type:
        path = Path(workdir) / _GIVEAWAY_TASKS_FILE
        return f"抽奖任务「{task_name}」在 {path} 中不存在或配置损坏"
    if "退频道" in sub_type:
        path = Path(workdir) / _LEAVE_TASKS_FILE
        return f"退频道任务「{task_name}」在 {path} 中不存在或配置损坏"
    return (
        f"子任务「{sub_type} · {task_name}」的配置无法构建"
        "（任务配置可能已删除或该类型不支持重试）"
    )


def request_combo_retry(
    view,
    run: dict,
    combo_subs: list[dict],
    units: list[tuple[str, str]],
    client=None,
    auto_retries: int = 0,
) -> int:
    """提交重试，返回实际排入的数量。

    接受仍失败/未完成/被中断的项；任务已结束（含手动停止）时还接受进度矩阵里
    显示为「未开始」的单元，停止后没轮到的账号/子任务也能一并补跑。原组合任务
    还在运行（或刚启动）时先排队，待进程结束后自动执行，避免与运行中的任务
    并发写同一会话与状态。

    ``auto_retries`` > 0 表示由「失败自动重试」发起：本轮结束后若仍有失败项，
    在同一重试任务内自动再重试，直到用完该次数（首次提交算 1 次）。
    手动点击重试不传该参数，只执行一轮。
    """
    record = run.get("record") or {}
    record_id = str(record.get("id") or "")
    if not record_id:
        _safe_notify(client, "该任务缺少记录 ID，无法重试", "warning")
        return 0
    from tg_signer.webui.task_history import load_task_history

    items = load_task_history()
    rec = next((r for r in items if str(r.get("id") or "") == record_id), None)
    if rec is None:
        _safe_notify(
            client,
            "任务记录已被清理，无法重试；请重新运行该组合任务",
            "warning",
        )
        return 0
    # 启动页填写的 QPS 覆盖值随记录保存：重试沿用同一次运行的限速口径
    try:
        raw_qps = rec.get("global_qps_override")
        qps_override = float(raw_qps) if raw_qps is not None else None
    except (TypeError, ValueError):
        qps_override = None
    try:
        raw_account_qps = rec.get("account_qps_override")
        account_qps_override = (
            float(raw_account_qps) if raw_account_qps is not None else None
        )
    except (TypeError, ValueError):
        account_qps_override = None
    if str(rec.get("status") or "") == "运行中" and not _combo_run_active(record_id):
        _safe_notify(
            client,
            "任务仍标记为运行中，但当前服务没有对应进程（可能启动于上次"
            "服务运行期间），无法安全重试",
            "warning",
        )
        return 0
    if not combo_subs:
        _safe_notify(
            client,
            "缺少这次执行的子任务配置（可能服务重启或快照被清理），无法重试",
            "warning",
        )
        return 0
    details = (
        run.get("details")
        if _combo_run_active(record_id)
        else (rec.get("details") or run.get("details") or [])
    )
    allowed_keys = set(combo_failed_units(details or [], combo_subs))
    # 任务已结束/已停止：未开始的单元也属于「还没跑的工作」，一并允许重试
    if not _combo_run_active(record_id) and str(rec.get("status") or "") != "运行中":
        allowed_keys.update(
            combo_unstarted_units({**run, "details": details or []}, combo_subs)
        )
    sub_by_label = {f"{s.get('type')} · {s.get('task')}": s for s in combo_subs if s}
    accepted: list[tuple[tuple[str, str], str, dict]] = []
    skipped: list[str] = []
    seen: set[tuple[str, str]] = set()
    for label, account in units:
        key = (label, account)
        if key in seen or key not in allowed_keys:
            continue
        seen.add(key)
        sub = sub_by_label.get(label)
        if sub is None:
            skipped.append(f"{label}（组合模板中已删除该子任务）")
            continue
        if not _combo_account_available(account):
            skipped.append(_retry_account_skip_reason(account))
            continue
        # 抽奖子任务：按明细里记录的失败/未完成频道收窄重试范围，已成功频道不再重跑
        failed_row = next(
            (
                d
                for d in details or []
                if str(d.get("chat") or "") == label
                and str(d.get("account") or "") == account
                and str(d.get("status") or "") in ("失败", "未完成", "中断")
            ),
            None,
        )
        row_failed = list((failed_row or {}).get("failed_chats") or [])
        row_unfinished = list((failed_row or {}).get("unfinished_chats") or [])
        retry_chats = row_failed + [c for c in row_unfinished if c not in row_failed]
        failed_chats = retry_chats or None
        built = _build_retry_sub(
            sub,
            account,
            view.workdir,
            chats=failed_chats,
            chat_total=(failed_row or {}).get("chat_total"),
            chat_done=(failed_row or {}).get("chat_done"),
            global_qps=qps_override,
            account_qps=account_qps_override,
        )
        if not built:
            skipped.append(_retry_sub_skip_reason(sub, view.workdir))
            continue
        accepted.append((key, account, built))
    if not accepted:
        msg = "没有可重试的失败项"
        if skipped:
            shown = "；".join(skipped[:5])
            msg += "：" + shown
            if len(skipped) > 5:
                msg += f"；等 {len(skipped)} 项"
        _safe_notify(client, msg, "warning")
        return 0
    duplicate_only = False
    start_error = ""
    with _retry_lock:
        job = _retry_jobs.get(record_id)
        auto_total = normalize_auto_retry_times(auto_retries) if auto_retries else 0
        auto_left = max(0, auto_total - 1)
        if job is not None:
            accepted = [a for a in accepted if a[0] not in job["units"]]
            duplicate_only = not accepted
            if auto_total:
                # 已有重试任务（例如运行中手动点过重试）：补足自动重试预算
                job["auto_left"] = max(int(job.get("auto_left") or 0), auto_left)
                job["auto_total"] = max(int(job.get("auto_total") or 0), auto_total)
        if not duplicate_only:
            if job is None:
                job = {
                    "record_id": record_id,
                    "task_name": str(rec.get("task_name") or ""),
                    "units": {},
                    "spawned": {},
                    "pending": [],
                    "thread": None,
                    "client": client,
                    "auto_left": auto_left,
                    "auto_total": auto_total,
                    # 手动停止：取消标记 + 在途子进程表（供「停止」直接结束进程）
                    "cancel": threading.Event(),
                    "procs": {},
                }
                _retry_jobs[record_id] = job
            else:
                job["client"] = client or job.get("client")
            for key, account, built in accepted:
                job["units"][key] = {
                    "state": COMBO_RETRY_QUEUED,
                    "account": account,
                }
                job["spawned"][key] = built
                job["pending"].append(key)
            thread = job.get("thread")
            if thread is None or not thread.is_alive():
                thread = threading.Thread(
                    target=_retry_worker,
                    args=(record_id,),
                    daemon=True,
                    name=f"combo-retry-{record_id}",
                )
                job["thread"] = thread
                try:
                    thread.start()
                except Exception as exc:
                    # 线程起不来时注册表不能留在途标记，否则按钮永久禁用
                    logger.exception("启动失败项重试线程失败: %s", record_id)
                    _retry_jobs.pop(record_id, None)
                    start_error = str(exc)
    if start_error:
        _safe_notify(
            client,
            f"提交重试失败：无法启动重试线程（{start_error}），"
            "已清理排队状态，请重新点击重试",
            "negative",
        )
        return 0
    if duplicate_only:
        _safe_notify(
            client,
            "这些项正在重试或排队中，请勿重复点击",
            "warning",
        )
        return 0
    count = len(accepted)
    active = _combo_run_active(record_id)
    if active:
        msg = f"已加入重试队列（{count} 项）；原组合任务仍在运行，结束后自动开始重试"
    else:
        msg = f"已提交 {count} 项重试"
    if skipped:
        msg += "；已跳过：" + "；".join(skipped[:2])
    _safe_notify(client, msg, "warning" if skipped else "positive")
    return count


def schedule_auto_retry(
    record_id: str, combo_subs: list[dict], workdir, retries
) -> None:
    """组合任务因失败结束：后台自动提交失败项重试（不阻塞轮询回调）。

    ``retries`` 为模板配置的自动重试次数（0=关闭，默认 1）。放到后台线程
    执行，避免在任务收尾的轮询回调里做任务历史读取与子任务配置构建。
    """
    times = normalize_auto_retry_times(retries)
    if times <= 0 or not record_id or not combo_subs:
        return
    threading.Thread(
        target=_auto_retry_worker,
        args=(record_id, [dict(s) for s in combo_subs], str(workdir), times),
        daemon=True,
        name=f"combo-auto-retry-{record_id}",
    ).start()


def _auto_retry_worker(
    record_id: str, combo_subs: list[dict], workdir: str, times: int
) -> None:
    """自动重试后台线程：读取已收尾的记录，重跑仍失败与尚未开始的单元。"""
    try:
        from tg_signer.webui.task_history import load_task_history

        rec = next(
            (r for r in load_task_history() if str(r.get("id") or "") == record_id),
            None,
        )
        if rec is None or str(rec.get("status") or "") != "失败":
            return
        details = rec.get("details") or []
        # 进度快照里有子任务的参与账号映射：任务失败前没轮到的账号/子任务
        # 也一并自动补跑，与手动「重试全部」的口径保持一致
        snap = (load_combo_progress(workdir) or {}).get(record_id) or {}
        run = {
            "record": rec,
            "details": details,
            "procs": snap.get("procs") or [],
            "pending": snap.get("pending") or [],
            "waiting": snap.get("waiting") or [],
            "sub_account_sets": snap.get("sub_account_sets") or {},
        }
        units = combo_retryable_units(run, combo_subs)
        if not units:
            return
        request_combo_retry(
            SimpleNamespace(workdir=workdir),
            run,
            combo_subs,
            units,
            auto_retries=times,
        )
    except Exception:
        logger.exception("组合任务自动重试提交失败: %s", record_id)


# 签到动作代码 -> 描述（见 tg_signer.config.SupportAction）
SIGN_ACTION_DESC = {
    1: "发送普通文本",
    2: "发送Dice emoji",
    3: "点击键盘按钮",
    4: "图片选择选项",
    5: "回复计算题",
}
SCAN_TYPE_DESC = {"channel": "仅频道", "group": "仅群组", "both": "频道+群组"}


def _fmt_param_value(value) -> str:
    """把配置值格式化为可读文本；None/空列表显示为 —，布尔显示为 是/否。"""
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, (list, tuple)):
        if not value:
            return "—"
        if all(isinstance(x, (str, int, float)) for x in value):
            return "、".join(str(x) for x in value)
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _fmt_sign_action(action: dict) -> str:
    desc = SIGN_ACTION_DESC.get(action.get("action"), "未知动作")
    extra = ""
    if action.get("text") is not None:
        extra = f"「{action['text']}」"
    elif action.get("dice") is not None:
        extra = f"「{action['dice']}」"
    return f"{desc}{extra}"


def _sign_config_params(task_name: str, workdir) -> list[tuple[str, str]] | None:
    """签到 (run-once)：signs/<task>/config.json 全部参数。"""
    try:
        payload = load_config("signer", task_name, workdir).payload
    except (FileNotFoundError, ValueError):
        return None
    rows: list[tuple[str, str]] = [
        ("签到时间", str(payload.get("sign_at") or "—")),
        ("随机偏移（秒）", str(payload.get("random_seconds") or 0)),
        ("连续签到间隔（秒）", str(payload.get("sign_interval") or 1)),
    ]
    chats = payload.get("chats") or []
    rows.append(("签到频道数", str(len(chats))))
    titles = channel_title_map(workdir)
    for i, chat in enumerate(chats, 1):
        chat_id = chat.get("chat_id")
        title = titles.get(str(chat_id)) or str(chat.get("name") or "")
        actions = (
            "、".join(_fmt_sign_action(a) for a in (chat.get("actions") or [])) or "—"
        )
        delete_after = chat.get("delete_after")
        lines = [
            f"chat_id: {chat_id}",
            f"动作: {actions}",
            f"动作间隔: {chat.get('action_interval')} 秒",
            f"话题 ID: {chat.get('message_thread_id') or '—'}",
            f"发送后删除: {f'{delete_after} 秒' if delete_after else '—'}",
        ]
        rows.append((f"频道{i}" + (f"·{title}" if title else ""), "\n".join(lines)))
    return rows


def _record_channels(workdir, accounts) -> list[str]:
    """中奖扫描任务：参与记录里出现过的来源频道（缓存 60 秒）。

    进度页每 2 秒重绘，缓存避免反复打开 SQLite。读取失败时按无记录处理。
    """
    key = (str(get_workdir(workdir)), tuple(sorted(str(a) for a in (accounts or []))))
    cached = _RECORD_CHANNELS_CACHE.get(key)
    now = time.monotonic()
    if cached is not None and now - cached[0] < _RECORD_CHANNELS_TTL:
        return cached[1]
    try:
        names = GiveawayState(key[0]).channels(list(key[1]))
    except Exception:
        logger.debug("读取参与记录频道失败", exc_info=True)
        names = []
    _RECORD_CHANNELS_CACHE[key] = (now, names)
    return names


def _giveaway_config_params(task_name: str, workdir) -> list[tuple[str, str]] | None:
    """自动抽奖：giveaway_tasks.json 里对应任务的全部参数。"""
    store = load_task_store(workdir)
    cfg = (store.get("tasks") or {}).get(str(task_name))
    if not isinstance(cfg, dict):
        return None
    titles = channel_title_map(workdir)
    source_type = str(cfg.get("source_type") or "channel")
    is_win = source_type == "win"
    is_bot_like = source_type in ("bot", "win")
    chats = [str(c) for c in (cfg.get("chats") or [])]
    chats_text = "\n".join(
        f"{titles.get(cid)} ({cid})" if titles.get(cid) else cid for cid in chats
    )
    if is_win:
        # 中奖扫描本身不监控频道：展示「有参与记录」的来源频道，数量即记录数
        chats_text = "\n".join(_record_channels(workdir, cfg.get("accounts")))
    bot_username = str(cfg.get("bot_username") or "").lstrip("@")
    if is_bot_like and bot_username:
        bot_text = f"@{bot_username}"
    else:
        bot_text = "全部已知机器人" if is_win else "—"
    max_joins = cfg.get("max_joins")
    return [
        ("账号", _fmt_param_value(cfg.get("accounts"))),
        ("任务类型", giveaway_type_label(cfg)),
        ("监控机器人", bot_text),
        (
            "监控频道/群组",
            chats_text or "—",
        ),
        ("会话目录", str(cfg.get("session_dir") or ".")),
        ("消息关键词", _fmt_param_value(cfg.get("keywords"))),
        ("启动时自动扫描", _fmt_param_value(cfg.get("auto_scan"))),
        ("自动加入频道链接", _fmt_param_value(cfg.get("auto_join"))),
        (
            "参与前随机延迟（秒）",
            f"{cfg.get('delay_min') or 0}–{cfg.get('delay_max') or 0}",
        ),
        ("确认等待（秒）", str(cfg.get("confirm_wait") or 0)),
        ("参与条数上限", str(max_joins) if max_joins else "不限"),
        ("允许重复参与", _fmt_param_value(cfg.get("ignore_history", True))),
        ("中奖识别", _fmt_param_value(cfg.get("win_detect", True))),
        (
            "加入间隔（秒）",
            f"{cfg.get('join_pace_min') or 0}–{cfg.get('join_pace_max') or 0}",
        ),
        (
            "每账号 1 小时/24 小时加入上限",
            (
                f"{cfg.get('join_hourly_cap') or 0} / {cfg.get('join_daily_cap') or 0}"
                "（0=不限）"
            ),
        ),
        ("限流额外缓冲（秒）", str(cfg.get("join_flood_buffer") or 0)),
        (
            "解析间隔（秒）",
            f"{cfg.get('resolve_pace_min') or 0}–{cfg.get('resolve_pace_max') or 0}",
        ),
        (
            "全局调用上限 / 单账号调用上限（全局设置）",
            (
                f"{load_giveaway_global_qps(workdir):g} / "
                f"{load_giveaway_account_qps(workdir):g} 次/秒"
            ),
        ),
        (
            "单账号解析上限 / 同时扫描账号数（全局设置）",
            (
                f"{load_giveaway_resolve_per_minute(workdir)} 次/分钟 / "
                f"{load_giveaway_max_concurrent(workdir)} 账号（0=不限）"
            ),
        ),
        (
            "超时（分钟，全局）",
            f"{load_giveaway_timeout_min(workdir)}（0=不限）",
        ),
    ]


def _leave_config_params(task_name: str, workdir) -> list[tuple[str, str]] | None:
    """批量退频道：webui_leave_tasks.json 里对应任务的全部参数。"""
    task = next(
        (
            t
            for t in (load_leave_tasks(workdir) or [])
            if str(t.get("name")) == task_name
        ),
        None,
    )
    if task is None:
        return None
    scan = str(task.get("scan_types") or "")
    days = task.get("days")
    days_text = "—" if days is None else f"{float(days):g}"
    return [
        ("账号", _fmt_param_value(task.get("accounts"))),
        (
            "不更新天数阈值",
            f"{days_text}（全部）" if days == 0 else days_text,
        ),
        ("扫描范围", SCAN_TYPE_DESC.get(scan, scan or "—")),
        ("跳过置顶对话", _fmt_param_value(task.get("skip_pinned", True))),
        ("包含关键字", _fmt_param_value(task.get("include_keywords"))),
        ("保护关键字", _fmt_param_value(task.get("keywords"))),
        ("自动退出未命中保护项", _fmt_param_value(task.get("auto_leave"))),
    ]


def _sub_config_params(sub: dict, workdir) -> list[tuple[str, str]] | None:
    """按子任务类型加载其绑定任务的完整配置参数；找不到配置时返回 None。"""
    sub_type = str(sub.get("type") or "")
    task_name = str(sub.get("task") or "")
    if "run-once" in sub_type:
        return _sign_config_params(task_name, workdir)
    if "抽奖" in sub_type:
        return _giveaway_config_params(task_name, workdir)
    if "退频道" in sub_type:
        return _leave_config_params(task_name, workdir)
    return None


def _sub_config_params_brief(sub: dict, workdir) -> list[tuple[str, str, str]] | None:
    """进度弹窗用的简略参数：跳过逐账号/逐频道明细，只保留关键项。

    返回 (参数名, 缩略展示, 悬停完整内容) 三元组；无截断时两者相同。
    """
    params = _sub_config_params(sub, workdir)
    if not params:
        return params
    sub_type = str(sub.get("type") or "")
    rows: list[tuple[str, str, str]] = []
    for lbl, val in params:
        # 账号已在子任务卡片上单独展示，不重复
        if lbl == "账号":
            continue
        # 签到：跳过逐频道明细（频道1、频道2…）
        if "run-once" in sub_type and str(lbl).startswith("频道"):
            continue
        # 抽奖：只保留频道/群组（缩略前3个）、消息关键词、参与上限、允许重复参与、超时
        if "抽奖" in sub_type:
            if lbl == "监控频道/群组":
                lines = [ln for ln in str(val).splitlines() if ln.strip()]
                names = [
                    ln.rsplit(" (", 1)[0] if ln.endswith(")") else ln for ln in lines
                ]
                # 空值占位横线不是频道，别算成「共 1 个」
                names = [n for n in names if n and n != "—"]
                total = len(names)
                if total == 0:
                    rows.append((lbl, "—", "—"))
                elif total > 3:
                    short = f"{'、'.join(names[:3])} 等{total}个"
                    rows.append((lbl, short, str(val)))
                else:
                    short = f"{'、'.join(names)}（共 {total} 个）"
                    rows.append((lbl, short, str(val)))
            elif lbl in (
                # 任务类型（频道/群组、百宝箱扫描、中奖扫描）：同一组合里
                # 可能有多个抽奖子任务，必须在进度页直接看出子类型
                "任务类型",
                "监控机器人",
                "消息关键词",
                "参与条数上限",
                "允许重复参与",
                "超时（分钟，全局）",
            ):
                rows.append((lbl, str(val), str(val)))
            continue
        rows.append((lbl, str(val), str(val)))
    return rows


def _leave_task_display(task_name: str, workdir) -> str:
    """退频道任务显示名：带与「批量退频道」tab 一致的序号（N，按创建顺序，最早为 1）。

    仅用于界面展示；执行匹配的 label 保持「类型 · 任务名」不变。
    """
    if not task_name:
        return task_name
    for i, t in enumerate(load_leave_tasks(workdir) or [], 1):
        if str(t.get("name")) == task_name:
            return f"{i}｜{task_name}"
    return task_name


def _find_leave_task(task_name: str, workdir) -> dict | None:
    """按名称查找组合退频道子任务绑定的退频道任务配置。"""
    name = str(task_name or "")
    return next(
        (t for t in (load_leave_tasks(workdir) or []) if str(t.get("name")) == name),
        None,
    )


def _leave_targets(rows: list[dict], skipped: set[str]) -> list[dict]:
    """退频道明细里本次要退出的行：剔除已勾选跳过（skipped）的频道。"""
    return [r for r in rows if str(r.get("key") or "") not in skipped]


def _sub_task_display(sub: dict, workdir) -> str:
    """子任务绑定任务的显示名：退频道任务带序号（不带井号），其余原样。"""
    task_name = str(sub.get("task") or "")
    if "退频道" in str(sub.get("type") or ""):
        return _leave_task_display(task_name, workdir)
    return task_name


def _giveaway_sub_type_text(sub: dict, workdir) -> str:
    """抽奖子任务的任务类型文案（频道/群组、百宝箱扫描、中奖扫描）。

    进度页需要区分同一组合里的多个抽奖子任务；非抽奖子任务返回空串。
    """
    if "抽奖" not in str(sub.get("type") or ""):
        return ""
    cfg = (load_task_store(workdir).get("tasks") or {}).get(str(sub.get("task") or ""))
    return giveaway_type_label(cfg) if isinstance(cfg, dict) else ""


def _giveaway_sub_note(sub: dict, workdir) -> str:
    """抽奖子任务在勾选列表里的补充说明：任务子类型、监控对象、是否允许重复参与。"""
    task_name = str(sub.get("task") or "")
    cfg = (load_task_store(workdir).get("tasks") or {}).get(task_name)
    if not isinstance(cfg, dict):
        return ""
    parts = [giveaway_type_label(cfg)]
    if str(cfg.get("source_type") or "channel") in ("bot", "win"):
        bot = str(cfg.get("bot_username") or "")
        if bot:
            parts.append(f"机器人 @{bot}")
    else:
        chats = giveaway_chats_text(task_name, workdir)
        if chats:
            parts.append(f"监控对象：{chats}")
    parts.append("允许重复参与：" + ("是" if cfg.get("ignore_history", True) else "否"))
    return "｜".join(parts)


def giveaway_chats_text(task_name, workdir: Path | str | None = None) -> str:
    """自动抽奖任务的监控对象文案：优先显示频道/群组名称，未缓存的保留原 id。

    最多展示 5 个，超出时以「等N个」收尾，与「自动抽奖」tab 的展示一致。
    """
    wd = get_workdir(workdir)
    store = load_task_store(wd)
    gcfg = store["tasks"].get(str(task_name)) or {}
    chats = [str(c) for c in (gcfg.get("chats") or []) if c]
    if not chats:
        return ""
    title_map = channel_title_map(wd)
    labels = [title_map.get(c, c) for c in chats]
    text = "、".join(labels[:5])
    if len(labels) > 5:
        text += f" 等{len(labels)}个"
    return text


class ComboTaskBlock:
    """组合任务 tab 面板：历史任务列表、新增任务弹窗、模板配置弹窗、进度弹窗。"""

    STATUS_COLOR = {
        "运行中": "info",
        "重试中": "info",
        "已完成": "positive",
        "失败": "negative",
        "已停止": "grey-6",
    }
    # 进度单元（一个账号的一个子任务）状态配色，进度页各处共用。
    # 按单元自身状态取色：记录级汇总（卡片状态徽章/整体进度条）不覆盖单元颜色。
    UNIT_STATUS_COLOR = {
        "成功": "positive",
        "失败": "negative",
        # 网络中断导致没跑完：既不是成功也不是任务自身失败，用橙色区分
        "未完成": "orange",
        "进行中": "info",
        "重试中": "info",
        "排队重试中": "warning",
        "排队中": "warning",
        "中断": "orange",
        "未开始": "grey-6",
        "等待": "grey-6",  # 兼容旧快照里的「等待」状态
    }
    # 进度矩阵格子里的单字标记：颜色之外再给一层形状，色弱也能分辨
    UNIT_STATUS_GLYPH = {
        "成功": "✓",
        "失败": "✕",
        "未完成": "○",
        "中断": "‖",
        "排队中": "…",
    }
    # 红格点击弹窗的注入点：仅进度页构建时赋值，其他场景保持 None（格子不可点）
    _unit_error_opener: Callable | None = None

    def __init__(self, runner, workdir: Path | str | None = None) -> None:
        self.runner = runner  # TaskRunnerBlock 实例：复用 _launch/_stop_run/账号发现
        self.workdir = workdir
        self._editing_name: str | None = None  # 非 None 表示正在编辑该组合
        # 进度矩阵红格点击后的详情弹窗：由进度页构建时注入（无进度页时为 None）
        self._unit_error_opener: Callable | None = None
        # 连点保护：保存/启动只处理第一次点击，弹窗重新打开时复位
        self._combo_saving = False
        self._new_task_starting = False

        ui.label("选择模板与账号执行；模板在右上角维护。").classes(
            "text-sm text-gray-500 tgs-tab-intro"
        )

        # 顶部操作行与其它 tab 统一：主操作在左，次要操作在右，整行两端对齐
        with ui.row().classes(
            "w-full items-center justify-between gap-2 flex-wrap tgs-tab-actions"
        ):
            ui.button(
                "新增任务",
                icon="add",
                color="primary",
                on_click=lambda: self.open_new_task_dialog(),
            )
            ui.button(
                "任务组合配置",
                icon="settings",
                on_click=lambda: self.open_config_dialog(),
            ).props("outline")

        # 桌面端表格（<=640px 隐藏，改用下方卡片列表），操作列：进度/停止/复制
        self.history_table = (
            ui.table(
                columns=[
                    {
                        "name": "seq",
                        "label": "序号",
                        "field": "seq",
                        "align": "left",
                    },
                    {
                        "name": "status",
                        "label": "状态",
                        "field": "status",
                        "align": "left",
                    },
                    {
                        "name": "task_name",
                        "label": "任务名",
                        "field": "task_name",
                        "align": "left",
                    },
                    {
                        "name": "accounts",
                        "label": "账号",
                        "field": "accounts",
                        "align": "left",
                    },
                    {
                        "name": "start_time",
                        "label": "开始时间",
                        "field": "start_time",
                        "align": "left",
                    },
                    {
                        "name": "duration",
                        "label": "时长",
                        "field": "duration",
                        "align": "left",
                    },
                    {
                        "name": "result",
                        "label": "结果",
                        "field": "result",
                        "align": "left",
                        "style": "min-width: 220px;",
                    },
                    {
                        "name": "actions",
                        "label": "操作",
                        "field": "actions",
                        "align": "left",
                        "classes": "col-actions",
                        "style": "white-space: nowrap;",
                    },
                ],
                rows=[],
                pagination=10,
            )
            .classes("w-full tgs-desktop-table")
            .props("flat dense")
        )
        # 状态列渲染为彩色徽章
        self.history_table.add_slot(
            "body-cell-status",
            '<q-td :props="props">'
            "<q-badge :color=\"props.row.status === '已完成' ? 'positive' : "
            "props.row.status === '失败' ? 'negative' : "
            "props.row.status === '运行中' || props.row.status === '重试中' "
            "? 'info' : 'grey-6'\">"
            "{{ props.row.status }}</q-badge></q-td>",
        )
        # 操作列：进度（所有行）、停止（运行中/重试中）、复制（用该行参数打开新增弹窗）
        self.history_table.add_slot(
            "body-cell-actions",
            '<q-td :props="props" class="col-actions">'
            '<q-btn flat dense color="primary" '
            'label="进度" @click="$parent.$emit(\'progressTask\', props.row)" />'
            "<q-btn v-if=\"props.row.status === '运行中' || "
            'props.row.status === \'重试中\'" flat dense color="negative" '
            'label="停止" @click="$parent.$emit(\'stopTask\', props.row)" />'
            '<q-btn flat dense color="grey-8" '
            'label="复制" @click="$parent.$emit(\'duplicateTask\', props.row)" />'
            "</q-td>",
        )
        self.history_table.on("progressTask", self._on_table_progress)
        self.history_table.on("stopTask", self._on_table_stop)
        self.history_table.on("duplicateTask", self._on_table_duplicate)
        # 移动端（<=640px）卡片列表，桌面端隐藏
        self.history_container = ui.column().classes(
            "w-full gap-2 tgs-mobile-cards mt-1"
        )

        self._build_new_task_dialog()
        self._build_config_dialog()
        self._last_hist_sig: tuple | None = None
        # 进度快照：跟踪运行中的组合任务 id，运行结束/停止时补写最终快照
        self._live_ids: set[str] = set()
        self._live_names: dict[str, str] = {}
        self._snap_sigs: dict[str, tuple] = {}
        self._render_history()
        self._poll_client = ui.context.client
        # 轮询只负责采集输出与落盘进度快照；列表刷新改由 Store 变更订阅驱动，
        # 不再每 2 秒全量解析任务历史
        ui.timer(2.0, self._tick)
        unsub_history = subscribe_task_history(self._on_state_change)
        unsub_progress = subscribe_combo_progress(self._on_state_change)
        self._poll_client.on_delete(unsub_history)
        self._poll_client.on_delete(unsub_progress)

    @classmethod
    def headless(cls, workdir) -> "ComboTaskBlock":
        """构造只用于进度渲染的实例（独立进度页面使用，不构建 tab 界面）。"""
        view = cls.__new__(cls)
        view.workdir = workdir
        view.runner = _SharedRunner()
        view._live_ids = set()
        view._live_names = {}
        view._snap_sigs = {}
        view._combo_saving = False
        view._new_task_starting = False
        return view

    # ---- 数据 ----

    def _load(self) -> list[dict] | None:
        return load_composite_tasks(self.workdir)

    def _save(self, items: list[dict]) -> None:
        save_composite_tasks(items, self.workdir)

    def _combo_history_records(self) -> list[dict]:
        """任务历史里的组合任务记录（最新在前）。"""
        try:
            from tg_signer.webui.sign import load_task_history

            items = load_task_history()
        except Exception:
            logger.debug("读取任务历史失败", exc_info=True)
            return []
        records = [r for r in items if "组合" in str(r.get("task_type") or "")]
        return list(reversed(records))

    # ---- 页面渲染 ----

    def refresh(self) -> None:
        self._render_history()
        if getattr(self.config_dialog, "visible", False):
            self._render_template_list()

    def __call__(self) -> None:
        self.refresh()

    def _record_status(self, rec: dict) -> str:
        """历史记录的状态；运行中任务以内存里的实时状态为准。

        失败项正在重试（或排队等待重试）时显示「重试中」，卡片不再显示「失败」；
        手动停止的记录里「中断」单元重试时同样显示「重试中」；
        重试结束后由回写结果决定最终显示「已完成」还是「失败」。
        """
        rid = str(rec.get("id") or "")
        run = self.runner.runs.get(rid)
        status = (
            str(run["record"].get("status") or rec.get("status") or "未知")
            if run is not None
            else str(rec.get("status") or "未知")
        )
        if status != "运行中" and combo_retry_active_count(rid) > 0:
            return "重试中"
        return status

    def _hist_signature(self, records: list[dict] | None = None) -> tuple:
        """历史列表签名：包含状态与运行中任务的进度，驱动是否需要重渲染。"""
        if records is None:
            records = self._combo_history_records()
        sig = []
        for rec in records:
            rid = str(rec.get("id") or "")
            status = self._record_status(rec)
            entry: list = [rid, status]
            run = self.runner.runs.get(rid)
            if run is not None:
                combo_subs = self._run_subs(run)
                summary = self._progress_summary(run, combo_subs)
                entry.extend(
                    [
                        summary["done"],
                        summary["total"],
                        tuple(summary["counts"].items()),
                    ]
                )
            sig.append(tuple(entry))
        return tuple(sig)

    def _run_progress_text(self, rid: str) -> str | None:
        """运行中任务的进度分数文本（如 "3/10 步 · 30%"）；非运行中返回 None。"""
        run = self.runner.runs.get(rid)
        if run is None:
            return None
        combo_subs = self._run_subs(run)
        summary = self._progress_summary(run, combo_subs)
        done = summary["done"]
        total = summary["total"]
        ratio = done / total * 100 if total else 0
        return f"{done}/{total} 步 · {int(ratio)}%"

    @staticmethod
    def _record_result_text(rec: dict) -> str:
        """历史记录的结果文本；重试成功的旧记录按明细校正进度与失败数。"""
        result_text = str(rec.get("result") or "")
        if "失败项重试后全部成功" in result_text:
            result_text = combo_progress_adjusted_result(rec)
        return result_text

    def _render_history(self) -> None:
        self.history_container.clear()
        records = self._combo_history_records()
        self._last_hist_sig = self._hist_signature(records)
        # 桌面端表格同步行数据（表格自带分页，每页 10 条）；seq 为全量序号（跨页连续）
        table_rows = []
        for idx, rec in enumerate(records):
            rid = str(rec.get("id") or "")
            status = self._record_status(rec)
            result_text = self._record_result_text(rec)
            # 运行中任务：在 result 列最前面附上进度分数
            progress_text = self._run_progress_text(rid)
            if progress_text is not None:
                result_text = (
                    f"进度 {progress_text}\n{result_text}"
                    if result_text
                    else f"进度 {progress_text}"
                )
            # 抽奖子任务的频道成果：任务失败也保留成功数与总频道数
            run = self.runner.runs.get(rid)
            chat_text = giveaway_channel_summary_text(
                (run.get("details") if run is not None else rec.get("details")) or []
            )
            if chat_text:
                result_text = (
                    f"{result_text}\n{chat_text}" if result_text else chat_text
                )
            table_rows.append(
                {
                    "id": rid,
                    "seq": idx + 1,
                    "status": status,
                    "task_name": str(rec.get("task_name") or "-"),
                    "accounts": str(rec.get("accounts") or "—"),
                    "start_time": str(rec.get("start_time") or "—"),
                    "duration": str(rec.get("duration") or "—"),
                    "result": result_text,
                }
            )
        self.history_table.rows = table_rows
        self.history_table.update()
        # 分页：每页 10 条；列表刷新时夹取页码到有效范围，避免越界空白
        page_size = 10
        total = len(records)
        total_pages = max(1, (total + page_size - 1) // page_size)
        page = min(getattr(self, "_hist_page", 0), total_pages - 1)
        self._hist_page = page
        page_records = records[page * page_size : (page + 1) * page_size]

        def _goto(p: int) -> None:
            self._hist_page = min(max(p, 0), total_pages - 1)
            self._render_history()

        with self.history_container:
            if not records:
                ui.label("暂无历史任务，点「新增任务」启动。").classes(
                    "text-sm text-gray-400 tgs-empty"
                )
            for i, rec in enumerate(page_records):
                rid = str(rec.get("id") or "")
                status = self._record_status(rec)
                seq = page * page_size + i + 1  # 全量序号（跨页连续）
                with ui.card().classes("w-full mobile-list-card border"):
                    with ui.row().classes(
                        "w-full items-center gap-2 no-wrap justify-between"
                    ):
                        ui.label(
                            f"任务 #{seq} · {rec.get('task_name') or '-'}"
                        ).classes("text-base font-semibold truncate min-w-0")
                        ui.badge(status).props(
                            f"color={self.STATUS_COLOR.get(status, 'grey-6')}"
                        ).classes("shrink-0")
                    duration = str(rec.get("duration") or "")
                    start_text = str(rec.get("start_time") or "—")
                    time_text = (
                        f"{start_text}（耗时 {duration}）"
                        if duration and duration != "—"
                        else start_text
                    )
                    acc_summary, acc_full = list_field_summary(rec.get("accounts"))
                    mobile_card_fields(
                        [
                            ("开始时间", time_text, True),
                            ("账号", acc_summary, True, True, acc_full),
                        ]
                    )
                    # 运行中任务：卡片上直接显示进度条 + 状态徽章
                    run = self.runner.runs.get(rid)
                    chat_text = giveaway_channel_summary_text(
                        (run.get("details") if run is not None else rec.get("details"))
                        or []
                    )
                    if run is not None:
                        combo_subs = self._run_subs(run)
                        summary = self._progress_summary(run, combo_subs)
                        counts = summary["counts"]
                        # 运行中卡片不再因部分失败把整条进度条染红，
                        # 失败数量看下方徽章；条本身只表示完成度
                        progress_summary(
                            summary["done"],
                            summary["total"],
                            unit="步",
                        )
                        with ui.row().classes(
                            "w-full items-center gap-1 flex-wrap mt-1"
                        ):
                            for key in ("成功", "失败", "未完成", "中断"):
                                cnt = counts.get(key, 0)
                                if cnt:
                                    color = self.UNIT_STATUS_COLOR.get(key, "grey-6")
                                    ui.badge(f"{key} {cnt}").props(
                                        f"color={color} outline"
                                    ).classes("text-xs")
                            if chat_text:
                                ui.badge(chat_text).props("color=teal outline").classes(
                                    "text-xs"
                                )
                    elif rec.get("result"):
                        result_text = self._record_result_text(rec)
                        mobile_card_result(
                            "结果",
                            f"{result_text}\n{chat_text}" if chat_text else result_text,
                        )
                    with ui.row().classes("w-full mobile-card-actions"):
                        if run is not None or combo_retry_active_count(rid):
                            ui.button(
                                "停止",
                                on_click=functools.partial(self._stop, rid),
                            ).props("flat dense color=negative")
                        ui.button(
                            "复制",
                            on_click=lambda r=rec: self._duplicate_from_rec(r),
                        ).props("flat dense color=primary")
                        ui.button(
                            "查看进度",
                            on_click=lambda r=rec: self.open_progress_page(r),
                        ).props("flat dense color=primary")
            # 分页控件：仅超过一页时显示
            if total_pages > 1:
                with ui.row().classes("w-full items-center justify-center gap-1 mt-1"):
                    ui.button(
                        icon="chevron_left", on_click=lambda: _goto(page - 1)
                    ).props("flat round dense").props(
                        "disable" if page <= 0 else ""
                    ).tooltip("上一页")
                    ui.label(
                        f"第 {page + 1} / {total_pages} 页 · 共 {total} 条"
                    ).classes("text-xs text-gray-500")
                    ui.button(
                        icon="chevron_right", on_click=lambda: _goto(page + 1)
                    ).props("flat round dense").props(
                        "disable" if page >= total_pages - 1 else ""
                    ).tooltip("下一页")

    @staticmethod
    def _event_row(e) -> dict | None:
        """从 Quasar 表格事件对象中取出行 dict（事件参数可能被包成 list）。"""
        row = getattr(e, "args", None)
        if isinstance(row, list) and row and isinstance(row[0], dict):
            row = row[0]
        return row if isinstance(row, dict) else None

    def _on_table_progress(self, e) -> None:
        """桌面表格「进度」按钮：打开进度独立页面。"""
        row = self._event_row(e)
        if row:
            self.open_progress_page(row)

    async def _on_table_stop(self, e) -> None:
        """桌面表格「停止」按钮。"""
        row = self._event_row(e)
        if row and row.get("id"):
            await self._stop(str(row["id"]))

    def _on_table_duplicate(self, e) -> None:
        """桌面表格「复制」按钮：用该行参数打开新增任务弹窗。"""
        row = self._event_row(e)
        if row:
            self._duplicate_from_rec(row)

    def _duplicate_from_rec(self, rec: dict) -> None:
        """「复制」：按历史记录参数预填并打开新增组合任务弹窗（账号不预选）。"""
        self.open_new_task_dialog(template=str(rec.get("task_name") or "") or None)

    def _run_subs(self, run: dict) -> list[dict]:
        """本次实际执行的子任务列表；旧启动（无 combo_subs）回退读已保存组合。"""
        subs = run.get("combo_subs")
        if subs is not None:
            return subs
        name = str(run["record"].get("task_name") or "")
        combo = next((c for c in (self._load() or []) if c.get("name") == name), None)
        return (combo or {}).get("subs") or []

    def _sub_run_status(self, sub: dict, run: dict) -> str:
        """聚合各账号单元的状态，得到一个子任务的整体状态（只反映本子任务）。"""
        label = f"{sub.get('type')} · {sub.get('task')}"
        accounts = self._sub_expected_accounts(run, label)
        statuses = [self._acc_sub_status(run, acc, label) for acc in accounts]
        expected = len(statuses)
        ok = statuses.count("成功")
        bad = statuses.count("失败")
        unfinished = statuses.count("未完成")
        interrupted = statuses.count("中断")
        if statuses.count("进行中"):
            return "进行中"
        if expected and ok + bad + unfinished >= expected:
            return "失败" if bad else ("未完成" if unfinished else "成功")
        if expected and interrupted and ok + bad + unfinished + interrupted >= expected:
            return "中断"
        # 任务已结束/已停止：未执行到的账号不会再继续，整体视为中断
        final = str((run.get("record") or {}).get("status") or "") != "运行中"
        if final and interrupted:
            return "中断"
        if final and (ok or bad or unfinished):
            return "失败" if bad else ("未完成" if unfinished else "成功")
        if ok or bad or unfinished or interrupted:
            return "进行中"
        if expected and statuses.count("排队中") == expected:
            return "排队中"
        return "未开始"

    def _sub_accounts_text(self, sub: dict) -> str:
        from tg_signer.webui.data import apply_account_order
        from tg_signer.webui.sign import _combo_sub_accounts

        try:
            accs = apply_account_order(
                _combo_sub_accounts(sub, self.workdir), self.workdir
            )
        except Exception:
            accs = []
        return "、".join(accs) if accs else "未绑定"

    def _progress_summary(self, run: dict, combo_subs: list[dict]) -> dict:
        """整体进度：一步 = 一个账号执行一个子任务，按单元自身状态统计。

        状态取自 ``_acc_sub_status``，因此成功/失败/进行中/排队中/未开始在
        汇总徽章里也能各自区分，而不只是在子任务行里区分。
        """
        labels = [f"{s.get('type')} · {s.get('task')}" for s in combo_subs]
        label_set = set(labels)
        pairs: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()

        def _add(acc: str, label: str) -> None:
            if acc and label in label_set and (acc, label) not in seen:
                seen.add((acc, label))
                pairs.append((acc, label))

        mapped_sets = run.get("sub_account_sets") or {}
        for p in run.get("procs") or []:
            acc = str(p.get("account") or "")
            sub_labels = [lb for lb in (p.get("sub_labels") or []) if lb in label_set]
            # 旧版启动/快照没有 sub_labels 时，按该账号执行全部子任务计
            for lb in sub_labels or labels:
                _add(acc, lb)
        # 尚未启动的账号（本地并发排队 / 跨任务账号排队）也计入总步数
        for acc in list(run.get("waiting") or []) + list(run.get("pending") or []):
            for lb in labels:
                mapped = mapped_sets.get(lb)
                if mapped is None or acc in mapped:
                    _add(str(acc), lb)
        # 快照里保留的参与账号映射：停止后从没启动过的账号也计入「未开始」
        for lb, accs in mapped_sets.items():
            if lb not in label_set:
                continue
            for acc in accs or []:
                _add(str(acc or ""), lb)
        if not run.get("procs"):
            # 旧快照没有进程信息：按明细里出现过的账号兜底
            accounts = {
                str(d.get("account") or "")
                for d in run.get("details") or []
                if d.get("account")
            }
            for acc in accounts:
                for lb in labels:
                    _add(acc, lb)
        counts = dict.fromkeys(
            ("成功", "失败", "未完成", "中断", "进行中", "排队中", "未开始"), 0
        )
        for acc, label in pairs:
            status = self._acc_sub_status(run, acc, label)
            counts[status] = counts.get(status, 0) + 1
        done = counts["成功"] + counts["失败"] + counts["未完成"] + counts["中断"]
        return {"total": len(pairs), "done": done, "counts": counts}

    @staticmethod
    def _correct_result_units(text: str, summary: dict) -> str:
        """把结果文本开头的「进度 a/b」换成快照里的实际单元数。

        早前版本按「子任务数 × 全部账号数」算总步数，历史记录会留下虚高的
        分母（如实际 65 个单元写成 65/72），这里以进度快照为准保持一致。
        文本不是「进度 …」开头（如「服务重启，任务已中断」）时原样返回。
        """
        total = int(summary.get("total") or 0)
        done = int(summary.get("done") or 0)
        if not total or not text.startswith("进度 "):
            return text
        head, sep, tail = text[len("进度 ") :].partition(" · ")
        if "/" not in head:
            return text
        fixed = f"进度 {done}/{total}"
        return f"{fixed}{sep}{tail}" if sep else fixed

    @staticmethod
    def _account_progress(run: dict, combo_subs: list[dict]) -> list[dict]:
        """按账号汇总执行进度：子任务顺序、当前步骤、完成数与进度备注。

        组合任务按账号串行执行子任务，明细行的 chat 即子任务标签。
        """
        labels = [f"{s.get('type')} · {s.get('task')}" for s in combo_subs]
        label_set = set(labels)
        status_by_acc: dict[str, dict[str, str]] = {}
        notes: dict[tuple[str, str], str] = {}
        for d in run.get("details") or []:
            acc = str(d.get("account") or "")
            label = str(d.get("chat") or "")
            if not acc or label not in label_set:
                continue
            status_by_acc.setdefault(acc, {})[label] = str(d.get("status") or "")
            if d.get("note"):
                notes[(acc, label)] = str(d["note"])
        accounts: list[str] = []
        acc_labels: dict[str, list[str]] = {}
        for p in run.get("procs") or []:
            acc = str(p.get("account") or "")
            if acc and acc not in accounts:
                accounts.append(acc)
            sub_labels = [lb for lb in (p.get("sub_labels") or []) if lb in label_set]
            if sub_labels:
                acc_labels[acc] = sub_labels
        # 兼容旧版启动/快照：procs 无 sub_labels 时以明细里出现过的账号与子任务兜底
        for acc in status_by_acc:
            if acc not in accounts:
                accounts.append(acc)
            acc_labels.setdefault(
                acc, [lb for lb in labels if lb in status_by_acc[acc]]
            )
        # 尚未启动的账号（本地并发排队 / 跨任务账号排队）也列出来
        mapped_sets = run.get("sub_account_sets") or {}
        queued_accounts = list(run.get("waiting") or []) + list(
            run.get("pending") or []
        )
        for acc in queued_accounts:
            if not acc or acc in accounts:
                continue
            accounts.append(acc)
            planned = []
            for lb in labels:
                mapped = mapped_sets.get(lb)
                if mapped is None or acc in mapped:
                    planned.append(lb)
            acc_labels[acc] = planned
        # 快照里保留了参与账号映射：停止后从没启动过的账号也要出现在矩阵里
        for lb in labels:
            for acc in mapped_sets.get(lb) or []:
                name = str(acc or "")
                if not name or name in accounts:
                    continue
                accounts.append(name)
                acc_labels[name] = [
                    other
                    for other in labels
                    if (mapped_sets.get(other) is None or name in mapped_sets[other])
                ]
        waiting_set = set(run.get("waiting") or [])
        pending_set = set(run.get("pending") or [])
        entries = []
        for acc in accounts:
            planned = acc_labels.get(acc) or []
            if not planned:
                continue
            per = status_by_acc.get(acc) or {}
            queued_state = (
                "排队中" if acc in waiting_set or acc in pending_set else "未开始"
            )
            statuses = [per.get(lb, queued_state) for lb in planned]
            finished = [
                i
                for i, st in enumerate(statuses)
                if st in ("成功", "失败", "未完成", "中断")
            ]
            done = len(finished)
            total = len(planned)
            current = next((i for i, st in enumerate(statuses) if st == "进行中"), None)
            if current is not None:
                status = "进行中"
                text = f"第 {current + 1}/{total} 步 · {planned[current]}"
                note = notes.get((acc, planned[current]), "")
            else:
                interrupted = sum(1 for st in statuses if st == "中断")
                failed = sum(1 for st in statuses if st == "失败")
                unfinished = sum(1 for st in statuses if st == "未完成")
                if interrupted:
                    status = "中断"
                    text = f"已停止（{interrupted} 个子任务被中断）"
                elif total and done >= total:
                    if failed:
                        status = "失败"
                        text = f"已完成（{failed} 个子任务失败）"
                    elif unfinished:
                        status = "未完成"
                        text = f"已完成（{unfinished} 个子任务网络未完成）"
                    else:
                        status = "成功"
                        text = "已完成"
                elif finished:
                    # 上一步已结束、下一步还没开始：账号仍在运行中
                    status = "进行中"
                    text = f"第 {finished[-1] + 1}/{total} 步已结束，准备下一个"
                elif acc in waiting_set:
                    status = "排队中"
                    holder = _account_queue_holder(acc)
                    text = (
                        f"排队中，等待 {holder}" if holder else "排队中，等待账号空闲"
                    )
                elif acc in pending_set:
                    status = "排队中"
                    text = "排队中，等待并发槽释放"
                else:
                    status = "未开始"
                    text = "未开始"
                note = notes.get((acc, planned[finished[-1]]), "") if finished else ""
            entries.append(
                {
                    "account": acc,
                    "status": status,
                    "text": text,
                    "done": done,
                    "total": total,
                    "note": note,
                    "statuses": statuses,
                }
            )
        return entries

    def _render_run_card(self, run: dict, *, live: bool = True) -> None:
        """渲染任务进度卡片；live=False 时用进度快照展示已停止/已结束的任务。

        日志区不在这里渲染：进度页把它作为常驻元素就地更新，避免轮询重绘时
        整块 DOM 重建，导致移动端日志滚动位置被重置到顶部。
        """
        rec = run["record"]
        if live:
            elapsed = format_duration(max(0, time.time() - run["start_ts"]))
        else:
            elapsed = str(rec.get("duration") or "—")
        combo_subs = self._run_subs(run)
        with ui.card().classes("w-full border tgs-prog-outer"):
            with ui.row().classes(
                "w-full items-center gap-2 no-wrap tgs-prog-head-row"
            ):
                if live:
                    ui.badge("运行中").props("color=info")
                else:
                    # 手动停止的记录重试时，卡片头部同样显示「重试中」，
                    # 不再一直停在「已停止」
                    status = self._record_status(rec)
                    ui.badge(status).props(
                        f"color={self.STATUS_COLOR.get(status, 'grey-6')} outline"
                    )
                ui.label(rec.get("task_name") or "-").classes("text-base font-semibold")
                ui.label(f"账号: {rec.get('accounts', '')}").classes(
                    "text-xs text-gray-600"
                )
            time_text = f"执行时间：{rec.get('start_time') or '—'}　"
            time_text += f"已运行：{elapsed}" if live else f"时长：{elapsed}"
            # 运行时长每秒变化，由进度页就地改写文本，不为刷新时间重建整页
            self._run_elapsed_label = ui.label(time_text).classes(
                "text-xs text-gray-600"
            )
            # 整体进度：一步 = 一个账号执行一个子任务，配进度条与状态徽章
            summary = self._progress_summary(run, combo_subs)
            if not live and rec.get("result"):
                # 已结束任务：进度分数按快照的实际单元数校正，避免早期版本
                # 用「子任务数 × 全部账号数」算出的虚高分母（如 65/72）；
                # 重试成功的旧记录还要把「失败 n」按明细校正
                result_text = str(rec["result"])
                if "失败项重试后全部成功" in result_text:
                    result_text = combo_progress_adjusted_result(
                        {
                            "result": result_text,
                            "details": rec.get("details") or run.get("details") or [],
                        }
                    )
                ui.label(
                    f"结果：{self._correct_result_units(result_text, summary)}"
                ).classes("text-xs text-gray-600")
            counts = summary["counts"]
            # 整体进度：数字汇总 + 账号 × 子任务矩阵（账号进度与子任务进度合一）
            self._render_progress_total(summary)
            self._render_progress_matrix(run, combo_subs)
            # 退频道/抽奖的累计成果（多账号求和，来自子进程日志解析计数）
            sub_types = " ".join(str(s.get("type") or "") for s in combo_subs)
            left_n = sum(
                int((p.get("stats") or {}).get("left_total") or 0)
                for p in run.get("procs") or []
            )
            joined_n = sum(
                int((p.get("stats") or {}).get("joined_total") or 0)
                for p in run.get("procs") or []
            )
            # 抽奖子任务的频道级数字进度：所有账号已完成频道 / 总频道数
            chat_text = giveaway_channel_summary_text(run.get("details"))
            with ui.row().classes("w-full items-center gap-1 flex-wrap mt-1"):
                for key in (
                    "进行中",
                    "成功",
                    "失败",
                    "未完成",
                    "中断",
                    "排队中",
                    "未开始",
                ):
                    if counts.get(key):
                        ui.badge(f"{key} {counts[key]}").props(
                            f"color={self.UNIT_STATUS_COLOR.get(key, 'grey-6')} outline"
                        )
                if left_n and "退频道" in sub_types:
                    ui.badge(f"已退频道 {left_n} 个").props("color=orange outline")
                if joined_n and "抽奖" in sub_types:
                    ui.badge(f"已参与抽奖 {joined_n} 个").props("color=orange outline")
                if chat_text and "抽奖" in sub_types:
                    ui.badge(chat_text).props("color=teal outline")
            # 失败项重试：重跑仍失败/未开始的「子任务 × 账号」，已成功项不重跑
            record_id = str(rec.get("id") or "")
            failed_units = combo_failed_units(run.get("details") or [], combo_subs)
            retry_units = combo_retryable_units(run, combo_subs)
            if record_id and retry_units:
                active = combo_retry_active_count(record_id)
                # 含「未开始」单元时改口径，避免按钮数字与失败徽章对不上
                title = (
                    "重试全部失败项"
                    if len(retry_units) == len(failed_units)
                    else "重试全部失败/未开始项"
                )
                with ui.row().classes("w-full items-center gap-2 flex-wrap mt-1"):
                    if active:
                        ui.button(f"重试进行中（{active} 项）").props(
                            "flat dense color=info disable"
                        )
                    else:
                        holder: dict = {}
                        retry_all_btn = ui.button(
                            f"{title}（{len(retry_units)}）",
                            on_click=lambda h=holder: self._retry_and_lock_button(
                                h,
                                run,
                                combo_subs,
                                retry_units,
                                f"重试进行中（{len(retry_units)} 项）",
                            ),
                        ).props("flat dense color=primary")
                        # 点击回调执行时 holder 已就绪，用于立即禁用按钮
                        holder["btn"] = retry_all_btn
            # 重试历史：每轮重试结束记一条，重开页面/服务重启后仍可查看
            history = [
                h for h in (rec.get("retry_history") or []) if isinstance(h, dict)
            ]
            if history:
                with ui.column().classes("w-full gap-0 mt-1"):
                    ui.label("重试历史").classes("text-xs font-semibold text-gray-700")
                    for i, h in enumerate(history, 1):
                        ok_n = int(h.get("success") or 0)
                        bad_n = int(h.get("failed") or 0)
                        total_n = int(h.get("total") or (ok_n + bad_n))
                        when = str(h.get("time") or "")
                        ui.label(
                            f"第 {i} 次 · {when[5:16] if len(when) >= 16 else when}"
                            f" · 提交 {total_n} 项，成功 {ok_n}，失败 {bad_n}"
                        ).classes("text-[11px] text-gray-500")
            # 子任务卡片：按类型展示绑定任务的参数与各账号执行状态
            ui.label(f"子任务（{len(combo_subs)} 个）").classes(
                "text-sm font-semibold text-gray-800 mt-2"
            )
            with ui.element("div").classes("w-full tgs-combo-sub-grid"):
                for i, sub in enumerate(combo_subs, 1):
                    self._render_subtask_card(run, sub, i)

    def _acc_sub_status(self, run: dict, acc: str, label: str) -> str:
        """某账号在某个子任务上的状态；判定逻辑见 ``combo_cell_status``。"""
        return combo_cell_status(run, acc, label)

    @staticmethod
    def _sub_expected_accounts(run: dict, label: str) -> list[str]:
        """某子任务的参与账号；判定逻辑见 ``combo_sub_expected_accounts``。"""
        return combo_sub_expected_accounts(run, label)

    @staticmethod
    def _render_progress_total(summary: dict) -> None:
        """整体进度数字行（完成数/百分比），不再画单色进度条。"""
        total = int(summary.get("total") or 0)
        done = int(summary.get("done") or 0)
        ratio = done / total if total else 0.0
        with ui.row().classes("w-full items-center gap-2 mt-1"):
            ui.label("整体进度").classes("text-sm font-semibold text-gray-800")
            ui.space()
            ui.label(f"{done}/{total} 步 · {int(ratio * 100)}%").classes(
                "text-xs text-gray-600"
            )

    def _render_progress_matrix(self, run: dict, combo_subs: list[dict]) -> None:
        """进度矩阵：行是账号、列是子任务，账号进度与子任务进度合并到一处。

        每个格子是一个单元（账号 × 子任务），颜色和符号都取单元自身状态，
        失败只染对应格子；账号未参与该子任务时留空，避免被误读成「未开始」。
        """
        if not combo_subs:
            return
        labels = [f"{s.get('type')} · {s.get('task')}" for s in combo_subs]
        entries = self._account_progress(run, combo_subs)
        if not entries:
            ui.label("暂无账号执行记录").classes("text-xs text-gray-400 tgs-empty")
            return
        # 行顺序与「用户管理」页保持一致，不受本任务实际启动先后影响
        from tg_signer.webui.data import apply_account_order

        order = apply_account_order(
            [str(e.get("account") or "") for e in entries], self.workdir
        )
        rank = {name: i for i, name in enumerate(order)}
        entries.sort(key=lambda e: rank.get(str(e.get("account") or ""), len(rank)))
        accounts = [str(e.get("account") or "") for e in entries]
        expected: list[set[str]] = []
        for label in labels:
            members = set(self._sub_expected_accounts(run, label))
            # 旧快照可能没有账号映射：退化为全部账号参与，与旧版展示一致
            expected.append(members or set(accounts))
        with ui.column().classes("w-full gap-1 mt-1 tgs-prog-matrix-wrap"):
            grid = ui.element("div").classes("w-full tgs-prog-matrix")
            grid.style(
                "grid-template-columns: minmax(76px, 130px) "
                f"repeat({len(labels)}, minmax(24px, 40px));"
            )
            with grid:
                ui.label("账号").classes("text-[11px] text-gray-400")
                for idx, (label, members) in enumerate(
                    zip(labels, expected, strict=True), 1
                ):
                    statuses = [
                        self._acc_sub_status(run, acc, label)
                        for acc in accounts
                        if acc in members
                    ]
                    done = sum(
                        1 for st in statuses if st in ("成功", "失败", "未完成", "中断")
                    )
                    head = ui.element("div").classes("tgs-prog-mx-col")
                    with head:
                        ui.label(f"#{idx}").classes("tgs-prog-mx-col-no")
                        ui.label(
                            f"{done}/{len(statuses)}" if statuses else "—"
                        ).classes("tgs-prog-mx-col-count")
                    head.tooltip(f"#{idx} {label}")
                record_id = str((run.get("record") or {}).get("id") or "")
                for entry in entries:
                    acc = str(entry.get("account") or "")
                    status = str(entry.get("status") or "未开始")
                    total = int(entry.get("total") or 0)
                    done = int(entry.get("done") or 0)
                    # 行内单元：失败/未完成/中断项若在重试队列里，按「重试中/排队重试中」展示
                    row_states: list[str] = []
                    for idx, label in enumerate(labels):
                        if acc not in expected[idx]:
                            row_states.append("")
                            continue
                        unit = combo_retry_unit_display(
                            record_id, label, acc, self._acc_sub_status(run, acc, label)
                        )
                        row_states.append(unit)
                    retry_n = sum(
                        1
                        for st in row_states
                        if st in (COMBO_RETRY_RUNNING, COMBO_RETRY_QUEUED)
                    )
                    if retry_n:
                        running = any(st == COMBO_RETRY_RUNNING for st in row_states)
                        status = COMBO_RETRY_RUNNING if running else COMBO_RETRY_QUEUED
                    color = self.UNIT_STATUS_COLOR.get(status, "grey-6")
                    account_cell = ui.element("div").classes("tgs-prog-mx-acc")
                    with account_cell:
                        ui.element("span").classes(f"tgs-prog-mx-dot bg-{color}")
                        with ui.element("div").classes("tgs-prog-mx-acc-text"):
                            ui.label(acc).classes(
                                "text-xs font-medium text-gray-800 truncate"
                            )
                            ui.label(f"{done}/{total} 步 · {status}").classes(
                                "text-[10px] text-gray-500 truncate"
                            )
                    tip = str(entry.get("text") or "")
                    if entry.get("note"):
                        tip = f"{tip}\n{entry['note']}" if tip else str(entry["note"])
                    if tip:
                        account_cell.tooltip(tip)
                    for idx, label in enumerate(labels):
                        if acc not in expected[idx]:
                            # 空白格 = 该账号未被分配到这个子任务（不是「未开始」）
                            ui.label("–").classes(
                                "tgs-prog-cell tgs-prog-cell-na"
                            ).tooltip(f"#{idx + 1} · {label}：该账号未参与")
                            continue
                        unit_status = row_states[idx]
                        cell_color = self.UNIT_STATUS_COLOR.get(unit_status, "grey-6")
                        dark = (
                            " tgs-prog-cell-dark"
                            if cell_color
                            in (
                                "warning",
                                "grey-6",
                            )
                            else ""
                        )
                        if unit_status in (
                            "进行中",
                            COMBO_RETRY_RUNNING,
                            COMBO_RETRY_QUEUED,
                        ):
                            # 不做闪烁/旋转动效，只用图标区分：
                            # 进行中 ▶、重试中 ⟳、排队重试 ⏱
                            icon = {
                                COMBO_RETRY_RUNNING: "autorenew",
                                COMBO_RETRY_QUEUED: "schedule",
                            }.get(unit_status, "play_arrow")
                            cell = ui.element("div").classes(
                                f"tgs-prog-cell bg-{cell_color}{dark}"
                            )
                            with cell:
                                ui.icon(icon).classes("tgs-prog-cell-icon")
                        else:
                            cell = ui.label(
                                self.UNIT_STATUS_GLYPH.get(unit_status, "")
                            ).classes(f"tgs-prog-cell bg-{cell_color}{dark}")
                        cell.tooltip(f"#{idx + 1} · {label}：{unit_status}")
                        # 失败/未完成（含重试中）的格子可点击：查看具体失败频道与原因
                        opener = self._unit_error_opener
                        if opener is not None and unit_status in (
                            "失败",
                            "未完成",
                            COMBO_RETRY_RUNNING,
                            COMBO_RETRY_QUEUED,
                        ):
                            cell.classes("tgs-prog-cell-click")
                            cell.tooltip(
                                f"#{idx + 1} · {label}：{unit_status}（点击查看失败频道）"
                            )
                            cell.on(
                                "click",
                                lambda _=None,
                                a=acc,
                                st=unit_status,
                                lb=label,
                                op=opener: op(a, st, lb, run),
                            )
            legend = "▶ 进行中　⟳ 重试中　⏱ 排队重试"
            if self._unit_error_opener is not None:
                legend += "　点击红/橙格查看失败频道"
            if any(set(accounts) - members for members in expected):
                legend = "「–」= 未参与对应子任务　" + legend
            ui.label(legend).classes("text-[10px] text-gray-400")

    def _render_subtask_card(self, run: dict, sub: dict, idx: int) -> None:
        """子任务卡片：沿用其类型任务的展示字段，并附加各账号执行状态。"""
        label = f"{sub.get('type')} · {sub.get('task')}"
        record_id = str((run.get("record") or {}).get("id") or "")
        accounts = self._sub_expected_accounts(run, label)
        status = self._sub_run_status(sub, run)
        # 手动停止产生的「中断」单元重试时，子任务整体状态也要显示重试中，
        # 不能因为明细里还是「中断」就一直停在中断
        if status != "进行中" and record_id and accounts:
            states = [combo_retry_unit_state(record_id, label, acc) for acc in accounts]
            if COMBO_RETRY_RUNNING in states:
                status = COMBO_RETRY_RUNNING
            elif COMBO_RETRY_QUEUED in states:
                status = COMBO_RETRY_QUEUED
        color = self.UNIT_STATUS_COLOR.get(status, "grey-6")
        with ui.card().classes("w-full border gap-1 tgs-combo-sub-card"):
            with ui.row().classes("w-full items-center gap-2 tgs-prog-sub-row"):
                ui.badge(str(idx)).props(f"color={color}")
                ui.label(str(sub.get("type") or "子任务")).classes(
                    "text-sm font-semibold tgs-prog-sub-title"
                )
                sub_type_text = _giveaway_sub_type_text(sub, self.workdir)
                if sub_type_text:
                    ui.badge(sub_type_text).props("color=teal-6 outline")
                ui.space()
                if "退频道" in str(sub.get("type") or ""):
                    ui.button(
                        "明细",
                        on_click=lambda s=sub: self._open_leave_detail(s),
                    ).props("flat dense color=primary")
                ui.badge(status).props(f"color={color} outline")
            ui.label(_sub_task_display(sub, self.workdir)).classes(
                "text-xs font-medium text-gray-700"
            )
            try:
                params = _sub_config_params_brief(sub, self.workdir) or []
            except Exception:
                params = []
            for lbl, short, full in params:
                with ui.row().classes("w-full items-start gap-2 tgs-prog-param-row"):
                    ui.label(lbl).classes(
                        "text-xs text-gray-500 shrink-0 tgs-prog-param-label"
                    )
                    value = ui.label(short).classes(
                        "text-xs text-gray-800 flex-grow tgs-prog-param-value"
                    )
                    if full != short:
                        value.tooltip(f"{lbl}（全部）：\n{full}")
            if not accounts:
                ui.label("未绑定账号").classes("text-xs text-gray-400")
                return
            combo_subs = run.get("combo_subs") or []
            with ui.column().classes("w-full gap-0 mt-1"):
                for acc in accounts:
                    acc_status = self._acc_sub_status(run, acc, label)
                    note = next(
                        (
                            str(d.get("note") or "")
                            for d in run.get("details") or []
                            if d.get("chat") == label
                            and str(d.get("account") or "") == acc
                            and d.get("note")
                        ),
                        "",
                    )
                    # 失败/未完成/被中断，以及停止后没轮到的「未开始」单元都能单独重试
                    retryable = combo_unit_retryable(run, acc_status)
                    row_class = "w-full items-center gap-1 tgs-prog-acc-row"
                    if retryable:
                        row_class += " flex-wrap"
                    # 该失败项正在重试时，徽章同步显示「重试中/排队重试中」，
                    # 不再只把按钮改成禁用态，避免看起来仍是「失败」
                    retry_state = (
                        combo_retry_unit_state(record_id, label, acc)
                        if retryable and record_id
                        else ""
                    )
                    shown_status = retry_state or acc_status
                    shown_color = self.UNIT_STATUS_COLOR.get(shown_status, "grey-6")
                    with ui.row().classes(row_class):
                        ui.icon("person").classes("text-xs text-gray-400")
                        ui.label(acc).classes("text-xs text-gray-800")
                        if note:
                            ui.label(note).classes("text-xs font-medium text-gray-500")
                        ui.space()
                        if retryable and record_id:
                            if retry_state:
                                ui.button(retry_state).props(
                                    "flat dense color=info disable"
                                ).classes("tgs-retry-btn")
                            else:
                                holder: dict = {}
                                retry_btn = (
                                    ui.button(
                                        "重试",
                                        on_click=lambda h=holder,
                                        r=run,
                                        s=combo_subs,
                                        a=acc,
                                        lb=label: self._retry_and_lock_button(
                                            h,
                                            r,
                                            s,
                                            [(lb, a)],
                                            COMBO_RETRY_QUEUED,
                                        ),
                                    )
                                    .props("flat dense color=primary")
                                    .classes("tgs-retry-btn")
                                )
                                holder["btn"] = retry_btn
                        ui.badge(shown_status).props(f"color={shown_color} outline")

    def _open_leave_detail(self, sub: dict) -> None:
        """打开退频道子任务的明细弹窗（仅进度页注册了开启器）。"""
        opener = getattr(self, "_leave_detail_opener", None)
        if opener is None:
            ui.notify("请在任务进度页查看退频道明细", type="warning")
            return
        opener(sub)

    def _request_retry(
        self, run: dict, combo_subs: list[dict], units: list[tuple[str, str]]
    ) -> int:
        """按钮入口：任何异常都转成提示，不影响进度页轮询与页面本身。"""
        try:
            try:
                client = ui.context.client
            except Exception:
                client = None
            return request_combo_retry(self, run, combo_subs, units, client=client)
        except Exception as exc:
            logger.exception("提交失败项重试失败")
            ui.notify(f"提交重试失败：{exc}", type="negative")
            return 0

    def _retry_and_lock_button(
        self,
        holder: dict,
        run: dict,
        combo_subs: list[dict],
        units: list[tuple[str, str]],
        queued_text: str,
    ) -> None:
        """点击后立即把按钮切成排队/禁用态，避免轮询前连点产生重复请求。"""
        count = self._request_retry(run, combo_subs, units)
        if not count:
            return
        btn = holder.get("btn")
        if btn is None:
            return
        try:
            btn.set_text(queued_text)
            btn.set_enabled(False)
        except Exception:
            logger.debug("更新重试按钮状态失败", exc_info=True)

    def _tick(self) -> None:
        """每 2 秒轮询：采集子进程输出并落盘进度快照（列表刷新走订阅）。"""
        # 页面不可见或已切到其他 tab 时跳过，切回后自动恢复
        if not should_poll(self._poll_client, "combo"):
            return
        # 进度快照落盘：运行中每 2 秒更新，停止/结束后保留最终状态
        self._sync_progress_snapshots()
        # 失败项重试的排队/进行/结束不改任务历史，仅靠订阅收不到通知；
        # 这里按签名比较补一次重绘，让卡片状态及时在「失败 ↔ 重试中」间切换
        self._on_state_change()

    def _on_state_change(self) -> None:
        """Store 变更订阅回调：任务历史/组合进度变化时按签名决定是否重渲染。"""
        if not should_poll(self._poll_client, "combo"):
            return
        hist_sig = self._hist_signature()
        if hist_sig != self._last_hist_sig:
            self._last_hist_sig = hist_sig
            self._render_history()

    def _render_template_list(self) -> None:
        self.template_container.clear()
        items = self._load()
        # 从任务历史中找每个组合最近一次执行记录（避免与 sign.py 循环导入，延迟导入）
        last_runs: dict[str, dict] = {}
        try:
            from tg_signer.webui.sign import load_task_history

            for rec in reversed(load_task_history()):
                if "组合" not in str(rec.get("task_type") or ""):
                    continue
                name = str(rec.get("task_name") or "")
                if name and name not in last_runs:
                    last_runs[name] = rec
        except Exception:
            logger.debug("读取任务历史失败", exc_info=True)
        with self.template_container:
            if items is None:
                # 读取失败与「暂无模板」分开提示：损坏/不可读的文件不再被当成空列表
                with ui.column().classes(
                    "w-full items-center justify-center gap-3 tgs-empty"
                ):
                    ui.label("组合任务模板读取失败，请检查文件后重试").classes(
                        "text-sm text-gray-500"
                    )
                    ui.button(
                        "重新加载", icon="refresh", on_click=self._render_template_list
                    )
                return
            if not items:
                ui.label("暂无模板，点「新增组合任务模板」创建。").classes(
                    "text-sm text-gray-400 tgs-empty"
                )
            # 抽奖子任务行展示「是否重复参与」：读一次任务库避免逐卡片重复读盘
            try:
                give_cfgs = load_task_store(self.workdir).get("tasks") or {}
            except Exception:
                logger.debug("读取抽奖任务配置失败", exc_info=True)
                give_cfgs = {}
            for c in items:
                name = str(c.get("name") or "")
                subs = c.get("subs") or []
                with ui.card().classes("w-full border"):
                    with ui.row().classes("w-full items-center gap-2 no-wrap"):
                        ui.label(name).classes("text-base font-semibold")
                        ui.badge(f"{len(subs)} 个子任务").props("color=grey-6 outline")
                        auto_times = normalize_auto_retry_times(
                            c.get("auto_retry_times")
                        )
                        ui.badge(
                            "自动重试关闭"
                            if auto_times <= 0
                            else f"自动重试 {auto_times} 次"
                        ).props("color=grey-6 outline")
                        ui.space()
                        ui.button(
                            "编辑", on_click=lambda cc=c: self.open_combo_dialog(cc)
                        ).props("flat dense color=grey-8")
                        ui.button(
                            "删除", on_click=lambda n=name: self._confirm_delete(n)
                        ).props("flat dense color=negative")
                    with ui.column().classes("w-full gap-0 mt-1"):
                        for i, s in enumerate(subs, 1):
                            text = (
                                f"{i}. {s.get('type', '')} · "
                                f"{_sub_task_display(s, self.workdir)}"
                            )
                            if "抽奖" in str(s.get("type") or ""):
                                chats_text = giveaway_chats_text(
                                    s.get("task"), self.workdir
                                )
                                if chats_text:
                                    text += f"｜监控对象：{chats_text}"
                                cfg = give_cfgs.get(str(s.get("task") or ""))
                                if isinstance(cfg, dict):
                                    allow = (
                                        "是"
                                        if cfg.get("ignore_history", True)
                                        else "否"
                                    )
                                    text += f"｜允许重复参与：{allow}"
                            ui.label(text).classes("text-sm text-gray-700")
                    last = last_runs.get(name)
                    if last is not None:
                        ui.label(
                            f"执行时间：{last.get('start_time') or '—'}　"
                            f"执行时长：{last.get('duration') or '—'}"
                            f"　（{last.get('status') or '未知'}）"
                        ).classes("text-xs text-gray-600")
                    created = str(c.get("created_at") or "")
                    if created:
                        ui.label(f"创建于 {created}").classes("text-xs text-gray-400")

    async def _stop(self, run_id: str) -> None:
        outcome, _record = await self._stop_shared(run_id)
        if outcome == "retry_stopped":
            ui.notify("已停止失败项重试", type="positive")
        self._render_history()

    async def _stop_shared(self, run_id: str) -> tuple[str, dict | None]:
        """停止任务并落盘终态快照；返回 (结果, 记录)，供历史列表与进度页面共用。

        原组合任务已结束、只剩失败项在重试时，停止的是重试任务本身，
        返回 ``retry_stopped``。
        """
        run = self.runner.runs.get(run_id)
        if run is None:
            cancelled = await stop_with_feedback(lambda: cancel_combo_retry(run_id))
            if cancelled:
                return "retry_stopped", None
        else:
            # 停止前先落盘一次，确保中断前的明细与日志被保留
            self._persist_snapshot(self._build_snapshot(run), force=True)
        outcome, record = await stop_with_feedback(
            lambda: self.runner._stop_run(run_id)
        )
        # _stop_run 在线程里执行、不碰界面；停止结果落地（刷新主控台表格与
        # 状态、提示）必须回到事件循环里做，否则拿不到 slot 上下文
        apply_result = getattr(self.runner, "_apply_stop_result", None)
        if apply_result is not None:
            try:
                apply_result(run_id, outcome, record)
            except Exception:
                logger.debug("组合任务停止结果刷新失败", exc_info=True)
        if outcome == "stopped":
            # 排队的失败项重试会在原任务结束后自动开始，这里一并取消，
            # 避免用户点了「停止」之后重试又跑起来
            await asyncio.to_thread(cancel_combo_retry, run_id)
            self._finalize_snapshot(run_id)
        self._live_ids.discard(run_id)
        return outcome, record

    # ---- 进度快照：任务停止/结束后仍可继续查看 ----

    @staticmethod
    def _record_brief(rec: dict) -> dict:
        """任务历史记录里用于展示/快照的字段（不含明细，避免重复存储）。"""
        return {
            "id": str(rec.get("id") or ""),
            "task_type": str(rec.get("task_type") or ""),
            "task_name": str(rec.get("task_name") or ""),
            "accounts": str(rec.get("accounts") or ""),
            "status": str(rec.get("status") or ""),
            "start_time": str(rec.get("start_time") or ""),
            "duration": str(rec.get("duration") or ""),
            "result": str(rec.get("result") or ""),
            # 重试历史随快照保留：任务结束/重开进度的页面仍能看到历次重试结果
            "retry_history": [
                dict(e) for e in rec.get("retry_history") or [] if isinstance(e, dict)
            ],
        }

    def _combo_log_lines(
        self, task_name: str, limit: int = COMBO_PROGRESS_LOG_LINES
    ) -> list[str]:
        """本组合任务的运行日志（共享输出缓冲按任务名前缀过滤，最多 limit 行）。"""
        if not task_name:
            return []
        prefix = f"[{task_name}:"
        lines = [line for line in self.runner.output_lines if line.startswith(prefix)]
        return lines[-limit:]

    def _build_snapshot(self, run: dict) -> dict:
        rec = run.get("record") or {}
        return {
            "id": str(rec.get("id") or ""),
            "record": self._record_brief(rec),
            "details": [dict(d) for d in run.get("details") or []],
            "procs": [
                {
                    "account": str(p.get("account") or ""),
                    "sub_labels": [str(x) for x in (p.get("sub_labels") or [])],
                    # 抽奖频道列表与已成功频道：刷新后进程超时收尾仍能算出失败频道
                    "sub_chat_lists": {
                        str(k): [str(x) for x in v]
                        for k, v in (p.get("sub_chat_lists") or {}).items()
                    },
                    # 保留退频道/抽奖累计计数，任务结束后进度页仍可展示
                    "stats": {
                        k: (p.get("stats") or {}).get(k)
                        for k in (
                            "left_total",
                            "joined_total",
                            "sub_joined",
                            "sub_rounds",
                            "chat_ok",
                        )
                        if (p.get("stats") or {}).get(k)
                    },
                }
                for p in run.get("procs") or []
            ],
            "combo_subs": [dict(s) for s in run.get("combo_subs") or []],
            # 排队信息随快照保留：刷新/重开进度页时仍能显示排队中与未开始
            "pending": [str(a) for a in run.get("pending") or []],
            "waiting": [str(a) for a in run.get("waiting") or []],
            # 每个子任务的参与账号：排队中的账号也能落到对应子任务卡片
            "sub_account_sets": {
                str(k): [str(a) for a in v]
                for k, v in (run.get("sub_account_sets") or {}).items()
            },
            "start_ts": float(run.get("start_ts") or time.time()),
            "logs": self._combo_log_lines(str(rec.get("task_name") or "")),
        }

    @staticmethod
    def _snapshot_sig(snap: dict) -> tuple:
        """快照内容指纹，未变化时跳过落盘（日志每多一行会触发更新）。"""
        logs = snap.get("logs") or []
        return (
            str((snap.get("record") or {}).get("status") or ""),
            tuple(
                (
                    str(d.get("chat") or ""),
                    str(d.get("account") or ""),
                    str(d.get("status") or ""),
                    str(d.get("note") or ""),
                    # 失败原因变化也要落盘，否则点击红格看到的还是旧原因
                    str(sorted((d.get("chat_errors") or {}).items())),
                )
                for d in snap.get("details") or []
            ),
            len(logs),
            str(logs[-1])[:80] if logs else "",
        )

    def _persist_snapshot(self, snap: dict, *, force: bool = False) -> None:
        rid = str(snap.get("id") or "")
        if not rid:
            return
        sig = self._snapshot_sig(snap)
        if not force and self._snap_sigs.get(rid) == sig:
            return
        store = load_combo_progress(self.workdir) or {}
        store[rid] = {**snap, "updated_at": time.time()}
        if len(store) > COMBO_PROGRESS_LIMIT:
            ordered = sorted(
                store.items(),
                key=lambda kv: float((kv[1] or {}).get("updated_at") or 0),
            )
            for key, _ in ordered[: len(store) - COMBO_PROGRESS_LIMIT]:
                store.pop(key, None)
        try:
            save_combo_progress(store, self.workdir)
        except OSError:
            logger.debug("写入组合任务进度快照失败", exc_info=True)
            return
        self._snap_sigs[rid] = sig

    def _sync_progress_snapshots(self) -> None:
        """每轮轮询：运行中的组合任务落盘快照，刚结束的运行补写终态快照。"""
        # 组合任务通常在「组合任务」tab 启动，签到页的日志轮询不会运行；
        # 这里主动收集子进程输出，进度页与快照才有日志可读
        self.runner.drain_output()
        # 运行收尾同样与 tab / 页面可见性无关：任务在本页结束时也要先落终态，
        # 否则运行记录永远停在「运行中」，失败项重试队列会一直排队不开始
        finalize = getattr(self.runner, "finalize_finished_runs", None)
        if finalize is not None:
            try:
                finalize(combo_only=True)
            except Exception:
                logger.debug("组合任务终态收尾失败", exc_info=True)
        live: dict[str, dict] = {}
        for rid, run in list(self.runner.runs.items()):
            rec = run.get("record") or {}
            if "组合" not in str(rec.get("task_type") or ""):
                continue
            live[rid] = run
            self._persist_snapshot(self._build_snapshot(run))
        for rid in list(self._live_ids):
            if rid not in live:
                self._finalize_snapshot(rid)
        self._live_ids = set(live)
        self._live_names = {
            rid: str((run.get("record") or {}).get("task_name") or "")
            for rid, run in live.items()
        }

    def _finalize_snapshot(self, rid: str) -> None:
        """运行结束/停止：用任务历史里的终态明细补写快照，日志沿用运行期间采集的。"""
        name = self._live_names.pop(rid, "")
        rec = next(
            (r for r in self._combo_history_records() if str(r.get("id") or "") == rid),
            None,
        )
        if rec is None:
            return
        store = load_combo_progress(self.workdir) or {}
        snap = store.get(rid) or {}
        if not name:
            name = str(rec.get("task_name") or "")
        # 无历史快照且记录里也没有明细（如服务重启前的孤儿任务）：不造空快照
        if not snap and not rec.get("details"):
            return
        self._persist_snapshot(
            {
                "id": rid,
                "record": self._record_brief(rec),
                "details": [
                    dict(d) for d in (rec.get("details") or snap.get("details") or [])
                ],
                "procs": snap.get("procs") or [],
                "combo_subs": snap.get("combo_subs") or [],
                # 保留每个子任务的参与账号（含停止时还没启动的账号）：停止后
                # 这些单元仍以「未开始」展示，并可一并重试
                "sub_account_sets": snap.get("sub_account_sets") or {},
                "start_ts": float(snap.get("start_ts") or time.time()),
                "logs": snap.get("logs") or self._combo_log_lines(name),
            },
            force=True,
        )

    def _snapshot_run_view(self, rec: dict) -> dict | None:
        """把历史记录 + 进度快照拼成与运行中一致的展示结构；无快照时返回 None。"""
        rid = str(rec.get("id") or "")
        snap = (load_combo_progress(self.workdir) or {}).get(rid)
        if not snap:
            return None
        details = rec.get("details") or snap.get("details") or []
        procs = snap.get("procs") or []
        if not procs:
            # 旧快照没有进程信息：按明细里的账号兜底
            procs = [
                {"account": acc, "sub_labels": []}
                for acc in dict.fromkeys(
                    str(d.get("account") or "") for d in details if d.get("account")
                )
            ]
        return {
            "record": {**(snap.get("record") or {}), **rec},
            "details": [dict(d) for d in details],
            "procs": procs,
            "combo_subs": snap.get("combo_subs") or [],
            # 任务已结束/已停止：排队条目随停止一起取消，不再显示「排队中」，
            # 这些账号的单元按「未开始」展示并可一并重试
            "pending": []
            if str(rec.get("status") or "") != "运行中"
            else [str(a) for a in snap.get("pending") or []],
            "waiting": []
            if str(rec.get("status") or "") != "运行中"
            else [str(a) for a in snap.get("waiting") or []],
            "sub_account_sets": snap.get("sub_account_sets") or {},
            "start_ts": float(snap.get("start_ts") or time.time()),
            "logs": snap.get("logs") or [],
        }

    def _confirm_delete(self, name: str) -> None:
        with (
            ui.dialog().props("transition-show=fade transition-hide=fade") as dlg,
            ui.card(),
        ):
            add_dialog_close_button(dlg)
            ui.label(f"确定删除组合任务模板「{name}」？").classes("text-base")
            with ui.row().classes("w-full justify-end gap-2"):
                ui.button("取消", on_click=dlg.close).props("outline")
                ui.button(
                    "删除",
                    color="negative",
                    on_click=lambda: self._delete(name, dlg),
                )
        dlg.open()

    def _delete(self, name: str, dlg) -> None:
        items = [c for c in (self._load() or []) if c.get("name") != name]
        self._save(items)
        dlg.close()
        self._render_template_list()
        ui.notify(f"已删除组合任务模板: {name}", type="positive")

    # ---- 创建/编辑弹窗 ----

    def _build_combo_dialog(self) -> None:
        with (
            ui.dialog().props(
                "transition-show=fade transition-hide=fade"
            ) as self.combo_dialog,
            ui.card().classes("w-full max-w-2xl"),
        ):
            add_dialog_close_button(self.combo_dialog)
            self.combo_title = ui.label("新增组合任务").classes("text-lg font-semibold")
            ui.label("已有任务按顺序组合，账号之间并行。").classes(
                "text-xs text-gray-500"
            )
            self.combo_name_input = ui.input(label="组合名称").classes("w-full")
            self.combo_auto_retry_input = ui.number(
                label="失败自动重试次数（0=关闭）",
                value=COMBO_AUTO_RETRY_DEFAULT,
                min=0,
                max=COMBO_AUTO_RETRY_MAX,
                step=1,
                precision=0,
            ).classes("w-full")
            ui.label(
                "任务因失败结束后，自动重试失败的「子任务 × 账号」；默认 1 次。"
            ).classes("text-xs text-gray-500")
            ui.label("子任务（按添加顺序执行，可用箭头调整）").classes(
                "text-sm text-gray-600"
            )
            self.combo_subs_container = ui.column().classes("w-full gap-2")
            self._combo_subs: list[dict] = []
            with ui.row().classes("w-full gap-2"):
                ui.button(
                    "添加子任务",
                    icon="add",
                    on_click=self._add_combo_sub_row,
                ).props("outline dense")
            with ui.row().classes("gap-2 justify-end w-full"):
                ui.button("取消", on_click=self.combo_dialog.close).props("outline")
                self.combo_save_btn = ui.button(
                    "保存", color="primary", on_click=self._save_combo
                )

    def open_combo_dialog(
        self, combo: dict | None = None
    ) -> None:  # tgs-io-allow: 对话框打开时一次性读取
        """打开创建（combo=None）或编辑（传入已有组合）弹窗。"""
        self._editing_name = str(combo.get("name")) if combo else None
        # 连点保护复位：每次打开弹窗都允许提交一次
        self._combo_saving = False
        self.combo_save_btn.enable()
        self.combo_title.text = (
            f"编辑组合任务: {self._editing_name}" if combo else "新增组合任务"
        )
        self.combo_name_input.value = self._editing_name or ""
        self.combo_auto_retry_input.set_value(
            normalize_auto_retry_times(
                combo.get("auto_retry_times") if combo else COMBO_AUTO_RETRY_DEFAULT
            )
        )
        if combo:
            self._combo_subs = [
                {
                    "type": str(s.get("type") or COMBO_SUB_TYPES[0]),
                    "task": s.get("task"),
                }
                for s in (combo.get("subs") or [])
            ] or [self._new_combo_sub()]
        else:
            self._combo_subs = [self._new_combo_sub()]
        self._render_combo_sub_rows()
        self.combo_dialog.open()

    @staticmethod
    def _new_combo_sub() -> dict:
        return {"type": COMBO_SUB_TYPES[0], "task": None}

    def _render_combo_sub_rows(self) -> None:
        self.combo_subs_container.clear()
        with self.combo_subs_container:
            if not self._combo_subs:
                ui.label("还没有子任务，点击「添加子任务」").classes(
                    "text-sm text-gray-400"
                )
            for i, item in enumerate(self._combo_subs):
                with ui.row().classes("w-full items-center gap-2 flex-wrap"):
                    ui.badge(str(i + 1)).props("color=primary")
                    ui.select(
                        COMBO_SUB_TYPES,
                        value=item["type"],
                        label="子任务类型",
                        on_change=lambda e, it=item: self._combo_sub_type_changed(
                            it, e.value
                        ),
                    ).classes("min-w-[200px]")
                    task_sel = ui.select(
                        self.runner._get_combo_task_names(item["type"]),
                        value=item.get("task"),
                        label="选择任务",
                        with_input=True,
                        on_change=lambda e, it=item: it.__setitem__("task", e.value),
                    ).classes("min-w-[180px] flex-grow")
                    item["task_select"] = task_sel
                    ui.button(
                        icon="keyboard_arrow_up",
                        on_click=lambda idx=i: self._move_combo_sub_row(idx, -1),
                    ).props("flat dense").tooltip("上移")
                    ui.button(
                        icon="keyboard_arrow_down",
                        on_click=lambda idx=i: self._move_combo_sub_row(idx, 1),
                    ).props("flat dense").tooltip("下移")
                    ui.button(
                        icon="delete",
                        on_click=lambda idx=i: self._remove_combo_sub_row(idx),
                    ).props("flat dense color=negative").tooltip("删除")
        self.combo_subs_container.update()

    def _combo_sub_type_changed(self, item: dict, value: str) -> None:
        item["type"] = value
        item["task"] = None
        sel = item.get("task_select")
        if sel is not None:
            sel.options = self.runner._get_combo_task_names(value)
            sel.value = None
            sel.update()

    def _add_combo_sub_row(self) -> None:
        self._combo_subs.append(self._new_combo_sub())
        self._render_combo_sub_rows()

    def _remove_combo_sub_row(self, idx: int) -> None:
        if 0 <= idx < len(self._combo_subs):
            self._combo_subs.pop(idx)
            self._render_combo_sub_rows()

    def _move_combo_sub_row(self, idx: int, delta: int) -> None:
        new_idx = idx + delta
        if 0 <= idx < len(self._combo_subs) and 0 <= new_idx < len(self._combo_subs):
            subs = self._combo_subs
            subs[idx], subs[new_idx] = subs[new_idx], subs[idx]
            self._render_combo_sub_rows()

    def _save_combo(self) -> None:
        """保存弹窗内容：连点两次只处理第一次。"""
        if self._combo_saving:
            return
        self._combo_saving = True
        self.combo_save_btn.disable()
        if not self._save_combo_now():
            self._combo_saving = False
            self.combo_save_btn.enable()

    def _save_combo_now(self) -> bool:
        """真正保存；返回 True 表示已保存并关闭弹窗。"""
        name = (self.combo_name_input.value or "").strip()
        if not name:
            ui.notify("请填写组合名称", type="warning")
            return False
        if not self._combo_subs:
            ui.notify("请至少添加一个子任务", type="warning")
            return False
        subs = [{"type": it["type"], "task": it.get("task")} for it in self._combo_subs]
        missing = [i + 1 for i, s in enumerate(subs) if not s["task"]]
        if missing:
            ui.notify(
                f"第 {', '.join(map(str, missing))} 个子任务尚未选择任务",
                type="warning",
            )
            return False
        try:
            auto_retry_times = int(self.combo_auto_retry_input.value)
        except (TypeError, ValueError):
            ui.notify("失败自动重试次数需为整数", type="warning")
            return False
        if not 0 <= auto_retry_times <= COMBO_AUTO_RETRY_MAX:
            ui.notify(
                f"失败自动重试次数需在 0~{COMBO_AUTO_RETRY_MAX} 之间",
                type="warning",
            )
            return False
        items = self._load() or []
        updated = any(c.get("name") == name for c in items)
        items = [c for c in items if c.get("name") != name]
        items.append(
            {
                "name": name,
                "created_at": f"{datetime.now():%Y-%m-%d %H:%M:%S}",
                "auto_retry_times": auto_retry_times,
                "subs": subs,
            }
        )
        self._save(items)
        self.combo_dialog.close()
        self._render_template_list()
        ui.notify(
            f"{'已更新' if updated else '已保存'}组合任务模板: {name}"
            f"（{len(subs)} 个子任务）",
            type="positive",
        )
        return True

    # ---- 模板配置弹窗（右上角入口） ----

    def _build_config_dialog(self) -> None:
        with (
            ui.dialog().props(
                "transition-show=fade transition-hide=fade"
            ) as self.config_dialog,
            ui.card().classes("w-full max-w-2xl"),
        ):
            add_dialog_close_button(self.config_dialog)
            ui.label("任务组合配置").classes("text-lg font-semibold")
            ui.label(
                "把已有任务按顺序组合，执行时按绑定账号并行（受全局「同时扫描账号数」限制，"
                "启动页可临时覆盖并发与 QPS）。"
            ).classes("text-xs text-gray-500")
            with ui.row().classes("w-full gap-2"):
                ui.button(
                    "新增组合任务模板",
                    icon="playlist_add",
                    color="primary",
                    on_click=lambda: self.open_combo_dialog(),
                )
            self.template_container = ui.column().classes("w-full gap-2")
        self._build_combo_dialog()

    def open_config_dialog(self) -> None:
        """打开模板配置弹窗：创建/编辑/删除组合任务模板。"""
        self._render_template_list()
        self.config_dialog.open()

    # ---- 新增任务弹窗：选择模板 + 账号（可空）立即执行 ----

    def _build_new_task_dialog(self) -> None:
        with (
            ui.dialog().props(
                "transition-show=fade transition-hide=fade"
            ) as self.new_task_dialog,
            ui.card().classes("w-full max-w-lg"),
        ):
            add_dialog_close_button(self.new_task_dialog)
            ui.label("新增组合任务").classes("text-lg font-semibold")
            ui.label("选择一个组合任务模板和账号后立即执行。").classes(
                "text-xs text-gray-500"
            )
            self.new_task_template = ui.select(
                {},
                label="组合任务模板",
                with_input=True,
                on_change=lambda: self._render_new_task_subs(),
            ).classes("w-full")
            ui.label("子任务（勾选本次要执行的，默认全部执行）").classes(
                "text-sm text-gray-600"
            )
            # shrink-0：弹窗卡片是 flex 列且有 max-height，勾选列表作为普通列
            # 会被后续的账号/时间控件压缩到 0 高度（表现为子任务看不见、点不到）
            self.new_task_subs_container = ui.column().classes(
                "w-full gap-1 max-h-56 overflow-y-auto shrink-0"
            )
            self._new_task_checks = {}
            self.new_task_accounts = (
                ui.select(
                    label="账号（可选，选了则所有子任务仅用所选账号）",
                    options={},
                    multiple=True,
                )
                .classes("w-full")
                .props("clearable")
            )
            attach_select_all(self.new_task_accounts)
            # 账号变化后按 账号数×4 预填「最大 QPS」：监听挂在「全选」展开之后，
            # 保证读到的已是真实账号列表（用户仍可手动改写或清空该输入框）
            self.new_task_accounts.on(
                "update:model-value", lambda _e=None: self._prefill_qps_from_accounts()
            )
            ui.label("留空用各子任务绑定账号；选定则仅用该账号。").classes(
                "text-xs text-gray-500"
            )
            # 用单行输入替代 ui.time 时钟弹层：弹层占满弹窗、手机上尤其笨重，
            # 这里只需 HH:MM，输入框更简洁，格式由启动时校验兜底
            self.new_task_start_time = (
                ui.input(
                    label="开始时间（可选，HH:MM）",
                    placeholder="如 14:30",
                )
                .classes("w-56")
                .props("clearable")
            )
            ui.label(
                "留空立即执行；时间已过则从明天开始；网络不通按间隔重试。"
            ).classes("text-xs text-gray-500")
            with ui.row().classes("w-full gap-2 no-wrap"):
                self.new_task_retry_interval = ui.number(
                    label="网络不通重试间隔（分钟）",
                    value=30,
                    min=1,
                    max=1440,
                    step=1,
                    precision=0,
                ).classes("flex-1")
                self.new_task_retry_times = ui.number(
                    label="最多重试次数",
                    value=3,
                    min=0,
                    max=20,
                    step=1,
                    precision=0,
                ).classes("flex-1")
            # 本次运行的并发与限速：留空沿用右上角「设置」里的全局值，
            # 填写后只覆盖本次组合任务（同时执行账号数作用于账号进程上限）
            with ui.row().classes("w-full gap-2 no-wrap"):
                self.new_task_max_accounts = (
                    ui.number(
                        label="同时执行账号数",
                        placeholder="沿用全局",
                        min=0,
                        max=100,
                        step=1,
                        precision=0,
                    )
                    .classes("flex-1")
                    .props("clearable")
                )
                self.new_task_qps = (
                    ui.number(
                        label="最大 QPS",
                        placeholder="沿用全局",
                        min=0,
                        max=200,
                        step=0.5,
                        precision=1,
                    )
                    .classes("flex-1")
                    .props("clearable")
                )
            # 单账号调用上限：与全局 QPS 互补，防止某个账号独自猛冲触发限流
            with ui.row().classes("w-full gap-2 no-wrap"):
                self.new_task_account_qps = (
                    ui.number(
                        label="单账号 QPS",
                        placeholder="沿用全局",
                        min=0,
                        max=50,
                        step=0.5,
                        precision=1,
                    )
                    .classes("flex-1")
                    .props("clearable")
                )
            ui.label(
                "并发与限速留空沿用右上角「设置」的全局值（0=不限），"
                "填写后仅对本次组合任务生效；选择账号后「最大 QPS」按"
                "「账号数×4」预填（不超过全局值），可自行修改。"
            ).classes("text-xs text-gray-500")
            # 只保留主操作：关闭走右上角 X，底部不再重复「取消」
            with ui.row().classes("gap-2 justify-end w-full"):
                self.new_task_start_btn = ui.button(
                    "启动", color="primary", on_click=self._start_new_task
                )

    def _prefill_qps_from_accounts(self) -> None:
        """按所选账号数预填「最大 QPS」：N 个账号 → N×4，且不超过全局设置。

        只是预填，提交时以输入框里的值为准；账号数×4 超过全局值时填全局值
        （0=不限不封顶）；清空账号则清空该输入框，回到「留空沿用全局设置」。
        """
        count = len([a for a in (self.new_task_accounts.value or []) if a])
        if not count:
            self.new_task_qps.set_value(None)
            return
        qps = count * QPS_PER_ACCOUNT
        global_qps = load_giveaway_global_qps(self.workdir)
        if global_qps > 0:
            qps = min(qps, global_qps)
        self.new_task_qps.set_value(float(qps))

    def _render_new_task_subs(self) -> None:
        """按当前所选模板重建子任务勾选列表（默认全部勾选）。"""
        self.new_task_subs_container.clear()
        self._new_task_checks = {}
        name = str(self.new_task_template.value or "")
        combo = next(
            (c for c in (self._load() or []) if str(c.get("name")) == name), None
        )
        subs = (combo or {}).get("subs") or []
        with self.new_task_subs_container:
            if not subs:
                ui.label("请选择组合任务模板").classes("text-xs text-gray-400")
                return
            for i, sub in enumerate(subs):
                label = f"{i + 1}. {sub.get('type') or '-'}"
                display = _sub_task_display(sub, self.workdir)
                if display:
                    label += f" · {display}"
                # 抽奖子任务补充：子类型（频道/群组、百宝箱扫描、中奖扫描）、
                # 监控对象、是否允许重复参与，便于同名任务区分
                if "抽奖" in str(sub.get("type") or ""):
                    note = _giveaway_sub_note(sub, self.workdir)
                    if note:
                        label += f"｜{note}"
                # shrink-0：勾选列表是定高滚动容器（max-h-56）的 flex 列，
                # 默认 flex-shrink:1 会把每行压到比文字更矮，长标签的换行就会
                # 溢出压到下一行（表现为文字重叠）。items-start 让多行标签与
                # 勾选框首行对齐。
                self._new_task_checks[i] = ui.checkbox(label, value=True).classes(
                    "text-sm shrink-0 items-start"
                )

    def open_new_task_dialog(  # tgs-io-allow: 对话框打开时一次性读取
        self, template: str | None = None
    ) -> None:
        """打开新增组合任务弹窗；传入 template 时按历史行模板预填（复制），账号始终清空。"""
        items = self._load() or []
        if not items:
            ui.notify(
                "还没有组合任务模板，请先在右上角「任务组合配置」中创建",
                type="warning",
            )
            return
        name_map = {str(c.get("name")): str(c.get("name")) for c in items}
        self.new_task_template.options = name_map
        self.new_task_template.value = template if template in name_map else None
        self.new_task_template.update()
        self._render_new_task_subs()
        valid_accounts = list(self.runner._get_account_names())
        options = {a: a for a in valid_accounts}
        self.new_task_accounts.options = with_select_all(options)
        self.new_task_accounts.update()
        self.new_task_accounts.set_value([])
        self.new_task_start_time.set_value("")
        self.new_task_retry_interval.set_value(30)
        self.new_task_retry_times.set_value(3)
        self.new_task_max_accounts.set_value(None)
        self.new_task_qps.set_value(None)
        self.new_task_account_qps.set_value(None)
        # 连点保护复位：每次打开弹窗都允许启动一次
        self._new_task_starting = False
        self.new_task_start_btn.enable()
        self.new_task_dialog.open()

    async def _start_new_task(self) -> None:
        """启动组合任务：连点两次只启动一次，避免重复下发。"""
        if self._new_task_starting:
            return
        self._new_task_starting = True
        self.new_task_start_btn.disable()
        self.new_task_start_btn.props("loading")
        try:
            # 先让 loading 状态渲染出来，再执行启动，避免点击后界面毫无反馈
            await asyncio.sleep(0.1)
            if not self._start_new_task_now():
                self._new_task_starting = False
                self.new_task_start_btn.enable()
        finally:
            self.new_task_start_btn.props(remove="loading")

    def _start_new_task_now(self) -> bool:
        """真正启动；返回 True 表示已成功下发并关闭弹窗。"""
        name = self.new_task_template.value
        if not name:
            ui.notify("请选择组合任务模板", type="warning")
            return False
        sub_indexes = None
        if self._new_task_checks:
            sub_indexes = [i for i, cb in self._new_task_checks.items() if cb.value]
            if not sub_indexes:
                ui.notify("请至少勾选一个子任务", type="warning")
                return False
        # 开始时间（可选）：HH:MM；已过则顺延到明天，避免误以为会立即执行
        raw_time = str(self.new_task_start_time.value or "").strip()
        start_at = None
        if raw_time:
            try:
                hour, minute = (int(part) for part in raw_time.split(":")[:2])
                target = datetime.now().replace(
                    hour=hour, minute=minute, second=0, microsecond=0
                )
            except ValueError:
                ui.notify("开始时间格式无效，请按 HH:MM 输入", type="warning")
                return False
            if target <= datetime.now():
                target += timedelta(days=1)
            start_at = f"{target:%Y-%m-%d %H:%M:%S}"
        try:
            retry_minutes = int(self.new_task_retry_interval.value)
            retry_times = int(self.new_task_retry_times.value)
        except (TypeError, ValueError):
            ui.notify("重试间隔和次数需为整数", type="warning")
            return False
        if retry_minutes < 1 or retry_times < 0:
            ui.notify("重试间隔需不小于 1 分钟，重试次数不能为负", type="warning")
            return False
        # 并发与限速覆盖：留空（None）沿用全局设置
        try:
            max_accounts = _optional_override(self.new_task_max_accounts)
            global_qps = _optional_override(self.new_task_qps)
            account_qps = _optional_override(self.new_task_account_qps)
        except ValueError:
            ui.notify("同时执行账号数、最大 QPS 与单账号 QPS 需为数字", type="warning")
            return False
        if max_accounts is not None and (
            max_accounts < 0 or max_accounts != int(max_accounts)
        ):
            ui.notify("同时执行账号数需为不小于 0 的整数", type="warning")
            return False
        if global_qps is not None and global_qps < 0:
            ui.notify("最大 QPS 需不小于 0", type="warning")
            return False
        if account_qps is not None and account_qps < 0:
            ui.notify("单账号 QPS 需不小于 0", type="warning")
            return False
        accounts = [a for a in (self.new_task_accounts.value or []) if a]
        if self.runner._launch(
            "组合任务",
            str(name),
            accounts,
            sub_indexes=sub_indexes,
            start_at=start_at,
            retry_interval_seconds=retry_minutes * 60,
            max_retries=retry_times,
            max_accounts=(int(max_accounts) if max_accounts is not None else None),
            global_qps=global_qps,
            account_qps=account_qps,
        ):
            self.new_task_dialog.close()
            self._render_history()
            return True
        return False

    # ---- 进度独立页面：展示运行中/已结束任务的内容 ----

    def open_progress_page(self, rec: dict) -> None:
        """点击历史任务的「查看进度」：跳转到进度独立页面（运行中实时刷新）。"""
        rid = str(rec.get("id") or "")
        if not rid:
            ui.notify("该任务缺少记录 ID，无法打开进度页面", type="warning")
            return
        ui.navigate.to(f"{COMBO_PROGRESS_PAGE_PATH}?record_id={rid}")

    def _render_progress_into(self, container, rec: dict) -> None:
        """把任务进度渲染进指定容器（独立页面复用，兼容运行中与快照两种来源）。"""
        rid = str(rec.get("id") or "")
        container.clear()
        run = self.runner.runs.get(rid)
        with container:
            if run is not None:
                # 运行中（或刚结束未清理）：展示实时的子任务进度与运行日志
                self._render_run_card(run)
                return
            # 已停止/已结束：优先用落盘的进度快照继续展示明细与日志
            fresh = next(
                (
                    r
                    for r in self._combo_history_records()
                    if str(r.get("id") or "") == rid
                ),
                None,
            )
            merged = {**rec, **self._record_brief(fresh)} if fresh else rec
            if fresh and fresh.get("details"):
                merged["details"] = fresh["details"]
            snapshot = self._snapshot_run_view(merged)
            if snapshot is not None and (
                snapshot.get("details")
                or snapshot.get("logs")
                or snapshot.get("combo_subs")
            ):
                self._render_run_card(snapshot, live=False)
                ui.label("以上为该任务结束时的进度快照。").classes(
                    "text-xs text-gray-400"
                )
                return
            status = str(merged.get("status") or "未知")
            with ui.card().classes("w-full border gap-1"):
                with ui.row().classes("w-full items-center gap-2 flex-wrap"):
                    ui.badge(status).props(
                        f"color={self.STATUS_COLOR.get(status, 'grey-6')} outline"
                    )
                    ui.label(str(merged.get("task_name") or "-")).classes(
                        "text-base font-semibold"
                    )
                ui.label(
                    f"开始：{merged.get('start_time') or '—'}　"
                    f"时长：{merged.get('duration') or '—'}　"
                    f"账号：{merged.get('accounts') or '—'}"
                ).classes("text-xs text-gray-600")
                if merged.get("result"):
                    ui.label(f"结果：{self._record_result_text(merged)}").classes(
                        "text-xs text-gray-600"
                    )
                if status == "运行中":
                    ui.label("仅历史信息（服务重启前的运行记录）。").classes(
                        "text-xs text-gray-400"
                    )
                else:
                    ui.label("任务已结束，无实时进度数据。").classes(
                        "text-xs text-gray-400"
                    )


# 进度独立页面：与主控台同源的浅色渐变背景 + 白色卡片，移动端单列布局
_PROGRESS_PAGE_STYLE = """
<style>
    body { background: linear-gradient(180deg, #eef1f5 0%, #e3e7ee 100%) fixed !important; }
    .q-layout, .q-page, .q-page-container, .nicegui-content { background: transparent !important; }
    .q-card { background: #ffffff; border-radius: 12px; box-shadow: 0 1px 4px rgba(0, 0, 0, 0.08); }
    .q-notifications__list--bottom { top: 8px !important; bottom: auto !important; }
    /* 子任务卡片：桌面端自适应多列，参数值单行省略，悬停/长按看完整内容 */
    .tgs-combo-sub-grid {
        display: grid;
        grid-template-columns: repeat(auto-fill, minmax(240px, 1fr));
        gap: 8px;
    }
    .tgs-combo-sub-card { gap: 4px !important; }
    .tgs-combo-sub-card .tgs-prog-param-value {
        white-space: nowrap;
        overflow: hidden;
        text-overflow: ellipsis;
    }
    /* 进度矩阵：行=账号，列=子任务，一格就是一个单元；失败只染对应格子，
       不会再出现「只失败一部分、整条进度条全红」的观感 */
    .tgs-prog-matrix-wrap {
        overflow-x: auto;
        padding: 2px 0 4px;
        -webkit-overflow-scrolling: touch;
    }
    .tgs-prog-matrix {
        display: grid;
        gap: 4px;
        align-items: center;
        justify-content: start;
    }
    .tgs-prog-mx-col {
        display: flex;
        flex-direction: column;
        align-items: center;
        line-height: 1.1;
    }
    .tgs-prog-mx-col-no { font-size: 11px; font-weight: 600; color: #6b7280; }
    .tgs-prog-mx-col-count { font-size: 9px; color: #9ca3af; }
    .tgs-prog-mx-acc {
        display: flex;
        align-items: center;
        gap: 4px;
        min-width: 0;
    }
    .tgs-prog-mx-dot {
        width: 6px;
        height: 6px;
        border-radius: 50%;
        flex: 0 0 6px;
    }
    .tgs-prog-mx-acc-text {
        display: flex;
        flex-direction: column;
        min-width: 0;
        line-height: 1.2;
    }
    .tgs-prog-cell {
        height: 26px;
        border-radius: 6px;
        display: flex;
        align-items: center;
        justify-content: center;
        font-size: 12px;
        font-weight: 600;
        line-height: 1;
        color: #ffffff;
    }
    .tgs-prog-cell-dark { color: #4b5563; }
    .tgs-prog-cell .tgs-prog-cell-icon { font-size: 15px; }
    /* 失败/未完成格可点击查看原因：扩大点击热区到接近 44px，又不改变栅格布局 */
    .tgs-prog-cell-click {
        cursor: pointer;
        position: relative;
    }
    .tgs-prog-cell-click::after {
        content: '';
        position: absolute;
        inset: -4px;
    }
    .tgs-prog-cell-click:active { opacity: 0.75; }
    .tgs-prog-cell-na {
        background: transparent;
        border: 1px dashed #e5e7eb;
        color: #cbd5e1;
    }
    /* 页面头部（返回 / 标题 / 停止）吸顶，长页面滚动时仍可操作 */
    .tgs-page-head {
        position: sticky;
        top: 0;
        z-index: 50;
        padding: 6px 4px;
        border-radius: 10px;
        background: rgba(255, 255, 255, 0.94);
        backdrop-filter: blur(6px);
    }
    /* 日志本地全屏态（与主控台保持一致的铺满视口样式） */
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
        /* 顶部留出退出按钮的位置，避免首行日志被遮挡 */
        padding: 44px 8px 8px;
        overflow-y: auto;
    }
    .tgs-log-exit-full { display: none !important; }
    .tgs-log-exit-full.tgs-log-exit-visible {
        display: inline-flex !important;
        position: fixed;
        top: 16px;
        right: 16px;
        z-index: 9001;
        background: #ffffff !important;
        border-radius: 50%;
        box-shadow: 0 1px 6px rgba(0, 0, 0, 0.2);
    }
    @media (max-width: 640px) {
        .nicegui-content { padding: 12px !important; }
        .tgs-page-log-fullscreen {
            width: calc(100vw - 24px) !important;
            height: calc(100vh - 24px) !important;
        }
        /* 去掉最外层任务卡片边框：内容直接落在页面背景上，减少一层套框 */
        .tgs-prog-outer {
            background: transparent !important;
            border: none !important;
            box-shadow: none !important;
            border-radius: 0 !important;
            padding: 0 !important;
        }
        /* 内层卡片收紧内边距与圆角，窄屏节省空间 */
        .q-card {
            padding: 10px 12px !important;
            border-radius: 10px !important;
        }
        /* 子任务卡片窄屏单列；参数改回换行展示，避免省略后看不到内容 */
        .tgs-combo-sub-grid { grid-template-columns: 1fr; }
        .tgs-combo-sub-card .tgs-prog-param-value {
            white-space: normal;
            overflow: visible;
            overflow-wrap: anywhere;
        }
        /* 进度内容行允许换行，长参数名/任务名不挤压值区（no-wrap 需 !important 覆盖） */
        .tgs-prog-head-row,
        .tgs-prog-sub-row { flex-wrap: wrap !important; row-gap: 2px; }
        .tgs-prog-sub-row .tgs-prog-sub-title {
            flex: 1 1 auto;
            min-width: 0;
            overflow-wrap: anywhere;
        }
        /* 子任务行里的弹性占位在窄屏去掉，把宽度让给标题，减少无谓折行 */
        .tgs-prog-sub-row .q-space { display: none !important; }
        /* 参数行：参数名限宽，值占剩余宽度并可换行（!important 覆盖 Tailwind 定宽类） */
        .tgs-prog-param-row { flex-wrap: wrap !important; row-gap: 2px; }
        .tgs-prog-param-row .tgs-prog-param-label {
            flex: 0 1 auto;
            min-width: 0 !important;
            max-width: 40% !important;
        }
        .tgs-prog-param-row .tgs-prog-param-value {
            flex: 1 1 40%;
            min-width: 0;
        }
        /* 日志区收紧内边距；标题行与按钮间距压缩 */
        .tgs-prog-outer > .font-mono { padding: 8px !important; }
        .nicegui-content .text-lg { font-size: 1.05rem !important; }
    }
</style>
"""


def _build_progress_page(record_id: str) -> None:
    """渲染任务进度页内容；进度卡片变化时重绘，日志区就地更新。"""
    install_activity_tracking()
    page_client = ui.context.client
    view = ComboTaskBlock.headless(state.workdir)
    record = next(
        (
            r
            for r in view._combo_history_records()
            if str(r.get("id") or "") == record_id
        ),
        None,
    )
    if record is None:
        # 历史文件尚未写入或已被清理，但服务进程里仍有这条运行记录
        live_run = view.runner.runs.get(record_id)
        if live_run is not None:
            record = live_run["record"]

    with ui.row().classes("w-full items-center gap-2 flex-wrap tgs-page-head"):
        ui.button(icon="arrow_back").props("flat round dense").tooltip(
            "返回主控台"
        ).on_click(lambda: ui.navigate.to("/"))
        title = ui.label(
            f"任务进度：{(record or {}).get('task_name') or record_id or '-'}"
        ).classes("text-lg font-semibold flex-grow")
        stop_btn = ui.button("停止").props("flat dense color=negative")
        stop_btn.set_visibility(False)

    content = ui.column().classes("w-full gap-2")

    if record is None:
        with content:
            # 记录可能只是尚未落盘（任务刚结束）或被清理：给一个重试入口，
            # 不再只有一行灰字让用户只能手动刷新整页
            with ui.column().classes(
                "w-full items-center justify-center gap-3 tgs-empty tgs-empty-page"
            ):
                ui.label("未找到该组合任务记录（可能已被清理）").classes(
                    "text-sm text-gray-500"
                )
                ui.button("重新加载", icon="refresh", on_click=reload_page)
        return

    if load_combo_progress(state.workdir) is None:
        with content:
            # 进度文件存在但读不出来（损坏/权限），与「记录不存在」分开提示
            with ui.column().classes(
                "w-full items-center justify-center gap-3 tgs-empty tgs-empty-page"
            ):
                ui.label("组合任务进度读取失败（文件损坏或不可读）").classes(
                    "text-sm text-gray-500"
                )
                ui.button("重新加载", icon="refresh", on_click=reload_page)
        return

    # 运行日志区常驻页面：轮询只就地更新文本，不随进度卡片重建，
    # 这样移动端阅读日志时滚动条不会被重置回顶部。
    snap_cache: dict = {"logs": None}

    def copy_log() -> None:
        """复制日志：运行中最多取 COMBO_COPY_LOG_LINES 行，结束后用已加载的快照日志。"""
        run = view.runner.runs.get(record_id)
        if run is None:
            copy_log_lines(log_panel.lines)
            return
        name = str((run.get("record") or {}).get("task_name") or "")
        copy_log_lines(view._combo_log_lines(name, COMBO_COPY_LOG_LINES))

    def clear_log() -> None:
        """清空本任务的运行日志：运行中清共享缓冲，结束后清快照与重试日志缓存。"""
        run = view.runner.runs.get(record_id)
        name = str((run.get("record") or {}).get("task_name") or "") if run else ""
        if not name:
            name = str((record or {}).get("task_name") or "")
        if name:
            view.clear_output_lines(f"[{name}:")
        clear_combo_retry_logs(record_id)
        store = load_combo_progress(view.workdir) or {}
        snap = store.get(record_id)
        if isinstance(snap, dict) and snap.get("logs"):
            snap["logs"] = []
            save_combo_progress(store, view.workdir)
        snap_cache["logs"] = []
        ui.notify("已清空运行日志", type="positive")

    # pre-wrap：保留日志缩进但允许长行折行，避免移动端横向溢出
    log_panel = LogPanel(
        "运行日志",
        mode="pre",
        max_lines=COMBO_PROGRESS_LOG_LINES,
        height=None,
        box_classes="tgs-combo-logbox",
        box_style=LOG_AREA_STYLE,
        title_classes="text-xs font-semibold text-gray-600",
        row_classes="w-full items-center justify-between mt-1",
        on_copy=copy_log,
        on_clear=clear_log,
    )

    def snapshot_log_lines() -> list[str]:
        """已结束任务的快照日志；只读一次快照文件，重试日志另行拼接。"""
        cached = snap_cache.get("logs")
        if cached is None:
            snap = (load_combo_progress(view.workdir) or {}).get(record_id) or {}
            cached = [str(x) for x in (snap.get("logs") or [])][
                -COMBO_PROGRESS_LOG_LINES:
            ]
            snap_cache["logs"] = cached
        return cached

    def update_log() -> None:
        """就地更新日志文本；内容未变时不触发 DOM 更新。

        运行中直接读共享输出缓冲（失败项重试的行也写在其中）；任务结束后
        缓冲会随其他任务增长被淘汰，改用快照日志 + 本记录的重试日志缓存，
        否则点了「重试」后日志区会一直停留在结束时的快照内容。
        """
        run = view.runner.runs.get(record_id)
        if run is not None:
            name = str((run.get("record") or {}).get("task_name") or "")
            lines = view._combo_log_lines(name)
        else:
            lines = (snapshot_log_lines() + combo_retry_log_lines(record_id))[
                -COMBO_PROGRESS_LOG_LINES:
            ]
        log_panel.set_lines(lines)

    async def stop_task() -> None:
        outcome, stopped = await view._stop_shared(record_id)
        if outcome == "stopped" and stopped is not None:
            ui.notify(f"已停止: {stopped['task_name']}", type="positive")
        elif outcome == "retry_stopped":
            ui.notify("已停止失败项重试", type="positive")
        elif outcome == "orphan":
            ui.notify(
                "启动于上次服务期间，需在系统任务管理器结束进程",
                type="warning",
            )
        render_content()

    stop_btn.on_click(stop_task)
    # 「停止」只在页面头部提供；headless 实例没有历史列表可刷新，这里无需额外处理

    # ---- 退频道子任务「明细」弹窗：勾选跳过退出的频道后确认退出 ----
    # 弹窗在页面级常驻创建，避免放在每 2 秒重绘的进度卡片里被连带删除
    leave_state: dict = {"task": None, "rows": [], "skipped": set()}
    leave_refs: dict = {}

    def _leave_count_text() -> str:
        rows = leave_state["rows"]
        skipped = leave_state["skipped"]
        return f"将退出 {len(_leave_targets(rows, skipped))} 个，跳过 {len(skipped)} 个"

    def _update_leave_count() -> None:
        label = leave_refs.get("count")
        if label is not None:
            label.text = _leave_count_text()

    def _toggle_leave_skip(key: str, checked: bool) -> None:
        skipped = leave_state["skipped"]
        if checked:
            skipped.add(key)
        else:
            skipped.discard(key)
        _update_leave_count()

    def _toggle_leave_group(keys: set[str], checked: bool) -> None:
        skipped = leave_state["skipped"]
        if checked:
            skipped.update(keys)
        else:
            skipped.difference_update(keys)
        _render_leave_rows()
        _update_leave_count()

    def _render_leave_rows() -> None:
        body = leave_refs.get("body")
        if body is None:
            return
        body.clear()
        rows = leave_state["rows"]
        skipped = leave_state["skipped"]
        # 与「批量退频道」明细一致：按频道聚合（chat_id 跨账号相同），
        # 组间按未更新天数由大到小排序
        groups: dict = {}
        for row in rows:
            groups.setdefault(row.get("chat_id", row.get("key")), []).append(row)

        def _age(row: dict) -> float:
            try:
                return float(row.get("age_days") or 0)
            except (TypeError, ValueError):
                return 0.0

        ordered = sorted(groups.values(), key=lambda g: -max(_age(r) for r in g))
        with body:
            if not rows:
                ui.label("暂无待确认的频道").classes("text-sm text-gray-400 tgs-empty")
                return
            for group in ordered:
                group.sort(key=lambda r: (-_age(r), str(r.get("account") or "")))
                head = group[0]
                keys = {str(r.get("key") or "") for r in group}
                group_days = max(_age(r) for r in group)
                meta = f"{head.get('type') or ''}　{len(group)} 个账号"
                if len(group) > 1:
                    meta += f"　最多 {group_days:g} 天未更新"
                with ui.column().classes("w-full gap-1 p-2 rounded border"):
                    with ui.row().classes("w-full items-center gap-2 no-wrap"):
                        ui.checkbox(
                            value=keys <= skipped,
                            on_change=lambda e, ks=keys: _toggle_leave_group(
                                ks, e.value
                            ),
                        ).props("dense")
                        with ui.column().classes("gap-0 min-w-0"):
                            ui.label(
                                str(head.get("title") or head.get("key") or "")
                            ).classes("text-sm font-semibold").style(
                                "overflow-wrap: anywhere;"
                            )
                            ui.label(meta.strip()).classes("text-xs text-gray-500")
                    for row in group:
                        key = str(row.get("key") or "")
                        account = str(row.get("account") or "")
                        age = row.get("age_days")
                        label = account
                        if isinstance(age, (int, float)):
                            label = (
                                f"{account}（{age:g} 天未更新）"
                                if account
                                else f"{age:g} 天未更新"
                            )
                        with ui.row().classes("w-full items-center gap-2 no-wrap pl-6"):
                            ui.checkbox(
                                value=key in skipped,
                                on_change=lambda e, k=key: _toggle_leave_skip(
                                    k, e.value
                                ),
                            ).props("dense")
                            ui.label(label).classes("text-xs").style(
                                "overflow-wrap: anywhere;"
                            )

    def _leave_select_all(skip_all: bool) -> None:
        rows = leave_state["rows"]
        leave_state["skipped"] = (
            {str(r.get("key") or "") for r in rows} if skip_all else set()
        )
        _render_leave_rows()
        _update_leave_count()

    async def _confirm_leave() -> None:
        task = leave_state.get("task")
        rows = leave_state["rows"]
        targets = _leave_targets(rows, leave_state["skipped"])
        if task is None:
            return
        if view.runner.runs.get(record_id) is not None:
            ui.notify(
                "组合任务运行中，请等任务结束后再手动退出，避免会话冲突",
                type="warning",
            )
            return
        if not targets:
            ui.notify("没有要退出的频道（已勾选的都会跳过）", type="warning")
            return
        leave_detail_dialog.close()
        ui.notify(f"开始退出 {len(targets)} 个频道…", type="info")
        by_account: dict[str, list[dict]] = {}
        for row in targets:
            by_account.setdefault(str(row.get("account") or ""), []).append(row)
        accounts = [a for a in by_account if a]
        done: set[str] = set()
        try:
            for account in accounts:
                done |= await _leave_rows(
                    account,
                    Path("."),
                    by_account[account],
                    lambda msg: logger.info("退频道明细：%s", msg),
                    workdir=view.workdir,
                )
        except Exception as exc:
            logger.debug("组合进度页手动退出频道失败", exc_info=True)
            ui.notify(f"退出失败：{exc}", type="negative")
            return
        remaining = [r for r in rows if str(r.get("key") or "") not in done]
        status = f"手动退出 {len(done)} 个，剩余待确认 {len(remaining)} 个"
        task["rows"] = remaining
        task["status"] = status
        _patch_leave_task(
            view.workdir,
            str(task.get("id") or ""),
            rows=remaining,
            status=status,
        )
        leave_state["rows"] = remaining
        leave_state["skipped"] = set()
        ui.notify(
            f"退出完成：成功 {len(done)}/{len(targets)} 个，"
            f"剩余待确认 {len(remaining)} 个",
            type="positive",
        )

    def open_leave_detail(sub: dict) -> None:
        name = str(sub.get("task") or "")
        task = _find_leave_task(name, view.workdir)
        if task is None:
            ui.notify(f"未找到退频道任务「{name}」", type="warning")
            return

        def _age(row: dict) -> float:
            try:
                return float(row.get("age_days") or 0)
            except (TypeError, ValueError):
                return 0.0

        rows = [
            dict(r)
            for r in (task.get("rows") or [])
            if isinstance(r, dict) and r.get("key")
        ]
        rows.sort(key=lambda r: (-_age(r), str(r.get("account") or "")))
        leave_state.update({"task": task, "rows": rows, "skipped": set()})
        title_label = leave_refs.get("title")
        if title_label is not None:
            title_label.text = f"退频道明细 — {_leave_task_display(name, view.workdir)}"
        _render_leave_rows()
        _update_leave_count()
        leave_detail_dialog.open()

    with (
        ui.dialog().props(
            "transition-show=fade transition-hide=fade"
        ) as leave_detail_dialog,
        ui.card().classes("w-[560px] max-w-[96vw] max-h-[88vh] overflow-auto"),
    ):
        add_dialog_close_button(leave_detail_dialog)
        leave_refs["title"] = ui.label("退频道明细").classes("text-lg font-semibold")
        ui.label("勾选=跳过；未勾选的确定后立即退出，不可撤销。").classes(
            "text-xs text-gray-500"
        )
        with ui.row().classes("w-full items-center gap-2 flex-wrap"):
            ui.button("全选跳过", on_click=lambda: _leave_select_all(True)).props(
                "flat dense"
            )
            ui.button("全不选", on_click=lambda: _leave_select_all(False)).props(
                "flat dense"
            )
            ui.button("确定退出", on_click=_confirm_leave).props(
                "outline dense color=negative"
            )
            leave_refs["count"] = ui.label("").classes("text-xs text-gray-500 ml-auto")
        leave_refs["body"] = ui.column().classes("w-full gap-1")
    view._leave_detail_opener = open_leave_detail

    # 进度矩阵红格/橙格点击：展示该账号在该子任务下具体失败的频道与错误原因
    unit_refs: dict = {}

    def open_unit_errors(account: str, status: str, label: str, run: dict) -> None:
        rows = [
            d
            for d in run.get("details") or []
            if str(d.get("chat") or "") == label
            and str(d.get("account") or "") == account
        ]
        row = (
            next(
                (d for d in rows if str(d.get("status") or "") == status),
                rows[-1] if rows else {},
            )
            or {}
        )
        unit_refs["title"].text = f"执行详情：{account}"
        unit_refs["sub"].text = f"{label} · {status}"
        unit_refs["body"].clear()
        unfinished = [str(c) for c in (row.get("unfinished_chats") or [])]
        failed = [
            str(c) for c in (row.get("failed_chats") or []) if c not in unfinished
        ]
        errors = row.get("chat_errors") or {}
        # 明细里记录的频道可能是纯数字 ID，用 latest_chats 缓存补上频道名
        titles = channel_title_map(get_workdir(view.workdir))

        def chat_text(chat: str) -> str:
            title = str(titles.get(chat) or "").strip()
            return f"{title} ({chat})" if title else chat

        with unit_refs["body"]:
            note = str(row.get("note") or "")
            if note:
                ui.label(note).classes("text-xs text-gray-600")
            if not failed and not unfinished:
                ui.label(
                    "未记录具体失败频道（可能是子任务整体失败、超时或进程被结束），"
                    "可展开下方运行日志查看原因。"
                ).classes("text-xs text-gray-500")
            for chat in failed:
                with ui.column().classes("w-full gap-0 py-1 border-b"):
                    ui.label(chat_text(chat)).classes(
                        "text-xs font-medium text-gray-800"
                    ).style("overflow-wrap:anywhere;")
                    ui.label(
                        str(errors.get(chat) or "未记录错误原因（进程超时或异常退出）")
                    ).classes("text-[11px] text-red-600").style(
                        "overflow-wrap:anywhere;"
                    )
            for chat in unfinished:
                with ui.column().classes("w-full gap-0 py-1 border-b"):
                    ui.label(chat_text(chat)).classes(
                        "text-xs font-medium text-gray-800"
                    ).style("overflow-wrap:anywhere;")
                    ui.label(
                        "本轮未扫描完成（网络中断或账号加入被限流，重试会补扫该频道）"
                    ).classes("text-[11px] text-orange-600").style(
                        "overflow-wrap:anywhere;"
                    )
        unit_error_dialog.open()

    with (
        ui.dialog().props(
            "transition-show=fade transition-hide=fade"
        ) as unit_error_dialog,
        ui.card().classes("w-[560px] max-w-[96vw] max-h-[88vh] overflow-auto"),
    ):
        add_dialog_close_button(unit_error_dialog)
        unit_refs["title"] = ui.label("执行详情").classes("text-lg font-semibold")
        unit_refs["sub"] = ui.label("").classes("text-xs text-gray-500")
        unit_refs["body"] = ui.column().classes("w-full gap-1")
    view._unit_error_opener = open_unit_errors

    last_sig: dict[str, tuple | None] = {"value": None}

    def live_sig() -> tuple:
        run = view.runner.runs.get(record_id)
        if run is not None:
            # 运行时长与日志行数不参与签名：它们每秒变化，交给就地更新处理，
            # 否则每 2 秒都会重建整页，移动端滚动条会被反复拉回顶部
            return (
                "live",
                tuple(
                    (
                        str(d.get("chat") or ""),
                        str(d.get("account") or ""),
                        str(d.get("status") or ""),
                        str(d.get("note") or ""),
                    )
                    for d in run["details"]
                ),
                tuple(view._sub_run_status(s, run) for s in view._run_subs(run)),
                sum(
                    int((p.get("stats") or {}).get("left_total") or 0)
                    for p in run.get("procs") or []
                ),
                sum(
                    int((p.get("stats") or {}).get("joined_total") or 0)
                    for p in run.get("procs") or []
                ),
                combo_retry_signature(record_id),
                combo_retry_history_sig(run.get("record") or {}),
            )
        fresh = next(
            (
                r
                for r in view._combo_history_records()
                if str(r.get("id") or "") == record_id
            ),
            record,
        )
        snap = (load_combo_progress(view.workdir) or {}).get(record_id) or {}
        return (
            "done",
            str((fresh or {}).get("status") or ""),
            len((fresh or {}).get("details") or []),
            bool(snap),
            len(snap.get("logs") or []),
            tuple(
                (
                    str(d.get("chat") or ""),
                    str(d.get("account") or ""),
                    str(d.get("status") or ""),
                    str(d.get("note") or ""),
                )
                for d in (fresh or {}).get("details") or []
            ),
            combo_retry_signature(record_id),
            combo_retry_history_sig(fresh or record),
        )

    def update_elapsed() -> None:
        """就地刷新「已运行」时长，避免为每秒变化的时间重建整页。"""
        run = view.runner.runs.get(record_id)
        label = getattr(view, "_run_elapsed_label", None)
        if run is None or label is None:
            return
        label.text = (
            f"执行时间：{(run.get('record') or {}).get('start_time') or '—'}　"
            f"已运行：{format_duration(max(0, time.time() - run['start_ts']))}"
        )

    def render_content() -> None:
        # 进度页常单独打开（主控台已关闭/手机切页），先收集子进程输出再渲染
        view.runner.drain_output()
        title.text = f"任务进度：{record.get('task_name') or record_id}"
        stop_btn.set_visibility(
            view.runner.runs.get(record_id) is not None
            or combo_retry_active_count(record_id) > 0
        )
        view._render_progress_into(content, record)
        update_log()

    async def render_content_preserving_scroll() -> None:
        """重绘前记住页面滚动位置，重绘后恢复，避免移动端滚动条跳回顶部。"""
        if not page_client.has_socket_connection:
            render_content()
            return
        pos = await ui.run_javascript(_SCROLL_CAPTURE_JS, timeout=1.0)
        values = pos if isinstance(pos, list) and len(pos) == 2 else [0, 0]
        win_top, el_top = (int(v or 0) for v in values)
        render_content()
        ui.run_javascript(_SCROLL_RESTORE_JS % (win_top, el_top))

    refresh_state = {"busy": False, "pending": False}

    async def refresh_if_changed() -> None:
        """签名变化才重绘；Store 变更通知与 2 秒兜底轮询共用同一入口。"""
        if refresh_state["busy"]:
            refresh_state["pending"] = True
            return
        refresh_state["busy"] = True
        try:
            while True:
                refresh_state["pending"] = False
                # 页面隐藏（手机锁屏/切后台）时跳过重绘；切回后自动补上
                if not should_poll(page_client):
                    return
                sig = live_sig()
                if sig != last_sig["value"]:
                    last_sig["value"] = sig
                    await render_content_preserving_scroll()
                else:
                    update_elapsed()
                    update_log()
                if not refresh_state["pending"]:
                    return
        finally:
            refresh_state["busy"] = False

    async def tick() -> None:
        try:
            # 页面独立打开时也持续落盘快照，不依赖主控台是否开着
            view._sync_progress_snapshots()
            await refresh_if_changed()
        except Exception:
            logger.debug("刷新任务进度页面失败", exc_info=True)

    def on_progress_changed() -> None:
        """Store 订阅回调（事件循环线程）：其他页面/实例写入后立即刷新。"""
        if not is_client_alive(page_client):
            return
        try:
            asyncio.get_running_loop().create_task(refresh_if_changed())
        except RuntimeError:
            logger.debug("进度页订阅刷新失败", exc_info=True)

    last_sig["value"] = live_sig()
    render_content()
    # 订阅表只持弱引用：把回调挂在页面存活期内的 view 上，避免被 GC 后收不到通知
    view._combo_progress_listener = on_progress_changed
    page_client.on_delete(subscribe_combo_progress(on_progress_changed))
    ui.timer(2.0, tick)


@ui.page(COMBO_PROGRESS_PAGE_PATH)
def combo_progress_page(record_id: str = "") -> None:
    """组合任务进度独立页面（替代原「查看进度」弹窗），与主控台共用访问授权。"""
    # 延迟导入避免与 app.py 循环依赖（app 模块加载时会导入本模块）
    from tg_signer.webui.app import AUTH_STORAGE_KEY, _auth_gate, _resolve_auth_code

    ui.dark_mode(False)
    ui.page_title("任务进度 - TG Signer")
    ui.add_head_html(_PROGRESS_PAGE_STYLE)
    ui.add_head_html(MOBILE_DESIGN_CSS)
    root = ui.column().classes("w-full gap-3")

    def render_page() -> None:
        root.clear()
        with root:
            _build_progress_page(record_id)

    auth_code = _resolve_auth_code(None)
    if auth_code and app.storage.user.get(AUTH_STORAGE_KEY) != auth_code:
        # 未通过主控台授权：复用同一个授权验证门，验证通过后原地渲染
        _auth_gate(root, auth_code, render_page)
        return
    render_page()


def combo_block(runner, workdir: Path | str | None = None) -> ComboTaskBlock:
    """构建「组合任务」tab 面板；runner 为 TaskRunnerBlock 实例。"""
    return ComboTaskBlock(runner, workdir)
