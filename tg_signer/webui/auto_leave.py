"""自动退群：任务列表模式。

新建任务（选择账号、不更新天数阈值、扫描范围、包含/保护关键字、自动退出开关），
启动后按扫描范围（仅频道/仅群组/频道+群组）扫描所选账号超过 N 天未更新的对话
（N 支持小数，如 0.5 天；填 0 表示扫描全部对话，此时不允许自动退出）：
- 填写包含关键字时，标题命中任一关键字（或关系）的对话才进入扫描结果（留空不限制）；
- 未命中保护关键字的对话：开关打开时自动退出（无需确认，仅扫描范围为「仅频道」时可选）；
- 命中保护关键字的对话：始终展示在任务结果里，可手动勾选后退出。
自己是创建者的对话永远不会被退出。
"""

import asyncio
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Dict, List

from nicegui import ui
from pyrogram.errors import FloodWait, RPCError

from tg_signer.core import get_client, safe_disconnect, timeout_aiter
from tg_signer.giveaway_state import record_account_limit
from tg_signer.utils import atomic_write_json
from tg_signer.webui import file_snapshot, task_service
from tg_signer.webui.common import (
    add_dialog_close_button,
    attach_select_all,
    format_duration,
    list_field_summary,
    load_account_parallel_limit,
    mobile_card_fields,
    mobile_card_result,
    with_select_all,
)
from tg_signer.webui.components import LogPanel, copy_log_lines
from tg_signer.webui.health import reload_page
from tg_signer.webui.random_chat import (
    build_account_options,
    list_session_names,
)

logger = logging.getLogger(__name__)

# 单次网络调用超时（秒）：手机代理不稳定场景，超时明确失败而非永久挂起
_NET_CALL_TIMEOUT = 90


class ScanNetworkError(RuntimeError):
    """扫描阶段的网络类失败（批量退频道据此按失败结束，触发组合任务网络退避）。"""


def _is_network_error(exc: BaseException) -> bool:
    """是否网络类失败（超时/连接断开/代理僵死），与抽奖引擎判定口径一致。"""
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError, ConnectionError, OSError)):
        return True
    msg = str(exc)
    return "网络异常" in msg or ("网络请求" in msg and "超时" in msg)


CONFIG_NAME = "auto_leave_config.json"
LEAVE_TASKS_FILE = "webui_leave_tasks.json"

# 内置保护关键字：仅作为未配置页面级「默认保护关键字」时的兜底
UNSELECT_KEYWORDS = ("抽奖", "嫩妹社", "报告", "榜")

# 运行中任务的停止开关（跨浏览器标签页共享，供「停止所有任务」使用）
# {workdir|task_id|token -> stop_fn}
_ACTIVE_STOPS: Dict[str, Callable[[], None]] = {}


# 模块级页面日志缓冲：按 workdir 存储页面级退频道日志，
# 页面刷新后从这里回放历史日志，运行中任务也能继续往这里追加。
_LEAVE_GLOBAL_LOGS: Dict[str, List[str]] = {}
# 模块级活跃日志面板引用：按 workdir 存储当前页面的 LogPanel，
# 让后台运行的任务能把日志推送到最新页面（同时维护空态）。
_LEAVE_ACTIVE_LOG_AREA: Dict[str, "LogPanel"] = {}


def stop_all_leave_tasks(workdir) -> int:
    """请求停止当前工作目录下所有运行中的退频道任务，返回请求停止的数量。"""
    prefix = f"{Path(workdir).resolve()}|"
    count = 0
    for key, stop in list(_ACTIVE_STOPS.items()):
        if not key.startswith(prefix):
            continue
        try:
            stop()
            count += 1
        except Exception:
            logger.debug("停止退频道任务失败", exc_info=True)
    return count


def _to_days(value, default: float) -> float:
    """把天数阈值统一成非负浮点数；非法值回退到默认值。"""
    try:
        days = float(value)
    except (TypeError, ValueError):
        days = float(default)
    return max(0.0, days)


def _fmt_days(value) -> str:
    """天数显示：整数不带小数位，小数原样显示（1.5 -> "1.5"）。"""
    try:
        return f"{float(value):g}"
    except (TypeError, ValueError):
        return str(value)


def _as_utc(value: datetime) -> datetime:
    """把消息时间统一成 UTC

    Pyrogram 2.x 的 message.date 由 datetime.fromtimestamp(ts) 生成，
    是「本地时区」的 naive datetime；naive 用 astimezone 会按系统本地时区解释，
    正好对应其生成方式，aware datetime 也能直接转换。
    """
    return value.astimezone(timezone.utc)


def _config_path(workdir) -> Path:
    return Path(workdir) / CONFIG_NAME


def load_config(workdir) -> Dict:
    """读取自动退群配置，文件缺失或损坏时返回默认值"""
    defaults = {
        "session_dir": ".",
        "days": 7,
        "accounts": [],
        "include_groups": False,
        "skip_pinned": True,
        # 页面级「扫描跳过」配置：标题命中任一关键字的频道/群组直接跳过
        "skip_keywords": [],
        # 页面级「默认保护关键字」：新建任务与自动任务的保护字初始值，空表示用内置默认
        "default_keywords": [],
    }
    try:
        data = json.loads(_config_path(workdir).read_text(encoding="utf-8"))
        if isinstance(data, dict):
            defaults.update({k: v for k, v in data.items() if k in defaults})
    except Exception:
        logger.debug("读取自动退群配置文件失败，使用默认配置", exc_info=True)
    return defaults


def save_config(workdir, cfg: Dict) -> None:
    try:
        atomic_write_json(_config_path(workdir), cfg)
    except Exception:
        logger.debug("保存自动退群配置文件失败", exc_info=True)


def load_skip_keywords(workdir) -> List[str]:
    """读取页面级「扫描跳过」关键字（标题命中即跳过扫描结果）。"""
    return [
        str(kw).strip()
        for kw in (load_config(workdir).get("skip_keywords") or [])
        if str(kw).strip()
    ]


def load_default_keywords(workdir) -> List[str]:
    """读取页面级「默认保护关键字」，未配置时回落到内置默认值。"""
    kws = [
        str(kw).strip()
        for kw in (load_config(workdir).get("default_keywords") or [])
        if str(kw).strip()
    ]
    return kws or list(UNSELECT_KEYWORDS)


def _tasks_path(workdir) -> Path:
    return Path(workdir) / LEAVE_TASKS_FILE


def _scan_types_of(obj: Dict) -> str:
    """读取扫描范围；旧配置只有 include_groups 布尔时按其推导（True→both）"""
    st = str(obj.get("scan_types") or "")
    if st in ("channel", "group", "both"):
        return st
    return "both" if obj.get("include_groups") else "channel"


def load_leave_tasks(workdir) -> List[Dict] | None:
    """读取退频道任务列表；缺失时尝试从旧版单配置迁移出一条默认任务。

    文件不存在 → 走旧版迁移（正常路径）；存在但不可读/解析失败 → 返回 None，
    让调用侧提示「读取失败」而不是误认为没有任务。
    """
    try:
        data = json.loads(_tasks_path(workdir).read_text(encoding="utf-8"))
        if isinstance(data, list):
            tasks = [t for t in data if isinstance(t, dict) and t.get("id")]
            for t in tasks:
                t.setdefault("scan_types", _scan_types_of(t))
                t.setdefault("include_keywords", [])
            return tasks
    except FileNotFoundError:
        pass
    except Exception:
        logger.warning("读取退频道任务列表失败", exc_info=True)
        return None
    cfg = load_config(workdir)
    if cfg.get("accounts"):
        return [
            {
                "id": f"leave_{datetime.now():%Y%m%d%H%M%S}",
                "name": "默认退频道任务",
                "accounts": list(cfg.get("accounts") or []),
                # 注意不能用 `days or 7`：0 表示扫描全部，会被误转成 7
                "days": _to_days(cfg.get("days"), 7),
                "scan_types": _scan_types_of(cfg),
                "skip_pinned": bool(cfg.get("skip_pinned", True)),
                "keywords": load_default_keywords(workdir),
                "include_keywords": [],
                "auto_leave": False,
            }
        ]
    return []


def save_leave_tasks(workdir, tasks: List[Dict]) -> None:
    try:
        atomic_write_json(_tasks_path(workdir), tasks)
    except Exception:
        logger.debug("保存退频道任务列表失败", exc_info=True)
    # 本地写入后立即广播，界面靠订阅刷新，不再每 3 秒 stat + 读盘
    file_snapshot.set("leave_tasks", tasks)


# 频道/群组已满时自动创建的退频道任务：阈值 1 天、仅扫频道、未命中保护字自动退出
CHANNELS_FULL_DAYS = 1
_AUTO_TASK_ACTIVE_STATUSES = ("待执行", "排队等待账号空闲", "扫描中", "退出中")


