import asyncio
import functools
import json
import logging
import os
import queue
import random
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Dict, Optional

from nicegui import ui

from tg_signer import NET_UNFINISHED_EXIT_CODE
from tg_signer.webui import task_service
from tg_signer.webui.activity import (
    create_poll_task,
    is_client_alive,
    poll_delay,
    should_poll,
)
from tg_signer.webui.auto_leave import _scan_types_of as _leave_scan_types
from tg_signer.webui.auto_leave import load_config as _load_leave_config
from tg_signer.webui.auto_leave import load_default_keywords as _load_leave_keywords
from tg_signer.webui.auto_leave import load_leave_tasks as _load_leave_tasks
from tg_signer.webui.combo import (
    giveaway_progress_text,
    load_composite_tasks,
    normalize_auto_retry_times,
    parse_chat_error_reason,
    parse_giveaway_chat_marker,
    schedule_auto_retry,
)
from tg_signer.webui.common import (
    COPY_LOG_MAX_LINES,
    SELECT_ALL_KEY,
    SOURCE_ROOT,
    _assign_to_job,
    add_dialog_close_button,
    attach_select_all,
    build_debug_report,
    copy_text_to_clipboard,
    list_field_summary,
    load_account_parallel_limit,
    mobile_card_fields,
    mobile_card_result,
    notify_error,
    pretty_json,
    read_file_tail,
    state,
    with_select_all,
)
from tg_signer.webui.components import (
    LOG_AREA_STYLE,
    STOPPING_STATUS,
    LogPanel,
    classify_log_line,
    copy_log_lines,
    stop_with_feedback,
)
from tg_signer.webui.data import (
    CONFIG_META,
    apply_account_order,
    get_workdir,
    list_task_names,
    load_config,
    load_disabled_accounts,
)
from tg_signer.webui.giveaway import (
    channel_title_map as _chat_title_map,
)
from tg_signer.webui.giveaway import (
    giveaway_type_label as _giveaway_type_label,
)
from tg_signer.webui.giveaway import (
    handle_giveaway_event,
    load_giveaway_expired_stop_streak,
    load_giveaway_timeout_min,
)
from tg_signer.webui.giveaway import (
    load_task_store as _load_giveaway_store,
)
from tg_signer.webui.sign_schedule import (
    DEFAULT_SIGN_TIME,
    describe_next_run,
    due_now,
    load_sign_schedule,
    parse_hhmm,
    update_sign_schedule,
)
from tg_signer.webui.task_history import (
    append_task_history,
    load_task_accounts,
    load_task_history,
    save_task_binding,
    save_task_history,
    subscribe_task_history,
    update_task_history,
)

logger = logging.getLogger(__name__)


# 多账号错峰启动总跨度（秒）：N 个账号的签到启动时间在此跨度内按槽位递增错开，
# 避免同一群里连续出现多个账号的签到消息；单账号不生效
ACCOUNT_STAGGER_SPREAD = 300

# 每日定时签到的检查周期（秒）：到点后由服务端后台任务拉起，不依赖浏览器会话
DAILY_SIGN_CHECK_INTERVAL = 30.0


def build_combo_sub_spec(
    account: str,
    sub: dict,
    workdir,
    chats: list[str] | None = None,
    global_qps: float | None = None,
    account_qps: float | None = None,
) -> Optional[dict]:
    """把组合任务的一个子任务配置构建为可执行的子任务 spec。

    返回 {"label", "args"}（CLI 型）或 {"label", "module", "spec"}（内置
    runner 型：自动抽奖/批量退频道），无法构建时返回 None。
    ``chats`` 非空时覆盖抽奖任务的监控对象（失败重试只跑失败的频道）。
    ``global_qps`` / ``account_qps`` 非空时分别覆盖抽奖子任务的全局调用
    上限与单账号调用上限（组合任务启动页填写），None 表示沿用全局设置。
    """
    sub_type = str(sub.get("type") or "")
    task_name = str(sub.get("task") or "")
    label = f"{sub_type} · {task_name}" if task_name else sub_type
    if "退频道" in sub_type:
        # 按名称选择退频道任务（任务列表模式）；「默认配置」或找不到时
        # 回退旧版全局配置，兼容历史保存的组合
        # 注意：session_dir 必须是 "."（WebUI CWD），不是 workdir（即 ".signer"）。
        # .session 文件与账号发现逻辑（_get_account_names）都用 CWD；
        # 抽奖任务自带 session_dir 字段所以不受影响，退频道任务配置未存此字段，
        # 因此这里固定用 "." 与独立页面 auto_leave_block 保持一致。
        leave_task = next(
            (
                t
                for t in (_load_leave_tasks(workdir) or [])
                if str(t.get("name")) == task_name
            ),
            None,
        )
        if leave_task is not None:
            return {
                "label": label,
                "module": "tg_signer.leave_runner",
                "spec": {
                    "account": account,
                    "session_dir": ".",
                    "workdir": str(workdir),
                    "days": (
                        float(leave_task["days"])
                        if leave_task.get("days") is not None
                        else 7
                    ),
                    "scan_types": _leave_scan_types(leave_task),
                    "include_groups": bool(leave_task.get("include_groups")),
                    "skip_pinned": bool(leave_task.get("skip_pinned", True)),
                    "exclude_keywords": list(
                        leave_task.get("keywords") or _load_leave_keywords(workdir)
                    ),
                    "include_keywords": list(leave_task.get("include_keywords") or []),
                    "auto_leave": bool(leave_task.get("auto_leave", False)),
                },
            }
        cfg = _load_leave_config(workdir)
        return {
            "label": label,
            "module": "tg_signer.leave_runner",
            "spec": {
                "account": account,
                "session_dir": ".",
                "workdir": str(workdir),
                "days": float(cfg["days"]) if cfg.get("days") is not None else 7,
                "scan_types": _leave_scan_types(cfg),
                "include_groups": bool(cfg.get("include_groups")),
                "skip_pinned": bool(cfg.get("skip_pinned", True)),
                "exclude_keywords": _load_leave_keywords(workdir),
            },
        }
    if "抽奖" in sub_type:
        store = _load_giveaway_store(workdir)
        gcfg = store["tasks"].get(task_name)
        if not isinstance(gcfg, dict):
            return None
        spec = {
            "account": account,
            "workdir": str(workdir),
            "task": task_name,
            "session_dir": str(gcfg.get("session_dir") or "."),
            # 任务类型：channel=频道/群组，bot=百宝箱扫描，win=中奖扫描
            "source_type": str(gcfg.get("source_type") or "channel"),
            "bot_username": str(gcfg.get("bot_username") or ""),
            "scan_limit": gcfg.get("scan_limit"),
            # 仅作兼容透传：giveaway_runner 启动时会以全局设置为准
            "expired_stop_streak": sub.get("expired_stop_streak")
            or gcfg.get("expired_stop_streak"),
            "chats": [str(c) for c in (chats if chats else (gcfg.get("chats") or []))],
            "keywords": list(gcfg.get("keywords") or []),
            "auto_scan": bool(gcfg.get("auto_scan", True)),
            "auto_join": bool(gcfg.get("auto_join", True)),
            "ignore_history": bool(gcfg.get("ignore_history", True)),
            "max_joins": gcfg.get("max_joins"),
            "delay_min": gcfg.get("delay_min") or 0,
            "delay_max": gcfg.get("delay_max") or 0,
            "confirm_wait": int(gcfg.get("confirm_wait") or 8),
            "win_detect": bool(gcfg.get("win_detect", True)),
            # 限流保护：加入/解析节奏与配额（任务级配置）
            "join_pace_min": gcfg.get("join_pace_min"),
            "join_pace_max": gcfg.get("join_pace_max"),
            "join_hourly_cap": gcfg.get("join_hourly_cap"),
            "join_daily_cap": gcfg.get("join_daily_cap"),
            "join_flood_buffer": gcfg.get("join_flood_buffer"),
            "resolve_pace_min": gcfg.get("resolve_pace_min"),
            "resolve_pace_max": gcfg.get("resolve_pace_max"),
            # 超时（分钟→秒，全局设置）：0=不限
            "timeout": load_giveaway_timeout_min(workdir) * 60,
        }
        if global_qps is not None:
            # 组合任务启动页填写的覆盖值：本次运行不再读取全局 QPS
            spec["global_qps"] = float(global_qps)
        if account_qps is not None:
            # 单账号调用上限覆盖值：与全局 QPS 同一次运行口径
            spec["account_qps"] = float(account_qps)
        return {
            "label": label,
            "module": "tg_signer.giveaway_runner",
            "spec": spec,
        }
    if "run-once" in sub_type:
        args = ["-w", str(workdir), "-a", account, "run-once", task_name]
    elif "run 定时" in sub_type:
        args = ["-w", str(workdir), "-a", account, "run", task_name]
    else:
        return None
    return {"label": label, "args": args}


def _combo_sub_accounts(sub: dict, workdir) -> list[str]:
    """获取组合子任务自身绑定的账号列表（组合执行不再手动选账号）。

    - 自动抽奖：抽奖任务配置里的 accounts；
    - 批量退频道：退频道任务的 accounts（找不到任务时回退旧版全局配置）；
    - 签到 (run-once)：任务绑定账号（webui_task_accounts.json），无绑定时
      回退最近一次执行记录中的账号。
    """
    sub_type = str(sub.get("type") or "")
    task_name = str(sub.get("task") or "")
    if "抽奖" in sub_type:
        store = _load_giveaway_store(workdir)
        gcfg = store["tasks"].get(task_name) or {}
        return [str(a) for a in (gcfg.get("accounts") or []) if a]
    if "退频道" in sub_type:
        leave_task = next(
            (
                t
                for t in (_load_leave_tasks(workdir) or [])
                if str(t.get("name")) == task_name
            ),
            None,
        )
        if leave_task is not None:
            return [str(a) for a in (leave_task.get("accounts") or []) if a]
        return [
            str(a) for a in (_load_leave_config(workdir).get("accounts") or []) if a
        ]
    if "run-once" in sub_type:
        bound = load_task_accounts().get(f"{sub_type}|{task_name}", [])
        if bound:
            return [str(a) for a in bound if a]
        for r in reversed(load_task_history()):
            if (
                "签到 (run-once)" in str(r.get("task_type") or "")
                and str(r.get("task_name") or "") == task_name
            ):
                parts = str(r.get("accounts") or "").split(",")
                return [a.strip() for a in parts if a.strip()]
    return []


def combo_total_units(
    combo_subs: list[dict], sub_account_sets: list[list[str]], accounts: list[str]
) -> int:
    """组合任务总步数：按「(账号, 子任务) 单元」去重计数。

    每个子任务只在自己绑定的账号上执行，用「子任务数 × 全部账号数」会把
    没绑定该子任务的账号也算进去，导致总数虚高（如实际 65 个单元算成 72）；
    同名子任务重复出现时也只计一次。
    """
    labels = [f"{s.get('type')} · {s.get('task')}" for s in combo_subs]
    account_set = {str(a) for a in accounts}
    units: set[tuple[str, str]] = set()
    for label, accs in zip(labels, sub_account_sets, strict=True):
        for acc in accs:
            if str(acc) in account_set:
                units.add((str(acc), label))
    return len(units)


# 组合任务抽奖事件文件轮询间隔（秒），与独立抽奖任务的 GiveawayProcess 一致
COMBO_EVENTS_POLL_INTERVAL = 0.2


def _dispatch_combo_giveaway_event(line: str, client, loop, workdir: str) -> None:
    """解析组合抽奖事件文件的一行，把 event 交给消息中心（线程安全）。"""
    line = line.strip()
    if not line:
        return
    try:
        payload = json.loads(line)
    except json.JSONDecodeError:
        return
    if payload.get("kind") != "event":
        return
    ev = payload.get("event")
    if not isinstance(ev, dict):
        return
    try:
        if loop is not None:
            loop.call_soon_threadsafe(handle_giveaway_event, client, workdir, ev)
        else:
            # 拿不到事件循环（非 UI 上下文启动）时仍落盘提醒，只是不弹顶部通知
            handle_giveaway_event(None, workdir, ev)
    except RuntimeError:
        logger.debug("派发组合任务抽奖事件失败", exc_info=True)


def watch_combo_giveaway_events(
    proc: subprocess.Popen,
    path: Path,
    client,
    loop,
    workdir: str,
) -> None:
    """跟随组合任务抽奖子进程的 events 文件，进程退出后清理。

    combo_runner 以 ``python -m giveaway_runner '<spec>'`` 起子进程，WebUI 只
    持有 combo_runner 的句柄，没有独立抽奖任务那样的 GiveawayProcess；这里
    直接读子进程写的 events 文件，让「发言数任务」等提醒同样进入消息中心。
    """
    try:
        while not path.exists():
            if proc.poll() is not None:
                return
            time.sleep(COMBO_EVENTS_POLL_INTERVAL)
        with open(path, "rb") as fp:
            buf = b""
            while True:
                chunk = fp.read(65536)
                if chunk:
                    buf += chunk
                    *lines, buf = buf.split(b"\n")
                    for raw in lines:
                        _dispatch_combo_giveaway_event(
                            raw.decode("utf-8", "replace"), client, loop, workdir
                        )
                    continue
                if proc.poll() is not None:
                    break
                time.sleep(COMBO_EVENTS_POLL_INTERVAL)
            # 进程已退出：残留半行也尝试解析
            if buf:
                _dispatch_combo_giveaway_event(
                    buf.decode("utf-8", "replace"), client, loop, workdir
                )
    except OSError:
        logger.debug("读取组合任务抽奖事件文件失败", exc_info=True)
    finally:
        try:
            path.unlink()
        except OSError:
            pass


def _finalize_giveaway_chat_progress(item: dict, row: dict) -> None:
    """进程结束（含超时/异常）时收尾频道进度：未扫描频道也计入失败列表。"""
    total = int(row.get("chat_total") or 0)
    if not total:
        return
    status = str(row.get("status") or "")
    if status == "成功":
        row["chat_done"] = total
        row["failed_chats"] = []
    else:
        all_chats = (item.get("sub_chat_lists") or {}).get(
            str(row.get("chat") or "")
        ) or []
        ok_chats = (item.get("stats") or {}).get("chat_ok") or []
        if all_chats:
            row["failed_chats"] = [c for c in all_chats if c not in ok_chats]
        row["chat_done"] = len(ok_chats)
    stats = item.get("stats") or {}
    row["note"] = giveaway_progress_text(
        row, stats.get("sub_joined", 0), stats.get("sub_rounds", 0)
    )


def close_pending_details(run: dict, default_status: str) -> None:
    """进程结束后，把仍在「进行中」的子任务标记为最终状态。"""
    for item in run["procs"]:
        pos = item["stats"].get("current_pos")
        rows = run["details"]
        if pos is not None and pos < len(rows) and rows[pos]["status"] == "进行中":
            if default_status == "自动":
                rc = item["proc"].returncode
                rows[pos]["status"] = "成功" if rc == 0 else "失败"
            else:
                rows[pos]["status"] = default_status
            _finalize_giveaway_chat_progress(item, rows[pos])
    # 手动停止：兜底清理残留的「进行中」，避免记录已停止却仍显示进行中
    if default_status != "自动":
        for row in run["details"]:
            if row.get("status") == "进行中":
                row["status"] = default_status


def stop_run_core(record_id: str) -> tuple[str, Optional[dict]]:
    """停止运行中的任务并落盘历史（主控台与组合任务进度独立页面共用）。

    返回 (结果, 记录)：结果 ``stopped`` 已停止、``orphan`` 已校正孤儿记录
    （任务启动于上次服务运行期间，进程已脱离管理）、``missing`` 没有可停止的
    运行记录或历史记录。调用方负责刷新自己的界面。
    """
    run = TaskRunnerBlock.runs.get(record_id)
    if run is None:
        items = load_task_history()
        for r in items:
            if str(r.get("id") or "") == record_id and r.get("status") == "运行中":
                r["status"] = "已停止"
                r["result"] = "服务重启，任务已脱离管理，状态已校正"
                save_task_history(items)
                return "orphan", r
        return "missing", None
    for item in run["procs"]:
        proc = item["proc"]
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                logger.debug("任务进程 5 秒内未退出，强制结束", exc_info=True)
                proc.kill()
    TaskRunnerBlock.runs.pop(record_id, None)
    # 释放该任务占用的账号租约，并取消尚未轮到的排队条目
    task_service.TaskService.release_all(record_id)
    close_pending_details(run, "中断")
    record = run["record"]
    record["status"] = "已停止"
    record["details"] = list(run["details"])
    record["duration"] = TaskRunnerBlock._format_duration_ts(run["start_ts"])
    record["result"] = f"手动停止，耗时 {record['duration']}"
    update_task_history(record)
    return "stopped", record


