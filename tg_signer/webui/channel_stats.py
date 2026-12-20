"""账号频道统计：统计每个账号已加入的频道 / 超级群组数量与上限占用情况。

Telegram 没有提供「已加入数量」的接口，只能遍历账号对话逐个计数：
- 名额只统计频道 + 超级群组（含自己创建的），基础群与私聊不计入；
- 免费账号上限 500，Telegram Premium 上限 1000（以 me.is_premium 判断）；
- 统计结果写入工作目录 channel_stats.json，重新打开页面可直接查看上次结果。
"""

import asyncio
import json
import logging
import random
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List

from nicegui import app, ui

from tg_signer.core import get_client, safe_disconnect, timeout_aiter
from tg_signer.locks import file_lock
from tg_signer.utils import atomic_write_json
from tg_signer.webui import file_snapshot, task_service
from tg_signer.webui.common import (
    attach_select_all,
    format_duration,
    load_account_parallel_limit,
    state,
    with_select_all,
)
from tg_signer.webui.components import LogPanel, copy_log_lines
from tg_signer.webui.data import invalidate_user_infos
from tg_signer.webui.random_chat import build_account_options, list_session_names
from tg_signer.webui.theme import MOBILE_DESIGN_CSS

logger = logging.getLogger(__name__)

CHANNEL_STATS_PAGE_PATH = "/channel-stats"
STATS_FILE = "channel_stats.json"
STATS_LOG_FILE = "channel_stats.log"
# 单次网络调用超时（秒）：代理僵死时明确失败而不是永久挂起
_NET_CALL_TIMEOUT = 90
# 账号按全局「同时扫描账号数」并发，并按序号错峰启动（秒）：与抽奖一致，
# 避免所有账号同一时刻一起连接并翻页、把代理和 Telegram 限流同时打满
_SCAN_STAGGER_SECONDS = 3.0
_FREE_LIMIT = 500
_PREMIUM_LIMIT = 1000

# 运行中的统计任务（key 为工作目录）：页面内「停止」与主控台
# 「停止所有任务」共用这一份句柄
_ACTIVE_TASKS: Dict[str, asyncio.Task] = {}


def _task_key(workdir) -> str:
    return str(Path(workdir).resolve())


def stop_all_stats_tasks(workdir) -> int:
    """取消该工作目录下运行中的统计任务，返回实际取消的数量。"""
    task = _ACTIVE_TASKS.pop(_task_key(workdir), None)
    if task is None or task.done():
        return 0
    task.cancel()
    return 1


def _chat_type(chat) -> str:
    return str(getattr(chat, "type", "")).upper().replace("CHATTYPE.", "")


def _write_latest_chats(workdir, user_id, chats) -> None:
    """把扫描到的全量对话写回 users/<id>/latest_chats.json。

    频道统计本身就遍历了账号全部对话，写回后各页面的群组/频道候选
    列表无需再单独执行「从TG更新」。
    """
    try:
        latest = [
            {
                "id": c.id,
                "title": getattr(c, "title", None),
                "type": str(getattr(c, "type", "")).replace("ChatType.", ""),
                "username": getattr(c, "username", None),
                "first_name": getattr(c, "first_name", None),
                "last_name": getattr(c, "last_name", None),
            }
            for c in chats
        ]
        user_dir = Path(workdir) / "users" / str(user_id)
        user_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_json(user_dir / "latest_chats.json", latest, indent=4)
        invalidate_user_infos(workdir)
    except Exception:
        logger.debug("频道统计顺带更新 latest_chats.json 失败", exc_info=True)


def load_stats(workdir) -> Dict:
    """读取上次统计结果；文件缺失或损坏时返回空结构。"""
    data: Dict = {"updated_at": "", "accounts": {}}
    try:
        raw = json.loads((Path(workdir) / STATS_FILE).read_text(encoding="utf-8-sig"))
        if isinstance(raw, dict) and isinstance(raw.get("accounts"), dict):
            data["updated_at"] = str(raw.get("updated_at") or "")
            data["accounts"] = {
                str(k): v for k, v in raw["accounts"].items() if isinstance(v, dict)
            }
    except Exception:
        logger.debug("读取频道统计缓存失败，视为空", exc_info=True)
    return data


