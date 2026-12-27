"""随机发言：选择多个账号，按固定间隔向指定群组随机发送语库中的消息。

语库来源：任务配置的临时语库（custom_phrases）非空时优先使用，否则使用内置 PHRASES。
"""

import asyncio
import json
import logging
import random
import re
import sqlite3
import time
from collections import deque
from datetime import datetime
from html import escape
from pathlib import Path
from typing import Callable, Deque, Dict, Iterable, List, Optional, Union

from nicegui import ui

from tg_signer.core import get_client, safe_disconnect
from tg_signer.locks import file_lock
from tg_signer.phrases import PHRASES, parse_custom_phrases, phrase_pool_label
from tg_signer.utils import atomic_write_json
from tg_signer.webui import state_cache, task_service
from tg_signer.webui.activity import (
    create_poll_task,
    is_client_alive,
    poll_delay,
    should_poll,
)
from tg_signer.webui.common import (
    add_dialog_close_button,
    attach_select_all,
    format_duration,
    list_field_summary,
    load_account_parallel_limit,
    mobile_card_fields,
    with_select_all,
)
from tg_signer.webui.components import LogPanel, copy_log_lines
from tg_signer.webui.data import (
    apply_account_order,
    load_disabled_accounts,
    load_user_infos,
)

logger = logging.getLogger(__name__)

# 跨浏览器刷新仍可控制的运行中引擎：{workdir|task_id -> engine}
_GLOBAL_ENGINES: Dict[str, "RandomChatEngine"] = {}
# 跨浏览器刷新保留的共用日志缓冲：{workdir -> [line, ...]}，页面通过定时器增量拉取
_GLOBAL_LOGS: Dict[str, List[str]] = {}
# 跨浏览器刷新可用的任务状态回调：{workdir|task_id -> set_status(bool)}
_GLOBAL_STATUS_CBS: Dict[str, Callable[[bool], None]] = {}

_TASKS_FILE = "random_chat_tasks.json"

# —— 备忘录表格（Excel 式）——
# 表头即字段名，列宽/行数据单独存在全局设置里，与上方备忘录输入框各存各的
_MEMO_SHEET_FIELD = "random_chat_memo_sheet"
_MEMO_SHEET_COLS = ("群组", "账号", "总数", "已发", "备注")
_MEMO_SHEET_WIDTHS = (86, 92, 72, 72, 120)
_MEMO_SHEET_MIN_W = 56
_MEMO_SHEET_MAX_W = 240
_MEMO_SHEET_DEFAULT_W = 96


def _clamp_sheet_width(value) -> int:
    """列宽限制在 56~240px：过窄读不出内容，过宽把其它列全推出屏幕。"""
    try:
        width = int(float(value))
    except (TypeError, ValueError):
        return _MEMO_SHEET_DEFAULT_W
    return max(_MEMO_SHEET_MIN_W, min(_MEMO_SHEET_MAX_W, width))


def empty_memo_sheet() -> Dict[str, list]:
    """默认表格：五个常用字段 + 4 行空白，打开即有可编辑骨架。"""
    return {
        "cols": [
            {"name": name, "w": _clamp_sheet_width(width)}
            for name, width in zip(_MEMO_SHEET_COLS, _MEMO_SHEET_WIDTHS, strict=True)
        ],
        "rows": [["" for _ in _MEMO_SHEET_COLS] for _ in range(4)],
    }


def normalize_memo_sheet(raw) -> Dict[str, list]:
    """兼容字符串/字典两种存储形态；数据损坏时回退到默认表格，不抛异常。"""
    data = raw
    if isinstance(raw, str) and raw.strip():
        try:
            data = json.loads(raw)
        except ValueError:
            data = None
    if not isinstance(data, dict):
        return empty_memo_sheet()
    cols: List[dict] = []
    for item in data.get("cols") or []:
        if isinstance(item, dict):
            name = str(item.get("name") or "").strip() or "新列"
            cols.append({"name": name[:20], "w": _clamp_sheet_width(item.get("w"))})
        elif isinstance(item, str):
            cols.append(
                {
                    "name": item.strip()[:20] or "新列",
                    "w": _MEMO_SHEET_DEFAULT_W,
                }
            )
    if not cols:
        cols = empty_memo_sheet()["cols"]
    width = len(cols)
    rows: List[List[str]] = []
    for row in data.get("rows") or []:
        cells = [str(cell) for cell in row] if isinstance(row, (list, tuple)) else []
        rows.append((cells + [""] * width)[:width])
    if not rows:
        rows = [["" for _ in range(width)]]
    return {"cols": cols, "rows": rows}


def load_memo_sheet(workdir) -> Dict[str, list]:
    try:
        raw = state_cache.get_setting(workdir, _MEMO_SHEET_FIELD, None)
    except Exception:
        logger.debug("读取备忘录表格失败", exc_info=True)
        return empty_memo_sheet()
    return normalize_memo_sheet(raw)


# 群组发言互斥锁：{(事件循环, chat_id) -> asyncio.Lock}。
# 开启全局设置「同一群组只允许一个账号发言」时，同一群组的账号按先后顺序
# 轮流执行整段发言循环；不同任务使用同一群组时同样排队等待。
_GROUP_LOCKS: Dict[tuple, asyncio.Lock] = {}


def _group_lock(chat_id) -> asyncio.Lock:
    """取（或创建）某个群组的发言互斥锁；按事件循环区分，避免跨循环复用。"""
    key = (id(asyncio.get_running_loop()), str(chat_id).strip().lower())
    lock = _GROUP_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _GROUP_LOCKS[key] = lock
    return lock


def load_random_chat_group_exclusive(workdir) -> bool:
    """全局设置「同一群组只允许一个账号发言」：默认关闭（允许多账号同时发言）。"""
    try:
        return bool(state_cache.get_setting(workdir, "random_chat_group_exclusive"))
    except Exception:
        return False


def save_random_chat_group_exclusive(workdir, val) -> None:
    """保存「同一群组只允许一个账号发言」，保留文件中其他键。"""
    state_cache.update_settings(workdir, random_chat_group_exclusive=bool(val))


async def stop_all_random_chat_tasks(workdir) -> int:
    """停止当前工作目录下所有运行中的随机发言任务，返回请求停止的数量。"""
    prefix = f"{Path(workdir).resolve()}|"
    count = 0
    for key, engine in list(_GLOBAL_ENGINES.items()):
        if not key.startswith(prefix) or engine is None or not engine.running:
            continue
        try:
            await engine.stop()
            count += 1
        except Exception:
            logger.debug("停止随机发言任务失败", exc_info=True)
    return count


def list_session_names(
    session_dir: Union[Path, str], workdir=None
) -> List[str]:  # tgs-io-allow: 一次性用户操作路径，单次毫秒级，非周期轮询
    """列出会话目录下所有 .session 文件对应的账号名（排除停用账户，按账户管理中拖动的顺序排列）"""
    base = Path(session_dir)
    if not base.is_dir():
        return []
    disabled = load_disabled_accounts(workdir)
    names = [p.stem for p in base.glob("*.session") if p.stem not in disabled]
    return apply_account_order(names, workdir)


def list_known_chats(workdir) -> Dict[str, str]:
    """汇总 users/*/latest_chats.json 中的群组聊天，返回 {显示名: chat_id}"""
    options: Dict[str, str] = {}
    for info in load_user_infos(workdir) or []:
        for chat in info.latest_chats or []:
            # type 可能是 "group"/"supergroup" 或枚举形式 "ChatType.GROUP" 等
            chat_type = str(chat.get("type") or "").lower()
            if not chat_type.endswith("group"):
                continue
            cid = chat.get("id")
            if cid is None:
                continue
            title = chat.get("title") or chat.get("first_name") or "N/A"
            options[f"{title} ({cid})"] = str(cid)
    return options


def chat_titles(workdir) -> Dict[str, str]:
    """汇总 users/*/latest_chats.json 中的群组聊天，返回 {chat_id: 群名}"""
    mapping: Dict[str, str] = {}
    for info in load_user_infos(workdir) or []:
        for chat in info.latest_chats or []:
            chat_type = str(chat.get("type") or "").lower()
            if not chat_type.endswith("group"):
                continue
            cid = chat.get("id")
            if cid is None:
                continue
            title = chat.get("title") or chat.get("first_name") or "N/A"
            mapping[str(cid)] = title
    return mapping


def recent_task_chat_ids(workdir, limit: Optional[int] = None) -> List[str]:
    """按任务创建时间由近及远返回 chat_id（去重，默认统计全部历史任务）。

    limit 为 None 表示不限条数；任务名即创建时的自增序号，数值越大越新，
    非数值任务名排在数值任务之后。同一群组被多个任务使用时只保留最近一次的位置。
    """
    store = load_task_store(workdir)
    tasks = store.get("tasks") if isinstance(store, dict) else None
    if not isinstance(tasks, dict):
        return []

    def _rank(item) -> tuple:
        name = str(item[0])
        try:
            return (0, -int(name))
        except (TypeError, ValueError):
            return (1, 0)

    seen = set()
    result: List[str] = []
    ordered = sorted(tasks.items(), key=_rank)
    if limit is not None:
        ordered = ordered[: max(0, int(limit))]
    for _name, cfg in ordered:
        if not isinstance(cfg, dict):
            continue
        raw = cfg.get("chat_id")
        if raw is None:
            continue
        cid = str(raw).strip()
        if not cid or cid in seen:
            continue
        seen.add(cid)
        result.append(cid)
    return result


# 账户授权状态懒检测缓存：{"<session_dir>|<account>": bool}
_AUTHZ_CACHE: Dict[str, bool] = {}
_AUTHZ_PENDING: set = set()
_AUTHZ_TASK: Dict[str, Optional[asyncio.Task]] = {"task": None}
# 检测失败（数据库被占用/网络异常）后的冷却：避免页面每次重连都重新探测，
# 反复拿被占用的 session 数据库去 open（等待写锁会把探测拖到分钟级）。
_AUTHZ_RETRY_AFTER: Dict[str, float] = {}
_AUTHZ_FAILURE_COOLDOWN = 60.0


async def _check_account_authorized(account: str, session_dir: Path) -> Optional[bool]:
    """连接一次判断会话授权状态。

    返回 True（已授权）/ False（连接成功但确认无 auth_key）；
    网络异常、超时、数据库占用等一律返回 None（不缓存，下次刷新重试）。
    """
    client = None
    try:
        # reuse=False：探测用私有客户端，不进全局缓存，避免与任务流程
        # 共用同一连接中的客户端产生并发 connect 竞态（closed database）
        client = get_client(account, workdir=str(session_dir), reuse=False)
        ok = await asyncio.wait_for(client.connect(), 15)
        return bool(ok)
    except Exception:
        return None
    finally:
        if client is not None:
            await safe_disconnect(client)


def authz_cached(session_dir: Path, account: str) -> Optional[bool]:
    """返回缓存的授权状态：True/False 已知，None 未检测"""
    return _AUTHZ_CACHE.get(f"{session_dir}|{account}")


def build_account_options(session_dir: Path, names: List[str]) -> Dict[str, str]:
    """把账号列表转成下拉选项。NiceGUI 字典选项格式为 {值: 显示名}，未授权的加文字标注"""
    opts: Dict[str, str] = {}
    for n in names:
        cached = authz_cached(session_dir, n)
        opts[n] = f"{n}（未授权）" if cached is False else n
    return opts


def schedule_auth_checks(
    session_dir: Path, names: List[str], on_done: Optional[Callable[[], None]] = None
) -> None:
    """后台逐个检测未缓存账户的授权状态，完成后回调 on_done 刷新标注"""
    session_key = str(session_dir)
    now = time.monotonic()
    todo = [
        n
        for n in names
        if f"{session_key}|{n}" not in _AUTHZ_CACHE
        and f"{session_key}|{n}" not in _AUTHZ_PENDING
        and _AUTHZ_RETRY_AFTER.get(f"{session_key}|{n}", 0.0) <= now
    ]

    async def _run() -> None:
        try:
            for n in todo:
                key = f"{session_key}|{n}"
                _AUTHZ_PENDING.add(key)
                try:
                    result = await _check_account_authorized(n, session_dir)
                    # None = 检测失败（网络/占用等），不缓存，冷却后再试
                    if result is not None:
                        _AUTHZ_CACHE[key] = result
                        _AUTHZ_RETRY_AFTER.pop(key, None)
                    else:
                        _AUTHZ_RETRY_AFTER[key] = (
                            time.monotonic() + _AUTHZ_FAILURE_COOLDOWN
                        )
                finally:
                    _AUTHZ_PENDING.discard(key)
        except Exception:
            logger.debug("后台账户授权检测任务执行失败", exc_info=True)
        finally:
            if on_done is not None:
                try:
                    on_done()
                except Exception:
                    logger.debug("授权检测完成回调执行失败", exc_info=True)

    if not todo:
        if on_done is not None:
            _AUTHZ_TASK["task"] = asyncio.create_task(_run())
        return
    _AUTHZ_TASK["task"] = asyncio.create_task(_run())


def _store_path(workdir) -> Path:
    return Path(workdir) / _TASKS_FILE


