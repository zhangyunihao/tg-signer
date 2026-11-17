"""随机发言：选择多个账号，按固定间隔向指定群组随机发送语库中的消息。

语库来源：任务配置 custom_phrases 非空时使用任务专属语库，否则使用内置 PHRASES。
"""

import asyncio
import json
import logging
import random
import re
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Callable, Deque, Dict, List, Optional, Tuple, Union

from nicegui import ui

from tg_signer.core import get_client, safe_disconnect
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
    copy_text_to_clipboard,
    format_duration,
    list_field_summary,
    load_account_parallel_limit,
    mobile_card_fields,
    with_select_all,
)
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

# 开奖记录表：桌面端按表头 5 列对齐，移动端折叠为两列表单字段
_RECORDS_STYLE = """
<style>
    .tgs-records { display: flex; flex-direction: column; gap: 6px; width: 100%; }
    .tgs-records-head,
    .tgs-record-fields {
        display: grid;
        grid-template-columns: 88px minmax(0, 1.6fr) 72px 72px 132px;
        gap: 8px;
        align-items: center;
    }
    .tgs-records-head {
        grid-template-columns: 88px minmax(0, 1.6fr) 72px 72px 132px 72px;
        padding: 0 4px;
        font-size: 12px;
        color: #6b7280;
    }
    .tgs-record-row {
        display: grid;
        grid-template-columns: minmax(0, 1fr) 72px;
        gap: 8px;
        align-items: center;
    }
    .tgs-record-actions { display: flex; gap: 2px; }
    .tgs-record-input .q-field__control { min-height: 34px; }
    @media (max-width: 640px) {
        .tgs-records-head { display: none; }
        /* 移动端卡片扩展到 tab 面板内边距之外，把 5 个输入框 + 复制/删除按钮压进同一行 */
        .tgs-records-card {
            margin-left: -12px !important;
            margin-right: -12px !important;
            width: calc(100% + 24px) !important;
            padding: 6px 4px !important;
        }
        .tgs-record-row {
            grid-template-columns:
                44px minmax(44px, 0.6fr) 44px 44px minmax(44px, 2fr) 44px 44px;
            gap: 1px;
            padding: 6px 0 2px;
            border-top: 1px dashed #e5e7eb;
        }
        .tgs-record-row:first-of-type { border-top: 0; padding-top: 0; }
        /* 拆掉中间层包装，让输入框与按钮直接参与行内网格 */
        .tgs-record-fields,
        .tgs-record-actions { display: contents; }
        .tgs-record-input .q-field__control {
            min-height: 44px;
            padding: 0 1px !important;
        }
        /* 13px 才能在 44px 宽度内完整显示「20号18点」这类开奖时间 */
        .tgs-record-input .q-field__native { font-size: 13px !important; }
        .tgs-record-actions .q-btn {
            min-width: 44px;
            min-height: 44px;
            padding: 0;
        }
    }
</style>
"""

# 备忘录里的旧记录行：账号 群组 已发/总计 开奖时间
_RECORD_LINE_RE = re.compile(r"^(\S+)\s+(\S+)\s+(\d+)\s*/\s*(\d+)\s+(.+)$")


def parse_memo_record_lines(memo: str) -> List[Dict[str, str]]:
    """解析备忘录中的旧开奖记录行，忽略空行与不匹配的自由文本。"""
    rows: List[Dict[str, str]] = []
    for line in str(memo or "").splitlines():
        match = _RECORD_LINE_RE.match(line.strip())
        if match is None:
            continue
        rows.append(
            {
                "account": match.group(1),
                "chat": match.group(2),
                "sent": match.group(3),
                "total": match.group(4),
                "time": match.group(5).strip(),
            }
        )
    return rows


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


# 账户授权状态懒检测缓存：{"<session_dir>|<account>": bool}
_AUTHZ_CACHE: Dict[str, bool] = {}
_AUTHZ_PENDING: set = set()
_AUTHZ_TASK: Dict[str, Optional[asyncio.Task]] = {"task": None}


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
    todo = [
        n
        for n in names
        if f"{session_key}|{n}" not in _AUTHZ_CACHE
        and f"{session_key}|{n}" not in _AUTHZ_PENDING
    ]

    async def _run() -> None:
        try:
            for n in todo:
                key = f"{session_key}|{n}"
                _AUTHZ_PENDING.add(key)
                try:
                    result = await _check_account_authorized(n, session_dir)
                    # None = 检测失败（网络/占用等），不缓存，下次刷新会重试
                    if result is not None:
                        _AUTHZ_CACHE[key] = result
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