def _patch_leave_task(workdir, task_id: str, **fields) -> Dict | None:
    """重新读取后更新单个任务，避免覆盖其他进程刚写入的字段。"""
    tasks = load_leave_tasks(workdir) or []
    task = next((t for t in tasks if t.get("id") == task_id), None)
    if task is None:
        return None
    task.update(fields)
    save_leave_tasks(workdir, tasks)
    return task


def create_auto_leave_task(
    workdir,
    account: str,
    days: float = CHANNELS_FULL_DAYS,
    detail: str = "",
    status: str = "待执行",
) -> Dict | None:
    """频道/群组已满时创建退频道任务。

    保护关键字取默认值（命中即保留待确认），未命中的频道自动退出；
    同一账号已有排队/运行中的自动任务时不重复创建。
    """
    account = str(account or "").strip()
    if not account:
        return None
    tasks = load_leave_tasks(workdir) or []
    for t in tasks:
        if t.get("trigger") != "channels_full":
            continue
        if account not in (t.get("accounts") or []):
            continue
        if str(t.get("status") or "") in _AUTO_TASK_ACTIVE_STATUSES:
            return None
    now = datetime.now()
    task = {
        "id": f"leave_{now:%Y%m%d%H%M%S%f}",
        "name": f"退频道任务 {now:%m-%d %H:%M}（频道已满）",
        "accounts": [account],
        "days": float(days),
        "scan_types": "channel",
        "skip_pinned": True,
        "keywords": load_default_keywords(workdir),
        "include_keywords": [],
        "auto_leave": True,
        "status": str(status or "待执行"),
        "trigger": "channels_full",
        "reason": str(detail or "")[:200],
        "start_time": "",
        "duration": "",
        "rows": [],
    }
    tasks.append(task)
    save_leave_tasks(workdir, tasks)
    return task


async def run_auto_leave_task(
    workdir,
    session_dir,
    task_id: str,
    wait_busy: Callable[[], bool] | None = None,
    log: Callable[[str], None] | None = None,
) -> None:
    """后台执行自动创建的退频道任务（不依赖界面，抽奖任务可直接调用）。"""
    log_fn = log or logger.info
    queued = False
    while wait_busy is not None and wait_busy():
        if not queued:
            log_fn(f"账号仍被抽奖任务占用，排队等待空闲后执行退频道（{task_id}）")
            queued = True
        patched = await asyncio.to_thread(
            _patch_leave_task, workdir, task_id, status="排队等待账号空闲"
        )
        if patched is None:
            return
        await asyncio.sleep(5)
    task = await asyncio.to_thread(_patch_leave_task, workdir, task_id)
    if task is None:
        return
    days = _to_days(task.get("days"), CHANNELS_FULL_DAYS)
    if days <= 0:
        # 自动任务必须带阈值，避免 0（扫描全部）导致全量退出
        days = float(CHANNELS_FULL_DAYS)
    path = Path(str(session_dir or ".")) if session_dir else Path(".")
    started = time.time()
    auto_left = 0
    rows: List[Dict] = []
    status = ""
    task = await asyncio.to_thread(
        _patch_leave_task,
        workdir,
        task_id,
        status="扫描中",
        start_time=f"{datetime.now():%Y-%m-%d %H:%M:%S}",
        duration="",
    )
    if task is None:
        return
    task_name = str(task.get("name") or task_id)
    skip_keywords = await asyncio.to_thread(load_skip_keywords, workdir)
    log_fn(
        f"[{task_name}] 启动：{', '.join(task.get('accounts') or [])}，"
        f"阈值 {_fmt_days(days)} 天"
    )
    stop_flag = {"stop": False}
    stop_key = f"{Path(workdir).resolve()}|{task_id}|auto"
    _ACTIVE_STOPS[stop_key] = lambda: stop_flag.__setitem__("stop", True)
    try:
        for account in list(task.get("accounts") or []):
            if stop_flag["stop"]:
                break
            found = await scan_stale_chats(
                account,
                path,
                days,
                _scan_types_of(task),
                bool(task.get("skip_pinned", True)),
                log_fn,
                skip_keywords=skip_keywords,
                workdir=workdir,
            )
            auto_rows = [r for r in found if not _kw_hit(task, r["title"])]
            kept = [r for r in found if _kw_hit(task, r["title"])]
            if auto_rows:
                await asyncio.to_thread(
                    _patch_leave_task,
                    workdir,
                    task_id,
                    status="退出中",
                    rows=rows + kept,
                )
                done = await _leave_rows(
                    account,
                    path,
                    auto_rows,
                    log_fn,
                    should_stop=lambda: stop_flag["stop"],
                    workdir=workdir,
                )
                auto_left += len(done)
            rows.extend(kept)
            log_fn(
                f"[{account}] 命中保护关键字 {len(kept)} 个（待手动确认），"
                f"未命中 {len(auto_rows)} 个自动退出"
            )
        status = (
            "已停止"
            if stop_flag["stop"]
            else f"完成：自动退出 {auto_left} 个，待确认 {len(rows)} 个"
        )
    except Exception as exc:
        status = f"异常：{exc}"
        log_fn(f"自动退频道任务运行异常: {exc}")
        logger.debug("自动退频道任务运行异常", exc_info=True)
    finally:
        _ACTIVE_STOPS.pop(stop_key, None)
        await asyncio.to_thread(
            _patch_leave_task,
            workdir,
            task_id,
            status=status,
            rows=[dict(r) for r in rows],
            duration=format_duration(time.time() - started),
        )
        log_fn(f"[{task_name}] {status}")


def _chat_type(chat) -> str:
    return str(getattr(chat, "type", "")).upper().replace("CHATTYPE.", "")


async def scan_stale_chats(
    account: str,
    session_dir: Path,
    days: float,
    scan_types: str = "both",
    skip_pinned: bool = True,
    log: Callable[[str], None] = None,
    skip_keywords: List[str] | None = None,
    workdir=None,
    raise_on_net_error: bool = False,
) -> List[Dict]:
    """扫描单个账号，返回超过 days 天不更新的对话列表（只读，不做任何退出）

    scan_types: 扫描范围——"channel" 仅频道 / "group" 仅群组 / "both" 频道+群组
    days: 不更新天数阈值（支持小数，如 0.5），0 表示不按天数过滤（扫描全部符合条件的对话）
    skip_keywords: 页面级跳过关键字，标题命中即直接跳过（不进入结果）
    workdir: 状态库目录（限流同步到账户页展示），不传则不记录
    raise_on_net_error: 扫描因网络异常中断时抛 ScanNetworkError（组合任务用，
        避免把网络失败的空扫描当成「没有需要退出的对话」成功结束）
    """
    scan_types = str(scan_types or "both")
    want_channel = scan_types in ("channel", "both")
    want_group = scan_types in ("group", "both")
    days = _to_days(days, 0)
    skip_keywords = [str(kw).strip() for kw in (skip_keywords or []) if str(kw).strip()]
    found: List[Dict] = []
    client = None
    net_error: BaseException | None = None
    try:
        client = get_client(account, workdir=str(session_dir))
        ok = await asyncio.wait_for(client.connect(), 30)
        if not ok:
            log(f"[{account}] 会话未授权，跳过")
            return found
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(days=days) if days > 0 else None
        scanned = 0
        # 逐项拉取套超时：代理僵死时明确失败，不永久挂起
        async for dialog in timeout_aiter(
            client.get_dialogs(), _NET_CALL_TIMEOUT, "get_dialogs"
        ):
            scanned += 1
            if scanned % 200 == 0:
                log(f"[{account}] 已扫描 {scanned} 个对话...")
            chat = dialog.chat
            ctype = _chat_type(chat)
            is_channel = ctype == "CHANNEL"
            is_group = ctype in ("GROUP", "SUPERGROUP")
            if not ((is_channel and want_channel) or (is_group and want_group)):
                continue
            title = getattr(chat, "title", None) or "N/A"
            if getattr(chat, "is_creator", False):
                continue  # 自己是创建者，绝不退出
            # 页面级跳过配置：标题命中即直接跳过，不进入扫描结果
            if skip_keywords and any(
                kw.lower() in str(title).lower() for kw in skip_keywords
            ):
                log(f"[{account}] 跳过指定频道/群组：{title}")
                continue
            if skip_pinned and getattr(dialog, "pinned_message", None) is not None:
                log(f"[{account}] 跳过置顶对话：{title}")
                continue
            top = dialog.top_message
            if top is None or getattr(top, "date", None) is None:
                log(f"[{account}] 无最新消息信息，跳过：{title}")
                continue
            top_date = _as_utc(top.date)
            if cutoff is None or top_date < cutoff:
                age_days = round(max(0.0, (now - top_date).total_seconds() / 86400), 1)
                found.append(
                    {
                        "key": f"{account}:{chat.id}",
                        "account": account,
                        "chat_id": chat.id,
                        "title": title,
                        "type": ctype,
                        "age_days": age_days,
                    }
                )
        stale_desc = (
            f"超过 {_fmt_days(days)} 天未更新" if days > 0 else "全部（未按天数过滤）"
        )
        log(f"[{account}] 扫描完成，共 {scanned} 个对话，{len(found)} 个{stale_desc}")
    except asyncio.TimeoutError as exc:
        net_error = exc
        log(f"[{account}] 连接超时（30s），跳过")
    except FloodWait as exc:
        wait = min(int(getattr(exc, "value", 0) or 60), 120)
        record_account_limit(
            workdir, account, "flood_wait", time.time() + wait, "扫描对话"
        )
        log(f"[{account}] 扫描触发限流（{wait}s）: {exc}")
    except Exception as exc:
        if _is_network_error(exc):
            net_error = exc
        log(f"[{account}] 扫描失败: {exc}")
    finally:
        if client is not None:
            await safe_disconnect(client)
    if raise_on_net_error and net_error is not None:
        raise ScanNetworkError(
            f"网络异常导致扫描未完成（账号：{account}）: {net_error}"
        ) from net_error
    return found