def load_task_store(workdir) -> dict:
    """读取持久化任务配置：{"seq": N, "tasks": {id: cfg}}"""
    path = _store_path(workdir)
    if not path.is_file():
        return {"seq": 1, "tasks": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {"seq": 1, "tasks": {}}
    if not isinstance(data, dict):
        return {"seq": 1, "tasks": {}}
    data.setdefault("seq", max((int(k) for k in data.get("tasks", {})), default=0) + 1)
    data.setdefault("tasks", {})
    return data


def save_task_store(
    workdir, store: dict
) -> None:  # tgs-io-allow: 一次性用户操作路径，单次毫秒级，非周期轮询
    atomic_write_json(_store_path(workdir), store)


def _runtime_int(value) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


# 运行态字段：只描述「上一次运行」的结果，不属于任务定义
_RUNTIME_KEYS = (
    "last_start_time",
    "last_duration",
    "last_outcome",
    "last_sent",
    "last_stop_reason",
)


def _merge_task_runtime(disk_cfg: dict, mem_cfg: dict) -> dict:
    """合并同一任务的运行态字段，避免旧页面快照覆盖较新的运行结果。

    每个浏览器会话各持一份内存快照，旧快照里的 last_sent/last_outcome 还
    停留在任务启动时的值（0 / 空），直接整条覆盖会把别的会话已经写好的
    「已发送条数 / 已完成 / 已停止」抹回 0。这里按启动时间判断新旧：磁盘更新
    时保留磁盘结果；同一次运行则取两者中更完整的一份。
    """
    disk_start = str(disk_cfg.get("last_start_time") or "")
    mem_start = str(mem_cfg.get("last_start_time") or "")
    if mem_start > disk_start:
        # 内存里是新一次运行（启动时已重置计数与结果），以内存为准
        return mem_cfg
    merged = dict(mem_cfg)
    if disk_start > mem_start:
        for key in _RUNTIME_KEYS:
            if key in disk_cfg:
                merged[key] = disk_cfg[key]
        return merged
    # 同一次运行：条数取大值，结束结果与时长优先取非空的一份
    merged["last_sent"] = max(
        _runtime_int(disk_cfg.get("last_sent")), _runtime_int(mem_cfg.get("last_sent"))
    )
    merged["last_duration"] = str(
        mem_cfg.get("last_duration") or disk_cfg.get("last_duration") or ""
    )
    merged["last_outcome"] = str(
        mem_cfg.get("last_outcome") or disk_cfg.get("last_outcome") or ""
    )
    merged["last_stop_reason"] = str(
        mem_cfg.get("last_stop_reason") or disk_cfg.get("last_stop_reason") or ""
    )
    return merged


def merge_task_store(
    workdir,
    tasks: Dict[str, dict],
    *,
    seq: int = 0,
    deleted: Iterable[str] = (),
) -> dict:
    """读-合并-写任务配置，避免旧页面快照覆盖其它会话新建的任务。

    每个浏览器会话各自持有一份内存快照，直接整文件覆盖写会把别的会话刚
    创建的任务抹掉（表现为正在运行的任务从列表里消失，任务结束后又被
    原会话写回来）。这里在跨进程文件锁内先读盘再合并：磁盘独有任务保留，
    内存任务按名字覆盖，显式删除的名字在本次写入中移除。
    """
    path = _store_path(workdir)
    with file_lock(path):
        disk = load_task_store(
            workdir
        )  # tgs-io-allow: 任务配置为小 JSON，临界区内单次毫秒级读
        merged = {
            str(k): v
            for k, v in (disk.get("tasks") or {}).items()
            if isinstance(v, dict)
        }
        for name in deleted:
            merged.pop(str(name), None)
        for name, cfg in tasks.items():
            key = str(name)
            existing = merged.get(key)
            if isinstance(existing, dict) and isinstance(cfg, dict):
                merged[key] = _merge_task_runtime(existing, cfg)
            else:
                merged[key] = cfg
        try:
            next_seq = max(int(disk.get("seq") or 1), int(seq or 1))
        except (TypeError, ValueError):
            next_seq = int(disk.get("seq") or 1)
        save_task_store(workdir, {"seq": next_seq, "tasks": merged})
    return {"seq": next_seq, "tasks": merged}


def parse_chat_id(raw) -> Optional[Union[int, str]]:
    text = (raw or "").strip()
    if not text:
        return None
    # 兼容最近聊天标签格式「名称 (id)」，直接提取 id
    m = re.search(r"\((-?\d+)\)\s*$", text)
    if m:
        return int(m.group(1))
    try:
        return int(text)
    except ValueError:
        return text


def is_db_locked_error(exc: BaseException) -> bool:
    """判断异常是否为 session 数据库被其他任务占用（sqlite database is locked）"""
    text = str(exc).lower()
    return "database is locked" in text or "database table is locked" in text


def session_db_locked(path: Path) -> bool:
    """连接超时后探测 session 数据库是否同时被其他连接写锁定。

    ResilientSQLiteStorage 打开数据库时会等 busy_timeout（30 秒），这段等待
    与网络超时一样会表现为 ``client.connect()`` 超时；探测一次写锁可以把
    「锁等待」和真正的「网络/代理异常」区分开。
    """
    if not path.is_file():
        return False
    conn = None
    try:
        conn = sqlite3.connect(str(path), timeout=0.3)
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("ROLLBACK")
        return False
    except sqlite3.Error:
        return True
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass


class RandomChatEngine:
    """后台随机发言任务：每个账号各自按间隔发送随机语料"""

    # 连接阶段的超时秒数：移动网络/代理冷启动以及 session 数据库锁等待都可能
    # 超过 30 秒，过紧会把锁等待误报成网络或代理异常
    CONNECT_TIMEOUT = 60

    # 连接超时后的重试次数与间隔：一次偶发超时不应直接结束整个任务
    CONNECT_RETRY_ATTEMPTS = 2
    CONNECT_RETRY_DELAY = 10

    # 任务运行硬上限（秒）：无论如何，任务运行达到该时长后自动终止
    MAX_RUNTIME_SECONDS = 20 * 60

    # 到点执行时发现 session 数据库被其他任务占用，延后该时长后重试
    LOCK_RETRY_SECONDS = 20 * 60

    # 数据库被占用时的最大重试次数，超过后结束任务
    LOCK_MAX_RETRIES = 3

    # 最近已抽到的条数：该窗口内的语料不再重复抽取（窗口跨账号共享）
    RECENT_WINDOW = 30

    # 每抽到多少条语料落盘一次：窗口在内存里推进，攒够一批再统一写回，
    # 避免每条消息都在事件循环上做一次「读整文件 → 改 → 写整文件」
    RECENT_FLUSH_EVERY = 10

    def __init__(self) -> None:
        self._task: Optional[asyncio.Task] = None
        self._stop: Optional[asyncio.Event] = None
        self._stopping: bool = False
        # 本次运行的任务配置副本：任务列表据此在配置被写丢时兜底展示
        self.task_cfg: Optional[Dict[str, object]] = None
        # 本轮运行截止时间（time.monotonic），每轮开始时重设
        self._deadline: float | None = None
        # 运行进度：{account: 本轮已发送条数}，供任务表格状态列展示
        self.progress: Dict[str, int] = {}
        self._total_accounts: int = 0
        self._total_count: int = 0
        # 第几轮 / 总轮数（重复执行：总轮数 = 重复次数 + 1）
        self._round: int = 0
        self._rounds: int = 1
        # 轮次等待截止时间（time.monotonic）；非 None 表示正在等待下一轮，
        # 此时所有客户端已断开，不占用 session 数据库
        self._next_round_at: Optional[float] = None
        # 启动前等待截止时间（time.monotonic）；非 None 表示任务尚未开始发送
        self._delay_until: Optional[float] = None
        # 数据库被占用后的重试等待截止时间（time.monotonic）
        self._lock_wait_until: Optional[float] = None
        # 累计已发送条数（跨轮次）
        self._total_sent: int = 0
        # 本次运行的共享状态：页面重连/换会话后仍能读到真实结果
        # （发起任务的页面会话可能已被重建，不能只依赖它内存里的配置）
        self.stop_requested: bool = False
        self.started_at: float = 0.0
        self.outcome: str = ""
        self.duration_text: str = ""
        # 提前结束原因：计划条数没发满就结束时汇总成一段说明，卡片点击查看
        self.end_reason: str = ""
        self._end_notes: List[str] = []
        self._send_failures: int = 0
        self._last_send_error: str = ""
        # 每条发送成功后的回调：调用方据此增量落盘已发送条数
        self._on_sent: Optional[Callable[[int], None]] = None
        # 本任务使用的语库：任务临时语库非空时用临时语库，否则用内置语库
        self.pool: List[str] = list(PHRASES)
        self.using_custom_pool: bool = False
        # 最近抽到的语料（按抽取顺序），窗口内的条目不再重复抽取
        self._recent: Deque[str] = deque(maxlen=self.RECENT_WINDOW)
        # 未落盘的抽取条数与落盘在途标记：攒够一批再统一写盘
        self._recent_dirty: int = 0
        self._recent_flushing: bool = False
        # 落盘位置与键：同一任务跨运行共享最近窗口；为空表示不落盘
        self._recent_path: Optional[Path] = None
        self._recent_key: Optional[str] = None
        # 全局设置「同时扫描账号数」：同时发言的账号上限，0=不限
        self._max_concurrent_accounts: int = 0
        # 全局设置「同一群组只允许一个账号发言」：开启后账号按顺序轮流发言
        self._group_exclusive: bool = False
        # 正在等待本群其它账号结束发言的账号名（供状态列展示）
        self._group_wait: Optional[str] = None
        # 跨任务账号队列（start() 时填充）
        self._lease: Optional[task_service.LeaseSession] = None
        self._queue_text = ""
        # 正在等待空闲的账号 -> 占用方描述：只等被占用的账号，其余账号先发
        self._waiting: Dict[str, str] = {}
        # 本轮是否已有账号拿到租约开始执行（区分整任务排队与部分账号运行中）
        self._round_started: bool = False

    def _pick_text(self) -> str:
        """从语库中抽取一条，避开最近 RECENT_WINDOW 次已抽到的条目

        只推进内存窗口，不做文件 IO：每条消息都读改写共享 JSON 会在事件
        循环上阻塞（手机上单次可达数秒，整页随之冻结），落盘交给
        :meth:`_flush_recent` 在后台线程按批完成。
        """
        recent = set(self._recent)
        candidates = [p for p in self.pool if p not in recent]
        if not candidates:
            # 语库不足窗口长度时退化为全库随机，避免无候选
            candidates = self.pool
        text = random.choice(candidates)
        self._recent.append(text)
        self._recent_dirty += 1
        if self._recent_dirty >= self.RECENT_FLUSH_EVERY:
            self._schedule_recent_flush()
        return text

    def _load_recent(
        self,
    ) -> List[str]:  # tgs-io-allow: 任务启动时读一次，调用方已放到线程执行
        """从落盘文件读取该任务的最近语料；文件缺失/损坏时返回空列表"""
        if self._recent_path is None or self._recent_key is None:
            return []
        try:
            data = json.loads(self._recent_path.read_text(encoding="utf-8"))
            values = data.get(self._recent_key) if isinstance(data, dict) else None
            if not isinstance(values, list):
                return []
            return [str(v) for v in values][-self.RECENT_WINDOW :]
        except FileNotFoundError:
            return []
        except Exception:
            logger.debug("读取随机发言近期语料失败", exc_info=True)
            return []

    def _save_recent(
        self,
    ) -> None:  # tgs-io-allow: 任务收尾/攒批时写一次，调用方已放到线程执行
        """把最近窗口写回落盘文件，保留其他任务的记录

        多个任务共用一个 JSON，读改写过程加跨进程文件锁，避免并发落盘时
        互相覆盖掉对方任务键。
        """
        if self._recent_path is None or self._recent_key is None:
            return
        values = list(self._recent)
        try:
            with file_lock(self._recent_path):
                data = {}
                try:
                    if self._recent_path.exists():
                        loaded = json.loads(
                            self._recent_path.read_text(encoding="utf-8")
                        )
                        if isinstance(loaded, dict):
                            data = loaded
                except Exception:
                    logger.debug("读取随机发言近期语料失败，将覆盖写入", exc_info=True)
                data[self._recent_key] = values
                atomic_write_json(self._recent_path, data)
        except Exception:
            logger.debug("保存随机发言近期语料失败", exc_info=True)

    async def _flush_recent(self) -> None:
        """把当前最近窗口写回磁盘；文件 IO 全部在后台线程完成。"""
        self._recent_dirty = 0
        try:
            if self._recent_path is not None and self._recent_key is not None:
                await asyncio.to_thread(self._save_recent)
        except Exception:
            logger.debug("后台落盘随机发言近期语料失败", exc_info=True)
        finally:
            self._recent_flushing = False
            # 落盘期间又抽到了新语料：补一次，保证收尾时窗口是最新的
            if self._recent_dirty:
                self._schedule_recent_flush()

    def _schedule_recent_flush(self) -> None:
        """调度一次后台落盘；已有落盘在途或没有落盘目标时直接跳过。"""
        if self._recent_flushing or self._recent_path is None:
            return
        self._recent_flushing = True
        try:
            asyncio.create_task(self._flush_recent())
        except RuntimeError:
            # 事件循环已关闭（进程退出阶段）：放弃这次落盘，不影响任务结果
            self._recent_flushing = False

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def sent_count(self) -> int:
        """本次运行已成功发送的条数：已完成轮次累计 + 当前轮已发。"""
        return self._total_sent + sum(self.progress.values())

    @property
    def planned_count(self) -> int:
        """本次计划发送的总条数（账号数 × 每账号条数 × 轮数）；0 表示不限条数。"""
        if self._total_count <= 0:
            return 0
        return self._total_count * max(1, self._total_accounts) * max(1, self._rounds)

    def _note_end(self, note: str) -> None:
        """记录一条提前结束的原因：去重并限量，避免多轮重复堆叠。"""
        if not note or note in self._end_notes or len(self._end_notes) >= 8:
            return
        self._end_notes.append(note)

    def _compose_end_reason(self) -> str:
        """汇总「没发满计划条数」的原因；发满或手动停止时返回空串。"""
        planned = self.planned_count
        sent = self.sent_count
        if not planned or sent >= planned or self.stop_requested:
            return ""
        lines = [f"计划 {planned} 条，实际发送 {sent} 条，提前结束。"]
        lines.extend(self._end_notes)
        if self._send_failures:
            detail = f"：{self._last_send_error}" if self._last_send_error else ""
            lines.append(f"发送失败 {self._send_failures} 次{detail}")
        if len(lines) == 1:
            lines.append("未记录到明确的中止原因，可查看共用日志确认")
        return "\n".join(lines)

    @property
    def queued(self) -> bool:
        """整任务还在等账号（尚无账号开始本轮发言），可直接停止并删除任务。"""
        return self.running and not self._round_started and bool(self._queue_text)

    def _set_queue_text(self, text: str, log: Callable[[str], None]) -> None:
        """记录排队状态；同一轮只提示一次，避免刷屏。"""
        if text == self._queue_text:
            return
        self._queue_text = text
        if text:
            tail = (
                "其余账号继续发言"
                if self._round_started
                else "账号空闲后自动开始本轮发言"
            )
            log(f"{datetime.now():%H:%M:%S} {text}，{tail}")

    def _refresh_queue_text(self, log: Callable[[str], None]) -> None:
        """按当前等待账号集合刷新排队提示文案。"""
        if not self._waiting:
            self._set_queue_text("", log)
            return
        if any(holder == "队列已满" for holder in self._waiting.values()):
            self._set_queue_text("排队中：等待账号空闲（队列已满）", log)
            return
        names = sorted(self._waiting)
        text = f"排队中：等待 {len(names)} 个账号空闲"
        holder = next((self._waiting[a] for a in names if self._waiting[a]), "")
        if holder:
            text += f"（{holder}）"
        self._set_queue_text(text, log)

    def _lease_session(self) -> task_service.LeaseSession:
        """取本轮的租约会话；未在 start() 中填充时按实例 id 兜底创建。"""
        if self._lease is None:
            self._lease = task_service.TaskService.session(
                f"random_chat|{id(self)}",
                "随机发言",
                task_service.TaskService.TASK_RANDOM_CHAT,
            )
        return self._lease

    async def _acquire_account(self, account: str, log: Callable[[str], None]) -> bool:
        """等待单个账号空闲并取得租约；停止或到达本轮截止时间返回 False。

        只等待被占用的账号，空闲账号由各自的协程立即取得租约开始发言，
        不再要求整轮账号同时空闲。
        """
        lease = self._lease_session()
        while True:
            if self._stop.is_set():
                lease.cancel_waiting(account)
                if self._waiting.pop(account, None) is not None:
                    self._refresh_queue_text(log)
                return False
            if self._deadline is not None and time.monotonic() >= self._deadline:
                self._stop.set()
                lease.cancel_waiting(account)
                if self._waiting.pop(account, None) is not None:
                    self._refresh_queue_text(log)
                log(
                    f"{datetime.now():%H:%M:%S} [超时] {account} 等待账号空闲达到 "
                    f"{self.MAX_RUNTIME_SECONDS // 60} 分钟上限，自动停止等待"
                )
                return False
            try:
                granted, _queued = lease.request([account])
            except task_service.QueueLimitError:
                # 队列条目已满：不登记等待，稍后重试，避免任务直接失败
                self._waiting[account] = "队列已满"
                self._refresh_queue_text(log)
                await asyncio.sleep(1.0)
                continue
            if granted or lease.poll(account):
                was_waiting = self._waiting.pop(account, None) is not None
                self._refresh_queue_text(log)
                if was_waiting:
                    log(
                        f"{datetime.now():%H:%M:%S} [开始] {account} 账号已空闲，加入本轮发言"
                    )
                return True
            holder = lease.blocked_by(account) or ""
            self._waiting[account] = holder
            self._refresh_queue_text(log)
            await asyncio.sleep(1.0)

    async def _wait_group_slot(
        self, lock: asyncio.Lock, account: str, log: Callable[[str], None]
    ) -> bool:
        """等待本群其它账号结束发言并取得发言槽位。

        返回 False 表示等待期间任务被停止（不持有槽位，无需释放）。
        """
        if not lock.locked():
            await lock.acquire()
            return True
        self._group_wait = account
        log(f"{datetime.now():%H:%M:%S} [等待] {account} 等待本群其它账号结束发言")
        acquire = asyncio.ensure_future(lock.acquire())
        stop = asyncio.ensure_future(self._stop.wait())
        done: set = set()
        try:
            done, _pending = await asyncio.wait(
                {acquire, stop}, return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            stop.cancel()
            if acquire not in done:
                acquire.cancel()
            self._group_wait = None
        if acquire in done:
            log(f"{datetime.now():%H:%M:%S} [开始] {account} 轮到本群发言")
            return True
        return False

    def progress_text(self) -> Optional[str]:
        """运行中返回带进度的状态文本（如 "运行中 (18/100)"），未运行返回 None

        状态文本必须以「运行中」或「排队中」开头：任务表格据此判断显示
        「停止」还是「启动」。
        """
        if not self.running:
            return None
        if self._stopping:
            return "停止中"
        if self._queue_text and not self._round_started:
            return f"排队中 ({self._queue_text})"
        if self._group_wait:
            detail = f"等待本群其它账号发言：{self._group_wait}"
        elif self._lock_wait_until is not None:
            remain = max(0, int(self._lock_wait_until - time.monotonic()))
            detail = f"数据库占用 剩{remain}s后重试"
        elif self._delay_until is not None:
            remain = max(0, int(self._delay_until - time.monotonic()))
            detail = f"启动前等待 剩{format_hms(remain)}"
        elif self._next_round_at is not None:
            remain = max(0, int(self._next_round_at - time.monotonic()))
            detail = f"等待第{self._round + 1}轮 剩{remain}s"
        else:
            sent = sum(self.progress.values())
            if self._rounds > 1:
                detail = f"第{self._round}/{self._rounds}轮 已发{sent}条"
            elif self._total_count and self._total_accounts:
                detail = f"{sent}/{self._total_count * self._total_accounts}"
            else:
                detail = f"已发{sent}条"
        if self._waiting and self._round_started:
            wait_note = f"等待 {len(self._waiting)} 个账号空闲"
            detail = f"{detail}，{wait_note}" if detail else wait_note
        return f"运行中 ({detail})" if detail else "运行中"

    async def start(
        self,
        accounts: List[str],
        chat_id: Union[int, str],
        interval: int,
        session_dir: Path,
        log: Callable[[str], None],
        delete_after: int = 20,
        total_count: int = 50,
        on_finish: Optional[Callable[[], None]] = None,
        repeat_count: int = 0,
        repeat_interval: int = 0,
        recent_path: Optional[Path] = None,
        recent_key: Optional[str] = None,
        max_concurrent_accounts: int = 0,
        max_queue_entries: int = 0,
        group_exclusive: bool = False,
        send_delay: int = 0,
        on_sent: Optional[Callable[[int], None]] = None,
        phrases: Optional[List[str]] = None,
    ) -> bool:
        if self.running:
            log("任务已在运行中")
            return False
        self.progress = {}
        self._stopping = False
        self.stop_requested = False
        self.started_at = time.time()
        self.outcome = ""
        self.duration_text = ""
        self.end_reason = ""
        self._end_notes = []
        self._send_failures = 0
        self._last_send_error = ""
        self._on_sent = on_sent
        self._total_accounts = len(accounts)
        self._total_count = total_count
        self._round = 0
        self._rounds = max(1, repeat_count + 1)
        self._next_round_at = None
        self._delay_until = None
        self._lock_wait_until = None
        self._total_sent = 0
        # 临时语库非空时只用任务语库，留空回退内置语库
        self.using_custom_pool = bool(phrases)
        self.pool = list(phrases) if phrases else list(PHRASES)
        # 最近窗口落盘：按任务键读写，任务重启后继续沿用
        self._recent_path = Path(recent_path) if recent_path else None
        self._recent_key = recent_key
        # 读盘放到线程：工作目录可能在慢速存储上，同步读会把事件循环整段
        # 冻住（进而触发 socket 心跳超时、页面重连重建）
        self._recent = deque(
            await asyncio.to_thread(self._load_recent), maxlen=self.RECENT_WINDOW
        )
        self._recent_dirty = 0
        self._recent_flushing = False
        # 截止时间按轮次在 _loop 内重设；这里先给首轮一个上限
        self._deadline = time.monotonic() + self.MAX_RUNTIME_SECONDS
        self._stop = asyncio.Event()
        self._max_concurrent_accounts = max(0, int(max_concurrent_accounts))
        self._group_exclusive = bool(group_exclusive)
        self._group_wait = None
        self._lease = task_service.TaskService.session(
            f"random_chat|{recent_key or id(self)}",
            str(recent_key or "随机发言"),
            task_service.TaskService.TASK_RANDOM_CHAT,
            queue_cap=max(0, int(max_queue_entries)),
        )
        self._queue_text = ""
        self._waiting = {}
        self._round_started = False
        self._task = asyncio.create_task(
            self._loop(
                accounts,
                chat_id,
                interval,
                session_dir,
                log,
                delete_after,
                total_count,
                repeat_count=max(0, repeat_count),
                repeat_interval=max(0, repeat_interval),
                send_delay=max(0, send_delay),
            )
        )
        if on_finish is not None:
            self._task.add_done_callback(lambda _t: on_finish())
        # 任务提前被取消/异常退出时也要归还账号租约，否则账号会一直被这个
        # 已结束的任务占用，其它任务的对应账号永远排队
        self._task.add_done_callback(lambda _t: self._lease_session().release_all())
        # 任务收尾（自然跑完/停止/异常退出）统一补一次落盘，因此运行期间
        # 只有「攒够一批」才会写盘
        self._task.add_done_callback(lambda _t: self._schedule_recent_flush())
        return True

    async def stop(self) -> None:
        """立即返回，不阻塞界面；发送循环可能在网络请求中卡住，由后台任务收尾"""
        self._stopping = True
        self.stop_requested = True
        if self._stop is not None:
            self._stop.set()
        task = self._task
        if task is None:
            return
        asyncio.create_task(self._finalize(task))

    async def _finalize(self, task: asyncio.Task) -> None:
        try:
            await task
        except Exception:
            logger.debug("等待随机发言任务收尾时任务异常退出", exc_info=True)
        if self._task is task:
            self._task = None

    async def _delete_later(
        self, message, delay, log, account, text, chat_label, undelivered
    ) -> None:
        """消息发出 delay 秒后撤回"""
        try:
            await asyncio.sleep(delay)
            await message.delete()
            undelivered.discard(message.id)
            log(f"{datetime.now():%H:%M:%S} [已删除] {account} -> {chat_label}: {text}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log(f"{datetime.now():%H:%M:%S} [删除失败] {account}: {exc}")

    async def _account_loop(
        self,
        client,
        account,
        chat_id,
        interval,
        log,
        delete_after,
        total_count,
        on_send_done: Optional[Callable[[], None]] = None,
    ) -> None:
        """单个账号的发送循环：每条间隔 interval + 随机 0~3 秒

        ``on_send_done`` 在停止发送时（延迟删除收尾之前）回调一次，
        群组互斥模式用它提前释放群组发言槽位。
        """
        pending_deletes: set = set()
        undelivered: set = set()
        sent = 0
        try:
            while not self._stop.is_set():
                if total_count and sent >= total_count:
                    break
                if self._deadline is not None and time.monotonic() >= self._deadline:
                    self._stop.set()
                    log(
                        f"{datetime.now():%H:%M:%S} [超时] {account} 任务运行达到 "
                        f"{self.MAX_RUNTIME_SECONDS // 60} 分钟上限，自动停止发送"
                    )
                    break
                text = self._pick_text()
                try:
                    # 限时 90 秒：代理僵死时不永久卡住发送循环（否则任务无法停止）
                    message = await asyncio.wait_for(
                        client.send_message(chat_id, text), 90
                    )
                    sent += 1
                    self.progress[account] = sent
                    if self._on_sent is not None:
                        # 通知调用方增量落盘：进程/页面意外中断也不会把已发送条数丢成 0
                        try:
                            self._on_sent(self.sent_count)
                        except Exception:
                            logger.debug("回调已发送条数失败", exc_info=True)
                    undelivered.add(message.id)
                    done = f"{sent}/{total_count}" if total_count else str(sent)
                    chat_title = getattr(getattr(message, "chat", None), "title", None)
                    target = chat_title or str(chat_id)
                    log(
                        f"{datetime.now():%H:%M:%S} [成功] {account}({done}) -> {target}: {text}"
                    )
                    if delete_after:
                        task = asyncio.create_task(
                            self._delete_later(
                                message,
                                delete_after,
                                log,
                                account,
                                text,
                                target,
                                undelivered,
                            )
                        )
                        pending_deletes.add(task)
                        task.add_done_callback(pending_deletes.discard)
                except Exception as exc:
                    self._send_failures += 1
                    self._last_send_error = f"{account}: {exc}"
                    log(f"{datetime.now():%H:%M:%S} [失败] {account}: {exc}")
                try:
                    await asyncio.wait_for(
                        self._stop.wait(),
                        timeout=interval + random.uniform(0, 3),
                    )
                except TimeoutError:
                    logger.debug("发送间隔轮询等待超时，继续下一轮发送", exc_info=True)
        finally:
            # 发送阶段已结束：提前释放群组发言槽位，让下一个账号/任务开始，
            # 不必等延迟删除收尾（删除只需原消息对象，不影响后续发言）
            if on_send_done is not None:
                try:
                    on_send_done()
                except Exception:
                    logger.debug("释放群组发言槽位失败", exc_info=True)
            # 停止发送后，已发出的消息不立即撤回，仍按设定的删除延迟依次自动删除
            if self._stop.is_set() and undelivered:
                if delete_after:
                    log(
                        f"{datetime.now():%H:%M:%S} [停止] {account} 停止发送，"
                        f"剩余 {len(undelivered)} 条将按 {delete_after}s 延迟自动删除"
                    )
                else:
                    log(
                        f"{datetime.now():%H:%M:%S} [停止] {account} 停止发送，"
                        f"已发送的 {len(undelivered)} 条不删除"
                    )
            if pending_deletes:
                # 等待延迟删除收尾，设上限避免网络异常时无限挂起
                try:
                    await asyncio.wait_for(
                        asyncio.gather(*pending_deletes, return_exceptions=True),
                        timeout=delete_after + 60,
                    )
                except asyncio.TimeoutError:
                    log(
                        f"{datetime.now():%H:%M:%S} [停止] {account} "
                        f"删除收尾超时，未确认删除的消息保留在群里可手动处理"
                    )

    async def _connect_all(
        self, accounts, session_dir, log
    ) -> tuple[Dict[str, object], List[str]]:
        """连接本轮的账号。

        返回 (可用客户端, 数据库被占用的账号列表)。被占用的账号不视为失败，
        调用方会延后重试；其余异常账号跳过并记录原因。

        连接超时会重试 ``CONNECT_RETRY_ATTEMPTS`` 次：session 数据库的
        ``busy_timeout`` 等待同样会表现为连接超时，一次偶发锁等待不应结束
        整个任务。超时日志会区分「锁等待」与「网络/代理异常」。
        """
        clients: Dict[str, object] = {}
        locked: List[str] = []
        for account in accounts:
            if self._stop.is_set():
                break
            for attempt in range(1, self.CONNECT_RETRY_ATTEMPTS + 1):
                client = None
                stage = "建立连接"
                started = time.monotonic()
                try:
                    client = get_client(account, workdir=str(session_dir))
                    is_authorized = await asyncio.wait_for(
                        client.connect(), timeout=self.CONNECT_TIMEOUT
                    )
                    if not is_authorized:
                        self._note_end(f"账号 {account} 会话未授权，已跳过")
                        log(f"「{account}」会话未授权，已跳过（请先用 CLI 登录该账号）")
                        await safe_disconnect(client)
                        break
                    if self._stop.is_set():
                        await safe_disconnect(client)
                        break
                    stage = "获取账号信息"
                    me = await asyncio.wait_for(
                        client.get_me(), timeout=self.CONNECT_TIMEOUT
                    )
                    nickname = getattr(me, "first_name", "") or ""
                    clients[account] = client
                    log(f"「{account}」已连接（{nickname}）")
                    break
                except asyncio.TimeoutError:
                    elapsed = time.monotonic() - started
                    if client is not None:
                        await safe_disconnect(client)
                    reason = await self._connect_timeout_reason(account, session_dir)
                    self._note_end(f"账号 {account} 连接超时（{reason}）")
                    log(
                        f"「{account}」连接超时（{stage}等待 {elapsed:.0f} 秒，"
                        f"{reason}，第 {attempt}/{self.CONNECT_RETRY_ATTEMPTS} 次）"
                    )
                    if attempt < self.CONNECT_RETRY_ATTEMPTS:
                        try:
                            await asyncio.wait_for(
                                self._stop.wait(), timeout=self.CONNECT_RETRY_DELAY
                            )
                            break
                        except TimeoutError:
                            pass
                except Exception as exc:
                    if client is not None:
                        await safe_disconnect(client)
                    if is_db_locked_error(exc):
                        locked.append(account)
                        log(f"「{account}」session 数据库被占用，稍后重试")
                    else:
                        self._note_end(f"账号 {account} 连接失败：{exc}")
                        log(f"「{account}」连接失败: {exc}")
                    break
        return clients, locked

    async def _connect_timeout_reason(self, account: str, session_dir: Path) -> str:
        """判断连接超时是否由 session 数据库被占用引起，供日志区分原因。"""
        db_path = Path(session_dir) / f"{account}.session"
        try:
            locked = await asyncio.to_thread(session_db_locked, db_path)
        except Exception:
            return "网络或代理异常"
        return "session 数据库被占用" if locked else "网络或代理异常"

    async def _wait_lock_retry(
        self, round_no: int, accounts: List[str], attempt: int, log
    ) -> bool:
        """数据库被占用：延后 LOCK_RETRY_SECONDS 重试本轮；返回 True 表示等待中被停止"""
        wait = max(0.05, float(self.LOCK_RETRY_SECONDS))
        self._lock_wait_until = time.monotonic() + wait
        try:
            log(
                f"{datetime.now():%H:%M:%S} 「{', '.join(accounts)}」数据库被其他任务占用，"
                f"第 {round_no} 轮延后 {format_wait(wait)} 后重试"
                f"（第 {attempt}/{self.LOCK_MAX_RETRIES} 次，期间不连接 Telegram）"
            )
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=wait)
                return True
            except TimeoutError:
                return False
        finally:
            self._lock_wait_until = None

    async def _wait_start_delay(self, delay: int, log) -> bool:
        """启动前等待：任务第一轮开始发送前等待 delay 秒；返回 True 表示等待中被停止。

        等待期间还没有连接任何账号，不占用 session 数据库与发言槽位。
        """
        log(
            f"{datetime.now():%H:%M:%S} 启动前等待 {format_hms(delay)}，等待结束后开始发送"
        )
        self._delay_until = time.monotonic() + delay
        try:
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=delay)
                return True
            except TimeoutError:
                return False
        finally:
            self._delay_until = None

    async def _wait_next_round(self, wait: int, round_no: int, log) -> bool:
        """等待下一轮（期间客户端已断开）；返回 True 表示等待中被停止"""
        if wait <= 0:
            return self._stop.is_set()
        self._next_round_at = time.monotonic() + wait
        try:
            log(
                f"{datetime.now():%H:%M:%S} 第 {round_no} 轮结束，已断开所有账号，"
                f"等待 {format_wait(wait)} 后开始第 {round_no + 1} 轮"
                f"（等待期间不占用 session 数据库）"
            )
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=wait)
                return True
            except TimeoutError:
                return False
        finally:
            self._next_round_at = None

    async def _loop(self, *args, **kwargs) -> None:
        """任务外层：跑完后统一汇总「提前结束原因」，供卡片点击查看。"""
        try:
            await self._run_rounds(*args, **kwargs)
        finally:
            self.end_reason = self._compose_end_reason()

    async def _run_rounds(
        self,
        accounts,
        chat_id,
        interval,
        session_dir,
        log,
        delete_after,
        total_count,
        repeat_count: int = 0,
        repeat_interval: int = 0,
        send_delay: int = 0,
    ) -> None:
        rounds = max(1, repeat_count + 1)
        self._rounds = rounds
        self._lease_session()
        count_label = f"每账号 {total_count} 条" if total_count else "不限条数"
        pool_label = (
            f"临时语库 {len(self.pool)} 条"
            if self.using_custom_pool
            else f"内置语库 {len(self.pool)} 条"
        )
        if rounds > 1:
            log(
                f"任务共 {rounds} 轮，每轮结束断开全部账号，"
                f"间隔 {format_wait(repeat_interval)} 后执行下一轮"
            )
        round_no = 1
        lock_retries = 0
        while round_no <= rounds:
            if self._stop.is_set():
                break
            self._round = round_no
            self.progress = {}
            # 启动前等待：只在第一轮开始前等一次，期间不连接账号
            if (
                round_no == 1
                and send_delay > 0
                and await self._wait_start_delay(send_delay, log)
            ):
                break
            # 每轮独立计算 20 分钟硬上限，轮次间隔与启动前等待都不计入其中
            self._deadline = time.monotonic() + self.MAX_RUNTIME_SECONDS
            # 跨任务账号排队：只等被占用的账号，空闲账号立即连接并开始发言
            self._waiting = {}
            self._round_started = False
            self._queue_text = ""
            if rounds > 1:
                log(f"—— 第 {round_no}/{rounds} 轮开始 ——")
            round_timed_out = False
            # 全局设置「同时扫描账号数」：限制本轮同时发言的账号数，0=不限
            limit = self._max_concurrent_accounts
            sem = asyncio.Semaphore(limit) if limit > 0 else None
            if sem is not None and len(accounts) > limit:
                log(
                    f"同时发言账号上限 {limit}（全局设置），"
                    f"其余 {len(accounts) - limit} 个账号排队等待空闲槽位"
                )
            # 全局设置「同一群组只允许一个账号发言」：同群账号轮流执行
            group_lock = _group_lock(chat_id) if self._group_exclusive else None
            if group_lock is not None and len(accounts) > 1:
                log(
                    "同一群组只允许一个账号发言（全局设置），"
                    f"{len(accounts)} 个账号按顺序轮流执行"
                )

            async def _account_send(account, client, on_done=None, _sem=sem) -> None:
                kwargs = {} if on_done is None else {"on_send_done": on_done}
                if _sem is None:
                    await self._account_loop(
                        client,
                        account,
                        chat_id,
                        interval,
                        log,
                        delete_after,
                        total_count,
                        **kwargs,
                    )
                else:
                    async with _sem:
                        await self._account_loop(
                            client,
                            account,
                            chat_id,
                            interval,
                            log,
                            delete_after,
                            total_count,
                            **kwargs,
                        )

            async def _run_account(account, client, _lock=group_lock) -> None:
                if _lock is None:
                    await _account_send(account, client)
                    return
                if not await self._wait_group_slot(_lock, account, log):
                    return
                released = False

                def _release() -> None:
                    nonlocal released
                    if released:
                        return
                    released = True
                    _lock.release()

                try:
                    await _account_send(account, client, on_done=_release)
                finally:
                    _release()

            connected_accounts: set = set()
            locked_accounts: List[str] = []
            start_logged = False

            async def _run_account_round(
                account, _locked=locked_accounts, _connected=connected_accounts
            ) -> None:
                nonlocal start_logged
                lease = self._lease_session()
                if not await self._acquire_account(account, log):
                    return
                self._round_started = True
                client = None
                try:
                    clients, locked = await self._connect_all(
                        [account], session_dir, log
                    )
                    if locked:
                        _locked.extend(locked)
                        return
                    client = clients.get(account)
                    if client is None:
                        return
                    _connected.add(account)
                    if not start_logged:
                        start_logged = True
                        log(
                            f"开始随机发言：{len(accounts)} 个账号 -> {chat_id}，"
                            f"每账号独立计时，间隔 {interval}~{interval + 3} 秒，"
                            f"{count_label}，使用{pool_label}"
                        )
                    await _run_account(account, client)
                finally:
                    if client is not None:
                        await safe_disconnect(client)
                    lease.release([account])
                    lease.cancel_waiting(account)

            try:
                # 硬性兜底：即使账号循环因网络异常卡住，到期也强制取消，保证任务不超过上限
                # 额外放宽 delete_after + 65，给停止后的延迟撤回收尾留足时间
                backstop = (
                    max(self._deadline - time.monotonic(), 0)
                    + interval
                    + 10
                    + delete_after
                    + 65
                )
                try:
                    await asyncio.wait_for(
                        asyncio.gather(
                            *[_run_account_round(account) for account in accounts]
                        ),
                        timeout=backstop,
                    )
                except asyncio.TimeoutError:
                    self._stop.set()
                    self._note_end("本轮发送卡顿触发硬性超时，已强制终止")
                    log(
                        f"{datetime.now():%H:%M:%S} [超时] 本轮达到 "
                        f"{self.MAX_RUNTIME_SECONDS // 60} 分钟硬性上限，已强制终止"
                    )
                if self._deadline is not None and time.monotonic() >= self._deadline:
                    round_timed_out = True
                    remain_rounds = max(0, rounds - round_no)
                    self._note_end(
                        f"第 {round_no}/{rounds} 轮达到单轮 "
                        f"{self.MAX_RUNTIME_SECONDS // 60} 分钟上限，自动停止发送"
                        + (f"，剩余 {remain_rounds} 轮未执行" if remain_rounds else "")
                    )
                    log(
                        f"{datetime.now():%H:%M:%S} [超时] 本轮运行达到 "
                        f"{self.MAX_RUNTIME_SECONDS // 60} 分钟上限，自动结束"
                    )
                elif total_count and not self._stop.is_set() and connected_accounts:
                    summary = ", ".join(
                        f"{a}:{total_count}" for a in sorted(connected_accounts)
                    )
                    log(f"每个账号均已发满 {total_count} 条（{summary}）")
            finally:
                # 本轮结束：兜底释放租约与等待条目（各账号协程已各自断开连接）
                self._total_sent += sum(self.progress.values())
                # 累加进累计值后清空本轮进度，避免 sent_count 重复计算同一轮
                self.progress = {}
                self._lease_session().release_all()
                self._waiting.clear()
                self._round_started = False
                self._queue_text = ""

            if not connected_accounts and locked_accounts:
                # 到点执行时数据库仍被占用：本轮不结束，延后重试（有次数上限）
                if lock_retries >= self.LOCK_MAX_RETRIES:
                    self._note_end(
                        f"session 数据库持续被其它任务占用，"
                        f"重试 {lock_retries} 次后结束"
                    )
                    log(
                        f"「{', '.join(locked_accounts)}」数据库持续被占用，"
                        f"已重试 {lock_retries} 次，任务结束"
                    )
                    return
                lock_retries += 1
                if await self._wait_lock_retry(
                    round_no, locked_accounts, lock_retries, log
                ):
                    break
                continue
            if not connected_accounts:
                if self._stop.is_set():
                    log("随机发言已停止")
                    return
                self._note_end("没有可用账号（会话未授权或连接失败），任务结束")
                log("没有可用账号，任务结束")
                return
            lock_retries = 0
            if locked_accounts:
                log(
                    f"「{', '.join(locked_accounts)}」数据库被占用，"
                    f"本轮暂不参与，下一轮再试"
                )
            if round_timed_out or self._stop.is_set():
                break
            round_no += 1
            if round_no <= rounds:
                if await self._wait_next_round(repeat_interval, round_no - 1, log):
                    break
        if self._stop.is_set():
            log("随机发言已停止")
        else:
            summary = f"，累计发送 {self._total_sent} 条" if rounds > 1 else ""
            log(f"随机发言任务完成{summary}")