class RandomChatEngine:
    """后台随机发言任务：每个账号各自按间隔发送随机语料"""

    # 连接阶段的超时秒数，避免代理异常时卡住无法停止
    CONNECT_TIMEOUT = 30

    # 任务运行硬上限（秒）：无论如何，任务运行达到该时长后自动终止
    MAX_RUNTIME_SECONDS = 20 * 60

    # 到点执行时发现 session 数据库被其他任务占用，延后该时长后重试
    LOCK_RETRY_SECONDS = 20 * 60

    # 数据库被占用时的最大重试次数，超过后结束任务
    LOCK_MAX_RETRIES = 3

    # 最近已抽到的条数：该窗口内的语料不再重复抽取（窗口跨账号共享）
    RECENT_WINDOW = 30

    def __init__(self) -> None:
        self._task: Optional[asyncio.Task] = None
        self._stop: Optional[asyncio.Event] = None
        self._stopping: bool = False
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
        # 数据库被占用后的重试等待截止时间（time.monotonic）
        self._lock_wait_until: Optional[float] = None
        # 累计已发送条数（跨轮次）
        self._total_sent: int = 0
        # 本任务实际使用的语库：任务自定义语库非空时用自定义，否则用内置语库
        self.pool: List[str] = list(PHRASES)
        self.using_custom_pool: bool = False
        # 最近抽到的语料（按抽取顺序），窗口内的条目不再重复抽取
        self._recent: Deque[str] = deque(maxlen=self.RECENT_WINDOW)
        # 落盘位置与键：同一任务跨运行共享最近窗口；为空表示不落盘
        self._recent_path: Optional[Path] = None
        self._recent_key: Optional[str] = None
        # 全局设置「同时扫描账号数」：同时发言的账号上限，0=不限
        self._max_concurrent_accounts: int = 0
        # 跨任务账号队列（start() 时填充）
        self._lease: Optional[task_service.LeaseSession] = None
        self._queue_text = ""

    def _pick_text(self) -> str:
        """从语库中抽取一条，避开最近 RECENT_WINDOW 次已抽到的条目"""
        recent = set(self._recent)
        candidates = [p for p in self.pool if p not in recent]
        if not candidates:
            # 语库不足窗口长度时退化为全库随机，避免无候选
            candidates = self.pool
        text = random.choice(candidates)
        self._recent.append(text)
        self._save_recent()
        return text

    def _load_recent(
        self,
    ) -> List[str]:  # tgs-io-allow: 随机发言记录为小 JSON，任务启动/收尾时读写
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
    ) -> None:  # tgs-io-allow: 随机发言记录为小 JSON，任务启动/收尾时读写
        """把最近窗口写回落盘文件，保留其他任务的记录"""
        if self._recent_path is None or self._recent_key is None:
            return
        data = {}
        try:
            if self._recent_path.exists():
                loaded = json.loads(self._recent_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
        except Exception:
            logger.debug("读取随机发言近期语料失败，将覆盖写入", exc_info=True)
        data[self._recent_key] = list(self._recent)
        try:
            atomic_write_json(self._recent_path, data)
        except Exception:
            logger.debug("保存随机发言近期语料失败", exc_info=True)

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def _set_queue_text(self, text: str, log: Callable[[str], None]) -> None:
        """记录排队状态；同一轮只提示一次，避免刷屏。"""
        if text == self._queue_text:
            return
        self._queue_text = text
        if text:
            log(f"{datetime.now():%H:%M:%S} {text}，账号空闲后自动开始本轮发言")

    def _lease_session(self) -> task_service.LeaseSession:
        """取本轮的租约会话；未在 start() 中填充时按实例 id 兜底创建。"""
        if self._lease is None:
            self._lease = task_service.TaskService.session(
                f"random_chat|{id(self)}",
                "随机发言",
                task_service.TaskService.TASK_RANDOM_CHAT,
            )
        return self._lease

    async def _acquire_accounts(
        self, accounts: List[str], log: Callable[[str], None]
    ) -> bool:
        """整轮持有全部账号：任一账号被其它任务占用则排队等待。"""
        lease = self._lease_session()
        for account in accounts:
            if lease.reject_overlap:
                # 开启「账号被占用时直接报错」：任一账号被占即取消本轮，不排队
                holder = lease.blocked_by(account)
                if holder is not None:
                    log(f"账号 {account} 正被 {holder} 占用，已取消本轮（未排队）")
                    lease.release_all()
                    return False
            ok = await lease.wait(
                account,
                should_stop=lambda: self._stop.is_set(),
                on_wait=lambda text, a=account: self._set_queue_text(
                    f"{text}（{a}）", log
                ),
            )
            if not ok:
                lease.release_all()
                return False
        self._queue_text = ""
        return True

    def progress_text(self) -> Optional[str]:
        """运行中返回带进度的状态文本（如 "运行中 (18/100)"），未运行返回 None

        状态文本必须以「运行中」或「排队中」开头：任务表格据此判断显示
        「停止」还是「启动」。
        """
        if not self.running:
            return None
        if self._stopping:
            return "停止中"
        if self._queue_text:
            return f"排队中 ({self._queue_text})"
        if self._lock_wait_until is not None:
            remain = max(0, int(self._lock_wait_until - time.monotonic()))
            return f"运行中 (数据库占用 剩{remain}s后重试)"
        if self._next_round_at is not None:
            remain = max(0, int(self._next_round_at - time.monotonic()))
            return f"运行中 (等待第{self._round + 1}轮 剩{remain}s)"
        sent = sum(self.progress.values())
        if self._rounds > 1:
            return f"运行中 (第{self._round}/{self._rounds}轮 已发{sent}条)"
        if self._total_count and self._total_accounts:
            return f"运行中 ({sent}/{self._total_count * self._total_accounts})"
        return f"运行中 (已发{sent}条)"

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
        phrases: Optional[List[str]] = None,
        repeat_count: int = 0,
        repeat_interval: int = 0,
        recent_path: Optional[Path] = None,
        recent_key: Optional[str] = None,
        max_concurrent_accounts: int = 0,
        max_queue_entries: int = 0,
        reject_account_overlap: bool = False,
    ) -> bool:
        if self.running:
            log("任务已在运行中")
            return False
        self.progress = {}
        self._stopping = False
        self._total_accounts = len(accounts)
        self._total_count = total_count
        self._round = 0
        self._rounds = max(1, repeat_count + 1)
        self._next_round_at = None
        self._lock_wait_until = None
        self._total_sent = 0
        self.using_custom_pool = bool(phrases)
        self.pool = list(phrases) if phrases else list(PHRASES)
        # 最近窗口落盘：按任务键读写，任务重启后继续沿用
        self._recent_path = Path(recent_path) if recent_path else None
        self._recent_key = recent_key
        self._recent = deque(self._load_recent(), maxlen=self.RECENT_WINDOW)
        # 截止时间按轮次在 _loop 内重设；这里先给首轮一个上限
        self._deadline = time.monotonic() + self.MAX_RUNTIME_SECONDS
        self._stop = asyncio.Event()
        self._max_concurrent_accounts = max(0, int(max_concurrent_accounts))
        self._lease = task_service.TaskService.session(
            f"random_chat|{recent_key or id(self)}",
            str(recent_key or "随机发言"),
            task_service.TaskService.TASK_RANDOM_CHAT,
            queue_cap=max(0, int(max_queue_entries)),
            reject_overlap=bool(reject_account_overlap),
        )
        self._queue_text = ""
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
            )
        )
        if on_finish is not None:
            self._task.add_done_callback(lambda _t: on_finish())
        return True

    async def stop(self) -> None:
        """立即返回，不阻塞界面；发送循环可能在网络请求中卡住，由后台任务收尾"""
        self._stopping = True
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
        self, client, account, chat_id, interval, log, delete_after, total_count
    ) -> None:
        """单个账号的发送循环：每条间隔 interval + 随机 0~3 秒"""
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
                    log(f"{datetime.now():%H:%M:%S} [失败] {account}: {exc}")
                try:
                    await asyncio.wait_for(
                        self._stop.wait(),
                        timeout=interval + random.uniform(0, 3),
                    )
                except TimeoutError:
                    logger.debug("发送间隔轮询等待超时，继续下一轮发送", exc_info=True)
        finally:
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
        """
        clients: Dict[str, object] = {}
        locked: List[str] = []
        for account in accounts:
            if self._stop.is_set():
                break
            client = None
            try:
                client = get_client(account, workdir=str(session_dir))
                is_authorized = await asyncio.wait_for(
                    client.connect(), timeout=self.CONNECT_TIMEOUT
                )
                if not is_authorized:
                    log(f"「{account}」会话未授权，已跳过（请先用 CLI 登录该账号）")
                    await safe_disconnect(client)
                    continue
                if self._stop.is_set():
                    await safe_disconnect(client)
                    break
                me = await asyncio.wait_for(
                    client.get_me(), timeout=self.CONNECT_TIMEOUT
                )
                nickname = getattr(me, "first_name", "") or ""
                clients[account] = client
                log(f"「{account}」已连接（{nickname}）")
            except asyncio.TimeoutError:
                log(f"「{account}」连接超时（网络或代理异常），已跳过")
                if client is not None:
                    await safe_disconnect(client)
            except Exception as exc:
                if is_db_locked_error(exc):
                    locked.append(account)
                    log(f"「{account}」session 数据库被占用，稍后重试")
                else:
                    log(f"「{account}」连接失败: {exc}")
                if client is not None:
                    await safe_disconnect(client)
        return clients, locked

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

    async def _loop(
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
    ) -> None:
        rounds = max(1, repeat_count + 1)
        self._rounds = rounds
        self._lease_session()
        count_label = f"每账号 {total_count} 条" if total_count else "不限条数"
        pool_label = (
            f"任务自定义语库 {len(self.pool)} 条"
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
            # 每轮独立计算 20 分钟硬上限，轮次间隔的等待时间不计入其中
            self._deadline = time.monotonic() + self.MAX_RUNTIME_SECONDS
            # 跨任务账号排队：本轮需要的账号全部空闲后才连接，避免与其它
            # 任务同时占用同一 session
            if not await self._acquire_accounts(accounts, log):
                log("随机发言已停止")
                return
            clients, locked = await self._connect_all(accounts, session_dir, log)
            if not clients:
                self._lease_session().release_all()
                if locked:
                    # 到点执行时数据库仍被占用：本轮不结束，延后重试（有次数上限）
                    if lock_retries >= self.LOCK_MAX_RETRIES:
                        log(
                            f"「{', '.join(locked)}」数据库持续被占用，"
                            f"已重试 {lock_retries} 次，任务结束"
                        )
                        return
                    lock_retries += 1
                    if await self._wait_lock_retry(round_no, locked, lock_retries, log):
                        break
                    continue
                log("没有可用账号，任务结束")
                return
            lock_retries = 0
            if locked:
                log(f"「{', '.join(locked)}」数据库被占用，本轮暂不参与，下一轮再试")
            if rounds > 1:
                log(f"—— 第 {round_no}/{rounds} 轮开始 ——")
            log(
                f"开始随机发言：{len(clients)} 个账号 -> {chat_id}，"
                f"每账号独立计时，间隔 {interval}~{interval + 3} 秒，{count_label}，"
                f"使用{pool_label}"
            )
            round_timed_out = False
            # 全局设置「同时扫描账号数」：限制本轮同时发言的账号数，0=不限
            limit = self._max_concurrent_accounts
            sem = asyncio.Semaphore(limit) if limit > 0 else None
            if sem is not None and len(clients) > limit:
                log(
                    f"同时发言账号上限 {limit}（全局设置），"
                    f"其余 {len(clients) - limit} 个账号排队等待空闲槽位"
                )

            async def _run_account(account, client, _sem=sem) -> None:
                if _sem is None:
                    await self._account_loop(
                        client,
                        account,
                        chat_id,
                        interval,
                        log,
                        delete_after,
                        total_count,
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
                        )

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
                            *[
                                _run_account(account, client)
                                for account, client in clients.items()
                            ]
                        ),
                        timeout=backstop,
                    )
                except asyncio.TimeoutError:
                    self._stop.set()
                    log(
                        f"{datetime.now():%H:%M:%S} [超时] 本轮达到 "
                        f"{self.MAX_RUNTIME_SECONDS // 60} 分钟硬性上限，已强制终止"
                    )
                if self._deadline is not None and time.monotonic() >= self._deadline:
                    round_timed_out = True
                    log(
                        f"{datetime.now():%H:%M:%S} [超时] 本轮运行达到 "
                        f"{self.MAX_RUNTIME_SECONDS // 60} 分钟上限，自动结束"
                    )
                elif total_count and not self._stop.is_set():
                    summary = ", ".join(f"{a}:{total_count}" for a in sorted(clients))
                    log(f"每个账号均已发满 {total_count} 条（{summary}）")
            finally:
                # 本轮结束立即断开所有账号，释放 session 数据库占用
                for client in clients.values():
                    await safe_disconnect(client)
                self._total_sent += sum(self.progress.values())
                # 释放跨任务账号租约，让排队中的任务可以开始
                self._lease_session().release_all()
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
    store["tasks"] = {
        name: {k: v for k, v in cfg.items() if not k.startswith("_")}
        for name, cfg in tasks.items()
    }
    save_task_store(workdir, store)
    chat_options_map: Dict[str, str] = {}
    chat_title_map: Dict[str, str] = {}
    # 当前渲染的任务表格引用，供轮询循环更新进度状态列
    table_ref: Dict[str, object] = {"table": None}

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
                "session_dir": str(cfg["session_dir"]),
                "custom_phrases": list(cfg.get("custom_phrases") or []),
                # 上次执行的开始时间与时长（运行结束或停止时写入时长）
                "last_start_time": str(cfg.get("last_start_time") or ""),
                "last_duration": str(cfg.get("last_duration") or ""),
                # 上次运行结果：已完成（自然跑完）/ 已停止（手动或超时停止）
                "last_outcome": str(cfg.get("last_outcome") or ""),
            }
        store["tasks"] = clean
        save_task_store(workdir, store)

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
        chat_options_map.update(list_known_chats(workdir))
        chat_select.options = list(chat_options_map.keys())
        chat_select.update()
        chat_title_map.clear()
        chat_title_map.update(chat_titles(workdir))

    def _on_chat_pick(e) -> None:
        value = e.value or ""
        resolved = chat_options_map.get(value, value)
        chat_input.value = resolved
        chat_input.update()
        # 调试：确认最近聊天选择事件是否触发及解析结果
        try:
            log_buf.append(
                f"{datetime.now():%H:%M:%S} [调试] 最近聊天选择 value={value!r} "
                f"解析={resolved!r} map大小={len(chat_options_map)}"
            )
        except Exception:
            logger.debug("追加最近聊天选择调试日志失败", exc_info=True)

    def task_running(name: str) -> bool:
        engine = get_engine(name)
        return engine is not None and engine.running

    def _ended_status(cfg: dict | None) -> str:
        """未结束态文案：从未启动过=未运行，跑过的按结果展示（已完成/已停止）。"""
        if not cfg or not str(cfg.get("last_start_time") or ""):
            return "未运行"
        return str(cfg.get("last_outcome") or "已完成")

    def _badge_color(running: bool, text: str) -> str:
        """状态徽标配色：排队中=橙，运行中=蓝，已完成=绿，其余=灰。"""
        if running:
            return "warning" if text.startswith("排队中") else "info"
        return "positive" if text.startswith("已完成") else "grey-6"

    def _status_text(name: str) -> str:
        engine = get_engine(name)
        if engine is None or not engine.running:
            return _ended_status(tasks.get(name))
        return engine.progress_text() or "运行中"

    def remove_task(name: str) -> None:
        if task_running(name):
            ui.notify(f"任务 #{name} 正在运行，请先停止再删除", type="warning")
            return
        tasks.pop(name, None)
        _GLOBAL_ENGINES.pop(engine_key(name), None)
        _GLOBAL_STATUS_CBS.pop(engine_key(name), None)
        _persist()
        render_tasks()

    def duplicate_task(
        name: str,
    ) -> None:  # tgs-io-allow: 一次性用户操作路径，单次毫秒级，非周期轮询
        cfg = tasks[name]
        account_select.value = list(cfg["accounts"])
        chat_input.value = str(cfg["chat_id"])
        interval_input.value = cfg["interval"]
        delete_input.value = cfg["delete_after"]
        total_input.value = cfg["total_count"]
        repeat_input.value = int(cfg.get("repeat_count") or 0)
        # 存储单位是秒，界面按分钟填写
        repeat_interval_input.value = int(cfg.get("repeat_interval") or 0) // 60
        phrases_input.value = "\n".join(cfg.get("custom_phrases") or [])
        for el in (
            account_select,
            chat_input,
            interval_input,
            delete_input,
            total_input,
            repeat_input,
            repeat_interval_input,
            phrases_input,
        ):
            el.update()
        ui.notify("已复制任务参数，可修改后点击「确定添加」", type="positive")
        open_add_dialog()

    async def start_task(name: str, set_status: Callable[[bool], None]) -> None:
        cfg = tasks[name]
        # 全局设置「账号被占用时直接报错」：账号与运行中任务重叠则拒绝启动
        try:
            task_service.TaskService.ensure_available(workdir, cfg["accounts"])
        except task_service.AccountBusyError as exc:
            ui.notify(str(exc), type="warning")
            return
        for other, ocfg in tasks.items():
            if (
                other != name
                and task_running(other)
                and set(cfg["accounts"]) & set(ocfg["accounts"])
            ):
                ui.notify(
                    f"账号已被运行中的任务 #{other} 占用（同一账号不能并行发消息），请先停止该任务",
                    type="warning",
                )
                return

        def _on_finish(_n: str = name) -> None:
            # 运行结束/停止：按启动时间计算执行时长并持久化，
            # 同时记录结束结果（自然跑完=已完成，手动/超时停止=已停止）
            cfg_done = tasks.get(_n)
            if cfg_done is not None and cfg_done.get("last_start_time"):
                if cfg_done.get("_start_ts"):
                    cfg_done["last_duration"] = format_duration(
                        time.time() - cfg_done["_start_ts"]
                    )
                cfg_done["last_outcome"] = (
                    "已停止" if cfg_done.pop("_stop_requested", None) else "已完成"
                )
                _persist()
            cb = _GLOBAL_STATUS_CBS.get(engine_key(_n)) or tasks.get(_n, {}).get(
                "_set_status"
            )
            if cb is not None:
                _apply_status(cb, False)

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
            phrases=list(cfg.get("custom_phrases") or []),
            repeat_count=int(cfg.get("repeat_count") or 0),
            repeat_interval=int(cfg.get("repeat_interval") or 0),
            recent_path=Path(workdir) / "random_chat_recent.json",
            recent_key=str(name),
            max_concurrent_accounts=load_account_parallel_limit(workdir),
            max_queue_entries=task_service.TaskService.queue_cap(workdir),
            reject_account_overlap=task_service.TaskService.reject_on_overlap(workdir),
        )
        if started:
            cfg["last_start_time"] = f"{datetime.now():%Y-%m-%d %H:%M:%S}"
            cfg["last_duration"] = ""
            cfg["_start_ts"] = start_ts
            cfg.pop("last_outcome", None)  # 重新跑：清掉上一轮的结束结果
            _persist()
            set_status(True)
            ui.notify(f"任务 #{name} 已启动", type="positive")
        else:
            ui.notify(f"任务 #{name} 正在运行或收尾中，请稍后再试", type="warning")

    async def stop_task(name: str, set_status: Callable[[bool], None]) -> None:
        engine = get_engine(name)
        if engine is not None and engine.running:
            # 标记停止原因，结束回调据此写入「已停止」而不是「已完成」；
            # 停止后由状态定时器显示「停止中」，收尾完成经 on_finish 回调置为结束结果
            cfg = tasks.get(name)
            if cfg is not None:
                cfg["_stop_requested"] = True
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
            # 目标群组框为空但最近聊天已选中：直接用下拉选中值（容错回填）
            chat_raw = str(chat_select.value)
            chat_input.value = chat_raw
            chat_input.update()
        chat_id = parse_chat_id(chat_raw)
        if chat_id is None:
            ui.notify("请填写目标群组 chat_id 或 @username", type="warning")
            return
        custom_phrases = parse_custom_phrases(phrases_input.value)
        name = str(store["seq"])
        store["seq"] += 1
        tasks[name] = {
            "accounts": accounts,
            "chat_id": chat_id,
            "interval": max(1, int(interval_input.value or 5)),
            # 0 或留空 = 不删除
            "delete_after": max(0, int(delete_input.value or 0)),
            "total_count": max(
                0, int(total_input.value if total_input.value is not None else 50)
            ),
            # 重复次数=首次之后的额外轮数；0 表示只执行一次
            "repeat_count": max(0, int(repeat_input.value or 0)),
            # 轮次间的等待时间：界面按分钟填写，落盘统一存秒
            # （等待期间全部账号已断开，不占用数据库）
            "repeat_interval": max(0, int(repeat_interval_input.value or 0)) * 60,
            "session_dir": str(Path(default_session_dir or ".")),
            # 空列表 = 发送时使用内置语库
            "custom_phrases": custom_phrases,
        }
        ensure_engine(name)
        _persist()
        render_tasks()
        add_dlg.close()
        # 创建后直接启动任务，无需再手动点击「启动」
        set_status = _GLOBAL_STATUS_CBS.get(engine_key(name))

        def _noop_status(_running: bool) -> None:
            pass

        await start_task(name, set_status or _noop_status)
        render_tasks()

    def render_tasks() -> None:
        task_list_container.clear()
        table_ref["table"] = None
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
            for name in sorted(
                tasks,
                key=lambda n: int(n) if str(n).isdigit() else 0,
                reverse=True,
            ):
                cfg = tasks[name]
                running_now = task_running(name)
                start_ts = cfg.get("_start_ts")
                duration_text = (
                    format_duration(time.time() - start_ts)
                    if running_now and start_ts
                    else (str(cfg.get("last_duration") or "") or "—")
                )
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
                        "total": str(cfg["total_count"])
                        if cfg["total_count"]
                        else "不限",
                        "repeat": (
                            f"{int(cfg.get('repeat_count') or 0)}次 / "
                            f"{format_wait(int(cfg.get('repeat_interval') or 0))}"
                            if int(cfg.get("repeat_count") or 0)
                            else "不重复"
                        ),
                        "phrases": phrase_pool_label(cfg),
                        "last_time": str(cfg.get("last_start_time") or "") or "—",
                        "duration": duration_text,
                        "status": _status_text(name),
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
            # 移动端卡片上的状态徽章（按任务名），状态回调同时更新表格行与卡片徽章
            card_badges: dict[str, ui.badge] = {}
            # 状态列渲染为彩色徽章：排队中=橙、运行中=蓝、已完成=绿、其余=灰
            # （状态文本可能带进度，用 startsWith 匹配）
            table.add_slot(
                "body-cell-status",
                '<q-td :props="props">'
                "<q-badge :color=\"props.row.status.startsWith('排队中') ? 'warning' : "
                "(props.row.status.startsWith('运行中') ? 'info' : "
                "(props.row.status.startsWith('已完成') ? 'positive' : 'grey-6'))\">"
                "{{ props.row.status }}</q-badge></q-td>",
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
                    cfg_now = tasks.get(n) or {}
                    text = "运行中" if running else _ended_status(cfg_now)
                    start_ts = cfg_now.get("_start_ts")
                    dur = (
                        format_duration(time.time() - start_ts)
                        if running and start_ts
                        else (str(cfg_now.get("last_duration") or "") or "—")
                    )
                    for r in table.rows:
                        if r["name"] == str(n):
                            r["status"] = text
                            r["duration"] = dur
                            try:
                                table.update()
                            except Exception:
                                logger.debug("刷新任务表格 UI 失败", exc_info=True)
                            break
                    badge = card_badges.get(str(n))
                    if badge is not None:
                        try:
                            badge.props(f"color={_badge_color(running, text)}")
                            badge.text = text
                            badge.update()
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

            def on_delete_event(e) -> None:
                row = e.args
                if isinstance(row, dict) and row.get("name"):
                    remove_task(str(row["name"]))

            table.on("startTask", on_start_event)
            table.on("stopTask", on_stop_event)
            table.on("copyTask", on_copy_event)
            table.on("deleteTask", on_delete_event)

            # —— 移动端（<=640px）卡片列表：信息竖排、操作按钮直接绑定 Python ——
            mobile_cards = ui.column().classes("w-full gap-2 tgs-mobile-cards")
            shown_rows = rows if mobile_state["show_all"] else rows[:5]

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
                    with ui.card().classes("w-full mobile-list-card border"):
                        with ui.row().classes(
                            "w-full items-center gap-2 no-wrap justify-between"
                        ):
                            ui.label(f"任务 #{n}").classes("text-base font-semibold")
                            badge = ui.badge(row["status"]).props(
                                f"color={_badge_color(running, row['status'])}"
                            )
                            card_badges[n] = badge
                        acc_summary, acc_full = list_field_summary(row["accounts"])
                        # 群组是单个标题（可能含逗号），按单项处理避免误切分
                        chat_summary, chat_full = list_field_summary([row["chat"]])
                        mobile_card_fields(
                            [
                                ("账号", acc_summary, True, True, acc_full),
                                ("群组", chat_summary, True, True, chat_full),
                                ("间隔", row["interval"]),
                                ("删除延迟", row["delete_after"]),
                                ("账号条数", row["total"]),
                                ("语库", row["phrases"]),
                                ("重复", row["repeat"]),
                                ("执行时长", row["duration"]),
                                ("执行时间", row["last_time"], True),
                            ]
                        )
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
                                on_click=lambda nn=n: remove_task(nn),
                            ).props("flat dense color=negative")
                if len(rows) > 5:
                    if mobile_state["show_all"]:
                        ui.button(
                            "收起",
                            on_click=lambda: (
                                mobile_state.update(show_all=False),
                                render_tasks(),
                            ),
                        ).props("flat dense").classes("w-full")
                    else:
                        ui.button(
                            f"展开更多（共 {len(rows)} 条）",
                            on_click=lambda: (
                                mobile_state.update(show_all=True),
                                render_tasks(),
                            ),
                        ).props("flat dense").classes("w-full")

            for name in list(tasks):
                set_status = make_set_status(str(name))
                tasks[name]["_set_status"] = set_status
                _GLOBAL_STATUS_CBS[engine_key(name)] = set_status

    ui.add_head_html(_RECORDS_STYLE)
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
        ui.textarea(
            placeholder="随手记录，内容自动保存",
            value=memo_text["value"],
        ).classes("w-full").props("borderless autogrow").on_value_change(
            _on_memo_change
        ).on("blur", lambda _e: _flush_memo())

    # —— 开奖记录表：全部可编辑输入框，防抖自动保存，失焦立即保存 ——
    records_field = "random_chat_records"
    record_keys = ("account", "chat", "sent", "total", "time")
    record_labels = ("账号", "群组", "已发", "总计", "开奖时间")

    def _empty_record() -> Dict[str, str]:
        return dict.fromkeys(record_keys, "")

    def _parse_stored_records(raw) -> Optional[List[Dict[str, str]]]:
        if raw is None:
            return None
        try:
            data = json.loads(str(raw))
        except (ValueError, TypeError):
            return None
        if not isinstance(data, list):
            return None
        return [
            {key: str(item.get(key) or "") for key in record_keys}
            for item in data
            if isinstance(item, dict)
        ]

    def _migrate_from_memo() -> List[Dict[str, str]]:
        """把备忘录中「账号 群组 已发/总计 开奖时间」格式的旧记录迁入表格。"""
        memo = str(state_cache.get_setting(workdir, "random_chat_memo", "") or "")
        return parse_memo_record_lines(memo)

    def _load_records() -> Tuple[List[Dict[str, str]], bool]:
        rows = _parse_stored_records(
            state_cache.get_setting(workdir, records_field, None)
        )
        # 首次使用或表中全为空行时，把备忘录里的旧记录迁移过来
        if rows is None or (len(rows) == 1 and not any(rows[0].values())):
            migrated = _migrate_from_memo()
            if migrated:
                return migrated, True
            if rows is None:
                return [_empty_record()], True
        return rows, False

    records, records_dirty = _load_records()
    record_task: Dict[str, Optional[asyncio.Task]] = {"handle": None}

    def _records_payload() -> str:
        return json.dumps(records, ensure_ascii=False)

    async def _persist_records() -> None:
        await asyncio.sleep(0.8)
        await asyncio.to_thread(
            state_cache.update_settings,
            workdir,
            **{records_field: _records_payload()},
        )

    def _cancel_record_task() -> None:
        handle = record_task.get("handle")
        if handle is not None and not handle.done():
            handle.cancel()
        record_task["handle"] = None

    def _flush_records() -> None:
        _cancel_record_task()
        asyncio.create_task(
            asyncio.to_thread(
                state_cache.update_settings,
                workdir,
                **{records_field: _records_payload()},
            )
        )

    def _schedule_records() -> None:
        _cancel_record_task()
        record_task["handle"] = asyncio.create_task(_persist_records())

    def _on_cell_change(rec: Dict[str, str], key: str, value) -> None:
        rec[key] = str(value or "")
        _schedule_records()

    def _add_record() -> None:
        records.append(_empty_record())
        render_records()
        _flush_records()

    def _remove_record(index: int) -> None:
        if 0 <= index < len(records):
            del records[index]
        render_records()
        _flush_records()

    def _copy_record(index: int) -> None:
        if 0 <= index < len(records):
            # 复制到原行下方，方便在原记录基础上微调
            records.insert(index + 1, dict(records[index]))
        render_records()
        _flush_records()

    def render_records() -> None:
        records_container.clear()
        with records_container:
            if not records:
                ui.label("还没有记录，点击上方「添加一行」开始").classes("tgs-empty")
                return
            with ui.element("div").classes("tgs-records"):
                with ui.element("div").classes("tgs-records-head"):
                    for label in record_labels:
                        ui.label(label)
                    ui.element("span")
                for index, rec in enumerate(records):
                    with ui.element("div").classes("tgs-record-row"):
                        with ui.element("div").classes("tgs-record-fields"):
                            for key in record_keys:
                                with ui.element("div").classes("tgs-record-cell"):
                                    ui.input(
                                        value=rec[key],
                                        on_change=lambda e, r=rec, k=key: (
                                            _on_cell_change(r, k, e.value)
                                        ),
                                    ).classes("w-full tgs-record-input").props(
                                        "outlined dense"
                                    ).on("blur", lambda _e: _flush_records())
                        with ui.element("div").classes("tgs-record-actions"):
                            ui.button(
                                icon="content_copy",
                                on_click=lambda i=index: _copy_record(i),
                            ).props("flat round dense color=primary").tooltip(
                                "复制这一行"
                            )
                            ui.button(
                                icon="delete_outline",
                                on_click=lambda i=index: _remove_record(i),
                            ).props("flat round dense color=negative").tooltip(
                                "删除这一行"
                            )

    with ui.card().classes("w-full tgs-records-card"):
        with ui.row().classes("w-full items-center justify-between gap-2 no-wrap"):
            ui.label("开奖记录").classes("font-semibold")
            ui.button("添加一行", icon="add", on_click=_add_record).props(
                "flat dense color=primary"
            )
        records_container = ui.column().classes("w-full gap-2")
    render_records()
    if records_dirty:
        # 迁移出的数据立即落库，避免每次刷新重复解析备忘录
        _flush_records()

    task_list_container = ui.column().classes("w-full gap-2")
    # 移动端卡片列表的展开状态（render_tasks 每次全量重建）
    mobile_state = {"show_all": False}

    # —— 共用日志 ——
    ui.separator()

    def clear_log() -> None:
        log_buf.clear()
        _seen["n"] = len(log_buf)
        send_log.clear()

    def copy_log() -> None:
        if not log_buf:
            ui.notify("暂无可复制的日志", type="warning")
            return
        copy_text_to_clipboard("\n".join(log_buf))
        ui.notify(f"已复制 {len(log_buf)} 行日志", type="positive")

    fullscreen_on = False

    def toggle_fullscreen() -> None:
        """切换共用日志全屏态：日志区 fixed 铺满视口，右上角显示退出按钮。"""
        nonlocal fullscreen_on
        fullscreen_on = not fullscreen_on
        if fullscreen_on:
            send_log.classes(add="tgs-page-log-fullscreen")
            exit_full_btn.classes(add="tgs-log-exit-visible")
        else:
            send_log.classes(remove="tgs-page-log-fullscreen")
            exit_full_btn.classes(remove="tgs-log-exit-visible")
        send_log.update()
        exit_full_btn.update()

    with ui.row().classes("w-full items-center justify-between"):
        ui.label("共用日志（所有任务）").classes("font-semibold")
        with ui.row().classes("gap-1 items-center"):
            ui.button(icon="content_copy", on_click=copy_log).props(
                "flat round dense"
            ).tooltip("一键复制日志")
            ui.button(icon="delete_outline", on_click=clear_log).props(
                "flat round dense"
            ).tooltip("清空日志")
            ui.button(icon="fullscreen", on_click=toggle_fullscreen).props(
                "flat round dense"
            ).tooltip("全屏显示")
    send_log = ui.log(max_lines=1000).classes("w-full h-40")
    log_buf = _GLOBAL_LOGS.setdefault(wd_key, [])
    _seen = {"n": len(log_buf)}
    # 退出全屏悬浮按钮：仅全屏时 fixed 显示在视口右上角，平时不占布局
    exit_full_btn = (
        ui.button(icon="close", on_click=toggle_fullscreen)
        .props("flat round dense unelevated")
        .classes("tgs-log-exit-full")
    )

    for line in log_buf:
        try:
            send_log.push(line)
        except Exception:
            logger.debug("回放历史日志到界面日志区失败", exc_info=True)

    client = ui.context.client

    async def _poll_loop() -> None:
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
                # 刷新运行中任务的进度状态列（如 "运行中 (18/100)"）与实时执行时长
                table = table_ref["table"]
                if table is not None:
                    try:
                        changed = False
                        for r in table.rows:
                            n = str(r.get("name") or "")
                            if n in tasks:
                                new_status = _status_text(n)
                                if r.get("status") != new_status:
                                    r["status"] = new_status
                                    changed = True
                                cfg_now = tasks[n]
                                start_ts = cfg_now.get("_start_ts")
                                if start_ts and task_running(n):
                                    dur = format_duration(time.time() - start_ts)
                                    if r.get("duration") != dur:
                                        r["duration"] = dur
                                        changed = True
                        if changed:
                            table.update()
                    except Exception:
                        logger.debug("轮询刷新任务表格 UI 失败", exc_info=True)
                if _seen["n"] > len(log_buf):
                    _seen["n"] = len(log_buf)
                new_lines = log_buf[_seen["n"] :]
                if not new_lines:
                    continue
                _seen["n"] = len(log_buf)
                with client:
                    for line in new_lines:
                        try:
                            send_log.push(line)
                        except Exception:
                            logger.debug("推送新日志到界面日志区失败", exc_info=True)
            except Exception:
                failures += 1
                logger.exception("随机聊天面板轮询刷新失败（连续 %s 次）", failures)

    create_poll_task(_poll_loop(), name="random-chat-poll", client=client)

    # —— 添加任务弹窗 ——
    with (
        ui.dialog().props("transition-show=fade transition-hide=fade") as add_dlg,
        ui.card().classes("w-full max-w-3xl tgs-dialog-card"),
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
            ).classes("min-w-[320px]")
            chat_select = ui.select(
                label="或从最近聊天选择",
                options=[],
                with_input=True,
                on_change=_on_chat_pick,
            ).classes("min-w-[280px]")
            interval_input = ui.number(
                label="发送间隔（秒）", value=5, min=1, max=3600, format="%d"
            ).classes("w-36")
            delete_input = ui.number(
                label="删除延迟（秒，0或空=不删除）",
                value=20,
                min=0,
                max=86400,
                format="%d",
            ).classes("w-36")
            total_input = ui.number(
                label="每账号发送条数（0=不限）",
                value=50,
                min=0,
                max=1000000,
                format="%d",
            ).classes("w-48")

        with ui.row().classes("items-end w-full gap-3 flex-wrap"):
            repeat_input = ui.number(
                label="重复次数（0=不重复）",
                value=0,
                min=0,
                max=1000,
                format="%d",
            ).classes("w-40")
            repeat_interval_input = ui.number(
                label="重复间隔（分钟）",
                value=30,
                min=0,
                max=10080,
                format="%d",
            ).classes("w-40")
            ui.label("首次完成并断开账号后等待，再执行下一轮。").classes(
                "text-xs text-gray-500 flex-1 min-w-[240px]"
            )

        phrases_input = (
            ui.textarea(
                label=f"本任务语库（每行一条，留空则使用内置 {len(PHRASES)} 条语库）",
                placeholder="例如：\n今天天气不错\n群里挺热闹啊\n学到了学到了",
            )
            .classes("w-full")
            .props("outlined autogrow")
        )

        ui.label("间隔建议不少于 5 秒；同一账号不可并行运行。").classes(
            "text-xs text-amber-600"
        )
        with ui.row().classes("w-full justify-end tgs-dialog-footer"):
            ui.button("取消", on_click=add_dlg.close).props("flat")
            ui.button("确定添加", color="primary", on_click=on_add_task)

    def open_add_dialog() -> None:
        # 打开弹窗前重读本地账号/群组缓存，替代原来的「刷新账号/群组」按钮
        refresh_options()
        add_dlg.open()

    refresh_options()
    render_tasks()
    return refresh_options