def stop_all_runs() -> int:
    """停止所有运行中的签到/组合任务，返回实际停止的数量。"""
    count = 0
    for record_id in list(TaskRunnerBlock.runs.keys()):
        outcome, _ = stop_run_core(record_id)
        if outcome == "stopped":
            count += 1
    return count


class TaskRunnerBlock:
    """签到页执行面板：运行签到任务；组合任务由「组合任务」tab 复用 _launch 执行"""

    TASK_TYPES = [
        "签到 (run-once)",
        "签到 (run 定时)",
    ]

    # 服务进程级共享：所有浏览器标签页看到并管理同一批运行中的任务，
    # 服务重启后也据此把上次未结束的常驻任务自动恢复
    runs: dict[str, dict] = {}
    MAX_OUTPUT_LINES = 1000  # 共享输出缓冲上限，防止长时间运行内存无限增长
    MAX_RENDER_LINES = 200  # 日志区最多渲染的行数
    output_lines: deque[str] = deque(maxlen=MAX_OUTPUT_LINES)
    _line_seq: int = 0  # 累计追加行数（单调递增），用于各标签页增量渲染
    _clear_seq: int = 0  # 清空代次：清空输出时 +1，各标签页检测到变化后全量重绘
    _restore_done: bool = False
    # 服务端常驻补位任务：不依赖任何浏览器会话（手机锁屏/页面关闭后照样拉起
    # 待启动账号）。引用保存在类上，避免被事件循环当作弱引用回收
    _pending_scheduler_task: Optional[asyncio.Task] = None
    PENDING_SCHEDULER_INTERVAL = 1.0

    @classmethod
    def _append_output_line(cls, line: str) -> None:
        cls.output_lines.append(line)
        cls._line_seq += 1

    @classmethod
    def drain_output(cls) -> None:
        """把各运行任务队列里的输出转存到共享日志缓冲。

        与 UI 渲染解耦：组合任务在「组合任务」tab 下启动、进度独立页面单独打开
        或主控台已关闭时也要持续收集，否则进度页/进度快照读不到任何日志。
        """
        for run in list(cls.runs.values()):
            q = run.get("queue")
            if q is None:
                continue
            while not q.empty():
                cls._append_output_line(q.get())

    @classmethod
    def _lines_since(cls, seq: int) -> list[str]:
        """返回 seq 之后追加的行（deque 淘汰旧行后起点自动截断）。"""
        lines = list(cls.output_lines)
        return lines[max(0, seq - (cls._line_seq - len(lines))) :]

    @classmethod
    def last_lines(cls, n: int) -> list[str]:
        return list(cls.output_lines)[-n:]

    def __init__(self) -> None:
        # 每日定时签到置顶：放在 tab 最上方，配置一次后到点自动执行
        self._build_daily_sign_section()
        ui.label("选择任务类型、任务与账号启动；历史可复制参数。").classes(
            "text-sm text-gray-500 tgs-tab-intro"
        )

        with ui.row().classes("w-full items-center gap-2 flex-wrap tgs-tab-actions"):
            ui.button(
                "新增任务", icon="add", color="primary", on_click=self.open_dialog
            )

        self.status_label = ui.label("当前状态：空闲").classes(
            "text-sm text-gray-500 tgs-run-status"
        )

        # ---- 任务历史 ----
        ui.separator().classes("my-2")
        self.history_table = (
            ui.table(
                columns=[
                    {
                        "name": "time",
                        "label": "执行时间",
                        "field": "time",
                        "align": "left",
                        # 时间不允许换行：任务名过长时列宽会被挤压，时间断成多行很难读
                        "style": "white-space: nowrap; min-width: 132px;",
                    },
                    {
                        "name": "type",
                        "label": "任务类型",
                        "field": "type",
                        "align": "left",
                    },
                    {
                        "name": "task",
                        "label": "任务名",
                        "field": "task",
                        "align": "left",
                    },
                    {
                        "name": "accounts",
                        "label": "账号",
                        "field": "accounts",
                        "align": "left",
                    },
                    {
                        "name": "status",
                        "label": "状态",
                        "field": "status",
                        "align": "left",
                    },
                    {
                        "name": "duration",
                        "label": "执行时长",
                        "field": "duration",
                        "align": "left",
                    },
                    {
                        "name": "result",
                        "label": "结果",
                        "field": "result",
                        "align": "left",
                        "style": "min-width: 340px;",
                        "classes": "result-col",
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
                pagination=5,
            )
            .classes("w-full tgs-desktop-table")
            .props("flat dense")
        )
        # 移动端（<=640px）用纵向卡片列表替代横滑宽表，桌面端隐藏
        self.history_rows: list[dict] = []
        self._cards_limit = 5
        self.history_cards = ui.column().classes("w-full gap-2 tgs-mobile-cards mt-1")
        # 状态列渲染为彩色徽章：已完成=绿、失败=红、运行中=蓝、其他=灰
        # 附带 data-runstatus=<任务id>，停止任务时用 JS 就地改为「停止中」，避免整表重渲染
        self.history_table.add_slot(
            "body-cell-status",
            '<q-td :props="props">'
            '<q-badge :data-runstatus="props.row.id" '
            ":color=\"props.row.status === '已完成' ? 'positive' : "
            "props.row.status === '失败' ? 'negative' : "
            "props.row.status === '运行中' || props.row.status === '排队中' "
            "? 'info' : 'grey-6'\">"
            "{{ props.row.status }}</q-badge></q-td>",
        )
        # 任务名列：单行截断，完整名称放 title，避免长名字把其他列挤变形
        self.history_table.add_slot(
            "body-cell-task",
            '<q-td :props="props">'
            '<span :title="props.row.task" '
            'style="display: block; max-width: 220px; overflow: hidden; '
            'text-overflow: ellipsis; white-space: nowrap;">'
            "{{ props.row.task }}</span></q-td>",
        )
        # 账号列：多账号只显示「N 个：前几个…」，完整列表放 title，避免撑爆宽表
        self.history_table.add_slot(
            "body-cell-accounts",
            '<q-td :props="props">'
            '<span :title="props.row.accounts_full" '
            'style="display: block; max-width: 220px; overflow: hidden; '
            'text-overflow: ellipsis; white-space: nowrap;">'
            "{{ props.row.accounts_short }}</span></q-td>",
        )
        # 执行时长列：运行中用 run_javascript 直接改写文本（data-rundur=<任务id>）
        self.history_table.add_slot(
            "body-cell-duration",
            '<q-td :props="props">'
            '<span :data-rundur="props.row.id">{{ props.row.duration }}</span></q-td>',
        )
        # 结果列：给文字一个固定 data-runres=<任务id>（桌面表格单元格与移动端卡片
        # 各有一份），运行中进度用 run_javascript 直接改写两处文本，
        # 避免整表重渲染吞掉按钮点击
        self.history_table.add_slot(
            "body-cell-result",
            '<q-td :props="props">'
            '<span :data-runres="props.row.id" '
            'style="white-space: pre-line; overflow-wrap: break-word; '
            'display: block; width: 100%;">'
            "{{ props.row.result }}</span>"
            "</q-td>",
        )
        # 操作列：所有行显示「复制」「明细」（用该行参数打开新增弹窗/查看子任务明细），运行中的行额外显示「停止」
        self.history_table.add_slot(
            "body-cell-actions",
            '<q-td :props="props" class="col-actions">'
            '<q-btn flat dense color="primary" '
            'label="复制" @click="$parent.$emit(\'duplicateTask\', props.row)" />'
            '<q-btn flat dense color="grey-8" '
            'label="明细" @click="$parent.$emit(\'detailTask\', props.row)" />'
            "<q-btn v-if=\"props.row.status === '运行中' || "
            'props.row.status === \'排队中\'" flat dense color="negative" '
            'label="停止" @click="$parent.$emit(\'stopTask\', props.row)" />'
            "</q-td>",
        )
        self.history_table.on("stopTask", self._on_stop_event)
        self.history_table.on("duplicateTask", self._on_duplicate_event)
        self.history_table.on("detailTask", self._on_detail_event)

        self.log_panel = LogPanel(
            "实时输出",
            mode="lines",
            height=None,
            box_classes="sign-log-area",
            box_style=LOG_AREA_STYLE,
            empty_text="暂无实时输出，任务开始运行后会显示在这里",
            title_classes="text-md font-semibold",
            row_classes="w-full items-center justify-between",
            on_copy=lambda: copy_log_lines(
                TaskRunnerBlock.last_lines(COPY_LOG_MAX_LINES)
            ),
            on_clear=self.clear_log,
        )
        self.log_area = self.log_panel.scroll
        self.log_list = self.log_panel.body
        # 增量渲染状态：记录 DOM 中已渲染的 label 与行序号/清空代次
        self._rendered_labels: deque[ui.label] = deque()
        self._last_render_seq: Optional[int] = None
        self._last_clear_seq: int = 0

        # 轮询改用独立后台任务而非 ui.timer：页面重建（root.clear）会删除
        # timer 的父 slot，ui.timer 内部访问已删 slot 会抛 RuntimeError；
        # create_poll_task 持有引用并记录异常，仅在会话被删除时退出。
        self._poll_enabled = False
        self._poll_client = ui.context.client
        self._poll_task = create_poll_task(
            self._poll_forever(), name="run-poll", client=self._poll_client
        )
        # 任务历史走 Store 内存快照：变更（含其他实例写入）时主动刷新表格，
        # 不再依赖 2 秒轮询把 JSON 文件整份读回解析。页面关闭时自动退订。
        self._unsubscribe_history = subscribe_task_history(self._on_history_changed)
        self._poll_client.on_delete(self._unsubscribe_history)

        # ---- 新增任务弹窗 ----
        with (
            ui.dialog().props(
                "transition-show=fade transition-hide=fade"
            ) as self.dialog,
            ui.card().classes("w-full max-w-2xl"),
        ):
            add_dialog_close_button(self.dialog)
            ui.label("新增任务").classes("text-lg font-semibold")
            with ui.row().classes("items-end w-full gap-3 flex-wrap"):
                self.type_select = ui.select(
                    label="任务类型",
                    options=self.TASK_TYPES,
                    value=self.TASK_TYPES[0],
                    on_change=self._on_type_change,
                ).classes("min-w-[240px]")

                self.task_select = ui.select(
                    label="选择任务",
                    options=[],
                    with_input=True,
                    on_change=self._on_task_change,
                ).classes("min-w-[200px]")

                self.account_select = (
                    ui.select(
                        label="选择账号（可多选）",
                        options=[],
                        multiple=True,
                    )
                    .classes("min-w-[240px]")
                    .props("use-chips")
                )
                attach_select_all(self.account_select)
            with ui.row().classes("items-center gap-2 w-full") as self.binding_row:
                self.binding_label = ui.label("").classes("text-sm text-primary")
                ui.button("更改账号", on_click=self._show_account_select).props(
                    "flat dense"
                )
            self.binding_row.set_visibility(False)
            ui.label("账号来自 .session；多选时每账号一个进程。").classes(
                "text-xs text-gray-500"
            )
            # 只保留主操作：关闭走右上角 X，底部不再重复「取消」
            with ui.row().classes("gap-2 justify-end w-full tgs-dialog-footer"):
                ui.button("执行", color="primary", on_click=self.start_task)

    # ---- 每日定时签到（置顶卡片） ----

    def _build_daily_sign_section(self) -> None:
        cfg = load_sign_schedule()
        options = list_task_names("signer", state.workdir)
        task_value = str(cfg.get("task") or "")
        account_options = self._get_account_names()
        account_value = [
            str(a) for a in (cfg.get("accounts") or []) if str(a) in account_options
        ]
        with ui.card().classes("w-full border rounded-xl tgs-daily-sign"):
            with ui.row().classes("w-full items-center gap-2 flex-wrap"):
                ui.icon("alarm").classes("text-primary")
                ui.label("每日定时签到").classes("text-base font-semibold")
                self.daily_switch = ui.switch("启用", value=bool(cfg.get("enabled")))
                self.daily_status = ui.label("").classes("text-xs text-gray-500")
            with ui.row().classes("w-full items-end gap-2 flex-wrap"):
                self.daily_time = (
                    ui.input(
                        label="执行时间",
                        value=str(cfg.get("time") or DEFAULT_SIGN_TIME),
                    )
                    .props('mask="##:##" outlined dense')
                    .classes("min-w-[130px]")
                    .tooltip("HH:MM，每天到这个时间自动执行一次签到任务")
                )
                self.daily_task = ui.select(
                    label="签到任务",
                    options=options,
                    value=task_value if task_value in options else None,
                    with_input=True,
                ).classes("min-w-[200px]")
                self.daily_accounts = (
                    ui.select(
                        label="账号（留空＝任务绑定账号）",
                        options=account_options,
                        multiple=True,
                        value=account_value,
                    )
                    .classes("min-w-[240px]")
                    .props("use-chips")
                )
                ui.button("保存定时", color="primary", on_click=self._save_daily_sign)
        self._refresh_daily_status()

    def _refresh_daily_options(self) -> None:
        """刷新置顶卡片的任务/账号候选（新增任务或账号变化后可见）。"""
        options = list_task_names("signer", state.workdir)
        self.daily_task.options = options
        if self.daily_task.value not in options:
            self.daily_task.value = None
        self.daily_task.update()
        accounts = self._get_account_names()
        self.daily_accounts.options = accounts
        self.daily_accounts.value = [
            a for a in (self.daily_accounts.value or []) if a in set(accounts)
        ]
        self.daily_accounts.update()
        self._refresh_daily_status()

    def _refresh_daily_status(self) -> None:
        cfg = load_sign_schedule()
        parts = [f"下次执行：{describe_next_run(cfg)}"]
        if cfg.get("last_run_at"):
            parts.append(f"上次执行：{cfg['last_run_at']}")
        if cfg.get("enabled") and not str(cfg.get("task") or ""):
            parts.append("请先选择签到任务")
        self.daily_status.text = " · ".join(parts)
        self.daily_status.update()

    def _save_daily_sign(self) -> None:
        enabled = bool(self.daily_switch.value)
        hhmm = parse_hhmm(self.daily_time.value)
        task = str(self.daily_task.value or "").strip()
        accounts = [str(a) for a in (self.daily_accounts.value or []) if a]
        if hhmm is None:
            if enabled:
                ui.notify("执行时间格式不正确", type="warning")
                return
            # 仅关闭定时：时间无效时沿用已保存时间，不影响关闭操作
            hhmm = parse_hhmm(load_sign_schedule().get("time")) or parse_hhmm(
                DEFAULT_SIGN_TIME
            )
        if enabled and not task:
            ui.notify("请选择要定时执行的签到任务", type="warning")
            return
        try:
            # 读-改-写：保留后台调度写入的「上次执行」记录
            update_sign_schedule(
                enabled=enabled,
                time=f"{hhmm[0]:02d}:{hhmm[1]:02d}",
                task=task,
                accounts=accounts,
            )
        except (TimeoutError, OSError) as exc:
            notify_error(exc)
            return
        self._refresh_daily_status()
        ui.notify(
            f"已保存每日定时签到：{hhmm[0]:02d}:{hhmm[1]:02d} {task}"
            if enabled
            else "已关闭每日定时签到",
            type="positive",
        )

    def _get_task_names(
        self, task_type: str | None = None
    ) -> list[str]:  # tgs-io-allow: 用户打开详情/复制任务时一次性读取
        if task_type is None:
            task_type = self.type_select.value or ""
        workdir = state.workdir
        if "签到" in task_type:
            return list_task_names("signer", workdir)
        elif "抽奖" in task_type:
            store = _load_giveaway_store(state.workdir)
            return sorted(
                store["tasks"].keys(), key=lambda k: int(k) if str(k).isdigit() else 0
            )
        elif "退频道" in task_type:
            return ["默认配置"]
        return []

    def _get_combo_task_names(self, task_type: str) -> list[str] | dict[str, str]:
        """组合任务弹窗的任务下拉：签到 (run-once) 列出 signs/ 下所有签到任务
        （含从未执行过的），并合并历史上执行过的任务名，附「账号｜频道」摘要；
        自动抽奖列出「编号｜账号｜监控对象」；其余类型沿用 _get_task_names。
        各类型均按创建时间倒序（最新的在前）。"""
        if "run-once" in task_type:
            history_accounts: dict[str, str] = {}
            for r in reversed(load_task_history()):
                if "签到 (run-once)" not in str(r.get("task_type") or ""):
                    continue
                name = str(r.get("task_name") or "")
                if name and name not in history_accounts:
                    history_accounts[name] = str(r.get("accounts") or "").strip()
            bound = load_task_accounts()
            # 签到任务按创建时间倒序：signs/ 目录创建时间新的在前
            signs_root = get_workdir(state.workdir) / CONFIG_META["signer"][0]
            config_names = sorted(
                list_task_names("signer", state.workdir),
                key=lambda n: (
                    (signs_root / n).stat().st_ctime
                    if (signs_root / n).is_dir()
                    else 0.0
                ),
                reverse=True,
            )
            ordered = config_names + [
                n for n in history_accounts if n not in set(config_names)
            ]
            names: dict[str, str] = {}
            for name in ordered:
                bound_accs = [
                    str(a) for a in bound.get(f"签到 (run-once)|{name}", []) if a
                ]
                accounts = (
                    "、".join(bound_accs)
                    if bound_accs
                    else history_accounts.get(name, "")
                )
                chats_text = ""
                try:
                    entry = load_config("signer", name, state.workdir)
                    chats = entry.payload.get("chats") or []
                    labels = [
                        str(c.get("name") or c.get("chat_id") or "") for c in chats
                    ]
                    labels = [x for x in labels if x]
                    chats_text = "、".join(labels[:5])
                    if len(labels) > 5:
                        chats_text += f" 等{len(labels)}个"
                except (FileNotFoundError, ValueError, OSError, KeyError, TypeError):
                    logger.debug("读取签到任务配置失败：%s", name, exc_info=True)
                names[name] = (
                    f"{name}｜账号：{accounts or '未绑定'}｜频道：{chats_text or '未设置'}"
                )
            return names
        if "抽奖" in task_type:
            store = _load_giveaway_store(state.workdir)
            title_map = _chat_title_map(state.workdir)
            opts: dict[str, str] = {}
            for tid in sorted(
                store["tasks"].keys(),
                key=lambda k: int(k) if str(k).isdigit() else 0,
                reverse=True,  # 创建时间倒序：编号大的（新建的）在前
            ):
                cfg = store["tasks"][tid] or {}
                type_label = _giveaway_type_label(cfg)
                accounts = "、".join(str(a) for a in (cfg.get("accounts") or []))
                chats = [str(c) for c in (cfg.get("chats") or [])]
                # 监控对象优先显示频道/群组名称，未缓存的保留原 id
                labels = [title_map.get(c, c) for c in chats]
                chats_text = "、".join(labels[:5])
                if len(labels) > 5:
                    chats_text += f" 等{len(labels)}个"
                opts[str(tid)] = (
                    f"{tid}｜{type_label}｜账号：{accounts or '未设置'}"
                    f"｜监控：{chats_text or '未设置'}"
                )
            return opts
        if "退频道" in task_type:
            # 批量退频道为任务列表模式：仅列出「自动退出」任务（排除仅扫描任务），
            # 按创建时间倒序；序号与「批量退频道」tab 一致（按创建顺序，最早为 1）
            all_tasks = _load_leave_tasks(state.workdir) or []
            total = len(all_tasks)
            opts = {}
            for j, t in enumerate(reversed(all_tasks)):
                name = str(t.get("name") or "")
                if not name or not t.get("auto_leave"):
                    continue
                accs = "、".join(str(a) for a in (t.get("accounts") or []))
                days = t.get("days")
                days_text = "—" if days is None else f"{float(days):g}"
                opts[name] = (
                    f"{total - j}｜{name}"
                    f"（{days_text}天｜自动退出｜账号：{accs or '未设置'}）"
                )
            return opts
        return self._get_task_names(task_type)

    def _get_account_names(
        self,
    ) -> list[str]:  # tgs-io-allow: 用户打开详情/复制任务时一次性读取
        """账号来自启动目录下的 session 文件（与任务子进程 session_dir='.' 一致），
        另附加 TG_ACCOUNT 环境变量；排除停用账户，按账户管理中拖动的顺序排列。"""
        names = sorted(p.stem for p in Path(".").glob("*.session"))
        env_account = os.environ.get("TG_ACCOUNT")
        if env_account and env_account not in names:
            names.append(env_account)
        disabled = load_disabled_accounts(state.workdir)
        return apply_account_order(
            [n for n in names if n not in disabled], state.workdir
        )

    def _refresh_accounts(self) -> None:
        options = self._get_account_names()
        self.account_select.options = with_select_all(options)
        if self.account_select.value:
            self.account_select.value = [
                v for v in self.account_select.value if v in options
            ]
        self.account_select.update()

    def _reconcile_history(self, items: list[dict]) -> bool:
        """校正历史中的孤儿「运行中」记录。

        服务重启后 self.runs 为空，重启前启动的子进程已脱离本服务管理，
        历史里残留的「运行中」永远无法停止。这里统一标记为「已停止」。
        返回是否发生过校正（调用方据此持久化）。
        """
        changed = False
        for r in items:
            if r.get("status") == "运行中" and str(r.get("id") or "") not in self.runs:
                r["status"] = "已停止"
                r["result"] = "服务重启，任务已中断"
                changed = True
        if changed:
            save_task_history(items)
        return changed

    def _on_history_changed(self) -> None:
        """任务历史变更回调（在事件循环线程执行）。"""
        if not is_client_alive(self._poll_client):
            return
        try:
            with self._poll_client:
                self._refresh_history_table()
        except Exception:  # noqa: BLE001 - 页面重建竞态，不打断订阅分发
            logger.debug("任务历史变更刷新失败", exc_info=True)

    def _refresh_history_table(self) -> None:
        items = load_task_history()
        self._reconcile_history(items)
        # 组合任务的历史只在「组合任务」tab 展示，签到页列表不混入组合任务记录；
        # 孤儿「运行中」校正仍按全量数据处理，避免组合任务状态残留。
        visible = [r for r in items if "组合" not in str(r.get("task_type") or "")]

        def _id_key(r: dict) -> int:
            v = str(r.get("id") or "")
            return int(v) if v.isdigit() else 0

        rows = []
        for r in sorted(visible, key=_id_key, reverse=True):
            acc_short, acc_full = list_field_summary(r.get("accounts"))
            rid = str(r.get("id") or "")
            # 运行中的记录明细只在内存里（收尾才落库），优先取内存的最新明细
            run = self.runs.get(rid)
            details = (run or {}).get("details") or r.get("details") or []
            failed_count = sum(1 for d in details if d.get("status") == "失败")
            rows.append(
                {
                    "id": r.get("id", ""),
                    "time": r.get("start_time", ""),
                    "type": r.get("task_type", ""),
                    "task": r.get("task_name", ""),
                    "accounts": r.get("accounts", ""),
                    # 桌面表格只展示缩略账号，完整列表放 title；移动端卡片另行缩略
                    "accounts_short": acc_short,
                    "accounts_full": acc_full,
                    "status": r.get("status", ""),
                    "duration": r.get("duration") or "—",
                    "result": r.get("result", ""),
                    "failed_count": failed_count,
                }
            )
        self.history_rows = rows
        self.history_table.rows = rows
        self.history_table.update()
        self._render_history_cards()
        # 定时任务到点启动会追加历史记录：顺带把置顶卡片的下次/上次执行刷新掉
        if getattr(self, "daily_status", None) is not None:
            self._refresh_daily_status()

    @staticmethod
    def _status_color(status: str) -> str:
        if status == "已完成":
            return "positive"
        if status == "失败":
            return "negative"
        if status == "排队中":
            return "warning"
        if status == "运行中":
            return "info"
        return "grey-6"

    def _render_history_cards(self) -> None:
        """移动端卡片列表：与桌面表格共用同一批行数据与操作。"""
        self.history_cards.clear()
        with self.history_cards:
            shown = self.history_rows[: self._cards_limit]
            if not shown:
                ui.label("暂无记录").classes("text-sm text-gray-400 tgs-empty")
            for idx, row in enumerate(shown, 1):
                with ui.card().classes("w-full mobile-list-card border"):
                    with ui.row().classes(
                        "w-full items-center gap-2 no-wrap justify-between"
                    ):
                        ui.label(f"任务 #{idx} · {row.get('task') or '-'}").classes(
                            "text-base font-semibold truncate min-w-0"
                        )
                        status = row.get("status") or "未知"
                        rid = str(row.get("id") or "")
                        ui.badge(status).props(
                            f"color={self._status_color(status)}"
                        ).classes("shrink-0").props(f'data-runstatus="{rid}"')
                    acc_summary, acc_full = list_field_summary(row.get("accounts"))
                    card_fields = [("类型", row.get("type"))]
                    # 未运行过的记录不再显示空白「执行时长 / 执行时间 —」
                    duration_text = str(row.get("duration") or "")
                    if duration_text not in ("", "—") or row.get("status") == "运行中":
                        card_fields.append(
                            (
                                "执行时长",
                                row.get("duration"),
                                False,
                                False,
                                None,
                                str(row.get("id") or ""),
                            )
                        )
                    card_fields.append(("账号", acc_summary, True, True, acc_full))
                    time_text = str(row.get("time") or "")
                    if time_text not in ("", "—"):
                        card_fields.append(("执行时间", row.get("time"), True))
                    mobile_card_fields(card_fields)
                    mobile_card_result(
                        "结果",
                        row.get("result") or "",
                        runres=str(row.get("id") or ""),
                    )
                    with ui.row().classes("w-full mobile-card-actions"):
                        ui.button(
                            "复制",
                            on_click=lambda r=row: self._duplicate_row(r),
                        ).props("flat dense color=primary")
                        ui.button(
                            "明细",
                            on_click=lambda r=row: self._detail_row(r),
                        ).props("flat dense color=grey-8")
                        failed_n = int(row.get("failed_count") or 0)
                        if failed_n > 0 and "签到" in str(row.get("type") or ""):
                            running = row.get("status") in ("运行中", "排队中")
                            retry_btn = ui.button(
                                "重试失败",
                                on_click=lambda r=row: self._retry_failed_row(r),
                            ).props("flat dense color=primary")
                            retry_btn.tooltip(
                                "任务运行中，结束后可重试失败频道"
                                if running
                                else f"重试该次运行的 {failed_n} 个失败频道"
                            )
                            if running:
                                retry_btn.set_enabled(False)
                        if row.get("status") in ("运行中", "排队中"):
                            ui.button(
                                "停止",
                                on_click=functools.partial(
                                    self._stop_with_feedback,
                                    str(row.get("id") or ""),
                                ),
                            ).props("flat dense color=negative")
            if len(self.history_rows) > self._cards_limit:
                ui.button(
                    f"展开更多（共 {len(self.history_rows)} 条）",
                    on_click=self._show_more_cards,
                ).props("flat dense").classes("w-full")

    def _show_more_cards(self) -> None:
        self._cards_limit += 10
        self._render_history_cards()

    def clear_history(self) -> None:
        save_task_history([])
        self._refresh_history_table()
        ui.notify("已清空任务历史", type="positive")

    def open_dialog(self) -> None:  # tgs-io-allow: 用户打开详情/复制任务时一次性读取
        self._refresh_accounts()
        self._on_type_change()
        # 任务选中后按绑定账号自动填充，无需手动选择
        self._on_task_change()
        self.dialog.open()

    def _on_type_change(self) -> None:
        self.task_select.options = self._get_task_names()
        # 只有一个任务时默认选中，否则清空选择
        if len(self.task_select.options) == 1:
            self.task_select.value = self.task_select.options[0]
        else:
            self.task_select.value = None
        self.task_select.update()

    def _get_bound_accounts(self, task_name: str) -> list[str]:
        """任务已绑定的账号（过滤掉当前已不存在的账号）。"""
        task_type = self.type_select.value or ""
        bound = load_task_accounts().get(f"{task_type}|{task_name}", [])
        options = self.account_select.options or []
        return [a for a in bound if a and a in options]

    def _on_task_change(self) -> None:
        """任务选择变化：有绑定时直接使用绑定账号并隐藏选择框，无绑定时默认全选。"""
        task_name = self.task_select.value
        bound = self._get_bound_accounts(task_name) if task_name else []
        if bound:
            self.account_select.value = list(bound)
            self.binding_label.text = (
                f"已绑定账号：{'、'.join(bound)}，执行时无需再选择"
            )
            self.account_select.set_visibility(False)
            self.binding_row.set_visibility(True)
        else:
            self.binding_row.set_visibility(False)
            self.account_select.set_visibility(True)
            if not self.account_select.value and self.account_select.options:
                self.account_select.value = [
                    v for v in self.account_select.options if v != SELECT_ALL_KEY
                ]
        self.account_select.update()
        self.binding_row.update()

    def _show_account_select(self) -> None:
        """点击「更改账号」：重新显示账号选择框，绑定账号已预填可直接调整。"""
        self.binding_row.set_visibility(False)
        self.account_select.set_visibility(True)
        self.account_select.update()

    def _build_args(self, account: str, task_type: str, task_name: str) -> list[str]:
        workdir = str(state.workdir)
        # 根命令选项（-w/-a）必须位于子命令之前
        if "run-once" in task_type:
            return ["-w", workdir, "-a", account, "run-once", task_name]
        elif "run 定时" in task_type:
            return ["-w", workdir, "-a", account, "run", task_name]
        return []

    def start_task(self) -> None:
        task_name = self.task_select.value
        if not task_name:
            ui.notify("请先选择任务", type="warning")
            return
        accounts = [a for a in (self.account_select.value or []) if a]
        if not accounts:
            ui.notify("请至少选择一个账号", type="warning")
            return
        # 记住该任务使用的账号，下次执行无需再选
        save_task_binding(self.type_select.value or "", task_name, accounts)
        if self._launch(self.type_select.value or "", task_name, accounts):
            self.dialog.close()

    def _notify(self, message: str, notify_type: str = "positive") -> None:
        """界面提示：定时调度等无浏览器会话的调用方直接跳过。"""
        if not getattr(self, "_ui_alive", True):
            return
        try:
            ui.notify(message, type=notify_type)
        except RuntimeError:
            logger.debug("无客户端会话，跳过任务启动提示: %s", message)

    def _launch(
        self,
        task_type: str,
        task_name: str,
        accounts: list[str],
        auto: bool = False,
        sub_indexes: list[int] | None = None,
        start_at: str | None = None,
        retry_interval_seconds: int | None = None,
        max_retries: int | None = None,
        max_accounts: int | None = None,
        global_qps: float | None = None,
        account_qps: float | None = None,
    ) -> bool:
        """启动一个任务（每账号一个子进程）。auto=True 表示服务重启后的自动恢复。

        组合任务可通过 ``sub_indexes``（子任务下标，0 起）只执行勾选的子任务，
        None 表示全部执行；``start_at``（``YYYY-MM-DD HH:MM:SS``）非空时，
        子进程先等到该时间，再检测 TG 网络并按 ``retry_interval_seconds``
        间隔重试最多 ``max_retries`` 次。

        ``max_accounts`` / ``global_qps`` / ``account_qps`` 为组合任务启动页
        的可选覆盖：非 None 时本次运行按该值限制同时执行的账号数、抽奖子任务
        的全局 QPS 与单账号 QPS，否则沿用右上角「设置」里的全局值。
        """
        is_combo = "组合" in task_type
        combo_subs: list[dict] = []
        sub_account_sets: list[list[str]] = []
        if is_combo:
            combo = next(
                (
                    c
                    for c in load_composite_tasks(state.workdir) or []
                    if c.get("name") == task_name
                ),
                None,
            )
            if not combo or not combo.get("subs"):
                self._notify("组合任务不存在或没有子任务", "warning")
                return False
            combo_subs = combo["subs"]
            if sub_indexes is not None:
                combo_subs = [
                    sub for i, sub in enumerate(combo_subs) if i in set(sub_indexes)
                ]
                if not combo_subs:
                    self._notify("请至少勾选一个子任务", "warning")
                    return False
            # 抽奖子任务：附带当前全局「连续已开奖止损」值作兼容透传，
            # 实际以 giveaway_runner 启动时读取的全局设置为准
            streak = load_giveaway_expired_stop_streak(state.workdir)
            combo_subs = [dict(sub) for sub in combo_subs]
            for sub in combo_subs:
                if "抽奖" in str(sub.get("type") or ""):
                    sub["expired_stop_streak"] = streak
            if accounts:
                # 执行弹窗显式指定账号：所有子任务仅用所选账号（覆盖绑定账号）
                available = set(self._get_account_names())
                accounts = [a for a in accounts if a in available]
                if not accounts:
                    self._notify("所选账号均不可用", "warning")
                    return False
                sub_account_sets = [list(accounts) for _ in combo_subs]
            else:
                # 默认：各子任务使用其自身绑定的账号并集
                sub_account_sets = [
                    _combo_sub_accounts(sub, state.workdir) for sub in combo_subs
                ]
                accounts = []
                for accs in sub_account_sets:
                    for a in accs:
                        if a and a not in accounts:
                            accounts.append(a)
                available = set(self._get_account_names())
                accounts = [a for a in accounts if a in available]
                if not accounts:
                    self._notify("组合任务的子任务都没有绑定可用账号", "warning")
                    return False
        # 全局设置「账号被占用时直接报错」：选中账号与运行中任务重叠则拒绝启动
        try:
            task_service.TaskService.ensure_available(state.workdir, accounts)
        except task_service.AccountBusyError as exc:
            self._notify(str(exc), "warning")
            return False
        # 多账号时打乱启动顺序，避免每次都按相同顺序发言
        accounts = [a for a in accounts if a]
        random.shuffle(accounts)
        env = os.environ.copy()
        env["PYTHONPATH"] = str(SOURCE_ROOT)
        # 每个账号进程各自随机打乱频道执行顺序，避免所有账号按相同顺序发同一批频道
        env["TG_SIGNER_SHUFFLE_CHATS"] = "1"
        # 多账号错峰启动：打乱后的第 i 个账号在 ACCOUNT_STAGGER_SPREAD 跨度内
        # 按槽位递增分配随机延迟（相邻账号至少隔半个槽位），避免同一群里
        # 连续出现多个账号的签到消息
        stagger_delays: Dict[str, int] = {}
        if len(accounts) > 1:
            gap = ACCOUNT_STAGGER_SPREAD / len(accounts)
            for i, account in enumerate(accounts):
                stagger_delays[account] = int(i * gap + random.uniform(0, gap * 0.5))
        record = {
            "id": f"{time.time_ns()}",
            "start_time": f"{datetime.now():%Y-%m-%d %H:%M:%S}",
            "task_type": task_type,
            "task_name": task_name,
            "accounts": ", ".join(accounts),
            "status": "运行中",
            "duration": "",
            "result": "服务重启后自动恢复" if auto else "",
        }
        if start_at:
            record["result"] = f"等待开始时间 {start_at}"
        if is_combo:
            # 失败自动重试次数随本次运行记录保存：任务收尾时据此自动重试失败项
            record["auto_retry_times"] = normalize_auto_retry_times(
                combo.get("auto_retry_times")
            )
            # 启动页覆盖值随记录保存：失败项重试仍按同一限速执行，
            # 进度页也能看出这次运行用的是覆盖值而非全局值
            if max_accounts is not None:
                record["max_accounts_override"] = int(max_accounts)
            if global_qps is not None:
                record["global_qps_override"] = float(global_qps)
            if account_qps is not None:
                record["account_qps_override"] = float(account_qps)
        # 每个子任务的参与账号（含尚未启动、仍在排队的账号）：进度页据此
        # 把排队中的账号落到对应子任务卡片上，而不是缺行或落到灰色「等待」
        sub_account_maps: Dict[str, list[str]] = {}
        if is_combo:
            sub_account_maps = {
                f"{sub.get('type')} · {sub.get('task')}": [str(a) for a in accs]
                for sub, accs in zip(combo_subs, sub_account_sets, strict=True)
            }
        procs: list[dict] = []
        run_queue: queue.Queue = queue.Queue()
        chats_labels = [] if is_combo else self._chat_labels(task_name)
        detail_rows: list[dict] = []
        # 组合任务里抽奖子任务的 events 文件：WebUI 侧跟随并把提醒写入消息中心
        combo_event_loop = None
        if is_combo:
            try:
                combo_event_loop = asyncio.get_running_loop()
            except RuntimeError:
                combo_event_loop = None

        def start_account(account: str) -> dict | None:
            """启动单个账号的子进程；失败返回 None。

            独立成函数是为了按全局「同时扫描账号数」排队：槽位空出后再调用它。
            """
            combo_events: list[Path] = []
            spec_subs: list[dict] = []
            # 抽奖子任务的频道总数与频道列表：解析频道完成标记时初始化数字进度
            sub_chat_totals: dict[str, int] = {}
            sub_chats_by_label: dict[str, list[str]] = {}
            if is_combo:
                # 组合任务：每账号一个进程，进程内按顺序执行该账号参与的全部子任务
                for sub, sub_accs in zip(combo_subs, sub_account_sets, strict=True):
                    if account not in sub_accs:
                        continue
                    built = build_combo_sub_spec(
                        account,
                        sub,
                        state.workdir,
                        global_qps=global_qps,
                        account_qps=account_qps,
                    )
                    if built:
                        if (
                            str(built.get("module") or "")
                            == "tg_signer.giveaway_runner"
                        ):
                            spec = built.get("spec") or {}
                            if str(spec.get("source_type") or "channel") == "channel":
                                label = str(built.get("label") or "")
                                chat_list = [str(c) for c in (spec.get("chats") or [])]
                                if label and chat_list:
                                    sub_chat_totals[label] = len(chat_list)
                                    sub_chats_by_label[label] = chat_list
                            log_dir = Path(state.workdir) / "logs"
                            log_dir.mkdir(parents=True, exist_ok=True)
                            events_path = (
                                log_dir / f"giveaway-combo-{uuid.uuid4().hex}.jsonl"
                            )
                            built["spec"]["events_file"] = str(events_path)
                            combo_events.append(events_path)
                        spec_subs.append(built)
                if not spec_subs:
                    self._notify(f"无法构建命令: {account}", "warning")
                    return None
                spec_payload = {"subs": spec_subs}
                if start_at:
                    spec_payload["start_at"] = start_at
                    if retry_interval_seconds is not None:
                        spec_payload["network_retry_seconds"] = retry_interval_seconds
                    if max_retries is not None:
                        spec_payload["network_max_retries"] = max_retries
                cmd = [
                    sys.executable,
                    "-m",
                    "tg_signer.combo_runner",
                    json.dumps(spec_payload, ensure_ascii=False),
                ]
            else:
                args = self._build_args(account, task_type, task_name)
                if not args:
                    self._notify(f"无法构建命令: {account}", "warning")
                    return None
                cmd = [sys.executable, "-m", "tg_signer.task_runner"] + args
            # 每账号进程独立统计聊天级进度：started=已开始的聊天数，failed=签到失败数
            # last_sign/next_run 从子进程日志解析，用于结果列展示上次/预计下次执行时间
            stats = {
                "started": 0,
                "failed": 0,
                "current_pos": None,
                "last_sign": None,
                "next_run": None,
                # 当前抽奖子任务里已成功的频道（用于失败结束时推算剩余频道）
                "chat_ok": [],
                # 紧邻 [频道失败] 标记之前的错误行，归到该频道上供进度页查看
                "chat_error": "",
            }
            try:
                # 该账号分配到错峰延迟时，通过独立 env 下发给子进程
                start_delay = stagger_delays.get(account, 0)
                proc_env = env
                if start_delay > 0:
                    proc_env = env.copy()
                    proc_env["TG_SIGNER_START_DELAY"] = str(start_delay)
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    env=proc_env,
                )
                _assign_to_job(proc)
            except Exception as exc:
                notify_error(exc)
                return None
            reader = threading.Thread(
                target=self._reader,
                args=(
                    proc,
                    task_name,
                    account,
                    run_queue,
                    stats,
                    chats_labels,
                    detail_rows,
                ),
                kwargs={
                    "combo": is_combo,
                    "sub_chat_totals": sub_chat_totals,
                    "sub_chats_by_label": sub_chats_by_label,
                },
                daemon=True,
            )
            reader.start()
            for events_path in combo_events:
                threading.Thread(
                    target=watch_combo_giveaway_events,
                    args=(
                        proc,
                        events_path,
                        self._poll_client,
                        combo_event_loop,
                        str(state.workdir),
                    ),
                    daemon=True,
                ).start()
            return {
                "proc": proc,
                "reader": reader,
                "account": account,
                "stats": stats,
                # 组合任务：该账号进程将执行的子任务标签（与明细行 chat 对应），
                # 用于判断每个子任务涉及几个账号，从而聚合出整体状态
                "sub_labels": (
                    [str(s.get("label") or "") for s in spec_subs] if is_combo else []
                ),
                # 抽奖子任务监控对象列表：进程异常结束时据此推算未扫描的频道
                "sub_chat_lists": sub_chats_by_label,
            }

        # 全局设置「同时扫描账号数」：单任务内同时运行的账号上限；
        # 组合任务启动页填了覆盖值时以覆盖值为准
        if max_accounts is not None:
            limit = max(0, int(max_accounts))
        else:
            limit = load_account_parallel_limit(state.workdir)
        lease = task_service.TaskService.session(
            record["id"], task_name, task_type, state.workdir
        )
        # 跨任务排队：同一账号被其它任务占用时登记等待条位（FIFO）
        probe_accounts = list(accounts[:limit]) if limit > 0 else list(accounts)
        ok, waiting, max_entries = lease.headroom(probe_accounts)
        if not ok:
            self._notify(
                f"排队任务已满（{waiting}/{max_entries}），请等待运行中的任务结束",
                "warning",
            )
            return False
        if is_combo:
            total_units = combo_total_units(combo_subs, sub_account_sets, accounts)
            labels = [f"{s.get('type')} · {s.get('task')}" for s in combo_subs]
            units_by_account = {
                account: len(
                    {
                        label
                        for label, sub_accs in zip(
                            labels, sub_account_sets, strict=True
                        )
                        if account in sub_accs
                    }
                )
                for account in accounts
            }
        else:
            total_units = len(chats_labels) * len(accounts)
            units_by_account = {account: len(chats_labels) for account in accounts}
        run = {
            "record": record,
            "procs": procs,
            "queue": run_queue,
            "start_ts": time.time(),
            "total_chats": total_units,
            # 每个账号占的步数：单独取消排队时按它扣减总步数，避免进度分母虚高
            "units_by_account": units_by_account,
            "details": detail_rows,
            # 组合任务：本次实际执行的子任务列表（已按勾选过滤），
            # 「组合任务」tab 据此渲染子任务进度卡片
            "combo_subs": [dict(s) for s in combo_subs] if is_combo else [],
            # 每个子任务的参与账号映射：排队中的账号也能显示在子任务卡片里
            "sub_account_sets": sub_account_maps,
            # 排队状态：pending=未开始申请租约，waiting=已在跨任务队列等待
            "pending": list(accounts),
            "waiting": [],
            "limit": limit,
            "launcher": start_account,
            "queue_cap": max_entries,
            "ui_status": "运行中",
        }
        self.runs[record["id"]] = run
        self._start_pending_accounts(run)
        if not procs and not run["pending"] and not run["waiting"]:
            self.runs.pop(record["id"], None)
            task_service.TaskService.release_all(record["id"])
            self._notify("未能启动任务", "negative")
            return False
        # 账号列展示本次任务的全部账号（含排队中的账号）
        record["accounts"] = ", ".join(accounts)
        append_task_history(record)
        self._poll_enabled = True
        # 定时调度等无界面实例只登记运行态，不触碰表格/状态控件
        if getattr(self, "_ui_alive", True):
            self._refresh_history_table()
            self._sync_queue_status(run)
            self._update_status()
        queued = len(run["pending"]) + len(run["waiting"])
        tip = "服务重启后已自动恢复" if auto else "已启动"
        tip_text = (
            f"{tip}（{len(accounts)} 个账号，排队 {queued} 个）"
            if queued
            else f"{tip}（{len(accounts)} 个账号）"
        )
        self._notify(f"{tip_text}: {task_name}")
        return True

    def _reader(
        self,
        proc: subprocess.Popen,
        task_name: str,
        account: str,
        q: "queue.Queue",
        stats: dict,
        chats_labels: list,
        detail_rows: list,
        combo: bool = False,
        sub_chat_totals: dict[str, int] | None = None,
        sub_chats_by_label: dict[str, list[str]] | None = None,
    ) -> None:
        prefix = f"[{task_name}:{account}] "
        sub_chat_totals = sub_chat_totals or {}
        sub_chats_by_label = sub_chats_by_label or {}

        def _set_note(text: str) -> None:
            """把当前子任务的进度备注写入对应明细行（进度页面展示）。"""
            pos = stats.get("current_pos")
            if pos is not None and 0 <= pos < len(detail_rows):
                detail_rows[pos]["note"] = text

        while True:
            line = proc.stdout.readline()
            if not line:
                break
            stripped = line.lstrip()
            # 组合任务：combo_runner 输出的「>>> 子任务开始/结束」标记行，
            # 每个子任务对应一条明细（开始=进行中，结束按退出码定成败）
            if combo and stripped.startswith(">>> 子任务开始"):
                pos = stats["current_pos"]
                if pos is not None and detail_rows[pos]["status"] == "进行中":
                    detail_rows[pos]["status"] = "成功"
                # 格式：>>> 子任务开始 [i/total]: 标签（兼容旧格式 开始: 标签）
                if "]:" in stripped:
                    label = stripped.split("]:", 1)[1].strip()
                else:
                    label = stripped.split(">>> 子任务开始:", 1)[1].strip()
                detail_rows.append(
                    {"account": account, "chat": label, "status": "进行中"}
                )
                stats["current_pos"] = len(detail_rows) - 1
                stats["started"] += 1
                # 新子任务开始：重置该子任务的计数器（退频道/抽奖进度解析用）
                stats["sub_left"] = 0
                stats["sub_joined"] = 0
                stats["sub_rounds"] = 0
                stats["chat_ok"] = []
                stats["chat_error"] = ""
                total_chats = sub_chat_totals.get(label)
                if total_chats:
                    row = detail_rows[-1]
                    row["chat_total"] = total_chats
                    row["chat_done"] = 0
                    row["failed_chats"] = []
                    row["unfinished_chats"] = []
                    row["note"] = giveaway_progress_text(row)
                q.put(prefix + line.rstrip("\r\n"))
                continue
            if combo and stripped.startswith(">>> 子任务结束"):
                tail = stripped.rsplit("退出码", 1)[-1].strip()
                rc = int(tail) if tail.isdigit() else -1
                rc_ok = rc == 0
                # 退出码 4＝网络中断没跑完：既不是成功也不是任务自身失败，
                # 展示为「未完成」，避免网络抖动把整批单元染成失败
                rc_unfinished = rc == NET_UNFINISHED_EXIT_CODE
                pos = stats["current_pos"]
                if (
                    pos is not None
                    and pos < len(detail_rows)
                    and detail_rows[pos]["status"] == "进行中"
                ):
                    row = detail_rows[pos]
                    if rc_ok:
                        row["status"] = "成功"
                    elif rc_unfinished:
                        row["status"] = "未完成"
                    else:
                        row["status"] = "失败"
                    if row.get("chat_total"):
                        # 成功时全部频道完成；失败时把没扫完的频道都写进失败清单，
                        # 失败重试按它收窄范围；网络中断/加入被限流没扫到的单独
                        # 记为未完成，不算失败也不影响成功计数
                        ok_chats = stats.get("chat_ok") or []
                        pending_unfinished = [
                            c
                            for c in (row.get("unfinished_chats") or [])
                            if c not in ok_chats
                        ]
                        if rc_ok and pending_unfinished:
                            # 子进程正常结束但有个别频道没扫到（如账号加入被限流、
                            # 数字 id 无法解析）：不能宣布全部完成，也不算失败
                            row["status"] = "未完成"
                            row["chat_done"] = len(ok_chats)
                            row["failed_chats"] = []
                            row["unfinished_chats"] = pending_unfinished
                            row["chat_errors"] = {}
                        elif rc_ok:
                            row["chat_done"] = int(row.get("chat_total") or 0)
                            row["failed_chats"] = []
                            row["unfinished_chats"] = []
                            row["chat_errors"] = {}
                        else:
                            all_chats = (
                                sub_chats_by_label.get(str(row.get("chat") or "")) or []
                            )
                            unfinished_set = set(pending_unfinished)
                            if all_chats:
                                row["failed_chats"] = [
                                    c
                                    for c in all_chats
                                    if c not in ok_chats and c not in unfinished_set
                                ]
                            if rc_unfinished and all_chats:
                                # 网络中断没跑到的频道全部按未完成展示
                                row["unfinished_chats"] = [
                                    c for c in all_chats if c not in ok_chats
                                ]
                            else:
                                row["unfinished_chats"] = pending_unfinished
                            row["chat_done"] = len(ok_chats)
                            # 只保留仍失败频道的错误原因（失败的频道已成功则丢弃）
                            failed_now = set(row.get("failed_chats") or [])
                            row["chat_errors"] = {
                                str(k): str(v)
                                for k, v in (row.get("chat_errors") or {}).items()
                                if k in failed_now and v
                            }
                        row["note"] = giveaway_progress_text(
                            row,
                            stats.get("sub_joined", 0),
                            stats.get("sub_rounds", 0),
                        )
                if not rc_ok and not rc_unfinished:
                    stats["failed"] += 1
                q.put(prefix + line.rstrip("\r\n"))
                continue
            # CLI 日志带格式前缀（[时间] [级别] [#任务 账号] ... 开始执行: ...），用子串匹配
            if not combo and "开始执行" in stripped:
                # 上一轮聊天结束，视为成功
                pos = stats["current_pos"]
                if pos is not None and detail_rows[pos]["status"] == "进行中":
                    detail_rows[pos]["status"] = "成功"
                # 按配置中的聊天顺序轮转取标签
                if chats_labels:
                    label = chats_labels[stats["started"] % len(chats_labels)]
                else:
                    label = f"第{stats['started'] + 1}个聊天"
                detail_rows.append(
                    {"account": account, "chat": label, "status": "进行中"}
                )
                stats["current_pos"] = len(detail_rows) - 1
                stats["started"] += 1
            elif not combo and "签到失败" in stripped:
                stats["failed"] += 1
                pos = stats["current_pos"]
                if pos is not None and detail_rows[pos]["status"] == "进行中":
                    detail_rows[pos]["status"] = "失败"
            elif (
                not combo
                and "║" in stripped
                and (
                    "Chat ID:" in stripped
                    or "Name:" in stripped
                    or "Message Thread ID:" in stripped
                )
            ):
                # 「开始执行」/「签到失败」日志随后会打印频道信息框，据此把明细
                # 行补成真实的 Chat ID/名称，重跑失败频道时才能准确定位
                pos = stats.get("current_pos")
                if pos is not None and 0 <= pos < len(detail_rows):
                    row = detail_rows[pos]
                    if "Chat ID:" in stripped:
                        row["chat_id"] = (
                            stripped.split("Chat ID:", 1)[1].strip().rstrip("║").strip()
                        )
                    elif "Message Thread ID:" in stripped:
                        thread = (
                            stripped.split("Message Thread ID:", 1)[1]
                            .strip()
                            .rstrip("║")
                            .strip()
                        )
                        row["message_thread_id"] = (
                            None if thread in ("", "-") else thread
                        )
                    elif "Name:" in stripped:
                        row["chat_name"] = (
                            stripped.split("Name:", 1)[1].strip().rstrip("║").strip()
                        )
                    chat_id_text = str(row.get("chat_id") or "").strip()
                    if chat_id_text:
                        name_text = str(row.get("chat_name") or "").strip()
                        row["chat"] = (
                            f"{name_text}({chat_id_text})"
                            if name_text and name_text != "-"
                            else chat_id_text
                        )
            elif "上次执行时间:" in stripped:
                # 形如：上次执行时间: 2026-10-14 00:44:22.965904+08:00
                stats["last_sign"] = stripped.split("上次执行时间:", 1)[1].strip()
            elif "下次运行时间:" in stripped:
                # 形如：下次运行时间: 2026-10-15 00:43:08+08:00
                stats["next_run"] = stripped.split("下次运行时间:", 1)[1].strip()
            elif "计划时刻" in stripped:
                # 当天签到时刻未到时：等待定时执行（计划时刻 2026-10-15 00:43:00）
                seg = stripped.split("计划时刻", 1)[1]
                stats["next_run"] = seg.split("）", 1)[0].strip()
            # 组合任务：按当前子任务类型解析退频道/抽奖的进度计数，写入明细行备注
            if combo:
                pos = stats.get("current_pos")
                label_now = (
                    detail_rows[pos].get("chat") or ""
                    if pos is not None and 0 <= pos < len(detail_rows)
                    else ""
                )
                if "退频道" in label_now:
                    if "[已退出]" in stripped:
                        stats["sub_left"] = stats.get("sub_left", 0) + 1
                        stats["left_total"] = stats.get("left_total", 0) + 1
                        _set_note(f"已退 {stats['sub_left']} 个")
                    elif "批量退出完成：成功" in stripped:
                        tail = stripped.split("成功", 1)[1].strip()
                        _set_note(f"已退 {tail.split()[0]} 个" if tail else "退出完成")
                    elif "开始批量退出" in stripped:
                        head = stripped.split("开始批量退出", 1)[1].split("个", 1)[0]
                        _set_note(f"待退 {head.strip()} 个")
                    elif "没有需要退出的对话" in stripped:
                        _set_note("没有需要退出的对话")
                    elif "任务未开启自动退出，仅扫描：共" in stripped:
                        head = stripped.split("仅扫描：共", 1)[1].split("个", 1)[0]
                        _set_note(f"仅扫描，超期对话 {head.strip()} 个")
                elif "抽奖" in label_now:
                    row = (
                        detail_rows[pos]
                        if pos is not None and 0 <= pos < len(detail_rows)
                        else None
                    )
                    marker = parse_giveaway_chat_marker(stripped)
                    if marker and row is not None:
                        chat_status, idx, total, chat_label = marker
                        row["chat_total"] = total
                        failed = row.setdefault("failed_chats", [])
                        unfinished = row.setdefault("unfinished_chats", [])
                        chat_errors = row.setdefault("chat_errors", {})
                        if chat_status == "完成":
                            ok_list = stats.setdefault("chat_ok", [])
                            if chat_label not in ok_list:
                                ok_list.append(chat_label)
                            if chat_label in failed:
                                failed.remove(chat_label)
                            if chat_label in unfinished:
                                unfinished.remove(chat_label)
                            chat_errors.pop(chat_label, None)
                            row["chat_done"] = len(ok_list)
                        elif chat_status == "未完成":
                            # 网络中断没扫到：单独记录，不算失败（失败列表只
                            # 保留真正扫描失败的频道，失败计数不被网络抖动灌水）
                            if chat_label not in unfinished:
                                unfinished.append(chat_label)
                            if chat_label in failed:
                                failed.remove(chat_label)
                            chat_errors.pop(chat_label, None)
                        else:
                            if chat_label not in failed:
                                failed.append(chat_label)
                            # 失败原因来自紧邻标记之前的「扫描 X 失败: ...」行
                            reason = str(stats.get("chat_error") or "").strip()
                            if reason:
                                chat_errors[chat_label] = reason
                        stats["chat_error"] = ""
                        _set_note(
                            giveaway_progress_text(
                                row,
                                stats.get("sub_joined", 0),
                                stats.get("sub_rounds", 0),
                            )
                        )
                    elif "[已参与]" in stripped:
                        stats["sub_joined"] = stats.get("sub_joined", 0) + 1
                        stats["joined_total"] = stats.get("joined_total", 0) + 1
                        _set_note(
                            giveaway_progress_text(
                                row or {},
                                stats["sub_joined"],
                                stats.get("sub_rounds", 0),
                            )
                        )
                    elif "扫描完成：本次参与" in stripped:
                        stats["sub_rounds"] = stats.get("sub_rounds", 0) + 1
                        _set_note(
                            giveaway_progress_text(
                                row or {},
                                stats.get("sub_joined", 0),
                                stats["sub_rounds"],
                            )
                        )
                    else:
                        reason = parse_chat_error_reason(stripped)
                        if reason:
                            stats["chat_error"] = reason
            q.put(prefix + line.rstrip("\r\n"))

    def _launch_join(
        self,
        task_name: str,
        account_chats: dict[str, list[dict]],
    ) -> bool:
        """把勾选的失败频道重新加入：每账号一个 join_runner 子进程。

        ``account_chats`` 为 {账号: [{"token": "chat_id#thread", "label": "名称(id)"}]}。
        """
        accounts = [a for a in account_chats if account_chats[a]]
        if not accounts:
            ui.notify("没有可重新加入的频道", type="warning")
            return False
        run_id = f"{time.time_ns()}"
        lease = task_service.TaskService.session(
            run_id, task_name, "加群 (重新加入)", state.workdir
        )
        try:
            _granted, busy = lease.request(accounts)
        except task_service.QueueLimitError:
            ui.notify("排队任务已满，请等待运行中的任务结束", type="warning")
            return False
        if busy:
            lease.release_all()
            holder = lease.blocked_by(busy[0]) or "其它任务"
            ui.notify(
                f"账号 {busy[0]} 正被 {holder} 占用，请稍后重试",
                type="warning",
            )
            return False
        random.shuffle(accounts)
        env = os.environ.copy()
        env["PYTHONPATH"] = str(SOURCE_ROOT)
        stagger_delays: Dict[str, int] = {}
        if len(accounts) > 1:
            gap = ACCOUNT_STAGGER_SPREAD / len(accounts)
            for i, account in enumerate(accounts):
                stagger_delays[account] = int(i * gap + random.uniform(0, gap * 0.5))
        record = {
            "id": run_id,
            "start_time": f"{datetime.now():%Y-%m-%d %H:%M:%S}",
            "task_type": "加群 (重新加入)",
            "task_name": task_name,
            "accounts": ", ".join(accounts),
            "status": "运行中",
            "duration": "",
            "result": "重新加入勾选的失败频道中…",
        }
        procs: list[dict] = []
        run_queue: queue.Queue = queue.Queue()
        detail_rows: list[dict] = []
        for account in accounts:
            chats = list(account_chats[account])
            # 明细行先按勾选结果建好，子进程连不上时也能看到每一项的失败原因
            rows = [
                {
                    "account": account,
                    "chat": str(c.get("label") or c.get("token") or ""),
                    "status": "进行中",
                }
                for c in chats
            ]
            detail_rows.extend(rows)
            spec = {
                "account": account,
                # 会话文件在 WebUI 进程的 CWD，配置在 state.workdir/signs 下
                "session_dir": ".",
                "workdir": str(state.workdir),
                "task": task_name,
                "chats": chats,
            }
            cmd = [
                sys.executable,
                "-m",
                "tg_signer.join_runner",
                json.dumps(spec, ensure_ascii=False),
            ]
            stats = {"started": 0, "failed": 0, "current_pos": None, "join_index": 0}
            proc_env = env
            start_delay = stagger_delays.get(account, 0)
            if start_delay > 0:
                proc_env = env.copy()
                proc_env["TG_SIGNER_START_DELAY"] = str(start_delay)
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    env=proc_env,
                )
                _assign_to_job(proc)
            except Exception as exc:
                notify_error(exc)
                for row in rows:
                    row["status"] = "失败"
                    row["note"] = "子进程启动失败"
                lease.release([account])
                continue
            reader = threading.Thread(
                target=self._join_reader,
                args=(proc, task_name, account, run_queue, stats, rows),
                daemon=True,
            )
            reader.start()
            procs.append(
                {
                    "proc": proc,
                    "reader": reader,
                    "account": account,
                    "stats": stats,
                    "sub_labels": [],
                }
            )
        if not procs:
            lease.release_all()
            ui.notify("未能启动加群任务", type="negative")
            return False
        record["accounts"] = ", ".join(i["account"] for i in procs)
        self.runs[record["id"]] = {
            "record": record,
            "procs": procs,
            "queue": run_queue,
            "start_ts": time.time(),
            "total_chats": len(detail_rows),
            "details": detail_rows,
            "combo_subs": [],
        }
        append_task_history(record)
        self._refresh_history_table()
        self._poll_enabled = True
        self._update_status()
        ui.notify(
            f"已开始重新加入: {task_name}（{len(procs)} 个账号）", type="positive"
        )
        return True

    def _launch_sign_retry(
        self,
        task_name: str,
        account_chats: dict[str, list[dict]],
    ) -> bool:
        """只对勾选的失败频道重新执行签到：每账号一个 run-once 子进程。

        ``account_chats`` 为 {账号: [{"token": "chat_id#thread", ...}]}；只有能在
        签到配置里定位到的频道才会重试。与「重新加入」不同，这里只重发签到动作，
        不改动群成员关系。
        """
        cfg_labels = self._config_chat_tokens(task_name)
        if not cfg_labels:
            ui.notify("读取签到配置失败，无法重试签到", type="negative")
            return False
        matched: dict[str, list[str]] = {}
        skipped = 0
        for account, items in account_chats.items():
            wanted = {str(it.get("token") or "") for it in items if it.get("token")}
            tokens = [t for t in cfg_labels if t in wanted]
            skipped += len([t for t in wanted if t not in cfg_labels])
            if tokens:
                matched[account] = tokens
        accounts = list(matched)
        if not accounts:
            ui.notify(
                "失败项都无法在签到配置中定位（请等新的任务执行后再试）",
                type="negative",
            )
            return False
        run_id = f"{time.time_ns()}"
        lease = task_service.TaskService.session(
            run_id, task_name, "签到 (失败重试)", state.workdir
        )
        try:
            _granted, busy = lease.request(accounts)
        except task_service.QueueLimitError:
            ui.notify("排队任务已满，请等待运行中的任务结束", type="warning")
            return False
        if busy:
            lease.release_all()
            holder = lease.blocked_by(busy[0]) or "其它任务"
            ui.notify(
                f"账号 {busy[0]} 正被 {holder} 占用，请稍后重试",
                type="warning",
            )
            return False
        random.shuffle(accounts)
        env = os.environ.copy()
        env["PYTHONPATH"] = str(SOURCE_ROOT)
        stagger_delays: Dict[str, int] = {}
        if len(accounts) > 1:
            gap = ACCOUNT_STAGGER_SPREAD / len(accounts)
            for i, account in enumerate(accounts):
                stagger_delays[account] = int(i * gap + random.uniform(0, gap * 0.5))
        total = sum(len(v) for v in matched.values())
        record = {
            "id": run_id,
            "start_time": f"{datetime.now():%Y-%m-%d %H:%M:%S}",
            "task_type": "签到 (失败重试)",
            "task_name": task_name,
            "accounts": ", ".join(accounts),
            "status": "运行中",
            "duration": "",
            "result": "重试勾选的失败频道中…",
        }
        procs: list[dict] = []
        run_queue: queue.Queue = queue.Queue()
        detail_rows: list[dict] = []
        for account in accounts:
            tokens = matched[account]
            # 按配置顺序传入标签，日志轮转取标签时才与子进程实际顺序一致
            chats_labels = [cfg_labels[t] for t in tokens]
            args = ["-w", str(state.workdir), "-a", account, "run-once", task_name]
            cmd = [sys.executable, "-m", "tg_signer.task_runner"] + args
            stats = {
                "started": 0,
                "failed": 0,
                "current_pos": None,
                "last_sign": None,
                "next_run": None,
            }
            proc_env = env.copy()
            # 只重跑这些频道；不设 TG_SIGNER_SHUFFLE_CHATS，保证与 chats_labels 对得上
            proc_env["TG_SIGNER_ONLY_CHATS"] = json.dumps(tokens, ensure_ascii=False)
            start_delay = stagger_delays.get(account, 0)
            if start_delay > 0:
                proc_env["TG_SIGNER_START_DELAY"] = str(start_delay)
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    env=proc_env,
                )
                _assign_to_job(proc)
            except Exception as exc:
                notify_error(exc)
                for label in chats_labels:
                    detail_rows.append(
                        {
                            "account": account,
                            "chat": label,
                            "status": "失败",
                            "note": "子进程启动失败",
                        }
                    )
                lease.release([account])
                continue
            reader = threading.Thread(
                target=self._reader,
                args=(
                    proc,
                    task_name,
                    account,
                    run_queue,
                    stats,
                    chats_labels,
                    detail_rows,
                ),
                daemon=True,
            )
            reader.start()
            procs.append(
                {
                    "proc": proc,
                    "reader": reader,
                    "account": account,
                    "stats": stats,
                    "sub_labels": [],
                }
            )
        if not procs:
            lease.release_all()
            ui.notify("未能启动重试签到任务", type="negative")
            return False
        record["accounts"] = ", ".join(i["account"] for i in procs)
        self.runs[record["id"]] = {
            "record": record,
            "procs": procs,
            "queue": run_queue,
            "start_ts": time.time(),
            "total_chats": total,
            "details": detail_rows,
            "combo_subs": [],
        }
        append_task_history(record)
        self._poll_enabled = True
        self._update_status()
        msg = f"已开始重试签到: {task_name}（{len(procs)} 个账号，{total} 个频道）"
        if skipped:
            msg += f"，另有 {skipped} 条无法定位未重试"
        # 先通知再刷新列表：卡片按钮触发的重试会在刷新时删掉当前卡片
        # （含按钮自身），之后再 notify 会因按钮 slot 已销毁而抛 RuntimeError
        ui.notify(msg, type="positive" if not skipped else "warning")
        self._refresh_history_table()
        return True

    def _join_reader(
        self,
        proc: subprocess.Popen,
        task_name: str,
        account: str,
        q: "queue.Queue",
        stats: dict,
        rows: list[dict],
    ) -> None:
        """读取 join_runner 的标记行，更新该账号的明细行状态。"""
        prefix = f"[{task_name}:{account}] "
        while True:
            line = proc.stdout.readline()
            if not line:
                break
            stripped = line.lstrip()
            if ">>> 加群开始:" in stripped:
                pos = stats["join_index"]
                if pos < len(rows):
                    rows[pos]["status"] = "进行中"
                    stats["current_pos"] = pos
                    stats["join_index"] = pos + 1
                    stats["started"] += 1
            elif ">>> 加群成功:" in stripped:
                pos = stats.get("current_pos")
                if pos is not None and pos < len(rows):
                    rows[pos]["status"] = "成功"
                    if "审批" in stripped:
                        rows[pos]["note"] = "已发送加入申请，等待审批"
            elif ">>> 加群失败:" in stripped:
                pos = stats.get("current_pos")
                if pos is not None and pos < len(rows):
                    rows[pos]["status"] = "失败"
                    reason = stripped.split(">>> 加群失败:", 1)[1]
                    if ":" in reason:
                        reason = reason.split(":", 1)[1]
                    rows[pos]["note"] = reason.strip()
                stats["failed"] += 1
            q.put(prefix + line.rstrip("\r\n"))
        # 进程提前退出（如账号未授权）：没走到的频道统一标记失败
        for row in rows:
            if row["status"] == "进行中":
                row["status"] = "失败"
                row.setdefault("note", "未执行（账号连接失败或进程退出）")
                stats["failed"] += 1

    def _chat_labels(self, task_name: str) -> list[str]:
        """读取签到配置的聊天标签（名称+chat_id），读取失败返回空列表。"""
        try:
            entry = load_config("signer", task_name, workdir=state.workdir)
            labels = []
            for c in entry.payload.get("chats") or []:
                name = str(c.get("name") or "").strip()
                labels.append(
                    f"{name}({c.get('chat_id')})" if name else str(c.get("chat_id"))
                )
            return labels
        except Exception:
            return []

    def _config_chat_tokens(self, task_name: str) -> dict[str, str]:
        """签到配置里「频道定位串 -> 展示标签」的映射（保持配置顺序）。

        定位串与明细行的 ``_detail_chat_token`` 一致（chat_id 或 chat_id#thread）。
        """
        try:
            entry = load_config("signer", task_name, workdir=state.workdir)
        except Exception:
            logger.debug("读取签到配置失败：%s", task_name, exc_info=True)
            return {}
        labels: dict[str, str] = {}
        for chat in getattr(entry.cfg, "chats", []) or []:
            chat_id = str(chat.chat_id)
            thread = getattr(chat, "message_thread_id", None)
            token = f"{chat_id}#{thread}" if thread is not None else chat_id
            name = str(getattr(chat, "name", "") or "").strip()
            labels[token] = f"{name}({chat_id})" if name else chat_id
        return labels

    @staticmethod
    def _format_progress(run: dict) -> str:
        """根据各账号进程的日志统计生成进度文本。"""
        total = run.get("total_chats") or 0
        started = failed = completed = 0
        for item in run["procs"]:
            s = item["stats"]
            started += s["started"]
            failed += s["failed"]
            # 存活进程当前必有 1 个聊天进行中，不计入已完成
            alive = item["proc"].poll() is None
            completed += max(0, s["started"] - (1 if alive else 0))
        ok = max(0, completed - failed)
        task_type = run["record"].get("task_type", "")
        if total > 0 and (
            "run-once" in task_type
            or "组合" in task_type
            or "加群" in task_type
            or "重试" in task_type
        ):
            return f"进度 {ok}/{total} · 失败 {failed}"
        if started > 0:
            return f"已完成 {ok} 个聊天 · 失败 {failed}"
        return ""

    @staticmethod
    def _short_dt(raw: str) -> str:
        """把日志时间串精简为 MM-DD HH:MM:SS；解析失败时原样返回。"""
        try:
            return raw.strip()[:19][5:]
        except Exception:
            return raw

    def _format_schedule(self, run: dict) -> str:
        """聚合各账号子进程日志解析出的上次/预计下次执行时间（多账号去重）。"""
        lasts: list[str] = []
        nexts: list[str] = []
        for item in run["procs"]:
            s = item["stats"]
            last = (s.get("last_sign") or "").strip()
            nxt = (s.get("next_run") or "").strip()
            if last and last not in lasts:
                lasts.append(last)
            if nxt and nxt not in nexts:
                nexts.append(nxt)
        parts = []
        if lasts:
            parts.append("上次 " + " / ".join(self._short_dt(x) for x in lasts))
        if nexts:
            parts.append("预计下次 " + " / ".join(self._short_dt(x) for x in nexts))
        return " · ".join(parts)

    @staticmethod
    def _event_row(e) -> dict | None:
        """从 Quasar 表格事件对象中取出行 dict（事件参数可能被包成 list）。"""
        row = getattr(e, "args", None)
        if isinstance(row, list) and row and isinstance(row[0], dict):
            row = row[0]
        return row if isinstance(row, dict) else None

    async def _on_stop_event(self, e) -> None:
        row = self._event_row(e)
        if row and row.get("id"):
            await self._stop_with_feedback(str(row["id"]))

    def _set_row_status(self, record_id: str, status: str) -> None:
        """就地更新某条记录的状态文本（内存行 + 桌面表格/移动端卡片徽章）。"""
        for row in self.history_table.rows:
            if row.get("id") == record_id:
                row["status"] = status
                break
        safe_id = str(record_id).replace("\\", "\\\\").replace('"', '\\"')
        safe_status = status.replace("\\", "\\\\").replace("'", "\\'")
        ui.run_javascript(
            f"document.querySelectorAll('[data-runstatus=\"{safe_id}\"]').forEach("
            f"el => {{ el.textContent = '{safe_status}'; }});"
        )

    async def _stop_with_feedback(self, record_id: str) -> None:
        """统一的停止交互：先把状态改为「停止中」，再在线程里执行阻塞的停止。"""
        self._set_row_status(record_id, STOPPING_STATUS)
        result = await stop_with_feedback(lambda: stop_run_core(record_id))
        self._apply_stop_result(record_id, *result)

    def _record_details(self, rid: str) -> list[dict]:
        """取一条运行记录的明细：运行中优先内存（最新），否则读历史记录。"""
        run = self.runs.get(rid)
        if run is not None:
            return list(run.get("details") or [])
        for r in load_task_history():
            if str(r.get("id") or "") == rid:
                return list(r.get("details") or [])
        return []

    def _retry_failed_row(
        self, row: dict
    ) -> None:  # tgs-io-allow: 用户点击「重试失败」时一次性读取历史明细
        """卡片「重试失败」：直接重跑该次记录里所有失败的「账号 × 频道」。

        等价于打开明细、全选失败后点「重试签到」，省去两步操作。
        """
        rid = str(row.get("id") or "")
        task_type = str(row.get("type") or "")
        task_name = str(row.get("task") or "")
        if "签到" not in task_type or "组合" in task_type or not task_name:
            ui.notify("该任务类型不支持重试失败频道", type="warning")
            return
        details = self._record_details(rid)
        by_account: dict[str, list[dict]] = {}
        missing = 0
        for d in details:
            if d.get("status") not in ("失败", "未完成"):
                continue
            account = str(d.get("account") or "")
            token = self._detail_chat_token(d)
            if not account or not token:
                missing += 1
                continue
            bucket = by_account.setdefault(account, [])
            if all(x["token"] != token for x in bucket):
                bucket.append({"token": token})
        if not by_account:
            ui.notify(
                "失败项缺少 Chat ID，无法定位频道（请等新的任务执行后再试）",
                type="negative",
            )
            return
        if missing:
            ui.notify(
                f"另有 {missing} 条缺少 Chat ID，未包含在本次重试",
                type="warning",
            )
        self._launch_sign_retry(task_name, by_account)

    def _on_detail_event(self, e) -> None:
        """桌面表格「明细」按钮事件入口。"""
        row = self._event_row(e)
        if row is not None:
            self._detail_row(row)

    def _detail_row(
        self, row: dict
    ) -> None:  # tgs-io-allow: 用户打开详情/复制任务时一次性读取
        """查看某条任务记录的子任务（账号 × 聊天）成功/失败明细。

        签到类任务的明细是「账号 × 频道」，失败项可勾选后立即重跑。
        """
        rid = str(row.get("id") or "")
        record: dict | None = None
        details: list[dict] = []
        if rid in self.runs:
            record = self.runs[rid]["record"]
            details = list(self.runs[rid]["details"])
        else:
            for r in load_task_history():
                if str(r.get("id")) == rid:
                    record = r
                    details = list(r.get("details") or [])
                    break
        task_type = str((record or {}).get("task_type") or "")
        task_name = str((record or {}).get("task_name") or row.get("task") or "")
        # 只有签到类（非组合）明细是「账号 × 频道」，支持勾选失败频道重跑
        can_rerun = "签到" in task_type and "组合" not in task_type and bool(task_name)
        counts = {"成功": 0, "失败": 0, "未完成": 0, "进行中": 0, "中断": 0}
        for d in details:
            counts[d.get("status", "中断")] = counts.get(d.get("status", "中断"), 0) + 1
        accounts = sorted({d.get("account", "") for d in details if d.get("account")})
        acc_stats = {
            acc: {
                "total": len([d for d in details if d.get("account", "") == acc]),
                "failed": len(
                    [
                        d
                        for d in details
                        if d.get("account", "") == acc and d.get("status") == "失败"
                    ]
                ),
            }
            for acc in accounts
        }
        # 勾选状态按明细行下标保存，切换筛选/重新渲染后仍保留
        selected: set[int] = set()
        with (
            ui.dialog().props("transition-show=fade transition-hide=fade") as dlg,
            ui.card().classes("w-full max-w-xl"),
        ):
            add_dialog_close_button(dlg)
            ui.label(f"子任务明细 — {row.get('task', '')}").classes(
                "text-lg font-semibold"
            )
            ui.label(
                f"共 {len(details)} 个子任务 | 成功 {counts['成功']} · 失败 {counts['失败']}"
                f" · 未完成 {counts['未完成']} · 进行中 {counts['进行中']}"
                f" · 中断 {counts['中断']}"
            ).classes("text-sm text-gray-600")
            if can_rerun:
                ui.label("仅重试失败频道；不在群可先重新加入。").classes(
                    "text-xs text-gray-500"
                )
            # 分账号失败统计：点击可直接筛选该账号
            if acc_stats:
                with ui.row().classes("w-full gap-1 flex-wrap items-center"):
                    ui.label("分账号：").classes("text-xs text-gray-500")

                    def set_acc(acc: str) -> None:
                        account_sel.value = acc
                        account_sel.update()

                    for acc in accounts:
                        st = acc_stats[acc]
                        ui.button(
                            f"{acc}（失败 {st['failed']}/{st['total']}）",
                            on_click=lambda a=acc: set_acc(a),
                        ).props("flat dense size=sm color=grey-8")
            with ui.row().classes("w-full gap-2 items-center"):
                status_sel = ui.select(
                    ["失败", "未完成", "成功", "进行中", "中断", "全部"],
                    value="失败",
                    label="状态筛选",
                    on_change=lambda: render(),
                ).classes("min-w-[130px]")
            # 账号筛选用 radio button（横向排列），点选即切换
            account_sel = (
                ui.radio(
                    ["全部账号"] + accounts,
                    value="全部账号",
                    on_change=lambda: render(),
                )
                .props("inline dense")
                .classes("w-full flex-wrap gap-x-4 gap-y-1 text-sm")
            )
            # 全选/清空放在列表上方，底部只保留执行类按钮，移动端不拥挤
            with ui.row().classes("w-full items-center gap-1"):
                count_label = ui.label("").classes("text-sm text-gray-500")
                ui.button(
                    "全选失败",
                    on_click=lambda: select_all_failed(),
                ).props("flat dense size=sm")
                ui.button(
                    "清空选择",
                    on_click=lambda: clear_selection(),
                ).props("flat dense size=sm")
            with ui.scroll_area().classes("w-full max-h-96 border rounded-lg"):
                list_container = ui.column().classes("w-full gap-0 p-1")
            # 底部：勾选统计 + 重试签到 / 重新加入 / 关闭
            with ui.row().classes("w-full items-center gap-2 flex-wrap"):
                sel_label = ui.label("已选 0").classes("text-xs text-gray-600")
                with ui.row().classes("ml-auto gap-2 items-center"):
                    retry_btn = ui.button(
                        "重试签到", color="primary", on_click=lambda: retry_sign()
                    ).tooltip("只对勾选的失败频道重新执行签到，不会重新加入群组")
                    retry_btn.set_enabled(False)
                    join_btn = (
                        ui.button("重新加入", on_click=lambda: rerun_failed())
                        .props("outline")
                        .tooltip(
                            "先让对应账号重新加入勾选的群组/频道，再点「重试签到」"
                        )
                    )
                    join_btn.set_enabled(False)
                    ui.button("关闭", on_click=dlg.close).props("flat")

            def refresh_selection() -> None:
                n = len([i for i in selected if details[i].get("status") == "失败"])
                sel_label.text = f"已选 {n}"
                sel_label.update()
                retry_btn.set_enabled(n > 0)
                join_btn.set_enabled(n > 0)

            def toggle(index: int, checked: bool) -> None:
                if checked:
                    selected.add(index)
                else:
                    selected.discard(index)
                refresh_selection()

            def select_all_failed() -> None:
                for i, d in enumerate(details):
                    if d.get("status") == "失败":
                        selected.add(i)
                render()

            def clear_selection() -> None:
                selected.clear()
                render()

            def retry_sign() -> None:
                picked = [
                    (i, details[i])
                    for i in sorted(selected)
                    if details[i].get("status") == "失败"
                ]
                if not picked:
                    ui.notify("请先勾选要重试签到的失败频道", type="warning")
                    return
                by_account: dict[str, list[dict]] = {}
                missing = 0
                for _, d in picked:
                    account = str(d.get("account") or "")
                    token = self._detail_chat_token(d)
                    if not account or not token:
                        missing += 1
                        continue
                    bucket = by_account.setdefault(account, [])
                    if all(x["token"] != token for x in bucket):
                        bucket.append({"token": token})
                if not by_account:
                    ui.notify(
                        "失败项缺少 Chat ID，无法定位频道（请等新的任务执行后再试）",
                        type="negative",
                    )
                    return
                if missing:
                    ui.notify(
                        f"另有 {missing} 条缺少 Chat ID，未包含在本次重试",
                        type="warning",
                    )
                if self._launch_sign_retry(task_name, by_account):
                    dlg.close()

            def rerun_failed() -> None:
                picked = [
                    (i, details[i])
                    for i in sorted(selected)
                    if details[i].get("status") == "失败"
                ]
                if not picked:
                    ui.notify("请先勾选要重新加入的失败频道", type="warning")
                    return
                by_account: dict[str, list[dict]] = {}
                skipped = 0
                for _, d in picked:
                    account = str(d.get("account") or "")
                    item = self._detail_join_item(d)
                    if not account or item is None:
                        skipped += 1
                        continue
                    bucket = by_account.setdefault(account, [])
                    if all(x["token"] != item["token"] for x in bucket):
                        bucket.append(item)
                if not by_account:
                    ui.notify(
                        "失败项缺少 Chat ID，无法定位频道（请等新的任务执行后再试）",
                        type="negative",
                    )
                    return
                total = sum(len(v) for v in by_account.values())
                if self._launch_join(task_name, by_account):
                    dlg.close()
                    msg = f"已重新加入 {total} 个失败频道"
                    if skipped:
                        msg += f"，另有 {skipped} 条缺少 Chat ID 未加入"
                    ui.notify(msg, type="positive" if not skipped else "warning")

            def render() -> None:
                st = status_sel.value
                acc = account_sel.value
                filtered = [
                    (i, d)
                    for i, d in enumerate(details)
                    if (st == "全部" or d.get("status", "") == st)
                    and (acc == "全部账号" or d.get("account", "") == acc)
                ]
                count_label.text = f"筛选后 {len(filtered)} 条"
                count_label.update()
                list_container.clear()
                with list_container:
                    if not filtered:
                        ui.label("无匹配的子任务").classes("tgs-empty w-full")
                    for i, d in filtered:
                        status = d.get("status", "")
                        color = {
                            "成功": "positive",
                            "失败": "negative",
                            "未完成": "warning",
                            "进行中": "info",
                            "中断": "grey-6",
                        }.get(status, "grey-6")
                        note = str(d.get("note") or "").strip()
                        with ui.row().classes(
                            "w-full items-start gap-2 no-wrap tgs-detail-row"
                        ):
                            if can_rerun and status in ("失败", "未完成"):
                                ui.checkbox(
                                    value=i in selected,
                                    on_change=lambda e, idx=i: toggle(
                                        idx, bool(e.value)
                                    ),
                                ).props("dense size=sm").classes(
                                    "shrink-0 tgs-detail-check"
                                )
                            else:
                                ui.element("div").style("width: 44px; min-width: 44px;")
                            with ui.column().classes("flex-1 min-w-0 gap-0"):
                                with ui.row().classes(
                                    "w-full items-start gap-2 no-wrap"
                                ):
                                    # 账号与频道名保持正常文字色，状态用胶囊标色，
                                    # 避免整行红字导致长列表无法扫读
                                    chat_label = ui.label(
                                        f"{d.get('account', '')} · {d.get('chat', '')}"
                                    ).classes("text-sm tgs-detail-main min-w-0")
                                    if d.get("chat"):
                                        chat_label.tooltip(str(d["chat"]))
                                    ui.badge(status).props(f"color={color}").classes(
                                        "shrink-0"
                                    )
                                if note and status != "进行中":
                                    ui.label(note).classes(
                                        "text-xs text-gray-500 tgs-detail-note"
                                    )
                list_container.update()
                # 重绘后同步底部勾选计数与按钮可用状态（全选/清空/筛选都会走到这里）
                refresh_selection()

            render()
            refresh_selection()
        dlg.open()

    @staticmethod
    def _detail_chat_token(detail: dict) -> str:
        """把明细行转成加群用的频道定位串（chat_id 或 chat_id#thread_id）。"""
        chat_id = str(detail.get("chat_id") or "").strip()
        if not chat_id:
            # 兼容旧记录：标签形如「名称(chat_id)」或纯 chat_id
            label = str(detail.get("chat") or "").strip()
            if label.endswith(")") and "(" in label:
                chat_id = label.rsplit("(", 1)[1][:-1].strip()
            elif label and not label.startswith("第"):
                chat_id = label
        if not chat_id:
            return ""
        thread = str(detail.get("message_thread_id") or "").strip()
        if thread and thread != "-":
            return f"{chat_id}#{thread}"
        return chat_id

    def _detail_join_item(self, detail: dict) -> Optional[dict]:
        """把明细行转成 join_runner 的频道条目（token + 标签）。

        token 用于匹配签到配置里的 chat_id，label 用于旧记录或配置里是
        @username/邀请链接时兜底匹配；两者都定位不到时返回 None。
        """
        label = str(detail.get("chat") or "").strip()
        if label.startswith("第"):
            label = ""
        token = self._detail_chat_token(detail)
        if not token and not label:
            return None
        return {"token": token or label, "label": label or token}

    def _on_duplicate_event(self, e) -> None:
        """桌面表格「复制」按钮事件入口。"""
        row = self._event_row(e)
        if row is not None:
            self._duplicate_row(row)

    def _duplicate_row(
        self, row: dict
    ) -> None:  # tgs-io-allow: 用户打开详情/复制任务时一次性读取
        """用历史行的参数打开「新增任务」弹窗（卡片与表格共用）。"""
        if row.get("type") in self.TASK_TYPES:
            self.type_select.value = row["type"]
            self.type_select.update()
        self._on_type_change()
        task = row.get("task") or ""
        if task:
            if task not in self.task_select.options:
                self.task_select.options = list(self.task_select.options) + [task]
            self.task_select.value = task
            self.task_select.update()
        accounts = [
            a.strip() for a in (row.get("accounts") or "").split(",") if a.strip()
        ]
        if accounts:
            self._refresh_accounts()
            valid = [a for a in accounts if a in (self.account_select.options or [])]
            self.account_select.value = valid or accounts
            self.account_select.update()
        self.dialog.open()
        # 参数已回填到弹窗，弹窗本身就是"复制成功"的反馈，不再额外弹提示

    def _stop_run(self, record_id: str) -> tuple[str, Optional[dict]]:
        """同步停止（组合任务等既有调用方使用），阻塞当前线程直至进程退出。

        本方法通常经 ``asyncio.to_thread`` 在后台线程执行，只做停止与落盘，
        不触碰界面：后台线程没有 NiceGUI 的 slot 上下文，调用 ``ui.notify``
        会抛 RuntimeError 并吞掉停止结果。界面刷新与提示由调用方在事件循环
        中通过 ``_apply_stop_result`` 完成。
        """
        return stop_run_core(record_id)

    def _apply_stop_result(self, record_id: str, outcome: str, record) -> tuple:
        """停止结果落地：刷新表格/状态并提示（须在事件循环线程调用）。"""
        if outcome == "orphan":
            self._refresh_history_table()
            self._update_status()
            ui.notify(
                "启动于上次服务期间，需在系统任务管理器结束进程",
                type="warning",
            )
            return outcome, record
        if outcome != "stopped" or record is None:
            return outcome, record
        self._refresh_history_table()
        self._update_status()
        ui.notify(f"已停止: {record['task_name']}", type="positive")
        return outcome, record

    def _update_running_row(self, record_id: str, result_text: str) -> None:
        # 只同步内存行数据；进度文本用 JS 直接改写表格单元格与移动端卡片（固定
        # data-runres 属性，页面上有两份），不调用整表 update()，
        # 避免每 0.3s 重渲染导致「明细/停止」点击丢失
        run = self.runs.get(record_id)
        dur_text = self._format_duration_ts(run["start_ts"]) if run is not None else ""
        for row in self.history_table.rows:
            if row.get("id") == record_id:
                row["result"] = result_text
                row["duration"] = dur_text
                break
        safe = (
            result_text.replace("\\", "\\\\").replace("'", "\\'").replace("\n", "\\n")
        )
        safe_dur = dur_text.replace("\\", "\\\\").replace("'", "\\'")
        safe_id = str(record_id).replace("\\", "\\\\").replace('"', '\\"')
        ui.run_javascript(
            f"document.querySelectorAll('[data-runres=\"{safe_id}\"]').forEach("
            f"el => {{ el.textContent = '{safe}'; }});"
        )
        ui.run_javascript(
            f"document.querySelectorAll('[data-rundur=\"{safe_id}\"]').forEach("
            f"el => {{ el.textContent = '{safe_dur}'; }});"
        )

    @classmethod
    def finalize_finished_runs(cls, *, combo_only: bool = False) -> list[str]:
        """收尾所有子进程已结束的运行，返回本次写入终态的记录 id。

        与 tab / 页面可见性无关：任务在「组合任务」tab 或独立进度页结束时
        也要能落终态，否则运行记录会一直停在「运行中」，进度页的失败项
        重试（排队等待原运行结束）会永远等不到开始。
        combo_only=True 供组合任务侧调用，只收尾组合任务记录。
        """
        done: list[str] = []
        for run_id, run in list(cls.runs.items()):
            if combo_only and "组合" not in str(
                (run.get("record") or {}).get("task_type") or ""
            ):
                continue
            # 还有账号在排队等槽位：不能收尾，否则剩余账号永远不会启动
            if run.get("pending") or run.get("waiting"):
                continue
            procs = run.get("procs") or []
            if not all(i["proc"].poll() is not None for i in procs):
                continue
            if any(i["reader"].is_alive() for i in procs):
                continue
            if cls._finalize_run_data(run_id):
                done.append(run_id)
        return done

    @classmethod
    def _finalize_run_data(cls, record_id: str) -> bool:
        """数据层收尾：把终态写入任务历史；不刷新界面，供任意轮询侧调用。"""
        run = cls.runs.pop(record_id, None)
        if run is None:
            return False  # 已被其他浏览器标签页的轮询收尾
        task_service.TaskService.release_all(record_id)
        rcs = ", ".join(str(i["proc"].returncode) for i in run["procs"])
        ok = all(i["proc"].returncode == 0 for i in run["procs"])
        close_pending_details(run, "自动")
        record = run["record"]
        record["status"] = "已完成" if ok else "失败"
        record["details"] = list(run["details"])
        record["duration"] = cls._format_duration_ts(run["start_ts"])
        progress = cls._format_progress(run)
        parts = []
        if progress:
            parts.append(progress)
        parts.append(f"返回码: {rcs}")
        parts.append(f"耗时 {record['duration']}")
        record["result"] = "，".join(parts)
        update_task_history(record)
        # 组合任务因失败结束：按模板配置自动重试失败项（后台线程，避免阻塞轮询）
        if (
            "组合" in str(record.get("task_type") or "")
            and str(record.get("status") or "") == "失败"
        ):
            try:
                schedule_auto_retry(
                    record_id,
                    run.get("combo_subs") or [],
                    state.workdir,
                    record.get("auto_retry_times"),
                )
            except Exception:
                logger.debug("安排组合任务失败自动重试失败", exc_info=True)
        return True

    def _finalize_run(self, record_id: str) -> None:
        if self._finalize_run_data(record_id):
            self._refresh_history_table()

    @staticmethod
    def _format_duration_ts(start_ts: float) -> str:
        seconds = max(0, int(time.time() - start_ts))
        if seconds >= 60:
            return f"{seconds // 60}分{seconds % 60}秒"
        return f"{seconds}秒"

    @staticmethod
    def _queue_detail(run: dict) -> str:
        """生成「排队中/等待任务X」文本，供结果列与顶部状态展示。"""
        waiting = run.get("waiting") or []
        pending = run.get("pending") or []
        parts: list[str] = []
        if waiting:
            holders: list[str] = []
            for account in waiting:
                holder = task_service.TaskService.blocked_by(account)
                if holder and holder not in holders:
                    holders.append(holder)
            text = f"排队中 {len(waiting)} 个账号"
            if holders:
                text += "，等待 " + "、".join(holders[:3])
                if len(holders) > 3:
                    text += " 等"
            parts.append(text)
        if pending:
            parts.append(f"待启动 {len(pending)} 个账号")
        return "；".join(parts)

    def _sync_queue_status(self, run: dict) -> None:
        """没有任何账号在跑时把任务状态显示为「排队中」。"""
        record_id = str((run.get("record") or {}).get("id") or "")
        alive = any(i["proc"].poll() is None for i in run.get("procs") or [])
        queued = bool(run.get("pending") or run.get("waiting"))
        status = "运行中" if alive or not queued else "排队中"
        if run.get("ui_status") == status:
            return
        run["ui_status"] = status
        for row in self.history_table.rows:
            if str(row.get("id") or "") == record_id:
                row["status"] = status
                try:
                    self.history_table.update()
                except Exception:
                    logger.debug("刷新任务排队状态失败", exc_info=True)
                break

    def _update_status(self) -> None:
        if not self.runs:
            self.status_label.text = "当前状态：空闲"
        else:
            parts = []
            for run in self.runs.values():
                rec = run["record"]
                if run.get("ui_status") == "排队中":
                    parts.append(
                        f"{rec['task_name']}（排队中）已等 "
                        f"{self._format_duration_ts(run['start_ts'])}"
                    )
                else:
                    parts.append(
                        f"{rec['task_name']}（{rec['accounts']}）已运行 "
                        f"{self._format_duration_ts(run['start_ts'])}"
                    )
            self.status_label.text = (
                f"当前状态：运行中 {len(self.runs)} 个任务: " + "; ".join(parts)
            )
        self.status_label.update()

    def _poll_output(self) -> None:
        for run in self.runs.values():
            while not run["queue"].empty():
                self._append_output_line(run["queue"].get())
        self._render_log_lines()
        self._check_finished_runs()

    def _render_log_lines(self) -> None:
        """增量渲染日志：只追加新行并裁剪超限旧行，避免每 0.3 秒全量重建 DOM。

        各标签页通过共享 _line_seq 计算各自缺的行（谁先轮询谁取队列，行只会进
        共享缓冲一次），清空输出通过 _clear_seq 代次通知所有标签页全量重绘。
        """
        if self._last_clear_seq != TaskRunnerBlock._clear_seq:
            self.log_list.clear()
            self._rendered_labels.clear()
            self._last_render_seq = None
            self._last_clear_seq = TaskRunnerBlock._clear_seq
        if self._last_render_seq is None:
            # 首次渲染（页面新建/任务启动/清空后）：只显示最近 MAX_RENDER_LINES 行
            pending = self._lines_since(
                max(TaskRunnerBlock._line_seq - TaskRunnerBlock.MAX_RENDER_LINES, 0)
            )
        else:
            # 页面不可见期间积压的新行可能很多，恢复时只补最近的部分，避免一次性灌入
            pending = self._lines_since(self._last_render_seq)[
                -TaskRunnerBlock.MAX_RENDER_LINES :
            ]
        self._last_render_seq = TaskRunnerBlock._line_seq
        if pending:
            with self.log_list:
                for line in pending:
                    color = self._classify_line(line)
                    label = (
                        ui.label(line)
                        .classes(f"w-full {color}")
                        .style("white-space: pre;")
                    )
                    self._rendered_labels.append(label)
            while len(self._rendered_labels) > TaskRunnerBlock.MAX_RENDER_LINES:
                self._rendered_labels.popleft().delete()
            self.log_list.update()
        self.log_panel.set_has_content(bool(self._rendered_labels))

    @classmethod
    def _release_finished_account_leases(cls, run: dict) -> None:
        """账号子进程结束后立即释放该账号的租约。

        签到/组合任务是「每账号一个子进程」，原先整轮租约只在任务收尾时统一
        释放：先跑完的账号仍被算作占用，同一账号的后续任务会一直排队。这里
        在进程退出后按账号释放，让等待该账号的任务马上能排到。
        """
        task_id = str((run.get("record") or {}).get("id") or "")
        if not task_id:
            return
        released = run.get("released_leases")
        if released is None:
            released = run["released_leases"] = set()
        done = {
            str(item.get("account") or "")
            for item in run.get("procs") or []
            if item.get("proc") is not None and item["proc"].poll() is not None
        }
        fresh = [account for account in done if account and account not in released]
        if not fresh:
            return
        released.update(fresh)
        task_service.TaskService.release_accounts(task_id, fresh)

    @classmethod
    def cancel_queued_account(cls, task_id: str, account: str) -> bool:
        """取消某任务里单个账号的跨任务排队（不停止该任务其它账号）。

        除了删掉队列里的等待条目，还要把账号移出该运行的待启动/等待列表，
        否则下一轮补位会重新登记，排队条目又会冒出来。
        """
        cancelled = task_service.TaskService.cancel_waiting(task_id, account)
        run = cls.runs.get(task_id)
        if run is None:
            return cancelled
        removed = False
        for key in ("pending", "waiting"):
            items = run.get(key) or []
            if account in items:
                items.remove(account)
                removed = True
        if removed:
            # 扣掉该账号在本次运行里的步数，避免整体进度分母一直虚高
            units = int((run.get("units_by_account") or {}).pop(account, 0))
            run["total_chats"] = max(0, int(run.get("total_chats") or 0) - units)
            # 与手动停止一致：已中断的单元可在失败重试里补跑
            for row in run.get("details") or []:
                if (
                    str(row.get("account") or "") == account
                    and row.get("status") == "进行中"
                ):
                    row["status"] = "中断"
        return cancelled or removed

    @staticmethod
    def _start_pending_accounts(run: dict) -> None:
        """按全局「同时扫描账号数」与跨任务账号队列拉起待启动账号。

        - waiting 中的账号先轮询跨任务队列，队首放行后转入 pending；
        - pending 按本地并发上限启动；账号被其它任务占用则登记等待条目，
          状态显示为「排队中」。
        """
        # 已经跑完的账号先释放租约，再决定要不要拉起后面的账号
        TaskRunnerBlock._release_finished_account_leases(run)
        pending = run.get("pending")
        if not pending and not run.get("waiting"):
            return
        launcher = run.get("launcher")
        if launcher is None:
            return
        record = run.get("record") or {}
        task_id = str(record.get("id") or "")
        task_name = str(record.get("task_name") or "")
        task_type = str(record.get("task_type") or "")
        cap = int(run.get("queue_cap") or 0)
        lease = task_service.TaskService.session(
            task_id, task_name, task_type, state.workdir, queue_cap=cap
        )
        # 1) 跨任务队列放行：按登记顺序转入本地待启动
        granted_now: list[str] = []
        still_waiting: list[str] = []
        for account in run.get("waiting") or []:
            if lease.poll(account):
                granted_now.append(account)
            else:
                still_waiting.append(account)
        run["waiting"] = still_waiting
        if granted_now:
            pending[:0] = granted_now
        # 2) 按本地并发上限启动；账号忙则登记等待条目
        while pending:
            limit = int(run.get("limit") or 0)
            if limit > 0:
                alive = sum(1 for i in run["procs"] if i["proc"].poll() is None)
                if alive >= limit:
                    break
            account = pending[0]
            try:
                granted, _queued = lease.request([account])
            except task_service.QueueLimitError:
                # 队列已满：保持 pending，等下次轮询（不丢弃账号）
                break
            pending.pop(0)
            if not granted:
                run["waiting"].append(account)
                continue
            try:
                item = launcher(account)
            except Exception as exc:
                try:
                    notify_error(exc)
                except Exception:  # noqa: BLE001 - 服务端补位可能没有浏览器会话
                    logger.debug("无客户端会话，跳过启动失败通知", exc_info=True)
                item = None
            if item is not None:
                run["procs"].append(item)
            else:
                lease.release([account])

    @classmethod
    def start_pending_accounts_all(cls) -> None:
        """为所有运行中的任务补位排队账号（与主控台页面是否打开无关）。"""
        for run in list(cls.runs.values()):
            cls._start_pending_accounts(run)

    @classmethod
    def start_pending_scheduler(cls) -> None:
        """启动服务端常驻补位任务（进程内只启动一次，须在事件循环内调用）。

        待启动账号原本只由页面轮询拉起：浏览器会话被回收（手机锁屏/切后台、
        页面关闭）后，超出「同时扫描账号数」的账号会一直停在 pending，直到
        页面重新连上才一次性补起。这里改为服务端后台任务定期补位，与是否
        存在浏览器连接无关。
        """
        task = cls._pending_scheduler_task
        if task is not None and not task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # 非事件循环上下文（单测/脚本直接调用）保持旧行为
            return
        cls._pending_scheduler_task = loop.create_task(cls._pending_scheduler_loop())

    @classmethod
    async def _pending_scheduler_loop(cls) -> None:
        last_daily_check = 0.0
        while True:
            await asyncio.sleep(cls.PENDING_SCHEDULER_INTERVAL)
            now_ts = time.time()
            # 每日定时签到：与是否有页面打开无关，到点由服务端直接拉起
            if now_ts - last_daily_check >= DAILY_SIGN_CHECK_INTERVAL:
                last_daily_check = now_ts
                try:
                    await cls._daily_sign_tick()
                except Exception:  # noqa: BLE001 - 后台任务不能因单次失败退出
                    logger.exception("每日定时签到调度失败")
            if not cls.runs:
                continue
            try:
                # 没有页面时也要持续收集日志、拉起待启动账号、给已结束的运行
                # 落终态：否则 reader 队列会积压，历史记录会永远停在「运行中」
                cls.drain_output()
                cls.start_pending_accounts_all()
                cls.finalize_finished_runs()
            except Exception:  # noqa: BLE001 - 后台任务不能因单次失败退出
                logger.exception("服务端补位调度失败")

    @classmethod
    async def _daily_sign_tick(cls) -> None:
        """到点则启动一次每日定时签到；成功后记录当日已执行。"""
        cfg = await asyncio.to_thread(load_sign_schedule)
        now = datetime.now()
        if not due_now(cfg, now):
            return
        started = await asyncio.to_thread(cls.launch_daily_sign, cfg)
        if not started:
            # 失败（如账号被占用）不记录执行日期，下个周期继续重试
            logger.info("每日定时签到未能启动，稍后重试: %s", cfg.get("task"))
            return
        await asyncio.to_thread(
            update_sign_schedule,
            last_run_date=f"{now:%Y-%m-%d}",
            last_run_at=f"{now:%Y-%m-%d %H:%M:%S}",
        )
        logger.info("每日定时签到已启动: %s", cfg.get("task"))

    @classmethod
    def _headless_launcher(cls) -> "TaskRunnerBlock":
        """无浏览器会话的启动器：只复用启动逻辑，不创建任何界面元素。"""
        inst = cls.__new__(cls)
        inst._ui_alive = False
        inst._poll_enabled = False
        inst._poll_client = None
        inst._rendered_labels = deque()
        inst._last_render_seq = None
        inst._last_clear_seq = 0
        return inst

    @classmethod
    def launch_daily_sign(cls, cfg: dict) -> bool:
        """按定时配置启动签到 (run-once)：账号留空时用任务绑定账号，再退到全部账号。"""
        task_name = str(cfg.get("task") or "").strip()
        if not task_name:
            return False
        inst = cls._headless_launcher()
        available = inst._get_account_names()
        wanted = [
            str(a) for a in (cfg.get("accounts") or []) if str(a) in set(available)
        ]
        if not wanted:
            bound = load_task_accounts().get(f"签到 (run-once)|{task_name}", [])
            wanted = [str(a) for a in bound if str(a) in set(available)]
        accounts = wanted or available
        if not accounts:
            logger.warning("每日定时签到跳过：%s 没有可用账号", task_name)
            return False
        return inst._launch("签到 (run-once)", task_name, accounts)

    def _check_finished_runs(self) -> None:
        finished_ids: list[str] = []
        for run_id, run in list(self.runs.items()):
            # 有账号在排队时先补位；排队期间不能判定整个任务完成
            self._start_pending_accounts(run)
            queued = bool(run.get("pending") or run.get("waiting"))
            if all(i["proc"].poll() is not None for i in run["procs"]) and not queued:
                if any(i["reader"].is_alive() for i in run["procs"]):
                    continue
                finished_ids.append(run_id)
            else:
                # 仍有账号在排队时也照常刷新进度：否则「同时扫描账号数」
                # 小于账号数时，整个运行期间结果列一直是空的，看不到任何进度
                parts = [f"已运行 {self._format_duration_ts(run['start_ts'])}"]
                progress = self._format_progress(run)
                if progress:
                    parts.append(progress)
                queue_detail = self._queue_detail(run)
                if queue_detail:
                    parts.append(queue_detail)
                schedule = self._format_schedule(run)
                if schedule:
                    parts.append(schedule)
                # 每项独占一行（结果列 span 为 white-space: pre-line）
                self._update_running_row(run_id, "\n".join(parts))
            self._sync_queue_status(run)
        for run_id in finished_ids:
            self._finalize_run(run_id)
        self._update_status()
        if not self.runs:
            self._poll_enabled = False

    async def _poll_forever(self) -> None:
        """替代 ui.timer 的轮询循环：仅在会话被删除时退出，短暂断连继续等待重连。"""
        failures = 0
        while True:
            await asyncio.sleep(poll_delay(0.5, failures))
            if not is_client_alive(self._poll_client):
                return
            # 本轮从正常状态开始；若下方抛异常再由 except 递增失败计数
            failures = 0
            try:
                # 先收集输出（与当前 tab / 页面可见性无关），保证组合任务在其他 tab
                # 运行、页面切后台时进度页与进度快照仍有日志可读
                TaskRunnerBlock.drain_output()
                # 运行收尾同样与 tab / 可见性无关：任务在「组合任务」tab 或独立
                # 进度页结束时也要落终态，否则记录永远停在「运行中」，进度页的
                # 失败项重试队列（等原运行结束）会一直排队不开始
                if TaskRunnerBlock.finalize_finished_runs():
                    with self._poll_client:
                        self._refresh_history_table()
                        self._update_status()
                # 排队账号的补位同样与 tab / 可见性无关：否则切到其他页面后
                # 剩余账号会一直停在排队状态
                with self._poll_client:
                    for run in list(self.runs.values()):
                        self._start_pending_accounts(run)
                if not self._poll_enabled:
                    continue
                # 页面不可见或已切到其他 tab 时跳过刷新，切回后自动恢复
                if not should_poll(self._poll_client, "run"):
                    continue
                with self._poll_client:
                    self._poll_output()
            except Exception:
                failures += 1
                logger.exception("任务面板轮询刷新失败（连续 %s 次）", failures)

    def clear_log(self) -> None:
        TaskRunnerBlock.output_lines.clear()
        TaskRunnerBlock._clear_seq += 1
        self.log_list.clear()
        self._rendered_labels.clear()
        self._last_render_seq = None
        self._last_clear_seq = TaskRunnerBlock._clear_seq
        self.log_list.update()

    def _load_task_history_tail(self, limit: int) -> str:
        """取任务历史尾部记录（Store 模式下为内存快照，不读文件）。"""
        try:
            data = load_task_history()
        except Exception:  # noqa: BLE001 - 复制调试信息不应因历史读取失败而中断
            logger.debug("读取任务历史失败", exc_info=True)
            return ""
        if data:
            return pretty_json(data[-limit:])
        return ""

    def copy_debug_log(self) -> None:
        """复制调试日志：环境信息 + 实时输出 + 任务历史 + 子进程日志文件尾部。

        手机端报错后一键复制，粘贴到电脑即可拿到定位/复现所需的全部上下文。
        """
        wd = Path(state.workdir)
        sections: list[tuple[str, str]] = []
        if TaskRunnerBlock.output_lines:
            sections.append(
                (
                    "本次运行输出（最近500行）",
                    "\n".join(self.last_lines(COPY_LOG_MAX_LINES)),
                )
            )
        history_tail = self._load_task_history_tail(15)
        if history_tail:
            sections.append(("任务历史（最近15条）", history_tail))
        # 子进程日志相对服务进程 cwd 与工作目录都可能落盘，两处都尝试
        sections.append(
            (
                "logs/tg-signer.log（工作目录）最近500行",
                read_file_tail(
                    wd / "logs" / "tg-signer.log", max_lines=COPY_LOG_MAX_LINES
                ),
            )
        )
        sections.append(
            (
                "logs/tg-signer.log（服务进程目录）最近500行",
                read_file_tail(
                    Path("logs") / "tg-signer.log", max_lines=COPY_LOG_MAX_LINES
                ),
            )
        )
        copy_text_to_clipboard(build_debug_report(wd, sections))
        ui.notify(
            "已复制调试日志（含环境信息与任务历史），粘贴给电脑即可排查",
            type="positive",
        )

    @staticmethod
    def _classify_line(line: str) -> str:
        return classify_log_line(line)

    def _auto_restore(self) -> None:
        """服务重启后自动恢复上次未结束的「签到 (run 定时)」常驻任务。

        每个服务进程只执行一次（多个浏览器连接共享结果）。run-once 等一次性
        任务不恢复；配置或账号已被删除的任务跳过。
        """
        if TaskRunnerBlock._restore_done:
            return
        TaskRunnerBlock._restore_done = True
        try:
            items = load_task_history()
            # task_name -> 账号（保持顺序去重）；只恢复 run 定时类常驻任务
            pending: dict[str, list[str]] = {}
            stale_ids: list[str] = []
            for r in items:
                if r.get("status") != "运行中":
                    continue
                if "run 定时" not in str(r.get("task_type") or ""):
                    continue
                task_name = str(r.get("task_name") or "").strip()
                if not task_name:
                    continue
                accs = [
                    a.strip()
                    for a in str(r.get("accounts") or "").split(",")
                    if a.strip()
                ]
                bucket = pending.setdefault(task_name, [])
                for a in accs:
                    if a not in bucket:
                        bucket.append(a)
                stale_ids.append(str(r.get("id") or ""))

            if not pending:
                return

            valid_tasks = set(list_task_names("signer", state.workdir))
            valid_accounts = set(self._get_account_names())
            restored = 0
            for task_name, accounts in pending.items():
                if task_name not in valid_tasks:
                    continue
                alive_accounts = [a for a in accounts if a in valid_accounts]
                if not alive_accounts:
                    continue
                if self._launch(
                    "签到 (run 定时)", task_name, alive_accounts, auto=True
                ):
                    restored += 1

            # 旧的中断记录统一收尾（无论是否成功恢复，都不再显示为运行中）。
            # 注意：_launch 已把新记录追加写入文件，这里必须重新读取，
            # 不能用启动前的 items 快照覆盖，否则会把新「运行中」记录冲掉。
            if stale_ids:
                latest = load_task_history()
                for r in latest:
                    if str(r.get("id") or "") in stale_ids:
                        r["status"] = "已停止"
                        r["result"] = (
                            "服务重启，已自动恢复为新任务"
                            if restored
                            else "服务重启，任务已中断"
                        )
                save_task_history(latest)
        except Exception as exc:  # noqa: BLE001
            try:
                ui.notify(f"自动恢复签到任务失败: {exc}", type="negative")
            except Exception:
                logger.debug("发送自动恢复失败通知失败", exc_info=True)

    def __call__(self, *args, **kwargs):
        # 首次有浏览器接入时，恢复服务重启前在跑的定时任务（仅本进程一次）。
        # 必须在 _refresh_history_table 的孤儿校正之前执行，否则候选记录会先被改写。
        if not TaskRunnerBlock._restore_done:
            self._auto_restore()
        self._on_type_change()
        self._refresh_accounts()
        self._refresh_daily_options()
        self._refresh_history_table()
        self._update_status()
        # 任务由其他浏览器标签页启动、或本页刷新后重新接入时，runs 里可能已有
        # 在跑的任务。必须激活本实例的轮询，否则表格行停留在文件中的初始结果
        # （如空文本），永远不会更新「预计下次」等实时信息。
        if TaskRunnerBlock.runs:
            self._poll_enabled = True
            self._poll_output()