def save_stats(workdir, data: Dict) -> None:
    try:
        atomic_write_json(Path(workdir) / STATS_FILE, data)
    except Exception:
        logger.debug("保存频道统计缓存失败", exc_info=True)
    # 本地写入后立即广播，界面不必再靠 3 秒轮询发现自己的更新
    file_snapshot.set("channel_stats", data)


def _stats_log_path(workdir) -> Path:
    return Path(workdir) / STATS_LOG_FILE


def append_stats_log(workdir, message: str) -> None:
    """把统计执行日志追加到 channel_stats.log。

    手动更新与抽奖加入后的就地累加都会写入，
    统计弹窗重新打开时回放最近日志，避免日志区一直是空白。
    """
    try:
        path = _stats_log_path(workdir)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fp:
            fp.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {message}\n")
    except Exception:
        logger.debug("写入频道统计执行日志失败", exc_info=True)


def clear_stats_log(workdir) -> None:
    """清空统计执行日志文件（日志区「清空日志」使用）。"""
    try:
        _stats_log_path(workdir).unlink(missing_ok=True)
    except OSError:
        logger.debug("清空频道统计执行日志失败", exc_info=True)


def load_stats_log(workdir, limit: int = 500) -> List[str]:
    """读取统计执行日志的最近若干行（文件不存在时返回空列表）。"""
    try:
        text = _stats_log_path(workdir).read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return []
    return text.splitlines()[-limit:]


async def scan_account(
    account: str,
    session_dir: Path,
    workdir,
    log: Callable[[str], None],
    progress: Callable[[str], None] | None = None,
) -> Dict:
    """遍历单个账号的对话列表并统计频道 / 超级群组数量。

    统计失败（未授权、网络超时等）直接抛异常，由调用方决定是否沿用旧数据。
    """
    client = None
    try:
        client = get_client(account, workdir=str(session_dir))
        try:
            ok = await asyncio.wait_for(client.connect(), 30)
        except asyncio.TimeoutError as exc:
            # wait_for 超时抛出的异常没有描述，直接上报会让日志出现「统计失败：」空行
            raise RuntimeError("连接超时（30 秒，网络或代理异常）") from exc
        if not ok:
            raise RuntimeError("会话未授权")
        try:
            me = await asyncio.wait_for(client.get_me(), 30)
        except asyncio.TimeoutError as exc:
            raise RuntimeError("获取账号信息超时（30 秒，网络或代理异常）") from exc
        premium = bool(getattr(me, "is_premium", False))
        channel = supergroup = basic = private = scanned = 0
        chats = []
        # 逐项拉取套超时：代理僵死时明确失败，不永久挂起
        async for dialog in timeout_aiter(
            client.get_dialogs(), _NET_CALL_TIMEOUT, "get_dialogs"
        ):
            chats.append(dialog.chat)
            scanned += 1
            if scanned % 200 == 0:
                log(f"[{account}] 已扫描 {scanned} 个对话...")
                if progress is not None:
                    progress(f"已扫描 {scanned} 个对话")
            ctype = _chat_type(dialog.chat)
            if ctype == "CHANNEL":
                channel += 1
            elif ctype == "SUPERGROUP":
                supergroup += 1
            elif ctype == "GROUP":
                basic += 1
            else:
                private += 1
        joined = channel + supergroup
        limit = _PREMIUM_LIMIT if premium else _FREE_LIMIT
        # 扫描成功后才回写对话缓存，避免半截扫描覆盖掉原有列表
        await asyncio.to_thread(_write_latest_chats, workdir, me.id, chats)
        log(
            f"[{account}] 扫描完成：共 {scanned} 个对话，"
            f"频道 {channel} + 超级群组 {supergroup} = {joined}，"
            f"上限 {limit}{'（Premium）' if premium else ''}"
        )
        return {
            "account": account,
            "joined": joined,
            "limit": limit,
            "premium": premium,
            "channel": channel,
            "supergroup": supergroup,
            "basic_group": basic,
            "private": private,
            "scanned": scanned,
            "updated_at": f"{datetime.now():%Y-%m-%d %H:%M:%S}",
            "error": "",
        }
    finally:
        if client is not None:
            await safe_disconnect(client)