def format_wait(seconds: int) -> str:
    """把秒数转换成便于阅读的等待时长（如 30秒 / 15分钟 / 2小时）"""
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}秒"
    if seconds < 3600:
        return f"{seconds // 60}分钟"
    hours, remain = divmod(seconds, 3600)
    return f"{hours}小时{remain // 60}分钟" if remain >= 60 else f"{hours}小时"


def format_hms(seconds: int) -> str:
    """把秒数转换成「时/分/秒」，用于启动前等待；整分钟时不显示秒"""
    seconds = max(0, int(seconds))
    hours, remain = divmod(seconds, 3600)
    minutes, secs = divmod(remain, 60)
    if not secs:
        return f"{hours}时{minutes}分"
    return f"{hours}时{minutes}分{secs}秒"


def random_chat_block(workdir, default_session_dir: str = ".") -> Callable[[], None]:
    """构建“随机发言”标签页内容，返回刷新函数以纳入全局刷新。"""
    wd_key = str(Path(workdir).resolve())
    store = load_task_store(workdir)
    tasks: Dict[str, dict] = dict(store["tasks"])
    # 修复历史 bug：账号值曾被写入「⚠️未授权」标签后缀，加载时统一清理
    for cfg in tasks.values():
        if isinstance(cfg.get("accounts"), list):
            cleaned = [str(a).replace(" ⚠️未授权", "") for a in cfg["accounts"]]
            if cleaned != cfg["accounts"]:
                cfg["accounts"] = cleaned
        # 旧任务没有重复字段：默认只执行一次
        cfg.setdefault("repeat_count", 0)
        cfg.setdefault("repeat_interval", 0)
        # 旧任务没有启动前等待：默认 0（立即开始）
        cfg.setdefault("send_delay", 0)
        # 旧任务没有临时语库：默认空列表（使用内置语库）
        cfg.setdefault("custom_phrases", [])
    store["tasks"] = {
        name: {k: v for k, v in cfg.items() if not k.startswith("_")}
        for name, cfg in tasks.items()
    }
    save_task_store(workdir, store)
    chat_options_map: Dict[str, str] = {}
    chat_title_map: Dict[str, str] = {}
    # 当前渲染的任务表格引用，供轮询循环更新进度状态列
    table_ref: Dict[str, object] = {"table": None}
    # 移动端卡片状态徽章 / 细节引用：轮询循环据此刷新运行中进度，
    # 避免启动后卡片只显示「运行中」、进度细节滞后到下次整页重绘
    card_badges: Dict[str, object] = {}
    card_details: Dict[str, object] = {}
    # 本会话显式删除的任务名：持久化时从磁盘配置里移除，
    # 否则合并写入会把它们保留下来
    deleted_names: set[str] = set()

    def _persist() -> None:
        clean = {}
        for name, cfg in tasks.items():
            clean[name] = {
                "accounts": list(cfg["accounts"]),
                "chat_id": cfg["chat_id"],
                "interval": cfg["interval"],
                "delete_after": cfg["delete_after"],
                "total_count": cfg["total_count"],
                "repeat_count": int(cfg.get("repeat_count") or 0),
                "repeat_interval": int(cfg.get("repeat_interval") or 0),
                "send_delay": max(0, int(cfg.get("send_delay") or 0)),
                "session_dir": str(cfg["session_dir"]),
                # 临时语库：空列表 = 发送时使用内置语库
                "custom_phrases": [
                    str(p).strip()
                    for p in (cfg.get("custom_phrases") or [])
                    if str(p).strip()
                ],
                # 上次执行的开始时间与时长（运行结束或停止时写入时长）
                "last_start_time": str(cfg.get("last_start_time") or ""),
                "last_duration": str(cfg.get("last_duration") or ""),
                # 上次运行结果：已完成（自然跑完）/ 已停止（手动或超时停止）
                "last_outcome": str(cfg.get("last_outcome") or ""),
                # 上次运行已成功发送的条数（卡片「已发送」在结束后取值）
                "last_sent": max(0, int(cfg.get("last_sent") or 0)),
                # 上次运行没发满计划条数时的提前结束原因（卡片点击查看）
                "last_stop_reason": str(cfg.get("last_stop_reason") or ""),
            }
        saved = merge_task_store(
            workdir,
            clean,
            seq=int(store.get("seq") or 0),
            deleted=deleted_names,
        )
        deleted_names.clear()
        store["seq"] = saved["seq"]
        store["tasks"] = saved["tasks"]

    def engine_key(name: str) -> str:
        return f"{wd_key}|{name}"

    def get_engine(name: str) -> Optional[RandomChatEngine]:
        return _GLOBAL_ENGINES.get(engine_key(name))

    def ensure_engine(name: str) -> RandomChatEngine:
        engine = get_engine(name)
        if engine is None:
            engine = RandomChatEngine()
            _GLOBAL_ENGINES[engine_key(name)] = engine
        return engine

    def _sync_tasks_from_disk() -> bool:
        """把其它会话新建的任务并入当前页面，返回是否有新任务需要重绘。

        任务列表只在页面构建时读盘：别的标签页/刷新前的旧会话新建的任务，
        以及这类任务启动后正在运行的条目，都不会自动出现在列表里。
        这里按名字做增量合并（已有的内存配置不覆盖，避免丢掉运行态字段）。
        """
        disk = load_task_store(workdir)  # tgs-io-allow: 小 JSON，每 2s 轮询一次
        disk_tasks = disk.get("tasks") if isinstance(disk, dict) else None
        if not isinstance(disk_tasks, dict):
            return False
        added = False
        for raw_name, cfg in disk_tasks.items():
            name = str(raw_name)
            if name in tasks or not isinstance(cfg, dict):
                continue
            merged = dict(cfg)
            merged.setdefault("repeat_count", 0)
            merged.setdefault("repeat_interval", 0)
            merged.setdefault("send_delay", 0)
            merged.setdefault("custom_phrases", [])
            tasks[name] = merged
            ensure_engine(name)
            added = True
        try:
            if int(disk.get("seq") or 0) > int(store.get("seq") or 0):
                store["seq"] = int(disk["seq"])
        except (TypeError, ValueError):
            pass
        # 兜底：运行中的任务即使配置被别的会话写丢，也从运行中的引擎恢复
        prefix = f"{wd_key}|"
        for key, engine in list(_GLOBAL_ENGINES.items()):
            if not key.startswith(prefix):
                continue
            name = key[len(prefix) :]
            meta = getattr(engine, "task_cfg", None)
            if name in tasks or not engine.running or not isinstance(meta, dict):
                continue
            tasks[name] = dict(meta)
            added = True
        if added:
            # 把恢复出来的运行中任务写回配置，避免下次刷新页面又消失
            _persist()
        return added

    def chat_display(cid) -> str:
        return chat_title_map.get(str(cid), str(cid))

    def make_log(name: str) -> Callable[[str], None]:
        def _log(msg: str) -> None:
            buf = _GLOBAL_LOGS.setdefault(wd_key, [])
            buf.append(f"[#{name}] {msg}")
            if len(buf) > 1000:
                del buf[:-1000]

        return _log

    def _set_account_options() -> None:
        session_dir = Path(default_session_dir or ".")
        names = list_session_names(session_dir, workdir)
        account_select.options = with_select_all(
            build_account_options(session_dir, names)
        )
        account_select.update()

    def refresh_options() -> None:
        session_dir = Path(default_session_dir or ".")
        _set_account_options()
        names = list_session_names(session_dir, workdir)
        # 后台懒检测未授权账户，完成后刷新 ⚠️ 标注
        schedule_auth_checks(session_dir, names, on_done=_set_account_options)
        chat_options_map.clear()
        # 目标群组选项按全部历史任务的由近及远置顶：先把历史任务用过的群组
        # （含已不在最近聊天缓存里的）排在最前，其余最近聊天保持原有顺序
        recent_ids = recent_task_chat_ids(workdir)
        known = list_known_chats(workdir)
        known_labels = {str(cid): label for label, cid in known.items()}
        ordered_ids: List[str] = []
        seen_ids = set()
        for cid in recent_ids:
            if cid not in seen_ids:
                seen_ids.add(cid)
                ordered_ids.append(cid)
        for cid in known_labels:
            if cid not in seen_ids:
                seen_ids.add(cid)
                ordered_ids.append(cid)
        for cid in ordered_ids:
            chat_options_map[known_labels.get(cid, cid)] = cid
        chat_select.options = list(chat_options_map.keys())
        chat_select.update()
        chat_title_map.clear()
        chat_title_map.update(chat_titles(workdir))

    def _on_chat_pick(e) -> None:
        value = e.value or ""
        resolved = chat_options_map.get(value, value)
        chat_input.value = resolved
        chat_input.update()
        # 回显：保持下拉框显示所选项的群名，避免只回填 chat_id 后下拉框变空
        if value and chat_select.value != value:
            chat_select.value = value
            chat_select.update()

    def _sync_chat_select(text) -> None:
        """把 chat_id 或群名回显到「或从群组选择」的选中项。"""
        text = str(text or "").strip()
        if not text:
            return
        label = text if text in chat_options_map else ""
        if not label:
            label = next(
                (k for k, cid in chat_options_map.items() if str(cid) == text),
                "",
            )
        if label and chat_select.value != label:
            chat_select.value = label
            chat_select.update()

    def _on_chat_input(e) -> None:
        """手动输入/粘贴 chat_id 或群名时，同步回显群组下拉的选中项。"""
        _sync_chat_select(e.value)

    def task_running(name: str) -> bool:
        engine = get_engine(name)
        return engine is not None and engine.running

    def _ended_status(name: str) -> str:
        """未结束态文案：从未启动过=未运行，跑过的按结果展示（已完成/已停止）。

        结束结果优先取引擎上的共享状态：页面重连后当前会话的配置快照可能
        还停留在「启动时落盘」的值，直接读配置会把停止的任务显示成 0 条/已完成。
        """
        cfg = tasks.get(name)
        engine = get_engine(name)
        if engine is not None and engine.outcome:
            return engine.outcome
        if not cfg or not str(cfg.get("last_start_time") or ""):
            return "未运行"
        # 配置里有启动时间却没有结束结果：说明上次运行被进程中断，按已停止展示
        return str(cfg.get("last_outcome") or "已停止")

    def _last_duration(name: str) -> str:
        """上次运行的执行时长：优先取引擎共享状态，其次取落盘配置。"""
        engine = get_engine(name)
        if engine is not None and engine.duration_text:
            return engine.duration_text
        return str((tasks.get(name) or {}).get("last_duration") or "")

    def _running_start_ts(name: str) -> float | None:
        """运行中任务的启动时间：页面重连后配置里没有 _start_ts，取引擎记录。"""
        engine = get_engine(name)
        if engine is not None and engine.running and engine.started_at:
            return engine.started_at
        cfg = tasks.get(name) or {}
        ts = cfg.get("_start_ts")
        return float(ts) if ts else None

    def _badge_color(running: bool, text: str) -> str:
        """状态徽标配色：排队中=橙，运行中=蓝，已完成=绿，其余=灰。"""
        if running:
            return "warning" if text.startswith("排队中") else "info"
        return "positive" if text.startswith("已完成") else "grey-6"

    def _status_text(name: str) -> str:
        engine = get_engine(name)
        if engine is None or not engine.running:
            return _ended_status(name)
        return engine.progress_text() or "运行中"

    def _split_status(text: str) -> tuple[str, str]:
        """把「运行中（等待第2轮 剩538s）」拆成短状态与细节。

        移动端卡片头部只放短状态徽章，细节单独一行浅灰展示，
        避免长进度文案把标题行挤满。
        """
        raw = str(text or "")
        for head in ("运行中", "排队中"):
            if raw.startswith(head):
                rest = raw[len(head) :].strip()
                return head, rest.strip("()（）").strip()
        return raw, ""

    def _planned_total(cfg: dict) -> int:
        """本次计划发送的总条数（账号数 × 每账号条数 × 轮数）；0 表示不限条数。"""
        per_account = int(cfg.get("total_count") or 0)
        if per_account <= 0:
            return 0
        accounts = cfg.get("accounts")
        account_count = len(accounts) if isinstance(accounts, (list, tuple, set)) else 0
        rounds = max(1, int(cfg.get("repeat_count") or 0) + 1)
        return per_account * max(1, account_count) * rounds

    def _sent_count(name: str) -> int:
        """卡片「已发送」的条数：引擎跑过本次进程就用它的实时/最终计数。"""
        cfg = tasks.get(name) or {}
        engine = get_engine(name)
        if engine is not None and (engine.running or engine.started_at):
            return engine.sent_count
        try:
            return max(0, int(cfg.get("last_sent") or 0))
        except (TypeError, ValueError):
            return 0

    def _stop_reason(name: str) -> str:
        """结束态且没发满计划条数时的提前结束原因；空串表示无需提示。"""
        if task_running(name):
            return ""
        cfg = tasks.get(name) or {}
        total = _planned_total(cfg)
        sent = _sent_count(name)
        if not total or sent >= total or not str(cfg.get("last_start_time") or ""):
            return ""
        engine = get_engine(name)
        if engine is not None and engine.end_reason:
            return engine.end_reason
        reason = str(cfg.get("last_stop_reason") or "")
        if reason:
            return reason
        # 手动停止的原因由状态徽章（已停止）说明，不再额外标红
        if _ended_status(name).startswith("已停止"):
            return ""
        # 旧版本运行没有记录原因：照样提示没发满，并指向共用日志
        return (
            f"计划 {total} 条，实际发送 {sent} 条。"
            "该次运行没有记录具体原因，可查看共用日志确认"
        )

    def _sent_text(name: str) -> str:
        """卡片「已发送/总条数」：引擎跑过本次进程就用它的实时/最终计数。

        引擎状态是进程内共享的，页面重连后新会话也能读到真实条数；
        只有进程重启（引擎已丢失）时才回退到落盘的计数。
        """
        cfg = tasks.get(name) or {}
        sent = _sent_count(name)
        total = _planned_total(cfg)
        return f"{sent}/{total}" if total else f"{sent} 条"

    def _status_rank(name: str, status: str) -> int:
        """列表排序权重：运行中最前，排队中次之，其余按编号排序。"""
        if task_running(name):
            return 1 if status.startswith("排队中") else 0
        return 2

    def _ordered_task_names() -> List[str]:
        """运行中/排队中的任务永远置顶，其余保持「编号大（新建）在前」。"""
        statuses = {name: _status_text(name) for name in tasks}
        return sorted(
            tasks,
            key=lambda n: (
                _status_rank(n, statuses[n]),
                -(int(n) if str(n).isdigit() else 0),
            ),
        )

    async def remove_task(name: str) -> None:
        engine = get_engine(name)
        if engine is not None and engine.running and not engine.queued:
            ui.notify(f"任务 #{name} 正在运行，请先停止再删除", type="warning")
            return
        # 弹窗在页面级创建一次，避免卡片重绘后按钮所在 slot 被删除
        delete_state["name"] = str(name)
        delete_label.text = f"确认删除任务 #{name}？任务配置会被移除，且不可恢复。"
        delete_label.update()
        delete_dlg.open()

    def duplicate_task(
        name: str,
    ) -> None:  # tgs-io-allow: 一次性用户操作路径，单次毫秒级，非周期轮询
        cfg = tasks[name]
        account_select.value = list(cfg["accounts"])
        chat_input.value = str(cfg["chat_id"])
        interval_input.value = cfg["interval"]
        delete_input.value = cfg["delete_after"]
        total_input.value = cfg["total_count"]
        # 存储单位是秒，界面按时/分回填
        delay_seconds = int(cfg.get("send_delay") or 0)
        send_delay_hour_input.value = (delay_seconds // 3600) % 24
        send_delay_minute_input.value = (delay_seconds % 3600) // 60
        # 存储是额外轮数，界面按总轮数回填
        repeat_input.value = int(cfg.get("repeat_count") or 0) + 1
        # 存储单位是秒，界面按分钟填写
        repeat_interval_input.value = int(cfg.get("repeat_interval") or 0) // 60
        custom_phrases = list(cfg.get("custom_phrases") or [])
        phrases_switch.value = bool(custom_phrases)
        phrases_input.value = "\n".join(custom_phrases)
        phrases_box.set_visibility(bool(custom_phrases))
        for el in (
            account_select,
            chat_input,
            interval_input,
            delete_input,
            total_input,
            send_delay_hour_input,
            send_delay_minute_input,
            repeat_input,
            repeat_interval_input,
            phrases_switch,
            phrases_input,
        ):
            el.update()
        # 参数已回填到弹窗，弹窗本身就是"复制成功"的反馈，不再额外弹提示
        open_add_dialog()
        # 复制回填后同步群组下拉框，避免只显示 chat_id、下拉框为空
        _sync_chat_select(chat_input.value)

    async def start_task(name: str, set_status: Callable[[bool], None]) -> None:
        cfg = tasks[name]
        # 账号被其它任务占用时不报错：由引擎登记等待条目，状态显示「排队中」

        def _on_finish(_n: str = name) -> None:
            # 运行结束/停止：结束结果优先写到引擎（进程内共享），
            # 再回写配置落盘，保证页面重连后的新会话也能看到真实结果
            engine_done = get_engine(_n)
            cfg_done = tasks.get(_n)
            if engine_done is not None:
                engine_done.outcome = (
                    "已停止" if engine_done.stop_requested else "已完成"
                )
                if engine_done.started_at:
                    engine_done.duration_text = format_duration(
                        time.time() - engine_done.started_at
                    )
            if cfg_done is not None and cfg_done.get("last_start_time"):
                if engine_done is not None:
                    cfg_done["last_outcome"] = engine_done.outcome
                    cfg_done["last_duration"] = engine_done.duration_text
                    # 落盘本次已成功发送的条数，卡片「已发送」在结束后继续显示
                    cfg_done["last_sent"] = engine_done.sent_count
                    # 没发满计划条数时一并落盘提前结束原因
                    cfg_done["last_stop_reason"] = engine_done.end_reason
                elif cfg_done.get("_start_ts"):
                    cfg_done["last_duration"] = format_duration(
                        time.time() - cfg_done["_start_ts"]
                    )
                cfg_done.pop("_stop_requested", None)
                _persist()
            cb = _GLOBAL_STATUS_CBS.get(engine_key(_n)) or tasks.get(_n, {}).get(
                "_set_status"
            )
            if cb is not None:
                _apply_status(cb, False)

        # 每条发送成功后增量更新内存配置，最多每 15 秒落盘一次：
        # 进程/页面意外中断时，已发送条数不会退回到启动时的 0
        progress_persist = {"ts": 0.0}

        def _on_sent(count: int) -> None:
            cfg_now = tasks.get(name)
            if cfg_now is None:
                return
            cfg_now["last_sent"] = int(count)
            now = time.monotonic()
            if now - progress_persist["ts"] < 15:
                return
            progress_persist["ts"] = now
            _persist()

        engine = ensure_engine(name)
        start_ts = time.time()
        started = await engine.start(
            cfg["accounts"],
            cfg["chat_id"],
            cfg["interval"],
            Path(cfg["session_dir"]),
            make_log(name),
            delete_after=cfg["delete_after"],
            total_count=cfg["total_count"],
            on_finish=_on_finish,
            repeat_count=int(cfg.get("repeat_count") or 0),
            repeat_interval=int(cfg.get("repeat_interval") or 0),
            recent_path=Path(workdir) / "random_chat_recent.json",
            recent_key=str(name),
            max_concurrent_accounts=load_account_parallel_limit(workdir),
            max_queue_entries=task_service.TaskService.queue_cap(workdir),
            group_exclusive=load_random_chat_group_exclusive(workdir),
            send_delay=int(cfg.get("send_delay") or 0),
            on_sent=_on_sent,
            phrases=list(cfg.get("custom_phrases") or []),
        )
        if started:
            cfg["last_start_time"] = f"{datetime.now():%Y-%m-%d %H:%M:%S}"
            cfg["last_duration"] = ""
            cfg["last_sent"] = 0  # 新一轮从 0 开始计数
            cfg["last_stop_reason"] = ""  # 清掉上一轮的提前结束原因
            cfg["_start_ts"] = start_ts
            cfg.pop("last_outcome", None)  # 重新跑：清掉上一轮的结束结果
            # 留一份干净配置：任务配置文件被其它会话写丢时用于兜底展示
            engine.task_cfg = {
                k: v for k, v in cfg.items() if not str(k).startswith("_")
            }
            _persist()
            set_status(True)
            # 带关闭按钮：手机上弹窗内容常被提示遮挡，可点 × 立即隐藏
            ui.notify(f"任务 #{name} 已启动", type="positive", close_button="×")
        else:
            ui.notify(f"任务 #{name} 正在运行或收尾中，请稍后再试", type="warning")

    async def stop_task(name: str, set_status: Callable[[bool], None]) -> None:
        engine = get_engine(name)
        if engine is not None and engine.running:
            # 停止原因随引擎共享（页面重连后由新会话停止也能正确记为「已停止」）；
            # 停止后由状态定时器显示「停止中」，收尾完成经 on_finish 回调置为结束结果
            await engine.stop()
        else:
            set_status(False)

    def _apply_status(set_status: Callable[[bool], None], running: bool) -> None:
        try:
            set_status(running)
        except Exception:
            logger.debug("更新任务运行状态回调执行失败", exc_info=True)

    async def on_add_task() -> None:
        accounts = list(account_select.value or [])
        if not accounts:
            ui.notify("请至少选择一个账号", type="warning")
            return
        chat_raw = (chat_input.value or "").strip()
        if not chat_raw and chat_select.value:
            # 目标群组框为空但群组下拉已选中：直接用下拉选中值（容错回填）
            chat_raw = str(chat_select.value)
            chat_input.value = chat_raw
            chat_input.update()
        chat_id = parse_chat_id(chat_raw)
        if chat_id is None:
            ui.notify("请填写目标群组 chat_id 或 @username", type="warning")
            return
        name = str(store["seq"])
        store["seq"] += 1
        tasks[name] = {
            "accounts": accounts,
            "chat_id": chat_id,
            "interval": max(1, int(interval_input.value or 50)),
            # 0 或留空 = 不删除
            "delete_after": max(0, int(delete_input.value or 0)),
            # 启动前等待：界面按时/分填写，落盘统一存秒，0 = 立即开始
            "send_delay": max(
                0,
                int(send_delay_hour_input.value or 0) * 3600
                + int(send_delay_minute_input.value or 0) * 60,
            ),
            "total_count": max(
                0, int(total_input.value if total_input.value is not None else 5)
            ),
            # 界面填写总轮数（含首次，默认 1），落盘沿用 repeat_count=额外轮数
            "repeat_count": max(0, int(repeat_input.value or 1) - 1),
            # 轮次间的等待时间：界面按分钟填写，落盘统一存秒
            # （等待期间全部账号已断开，不占用数据库）
            "repeat_interval": max(0, int(repeat_interval_input.value or 0)) * 60,
            "session_dir": str(Path(default_session_dir or ".")),
            # 临时语库：打开开关时用填写的语库，关闭时统一使用内置语库
            "custom_phrases": (
                parse_custom_phrases(phrases_input.value)
                if phrases_switch.value
                else []
            ),
        }
        ensure_engine(name)
        _persist()
        render_tasks()
        add_dlg.close()
        # 下一个任务从关闭状态开始，避免误用上一个任务的临时语库
        phrases_switch.value = False
        phrases_input.value = ""
        phrases_box.set_visibility(False)
        # 创建后直接启动任务，无需再手动点击「启动」
        set_status = _GLOBAL_STATUS_CBS.get(engine_key(name))

        def _noop_status(_running: bool) -> None:
            pass

        await start_task(name, set_status or _noop_status)
        render_tasks()

    def render_tasks() -> None:
        task_list_container.clear()
        table_ref["table"] = None
        # 卡片按当前计数重新渲染，清空缓存的「已发送」文本避免轮询跳过改写
        sent_texts.clear()
        # 卡片状态引用也要清空：旧卡片已销毁，避免轮询写到已失效的组件
        card_badges.clear()
        card_details.clear()
        with task_list_container:
            if not tasks:
                ui.label("暂无任务，点击「添加任务」创建。").classes(
                    "text-sm text-gray-400 tgs-empty"
                )
                return
            columns = [
                {"name": "name", "label": "任务", "field": "name", "align": "left"},
                {
                    "name": "accounts",
                    "label": "账号",
                    "field": "accounts",
                    "align": "left",
                },
                {"name": "chat", "label": "群组", "field": "chat", "align": "left"},
                {
                    "name": "interval",
                    "label": "间隔",
                    "field": "interval",
                    "align": "left",
                },
                {
                    "name": "delete_after",
                    "label": "删除延迟",
                    "field": "delete_after",
                    "align": "left",
                },
                {
                    "name": "send_delay",
                    "label": "启动前等待",
                    "field": "send_delay",
                    "align": "left",
                },
                {
                    "name": "total",
                    "label": "每账号条数",
                    "field": "total",
                    "align": "left",
                },
                {
                    "name": "repeat",
                    "label": "重复",
                    "field": "repeat",
                    "align": "left",
                },
                {
                    "name": "phrases",
                    "label": "语库",
                    "field": "phrases",
                    "align": "left",
                },
                {
                    "name": "last_time",
                    "label": "执行时间",
                    "field": "last_time",
                    "align": "left",
                },
                {
                    "name": "duration",
                    "label": "执行时长",
                    "field": "duration",
                    "align": "left",
                },
                {
                    "name": "status",
                    "label": "状态",
                    "field": "status",
                    "align": "left",
                },
                {
                    "name": "actions",
                    "label": "操作",
                    "field": "actions",
                    "align": "left",
                    "classes": "col-actions",
                    "style": "white-space: nowrap;",
                },
            ]
            rows = []
            for name in _ordered_task_names():
                cfg = tasks[name]
                running_now = task_running(name)
                start_ts = _running_start_ts(name)
                duration_text = (
                    format_duration(time.time() - start_ts)
                    if running_now and start_ts
                    else (_last_duration(name) or "—")
                )
                status_text = _status_text(name)
                status_short, status_detail = _split_status(status_text)
                rows.append(
                    {
                        "name": str(name),
                        "accounts": ", ".join(cfg["accounts"]),
                        "chat": chat_display(cfg["chat_id"]),
                        "interval": f"{cfg['interval']}s",
                        "delete_after": (
                            f"{cfg['delete_after']}s"
                            if cfg["delete_after"]
                            else "不删除"
                        ),
                        "send_delay": (
                            format_hms(int(cfg.get("send_delay") or 0))
                            if int(cfg.get("send_delay") or 0)
                            else "立即开始"
                        ),
                        "total": str(cfg["total_count"])
                        if cfg["total_count"]
                        else "不限",
                        "repeat": (
                            f"共{int(cfg.get('repeat_count') or 0) + 1}轮 / "
                            f"{format_wait(int(cfg.get('repeat_interval') or 0))}"
                            if int(cfg.get("repeat_count") or 0)
                            else "单次"
                        ),
                        "phrases": phrase_pool_label(cfg),
                        "last_time": str(cfg.get("last_start_time") or "") or "—",
                        "duration": duration_text,
                        "status": status_text,
                        # 状态拆成短徽章 + 细节：长进度文案不塞进徽章
                        "status_short": status_short,
                        "status_detail": status_detail,
                    }
                )
            table = (
                ui.table(
                    columns=columns,
                    rows=rows,
                    row_key="name",
                    pagination=5,
                )
                .classes("w-full tgs-desktop-table")
                .props("flat dense")
            )
            table_ref["table"] = table
            # 状态列渲染为彩色徽章：排队中=橙、运行中=蓝、已完成=绿、其余=灰
            # （状态文本可能带进度，用 startsWith 匹配）
            table.add_slot(
                "body-cell-status",
                '<q-td :props="props">'
                '<div class="row items-center no-wrap" style="gap: 6px;">'
                "<q-badge :color=\"props.row.status_short.startsWith('排队中') "
                "? 'warning' : "
                "(props.row.status_short.startsWith('运行中') ? 'info' : "
                "(props.row.status_short.startsWith('已完成') ? 'positive' "
                ": 'grey-6'))\">"
                "{{ props.row.status_short }}</q-badge>"
                '<span v-if="props.row.status_detail" class="text-xs text-grey-6">'
                "{{ props.row.status_detail }}</span></div></q-td>",
            )
            # 操作列：结束态显示「启动」，运行中/排队中显示「停止」，另附「复制」「删除」
            table.add_slot(
                "body-cell-actions",
                '<q-td :props="props" class="col-actions">'
                "<q-btn v-if=\"!props.row.status.startsWith('运行中') && "
                '!props.row.status.startsWith(\'排队中\')" flat dense color="primary" '
                'label="启动" @click="$parent.$emit(\'startTask\', props.row)" />'
                "<q-btn v-if=\"props.row.status.startsWith('运行中') || "
                'props.row.status.startsWith(\'排队中\')" flat dense color="negative" '
                'label="停止" @click="$parent.$emit(\'stopTask\', props.row)" />'
                '<q-btn flat dense color="primary" '
                'label="复制" @click="$parent.$emit(\'copyTask\', props.row)" />'
                '<q-btn flat dense color="negative" '
                'label="删除" @click="$parent.$emit(\'deleteTask\', props.row)" />'
                "</q-td>",
            )

            def make_set_status(n: str) -> Callable[[bool], None]:
                def _set(running: bool) -> None:
                    text = _status_text(n) if running else _ended_status(n)
                    short, detail = _split_status(text)
                    start_ts = _running_start_ts(n)
                    dur = (
                        format_duration(time.time() - start_ts)
                        if running and start_ts
                        else (_last_duration(n) or "—")
                    )
                    for r in table.rows:
                        if r["name"] == str(n):
                            r["status"] = text
                            r["status_short"] = short
                            r["status_detail"] = detail
                            r["duration"] = dur
                            try:
                                table.update()
                            except Exception:
                                logger.debug("刷新任务表格 UI 失败", exc_info=True)
                            break
                    badge = card_badges.get(str(n))
                    if badge is not None:
                        try:
                            badge.props(f"color={_badge_color(running, short)}")
                            badge.text = short
                            badge.update()
                            detail_lbl = card_details.get(str(n))
                            if detail_lbl is not None:
                                detail_lbl.text = detail
                                detail_lbl.set_visibility(bool(detail))
                                detail_lbl.update()
                        except Exception:
                            logger.debug("刷新任务状态徽标 UI 失败", exc_info=True)

                return _set

            async def on_start_event(e) -> None:
                row = e.args
                if isinstance(row, dict):
                    n = str(row.get("name") or "")
                    if n in tasks:
                        await start_task(n, make_set_status(n))

            async def on_stop_event(e) -> None:
                row = e.args
                if isinstance(row, dict):
                    n = str(row.get("name") or "")
                    if n in tasks:
                        await stop_task(n, make_set_status(n))

            def on_copy_event(e) -> None:
                row = e.args
                if isinstance(row, dict) and row.get("name"):
                    duplicate_task(str(row["name"]))

            async def on_delete_event(e) -> None:
                row = e.args
                if isinstance(row, dict) and row.get("name"):
                    await remove_task(str(row["name"]))

            table.on("startTask", on_start_event)
            table.on("stopTask", on_stop_event)
            table.on("copyTask", on_copy_event)
            table.on("deleteTask", on_delete_event)

            # —— 移动端（<=640px）卡片列表：信息竖排、操作按钮直接绑定 Python ——
            mobile_cards = ui.column().classes("w-full gap-2 tgs-mobile-cards")
            shown_rows = rows[: mobile_state["limit"]]

            async def _card_start(nn: str, cb) -> None:
                await start_task(nn, cb)
                render_tasks()  # 重建以切换「启动/停止」按钮与状态徽章

            async def _card_stop(nn: str, cb) -> None:
                await stop_task(nn, cb)
                render_tasks()

            with mobile_cards:
                for row in shown_rows:
                    n = str(row["name"])
                    running = row["status"].startswith("运行中")
                    set_status = make_set_status(n)
                    short0, detail0 = _split_status(row["status"])
                    with ui.card().classes("w-full mobile-list-card border"):
                        with ui.row().classes(
                            "w-full items-center gap-2 no-wrap justify-between"
                        ):
                            ui.label(f"任务 #{n}").classes("text-base font-semibold")
                            with ui.row().classes("items-center gap-1 no-wrap min-w-0"):
                                badge = ui.badge(short0).props(
                                    f"color={_badge_color(running, short0)}"
                                )
                                card_badges[n] = badge
                                # 进度细节紧跟状态徽章：属于状态的一部分，
                                # 单独成行会看成与「运行中」无关的信息
                                detail_lbl = ui.label(detail0).classes("tgs-card-meta")
                                if not detail0:
                                    detail_lbl.set_visibility(False)
                                card_details[n] = detail_lbl
                        acc_summary, acc_full = list_field_summary(row["accounts"])
                        # 群组是单个标题（可能含逗号），按单项处理避免误切分；
                        # 过长时单行省略，悬停看全名、点击弹出完整内容
                        chat_summary, chat_full = list_field_summary([row["chat"]])
                        # 「已发送」数值由轮询按 data-sent 直接改写，不重绘整卡；
                        # 没发满计划条数时标红加下划线，点击查看提前结束原因
                        sent_reason = _stop_reason(n)
                        sent_attrs = f'data-sent="{escape(n, quote=True)}"'
                        if sent_reason:
                            sent_attrs += (
                                f' data-full="{escape(sent_reason, quote=True)}"'
                                f' title="{escape(sent_reason, quote=True)}"'
                                ' data-reason="1"'
                            )
                        card_fields = [
                            ("账号", acc_summary, True, True, acc_full),
                            ("群组", chat_summary, True, True, chat_full),
                            (
                                "已发送",
                                _sent_text(n),
                                False,
                                False,
                                None,
                                None,
                                sent_attrs,
                            ),
                            ("间隔", row["interval"]),
                            ("删除延迟", row["delete_after"]),
                            ("重复", row["repeat"]),
                            ("语库", row["phrases"]),
                        ]
                        # 「立即开始」是默认值、无信息量，不再单独占一格；
                        # 配置了启动前等待的任务才展示这一项
                        if row["send_delay"] != "立即开始":
                            card_fields.append(("等待", row["send_delay"]))
                        # 运行时指标成对占一行：「已发送 + 执行时长」紧邻展示
                        if str(row["duration"] or "") not in ("", "—"):
                            card_fields.insert(3, ("执行时长", row["duration"]))
                        if str(row["last_time"] or "") not in ("", "—"):
                            card_fields.append(("执行时间", row["last_time"], True))
                        mobile_card_fields(card_fields)
                        with ui.row().classes("w-full mobile-card-actions"):
                            if not running:
                                ui.button(
                                    "启动",
                                    on_click=lambda nn=n,
                                    cb=set_status: asyncio.create_task(
                                        _card_start(nn, cb)
                                    ),
                                ).props("flat dense color=primary")
                            else:
                                ui.button(
                                    "停止",
                                    on_click=lambda nn=n,
                                    cb=set_status: asyncio.create_task(
                                        _card_stop(nn, cb)
                                    ),
                                ).props("flat dense color=negative")
                            ui.button(
                                "复制",
                                on_click=lambda nn=n: duplicate_task(nn),
                            ).props("flat dense color=primary")
                            ui.button(
                                "删除",
                                on_click=lambda nn=n: asyncio.create_task(
                                    remove_task(nn)
                                ),
                            ).props("flat dense color=negative")
                if len(rows) > 5:
                    visible = mobile_state["limit"]
                    if visible < len(rows):
                        # 每次点击只多展示 10 条，避免一次性铺开全部任务
                        next_limit = min(visible + 10, len(rows))
                        ui.button(
                            f"展开更多（共 {len(rows)} 条）",
                            on_click=lambda lim=next_limit: (
                                mobile_state.update(limit=lim),
                                render_tasks(),
                            ),
                        ).props("flat dense").classes("w-full")
                    if visible > 5:
                        ui.button(
                            "收起",
                            on_click=lambda: (
                                mobile_state.update(limit=5),
                                render_tasks(),
                            ),
                        ).props("flat dense").classes("w-full")

            for name in list(tasks):
                set_status = make_set_status(str(name))
                tasks[name]["_set_status"] = set_status
                _GLOBAL_STATUS_CBS[engine_key(name)] = set_status

    ui.label("向目标群随机发送语库消息，可延时删除、多任务并行。").classes(
        "text-sm text-gray-500 tgs-tab-intro"
    )

    # —— 任务列表（置顶）：操作行与其它 tab 统一，主操作在左、整行两端对齐 ——
    with ui.row().classes(
        "w-full items-center justify-between gap-2 flex-wrap tgs-tab-actions"
    ):
        ui.button(
            "添加任务", icon="add", on_click=lambda: open_add_dialog()
        )  # tgs-io-allow: 一次性用户操作路径，单次毫秒级，非周期轮询
        ui.button("表格", icon="grid_on", on_click=lambda: open_sheet_dialog()).props(
            "outline color=primary"
        )

    # —— 备忘录：纯文本记录，输入后防抖自动保存，失焦立即保存 ——
    memo_field = "random_chat_memo"
    memo_text = {"value": str(state_cache.get_setting(workdir, memo_field, "") or "")}
    memo_task: Dict[str, Optional[asyncio.Task]] = {"handle": None}

    async def _persist_memo() -> None:
        await asyncio.sleep(0.8)
        await asyncio.to_thread(
            state_cache.update_settings, workdir, **{memo_field: memo_text["value"]}
        )

    def _cancel_memo_task() -> None:
        handle = memo_task.get("handle")
        if handle is not None and not handle.done():
            handle.cancel()
        memo_task["handle"] = None

    def _on_memo_change(e) -> None:
        memo_text["value"] = str(e.value or "")
        _cancel_memo_task()
        memo_task["handle"] = asyncio.create_task(_persist_memo())

    def _flush_memo() -> None:
        _cancel_memo_task()
        asyncio.create_task(
            asyncio.to_thread(
                state_cache.update_settings,
                workdir,
                **{memo_field: memo_text["value"]},
            )
        )

    with ui.card().classes("w-full"):
        (
            ui.textarea(
                placeholder="随手记录，内容自动保存",
                value=memo_text["value"],
            )
            .classes("w-full")
            .props("borderless autogrow")
            .on_value_change(_on_memo_change)
            .on("blur", lambda _e: _flush_memo())
        )

    # —— 备忘录表格：Excel 式弹窗，列名 / 列宽 / 行数据独立保存 ——
    # 选中状态只在这里记录：单元格聚焦时按服务端已知的行列下标直接写入，
    # 不再依赖浏览器端按 DOM 推算下标，避免删行/删列互相串位
    sheet_state = {
        "data": load_memo_sheet(workdir),
        "sel_row": None,
        "sel_col": None,
    }
    sheet_refs: Dict[str, object] = {"body": None}
    # 后台任务里调用 ui.run_javascript 必须显式进入会话上下文，否则读不到列宽
    sheet_client = ui.context.client

    def _sheet_cols() -> List[dict]:
        return sheet_state["data"]["cols"]

    def _sheet_rows() -> List[List[str]]:
        return sheet_state["data"]["rows"]

    def _sheet_tracks() -> str:
        return " ".join(
            f"{_clamp_sheet_width(col.get('w'))}px" for col in _sheet_cols()
        )

    sheet_save_task: Dict[str, Optional[asyncio.Task]] = {"handle": None}

    def _cancel_sheet_save() -> None:
        handle = sheet_save_task.get("handle")
        if handle is not None and not handle.done():
            handle.cancel()
        sheet_save_task["handle"] = None

    async def _persist_sheet() -> None:
        """把表格内容写进自己的设置项，与上方输入框各存各的。"""
        await _pull_sheet_widths()
        for col in _sheet_cols():
            if not str(col.get("name") or "").strip():
                col["name"] = "新列"
        await asyncio.to_thread(
            state_cache.update_settings,
            workdir,
            **{_MEMO_SHEET_FIELD: sheet_state["data"]},
        )

    async def _debounced_sheet_save() -> None:
        await asyncio.sleep(0.8)
        await _persist_sheet()

    def _schedule_sheet_save() -> None:
        _cancel_sheet_save()
        sheet_save_task["handle"] = asyncio.create_task(_debounced_sheet_save())

    def _flush_sheet_save() -> None:
        _cancel_sheet_save()
        asyncio.create_task(_persist_sheet())

    # 浏览器端拖完列宽立即安排保存，不等关闭弹窗才落盘
    sheet_client.layout.on("rcSheetResized", lambda _e=None: _schedule_sheet_save())

    def _on_sheet_head_change(index: int, e) -> None:
        cols = _sheet_cols()
        if 0 <= index < len(cols):
            cols[index]["name"] = str(e.value or "")
            _schedule_sheet_save()

    def _on_sheet_cell_change(row: int, col: int, e) -> None:
        rows = _sheet_rows()
        if 0 <= row < len(rows) and 0 <= col < len(rows[row]):
            rows[row][col] = str(e.value or "")
            _schedule_sheet_save()

    def _on_sheet_head_focus(index: int) -> None:
        """表头聚焦：选中该列，但不选中任何数据行。"""
        sheet_state["sel_row"] = None
        sheet_state["sel_col"] = index

    def _on_sheet_cell_focus(row: int, col: int) -> None:
        """数据单元格聚焦：记录它自己的行与列，删除/插入都按这里生效。"""
        sheet_state["sel_row"] = row
        sheet_state["sel_col"] = col

    def _clear_sheet_selection() -> None:
        sheet_state["sel_row"] = None
        sheet_state["sel_col"] = None

    async def _pull_sheet_widths() -> None:
        """把浏览器端拖拽后的列宽读回内存。

        不读回的话，增删行列触发重绘会把刚拖好的列宽打回旧值。
        """
        try:
            with sheet_client:
                widths = await ui.run_javascript(
                    "(window.__rcSheetWidths || null)",
                    timeout=1.0,
                )
        except Exception:
            logger.debug("读取表格列宽失败", exc_info=True)
            return
        if isinstance(widths, list) and len(widths) == len(_sheet_cols()):
            for col, width in zip(_sheet_cols(), widths, strict=True):
                col["w"] = _clamp_sheet_width(width)

    def _sheet_cell_classes(row_key: str, col_index: int) -> str:
        """按当前选中位置给单元格加高亮类，重绘后选中状态仍然可见。"""
        classes = "rc-sheet-cell"
        sel_row = sheet_state.get("sel_row")
        sel_col = sheet_state.get("sel_col")
        if sel_col is not None and col_index == sel_col:
            classes += " rc-sheet-cell--sel-col"
        if sel_row is not None:
            selected_row = str(sel_row)
        elif sel_col is not None:
            # 选中表头时只高亮表头这一行
            selected_row = "h"
        else:
            selected_row = None
        if selected_row is not None and row_key == selected_row:
            classes += " rc-sheet-cell--sel"
        return classes

    def render_sheet() -> None:
        body = sheet_refs.get("body")
        if body is None:
            return
        try:
            body.clear()
        except Exception:
            logger.debug("清空表格内容失败", exc_info=True)
            return
        with body:
            grid = ui.element("div").classes("rc-sheet")
            grid.style(f"grid-template-columns:{_sheet_tracks()}")
            with grid:
                for index, col in enumerate(_sheet_cols()):
                    with (
                        ui.element("div")
                        .classes(f"{_sheet_cell_classes('h', index)} rc-sheet-hd")
                        .props(f'data-r="h" data-c="{index}"')
                    ):
                        ui.input(
                            value=str(col.get("name") or ""),
                            placeholder="字段名",
                            on_change=lambda e, i=index: _on_sheet_head_change(i, e),
                        ).props("borderless dense hide-bottom-space").classes(
                            "rc-sheet-input"
                        ).on(
                            "focus",
                            lambda _e=None, i=index: _on_sheet_head_focus(i),
                        )
                        # 列宽拖拽手柄：压在表头右边缘，拖拽逻辑在 theme 的脚本里
                        ui.element("span").classes("rc-sheet-resize").props(
                            f'data-col="{index}"'
                        )
                for row_index, row in enumerate(_sheet_rows()):
                    for col_index, value in enumerate(row):
                        with (
                            ui.element("div")
                            .classes(_sheet_cell_classes(str(row_index), col_index))
                            .props(f'data-r="{row_index}" data-c="{col_index}"')
                        ):
                            ui.input(
                                value=str(value or ""),
                                on_change=lambda e, r=row_index, c=col_index: (
                                    _on_sheet_cell_change(r, c, e)
                                ),
                            ).props("borderless dense hide-bottom-space").classes(
                                "rc-sheet-input"
                            ).on(
                                "focus",
                                lambda _e=None, r=row_index, c=col_index: (
                                    _on_sheet_cell_focus(r, c)
                                ),
                            )

    async def _clear_sheet_widths_cache() -> None:
        """重绘后清掉浏览器端暂存的列宽：新表格列宽以服务端刚渲染的为准。"""
        try:
            with sheet_client:
                await ui.run_javascript(
                    "window.__rcSheetWidths = null;",
                    timeout=1.0,
                )
        except Exception:
            logger.debug("清空表格列宽缓存失败", exc_info=True)

    async def _sheet_add_row() -> None:
        await _pull_sheet_widths()
        rows = _sheet_rows()
        new_row = ["" for _ in _sheet_cols()]
        index = sheet_state.get("sel_row")
        if index is not None and 0 <= int(index) < len(rows):
            # 有选中的数据行：新行直接插在这一行下面
            rows.insert(int(index) + 1, new_row)
        else:
            rows.append(new_row)
        render_sheet()
        await _clear_sheet_widths_cache()
        _schedule_sheet_save()

    async def _sheet_add_col() -> None:
        await _pull_sheet_widths()
        cols = _sheet_cols()
        rows = _sheet_rows()
        new_col = {"name": "新列", "w": _MEMO_SHEET_DEFAULT_W}
        index = sheet_state.get("sel_col")
        if index is not None and 0 <= int(index) < len(cols):
            # 有选中的列（聚焦表头或任一单元格都算）：新列插在这一列右边
            cols.insert(int(index) + 1, new_col)
            for row in rows:
                row.insert(int(index) + 1, "")
        else:
            cols.append(new_col)
            for row in rows:
                row.append("")
        render_sheet()
        await _clear_sheet_widths_cache()
        _schedule_sheet_save()

    async def _sheet_remove_row() -> None:
        await _pull_sheet_widths()
        rows = _sheet_rows()
        index = sheet_state.get("sel_row")
        if index is None or not (0 <= int(index) < len(rows)):
            ui.notify("请先点选要删除的那一行", type="warning")
            return
        index = int(index)
        if len(rows) > 1:
            rows.pop(index)
        else:
            rows[0] = ["" for _ in _sheet_cols()]
        _clear_sheet_selection()
        render_sheet()
        await _clear_sheet_widths_cache()
        _schedule_sheet_save()

    async def _sheet_remove_col() -> None:
        await _pull_sheet_widths()
        cols = _sheet_cols()
        rows = _sheet_rows()
        index = sheet_state.get("sel_col")
        if index is None or not (0 <= int(index) < len(cols)):
            ui.notify("请先点选要删除的那一列", type="warning")
            return
        index = int(index)
        if len(cols) > 1:
            cols.pop(index)
            for row in rows:
                if index < len(row):
                    row.pop(index)
        else:
            # 只剩最后一列时不清空成空表，留在原列位重置为空白列
            cols[0] = {"name": "新列", "w": _MEMO_SHEET_DEFAULT_W}
            for row in rows:
                row[:] = [""]
        _clear_sheet_selection()
        render_sheet()
        await _clear_sheet_widths_cache()
        _schedule_sheet_save()

    with (
        ui.dialog().props("transition-show=fade transition-hide=fade") as sheet_dlg,
        ui.card().classes("w-full max-w-3xl tgs-dialog-card"),
    ):
        add_dialog_close_button(sheet_dlg)
        ui.label("备忘录表格").classes("text-lg font-semibold")
        with ui.row().classes("w-full items-center gap-2 flex-wrap"):
            ui.button("添加行", icon="add", on_click=_sheet_add_row).props(
                "flat dense color=primary"
            )
            ui.button("添加列", icon="add", on_click=_sheet_add_col).props(
                "flat dense color=primary"
            )
            ui.button(
                "删除行", icon="delete_outline", on_click=_sheet_remove_row
            ).props("flat dense color=negative")
            ui.button(
                "删除列", icon="delete_outline", on_click=_sheet_remove_col
            ).props("flat dense color=negative")
        ui.label(
            "点表头改字段名；拖表头右边缘调列宽；点单元格选中所在行列，"
            "添加行插在选中行下方，添加列插在选中列右侧，"
            "删除行/删除列按选中位置生效；表格超宽可左右滑动。"
            "改动会自动保存，与上方输入框互不影响。"
        ).classes("text-xs text-gray-500")
        with ui.element("div").classes("rc-sheet-wrap"):
            sheet_refs["body"] = ui.element("div").classes("w-full")

    # 关闭弹窗时补一次保存：拖拽列宽只在浏览器端暂存，不落盘会丢
    sheet_dlg.on("hide", lambda _e: _flush_sheet_save())

    def open_sheet_dialog() -> None:
        # 每次打开都是干净的选择状态，避免上次的选中残留导致误删
        _clear_sheet_selection()
        render_sheet()
        sheet_dlg.open()

    task_list_container = ui.column().classes("w-full gap-2")
    # 移动端卡片列表的展示条数（render_tasks 每次全量重建，默认 5 条，每次展开 +10）
    mobile_state = {"limit": 5}
    # 卡片「已发送」文本缓存：轮询只在数值变化时改写 DOM，避免每 2s 重绘卡片
    sent_texts: Dict[str, str] = {}
    # 上轮运行状态快照：启动→结束/停止的切换需要整页重绘，刷新终态字段
    run_state: Dict[str, bool] = {}

    # —— 共用日志 ——
    ui.separator()

    def clear_log() -> None:
        log_buf.clear()
        _seen["n"] = 0

    def copy_log() -> None:
        copy_log_lines(log_buf)

    log_panel = LogPanel(
        "共用日志（所有任务）",
        max_lines=1000,
        height=160,
        empty_text="暂无共用日志，任务开始运行后会显示在这里",
        title_classes="font-semibold",
        row_classes="w-full items-center justify-between",
        on_copy=copy_log,
        on_clear=clear_log,
    )
    log_buf = _GLOBAL_LOGS.setdefault(wd_key, [])
    _seen = {"n": len(log_buf)}

    for line in log_buf:
        try:
            log_panel.push(line)
        except Exception:
            logger.debug("回放历史日志到界面日志区失败", exc_info=True)

    client = ui.context.client
    # 添加任务弹窗引用：弹窗创建在下方，轮询循环通过它判断当前是否要暂停重绘
    add_dlg_ref: Dict[str, object] = {"dlg": None}

    async def _poll_loop() -> None:
        nonlocal run_state
        failures = 0
        while True:
            await asyncio.sleep(poll_delay(2.0, failures))
            if not is_client_alive(client):
                return
            failures = 0
            try:
                if not should_poll(client, "random"):
                    # 页面不可见/不在该 tab 时跳过刷新，仅推进日志游标（保留最近 200 行）
                    _seen["n"] = max(_seen["n"], len(log_buf) - 200)
                    continue
                open_dlg = add_dlg_ref.get("dlg")
                if open_dlg is not None and bool(getattr(open_dlg, "value", False)):
                    # 添加任务弹窗打开期间暂停列表/日志重绘：手机端每轮重绘都会和
                    # 用户填表抢主线程，表现为弹窗内操作发卡。日志继续累积在
                    # log_buf，弹窗关闭后由下一次轮询补渲染最近 200 行
                    _seen["n"] = max(_seen["n"], len(log_buf) - 200)
                    continue
                # 别的会话新建的任务（含正在运行的）不会自动出现在列表里，
                # 发现增量时重绘一次任务列表
                rendered = False
                if _sync_tasks_from_disk():
                    with client:
                        render_tasks()
                    rendered = True
                # 任务启动/结束/停止时整页重绘一次：
                # 「已发送」「执行时长」「已完成/已停止」等终态字段随重绘刷新，
                # 否则卡片会停留在启动时的旧数值（如停止后仍显示 0/8）
                run_state_now = {n: task_running(n) for n in tasks}
                if not rendered and any(
                    run_state_now[n] != run_state[n]
                    for n in run_state_now
                    if n in run_state
                ):
                    with client:
                        render_tasks()
                run_state = run_state_now
                # 运行中/排队中的任务需始终置顶：顺序变化（如排队转运行）时整表重绘
                table = table_ref["table"]
                if table is not None:
                    try:
                        current = [str(r.get("name") or "") for r in table.rows]
                        if current != [str(n) for n in _ordered_task_names()]:
                            with client:
                                render_tasks()
                            table = table_ref["table"]
                    except Exception:
                        logger.debug("轮询重建任务列表排序失败", exc_info=True)
                # 刷新运行中任务的进度状态列（如 "运行中 (18/100)"）与实时执行时长
                if table is not None:
                    try:
                        changed = False
                        for r in table.rows:
                            n = str(r.get("name") or "")
                            if n in tasks:
                                new_status = _status_text(n)
                                if r.get("status") != new_status:
                                    r["status"] = new_status
                                    short, detail = _split_status(new_status)
                                    r["status_short"] = short
                                    r["status_detail"] = detail
                                    changed = True
                                start_ts = _running_start_ts(n)
                                if start_ts and task_running(n):
                                    dur = format_duration(time.time() - start_ts)
                                    if r.get("duration") != dur:
                                        r["duration"] = dur
                                        changed = True
                        if changed:
                            table.update()
                    except Exception:
                        logger.debug("轮询刷新任务表格 UI 失败", exc_info=True)
                # 移动端卡片状态徽章/细节随进度实时刷新：启动后立即反映
                # 倒计时、轮次与已发条数，不必等到下次整页重绘
                try:
                    with client:
                        for n in list(tasks):
                            new_status = _status_text(n)
                            short, detail = _split_status(new_status)
                            badge = card_badges.get(str(n))
                            if badge is not None:
                                try:
                                    if getattr(badge, "text", None) != short:
                                        badge.props(
                                            f"color={_badge_color(task_running(n), short)}"
                                        )
                                        badge.text = short
                                        badge.update()
                                except Exception:
                                    pass
                            detail_lbl = card_details.get(str(n))
                            if detail_lbl is not None:
                                try:
                                    if getattr(detail_lbl, "text", None) != detail:
                                        detail_lbl.text = detail
                                        detail_lbl.set_visibility(bool(detail))
                                        detail_lbl.update()
                                except Exception:
                                    pass
                except Exception:
                    logger.debug("刷新卡片状态徽标失败", exc_info=True)
                # 卡片「已发送」实时刷新：按 data-sent 属性直接改写文本，
                # 不重建卡片，避免每 2s 重绘打断滚动与点击
                try:
                    sent_updates = []
                    for n in list(tasks):
                        text = _sent_text(n)
                        if sent_texts.get(n) == text:
                            continue
                        sent_texts[n] = text
                        sent_updates.append((str(n), text))
                    if sent_updates:
                        with client:
                            for n, text in sent_updates:
                                safe_name = n.replace("\\", "\\\\").replace('"', '\\"')
                                safe_text = text.replace("\\", "\\\\").replace(
                                    "'", "\\'"
                                )
                                ui.run_javascript(
                                    "document.querySelectorAll("
                                    f"'[data-sent=\"{safe_name}\"]')"
                                    ".forEach(el => { el.textContent = "
                                    f"'{safe_text}'; }});"
                                )
                except Exception:
                    logger.debug("刷新卡片已发送条数失败", exc_info=True)
                if _seen["n"] > len(log_buf):
                    _seen["n"] = len(log_buf)
                new_lines = log_buf[_seen["n"] :]
                if not new_lines:
                    continue
                _seen["n"] = len(log_buf)
                with client:
                    for line in new_lines:
                        try:
                            log_panel.push(line)
                        except Exception:
                            logger.debug("推送新日志到界面日志区失败", exc_info=True)
            except Exception:
                failures += 1
                logger.exception("随机聊天面板轮询刷新失败（连续 %s 次）", failures)

    create_poll_task(_poll_loop(), name="random-chat-poll", client=client)

    # —— 删除任务确认：页面级弹窗，避免卡片重绘后按钮失效 ——
    delete_state: dict = {}

    async def _do_delete() -> None:
        name = str(delete_state.pop("name", "") or "")
        delete_dlg.close()
        if not name or name not in tasks:
            return
        engine = get_engine(name)
        if engine is not None and engine.running:
            if not engine.queued:
                ui.notify(f"任务 #{name} 已开始运行，请先停止再删除", type="warning")
                return
            # 排队中的任务还没有开始发言（无在途发送），停止等待后直接删除
            await engine.stop()
        tasks.pop(name, None)
        deleted_names.add(str(name))
        _GLOBAL_ENGINES.pop(engine_key(name), None)
        _GLOBAL_STATUS_CBS.pop(engine_key(name), None)
        _persist()
        render_tasks()

    with (
        ui.dialog().props("transition-show=fade transition-hide=fade") as delete_dlg,
        ui.card().classes("w-full max-w-sm"),
    ):
        add_dialog_close_button(delete_dlg)
        ui.label("删除任务").classes("text-lg font-semibold")
        delete_label = ui.label("").classes("text-sm text-gray-600")
        with ui.row().classes("w-full justify-end"):
            ui.button("取消", on_click=delete_dlg.close).props("flat")
            ui.button("删除", color="negative", on_click=_do_delete)

    # —— 添加任务弹窗 ——
    with (
        ui.dialog().props("transition-show=fade transition-hide=fade") as add_dlg,
        ui.card().classes("w-full max-w-3xl tgs-dialog-card tgs-rc-form"),
    ):
        add_dialog_close_button(add_dlg)
        ui.label("添加任务").classes("text-lg font-semibold")
        with ui.row().classes("items-end w-full gap-3 flex-wrap"):
            account_select = (
                ui.select(
                    label="选择账号（可多选）",
                    options=[],
                    multiple=True,
                )
                .classes("min-w-[260px]")
                .props("use-chips")
            )
            attach_select_all(account_select)

        with ui.row().classes("items-end w-full gap-3 flex-wrap"):
            chat_input = ui.input(
                label="目标群组（chat_id 或 @username）",
                placeholder="-1001234567890 或 @groupname",
                on_change=_on_chat_input,
            ).classes("min-w-[320px]")
            chat_select = ui.select(
                label="或从群组选择",
                options=[],
                with_input=True,
                on_change=_on_chat_pick,
            ).classes("min-w-[280px]")
            interval_input = ui.number(
                label="发送间隔（秒）", value=50, min=1, max=3600, format="%d"
            ).classes("w-36")
            delete_input = ui.number(
                label="删除延迟（秒）",
                value=0,
                min=0,
                max=86400,
                format="%d",
            ).classes("w-36")
            total_input = ui.number(
                label="每账号发送条数",
                value=5,
                min=0,
                max=1000000,
                format="%d",
            ).classes("w-48")

        with ui.row().classes("items-end w-full gap-3 flex-wrap"):
            repeat_input = ui.number(
                label="一共重复几次",
                value=1,
                min=1,
                max=1000,
                format="%d",
            ).classes("w-40")
            repeat_interval_input = ui.number(
                label="重复间隔（分钟）",
                value=5,
                min=0,
                max=10080,
                format="%d",
            ).classes("w-40")
            ui.label("首次完成并断开账号后等待，再执行下一轮。").classes(
                "text-xs text-gray-500 flex-1 min-w-[240px]"
            )

        # 临时语库：默认关闭，打开开关后才显示填写框，只对本次任务生效
        phrases_switch = ui.switch("使用临时语库").classes("text-sm")
        with ui.column().classes("w-full gap-1") as phrases_box:
            phrases_input = (
                ui.textarea(
                    label="临时语库（每行一条）",
                    placeholder="例如：\n今天天气不错\n群里挺热闹啊\n学到了学到了",
                )
                .classes("w-full")
                .props("outlined autogrow")
            )
            # 内置语库条数独立成一行：保持在标签里会在窄屏被省略号截断
            ui.label(f"留空则使用内置 {len(PHRASES)} 条语库").classes(
                "text-xs text-gray-500"
            )
        phrases_box.set_visibility(False)
        phrases_switch.on_value_change(
            lambda e: phrases_box.set_visibility(bool(e.value))
        )

        # 启动前等待：与常用参数分开，放在表单最后，避免误填成发送间隔
        # 界面按时/分两段填写，落盘统一存秒
        with ui.row().classes("items-center w-full gap-2 flex-wrap"):
            ui.label("启动前等待").classes("text-sm text-gray-600")
            send_delay_hour_input = ui.number(
                label="时", value=0, min=0, max=23, format="%d"
            ).classes("w-24")
            send_delay_minute_input = ui.number(
                label="分", value=0, min=0, max=59, format="%d"
            ).classes("w-24")

        ui.label(
            "间隔建议不少于 5 秒；删除延迟 0=不删除，每账号条数 0=不限；"
            "启动前等待（时/分）全为 0 或留空=立即开始"
            "（任务启动时只等一次，等待期间不连接账号）；"
            "同一账号不可并行运行。"
        ).classes("text-xs text-amber-600")
        with ui.row().classes("w-full justify-end tgs-dialog-footer"):
            ui.button("取消", on_click=add_dlg.close).props("flat")
            ui.button("确定添加", color="primary", on_click=on_add_task)

    def open_add_dialog() -> None:
        # 打开弹窗前重读本地账号/群组缓存，替代原来的「刷新账号/群组」按钮
        refresh_options()
        add_dlg.open()

    add_dlg_ref["dlg"] = add_dlg

    refresh_options()
    # 页面重建时也把其它会话新建/配置被写丢的运行中任务补回来
    _sync_tasks_from_disk()
    render_tasks()
    return refresh_options