async def leave_one(
    client,
    chat_id,
    title: str,
    log: Callable[[str], None],
    account: str | None = None,
    workdir=None,
    kind: str | None = None,
) -> bool:
    """退出单个对话，处理 FloodWait（等待后重试一次）；单次调用限时网络超时

    account/workdir 用于把限流同步到状态库（账户页展示），不传则不记录；
    kind 为对话类型（channel/supergroup/group），传出且退出成功时把频道统计 -1。
    """

    async def _after_leave() -> None:
        """退出成功后同步频道统计：只把该账号对应计数 -1，不做全量扫描。"""
        if not (account and workdir and kind):
            return
        from tg_signer.webui.channel_stats import drop_joined_stats

        try:
            # 文件锁 + 读改写是同步 IO，放到线程里避免阻塞事件循环
            await asyncio.to_thread(drop_joined_stats, workdir, str(account), str(kind))
        except Exception:
            logger.debug("退出后更新频道统计失败", exc_info=True)

    for attempt in (1, 2):
        try:
            await asyncio.wait_for(client.leave_chat(chat_id), _NET_CALL_TIMEOUT)
            log(f"[已退出] {title} ({chat_id})")
            await _after_leave()
            return True
        except asyncio.TimeoutError:
            log(f"[失败] {title}: 网络超时（{_NET_CALL_TIMEOUT} 秒，网络异常）")
            return False
        except FloodWait as exc:
            wait = min(int(getattr(exc, "value", 0) or 60), 120)
            record_account_limit(
                workdir, account, "flood_wait", time.time() + wait, title
            )
            if attempt == 2:
                log(f"[失败] {title}: FloodWait 超时放弃")
                return False
            log(f"[限流] 等待 {wait}s 后重试：{title}")
            await asyncio.sleep(wait + 1)
        except RPCError as exc:
            log(f"[失败] {title}: {exc}")
            return False
    return False


async def _leave_rows(
    account: str,
    session_dir: Path,
    rows: List[Dict],
    log: Callable[[str], None],
    should_stop: Callable[[], bool] | None = None,
    workdir=None,
) -> set:
    """按账号并发退出给定对话（并发 8），返回成功退出的 key 集合"""
    done: set = set()
    if not rows:
        return done
    client = None
    try:
        client = get_client(account, workdir=str(session_dir))
        ok = await asyncio.wait_for(client.connect(), 30)
        if not ok:
            log(f"[{account}] 会话未授权，跳过 {len(rows)} 个")
            return done
        log(f"[{account}] 开始批量退出 {len(rows)} 个对话（并发 8）")
        done_lock = asyncio.Lock()
        sem = asyncio.Semaphore(8)

        async def _do_leave(row: Dict) -> None:  # noqa: B023
            if should_stop is not None and should_stop():
                return
            async with sem:  # noqa: B023
                success = await leave_one(
                    client,  # noqa: B023
                    row["chat_id"],
                    row["title"],
                    log,  # noqa: B023
                    account=account,  # noqa: B023
                    workdir=workdir,  # noqa: B023
                    kind=str(row.get("type") or ""),  # noqa: B023
                )
                if success:
                    async with done_lock:  # noqa: B023
                        done.add(row["key"])  # noqa: B023

        await asyncio.gather(*[_do_leave(row) for row in rows])
        log(f"[{account}] 批量退出完成：成功 {len(done)}/{len(rows)}")
    except asyncio.TimeoutError:
        log(f"[{account}] 连接超时（30s），跳过")
    except Exception as exc:
        log(f"[{account}] 退出失败: {exc}")
    finally:
        if client is not None:
            await safe_disconnect(client)
    return done


def _split_keywords(text: str) -> List[str]:
    return [
        kw.strip() for kw in (text or "").replace("，", ",").split(",") if kw.strip()
    ]


def _kw_hit(task: Dict, title: str) -> bool:
    return any(kw in str(title or "") for kw in (task.get("keywords") or []))


# 明细弹窗支持的对话类型：扫描结果里的 type 取自 Telethon 的 chat.type
CHAT_TYPE_LABELS = {
    "CHANNEL": "频道",
    "GROUP": "群组",
    "SUPERGROUP": "超级群组",
}


def chat_type_label(chat_type: str) -> str:
    """对话类型的展示名，未知类型原样返回。"""
    text = str(chat_type or "")
    return CHAT_TYPE_LABELS.get(text, text or "—")


def filter_detail_rows(
    rows: List[Dict],
    text: str = "",
    account: str = "",
    chat_type: str = "",
) -> List[Dict]:
    """明细弹窗的筛选：关键字模糊匹配频道名或账号名，并可限定账号与对话类型。

    关键字按空格分词，所有词都命中（不区分大小写）才保留，便于「关键词 + 账号」
    这类组合筛选；任一筛选项为空表示该项不过滤。
    """
    tokens = [tok for tok in str(text or "").lower().split() if tok]
    result: List[Dict] = []
    for row in rows:
        if account and str(row.get("account") or "") != account:
            continue
        if chat_type and str(row.get("type") or "") != chat_type:
            continue
        if tokens:
            haystack = f"{row.get('title') or ''} {row.get('account') or ''}".lower()
            if not all(tok in haystack for tok in tokens):
                continue
        result.append(row)
    return result