_KIND_KEYS = {
    "channel": "channel",
    "supergroup": "supergroup",
    "group": "basic_group",
}


def _apply_joined_delta(workdir, account: str, kind: str, delta: int) -> Dict | None:
    """把账号的统计就地加减 delta，返回调整后的记录（无变化返回 None）。

    只改计数，不再发起 get_dialogs 全量扫描；频道与超级群组计入名额，
    基础群只改 basic_group。读改写用文件锁跨进程互斥（WebUI 主进程与
    抽奖 / 退频道子进程可能同时写）。
    """
    account = str(account or "").strip()
    key = _KIND_KEYS.get(str(kind or "").lower())
    if not account or key is None or not delta:
        return None
    with file_lock(Path(workdir) / STATS_FILE):
        store = load_stats(workdir)
        accounts = store.setdefault("accounts", {})
        rec = dict(accounts.get(account) or {})
        if not rec:
            if delta < 0:
                # 该账号从未统计过：没有基数可减，不凭空造记录
                return None
            rec = {
                "account": account,
                "joined": 0,
                "limit": _FREE_LIMIT,
                "premium": False,
                "channel": 0,
                "supergroup": 0,
                "basic_group": 0,
                "private": 0,
                "scanned": 0,
                "error": "",
            }
        before = int(rec.get(key) or 0)
        applied = max(0, before + delta) - before
        if applied == 0:
            return None
        rec[key] = before + applied
        if key != "basic_group":
            rec["joined"] = max(0, int(rec.get("joined") or 0) + applied)
        rec["updated_at"] = f"{datetime.now():%Y-%m-%d %H:%M:%S}"
        accounts[account] = rec
        store["updated_at"] = rec["updated_at"]
        save_stats(workdir, store)
        return rec


def bump_joined_stats(workdir, account: str, kind: str) -> None:
    """抽奖任务成功加入频道/群组后，把该账号的统计就地 +1。

    与 :func:`drop_joined_stats` 对称：只累加计数，不做全量扫描。
    """
    try:
        _apply_joined_delta(workdir, account, kind, 1)
    except TimeoutError:
        logger.debug("频道统计 +1 等待文件锁超时，跳过本次更新")


def drop_joined_stats(workdir, account: str, kind: str) -> None:
    """退出频道/群组成功后，把该账号的统计就地 -1（与加入的 +1 对称）。"""
    account = str(account or "").strip()
    try:
        rec = _apply_joined_delta(workdir, account, kind, -1)
    except TimeoutError:
        logger.debug("频道统计 -1 等待文件锁超时，跳过本次更新")
        return
    if rec is None:
        return
    kind_name = {
        "channel": "频道",
        "supergroup": "超级群组",
        "group": "基础群",
    }.get(str(kind or "").lower(), "对话")
    append_stats_log(
        workdir,
        f"[{account}] 已退出{kind_name}，统计 -1："
        f"频道 {rec.get('channel', 0)}，超级群组 {rec.get('supergroup', 0)}，"
        f"基础群 {rec.get('basic_group', 0)}（名额 {rec.get('joined', 0)} / "
        f"{rec.get('limit', _FREE_LIMIT)}）",
    )


def _ordered_records(store: Dict, names: List[str]) -> List[tuple]:
    """按账号管理中的顺序返回统计记录（未知账号排在最后）。"""
    order = {name: idx for idx, name in enumerate(names)}
    rows = [(name, rec) for name, rec in store.get("accounts", {}).items()]
    rows.sort(key=lambda item: (order.get(item[0], len(order)), item[0]))
    return rows


def _record_text(name: str, rec: Dict) -> str:
    """单个账号的统计摘要文本：有旧数据时失败也保留原计数。"""
    joined = rec.get("joined")
    limit = rec.get("limit")
    if isinstance(joined, int) and isinstance(limit, int):
        pct = (joined / limit * 100) if limit else 0
        premium = "（Premium）" if rec.get("premium") else ""
        text = (
            f"{name}：{joined} / {limit}（{pct:.1f}%）{premium}"
            f"｜频道 {rec.get('channel', 0)}，"
            f"超级群组 {rec.get('supergroup', 0)}，"
            f"基础群 {rec.get('basic_group', 0)}"
        )
        if rec.get("error"):
            text += f"｜本次更新失败：{rec['error']}"
        return text
    return f"{name}：更新失败 — {rec.get('error') or '无数据'}"


def _label_width(text: str) -> int:
    """估算账号名在图表左侧占用的像素宽度（中文按 11px、其他按 7px）。"""
    return sum(11 if ord(ch) > 127 else 7 for ch in text)


def _chart_height(row_count: int) -> int:
    """横向条形图高度随账号数增长，避免条目过密导致标签重叠。"""
    return max(120, 70 + 34 * row_count)


def _chart_options(rows: List[tuple]) -> Dict:
    names = [name for name, _ in rows]
    channel = [int(rec.get("channel") or 0) for _, rec in rows]
    supergroup = [int(rec.get("supergroup") or 0) for _, rec in rows]
    remain = [
        max(0, int(rec.get("limit") or _FREE_LIMIT) - int(rec.get("joined") or 0))
        for _, rec in rows
    ]
    grid_left = min(max(64, max((_label_width(n) for n in names), default=0) + 12), 150)
    return {
        "tooltip": {"trigger": "axis", "axisPointer": {"type": "shadow"}},
        "legend": {"data": ["频道", "超级群组", "剩余名额"], "top": 4},
        "grid": {"left": grid_left, "right": 18, "top": 40, "bottom": 28},
        "xAxis": {
            "type": "value",
            "minInterval": 1,
            "splitNumber": 4,
            "interval": 200,
        },
        "yAxis": {
            "type": "category",
            "data": names,
            "inverse": True,
            "axisLabel": {
                "fontSize": 11,
                "width": grid_left - 12,
                "overflow": "truncate",
            },
        },
        "series": [
            {
                "name": "频道",
                "type": "bar",
                "stack": "limit",
                "barMaxWidth": 20,
                "data": channel,
                "itemStyle": {"color": "#3b82f6"},
                "emphasis": {"focus": "series"},
            },
            {
                "name": "超级群组",
                "type": "bar",
                "stack": "limit",
                "barMaxWidth": 20,
                "data": supergroup,
                "itemStyle": {"color": "#14b8a6"},
                "emphasis": {"focus": "series"},
            },
            {
                "name": "剩余名额",
                "type": "bar",
                "stack": "limit",
                "barMaxWidth": 20,
                "data": remain,
                "itemStyle": {"color": "#e5e7eb"},
                "emphasis": {"focus": "series"},
            },
        ],
    }