def auto_leave_block(workdir, default_session_dir: str = ".") -> Callable[[], None]:
    """构建「批量退频道」标签页内容，返回刷新函数以纳入全局刷新。"""
    session_dir = Path(default_session_dir or ".")
    wd_key = str(Path(workdir).resolve())
    tasks = load_leave_tasks(workdir)
    # 读取失败（None）与「没有任务」（[]）要区分：前者在列表位置提示并给重试
    load_failed = tasks is None
    tasks = tasks or []
    # 页面构建时读一次作为首份快照；之后外部变化由后台线程 stat 后订阅通知
    file_snapshot.register(
        "leave_tasks",
        _tasks_path(workdir),
        lambda: load_leave_tasks(workdir),
        initial=tasks,
    )
    if tasks:
        save_leave_tasks(workdir, tasks)  # 旧配置迁移后立即落盘

    # 每个任务（执行记录）的运行时状态：running/stop/rows/selected/status/auto_left
    # rows（命中/待确认频道）从任务记录恢复，任务完成后重新打开仍可见
    def _default_state(task: Dict) -> Dict:
        rows = [dict(r) for r in (task.get("rows") or []) if isinstance(r, dict)]
        return {
            "running": False,
            "stop": False,
            "rows": rows,
            # 未命中保护关键字的对话默认勾选，命中的保持不勾等手动确认
            "selected": {
                r["key"] for r in rows if not _kw_hit(task, str(r.get("title") or ""))
            },
            "status": str(task.get("status") or "—"),
            "auto_left": 0,
        }

    task_states: Dict[str, Dict] = {t["id"]: _default_state(t) for t in tasks}
    # 从模块级全局缓冲获取日志列表：页面刷新后可回放历史，
    # 运行中后台协程也能继续往这里追加。
    log_lines = _LEAVE_GLOBAL_LOGS.setdefault(wd_key, [])
    # 页面级持久弹窗的引用与状态（弹窗不在事件槽位里动态创建）
    detail_refs: Dict = {
        "task_id": None,
        "body": None,
        "topbar": None,
        "count": None,
        # 明细弹窗的筛选条件与对应控件（搜索框/账号/类型）
        "filters": {"text": "", "account": "", "type": ""},
        "search": None,
        "account_sel": None,
        "type_sel": None,
    }
    delete_state: Dict = {"task_id": None}
    cards_limit = {"n": 5}

    def log(msg: str) -> None:
        line = f"{datetime.now():%H:%M:%S} {msg}"
        log_lines.append(line)
        if len(log_lines) > 1000:
            del log_lines[:-1000]
        # 推送到当前活跃页面的日志面板（如果存在）；
        # 后台运行的任务在页面刷新后，会通过 _LEAVE_ACTIVE_LOG_AREA
        # 找到新页面的 LogPanel 继续推送。
        active_area = _LEAVE_ACTIVE_LOG_AREA.get(wd_key)
        if active_area is not None:
            try:
                active_area.push(line)
            except Exception:
                logger.debug("推送日志到界面日志区失败", exc_info=True)

    def _settings_btn_text() -> str:
        n = len(load_skip_keywords(workdir))
        return f"设置（跳过 {n}）" if n else "设置"

    def find_task(task_id: str) -> Dict | None:
        return next((t for t in tasks if t["id"] == task_id), None)

    def _seq_of(task_id: str) -> int:
        # 序号按创建顺序编号（最早的任务为 1，与发言任务一致）
        return next(
            (idx for idx, t in enumerate(tasks, start=1) if t["id"] == task_id), 0
        )

    async def run_task(task_id: str) -> None:
        task = find_task(task_id)
        st = task_states.get(task_id)
        if not task or not st or st["running"]:
            return
        accounts = list(task.get("accounts") or [])
        if not accounts:
            ui.notify("请先为该任务选择账号（删除后新建）", type="warning")
            return
        # 全局设置「账号被占用时直接报错」：账号与运行中任务重叠则拒绝启动
        try:
            task_service.TaskService.ensure_available(workdir, accounts)
        except task_service.AccountBusyError as exc:
            ui.notify(str(exc), type="warning")
            return
        st["running"] = True
        st["stop"] = False
        st["rows"].clear()
        st["selected"].clear()
        st["auto_left"] = 0
        st["status"] = "扫描中"
        st["start_ts"] = time.time()
        stop_key = f"{wd_key}|{task_id}|run|{id(st)}"
        _ACTIVE_STOPS[stop_key] = lambda: st.__setitem__("stop", True)
        task["start_time"] = f"{datetime.now():%Y-%m-%d %H:%M:%S}"
        task["duration"] = ""
        # 运行期间立即落盘状态：其他标签页/刷新后仍能看到「扫描中」而不是「—」
        _patch_leave_task(
            workdir,
            task_id,
            status=st["status"],
            start_time=task["start_time"],
            duration="",
        )
        render_list()
        days = _to_days(task.get("days"), 7)
        skip_keywords = load_skip_keywords(workdir)
        log(
            f"[{task['name']}] 启动：{len(accounts)} 个账号，"
            + (f"阈值 {_fmt_days(days)} 天" if days > 0 else "阈值 0 天（扫描全部）")
        )
        auto_leave_on = bool(task.get("auto_leave"))
        if auto_leave_on and days <= 0:
            # 不更新天数为 0（扫描全部对话）时不允许自动退出
            log(
                f"[{task['name']}] 不更新天数为 0（扫描全部），自动退出不可用，仅扫描记录"
            )
            auto_leave_on = False
        if auto_leave_on and _scan_types_of(task) != "channel":
            # 扫描范围包含群组时不允许自动退出（仅频道可自动退出）
            log(f"[{task['name']}] 扫描范围包含群组，自动退出不可用，仅扫描记录")
            auto_leave_on = False
        # 全局设置「同时扫描账号数」：限制同时扫描/退出的账号数，0=不限
        limit = load_account_parallel_limit(workdir)
        sem = asyncio.Semaphore(limit) if limit > 0 else None
        if sem is not None and len(accounts) > limit:
            log(
                f"[{task['name']}] 同时扫描账号上限 {limit}（全局设置），"
                f"其余 {len(accounts) - limit} 个账号排队"
            )
        state_lock = asyncio.Lock()
        # 跨任务账号排队：同一账号被其它任务占用时等待，状态显示「排队中」
        lease = task_service.TaskService.session(
            f"auto_leave|{task_id}|{id(st)}",
            str(task.get("name") or task_id),
            task_service.TaskService.TASK_LEAVE,
            workdir,
        )

        async def run_account(account: str) -> None:
            if st["stop"]:
                log(f"[{task['name']}] 已停止，跳过账号 {account}")
                return
            if sem is not None:
                await sem.acquire()
            acquired = False
            try:
                if st["stop"]:
                    log(f"[{task['name']}] 已停止，跳过账号 {account}")
                    return
                ok = await lease.wait(
                    account,
                    should_stop=lambda: bool(st["stop"]),
                    on_wait=lambda text: (
                        log(f"[{account}] {text}，等待账号空闲后扫描"),
                        st.__setitem__("status", text),
                        render_list(),
                    ),
                )
                if not ok:
                    log(f"[{task['name']}] 已停止，跳过账号 {account}")
                    return
                acquired = True
                if st["status"] != "扫描中":
                    st["status"] = "扫描中"
                    render_list()
                found = await scan_stale_chats(
                    account,
                    session_dir,
                    days,
                    _scan_types_of(task),
                    bool(task.get("skip_pinned", True)),
                    log,
                    skip_keywords=skip_keywords,
                    workdir=workdir,
                )
                inc_kws = [str(k) for k in (task.get("include_keywords") or []) if k]
                if inc_kws:
                    before = len(found)
                    found = [
                        r for r in found if any(k in str(r["title"]) for k in inc_kws)
                    ]
                    log(f"[{account}] 包含关键字过滤：{before} -> {len(found)} 个")
                if auto_leave_on:
                    auto_rows = [r for r in found if not _kw_hit(task, r["title"])]
                    if auto_rows:
                        done = await _leave_rows(
                            account,
                            session_dir,
                            auto_rows,
                            log,
                            should_stop=lambda: st["stop"],
                            workdir=workdir,
                        )
                        async with state_lock:
                            st["auto_left"] += len(done)
                    kept = [r for r in found if _kw_hit(task, r["title"])]
                    log(
                        f"[{account}] 命中保护关键字 {len(kept)} 个（待手动确认），"
                        f"未命中 {len(auto_rows)} 个自动退出"
                    )
                    async with state_lock:
                        st["rows"].extend(kept)
                else:
                    async with state_lock:
                        st["rows"].extend(found)
                        # 不自动退出时，未命中保护关键字的对话默认勾选，
                        # 命中关键字的不勾
                        st["selected"].update(
                            r["key"]
                            for r in found
                            if not _kw_hit(task, str(r.get("title") or ""))
                        )
                render_list()
            finally:
                if acquired:
                    lease.release([account])
                if sem is not None:
                    sem.release()

        try:
            await asyncio.gather(*(run_account(account) for account in accounts))
            if st["stop"]:
                st["status"] = "已停止"
            else:
                st["status"] = (
                    f"完成：自动退出 {st['auto_left']} 个，待确认 {len(st['rows'])} 个"
                )
            log(f"[{task['name']}] {st['status']}")
        except Exception as exc:
            st["status"] = f"异常：{exc}"
            log(f"[{task['name']}] 运行异常: {exc}")
            logger.debug("退频道任务运行异常", exc_info=True)
        finally:
            _ACTIVE_STOPS.pop(stop_key, None)
            st["running"] = False
            # 终态与命中频道写回记录并持久化，刷新页面后仍可见
            task["status"] = st["status"]
            task["rows"] = [dict(r) for r in st["rows"]]
            if st.get("start_ts"):
                task["duration"] = format_duration(time.time() - st["start_ts"])
            _patch_leave_task(
                workdir,
                task_id,
                status=task["status"],
                rows=task["rows"],
                duration=task["duration"],
            )
            render_list()

    def stop_task(task_id: str) -> None:
        st = task_states.get(task_id)
        if st:
            st["stop"] = True
        # 后台自动任务（抽奖触发）不在本页运行，按任务 id 前缀统一触发停止开关
        prefix = f"{wd_key}|{task_id}|"
        for key, stop in list(_ACTIVE_STOPS.items()):
            if not key.startswith(prefix):
                continue
            try:
                stop()
            except Exception:
                logger.debug("停止退频道任务失败", exc_info=True)

    async def leave_selected(task_id: str) -> None:
        task = find_task(task_id)
        st = task_states.get(task_id)
        if not task or not st or st["running"]:
            return
        selected = [r for r in st["rows"] if r["key"] in st["selected"]]
        if not selected:
            ui.notify("请先勾选要退出的对话", type="warning")
            return
        # 不需要二次确认：关闭明细弹窗后直接启动退出
        detail_dialog.close()
        st["running"] = True
        st["stop"] = False
        st["status"] = "退出中"
        stop_key = f"{wd_key}|{task_id}|leave|{id(st)}"
        _ACTIVE_STOPS[stop_key] = lambda: st.__setitem__("stop", True)
        # 运行期间立即落盘状态：其他标签页/刷新后仍能看到「退出中」
        _patch_leave_task(workdir, task_id, status=st["status"])
        ui.notify("退出流程已启动，可在任务列表查看进度", type="positive")
        render_list()
        done_keys: set = set()
        try:
            by_account: Dict[str, List[Dict]] = {}
            for row in selected:
                by_account.setdefault(row["account"], []).append(row)
            done_keys: set = set()
            for account, items in by_account.items():
                if st["stop"]:
                    break
                done_keys |= await _leave_rows(
                    account,
                    session_dir,
                    items,
                    log,
                    should_stop=lambda: st["stop"],
                    workdir=workdir,
                )
            if done_keys:
                st["rows"] = [r for r in st["rows"] if r["key"] not in done_keys]
                st["selected"].difference_update(done_keys)
            st["status"] = (
                "已停止" if st["stop"] else f"退出完成，剩余待确认 {len(st['rows'])} 个"
            )
        except Exception as exc:
            st["status"] = f"异常：{exc}"
            log(f"[{task['name']}] 退出异常: {exc}")
            logger.debug("退频道手动退出异常", exc_info=True)
        finally:
            _ACTIVE_STOPS.pop(stop_key, None)
            st["running"] = False
            task["status"] = st["status"]
            task["rows"] = [dict(r) for r in st["rows"]]
            _patch_leave_task(
                workdir, task_id, status=task["status"], rows=task["rows"]
            )
            _refresh_detail(task_id)
            render_list()

    def delete_task(task_id: str) -> None:
        task = find_task(task_id)
        st = task_states.get(task_id)
        if not task:
            return
        if st and _is_running_now(st):
            ui.notify("任务运行中，请先停止再删除", type="warning")
            return
        # 填充页面级持久确认弹窗（不在事件槽位里动态创建弹窗）
        delete_state["task_id"] = task_id
        delete_label.text = f"确认删除任务 #{_seq_of(task['id'])}？"
        delete_dialog.open()

    def _do_delete() -> None:
        tid = delete_state.get("task_id")
        task = find_task(tid) if tid else None
        delete_dialog.close()
        if not task:
            return
        seq = _seq_of(task["id"])
        tasks.remove(task)
        task_states.pop(task["id"], None)
        if detail_refs.get("task_id") == task["id"]:
            detail_refs.update({"task_id": None, "body": None})
        save_leave_tasks(workdir, tasks)
        log(f"已删除任务 #{seq}")
        render_list()

    def open_create_dialog(prefill: Dict | None = None) -> None:
        prefill = prefill or {}
        names = list_session_names(session_dir, workdir)
        # 填充页面级持久新建/复制弹窗（不在事件槽位里动态创建弹窗）
        create_title.text = "复制退频道任务" if prefill else "新建退频道任务"
        account_sel.options = with_select_all(build_account_options(session_dir, names))
        account_sel.value = [
            a for a in (prefill.get("accounts") or []) if a in names
        ] or None
        account_sel.update()
        d = prefill.get("days")
        days_input.value = float(d) if d is not None else 7
        scope_sel.value = _scan_types_of(prefill)
        sp.value = bool(prefill.get("skip_pinned", True))
        kw_input.value = ",".join(prefill.get("keywords") or []) or ",".join(
            load_default_keywords(workdir)
        )
        ik_input.value = ",".join(prefill.get("include_keywords") or [])
        auto_cb.value = bool(prefill.get("auto_leave"))
        _sync_auto_cb()
        create_dialog.open()

    async def _do_create() -> None:
        accounts = list(account_sel.value or [])
        if not accounts:
            ui.notify("请至少选择一个账号", type="warning")
            return
        scope = str(scope_sel.value or "both")
        d = days_input.value
        if d is None:
            # 留空不再静默回落到默认 7 天（否则会误按 7 天扫描/自动退出）
            ui.notify("请填写不更新天数阈值（0 表示扫描全部）", type="warning")
            return
        days = _to_days(d, 7)
        task = {
            "id": f"leave_{datetime.now():%Y%m%d%H%M%S%f}",
            "name": f"退频道任务 {datetime.now():%m-%d %H:%M}",
            "accounts": accounts,
            "days": days,
            "scan_types": scope,
            "skip_pinned": bool(sp.value),
            "keywords": _split_keywords(str(kw_input.value or "")),
            "include_keywords": _split_keywords(str(ik_input.value or "")),
            # 扫描范围包含群组、或天数为 0（扫描全部）时不允许自动退出
            "auto_leave": bool(auto_cb.value) and scope == "channel" and days > 0,
            "status": "—",
        }
        tasks.append(task)
        task_states[task["id"]] = _default_state(task)
        save_leave_tasks(workdir, tasks)
        create_dialog.close()
        render_list()
        # 每次执行都是一条新记录，创建后立即启动
        await run_task(task["id"])

    def _is_running_now(st: Dict) -> bool:
        """运行中判定：本页发起的任务看内存状态，后台自动任务看落盘状态。"""
        full = str(st.get("status") or "")
        return bool(st.get("running")) or full in _AUTO_TASK_ACTIVE_STATUSES

    def _short_status(st: Dict) -> str:
        full = str(st.get("status") or "—")
        if _is_running_now(st):
            return "运行中"
        if full.startswith("完成") or full.startswith("退出完成"):
            return "已完成"
        if full == "已停止":
            return "已停止"
        if full.startswith("异常"):
            return "失败"
        return "—"

    def _status_color(status: str) -> str:
        if status == "已完成":
            return "positive"
        if status == "失败":
            return "negative"
        if status == "运行中":
            return "info"
        return "grey-6"

    def _event_row(e) -> Dict | None:
        """从 Quasar 表格事件对象中取出行 dict（事件参数可能被包成 list）。"""
        row = getattr(e, "args", None)
        if isinstance(row, list) and row and isinstance(row[0], dict):
            row = row[0]
        return row if isinstance(row, dict) else None

    def _prefill_of(task: Dict) -> Dict:
        # 复制仅取配置，不带上次状态与命中频道
        return {k: v for k, v in task.items() if k not in ("status", "rows")}

    def _dup_by_id(task_id: str) -> None:
        task = find_task(task_id)
        if task:
            open_create_dialog(_prefill_of(task))

    # ---- 任务明细弹窗：展示命中/待确认频道，可勾选手动退出 ----

    def _current_detail_task() -> str | None:
        task_id = detail_refs.get("task_id")
        return str(task_id) if task_id else None

    def _filtered_rows(task_id: str) -> List[Dict]:
        sts = task_states.get(task_id) or {}
        filters = detail_refs.get("filters") or {}
        return filter_detail_rows(
            sts.get("rows") or [],
            str(filters.get("text") or ""),
            str(filters.get("account") or ""),
            str(filters.get("type") or ""),
        )

    def _sync_detail_count(task_id: str, visible: int | None = None) -> None:
        sts = task_states.get(task_id)
        cnt = detail_refs.get("count")
        if not sts or cnt is None:
            return
        total = len(sts["rows"])
        shown = len(_filtered_rows(task_id)) if visible is None else visible
        text = f"已选 {len(sts['selected'])}/{total}"
        if shown != total:
            text += f"　筛选后 {shown}"
        cnt.text = text

    def _detail_on_toggle(e, key: str, task_id: str) -> None:
        sts = task_states.get(task_id)
        if not sts:
            return
        if e.value:
            sts["selected"].add(key)
        else:
            sts["selected"].discard(key)
        _sync_detail_count(task_id)

    def _has_active_filters() -> bool:
        filters = detail_refs.get("filters") or {}
        return any(
            str(filters.get(k) or "").strip() for k in ("text", "account", "type")
        )

    def _detail_select(task_id: str, all_on: bool) -> None:
        sts = task_states.get(task_id)
        if not sts:
            return
        if all_on:
            visible = _filtered_rows(task_id)
            if _has_active_filters():
                # 筛选状态下全选=用筛选结果替换勾选，避免与隐藏项并集后被误退出
                if not visible:
                    ui.notify("当前筛选没有匹配项", type="info")
                    return
                sts["selected"] = {r["key"] for r in visible}
            else:
                sts["selected"].update(r["key"] for r in visible)
        else:
            # 全不选始终清空全部勾选，避免筛选状态下隐藏项被误退出
            sts["selected"].clear()
        render_detail_rows(task_id)

    def _detail_deselect_visible(task_id: str) -> None:
        """滤掉匹配：把当前筛选结果从勾选中剔除，其余勾选保持不变。"""
        sts = task_states.get(task_id)
        if not sts:
            return
        visible = _filtered_rows(task_id)
        if not visible:
            ui.notify("当前筛选没有匹配项", type="info")
            return
        sts["selected"].difference_update(r["key"] for r in visible)
        render_detail_rows(task_id)

    def _on_detail_filter_change() -> None:
        task_id = _current_detail_task()
        if not task_id:
            return
        search = detail_refs.get("search")
        account_sel = detail_refs.get("account_sel")
        type_sel = detail_refs.get("type_sel")
        detail_refs["filters"] = {
            "text": str(getattr(search, "value", "") or ""),
            "account": str(getattr(account_sel, "value", "") or ""),
            "type": str(getattr(type_sel, "value", "") or ""),
        }
        detail_refs["shown"] = 0
        render_detail_rows(task_id)

    def _reset_detail_filters(task_id: str) -> None:
        """打开弹窗时按任务重建筛选项并清空条件。"""
        sts = task_states.get(task_id) or {}
        rows = sts.get("rows") or []
        detail_refs["filters"] = {"text": "", "account": "", "type": ""}
        search = detail_refs.get("search")
        if search is not None:
            search.value = ""
            search.update()
        account_sel = detail_refs.get("account_sel")
        if account_sel is not None:
            accounts = sorted(
                {str(r.get("account") or "") for r in rows if r.get("account")}
            )
            account_sel.options = {"": "全部账号", **{a: a for a in accounts}}
            account_sel.value = ""
            account_sel.update()
        type_sel = detail_refs.get("type_sel")
        if type_sel is not None:
            types = {str(r.get("type") or "") for r in rows if r.get("type")}
            options = {"": "全部类型"}
            ordered_types = [t for t in CHAT_TYPE_LABELS if t in types]
            ordered_types += sorted(types - set(ordered_types))
            for chat_type in ordered_types:
                options[chat_type] = chat_type_label(chat_type)
            type_sel.options = options
            type_sel.value = ""
            type_sel.update()

    def _select_current(all_on: bool) -> None:
        task_id = _current_detail_task()
        if task_id:
            _detail_select(task_id, all_on)

    def _deselect_visible_current() -> None:
        task_id = _current_detail_task()
        if task_id:
            _detail_deselect_visible(task_id)

    async def _leave_current() -> None:
        task_id = _current_detail_task()
        if task_id:
            await leave_selected(task_id)

    # 明细分组懒加载：每批渲染的分组数，条目过多时分批渲染避免卡顿
    DETAIL_CHUNK = 30

    def _render_detail_group(st: Dict, task_id: str, group: List[Dict]) -> None:
        group.sort(key=lambda r: (-r["age_days"], str(r["account"])))
        head = group[0]
        group_keys = {r["key"] for r in group}
        group_days = max(r["age_days"] for r in group)
        all_on = group_keys <= st["selected"]

        def _toggle_group(e, keys=group_keys, t=task_id) -> None:
            sts = task_states.get(t)
            if not sts:
                return
            if e.value:
                sts["selected"].update(keys)
            else:
                sts["selected"].difference_update(keys)
            render_detail_rows(t)

        with ui.column().classes("w-full gap-1 p-2 rounded border"):
            with ui.row().classes("w-full items-center gap-2 no-wrap"):
                ui.checkbox(value=all_on, on_change=_toggle_group).props("dense")
                with ui.column().classes("gap-0 min-w-0"):
                    ui.label(str(head["title"])).classes("text-sm font-semibold").style(
                        "overflow-wrap: anywhere;"
                    )
                    ui.label(
                        f"{chat_type_label(head['type'])}　{len(group)} 个账号"
                        + (
                            ""
                            if len(group) == 1
                            else f"　最多 {_fmt_days(group_days)} 天未更新"
                        )
                    ).classes("text-xs text-gray-500")
            for row in group:
                key = row["key"]
                with ui.row().classes("w-full items-center gap-2 no-wrap pl-6"):
                    ui.checkbox(
                        value=key in st["selected"],
                        on_change=lambda e, k=key, t=task_id: _detail_on_toggle(
                            e, k, t
                        ),
                    ).props("dense")
                    ui.label(
                        f"{row['account']}（{_fmt_days(row['age_days'])}天未更新）"
                    ).classes("text-xs").style("overflow-wrap: anywhere;")

    def render_detail_rows(task_id: str, append: bool = False) -> None:
        body = detail_refs.get("body")
        if body is None:
            return
        st = task_states.get(task_id) or {"rows": [], "selected": set()}
        rows = st["rows"]
        visible_rows = _filtered_rows(task_id)
        # 按频道聚合（chat_id 跨账号相同），组间按未更新天数由大到小排序
        groups: Dict = {}
        for row in visible_rows:
            groups.setdefault(row.get("chat_id", row["key"]), []).append(row)
        ordered = sorted(
            groups.values(),
            key=lambda g: max(r["age_days"] for r in g),
            reverse=True,
        )

        if append:
            # 追加下一批前，移除上一批尾部的「加载更多」按钮与提示
            for ref_key in ("more", "tail"):
                old = detail_refs.pop(ref_key, None)
                if old is not None:
                    old.delete()
            start = detail_refs.get("shown") or 0
        else:
            body.clear()
            start = 0
            # 顶部操作条与筛选条件常驻，长列表滚动时始终吸顶
            topbar = detail_refs.get("topbar")
            if topbar is not None:
                topbar.set_visibility(bool(rows))
            if not rows:
                detail_refs["shown"] = 0
                with body:
                    ui.label("暂无待确认的频道").classes(
                        "text-sm text-gray-400 tgs-empty"
                    )
                return
            if not visible_rows:
                detail_refs["shown"] = 0
                _sync_detail_count(task_id, visible=0)
                with body:
                    ui.label("没有匹配的频道，试试调整搜索词或筛选条件").classes(
                        "text-sm text-gray-400 tgs-empty"
                    )
                return
            _sync_detail_count(task_id, visible=len(visible_rows))
            # 非追加渲染保留已展开的批次数，避免勾选分组后列表折叠回第一页
        if append:
            end = start + DETAIL_CHUNK
        else:
            end = detail_refs.get("shown") or DETAIL_CHUNK
        shown_end = min(end, len(ordered))
        detail_refs["shown"] = shown_end
        with body:
            for group in ordered[start:shown_end]:
                _render_detail_group(st, task_id, group)
            if shown_end < len(ordered):
                remaining = len(ordered) - shown_end
                detail_refs["more"] = ui.button(
                    f"加载更多（剩余 {remaining} 组）",
                    on_click=lambda t=task_id: render_detail_rows(t, append=True),
                ).props("flat dense full-width")
            else:
                detail_refs.pop("more", None)
            detail_refs["tail"] = ui.label("退出不可撤销，请仔细核对").classes(
                "text-xs text-gray-500"
            )

    def open_detail_dialog(task_id: str) -> None:
        task = find_task(task_id)
        if not task:
            return
        if task_id not in task_states:
            task_states[task_id] = _default_state(task)
        # 填充页面级持久明细弹窗（不在事件槽位里动态创建弹窗）
        detail_refs["task_id"] = task_id
        detail_refs["body"] = detail_body
        detail_refs["shown"] = 0  # 每次打开弹窗重置懒加载，从第一批开始渲染
        # 每次打开都按当前任务重建账号/类型筛选项，并清空上次的搜索条件
        _reset_detail_filters(task_id)
        detail_title.text = f"任务明细 — #{_seq_of(task['id'])}"
        render_detail_rows(task_id)
        detail_dialog.open()

    def _refresh_detail(task_id: str) -> None:
        if (
            detail_refs.get("task_id") == task_id
            and detail_refs.get("body") is not None
        ):
            try:
                render_detail_rows(task_id)
            except Exception:
                logger.debug("刷新任务明细弹窗失败", exc_info=True)

    # ---- 任务列表：桌面表格 + 移动端卡片双渲染 ----

    def render_mobile_cards(rows: List[Dict]) -> None:
        cards_container.clear()
        with cards_container:
            if load_failed:
                with ui.column().classes(
                    "w-full items-center justify-center gap-3 tgs-empty"
                ):
                    ui.label("退频道任务读取失败，请检查文件后重试").classes(
                        "text-sm text-gray-500"
                    )
                    ui.button("重新加载", icon="refresh", on_click=reload_page)
                return
            shown = rows[: cards_limit["n"]]
            if not shown:
                ui.label("暂无执行记录，点击「新建任务」开始").classes(
                    "text-sm text-gray-400 tgs-empty"
                )
            for row in shown:
                with ui.card().classes("w-full mobile-list-card border"):
                    with ui.row().classes(
                        "w-full items-center gap-2 no-wrap justify-between"
                    ):
                        with ui.row().classes("items-center gap-2 no-wrap min-w-0"):
                            ui.label(f"任务 #{row['seq']}").classes(
                                "text-base font-semibold"
                            )
                            if row.get("auto"):
                                ui.badge("自动").props("color=teal")
                        ui.badge(row["status"]).props(
                            f"color={_status_color(row['status'])}"
                        )
                    duration = row["duration"]
                    time_text = (
                        f"{row['start_time']}（耗时 {duration}）"
                        if duration and duration != "—"
                        else row["start_time"]
                    )
                    mobile_card_fields(
                        [
                            (
                                "账号",
                                row["accounts_summary"],
                                True,
                                True,
                                row["accounts_text"],
                            ),
                            ("执行时间", time_text, True),
                        ]
                    )
                    result_text = str(row["result"] or "")
                    if result_text.startswith("完成："):
                        result_text = result_text.removeprefix("完成：")
                    mobile_card_result(
                        "结果",
                        result_text,
                        runres=str(row["id"] or ""),
                    )
                    with ui.row().classes("w-full mobile-card-actions"):
                        ui.button(
                            "复制", on_click=lambda r=row: _dup_by_id(str(r["id"]))
                        ).props("flat dense color=primary")
                        ui.button(
                            "明细",
                            on_click=lambda r=row: open_detail_dialog(str(r["id"])),
                        ).props("flat dense color=grey-8")
                        if row["running"]:
                            ui.button(
                                "停止",
                                on_click=lambda r=row: stop_task(str(r["id"])),
                            ).props("flat dense color=negative")
                        else:
                            ui.button(
                                "启动",
                                on_click=lambda r=row: run_task(str(r["id"])),
                            ).props("flat dense color=primary")
                        ui.button(
                            "删除", on_click=lambda r=row: delete_task(str(r["id"]))
                        ).props("flat dense color=negative")
            if len(rows) > cards_limit["n"]:

                def _more() -> None:
                    cards_limit["n"] += 10
                    render_list()

                ui.button(f"展开更多（共 {len(rows)} 条）", on_click=_more).props(
                    "flat dense"
                ).classes("w-full")

    def render_list() -> None:
        # 最新执行的记录显示在最上方；序号按创建顺序编号（最早的任务为 1，与发言任务一致）
        rows = []
        for task in reversed(tasks):
            if task["id"] not in task_states:
                task_states[task["id"]] = _default_state(task)
            st = task_states[task["id"]]
            account_names = [str(a) for a in (task.get("accounts") or [])]
            # 移动端卡片单行省略：数量 + 前 3 项缩略，悬停/点击看全部
            acc_summary, acc_full = (
                list_field_summary(account_names)
                if account_names
                else ("未选择", "未选择")
            )
            rows.append(
                {
                    "id": task["id"],
                    "seq": _seq_of(task["id"]),
                    "start_time": str(task.get("start_time") or "") or "—",
                    "duration": (
                        format_duration(time.time() - st["start_ts"])
                        if st.get("running") and st.get("start_ts")
                        else (str(task.get("duration") or "") or "—")
                    ),
                    "accounts": "、".join(account_names) or "未选择",
                    "accounts_summary": acc_summary,
                    "accounts_text": acc_full,
                    "status": _short_status(st),
                    "result": str(st.get("status") or "—"),
                    "running": _is_running_now(st),
                    # 频道已满自动触发的任务，卡片/表格上标记「自动」
                    "auto": task.get("trigger") == "channels_full",
                }
            )
        leave_table.rows = rows
        leave_table.update()
        # 读取失败时隐藏空表，避免 Quasar 默认英文占位与错误提示并存
        leave_table.set_visibility(not load_failed)
        render_mobile_cards(rows)

    def _on_leave_dup(e) -> None:
        row = _event_row(e)
        if row and row.get("id"):
            _dup_by_id(str(row["id"]))

    def _on_leave_detail(e) -> None:
        row = _event_row(e)
        if row and row.get("id"):
            open_detail_dialog(str(row["id"]))

    async def _on_leave_start(e) -> None:
        row = _event_row(e)
        if row and row.get("id"):
            await run_task(str(row["id"]))

    def _on_leave_stop(e) -> None:
        row = _event_row(e)
        if row and row.get("id"):
            stop_task(str(row["id"]))

    def _on_leave_del(e) -> None:
        row = _event_row(e)
        if row and row.get("id"):
            delete_task(str(row["id"]))

    ui.label("扫描并退出长期无更新的频道/群组。").classes(
        "text-sm text-gray-500 tgs-tab-intro"
    )

    # 顶部操作行与其它 tab 统一：主操作在左，次要操作在右，整行两端对齐
    with ui.row().classes(
        "w-full items-center justify-between gap-2 flex-wrap tgs-tab-actions"
    ):
        ui.button("新建任务", icon="add", on_click=lambda: open_create_dialog())
        settings_btn = (
            ui.button(_settings_btn_text(), on_click=lambda: open_settings_dialog())
            .props("outline")
            .tooltip("页面级设置：默认保护关键字与扫描跳过")
        )

    leave_table = (
        ui.table(
            columns=[
                {
                    "name": "seq",
                    "label": "序号",
                    "field": "seq",
                    "align": "left",
                },
                {
                    "name": "start_time",
                    "label": "执行时间",
                    "field": "start_time",
                    "align": "left",
                },
                {
                    "name": "duration",
                    "label": "执行时长",
                    "field": "duration",
                    "align": "left",
                },
                {
                    "name": "accounts",
                    "label": "账号",
                    "field": "accounts",
                    "align": "left",
                    "style": "max-width: 180px;",
                },
                {
                    "name": "status",
                    "label": "状态",
                    "field": "status",
                    "align": "left",
                },
                {
                    "name": "result",
                    "label": "结果",
                    "field": "result",
                    "align": "left",
                    "style": "min-width: 280px;",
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
    # 状态列渲染为彩色徽章：已完成=绿、失败=红、运行中=蓝、其他=灰
    # 频道已满自动触发的任务额外带一个「自动」标记
    leave_table.add_slot(
        "body-cell-status",
        '<q-td :props="props">'
        "<q-badge :color=\"props.row.status === '已完成' ? 'positive' : "
        "props.row.status === '失败' ? 'negative' : "
        "props.row.status === '运行中' ? 'info' : 'grey-6'\">"
        "{{ props.row.status }}</q-badge>"
        '<q-badge v-if="props.row.auto" color="teal" class="q-ml-xs">自动</q-badge>'
        "</q-td>",
    )
    # 账号列限宽：超长账号列表单行省略号截断，悬停显示完整内容
    leave_table.add_slot(
        "body-cell-accounts",
        '<q-td :props="props" style="max-width: 180px;">'
        '<div class="ellipsis" style="max-width: 180px;" :title="props.row.accounts">'
        "{{ props.row.accounts }}</div></q-td>",
    )
    # 操作列：复制 / 明细（命中频道）/ 启动（未运行）/ 停止（运行中）/ 删除
    leave_table.add_slot(
        "body-cell-actions",
        '<q-td :props="props" class="col-actions">'
        '<q-btn flat dense color="primary" '
        'label="复制" @click="$parent.$emit(\'leaveDup\', props.row)" />'
        '<q-btn flat dense color="grey-8" '
        'label="明细" @click="$parent.$emit(\'leaveDetail\', props.row)" />'
        '<q-btn v-if="!props.row.running" flat dense color="primary" '
        'label="启动" @click="$parent.$emit(\'leaveStart\', props.row)" />'
        '<q-btn v-if="props.row.running" flat dense color="negative" '
        'label="停止" @click="$parent.$emit(\'leaveStop\', props.row)" />'
        '<q-btn flat dense color="negative" '
        'label="删除" @click="$parent.$emit(\'leaveDel\', props.row)" />'
        "</q-td>",
    )
    leave_table.on("leaveDup", _on_leave_dup)
    leave_table.on("leaveDetail", _on_leave_detail)
    leave_table.on("leaveStart", _on_leave_start)
    leave_table.on("leaveStop", _on_leave_stop)
    leave_table.on("leaveDel", _on_leave_del)
    # 移动端（<=640px）用纵向卡片列表替代横滑宽表，桌面端隐藏
    cards_container = ui.column().classes("w-full gap-2 tgs-mobile-cards mt-1")
    render_list()

    # ---- 页面级持久弹窗（统一在页面构建时创建，事件里只填充并打开，
    # 避免在表格单元格等事件槽位里动态创建弹窗导致 Quasar 渲染异常）----

    with (
        ui.dialog().props("transition-show=fade transition-hide=fade") as create_dialog,
        ui.card().classes("w-[520px] max-w-[96vw] max-h-[88vh] overflow-auto"),
    ):
        add_dialog_close_button(create_dialog)
        create_title = ui.label("新建退频道任务").classes("text-lg font-semibold")
        account_sel = ui.select(
            label="账号（可多选）", options=[], multiple=True, with_input=True
        ).classes("w-full")
        attach_select_all(account_sel)
        with ui.row().classes("w-full items-end flex-wrap gap-2"):
            days_input = ui.number(
                label="不更新天数阈值（天，可填小数；0=全部）",
                value=7,
                min=0,
                step=0.5,
            ).classes("w-56")
            scope_sel = ui.select(
                {"channel": "仅频道", "group": "仅群组", "both": "频道+群组"},
                value="both",
                label="扫描范围",
            ).classes("w-40")
            sp = ui.checkbox("跳过置顶", value=True)
        ui.label("0 = 扫描全部；天数可填小数（如 0.5）。").classes(
            "text-xs text-gray-500"
        )
        kw_input = ui.input(
            "保护关键字（逗号分隔）", value=",".join(load_default_keywords(workdir))
        ).classes("w-full")
        ik_input = ui.input(
            "包含关键字（逗号分隔，任一命中即算，留空不限制）", value=""
        ).classes("w-full")
        ui.label("多个关键字为或关系，仅命中项进入结果。").classes(
            "text-xs text-gray-500"
        )
        ui.label("未命中自动退出；命中项需手动勾选退出。").classes(
            "text-xs text-gray-500"
        )
        auto_cb = ui.checkbox("自动退出未命中关键字的频道")

        def _sync_auto_cb() -> None:
            # 扫描范围包含群组、或天数为 0（扫描全部）时自动退出不可选
            days_ok = (days_input.value or 0) > 0
            if str(scope_sel.value or "both") == "channel" and days_ok:
                auto_cb.enable()
            else:
                auto_cb.value = False
                auto_cb.disable()
                if not days_ok:
                    auto_cb.tooltip("不更新天数为 0（扫描全部）时不允许自动退出")
                else:
                    auto_cb.tooltip("扫描范围包含群组时不允许自动退出")

        scope_sel.on_value_change(lambda _e: _sync_auto_cb())
        days_input.on_value_change(lambda _e: _sync_auto_cb())
        _sync_auto_cb()
        # 只保留主操作：关闭走右上角 X，底部不再重复「取消」；底栏吸底保证长内容可见
        with ui.row().classes("w-full justify-end tgs-dialog-footer"):
            ui.button("启动执行", on_click=_do_create).props("color=primary")

    with (
        ui.dialog().props("transition-show=fade transition-hide=fade") as detail_dialog,
        ui.card().classes(
            "w-[560px] max-w-[96vw] max-h-[88vh] overflow-auto tgs-detail-card"
        ),
    ):
        add_dialog_close_button(detail_dialog)
        detail_title = ui.label("任务明细").classes(
            "text-lg font-semibold tgs-detail-title"
        )
        ui.label(
            "默认勾选未命中项；可模糊搜索/筛选后点「退出所选」立即执行。"
            "筛选状态下「全选」会清空其它勾选，只保留筛选结果。"
        ).classes("text-xs text-gray-500")
        with ui.expansion("退出规则", icon="help_outline").classes("w-full"):
            ui.label(
                "命中保护关键字的保持不勾；退出无需二次确认，不可撤销。"
                "明细已持久化，任务完成后重新打开仍可见。自己是创建者的对话不会被退出。"
            ).classes("text-xs text-gray-500")
        # 筛选与操作条常驻弹窗顶部：模糊搜索 + 账号/类型筛选 + 批量勾选
        detail_topbar = ui.column().classes("w-full gap-2 tgs-detail-topbar")
        detail_refs["topbar"] = detail_topbar
        with detail_topbar:
            with ui.row().classes(
                "w-full items-center gap-2 flex-wrap tgs-detail-filters"
            ):
                detail_search = (
                    ui.input(placeholder="模糊搜索频道名 / 账号名")
                    .props("dense clearable debounce=250")
                    .classes("flex-1 min-w-[150px]")
                )
                detail_account_sel = (
                    ui.select({"": "全部账号"}, value="")
                    .props("dense options-dense")
                    .classes("w-[120px] shrink-0")
                )
                detail_type_sel = (
                    ui.select({"": "全部类型"}, value="")
                    .props("dense options-dense")
                    .classes("w-[120px] shrink-0")
                )
            with ui.row().classes("w-full items-center gap-2 flex-wrap"):
                ui.button("全选", on_click=lambda: _select_current(True)).props(
                    "flat dense"
                ).tooltip("筛选状态下仅勾选当前筛选结果，并清空其它勾选")
                ui.button("全不选", on_click=lambda: _select_current(False)).props(
                    "flat dense"
                )
                ui.button("滤掉匹配", on_click=_deselect_visible_current).props(
                    "flat dense"
                ).tooltip("把当前筛选结果从已勾选中剔除，其余勾选保持不变")
                ui.button("退出所选", on_click=_leave_current).props(
                    "outline dense color=negative"
                )
                detail_refs["count"] = ui.label("").classes(
                    "text-xs text-gray-500 ml-auto"
                )
        detail_refs.update(
            {
                "search": detail_search,
                "account_sel": detail_account_sel,
                "type_sel": detail_type_sel,
            }
        )
        detail_search.on_value_change(lambda _e: _on_detail_filter_change())
        detail_account_sel.on_value_change(lambda _e: _on_detail_filter_change())
        detail_type_sel.on_value_change(lambda _e: _on_detail_filter_change())
        detail_body = ui.column().classes("w-full gap-2")

    with (
        ui.dialog().props("transition-show=fade transition-hide=fade") as delete_dialog,
        ui.card(),
    ):
        add_dialog_close_button(delete_dialog)
        delete_label = ui.label("确认删除任务？").classes("text-lg font-semibold")
        with ui.row().classes("w-full justify-end"):
            ui.button("取消", on_click=delete_dialog.close).props("flat")
            ui.button("删除", on_click=_do_delete).props("color=negative")

    # ---- 页面级设置：默认保护关键字 + 扫描跳过，对所有退频道任务生效 ----

    def open_settings_dialog() -> None:
        default_kw_input.value = ", ".join(load_default_keywords(workdir))
        skip_input.value = ", ".join(load_skip_keywords(workdir))
        default_kw_input.update()
        skip_input.update()
        settings_dialog.open()

    def _save_settings() -> None:
        default_kws = _split_keywords(
            str(default_kw_input.value or "").replace("\n", ",")
        )
        skip_kws = _split_keywords(str(skip_input.value or "").replace("\n", ","))
        cfg = load_config(workdir)
        cfg["default_keywords"] = default_kws
        cfg["skip_keywords"] = skip_kws
        save_config(workdir, cfg)
        settings_btn.text = _settings_btn_text()
        settings_btn.update()
        settings_dialog.close()
        log(
            "退频道设置已更新：默认保护关键字 "
            + (", ".join(default_kws) if default_kws else "（空，将回落内置默认）")
            + "；扫描跳过 "
            + (", ".join(skip_kws) if skip_kws else "（空）")
        )

    with (
        ui.dialog().props(
            "transition-show=fade transition-hide=fade"
        ) as settings_dialog,
        ui.card().classes("w-[520px] max-w-[96vw]"),
    ):
        add_dialog_close_button(settings_dialog)
        ui.label("退频道设置").classes("text-lg font-semibold")
        ui.label("新建/自动任务的初始保护字；留空用内置默认。").classes(
            "text-xs text-gray-500"
        )
        default_kw_input = (
            ui.textarea("默认保护关键字（逗号分隔）", value="")
            .classes("w-full")
            .props("outlined autogrow")
        )
        ui.label("命中即跳过（不展示、不退出），对所有任务生效。").classes(
            "text-xs text-gray-500 mt-2"
        )
        skip_input = (
            ui.textarea("跳过的频道/群组名称", value="")
            .classes("w-full")
            .props("outlined autogrow")
        )
        with ui.row().classes("w-full justify-end tgs-dialog-footer"):
            ui.button("取消", on_click=settings_dialog.close).props("flat")
            ui.button("保存", on_click=_save_settings).props("color=primary")

    def clear_log() -> None:
        log_lines.clear()

    def copy_log() -> None:
        copy_log_lines(log_lines)

    log_panel = LogPanel(
        "运行日志",
        max_lines=1000,
        height=320,
        empty_text="暂无运行日志，任务开始运行后会显示在这里",
        title_classes="font-semibold",
        row_classes="w-full items-center justify-between mt-2",
        on_copy=copy_log,
        on_clear=clear_log,
    )
    # 注册当前活跃日志区：后台运行的任务通过它推送到最新页面
    _LEAVE_ACTIVE_LOG_AREA[wd_key] = log_panel
    for line in log_lines:
        try:
            log_panel.push(line)
        except Exception:
            logger.debug("回放历史日志到界面日志区失败", exc_info=True)

    def refresh() -> None:
        render_list()

    # 订阅任务文件快照：抽奖任务因频道已满在后台自动创建/推进的任务也要显示在本页
    def _sync_from_snapshot() -> None:
        disk = file_snapshot.get("leave_tasks")
        if disk is None or disk is tasks:
            # 尚未加载/读取失败/本页自己写入时，保留当前内存列表
            return
        known = {t["id"]: t for t in tasks}
        changed = False
        for item in disk:
            tid = item["id"]
            local = known.get(tid)
            if local is None:
                tasks.append(item)
                task_states[tid] = _default_state(item)
                changed = True
                continue
            st = task_states.get(tid)
            if st is None or st.get("running"):
                continue  # 本页正在执行的任务以内存状态为准
            local.update(item)
            st["status"] = str(item.get("status") or "—")
            st["rows"] = [
                dict(r) for r in (item.get("rows") or []) if isinstance(r, dict)
            ]
            st["selected"] = {
                r["key"]
                for r in st["rows"]
                if not _kw_hit(local, str(r.get("title") or ""))
            }
            changed = True
        if changed:
            render_list()

    # 订阅在事件循环线程回调；快照线程只负责 stat/解析，页面不可见时也只是
    # 一次内存比较，不再在事件循环上做文件 IO
    ui.context.client.on_delete(
        file_snapshot.subscribe("leave_tasks", _sync_from_snapshot)
    )

    return refresh