def channel_stats_block(workdir, default_session_dir: str = ".") -> None:
    """构建频道统计区块：柱形图 + 更新按钮 + 更新进度 + 更新日志。"""
    # 会话目录必须与其它页面一致（启动目录）；用工作目录会在这里就地新建
    # 空 session 文件，打开后 user_id 为空，连接即报「会话未授权」
    session_dir = Path(default_session_dir or ".")
    _stats_path = Path(workdir) / STATS_FILE
    store = load_stats(workdir)
    # 页面构建时读一次作为首份快照；之后跨进程变化由后台线程 stat 后订阅通知
    file_snapshot.register(
        "channel_stats", _stats_path, lambda: load_stats(workdir), initial=store
    )
    names = list_session_names(session_dir, workdir)
    running = {"flag": False}
    log_lines: List[str] = []

    def log(message: str) -> None:
        line = f"{datetime.now():%H:%M:%S} {message}"
        log_lines.append(line)
        try:
            log_panel.push(line)
        except Exception:
            logger.debug("推送频道统计日志失败", exc_info=True)
        # 同步落盘：弹窗重开、页面刷新后仍能看到上次执行日志
        append_stats_log(workdir, message)

    def render_chart() -> None:
        rows = [
            (name, rec)
            for name, rec in _ordered_records(store, names)
            if isinstance(rec.get("joined"), int)
        ]
        chart_box.clear()
        with chart_box:
            if not rows:
                ui.label("暂无可统计的数据，点「更新统计」开始扫描").classes(
                    "text-sm text-gray-400 tgs-empty"
                )
                return
            ui.echart(_chart_options(rows)).classes("w-full").style(
                f"height: {_chart_height(len(rows))}px"
            )

    def render_summary() -> None:
        summary_box.clear()
        rows = _ordered_records(store, names)
        with summary_box:
            if not rows:
                return
            failed = [
                (name, rec)
                for name, rec in rows
                if not isinstance(rec.get("joined"), int)
            ]
            ok_count = len(rows) - len(failed)
            # 页面只保留一行汇总，逐账号详情收进折叠区，避免失败原因铺满整页
            with ui.row().classes("w-full items-center gap-2 flex-wrap"):
                ui.label(f"共 {len(rows)} 个账号 · 已获取 {ok_count}").classes(
                    "text-xs text-gray-500"
                )
                if failed:
                    ui.label(f"更新失败 {len(failed)}").classes("text-xs text-red-600")
            with (
                ui.expansion(f"账号明细（{len(rows)}）", icon="list")
                .classes("w-full")
                .props("dense")
            ):
                for name, rec in rows:
                    css = "text-xs text-red-600" if rec.get("error") else "text-xs"
                    ui.label(_record_text(name, rec)).classes(css).style(
                        "overflow-wrap: anywhere;"
                    )

    def request_stop() -> None:
        """停止统计：取消当前任务，未开始的账号不再扫描，进行中的连接随取消断开。"""
        task = _ACTIVE_TASKS.get(_task_key(workdir))
        if not running["flag"] or task is None or task.done():
            return
        stop_btn.disable()
        stop_btn.text = "停止中…"
        progress_status.text = "正在停止统计…"
        progress_status.update()
        task.cancel()

    async def do_update() -> None:
        accounts = [str(a) for a in (account_sel.value or []) if str(a)]
        if not accounts:
            ui.notify("请先选择要统计的账号", type="warning")
            return
        if running["flag"]:
            return
        # 全局设置「账号被占用时直接报错」：账号与运行中任务重叠则拒绝启动
        try:
            task_service.TaskService.ensure_available(workdir, accounts)
        except task_service.AccountBusyError as exc:
            ui.notify(str(exc), type="warning")
            return
        running["flag"] = True
        update_btn.disable()
        stop_btn.text = "停止"
        stop_btn.enable()
        stop_btn.set_visibility(True)
        current_task = asyncio.current_task()
        if current_task is not None:
            _ACTIVE_TASKS[_task_key(workdir)] = current_task
        total = len(accounts)
        progress_bar.set_value(0)
        progress_status.text = f"准备统计 {total} 个账号..."
        progress_status.update()
        started = time.time()
        limit = load_account_parallel_limit(workdir)
        scope = f"同时最多 {limit} 个账号" if limit else "不限账号数"
        log(f"开始更新统计：{'、'.join(accounts)}（{scope}，按账号错峰启动）")
        save_lock = asyncio.Lock()
        sem = asyncio.Semaphore(limit) if limit > 0 else None
        active: List[str] = []
        notes: Dict[str, str] = {}
        done = {"n": 0}
        # 跨任务账号排队：账号被其它任务占用时显示「排队中」
        lease = task_service.TaskService.session(
            f"channel_stats|manual|{time.time_ns()}",
            "更新统计",
            task_service.TaskService.TASK_STATS,
            workdir,
        )

        def render_progress() -> None:
            if active:
                shown = active[:5]
                parts = [
                    f"{name}（{notes[name]}）" if notes.get(name) else name
                    for name in shown
                ]
                more = f" 等 {len(active)} 个" if len(active) > len(shown) else ""
                progress_status.text = (
                    f"已完成 {done['n']}/{total}，正在统计：" + "、".join(parts) + more
                )
            else:
                progress_status.text = f"已完成 {done['n']}/{total}"
            progress_status.update()

        async def run_account(idx: int, account: str) -> None:
            if idx:
                # 账号按上限并发，但错峰启动：避免所有账号同时连接、同时翻页
                await asyncio.sleep(
                    idx * _SCAN_STAGGER_SECONDS
                    + random.uniform(0, _SCAN_STAGGER_SECONDS / 2)
                )
            if sem is not None:
                await sem.acquire()
            acquired = False
            try:
                ok = await lease.wait(
                    account,
                    on_wait=lambda text, name=account: (
                        notes.__setitem__(name, text),
                        render_progress(),
                    ),
                )
                if not ok:
                    return
                acquired = True
                active.append(account)
                notes.pop(account, None)
                render_progress()

                def on_scan(message: str, name: str = account) -> None:
                    notes[name] = message
                    render_progress()

                try:
                    rec = await scan_account(
                        account, session_dir, workdir, log, on_scan
                    )
                except Exception as exc:
                    # 本次失败时保留上次的计数，只标记错误，避免图表数据被清零
                    record = dict(store["accounts"].get(account) or {})
                    record.update({"account": account, "error": str(exc)})
                    log(f"[{account}] 统计失败：{exc}")
                    logger.debug("统计账号 %s 失败", account, exc_info=True)
                else:
                    record = rec
                    log(f"[{account}] 完成：{rec['joined']} / {rec['limit']}")

                async with save_lock:
                    store["accounts"][account] = record
                    store["updated_at"] = f"{datetime.now():%Y-%m-%d %H:%M:%S}"
                    save_stats(workdir, store)
                    update_time.text = f"上次更新：{store['updated_at']}"
                    update_time.update()
                    render_chart()
                    render_summary()
                    done["n"] += 1
                    progress_bar.set_value(done["n"] / total)

                try:
                    active.remove(account)
                except ValueError:
                    pass
                notes.pop(account, None)
                render_progress()
            finally:
                if acquired:
                    lease.release([account])
                if sem is not None:
                    sem.release()

        try:
            await asyncio.gather(
                *(run_account(idx, account) for idx, account in enumerate(accounts))
            )
            progress_status.text = f"更新完成：{total} 个账号，耗时 {format_duration(time.time() - started)}"
            log(progress_status.text)
        except asyncio.CancelledError:
            progress_status.text = (
                f"已停止：完成 {done['n']}/{total} 个账号，"
                f"耗时 {format_duration(time.time() - started)}"
            )
            log(progress_status.text)
        finally:
            _ACTIVE_TASKS.pop(_task_key(workdir), None)
            # 取消时可能还有账号停留在排队中，统一清掉等待条目与未释放的租约
            lease.release_all()
            progress_status.update()
            running["flag"] = False
            stop_btn.set_visibility(False)
            update_btn.enable()

    ui.label("统计已加入的频道/超级群组，仅读取，不加入或退出。").classes(
        "text-xs text-gray-500"
    )

    with ui.row().classes("w-full items-end gap-2 flex-wrap"):
        account_sel = (
            ui.select(
                with_select_all(build_account_options(session_dir, names)),
                value=names or None,
                label="账号（可多选）",
                multiple=True,
                with_input=True,
            )
            .classes("flex-1 min-w-[220px]")
            .props("use-chips clearable dense")
        )
        attach_select_all(account_sel)
        update_btn = ui.button("更新统计", icon="refresh", on_click=do_update).props(
            "color=primary"
        )
        stop_btn = ui.button("停止", icon="stop", on_click=request_stop).props(
            "flat dense color=negative"
        )
        stop_btn.set_visibility(False)

    update_time = ui.label(
        f"上次更新：{store.get('updated_at') or '尚未统计'}"
    ).classes("text-xs text-gray-500")
    progress_bar = ui.linear_progress(value=0, show_value=False).props("rounded")
    progress_status = ui.label("未开始").classes("text-xs text-gray-600")

    chart_box = ui.column().classes("w-full")
    summary_box = ui.column().classes("w-full gap-0")
    render_chart()
    render_summary()

    # 订阅内存快照：抽奖加入后的 +1 落盘后立即反映，
    # 不再用 3 秒定时器在事件循环上 stat + 读盘
    def _apply_snapshot() -> None:
        nonlocal store
        new_store = file_snapshot.get("channel_stats")
        if not isinstance(new_store, dict) or new_store is store or new_store == store:
            return
        store = new_store
        update_time.text = f"上次更新：{store.get('updated_at') or '尚未统计'}"
        update_time.update()
        render_chart()
        render_summary()
        # 统计变化时在日志区留痕，否则用户只会看到数字变化、日志区一直空白
        log(f"检测到统计更新（{store.get('updated_at')}）")

    ui.context.client.on_delete(
        file_snapshot.subscribe("channel_stats", _apply_snapshot)
    )

    def clear_log() -> None:
        log_lines.clear()
        clear_stats_log(workdir)

    def copy_log() -> None:
        copy_log_lines(log_lines)

    # shrink-0：弹窗卡片是 flex 列且有 max-height，日志区作为滚动容器
    # 会被压缩到 0 高度（表现为「更新日志」整块不显示），禁止收缩以保证显示
    log_panel = LogPanel(
        "更新日志",
        max_lines=500,
        height=160,
        empty_text="暂无更新日志，点「更新统计」开始扫描",
        title_classes="font-semibold text-sm",
        row_classes="w-full items-center justify-between mt-2",
        box_classes="shrink-0",
        on_copy=copy_log,
        on_clear=clear_log,
    )
    # 回放上次执行日志：否则重新打开弹窗日志区总是空白
    for line in load_stats_log(workdir):
        try:
            log_panel.push(line)
            log_lines.append(line)
        except Exception:
            logger.debug("回放频道统计执行日志失败", exc_info=True)


# 频道统计独立页面：与主控台同源的浅色渐变背景 + 白色卡片风格
_STATS_PAGE_HEAD_STYLE = """
<style>
    body { background: linear-gradient(180deg, #eef1f5 0%, #e3e7ee 100%) fixed !important; }
    .q-layout, .q-page, .q-page-container, .nicegui-content { background: transparent !important; }
    .q-card { background: #ffffff; border-radius: 12px; box-shadow: 0 1px 4px rgba(0, 0, 0, 0.08); }
    /* 独立页面不经过主控台 build_ui，需自带日志退出全屏按钮的显隐规则，
       否则按钮平时也会显示（表现为日志区下方多出一个 X） */
    .tgs-log-exit-full { display: none !important; }
    .tgs-log-exit-full.tgs-log-exit-visible {
        display: inline-flex !important;
        position: fixed;
        top: 16px;
        right: 16px;
        z-index: 9001;
    }
</style>
"""


def _build_stats_page() -> None:
    """在当前页面上下文渲染频道统计内容（更新按钮、图表、进度、日志）。"""
    with ui.row().classes("w-full items-center gap-2 no-wrap tgs-page-head"):
        ui.button(icon="arrow_back").props("flat round dense").tooltip(
            "返回主控台"
        ).on_click(lambda: ui.navigate.to("/", new_tab=False))
        ui.label("频道统计").classes("text-xl font-semibold")
    with ui.card().classes("w-full shadow-sm"):
        channel_stats_block(state.workdir)


@ui.page(CHANNEL_STATS_PAGE_PATH)
def channel_stats_page() -> None:
    """频道统计独立页面（菜单打开），与主控台共用同一套访问授权。"""
    # 延迟导入避免与 app.py 循环依赖（app 模块加载时导入本模块）
    from tg_signer.webui.app import AUTH_STORAGE_KEY, _auth_gate, _resolve_auth_code

    ui.dark_mode(False)
    ui.page_title("频道统计 - TG Signer")
    ui.add_head_html(_STATS_PAGE_HEAD_STYLE)
    ui.add_head_html(MOBILE_DESIGN_CSS)
    root = ui.column().classes("w-full gap-3")

    def render_page() -> None:
        root.clear()
        with root:
            _build_stats_page()

    auth_code = _resolve_auth_code(None)
    if auth_code and app.storage.user.get(AUTH_STORAGE_KEY) != auth_code:
        # 未通过主控台授权：复用同一个授权验证门，验证通过后原地渲染
        _auth_gate(root, auth_code, render_page)
        return
    render_page()
