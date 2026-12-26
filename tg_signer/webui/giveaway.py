"""自动抽奖标签页：监控指定频道中的 t.me/<bot>?start=<参数> 抽奖链接并自动参与。

任务分三种类型：频道/群组扫描、百宝箱扫描（直接扫机器人私聊的已达标消息）、
中奖扫描（只回扫机器人私聊的中奖通知，不参与抽奖）。
触发方式：任务启动时扫描一次历史消息并完成参与，扫描完成后任务结束。
账号会话/授权检测/从 TG 更新对话列表等能力复用 random_chat 模块。
"""

import asyncio
import json
import logging
import re
import time
from datetime import datetime
from html import escape
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set, Tuple

from nicegui import ui

from tg_signer.core import get_client, safe_disconnect
from tg_signer.giveaway_core import (
    DEFAULT_ACCOUNT_QPS,
    DEFAULT_GLOBAL_QPS,
    DEFAULT_MAX_CONCURRENT_ACCOUNTS,
    DEFAULT_RESOLVE_PER_MINUTE,
    DEFAULT_SCAN_CAP,
    EXPIRED_STOP_STREAK,
    JOIN_DAILY_CAP,
    JOIN_FLOOD_BUFFER,
    JOIN_HOURLY_CAP,
    JOIN_PACE_RANGE,
    RESOLVE_PACE_RANGE,
    UNACTIONABLE_COOLDOWN,
    WIN_SWEEP_LIMIT,
)
from tg_signer.giveaway_parsing import (
    DEFAULT_KEYWORDS,
    extract_win_prize,
    win_alert_text,
)
from tg_signer.locks import file_lock
from tg_signer.utils import atomic_write_json
from tg_signer.webui import account_queue, state_cache
from tg_signer.webui.activity import (
    create_poll_task,
    is_client_alive,
    poll_delay,
    should_poll,
)
from tg_signer.webui.auto_leave import create_auto_leave_task, run_auto_leave_task
from tg_signer.webui.common import (
    COPY_LOG_MAX_LINES,
    add_dialog_close_button,
    attach_select_all,
    build_debug_report,
    copy_text_to_clipboard,
    format_duration,
    mobile_card_fields,
    pretty_json,
    read_file_tail,
    with_select_all,
)
from tg_signer.webui.components import LogPanel, copy_log_lines
from tg_signer.webui.data import load_user_infos
from tg_signer.webui.giveaway_process import GiveawayTaskRunner
from tg_signer.webui.random_chat import (
    build_account_options,
    list_session_names,
    parse_chat_id,
    schedule_auth_checks,
)
from tg_signer.webui.store import runtime as store_runtime

logger = logging.getLogger(__name__)

_GLOBAL_ENGINES: Dict[str, GiveawayTaskRunner] = {}
_GLOBAL_LOGS: Dict[str, List[str]] = {}
_GLOBAL_STATUS_CBS: Dict[str, Callable[[bool], None]] = {}
# 已删除的任务编号（按 workdir）：落盘合并时不再从磁盘捡回，
# 避免其它页面持有的旧快照把刚删除的任务复活
_GLOBAL_REMOVED: Dict[str, set] = {}

# 日志文件达到该大小后滚动为 *.1，避免超限后静默停止落盘
LOG_FILE_MAX_BYTES = 2_000_000


def append_log_file(log_file: Path, line: str) -> None:
    """追加一行日志；文件超过上限时先滚动，保证新日志始终能落盘。"""
    if log_file.exists() and log_file.stat().st_size >= LOG_FILE_MAX_BYTES:
        backup = log_file.with_name(log_file.name + ".1")
        try:
            if backup.exists():
                backup.unlink()
            log_file.replace(backup)
        except OSError:
            logger.debug("滚动抽奖日志失败", exc_info=True)
    with open(log_file, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def stop_all_giveaway_tasks(workdir) -> int:
    """停止当前工作目录下所有运行中的抽奖子进程，返回请求停止的数量。"""
    prefix = f"{Path(workdir).resolve()}|"
    count = 0
    for key, engine in list(_GLOBAL_ENGINES.items()):
        if not key.startswith(prefix) or engine is None or not engine.running:
            continue
        try:
            # 排队中的账号也计入 running，stop() 会一并取消
            engine.stop()
            count += 1
        except Exception:
            logger.debug("停止自动抽奖任务失败", exc_info=True)
    return count


_TASKS_FILE = "giveaway_tasks.json"
# 任务来源类型：channel=监控频道/群组消息，bot=直接监控抽奖机器人私聊，
# win=只回扫机器人私聊的中奖通知（不参与抽奖）
SOURCE_CHANNEL = "channel"
SOURCE_BOT = "bot"
SOURCE_WIN = "win"
SOURCE_TYPE_LABELS = {
    SOURCE_CHANNEL: "频道/群组",
    SOURCE_BOT: "百宝箱扫描",
    SOURCE_WIN: "中奖扫描",
}


def giveaway_source_type(cfg: dict) -> str:
    """任务的来源类型，缺省/非法值回退频道/群组。"""
    source_type = str(cfg.get("source_type") or SOURCE_CHANNEL)
    return source_type if source_type in SOURCE_TYPE_LABELS else SOURCE_CHANNEL


def giveaway_type_label(cfg: dict) -> str:
    """任务列表/组合任务展示用的类型名称（三种来源之一）。"""
    return SOURCE_TYPE_LABELS[giveaway_source_type(cfg)]


# 回扫进度文案形如「中奖回扫 (3/19)」「中奖回扫完成 (19/19)」
_SWEEP_PROGRESS_RE = re.compile(r"\((\d+)/(\d+)\)")


def summarize_win_sweep_text(text: str) -> str:
    """把中奖回扫进度（可能含多账号多段进度）汇总为一条总进度。"""
    pairs = _SWEEP_PROGRESS_RE.findall(str(text or ""))
    if not pairs:
        return str(text or "").strip()
    done = sum(int(a) for a, _ in pairs)
    total = sum(int(b) for _, b in pairs)
    if total <= 0:
        return str(text or "").strip()
    return f"已回扫 {done}/{total} 个 bot"


# 百宝箱机器人任务默认关键词与回扫条数（已达标消息才可点「点击参与抽奖」）
BAIBAOXIANG_KEYWORD = "您已获得抽奖资格（已达标）"
BAIBAOXIANG_SCAN_LIMIT = 200
# 账号未加入监控对象且自动加入失败的提醒（持久化，加入成功后自动消除）
JOIN_ALERTS_FILE = "webui_join_alerts.json"
JOIN_ALERTS_MAX = 200
# 抽奖过程中记录的未完成口令发言任务（持久化，口令发送成功后自动消除）
SPEAK_ALERTS_FILE = "webui_speak_alerts.json"
SPEAK_ALERTS_MAX = 200
# 口令重试日志（持久化，消息中心「显示日志」弹窗查看；刷新页面、重启服务后仍保留）
SPEAK_RETRY_LOGS_FILE = "webui_speak_retry_logs.json"
SPEAK_RETRY_LOGS_MAX_KEYS = 100
SPEAK_RETRY_LOGS_MAX_LINES = 200
# 批量「重发口令」执行日志（纯文本逐行追加，消息中心点「重发中 x/y」查看）
SPEAK_RETRY_BATCH_LOG_FILE = "webui_speak_retry_batch.log"
SPEAK_RETRY_BATCH_LOG_MAX_BYTES = 512_000
SPEAK_RETRY_BATCH_LOG_KEEP_LINES = 1000
# 报名成功后仍未达标的发言数任务（持久化，消息中心提示还需发言条数）
SPEECH_ALERTS_FILE = "webui_speech_alerts.json"
SPEECH_ALERTS_MAX = 200
# 发言提醒兜底有效期（天）：既没有开奖时间、又没等到「已结束」信号的旧提醒
# 超过该天数后不再展示，避免早已结束的抽奖一直提示「还需发言 N 条」
SPEECH_ALERT_TTL_DAYS = 30
# 置顶抽奖帖点击「参与抽奖」弹窗提示发言数不够（参与失败）的提醒
SPEECH_INSUFFICIENT_ALERTS_FILE = "webui_speech_insufficient_alerts.json"
SPEECH_INSUFFICIENT_ALERTS_MAX = 200
# 中奖提醒（bot 私聊识别到中奖消息，持久化，不清除仅限量）
WIN_ALERTS_FILE = "webui_win_alerts.json"
WIN_ALERTS_MAX = 200
# 账号已加入频道/群组达到 Telegram 上限的提醒（持久化，按账号去重）
CHANNELS_FULL_ALERTS_FILE = "webui_channels_full_alerts.json"
CHANNELS_FULL_ALERTS_MAX = 200
# 单频道扫描达到上限的提醒（持久化，按账号+频道去重，只保留最新一条）
SCAN_CAP_ALERTS_FILE = "webui_scan_cap_alerts.json"
SCAN_CAP_ALERTS_MAX = 200
# bot 回复的加入频道清单只有名称、没有可加入链接（无法加入也无法报名）的提醒
CHECKLIST_UNACTIONABLE_ALERTS_FILE = "webui_checklist_unactionable_alerts.json"
CHECKLIST_UNACTIONABLE_ALERTS_MAX = 200
# 中奖提醒全局设置（消息中心配置，所有任务共用）：转发目标 + Server酱 SendKey
WIN_SETTINGS_FILE = "webui_win_settings.json"


class _AlertStore:
    """提醒列表的 JSON 持久化（统一格式：{"alerts": [...]}，超限截断）。

    多类提醒（加入失败/未完成口令/未达标发言/中奖/频道已满）字段不同，
    但读写逻辑一致，统一收敛到这里，避免重复实现。
    """

    def __init__(self, filename: str, limit: int, label: str) -> None:
        self.filename = filename
        self.limit = limit
        self.label = label
        # mtime 指纹缓存：消息中心/未读徽标每 10s 轮询读取，避免重复读盘解析
        self._cache: Optional[Tuple[Path, Optional[Tuple[int, int]], List[dict]]] = None

    @staticmethod
    def _fingerprint(path: Path) -> Optional[Tuple[int, int]]:
        try:
            st = path.stat()
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size)

    def load(self, workdir) -> List[dict]:
        path = Path(workdir) / self.filename
        fingerprint = self._fingerprint(path)
        cached = self._cache
        if cached is not None and cached[0] == path and cached[1] == fingerprint:
            return list(cached[2])
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            alerts = data.get("alerts") if isinstance(data, dict) else None
            entries = [a for a in (alerts or []) if isinstance(a, dict)]
        except FileNotFoundError:
            entries = []
        except (OSError, ValueError):
            logger.debug("读取%s文件失败", self.label, exc_info=True)
            entries = []
        self._cache = (path, fingerprint, entries)
        return list(entries)

    def save(self, workdir, alerts: List[dict]) -> None:
        # 单写者假设：提醒只由 WebUI 主进程（抽奖事件回调）追加，子进程不写，
        # 因此未加文件锁；若子进程也需要写提醒，需改成读改写 + file_lock。
        path = Path(workdir) / self.filename
        kept = alerts[: self.limit]
        try:
            atomic_write_json(path, {"alerts": kept})
        except OSError:
            logger.debug("写入%s文件失败", self.label, exc_info=True)
            return
        self._cache = (path, self._fingerprint(path), kept)
        # 提醒变更：订阅该域的徽标/消息中心立即刷新（不依赖 10 秒轮询）
        store_runtime.notify(store_runtime.DOMAIN_ALERTS)


_JOIN_ALERTS = _AlertStore(JOIN_ALERTS_FILE, JOIN_ALERTS_MAX, "加入失败提醒")
_SPEAK_ALERTS = _AlertStore(SPEAK_ALERTS_FILE, SPEAK_ALERTS_MAX, "未完成发言任务")
_SPEECH_ALERTS = _AlertStore(SPEECH_ALERTS_FILE, SPEECH_ALERTS_MAX, "未达标发言数任务")
_SPEECH_INSUFFICIENT_ALERTS = _AlertStore(
    SPEECH_INSUFFICIENT_ALERTS_FILE, SPEECH_INSUFFICIENT_ALERTS_MAX, "发言数不够提醒"
)
_WIN_ALERTS = _AlertStore(WIN_ALERTS_FILE, WIN_ALERTS_MAX, "中奖提醒")
_CHANNELS_FULL_ALERTS = _AlertStore(
    CHANNELS_FULL_ALERTS_FILE, CHANNELS_FULL_ALERTS_MAX, "频道已满提醒"
)
_SCAN_CAP_ALERTS = _AlertStore(
    SCAN_CAP_ALERTS_FILE, SCAN_CAP_ALERTS_MAX, "扫描上限提醒"
)
_CHECKLIST_UNACTIONABLE_ALERTS = _AlertStore(
    CHECKLIST_UNACTIONABLE_ALERTS_FILE,
    CHECKLIST_UNACTIONABLE_ALERTS_MAX,
    "清单无法解析提醒",
)


def load_join_alerts(workdir) -> List[dict]:
    return _JOIN_ALERTS.load(workdir)


def save_join_alerts(workdir, alerts: List[dict]) -> None:
    _JOIN_ALERTS.save(workdir, alerts)


def format_join_alert(a: dict, title_map: Dict[str, str]) -> str:
    chat = str(a.get("chat") or "")
    title = title_map.get(chat)
    disp = f"{title} ({chat})" if title else chat
    return (
        f"账号 {a.get('account')} 未加入监控对象「{disp}」"
        f"且自动加入失败：{a.get('error')}（{a.get('time')}）"
    )


def load_speak_alerts(workdir) -> List[dict]:
    return _SPEAK_ALERTS.load(workdir)


def save_speak_alerts(workdir, alerts: List[dict]) -> None:
    _SPEAK_ALERTS.save(workdir, alerts)


def format_speak_alert(a: dict) -> str:
    password = str(a.get("password") or "")
    pwd_disp = f"「{password}」" if password else ""
    return (
        f"账号 {a.get('account')} 口令发言未完成：群组「{a.get('group')}」"
        f"需发送口令{pwd_disp}，原因：{a.get('error')}（{a.get('time')}）"
    )


def remove_speak_alert(workdir, alert: dict) -> None:
    """重试成功后移除提醒；键与任务发口令成功时的消除键保持一致。"""
    key = _alert_key(alert, SPEAK_ALERT_KEY)
    save_speak_alerts(
        workdir, _drop_alert(load_speak_alerts(workdir), SPEAK_ALERT_KEY, key)
    )


# 口令重试日志缓存（键 -> 行列表）：消息中心每 10s 轮询读取，
# 用 mtime 指纹避免每次刷新都重新读盘解析（同 _AlertStore 的做法）
_SPEAK_RETRY_LOGS_CACHE: Optional[
    Tuple[Path, Optional[Tuple[int, int]], Dict[str, List[str]]]
] = None


def speak_retry_log_key(alert: dict) -> str:
    """日志键与提醒键一致（账号|群组|口令），同一提醒的历次重试日志归到一起。"""
    return _alert_key(alert, SPEAK_ALERT_KEY)


def load_speak_retry_logs(
    workdir,
) -> Dict[str, List[str]]:  # tgs-io-allow: 失败重试记录为小 JSON，仅失败时读写
    global _SPEAK_RETRY_LOGS_CACHE
    path = Path(workdir) / SPEAK_RETRY_LOGS_FILE
    try:
        st = path.stat()
        fingerprint: Optional[Tuple[int, int]] = (st.st_mtime_ns, st.st_size)
    except OSError:
        fingerprint = None
    cached = _SPEAK_RETRY_LOGS_CACHE
    if cached is not None and cached[0] == path and cached[1] == fingerprint:
        return {k: list(v) for k, v in cached[2].items()}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        raw = data.get("logs") if isinstance(data, dict) else None
        logs = (
            {
                str(k): [str(line) for line in v]
                for k, v in raw.items()
                if isinstance(v, list)
            }
            if isinstance(raw, dict)
            else {}
        )
    except FileNotFoundError:
        logs = {}
    except (OSError, ValueError):
        logger.debug("读取口令重试日志失败", exc_info=True)
        logs = {}
    _SPEAK_RETRY_LOGS_CACHE = (path, fingerprint, logs)
    return {k: list(v) for k, v in logs.items()}


def _save_speak_retry_logs(
    workdir, logs: Dict[str, List[str]]
) -> None:  # tgs-io-allow: 失败重试记录为小 JSON，仅失败时读写
    global _SPEAK_RETRY_LOGS_CACHE
    path = Path(workdir) / SPEAK_RETRY_LOGS_FILE
    try:
        atomic_write_json(path, {"logs": logs})
    except OSError:
        logger.debug("写入口令重试日志失败", exc_info=True)
        return
    try:
        st = path.stat()
        fingerprint: Optional[Tuple[int, int]] = (st.st_mtime_ns, st.st_size)
    except OSError:
        fingerprint = None
    _SPEAK_RETRY_LOGS_CACHE = (path, fingerprint, logs)


def append_speak_retry_log(workdir, alert: dict, message: str) -> None:
    """追加一行重试日志（带时间戳）并落盘。

    键数超限时淘汰最久未活动的键、单键行数超限时截断最早行，
    防止长期运行后日志文件无限膨胀。写盘失败只记 debug，不影响重试流程。
    """
    key = speak_retry_log_key(alert)
    if not key.strip("|"):
        return
    logs = load_speak_retry_logs(workdir)
    lines = logs.pop(key, [])
    lines.append(f"{_alert_time()} {message}")
    del lines[:-SPEAK_RETRY_LOGS_MAX_LINES]
    # 重新插入键（dict 保持插入顺序），淘汰时最久未活动的键排在最前
    logs[key] = lines
    while len(logs) > SPEAK_RETRY_LOGS_MAX_KEYS:
        logs.pop(next(iter(logs)))
    _save_speak_retry_logs(workdir, logs)


async def _find_chat_by_title(client, title: str) -> Optional[int]:
    """按群名在账号已加入会话中精确匹配 chat id（重试口令的兜底路径）。"""
    target = (title or "").strip()
    if not target:
        return None
    try:
        async for dlg in client.get_dialogs(limit=300):
            chat = getattr(dlg, "chat", None)
            if (getattr(chat, "title", "") or "").strip() != target:
                continue
            chat_id = getattr(chat, "id", None)
            if chat_id is not None:
                return chat_id
    except Exception:
        logger.debug("重试口令时按群名匹配会话失败", exc_info=True)
    return None


async def retry_speak_alert(workdir, alert: dict) -> Tuple[bool, str]:
    """消息中心「重试」：用提醒里的账号/目标重新发送口令。

    优先按原始发送目标发送；目标缺失或失效时按群名匹配已加入会话兜底
    （与引擎发送失败时的兜底一致）。返回 (是否成功, 提示文案)，
    成功后由调用方移除该提醒，失败则保留提醒便于再次重试。
    """
    account = str(alert.get("account") or "").strip()
    group = str(alert.get("group") or "").strip()
    password = str(alert.get("password") or "")
    if not account or not group or not password:
        return False, "提醒缺少账号/群组/口令，无法重试"
    session_dir = Path(str(alert.get("session_dir") or "."))
    raw_target = str(alert.get("target") or "").strip()
    retry_key = str(session_dir.joinpath(account).resolve())
    if retry_key in _SPEAK_RETRY_IN_FLIGHT:
        append_speak_retry_log(workdir, alert, "重试被拒绝：上一次重试仍在进行中")
        return False, f"账号 {account} 正在重试中，请等待上一次重试结束后再试"
    _SPEAK_RETRY_IN_FLIGHT.add(retry_key)
    client = None
    append_speak_retry_log(
        workdir,
        alert,
        f"开始重试：账号 {account} · 群组「{group}」，"
        + (f"目标 {raw_target}" if raw_target else "未记录目标，将按群名匹配"),
    )
    try:
        client = get_client(account, workdir=str(session_dir), reuse=False)
        append_speak_retry_log(workdir, alert, "正在连接账号会话…")
        if not await asyncio.wait_for(client.connect(), timeout=30):
            append_speak_retry_log(workdir, alert, "会话未授权，重试失败")
            return False, f"账号 {account} 会话未授权，请先重新登录"
        try:
            if not raw_target:
                raise ValueError("提醒未记录口令群组链接")
            target = parse_chat_id(raw_target) or raw_target
            append_speak_retry_log(workdir, alert, f"按原始目标 {target} 发送口令…")
            await asyncio.wait_for(client.send_message(target, password), timeout=60)
            append_speak_retry_log(workdir, alert, "口令发送成功")
        except Exception as exc:
            append_speak_retry_log(
                workdir,
                alert,
                f"按原始目标发送失败（{exc}），改按群名「{group}」匹配会话",
            )
            chat_id = await _find_chat_by_title(client, group)
            if chat_id is None:
                raise
            append_speak_retry_log(
                workdir, alert, f"匹配到会话 {chat_id}，重新发送口令…"
            )
            await asyncio.wait_for(client.send_message(chat_id, password), timeout=60)
            append_speak_retry_log(workdir, alert, "口令发送成功（群名兜底）")
    except Exception as exc:
        logger.debug("重试发送口令失败", exc_info=True)
        append_speak_retry_log(workdir, alert, f"重试失败：{exc}")
        return False, f"重试发送口令失败：{exc}"
    finally:
        _SPEAK_RETRY_IN_FLIGHT.discard(retry_key)
        if client is not None:
            try:
                await safe_disconnect(client)
            except Exception:
                # 兜底断连失败不能影响重试结果提示
                logger.debug("重试后断开客户端失败", exc_info=True)
    return True, f"已在「{group}」重新发送口令「{password}」"


def append_speak_batch_log(
    workdir, message: str
) -> str:  # tgs-io-allow: 批量重发时单行追加，耗时 <1ms
    """追加一行批量重发日志，返回带时间戳的整行供界面实时展示。"""
    line = f"{_alert_time()} {message}"
    path = Path(workdir) / SPEAK_RETRY_BATCH_LOG_FILE
    try:
        if path.exists() and path.stat().st_size >= SPEAK_RETRY_BATCH_LOG_MAX_BYTES:
            kept = path.read_text(encoding="utf-8").splitlines()[
                -SPEAK_RETRY_BATCH_LOG_KEEP_LINES:
            ]
            path.write_text("\n".join(kept) + "\n", encoding="utf-8")
        with open(path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        logger.debug("写入批量重发日志失败", exc_info=True)
    return line


def load_speak_batch_log(
    workdir, limit: int = SPEAK_RETRY_BATCH_LOG_KEEP_LINES
) -> List[str]:  # tgs-io-allow: 仅在用户打开重发日志弹窗时读取
    path = Path(workdir) / SPEAK_RETRY_BATCH_LOG_FILE
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    except OSError:
        logger.debug("读取批量重发日志失败", exc_info=True)
        return []
    return lines[-limit:]


async def retry_all_speak_alerts(
    workdir,
    alerts: Optional[List[dict]] = None,
    on_progress: Optional[Callable[[int, int], None]] = None,
    on_log: Optional[Callable[[str], None]] = None,
) -> Tuple[int, List[str]]:
    """批量重发：按传入提醒顺序串行重发口令，成功即消除该提醒。

    alerts 为空时取当前全部口令提醒（旧的「一键重发」行为）；消息中心
    「待发口令」弹窗会传入勾选后的子集。串行执行以复用 retry_speak_alert
    的账号级重试锁（并发会撞 session 数据库锁并阻塞事件循环）；
    on_progress(当前序号, 总数) 用于界面进度，on_log(带时间戳的行) 用于
    界面实时展示并同步落盘批量重发日志。
    返回 (成功条数, 失败详情列表，每项「群组：原因」)。
    """
    if alerts is None:
        alerts = load_speak_alerts(workdir)
    total = len(alerts)
    ok_count = 0
    failures: List[str] = []

    def _log(text: str) -> None:
        line = append_speak_batch_log(workdir, text)
        if on_log is not None:
            on_log(line)

    for idx, alert in enumerate(alerts, 1):
        if on_progress is not None:
            on_progress(idx, total)
        _log(
            f"[{idx}/{total}] 账号 {alert.get('account') or ''}"
            f"「{alert.get('group') or ''}」开始重发口令"
        )
        ok, detail = await retry_speak_alert(workdir, alert)
        if ok:
            remove_speak_alert(workdir, alert)
            ok_count += 1
            _log(f"[{idx}/{total}] 成功：{detail}")
        else:
            failures.append(f"{alert.get('group') or ''}：{detail}")
            _log(f"[{idx}/{total}] 失败：{detail}")
    _log(f"重发结束：成功 {ok_count} 条，失败 {len(failures)} 条")
    return ok_count, failures


def load_speech_alerts(workdir) -> List[dict]:
    return _SPEECH_ALERTS.load(workdir)


def save_speech_alerts(workdir, alerts: List[dict]) -> None:
    _SPEECH_ALERTS.save(workdir, alerts)


def speech_alert_expired(a: dict, now: Optional[datetime] = None) -> bool:
    """发言提醒是否已失效：抽奖已开奖（expire 已过）或提醒存在超过兜底天数。

    开奖时间来自推送提醒时解析出的原帖/回复开奖日期；旧提醒没有该字段时
    按提醒时间（月-日）判断，跨年按上一年理解。
    """
    now = now or datetime.now()
    raw = str(a.get("expire") or "")
    if raw:
        try:
            return datetime.fromisoformat(raw) < now
        except ValueError:
            pass
    parts = re.findall(r"\d+", str(a.get("time") or ""))
    if len(parts) != 5:
        return False
    month, day, hour, minute, second = (int(part) for part in parts)
    year = now.year - 1 if (month, day) > (now.month, now.day) else now.year
    try:
        created = datetime(year, month, day, hour, minute, second)
    except ValueError:
        return False
    return (now - created).days >= SPEECH_ALERT_TTL_DAYS


def format_speech_alert(a: dict) -> str:
    title = str(a.get("title") or "")
    title_part = f"抽奖「{title}」" if title else "抽奖"
    return (
        f"账号 {a.get('account')} {title_part}发言任务未完成："
        f"群组「{a.get('group')}」还需发言 {a.get('required')} 条"
        f"（{a.get('time')}）"
    )


def load_speech_insufficient_alerts(workdir) -> List[dict]:
    return _SPEECH_INSUFFICIENT_ALERTS.load(workdir)


def save_speech_insufficient_alerts(workdir, alerts: List[dict]) -> None:
    _SPEECH_INSUFFICIENT_ALERTS.save(workdir, alerts)


def format_speech_insufficient_alert(a: dict) -> str:
    """置顶抽奖帖点击参与被弹窗拦下（发言数不够）的提醒文案。"""
    title = str(a.get("title") or "").strip()
    button = str(a.get("button") or "").strip()
    if title:
        target = f"抽奖「{title}」"
    elif button:
        target = f"置顶抽奖帖「{button}」"
    else:
        target = "置顶抽奖帖"
    detail = str(a.get("detail") or "").strip()
    detail_part = f"，弹窗「{detail}」" if detail else ""
    return (
        f"账号 {a.get('account')} {target}参与失败：发言数不够，"
        f"需先在群组发言再重试{detail_part}（{a.get('time')}）"
    )


def format_speech_merge_note(a: dict) -> str:
    """合并到已有未读消息时的追加文案：补上新的抽奖标题与还需发言条数。"""
    title = str(a.get("title") or "")
    title_part = f"抽奖「{title}」" if title else "抽奖"
    return f"另需完成{title_part}发言（还需 {a.get('required')} 条）"


def load_checklist_unactionable_alerts(workdir) -> List[dict]:
    return _CHECKLIST_UNACTIONABLE_ALERTS.load(workdir)


def save_checklist_unactionable_alerts(workdir, alerts: List[dict]) -> None:
    _CHECKLIST_UNACTIONABLE_ALERTS.save(workdir, alerts)


def format_checklist_unactionable_alert(a: dict) -> str:
    """bot 加入清单只有名称、解析不到可加入链接时的提醒文案。"""
    title = str(a.get("title") or "").strip()
    param = str(a.get("param") or "").strip()
    if title:
        target = f"抽奖「{title}」"
    elif param:
        target = f"抽奖（{param}）"
    else:
        target = "抽奖"
    return (
        f"账号 {a.get('account')} 参与 @{a.get('bot')} 的{target}失败："
        "bot 回复的加入频道清单只有名称、没有可加入的链接，无法自动加入；"
        f"已跳过并冷却 {UNACTIONABLE_COOLDOWN // 60} 分钟，请手动加入后参与"
        f"（{a.get('time')}）"
    )


def load_win_alerts(workdir) -> List[dict]:
    return _WIN_ALERTS.load(workdir)


def save_win_alerts(workdir, alerts: List[dict]) -> None:
    _WIN_ALERTS.save(workdir, alerts)


# 中奖消息中的奖品行由 giveaway_parsing.extract_win_prize 提取：消息中心渲染时
# 据此把奖品加重展示（format_win_alert 仍是纯文本，通知/推送不带标记）。
def format_win_alert(a: dict) -> str:
    raw = str(a.get("text") or "")
    text = raw.replace("\n", " ")
    prize = extract_win_prize(raw)
    if prize:
        # 奖品提到最前：中奖私信前半段常是抽奖说明，奖品埋在末尾时不易看到；
        # 正文里同一条奖品行连同它前面的装饰 emoji（「💰️ 获得奖品：…」）一并
        # 去掉，避免同一句出现两次、也不残留单独的 emoji。
        # 奖品按空白切分后用 \s+ 拼接匹配：原文空格数量与提取结果可能不一致
        # （「奖品: 现金红包」冒号后带空格），直接子串匹配会漏删重复。
        prize_pat = r"\s+".join(re.escape(part) for part in prize.split())
        text = re.sub(r"\W*" + prize_pat, "", text, count=1)
        text = " ".join(text.split())
        text = f"{prize}；{text}" if text else prize
    line = f"账号 {a.get('account')} 中奖（@{a.get('bot')}）：{text}（{a.get('time')}）"
    failures = [str(x).strip() for x in (a.get("fwd_failures") or []) if str(x).strip()]
    if failures:
        line += "；转发失败：" + "；".join(failures)
    return line


def load_channels_full_alerts(workdir) -> List[dict]:
    return _CHANNELS_FULL_ALERTS.load(workdir)


def save_channels_full_alerts(workdir, alerts: List[dict]) -> None:
    _CHANNELS_FULL_ALERTS.save(workdir, alerts)


def format_channels_full_alert(a: dict) -> str:
    detail = str(a.get("detail") or "").strip()
    where = f"（{detail}）" if detail else ""
    return (
        f"账号 {a.get('account')} 已加入的频道/群组达到 Telegram 上限{where}，"
        "已自动创建并执行退频道任务（阈值 1 天，保护关键字默认，"
        f"自动退出未命中保护字的频道）（{a.get('time')}）"
    )


def load_scan_cap_alerts(workdir) -> List[dict]:
    return _SCAN_CAP_ALERTS.load(workdir)


def save_scan_cap_alerts(workdir, alerts: List[dict]) -> None:
    _SCAN_CAP_ALERTS.save(workdir, alerts)


def format_scan_cap_alert(a: dict) -> str:
    chat = str(a.get("chat") or "")
    title = str(a.get("title") or "").strip()
    target = f"频道「{title}」（{chat}）" if title and title != chat else f"「{chat}」"
    return (
        f"账号 {a.get('account')} 扫描{target}达到单轮上限 "
        f"{a.get('cap')} 条，已停止该频道本轮扫描（{a.get('time')}）"
    )


def _alert_time() -> str:
    return f"{datetime.now():%m-%d %H:%M:%S}"


def _alert_key(alert: dict, fields: tuple[str, ...]) -> str:
    return "|".join(str(alert.get(f) or "") for f in fields)


def _drop_alert(alerts: List[dict], fields: tuple[str, ...], key: str) -> List[dict]:
    return [a for a in alerts if _alert_key(a, fields) != key]


def _notify_alert(client, text: str, level: str, debug_msg: str) -> None:
    """在 WebUI 客户端上下文弹顶部通知；浏览器已断开时静默忽略。"""
    # 引擎事件回调持有页面构建时的 client 引用：浏览器断开超过
    # reconnect_timeout 后该 client 已被删除，继续 ui.notify 会触发
    # 「Client has been deleted but is still being used」告警。
    if client is None or getattr(client, "is_deleted", False):
        return
    try:
        with client:
            ui.notify(text, type=level, multi_line=True)
    except Exception:
        logger.debug(debug_msg, exc_info=True)


JOIN_ALERT_KEY = ("account", "chat")
SPEAK_ALERT_KEY = ("account", "group", "password")
SPEECH_ALERT_KEY = ("account", "bot", "group", "required", "title")
SPEECH_INSUFFICIENT_ALERT_KEY = ("account", "bot", "channel", "title", "detail")
CHANNELS_FULL_ALERT_KEY = ("account",)
SCAN_CAP_ALERT_KEY = ("account", "chat")
CHECKLIST_UNACTIONABLE_ALERT_KEY = ("account", "bot", "param")

# 正在重试口令的账号（session 绝对路径）。同一账号并发重试会各自新建客户端
# 打开同一个 session 数据库，锁冲突时的同步等待会阻塞 WebUI 事件循环（页面卡住），
# 因此后到的重试直接拒绝，等前一次结束再点。
_SPEAK_RETRY_IN_FLIGHT: Set[str] = set()


def _handle_scan_cap_event(client, workdir, ev: dict) -> None:
    """单频道扫描达到上限：写入消息中心并弹顶部提醒（按账号+频道去重）。"""
    acct = str(ev.get("account") or "")
    chat = str(ev.get("chat") or "")
    try:
        cap = int(ev.get("cap"))
    except (TypeError, ValueError):
        return
    if not acct or not chat:
        return
    alerts = _drop_alert(
        load_scan_cap_alerts(workdir), SCAN_CAP_ALERT_KEY, f"{acct}|{chat}"
    )
    alerts.insert(
        0,
        {
            "account": acct,
            "chat": chat,
            "title": str(ev.get("title") or ""),
            "cap": cap,
            "time": _alert_time(),
        },
    )
    save_scan_cap_alerts(workdir, alerts)
    _notify_alert(
        client, format_scan_cap_alert(alerts[0]), "warning", "推送扫描上限提醒失败"
    )


def _handle_channels_full_event(client, workdir, ev: dict) -> None:
    """账号频道/群组已满：写消息中心并弹顶部提醒（按账号去重，只保留最新一条）。"""
    acct = str(ev.get("account") or "")
    if not acct:
        return
    alerts = _drop_alert(
        load_channels_full_alerts(workdir), CHANNELS_FULL_ALERT_KEY, acct
    )
    alerts.insert(
        0,
        {
            "account": acct,
            "detail": str(ev.get("detail") or "")[:200],
            "time": _alert_time(),
        },
    )
    save_channels_full_alerts(workdir, alerts)
    _notify_alert(
        client, format_channels_full_alert(alerts[0]), "warning", "推送频道已满提醒失败"
    )


def _handle_win_event(client, workdir, ev: dict) -> None:
    """中奖提醒：持久化 + 顶部弹窗（好消息，绿色通知）。

    同一条中奖消息可能被多个任务/多轮回扫重复识别（例如旧提醒产生时还没有
    状态去重记录）。这里按原始消息 id（旧提醒按正文）去重，避免每次都按新的
    检测时间插入一条未读提醒，表现为「已读的中奖消息又变回未读」。
    """
    acct = str(ev.get("account") or "")
    bot = str(ev.get("bot") or "")
    if not acct or not bot:
        return
    text = win_alert_text(str(ev.get("text") or ""))
    mid = ev.get("mid")
    alerts = load_win_alerts(workdir)
    for existing in alerts:
        if str(existing.get("account") or "") != acct:
            continue
        if str(existing.get("bot") or "") != bot:
            continue
        old_mid = existing.get("mid")
        same = (
            str(old_mid) == str(mid)
            if mid is not None and old_mid is not None
            else str(existing.get("text") or "") == text
        )
        if same:
            return
    alerts.insert(
        0,
        {
            "account": acct,
            "bot": bot,
            "mid": mid,
            "text": text,
            # 转发失败的目标与原因（引擎在 win 事件里带出），消息中心直接展示
            "fwd_failures": [
                str(x)[:200] for x in (ev.get("fwd_failures") or []) if str(x).strip()
            ][:5],
            "time": _alert_time(),
        },
    )
    save_win_alerts(workdir, alerts)
    _notify_alert(client, format_win_alert(alerts[0]), "positive", "推送中奖提醒失败")


def _handle_join_event(workdir, ev: dict) -> None:
    """加入失败 → 仅写入消息中心，不弹顶部通知；加入成功（join_resolved）→ 消除提醒。"""
    acct = str(ev.get("account") or "")
    chat = str(ev.get("chat") or "")
    if not acct or not chat:
        return
    failed = ev.get("type") == "join_failed"
    alerts = _drop_alert(load_join_alerts(workdir), JOIN_ALERT_KEY, f"{acct}|{chat}")
    if failed:
        alerts.insert(
            0,
            {
                "account": acct,
                "chat": chat,
                "error": str(ev.get("error") or "")[:200],
                "time": _alert_time(),
            },
        )
    save_join_alerts(workdir, alerts)


def _handle_speak_event(client, workdir, ev: dict) -> None:
    """口令发言失败 → 提醒；口令已发（speak_done）→ 消除同类提醒。"""
    acct = str(ev.get("account") or "")
    group = str(ev.get("group") or "")
    password = str(ev.get("password") or "")
    if not acct or not group:
        return
    failed = ev.get("type") == "speak_failed"
    alerts = _drop_alert(
        load_speak_alerts(workdir), SPEAK_ALERT_KEY, f"{acct}|{group}|{password}"
    )
    if failed:
        alerts.insert(
            0,
            {
                "account": acct,
                "group": group,
                "password": password,
                "error": str(ev.get("error") or "")[:200],
                # 消息中心「重试」按钮用：原始发送目标 + 会话目录
                "target": str(ev.get("target") or ""),
                "session_dir": str(ev.get("session_dir") or ""),
                "time": _alert_time(),
            },
        )
        save_speak_alerts(workdir, alerts)
        _notify_alert(
            client, format_speak_alert(alerts[0]), "warning", "推送发言任务通知失败"
        )
    else:
        save_speak_alerts(workdir, alerts)


def _handle_speech_event(client, workdir, ev: dict) -> None:
    """报名成功后仍需发言 N 条：同一抽奖/群组/要求只提醒一次。

    提醒带上开奖时间（expire）与标题快照（match）：开奖后消息中心自动丢弃，
    后续收到「已结束」信号时也能精确清理对应抽奖的提醒。
    """
    acct = str(ev.get("account") or "")
    bot = str(ev.get("bot") or "")
    group = str(ev.get("group") or "")
    title = str(ev.get("title") or "")
    match = str(ev.get("match") or "")
    expire = str(ev.get("expire") or "")
    try:
        required = int(ev.get("required"))
    except (TypeError, ValueError):
        return
    if not acct or not group:
        return
    key = f"{acct}|{bot}|{group}|{required}|{title}"
    alerts = [a for a in load_speech_alerts(workdir) if not speech_alert_expired(a)]
    for existing in alerts:
        if _alert_key(existing, SPEECH_ALERT_KEY) != key:
            continue
        # 同一条提醒已存在：旧提醒可能没有开奖时间/标题快照，补齐以便结束后清理
        changed = False
        if match and not existing.get("match"):
            existing["match"] = match
            changed = True
        if expire and not existing.get("expire"):
            existing["expire"] = expire
            changed = True
        if changed:
            save_speech_alerts(workdir, alerts)
        return
    alerts.insert(
        0,
        {
            "account": acct,
            "bot": bot,
            "title": title,
            "match": match,
            "expire": expire,
            "group": group,
            "required": required,
            "time": _alert_time(),
        },
    )
    save_speech_alerts(workdir, alerts)
    _notify_alert(
        client, format_speech_alert(alerts[0]), "warning", "推送发言数任务通知失败"
    )


def _handle_giveaway_ended_event(client, workdir, ev: dict) -> None:
    """抽奖已结束/已开奖：清掉该抽奖此前推送的发言数提醒（不再提示发言）。

    只按账号 + 标题快照（match/title）精确匹配，不按 bot 批量清理——
    同一个 bot 通常挂多个抽奖，按 bot 清理会误删仍有效的提醒。
    """
    acct = str(ev.get("account") or "")
    match = str(ev.get("match") or "")
    title = str(ev.get("title") or "")
    if not acct or not (match or title):
        return
    alerts = load_speech_alerts(workdir)
    kept = [
        a
        for a in alerts
        if not (
            str(a.get("account") or "") == acct
            and (
                (match and str(a.get("match") or "") == match)
                or (title and str(a.get("title") or "") == title)
            )
        )
    ]
    if len(kept) != len(alerts):
        save_speech_alerts(workdir, kept)


def _handle_speech_insufficient_event(client, workdir, ev: dict) -> None:
    """点击「参与抽奖」被弹窗拦下（发言数不够）：写消息中心并弹顶部提醒。

    同一账号 + 频道 + 抽奖标题 + 弹窗文案只保留最新一条，避免每轮扫描重复刷屏。
    """
    acct = str(ev.get("account") or "")
    detail = str(ev.get("detail") or "").strip()
    if not acct or not detail:
        return
    bot = str(ev.get("bot") or "")
    channel = str(ev.get("channel") or "")
    title = str(ev.get("title") or "")
    alerts = _drop_alert(
        load_speech_insufficient_alerts(workdir),
        SPEECH_INSUFFICIENT_ALERT_KEY,
        f"{acct}|{bot}|{channel}|{title}|{detail}",
    )
    alerts.insert(
        0,
        {
            "account": acct,
            "bot": bot,
            "button": str(ev.get("button") or "")[:40],
            "channel": channel,
            "title": title[:60],
            "detail": detail[:200],
            "time": _alert_time(),
        },
    )
    save_speech_insufficient_alerts(workdir, alerts)
    _notify_alert(
        client,
        format_speech_insufficient_alert(alerts[0]),
        "warning",
        "推送发言数不够提醒失败",
    )


def _handle_checklist_unactionable_event(client, workdir, ev: dict) -> None:
    """bot 加入清单只有名称、没有可加入链接：写消息中心并弹顶部提醒。

    同一账号 + bot + 抽奖参数只保留最新一条，避免冷却到期重试时重复刷屏。
    """
    acct = str(ev.get("account") or "")
    if not acct:
        return
    bot = str(ev.get("bot") or "")
    param = str(ev.get("param") or "")
    alerts = _drop_alert(
        load_checklist_unactionable_alerts(workdir),
        CHECKLIST_UNACTIONABLE_ALERT_KEY,
        f"{acct}|{bot}|{param}",
    )
    alerts.insert(
        0,
        {
            "account": acct,
            "bot": bot,
            "param": param,
            "channel": str(ev.get("channel") or ""),
            "title": str(ev.get("title") or "")[:60],
            "time": _alert_time(),
        },
    )
    save_checklist_unactionable_alerts(workdir, alerts)
    _notify_alert(
        client,
        format_checklist_unactionable_alert(alerts[0]),
        "warning",
        "推送清单无法解析提醒失败",
    )


def handle_giveaway_event(client, workdir, ev: dict) -> None:
    """引擎事件分发：中奖 / 加入失败或解除 / 口令 / 发言数 / 抽奖已结束 /
    发言数不够 / 频道已满 / 扫描上限 / 清单不可解析。
    """
    etype = ev.get("type")
    if etype == "win":
        _handle_win_event(client, workdir, ev)
    elif etype in ("join_failed", "join_resolved"):
        _handle_join_event(workdir, ev)
    elif etype in ("speak_failed", "speak_done"):
        _handle_speak_event(client, workdir, ev)
    elif etype == "speech_required":
        _handle_speech_event(client, workdir, ev)
    elif etype == "giveaway_ended":
        _handle_giveaway_ended_event(client, workdir, ev)
    elif etype == "speech_insufficient":
        _handle_speech_insufficient_event(client, workdir, ev)
    elif etype == "channels_full":
        _handle_channels_full_event(client, workdir, ev)
    elif etype == "checklist_unactionable":
        _handle_checklist_unactionable_event(client, workdir, ev)
    elif etype == "scan_cap":
        _handle_scan_cap_event(client, workdir, ev)


def load_win_forward_targets(workdir) -> List[str]:
    """中奖消息转发目标列表（全局设置），无配置/非法值返回 ["me"]。

    兼容旧配置：单目标字符串（或逗号分隔）自动转为列表。
    """
    raw = state_cache.get_setting(workdir, "win_forward_target")
    if raw is None:
        return ["me"]
    if isinstance(raw, str):
        raw = [p.strip() for p in re.split(r"[,，\s]+", raw) if p.strip()]
    targets: List[str] = []
    for item in raw:
        target = str(item).strip()
        if target and target not in targets:
            targets.append(target)
    return targets or ["me"]


def _update_win_settings(workdir, **fields) -> None:
    """更新全局设置里的若干键（内存优先，Store 模式防抖落库）。"""
    state_cache.update_settings(workdir, **fields)


def save_win_forward_targets(workdir, targets) -> None:
    """保存中奖消息转发目标，保留文件中其他键（回扫条数等）。"""
    cleaned: List[str] = []
    for item in targets or []:
        target = str(item).strip()
        if target and target not in cleaned:
            cleaned.append(target)
    _update_win_settings(workdir, win_forward_target=cleaned or ["me"])


def load_win_sweep_limit(workdir) -> int:
    """中奖回扫条数（全局设置），无配置/非法值回退默认 WIN_SWEEP_LIMIT。"""
    try:
        limit = int(state_cache.get_setting(workdir, "win_sweep_limit"))
    except (TypeError, ValueError):
        return WIN_SWEEP_LIMIT
    return limit if limit > 0 else WIN_SWEEP_LIMIT


def save_win_sweep_limit(workdir, limit) -> None:
    """保存中奖回扫条数，保留文件中其他键（转发目标等）。"""
    try:
        value = max(1, int(limit))
    except (TypeError, ValueError):
        logger.debug("中奖回扫条数非法，忽略写入: %r", limit)
        return
    _update_win_settings(workdir, win_sweep_limit=value)


def _split_bot_names(raw) -> List[str]:
    """逗号（中英文）、顿号、空白分隔的机器人用户名 → 去 @ 去重列表。"""
    if isinstance(raw, str):
        parts = re.split(r"[,，、\s]+", raw)
    else:
        parts = list(raw or [])
    cleaned: List[str] = []
    seen = set()
    for item in parts:
        name = str(item).strip().lstrip("@").strip()
        key = name.lower()
        if name and key not in seen:
            seen.add(key)
            cleaned.append(name)
    return cleaned


def load_win_extra_bots(workdir) -> List[str]:
    """中奖扫描额外机器人（全局设置）：除任务扫到的 bot 外也回扫这些 bot。"""
    return _split_bot_names(state_cache.get_setting(workdir, "win_extra_bots"))


def save_win_extra_bots(workdir, bots) -> None:
    """保存中奖扫描额外机器人（支持逗号分隔字符串或列表），保留其他键。"""
    _update_win_settings(workdir, win_extra_bots=_split_bot_names(bots))


def _split_keywords(raw) -> List[str]:
    """逗号（中英文）、顿号、空白分隔的关键字串 → 去重列表。"""
    if isinstance(raw, str):
        parts = re.split(r"[,，、\s]+", raw)
    else:
        parts = list(raw or [])
    cleaned: List[str] = []
    for item in parts:
        kw = str(item).strip()
        if kw and kw not in cleaned:
            cleaned.append(kw)
    return cleaned


def load_post_skip_keywords(workdir) -> List[str]:
    """抽奖贴跳过关键字（全局设置）：扫描时命中任一即不参与，默认空。"""
    # 兼容 1.0.82 误命名为 win_skip_keywords 的旧配置
    raw = state_cache.get_setting(workdir, "skip_keywords") or state_cache.get_setting(
        workdir, "win_skip_keywords"
    )
    return _split_keywords(raw)


def save_post_skip_keywords(workdir, keywords) -> None:
    """保存抽奖贴跳过关键字（支持逗号分隔字符串或列表），保留其他键。"""
    _update_win_settings(workdir, skip_keywords=_split_keywords(keywords))


def _split_filter_texts(raw) -> List[str]:
    """按逗号拆分过滤文本：一行内可写多条，命中任一条即跳过。

    中英文逗号均作为分隔符；为兼容旧版按行存储的值，先按行拆分再按逗号
    拆分，最终得到去空、去重的文本列表。
    """
    if isinstance(raw, str):
        parts = raw.splitlines()
    else:
        parts = list(raw or [])
    cleaned: List[str] = []
    for item in parts:
        for token in re.split(r"[,，]+", str(item)):
            text = token.strip()
            if text and text not in cleaned:
                cleaned.append(text)
    return cleaned


def load_win_filter_texts(workdir) -> List[str]:
    """中奖消息过滤文本（全局设置）：未配置返回空列表（不过滤）。

    兼容旧键 ``giveaway_filter_texts``（旧版用于抽奖扫描，已改为只过滤
    中奖扫描），读到旧值时继续沿用，保存后写入新键。
    """
    raw = state_cache.get_setting(workdir, "win_filter_texts")
    if raw is None:
        raw = state_cache.get_setting(workdir, "giveaway_filter_texts")
    return _split_filter_texts(raw)


def save_win_filter_texts(workdir, texts) -> None:
    """保存中奖消息过滤文本（每行一条），保留其他键。"""
    _update_win_settings(workdir, win_filter_texts=_split_filter_texts(texts))


def load_two_way_skip_keywords(workdir) -> List[str]:
    """双向账号跳过关键字（全局设置）：仅双向账号命中即不参与，默认空。"""
    return _split_keywords(state_cache.get_setting(workdir, "two_way_skip_keywords"))


def save_two_way_skip_keywords(workdir, keywords) -> None:
    """保存双向账号跳过关键字（支持逗号分隔字符串或列表），保留其他键。"""
    _update_win_settings(workdir, two_way_skip_keywords=_split_keywords(keywords))


# 抽奖任务超时默认值（分钟）：单独运行与组合子任务共用，0=不限
GIVEAWAY_TIMEOUT_MIN = 10


def load_giveaway_timeout_min(workdir) -> int:
    """抽奖任务超时（分钟，全局设置）：单独运行与组合子任务共用，0=不限。"""
    try:
        val = int(state_cache.get_setting(workdir, "giveaway_timeout_min"))
    except (TypeError, ValueError):
        return GIVEAWAY_TIMEOUT_MIN
    return max(0, val)


def save_giveaway_timeout_min(workdir, val) -> None:
    """保存抽奖任务超时（分钟），保留文件中其他键。"""
    try:
        value = max(0, int(val))
    except (TypeError, ValueError):
        logger.debug("抽奖任务超时非法，忽略写入: %r", val)
        return
    _update_win_settings(workdir, giveaway_timeout_min=value)


def load_giveaway_scan_cap(workdir) -> int:
    """频道/群组单轮单频道扫描上限（全局设置），默认 DEFAULT_SCAN_CAP。"""
    try:
        val = int(state_cache.get_setting(workdir, "giveaway_scan_cap"))
    except (TypeError, ValueError):
        return DEFAULT_SCAN_CAP
    return val if val > 0 else DEFAULT_SCAN_CAP


def save_giveaway_scan_cap(workdir, val) -> None:
    """保存单频道扫描上限（条），保留文件中其他键。"""
    try:
        value = max(1, int(val))
    except (TypeError, ValueError):
        logger.debug("单频道扫描上限非法，忽略写入: %r", val)
        return
    _update_win_settings(workdir, giveaway_scan_cap=value)


def load_giveaway_expired_stop_streak(workdir) -> int:
    """连续已开奖止损条数（全局设置），默认 EXPIRED_STOP_STREAK。

    抽奖子进程每次启动时读取本设置（见 giveaway_runner），修改后对之后
    启动的任务立即生效，无需重新保存任务。
    """
    try:
        val = int(state_cache.get_setting(workdir, "giveaway_expired_stop_streak"))
    except (TypeError, ValueError):
        return EXPIRED_STOP_STREAK
    return val if val > 0 else EXPIRED_STOP_STREAK


def save_giveaway_expired_stop_streak(workdir, val) -> None:
    """保存连续已开奖止损条数，保留文件中其他键。"""
    try:
        value = max(1, int(val))
    except (TypeError, ValueError):
        logger.debug("连续已开奖止损条数非法，忽略写入: %r", val)
        return
    _update_win_settings(workdir, giveaway_expired_stop_streak=value)


def load_giveaway_global_qps(workdir) -> float:
    """所有账号合计的 API 调用上限（次/秒，全局设置），默认 DEFAULT_GLOBAL_QPS。

    0 表示不限制；非法值回落默认，避免限流保护被配置错误关掉。
    """
    try:
        val = float(state_cache.get_setting(workdir, "giveaway_global_qps"))
    except (TypeError, ValueError):
        return DEFAULT_GLOBAL_QPS
    return max(0.0, val)


def save_giveaway_global_qps(workdir, val) -> None:
    """保存所有账号合计的 API 调用上限，保留文件中其他键。"""
    try:
        value = max(0.0, float(val))
    except (TypeError, ValueError):
        logger.debug("全局调用上限非法，忽略写入: %r", val)
        return
    _update_win_settings(workdir, giveaway_global_qps=value)


def load_giveaway_max_concurrent(workdir) -> int:
    """同时进行扫描的账号数上限（全局设置），默认 DEFAULT_MAX_CONCURRENT_ACCOUNTS。"""
    try:
        val = int(state_cache.get_setting(workdir, "giveaway_max_concurrent"))
    except (TypeError, ValueError):
        return DEFAULT_MAX_CONCURRENT_ACCOUNTS
    return max(0, val)


def save_giveaway_max_concurrent(workdir, val) -> None:
    """保存同时进行扫描的账号数上限，保留文件中其他键。"""
    try:
        value = max(0, int(val))
    except (TypeError, ValueError):
        logger.debug("同时扫描账号数非法，忽略写入: %r", val)
        return
    _update_win_settings(workdir, giveaway_max_concurrent=value)


def load_giveaway_account_qps(workdir) -> float:
    """单账号 API 调用上限（次/秒，全局设置），默认 DEFAULT_ACCOUNT_QPS。

    0 表示不限制；非法值回落默认，避免把限流保护误关掉。
    """
    try:
        val = float(state_cache.get_setting(workdir, "giveaway_account_qps"))
    except (TypeError, ValueError):
        return DEFAULT_ACCOUNT_QPS
    return max(0.0, val)


def save_giveaway_account_qps(workdir, val) -> None:
    """保存单账号 API 调用上限，保留文件中其他键。"""
    try:
        value = max(0.0, float(val))
    except (TypeError, ValueError):
        logger.debug("单账号调用上限非法，忽略写入: %r", val)
        return
    _update_win_settings(workdir, giveaway_account_qps=value)


def load_giveaway_resolve_per_minute(workdir) -> int:
    """单账号每分钟解析上限（全局设置），默认 DEFAULT_RESOLVE_PER_MINUTE。"""
    try:
        val = int(state_cache.get_setting(workdir, "giveaway_resolve_per_minute"))
    except (TypeError, ValueError):
        return DEFAULT_RESOLVE_PER_MINUTE
    return max(0, val)


def save_giveaway_resolve_per_minute(workdir, val) -> None:
    """保存单账号每分钟解析上限，保留文件中其他键。"""
    try:
        value = max(0, int(val))
    except (TypeError, ValueError):
        logger.debug("单账号解析上限非法，忽略写入: %r", val)
        return
    _update_win_settings(workdir, giveaway_resolve_per_minute=value)


def load_max_queue_entries(workdir) -> int:
    """跨任务排队等待条目上限（按账号条目计），0=不限。"""
    try:
        val = int(state_cache.get_setting(workdir, "max_queue_entries"))
    except (TypeError, ValueError):
        return account_queue.DEFAULT_MAX_QUEUE_ENTRIES
    return max(0, val)


def save_max_queue_entries(workdir, val) -> None:
    """保存跨任务排队等待条目上限，保留文件中其他键。"""
    try:
        value = max(0, int(val))
    except (TypeError, ValueError):
        logger.debug("最大排队账号条目非法，忽略写入: %r", val)
        return
    _update_win_settings(workdir, max_queue_entries=value)


def load_reject_account_overlap(workdir) -> bool:
    """账号被其它任务占用时是否直接拒绝启动（不排队），默认关闭。"""
    return bool(state_cache.get_setting(workdir, "reject_account_overlap", False))


def save_reject_account_overlap(workdir, val) -> None:
    """保存「账号被占用直接拒绝启动」开关，保留文件中其他键。"""
    _update_win_settings(workdir, reject_account_overlap=bool(val))


# 任务配置字段 -> 默认值，加载旧配置时补齐缺失字段
_CFG_FIELDS = {
    "accounts": list,
    "chats": list,
    "session_dir": str,
    # 任务来源类型：channel=频道/群组，bot=百宝箱扫描，win=中奖扫描
    "source_type": lambda: SOURCE_CHANNEL,
    "bot_username": lambda: "",
    "scan_limit": lambda: None,
    # 连续已开奖止损条数：兼容旧任务配置；实际运行由全局设置覆盖
    "expired_stop_streak": lambda: EXPIRED_STOP_STREAK,
    "keywords": lambda: list(DEFAULT_KEYWORDS),
    "auto_scan": lambda: True,
    "auto_join": lambda: True,
    "ignore_history": lambda: True,  # 允许重复参与（忽略历史成功记录）
    "delay_min": lambda: 3,
    "delay_max": lambda: 10,
    "confirm_wait": lambda: 8,
    "max_joins": lambda: None,
    "win_detect": lambda: True,  # 中奖识别：bot 私聊命中关键词时转发提醒
    # —— 限流保护（任务级）——
    "join_pace_min": lambda: int(JOIN_PACE_RANGE[0]),  # 相邻两次加入最小间隔（秒）
    "join_pace_max": lambda: int(JOIN_PACE_RANGE[1]),
    "join_hourly_cap": lambda: JOIN_HOURLY_CAP,  # 单账号滚动 1 小时加入上限
    "join_daily_cap": lambda: JOIN_DAILY_CAP,  # 单账号滚动 24 小时加入上限
    "join_flood_buffer": lambda: JOIN_FLOOD_BUFFER,  # FLOOD_WAIT 额外缓冲（秒）
    "resolve_pace_min": lambda: int(RESOLVE_PACE_RANGE[0]),  # 解析类调用最小间隔
    "resolve_pace_max": lambda: int(RESOLVE_PACE_RANGE[1]),
    "last_joined": lambda: 0,  # 上次运行新参与抽奖总数
    "last_joined_by_account": dict,  # 上次运行各账号新参与数 {account: count}
    "last_joined_by_account_chat": dict,  # 上次运行各账号按来源频道/群组分布 {account: {chat: count}}
}


def list_known_channels(workdir) -> Dict[str, str]:
    """汇总 users/*/latest_chats.json 中的频道与群组，返回 {chat_id: "标题 (id)"}"""
    options: Dict[str, str] = {}
    for info in load_user_infos(workdir) or []:
        for chat in info.latest_chats or []:
            ctype = str(chat.get("type") or "").lower().replace("chattype.", "")
            if ctype != "channel" and not ctype.endswith("group"):
                continue
            cid = chat.get("id")
            if cid is None:
                continue
            title = chat.get("title") or chat.get("first_name") or "N/A"
            options[str(cid)] = f"{title} ({cid})"
    return options


def chat_kind_map(workdir) -> Dict[str, str]:
    """返回 {chat_id: "channel"|"group"}，供监控对象类型筛选"""
    mapping: Dict[str, str] = {}
    for info in load_user_infos(workdir) or []:
        for chat in info.latest_chats or []:
            ctype = str(chat.get("type") or "").lower().replace("chattype.", "")
            if ctype != "channel" and not ctype.endswith("group"):
                continue
            cid = chat.get("id")
            if cid is None:
                continue
            kind = "channel" if ctype == "channel" else "group"
            mapping.setdefault(str(cid), kind)
    return mapping


def channel_title_map(workdir) -> Dict[str, str]:
    """返回 {chat_id: 频道名}，供任务表格展示"""
    mapping: Dict[str, str] = {}
    for info in load_user_infos(workdir) or []:
        for chat in info.latest_chats or []:
            cid = chat.get("id")
            if cid is None:
                continue
            title = chat.get("title") or chat.get("first_name") or ""
            mapping.setdefault(str(cid), title)
    return mapping


def _split_items(raw: str) -> List[str]:
    """把逗号/空格/顿号/换行分隔的输入拆成列表"""
    return [x for x in re.split(r"[\s,，、;；]+", raw or "") if x.strip()]


def _store_path(workdir) -> Path:
    return Path(workdir) / _TASKS_FILE


def load_task_store(
    workdir,
) -> dict:  # tgs-io-allow: 一次性用户操作路径，单次毫秒级，非周期轮询
    """读取持久化任务配置：{"seq": N, "tasks": {id: cfg}}，并补齐缺失字段"""
    path = _store_path(workdir)
    if not path.is_file():
        return {"seq": 1, "tasks": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return {"seq": 1, "tasks": {}}
    if not isinstance(data, dict):
        return {"seq": 1, "tasks": {}}
    data.setdefault(
        "seq",
        max((int(k) for k in data.get("tasks", {}) if str(k).isdigit()), default=0) + 1,
    )
    data.setdefault("tasks", {})
    for cfg in data["tasks"].values():
        if not isinstance(cfg, dict):
            continue
        for field, default in _CFG_FIELDS.items():
            if field not in cfg or cfg[field] is None:
                cfg[field] = default()
    return data


def save_task_store(
    workdir, store: dict, removed=None
) -> None:  # tgs-io-allow: 一次性用户操作路径，单次毫秒级，非周期轮询
    """保存任务配置：文件锁内「读 → 合并 → 写」。

    每个页面（桌面/手机）与每个 WebUI 实例各持一份内存快照，若直接整文件覆盖，
    后保存的旧快照会把其它页面刚创建、尚未执行的任务冲掉（表现为刷新后任务消失）。
    因此磁盘上多出来的任务一律保留（``removed`` 里的是本页刚删掉的，不再保留），
    序号取两者较大值。
    """
    path = _store_path(workdir)
    clean = dict(store.get("tasks") or {})
    removed = {str(n) for n in (removed or ())}
    try:
        with file_lock(path):
            disk = load_task_store(workdir)
            for name, cfg in (disk.get("tasks") or {}).items():
                if str(name) in removed:
                    continue
                clean.setdefault(name, cfg)
            seq = max(int(store.get("seq") or 1), int(disk.get("seq") or 1))
            atomic_write_json(path, {"seq": seq, "tasks": clean})
    except (TimeoutError, OSError):
        logger.warning("更新抽奖任务配置失败，本次修改未保存: %s", path)
        return
    store["seq"] = seq


def add_task_to_store(
    workdir, cfg: dict
) -> str:  # tgs-io-allow: 一次性用户操作路径，单次毫秒级，非周期轮询
    """文件锁内按磁盘序号分配任务编号并写入配置，返回编号。

    编号必须取磁盘最新值：两个页面/实例同时创建时若各自用内存里的序号，
    会生成同名任务互相覆盖。
    """
    path = _store_path(workdir)
    with file_lock(path):
        disk = load_task_store(workdir)
        seq = int(disk.get("seq") or 1)
        name = str(seq)
        disk["tasks"][name] = cfg
        disk["seq"] = seq + 1
        atomic_write_json(path, disk)
    return name


def giveaway_block(workdir, default_session_dir: str = ".") -> Callable[[], None]:
    """构建“自动抽奖”标签页内容，返回刷新函数以纳入全局刷新。"""
    # 构建该区块的客户端：后台任务（引擎事件、超时停止等）里 ui.context 的
    # 槽栈为空，直接 ui.notify 会抛「slot stack is empty」，需显式进入 client
    client = ui.context.client
    wd_key = str(Path(workdir).resolve())
    store = load_task_store(workdir)
    tasks: Dict[str, dict] = {
        str(k): v for k, v in store["tasks"].items() if isinstance(v, dict)
    }
    chat_options_map: Dict[str, str] = {}
    chat_title_map: Dict[str, str] = {}
    kind_map: Dict[str, str] = {}
    table_ref: Dict[str, object] = {"table": None}
    # 移动端卡片「执行时间」元素：运行中按启动时间每秒刷新耗时
    card_time_els: Dict[str, ui.html] = {}
    card_time_texts: Dict[str, str] = {}
    # 移动端卡片「中奖回扫」元素：显示是否开启与回扫进度
    card_sweep_els: Dict[str, ui.html] = {}
    card_sweep_texts: Dict[str, str] = {}
    # 「添加任务」弹窗当前目标：None=添加新任务，值=正在编辑的任务编号
    editing_name: Dict[str, Optional[str]] = {"name": None}

    def _persist() -> None:
        clean = {}
        for name, cfg in tasks.items():
            source_type = giveaway_source_type(cfg)
            bot_username = str(cfg.get("bot_username") or "").lstrip("@").strip()
            if source_type in (SOURCE_BOT, SOURCE_WIN):
                chats = [bot_username] if bot_username else []
            else:
                chats = [str(c) for c in (cfg.get("chats") or [])]
            clean[name] = {
                "accounts": list(cfg.get("accounts") or []),
                "chats": chats,
                "session_dir": str(cfg.get("session_dir") or "."),
                "source_type": source_type,
                "bot_username": bot_username,
                "scan_limit": (
                    max(1, int(cfg.get("scan_limit") or 0))
                    if cfg.get("scan_limit")
                    else None
                ),
                "expired_stop_streak": max(
                    1, int(cfg.get("expired_stop_streak") or EXPIRED_STOP_STREAK)
                ),
                "keywords": list(cfg.get("keywords") or []),
                "auto_scan": bool(cfg.get("auto_scan", True)),
                "auto_join": bool(cfg.get("auto_join", True)),
                "ignore_history": bool(cfg.get("ignore_history", True)),
                "delay_min": int(cfg.get("delay_min") or 0),
                "delay_max": int(cfg.get("delay_max") or 0),
                "confirm_wait": int(cfg.get("confirm_wait") or 0),
                "max_joins": (int(cfg["max_joins"]) if cfg.get("max_joins") else None),
                # 中奖识别配置（转发目标/Server酱为消息中心全局设置）
                "win_detect": bool(cfg.get("win_detect", True)),
                # 累计启动次数：反复启动时给每次运行分段标记日志
                "run_count": int(cfg.get("run_count") or 0),
                # 限流保护：加入/解析节奏与配额（0=不限制，缺省用常量默认值）
                "join_pace_min": max(0, int(cfg.get("join_pace_min") or 0)),
                "join_pace_max": max(0, int(cfg.get("join_pace_max") or 0)),
                "join_hourly_cap": max(0, int(cfg.get("join_hourly_cap") or 0)),
                "join_daily_cap": max(0, int(cfg.get("join_daily_cap") or 0)),
                "join_flood_buffer": max(0, int(cfg.get("join_flood_buffer") or 0)),
                "resolve_pace_min": max(0, int(cfg.get("resolve_pace_min") or 0)),
                "resolve_pace_max": max(0, int(cfg.get("resolve_pace_max") or 0)),
                # 上次执行的开始时间与时长（运行结束或停止时写入时长）
                "last_start_time": str(cfg.get("last_start_time") or ""),
                "last_duration": str(cfg.get("last_duration") or ""),
                # 上次运行结果：已完成（自然跑完）/ 已停止（手动或超时停止）
                "last_outcome": str(cfg.get("last_outcome") or ""),
                # 上次运行新参与抽奖总数与各账号分布
                "last_joined": int(cfg.get("last_joined") or 0),
                "last_joined_by_account": {
                    str(k): int(v)
                    for k, v in (cfg.get("last_joined_by_account") or {}).items()
                },
                "last_joined_by_account_chat": {
                    str(k): {str(ck): int(cv) for ck, cv in (v or {}).items()}
                    for k, v in (cfg.get("last_joined_by_account_chat") or {}).items()
                },
                # 上次中奖回扫进度（结束后继续展示）
                "last_sweep": str(cfg.get("last_sweep") or ""),
            }
        save_task_store(
            workdir,
            {"seq": store["seq"], "tasks": clean},
            _GLOBAL_REMOVED.get(wd_key, set()),
        )

    def engine_key(name: str) -> str:
        return f"{wd_key}|{name}"

    def get_engine(name: str) -> Optional[GiveawayTaskRunner]:
        return _GLOBAL_ENGINES.get(engine_key(name))

    def capture_engine_stats(name: str) -> bool:
        """把当前运行统计写回任务配置（不落盘），供运行中/停止后展示与持久化。"""
        cfg = tasks.get(name)
        eng = get_engine(name)
        if cfg is None or eng is None:
            return False
        # 反复启动：新一往往 0 参与（都参与过、断网或很快停掉），
        # 空的本轮统计不能把上一轮「上次运行」明细冲成「暂无参与记录」；
        # 只有本轮真的产生新参与才覆盖，明细与计数始终同进同退
        if int(eng.joined) > 0 or eng.joined_by_account:
            cfg["last_joined"] = int(eng.joined)
            cfg["last_joined_by_account"] = dict(eng.joined_by_account)
            cfg["last_joined_by_account_chat"] = {
                k: dict(v) for k, v in eng.joined_by_account_chat.items()
            }
        cfg["last_sweep"] = str(getattr(eng, "win_sweep_text", "") or "")
        return True

    def ensure_engine(name: str) -> GiveawayTaskRunner:
        engine = get_engine(name)
        if engine is None:
            engine = GiveawayTaskRunner(name, workdir)
            _GLOBAL_ENGINES[engine_key(name)] = engine
        return engine

    def chat_display(cid) -> str:
        title = chat_title_map.get(str(cid))
        # 监控对象只展示标题，不附带会话 id，避免移动端卡片被长 id 挤占
        return title or str(cid)

    def make_log(
        name: str,
    ) -> Callable[[str], None]:  # tgs-io-allow: 单行追加任务日志，耗时 <1ms
        log_file = Path(workdir) / "logs" / "giveaway.log"
        log_file.parent.mkdir(parents=True, exist_ok=True)

        def _log(msg: str) -> None:
            buf = _GLOBAL_LOGS.setdefault(wd_key, [])
            # 子进程日志已带「[#任务] HH:MM:SS」前缀且已自行落盘，直接沿用
            from_child = bool(re.match(r"^\[#[^\]]+\] \d{2}:\d{2}:\d{2} ", msg))
            if from_child:
                line = msg
            else:
                # 消息已带时间戳（如「已参与」行）则不重复加
                ts = f"{datetime.now():%H:%M:%S}"
                if not re.match(r"^\d{2}:\d{2}:\d{2}", msg):
                    msg = f"{ts} {msg}"
                line = f"[#{name}] {msg}"
            buf.append(line)
            if len(buf) > 1000:
                del buf[:-1000]
            if from_child:
                return
            # 同时落盘，便于服务重启后仍可追溯
            try:
                append_log_file(log_file, line)
            except OSError:
                logger.debug("写入抽奖日志文件失败", exc_info=True)

        return _log

    def _set_account_options() -> None:
        session_dir = Path(default_session_dir or ".")
        names = list_session_names(session_dir, workdir)
        account_select.options = with_select_all(
            build_account_options(session_dir, names)
        )
        account_select.update()

    def apply_channel_filter() -> None:
        """按类型筛选监控对象下拉选项（全部/仅频道/仅群组），不影响已选值"""
        try:
            mode = channel_type_toggle.value or "all"
        except NameError:
            return
        if mode == "all":
            filtered = dict(chat_options_map)
        else:
            filtered = {
                cid: label
                for cid, label in chat_options_map.items()
                if kind_map.get(cid) == mode
            }
        channel_select.options = filtered
        channel_select.update()

    def refresh_options() -> None:
        session_dir = Path(default_session_dir or ".")
        _set_account_options()
        names = list_session_names(session_dir, workdir)
        schedule_auth_checks(session_dir, names, on_done=_set_account_options)
        chat_options_map.clear()
        chat_options_map.update(list_known_channels(workdir))
        chat_title_map.clear()
        chat_title_map.update(channel_title_map(workdir))
        kind_map.clear()
        kind_map.update(chat_kind_map(workdir))
        apply_channel_filter()

    def task_running(name: str) -> bool:
        engine = get_engine(name)
        return engine is not None and engine.running

    def _ended_status(cfg: Optional[dict]) -> str:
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

    def _status_rank(name: str, status: str) -> int:
        """列表排序权重：运行中（含扫描/停止中）最前，排队中次之。"""
        if task_running(name):
            return 1 if status.startswith("排队中") else 0
        return 2

    def _ordered_task_names() -> List[str]:
        """运行中/排队中的任务永远在最前，其余按编号大（新建）在前。"""
        statuses = {name: _status_text(name) for name in tasks}
        return sorted(
            tasks,
            key=lambda n: (
                _status_rank(n, statuses[n]),
                -(int(n) if str(n).isdigit() else 0),
            ),
        )

    def _sweep_text(name: str) -> str:
        """中奖消息回扫进度（与频道扫描分开展示），结束后展示上次完成进度。"""
        engine = get_engine(name)
        if engine is not None and engine.running:
            text = (getattr(engine, "win_sweep_text", "") or "").strip()
        else:
            text = str((tasks.get(name) or {}).get("last_sweep") or "").strip()
        if giveaway_source_type(tasks.get(name) or {}) == SOURCE_WIN:
            # 中奖扫描：12 个账号各跑一条回扫，汇总成一条总进度展示
            return summarize_win_sweep_text(text)
        return text

    def joined_count(name: str) -> int:
        """本次运行（运行中实时）或上次运行（结束后持久化）新参与抽奖总数"""
        engine = get_engine(name)
        if engine is not None and engine.running:
            return int(engine.joined)
        return int((tasks.get(name) or {}).get("last_joined") or 0)

    def joined_by_account(name: str) -> Dict[str, int]:
        """各账号新参与数：运行中取引擎实时值，结束后取持久化值"""
        engine = get_engine(name)
        if engine is not None and engine.running:
            return {str(k): int(v) for k, v in engine.joined_by_account.items()}
        raw = (tasks.get(name) or {}).get("last_joined_by_account") or {}
        return {str(k): int(v) for k, v in raw.items()}

    def joined_by_account_chat(name: str) -> Dict[str, Dict[str, int]]:
        """各账号按来源频道/群组的新参与数：运行中取实时值，结束后取持久化值"""
        engine = get_engine(name)
        if engine is not None and engine.running:
            return {str(k): dict(v) for k, v in engine.joined_by_account_chat.items()}
        raw = (tasks.get(name) or {}).get("last_joined_by_account_chat") or {}
        return {str(k): dict(v) for k, v in raw.items()}

    def remove_task(name: str) -> None:
        if task_running(name):
            ui.notify(f"任务 #{name} 正在运行，请先停止再删除", type="warning")
            return
        delete_state["name"] = str(name)
        delete_label.text = f"确认删除任务 #{name}？任务配置会被移除，且不可恢复。"
        delete_label.update()
        delete_dlg.open()

    def _fill_form(cfg: dict) -> None:
        """把任务配置回填到「添加任务」弹窗表单（复制、编辑共用）。"""
        source_type = giveaway_source_type(cfg)
        account_select.value = list(cfg["accounts"])
        refresh_options()
        source_type_toggle.value = source_type
        bot_username_input.value = cfg.get("bot_username") or ""
        bot_scan_limit_input.value = cfg.get("scan_limit") or BAIBAOXIANG_SCAN_LIMIT
        channel_select.value = (
            []
            if source_type in (SOURCE_BOT, SOURCE_WIN)
            else [str(c) for c in cfg["chats"]]
        )
        manual_chats_input.value = ""
        keywords_input.value = "，".join(cfg.get("keywords") or [])
        max_joins_input.value = cfg.get("max_joins") or None
        auto_scan_switch.value = cfg["auto_scan"]
        auto_join_switch.value = cfg.get("auto_join", True)
        ignore_hist_switch.value = bool(cfg.get("ignore_history", True))
        delay_min_input.value = cfg["delay_min"]
        delay_max_input.value = cfg["delay_max"]
        win_switch.value = bool(cfg.get("win_detect", True))
        join_pace_min_input.value = cfg.get("join_pace_min")
        join_pace_max_input.value = cfg.get("join_pace_max")
        join_hourly_cap_input.value = cfg.get("join_hourly_cap")
        join_daily_cap_input.value = cfg.get("join_daily_cap")
        join_flood_buffer_input.value = cfg.get("join_flood_buffer")
        resolve_pace_min_input.value = cfg.get("resolve_pace_min")
        resolve_pace_max_input.value = cfg.get("resolve_pace_max")
        _apply_source_visibility()
        for el in (
            account_select,
            source_type_toggle,
            bot_username_input,
            bot_scan_limit_input,
            channel_select,
            manual_chats_input,
            keywords_input,
            max_joins_input,
            auto_scan_switch,
            auto_join_switch,
            ignore_hist_switch,
            delay_min_input,
            delay_max_input,
            win_switch,
            join_pace_min_input,
            join_pace_max_input,
            join_hourly_cap_input,
            join_daily_cap_input,
            join_flood_buffer_input,
            resolve_pace_min_input,
            resolve_pace_max_input,
        ):
            el.update()

    def _set_dialog_mode(edit: Optional[str]) -> None:
        """切换弹窗标题与确认按钮文案：None=添加新任务，否则=编辑对应任务。"""
        editing_name["name"] = edit
        add_dlg_title.text = f"编辑任务 #{edit}" if edit else "添加任务"
        add_dlg_title.update()
        add_dlg_submit.text = "保存修改" if edit else "确定添加"
        add_dlg_submit.update()

    def open_add_dialog() -> None:  # tgs-io-allow: 对话框打开时一次性读取
        # 打开前重读本地账号/频道缓存，替代原来的刷新图标
        refresh_options()
        _set_dialog_mode(None)
        add_dlg.open()

    def duplicate_task(name: str) -> None:  # tgs-io-allow: 用户复制任务时一次性读取
        cfg = tasks.get(name)
        if cfg is None:
            return
        refresh_options()
        _fill_form(cfg)
        _set_dialog_mode(None)
        # 参数已回填到弹窗，弹窗本身就是"复制成功"的反馈，不再额外弹提示
        add_dlg.open()

    def edit_task(name: str) -> None:  # tgs-io-allow: 用户编辑任务时一次性读取
        """编辑已有任务：回填参数到弹窗，保存时覆盖原任务（不新建、不自动启动）。"""
        cfg = tasks.get(name)
        if cfg is None:
            return
        if task_running(name):
            ui.notify(f"任务 #{name} 正在运行，请先停止再编辑", type="warning")
            return
        refresh_options()
        _fill_form(cfg)
        _set_dialog_mode(str(name))
        add_dlg.open()

    async def start_task(name: str, set_status: Callable[[bool], None]) -> None:
        async def _auto_stop_later(_n: str, _mins: int, _ts: float) -> None:
            """最长运行时长到点自动停止；手动停止或重启后旧定时器失效。"""
            await asyncio.sleep(_mins * 60)
            cfg_late = tasks.get(_n)
            if cfg_late is None or cfg_late.get("_start_ts") != _ts:
                return
            eng = get_engine(_n)
            if eng is not None and eng.running:
                # 超时自动停止：标记停止原因，结束回调据此显示「已停止」而非「已完成」
                cfg_late["_stop_requested"] = True
                if capture_engine_stats(_n):
                    _persist()
                try:
                    await asyncio.to_thread(eng.stop)
                except Exception:
                    logger.debug("任务运行超时自动停止失败", exc_info=True)
                # 定时器在后台任务里触发，ui.context 无槽栈，需显式进入 client
                _notify_alert(
                    client,
                    f"任务 #{_n} 已达最长运行时长 {_mins} 分钟，自动停止",
                    "warning",
                    "推送任务超时自动停止提醒失败",
                )

        cfg = tasks[name]
        if task_running(name):
            ui.notify(f"任务 #{name} 正在运行或排队中，请先停止", type="warning")
            return

        # 运行中每次统计变化都写回配置并定期落盘，停止/重启后明细仍可查
        last_saved = {"joined": -1, "ts": 0.0}
        # 卡片状态刷新的去重标记：进度没变就不重绘，避免每秒无谓更新
        last_status = {"sig": None}
        # 本次运行序号与日志句柄：反复启动时用「第 N 次启动/结束」分隔线切分日志，
        # 同一份共用日志里也能一眼看出每段属于第几次运行
        run_no = int(cfg.get("run_count") or 0) + 1
        log = make_log(name)

        def _on_stats(payload: dict, _n: str = name) -> None:
            cfg_now = tasks.get(_n)
            if cfg_now is None:
                return
            joined = int(payload.get("joined") or 0)
            by_account = {
                str(k): int(v) for k, v in (payload.get("by_account") or {}).items()
            }
            by_chat = {
                str(k): {str(c): int(n) for c, n in (v or {}).items()}
                for k, v in (payload.get("by_chat") or {}).items()
            }
            # 每秒一次的空 stats（本轮 0 参与）不得清空上一轮明细，见 capture_engine_stats
            if joined > 0 or by_account:
                cfg_now["last_joined"] = joined
                cfg_now["last_joined_by_account"] = by_account
                cfg_now["last_joined_by_account_chat"] = by_chat
            # 每秒刷新卡片/表格里的运行状态与扫描进度（如「扫描中 (3/12)」），
            # 中奖消息回扫进度单独刷新
            sig = (
                joined,
                str(payload.get("progress") or ""),
                str(payload.get("sweep") or ""),
            )
            if sig != last_status["sig"] and task_running(_n):
                last_status["sig"] = sig
                cb_now = _GLOBAL_STATUS_CBS.get(engine_key(_n))
                if cb_now is not None:
                    _apply_status(cb_now, True)
            now = time.monotonic()
            if joined == last_saved["joined"] and now - last_saved["ts"] < 30:
                return
            last_saved["joined"] = joined
            last_saved["ts"] = now
            _persist()

        def _on_finish(_n: str = name) -> None:
            # 运行结束/停止：按启动时间计算执行时长并持久化，
            # 同时保存本次新参与抽奖总数与各账号分布，供表格与明细展示
            cfg_done = tasks.get(_n)
            if cfg_done is not None:
                if cfg_done.get("_start_ts"):
                    cfg_done["last_duration"] = format_duration(
                        time.time() - cfg_done["_start_ts"]
                    )
                # 手动/超时停止=已停止，自然跑完=已完成；结束前清掉停止标记
                cfg_done["last_outcome"] = (
                    "已停止" if cfg_done.pop("_stop_requested", None) else "已完成"
                )
                capture_engine_stats(_n)
                _persist()
                # 结束分隔线：与启动线配对，标明这一段是第几次运行
                log(
                    f"──── 第 {run_no} 次结束：耗时 "
                    f"{cfg_done.get('last_duration') or '—'}，"
                    f"新参与 {int(cfg_done.get('last_joined') or 0)} 个 ────"
                )
            cb = _GLOBAL_STATUS_CBS.get(engine_key(_n))
            if cb is not None:
                _apply_status(cb, False)

        def _account_busy(acct: str) -> bool:
            """该账号是否仍被其他运行中的抽奖任务占用（不能并行建立连接）。"""
            for other, ocfg in tasks.items():
                if other == name or acct not in (ocfg.get("accounts") or []):
                    continue
                eng = get_engine(other)
                if eng is not None and eng.running:
                    return True
            return False

        def _start_channels_full_leave(ev: dict) -> None:
            """频道/群组已满：自动建退频道任务（阈值 1 天）并后台执行。"""
            acct = str(ev.get("account") or "").strip()
            if not acct:
                return
            busy = _account_busy(acct)
            task = create_auto_leave_task(
                workdir,
                acct,
                detail=str(ev.get("detail") or ""),
                status="排队等待账号空闲" if busy else "待执行",
            )
            if task is None:
                return
            session_dir = Path(
                str(ev.get("session_dir") or cfg.get("session_dir") or ".")
            )

            async def _run() -> None:
                await run_auto_leave_task(
                    workdir,
                    session_dir,
                    task["id"],
                    wait_busy=lambda: _account_busy(acct),
                    log=make_log("自动退频道"),
                )

            asyncio.create_task(_run())

        def _on_event(ev: dict) -> None:
            """引擎事件 → 顶部通知/消息中心 + 持久化（按事件类型分发，见 handle_giveaway_event）"""
            if ev.get("type") == "join_success":
                # 加入成功只把该账号的统计 +1，不做全量扫描
                from tg_signer.webui.channel_stats import bump_joined_stats

                bump_joined_stats(
                    workdir,
                    str(ev.get("account") or ""),
                    str(ev.get("kind") or ""),
                )
            handle_giveaway_event(client, workdir, ev)
            if ev.get("type") == "channels_full":
                _start_channels_full_leave(ev)

        def _begin_engine_run() -> bool:
            engine = ensure_engine(name)
            start_ts = time.time()
            # 引擎在独立子进程运行：WebUI 不再承载长时间扫描/并发账号的 CPU 与内存
            started = engine.start(
                cfg,
                log=log,
                on_event=_on_event,
                on_finish=_on_finish,
                on_stats=_on_stats,
            )
            if started:
                cfg["last_start_time"] = f"{datetime.now():%Y-%m-%d %H:%M:%S}"
                cfg["last_duration"] = ""
                cfg["_start_ts"] = start_ts
                cfg.pop("last_outcome", None)  # 重新跑：清掉上一轮的结束结果
                # 启动分隔线：子进程冷启动要数百毫秒，先落线再接它的首批日志
                cfg["run_count"] = run_no
                log(f"════ 第 {run_no} 次启动 ════")
                _persist()
                set_status(True)
                ui.notify(f"任务 #{name} 已启动", type="positive")
                # 超时自动停止：全局设置「抽奖任务超时」（分钟，0=不限）
                runtime_min = load_giveaway_timeout_min(workdir)
                if runtime_min > 0:
                    asyncio.create_task(_auto_stop_later(name, runtime_min, start_ts))
            else:
                reason = getattr(engine, "last_error", "") or (
                    "排队任务已满或仍在收尾，请稍后再试"
                )
                ui.notify(f"任务 #{name} 启动失败：{reason}", type="warning")
            return started

        _begin_engine_run()

    async def stop_task(name: str, set_status: Callable[[bool], None]) -> None:
        engine = get_engine(name)
        if engine is not None and engine.running:
            # 标记停止原因，结束回调据此写入「已停止」而不是「已完成」
            cfg = tasks.get(name)
            if cfg is not None:
                cfg["_stop_requested"] = True
            # 停止前先把当前统计落盘，避免明细只存在于内存
            if capture_engine_stats(name):
                _persist()
            # 停止内部会 terminate 子进程并最多等待 5 秒（失败再 kill 等 5 秒），
            # 必须放线程执行，否则事件循环卡住期间所有面板轮询与 websocket 都停摆。
            # 排队中的账号由 Runner 一并取消并释放租约，结束回调由它补发
            await asyncio.to_thread(engine.stop)
        else:
            set_status(False)

    def _apply_status(set_status: Callable[[bool], None], running: bool) -> None:
        try:
            set_status(running)
        except Exception:
            logger.debug("更新任务运行状态回调执行失败", exc_info=True)

    def _collect_cfg(expired_stop_streak: int) -> Optional[dict]:
        """读取弹窗表单并校验，构造任务配置；校验不通过返回 None。

        expired_stop_streak 为保存时的全局设置快照，随任务配置落盘。
        """
        accounts = list(account_select.value or [])
        # 清理历史标签后缀
        accounts = [str(a).replace(" ⚠️未授权", "") for a in accounts]
        if not accounts:
            ui.notify("请至少选择一个账号", type="warning")
            return None
        source_type = str(source_type_toggle.value or SOURCE_CHANNEL)
        source_type = (
            source_type if source_type in SOURCE_TYPE_LABELS else SOURCE_CHANNEL
        )
        is_win = source_type == SOURCE_WIN
        bot_username = str(bot_username_input.value or "").lstrip("@").strip()
        chats: List[str] = []
        if source_type in (SOURCE_BOT, SOURCE_WIN):
            if not bot_username and source_type == SOURCE_BOT:
                ui.notify("请填写要监控的机器人用户名", type="warning")
                return None
            # 中奖扫描留空 = 回扫全部已知机器人（抽奖任务参与过的 bot 记录在状态库）
            chats = [bot_username] if bot_username else []
        else:
            for cid in list(channel_select.value or []):
                chats.append(str(cid))
            for raw in _split_items(manual_chats_input.value or ""):
                parsed = parse_chat_id(raw)
                if parsed is not None and str(parsed) not in chats:
                    chats.append(str(parsed))
            if not chats:
                ui.notify("请至少选择或手动填写一个监控对象", type="warning")
                return None
        keywords = _split_items(keywords_input.value or "")
        try:
            max_joins = (
                max(0, int(max_joins_input.value))
                if max_joins_input.value is not None
                else None
            )
            delay_min = max(0, int(delay_min_input.value or 0))
            delay_max = max(0, int(delay_max_input.value or 0))
            join_pace_min = max(0, int(join_pace_min_input.value or 0))
            join_pace_max = max(0, int(join_pace_max_input.value or 0))
            join_hourly_cap = max(0, int(join_hourly_cap_input.value or 0))
            join_daily_cap = max(0, int(join_daily_cap_input.value or 0))
            join_flood_buffer = max(0, int(join_flood_buffer_input.value or 0))
            resolve_pace_min = max(0, int(resolve_pace_min_input.value or 0))
            resolve_pace_max = max(0, int(resolve_pace_max_input.value or 0))
            scan_limit = (
                max(1, int(bot_scan_limit_input.value or BAIBAOXIANG_SCAN_LIMIT))
                if source_type in (SOURCE_BOT, SOURCE_WIN)
                else None
            )
        except (TypeError, ValueError):
            ui.notify("参与上限/延迟/限流参数需为数字", type="warning")
            return None
        if delay_min > delay_max:
            delay_min, delay_max = delay_max, delay_min
        if join_pace_min > join_pace_max:
            join_pace_min, join_pace_max = join_pace_max, join_pace_min
        if resolve_pace_min > resolve_pace_max:
            resolve_pace_min, resolve_pace_max = resolve_pace_max, resolve_pace_min
        if source_type == SOURCE_BOT:
            # 机器人任务只处理已达标消息，自动加入无意义且可能误加推广目标
            if not keywords:
                keywords = [BAIBAOXIANG_KEYWORD]
            auto_join = False
        elif is_win:
            # 中奖扫描只回扫机器人私聊里的中奖通知，不参与抽奖、也不加群
            auto_join = False
        else:
            auto_join = bool(auto_join_switch.value)
        cfg = {
            "accounts": accounts,
            "chats": chats,
            "session_dir": str(Path(default_session_dir or ".")),
            "source_type": source_type,
            "bot_username": bot_username
            if source_type in (SOURCE_BOT, SOURCE_WIN)
            else "",
            "scan_limit": scan_limit,
            "expired_stop_streak": max(1, int(expired_stop_streak)),
            "keywords": keywords,
            "max_joins": max_joins,
            "auto_scan": True if is_win else bool(auto_scan_switch.value),
            "auto_join": auto_join,
            "ignore_history": bool(ignore_hist_switch.value),
            "delay_min": delay_min,
            "delay_max": delay_max,
            "confirm_wait": 8,
            "win_detect": True if is_win else bool(win_switch.value),
            "join_pace_min": join_pace_min,
            "join_pace_max": join_pace_max,
            "join_hourly_cap": join_hourly_cap,
            "join_daily_cap": join_daily_cap,
            "join_flood_buffer": join_flood_buffer,
            "resolve_pace_min": resolve_pace_min,
            "resolve_pace_max": resolve_pace_max,
        }
        return cfg

    async def on_add_task() -> None:
        # 止损条数按创建时的全局设置取快照：之后改设置不影响已建任务
        streak = await asyncio.to_thread(load_giveaway_expired_stop_streak, workdir)
        cfg = _collect_cfg(streak)
        if cfg is None:
            return
        edit = editing_name.get("name")
        if edit and edit in tasks:
            # 编辑模式：保留会话目录与上次运行统计等非表单字段，
            # 就地覆盖原任务，编号不变，也不自动启动（改完可反复点「启动」运行）
            old = tasks[edit]
            for key in (
                "session_dir",
                "run_count",
                "last_start_time",
                "last_duration",
                "last_outcome",
                "last_joined",
                "last_joined_by_account",
                "last_joined_by_account_chat",
                "last_sweep",
                "_start_ts",
                "_set_status",
            ):
                if key in old:
                    cfg[key] = old[key]
            tasks[edit] = cfg
            _persist()
            _set_dialog_mode(None)
            add_dlg.close()
            render_tasks()
            ui.notify(
                f"任务 #{edit} 已保存修改，可点击「启动」运行",
                type="positive",
            )
            return
        # 编号以磁盘顺序为准并在文件锁内落盘：其它页面/实例的旧快照不会冲掉新任务
        try:
            name = add_task_to_store(workdir, cfg)
        except (TimeoutError, OSError):
            ui.notify("保存任务配置失败，请稍后重试", type="warning")
            return
        store["seq"] = max(int(store.get("seq") or 1), int(name) + 1)
        tasks[name] = cfg
        ensure_engine(name)
        _set_dialog_mode(None)
        render_tasks()
        add_dlg.close()
        ui.notify(f"任务 #{name} 已添加，正在启动...", type="positive")
        # 直接 await：on_click 事件处理本身带槽栈上下文，启动里的 ui.notify 才能弹；
        # asyncio.create_task 会开新任务、槽栈为空，后台更新 UI 直接抛 RuntimeError
        await start_task(name, tasks[name]["_set_status"])

    def _card_time_html(text: str) -> str:
        return (
            '<div class="tgs-fields">'
            '<div class="tgs-field tgs-field-full">'
            '<span class="tgs-field-k">执行时间</span>'
            f'<span class="tgs-field-v">{escape(str(text))}</span>'
            "</div></div>"
        )

    def _card_sweep_html(text: str) -> str:
        """任务卡片的「中奖回扫」行：是否开启/运行中/上次进度都保留显示。"""
        return (
            '<div class="tgs-fields">'
            '<div class="tgs-field tgs-field-full">'
            '<span class="tgs-field-k">中奖回扫</span>'
            f'<span class="tgs-field-v">{escape(str(text))}</span>'
            "</div></div>"
        )

    def _card_sweep_state(name: str) -> str:
        """「中奖回扫」文案：未开启时明确标注，开启时展示进度或运行状态。"""
        cfg = tasks.get(name) or {}
        if not bool(cfg.get("win_detect", True)):
            return "未开启"
        sweep = _sweep_text(name)
        if sweep:
            return sweep
        return "进行中" if task_running(name) else "已开启"

    def _update_card_sweep(name: str, text: str) -> None:
        el = card_sweep_els.get(name)
        if el is None or card_sweep_texts.get(name) == text:
            return
        card_sweep_texts[name] = text
        try:
            el.content = _card_sweep_html(text)
        except Exception:
            logger.debug("刷新卡片中奖回扫状态失败", exc_info=True)

    def _card_time_text(name: str, running: bool) -> str:
        """卡片「执行时间」文案：运行中实时计算耗时，结束后用持久化时长。"""
        cfg = tasks.get(name) or {}
        start = str(cfg.get("last_start_time") or "") or "—"
        if running:
            start_ts = cfg.get("_start_ts")
            dur = format_duration(time.time() - start_ts) if start_ts else ""
        else:
            dur = str(cfg.get("last_duration") or "")
        return f"{start}（耗时 {dur}）" if dur and dur != "—" else start

    def _update_card_time(name: str, text: str) -> None:
        el = card_time_els.get(name)
        if el is None or card_time_texts.get(name) == text:
            return
        card_time_texts[name] = text
        try:
            el.content = _card_time_html(text)
        except Exception:
            logger.debug("刷新卡片执行时间失败", exc_info=True)

    def _list_text(items: List[str], limit: Optional[int] = None) -> str:
        """移动端展示用：数量 + 前 limit 项（None=全部），超出以省略号结尾。"""
        items = [str(i) for i in items if str(i)]
        if not items:
            return "—"
        shown = items if limit is None else items[:limit]
        more = "…" if len(shown) < len(items) else ""
        return f"{len(items)} 个：" + "、".join(shown) + more

    def render_tasks() -> None:
        task_list_container.clear()
        table_ref["table"] = None
        card_time_els.clear()
        card_time_texts.clear()
        card_sweep_els.clear()
        card_sweep_texts.clear()
        with task_list_container:
            if not tasks:
                ui.label("暂无任务，点击「添加任务」创建。").classes(
                    "text-sm text-gray-400 tgs-empty"
                )
                return
            columns = [
                {"name": "name", "label": "任务", "field": "name", "align": "left"},
                {
                    "name": "task_type",
                    "label": "类型",
                    "field": "task_type",
                    "align": "left",
                },
                {
                    "name": "accounts",
                    "label": "账号",
                    "field": "accounts",
                    "align": "left",
                },
                {
                    "name": "chats",
                    "label": "监控对象",
                    "field": "chats",
                    "align": "left",
                },
                {
                    "name": "keywords",
                    "label": "关键词",
                    "field": "keywords",
                    "align": "left",
                },
                {
                    "name": "ignore_hist",
                    "label": "允许重复参与",
                    "field": "ignore_hist",
                    "align": "left",
                },
                {
                    "name": "joined",
                    "label": "新参加",
                    "field": "joined",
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
                    "name": "sweep",
                    "label": "中奖回扫",
                    "field": "sweep",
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
                source_type = giveaway_source_type(cfg)
                is_bot_like = source_type in (SOURCE_BOT, SOURCE_WIN)
                bot_username = str(cfg.get("bot_username") or "").lstrip("@")
                if is_bot_like and bot_username:
                    chat_names = [f"@{bot_username}"]
                elif source_type == SOURCE_WIN:
                    # 中奖扫描留空机器人：回扫全部已知 bot
                    chat_names = ["全部已知机器人"]
                else:
                    chat_names = [chat_display(c) for c in cfg["chats"]]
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
                        "source_type": source_type,
                        "task_type": giveaway_type_label(cfg),
                        "accounts": ", ".join(cfg["accounts"]),
                        # 移动端卡片单行省略：显示数量 + 前 3 项，悬停/点击看全部
                        "accounts_summary": _list_text(cfg["accounts"], 3),
                        "accounts_full": _list_text(cfg["accounts"]),
                        "chats": f"{len(chat_names)} 个："
                        + "、".join(chat_names[:3])
                        + ("…" if len(chat_names) > 3 else ""),
                        "chats_summary": _list_text(chat_names, 3),
                        "chats_full": _list_text(chat_names),
                        # 中奖扫描不参与抽奖：关键词/重复参与/新参加均无意义
                        "keywords": (
                            "—"
                            if source_type == SOURCE_WIN
                            else ("、".join(cfg.get("keywords") or []) or "全部链接")
                        ),
                        "ignore_hist": (
                            "—"
                            if source_type == SOURCE_WIN
                            else ("是" if cfg.get("ignore_history", True) else "否")
                        ),
                        "joined": (
                            "—"
                            if source_type == SOURCE_WIN
                            else f"{joined_count(name)} 个"
                        ),
                        "last_time": str(cfg.get("last_start_time") or "") or "—",
                        "duration": duration_text,
                        "sweep": _sweep_text(name),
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
            card_badges: dict = {}
            # 移动端卡片操作按钮：随状态变化切换「启动/停止」显隐
            card_start_btns: dict = {}
            card_stop_btns: dict = {}
            # 「排队中」也算运行态（橙色）；「扫描中」也是运行态
            running_expr = (
                "props.row.status.startsWith('运行中')"
                " || props.row.status.startsWith('扫描中')"
                " || props.row.status.startsWith('停止中')"
                " || props.row.status.startsWith('排队中')"
            )
            table.add_slot(
                "body-cell-status",
                '<q-td :props="props">'
                f"<q-badge :color=\"props.row.status.startsWith('排队中') ? 'warning' : "
                f"(({running_expr}) ? 'info' : "
                "(props.row.status.startsWith('已完成') ? 'positive' : 'grey-6'))\">"
                "{{ props.row.status }}</q-badge></q-td>",
            )
            table.add_slot(
                "body-cell-actions",
                '<q-td :props="props" class="col-actions">'
                f'<q-btn v-if="!({running_expr})" flat dense color="primary" '
                'label="启动" @click="$parent.$emit(\'startTask\', props.row)" />'
                f'<q-btn v-if="({running_expr})" flat dense color="negative" '
                'label="停止" @click="$parent.$emit(\'stopTask\', props.row)" />'
                '<q-btn flat dense color="primary" '
                'label="编辑" @click="$parent.$emit(\'editTask\', props.row)" />'
                '<q-btn flat dense color="primary" '
                'label="明细" @click="$parent.$emit(\'detailTask\', props.row)" />'
                '<q-btn flat dense color="primary" '
                'label="复制" @click="$parent.$emit(\'copyTask\', props.row)" />'
                '<q-btn flat dense color="negative" '
                'label="删除" @click="$parent.$emit(\'deleteTask\', props.row)" />'
                "</q-td>",
            )

            def make_set_status(n: str) -> Callable[[bool], None]:
                def _set(running: bool) -> None:
                    text = "运行中（已参与0）" if running else "未运行"
                    if not running:
                        text = _ended_status(tasks.get(n))
                    else:
                        # 排队中 / 运行中 / 扫描中等状态统一由 _status_text 生成
                        text = _status_text(n)
                    cfg_now = tasks.get(n) or {}
                    start_ts = cfg_now.get("_start_ts")
                    dur = (
                        format_duration(time.time() - start_ts)
                        if running and start_ts
                        else (str(cfg_now.get("last_duration") or "") or "—")
                    )
                    sweep = _sweep_text(n)
                    for r in table.rows:
                        if r["name"] == str(n):
                            r["status"] = text
                            r["duration"] = dur
                            r["sweep"] = sweep
                            try:
                                table.update()
                            except Exception:
                                logger.debug("刷新任务表格 UI 失败", exc_info=True)
                            break
                    badge = card_badges.get(str(n))
                    if badge is not None:
                        try:
                            badge.props(f"color={_badge_color(running, text)}")
                            # 状态徽标拼接回扫进度：回扫时显示「状态 · 回扫进度」
                            badge.text = f"{text} · {sweep}" if sweep else text
                            badge.update()
                        except Exception:
                            logger.debug("刷新任务状态徽标 UI 失败", exc_info=True)
                    # 移动端卡片的「启动/停止」按钮随运行状态切换
                    start_btn = card_start_btns.get(str(n))
                    if start_btn is not None:
                        try:
                            start_btn.set_visibility(not running)
                            start_btn.update()
                        except Exception:
                            logger.debug("刷新卡片启动按钮失败", exc_info=True)
                    stop_btn = card_stop_btns.get(str(n))
                    if stop_btn is not None:
                        try:
                            stop_btn.set_visibility(running)
                            stop_btn.update()
                        except Exception:
                            logger.debug("刷新卡片停止按钮失败", exc_info=True)
                    _update_card_time(str(n), _card_time_text(str(n), running))
                    # 卡片的「中奖回扫」行随运行状态刷新
                    if str(n) in card_sweep_els:
                        _update_card_sweep(str(n), _card_sweep_state(str(n)))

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

            def on_edit_event(e) -> None:
                row = e.args
                if isinstance(row, dict) and row.get("name"):
                    edit_task(str(row["name"]))

            def on_detail_event(e) -> None:
                row = e.args
                if isinstance(row, dict) and row.get("name"):
                    open_detail(str(row["name"]))

            def on_delete_event(e) -> None:
                row = e.args
                if isinstance(row, dict) and row.get("name"):
                    remove_task(str(row["name"]))

            table.on("startTask", on_start_event)
            table.on("stopTask", on_stop_event)
            table.on("copyTask", on_copy_event)
            table.on("editTask", on_edit_event)
            table.on("detailTask", on_detail_event)
            table.on("deleteTask", on_delete_event)

            # —— 移动端卡片列表 ——
            mobile_cards = ui.column().classes("w-full gap-2 tgs-mobile-cards")
            shown_rows = rows[: mobile_state["limit"]]

            async def _card_start(nn: str, cb) -> None:
                await start_task(nn, cb)
                render_tasks()

            async def _card_stop(nn: str, cb) -> None:
                await stop_task(nn, cb)
                render_tasks()

            with mobile_cards:
                for row in shown_rows:
                    n = str(row["name"])
                    running = task_running(n)
                    set_status = make_set_status(n)
                    time_text = _card_time_text(n, running)
                    with ui.card().classes("w-full mobile-list-card border"):
                        with ui.row().classes(
                            "w-full items-center gap-2 no-wrap justify-between tgs-card-head"
                        ):
                            ui.label(f"任务 #{n}").classes("text-base font-semibold")
                            with ui.row().classes("items-center gap-1 no-wrap"):
                                # 中奖回扫进度合并进状态徽标，回扫时显示「状态 · 回扫进度」
                                badge_text = (
                                    f"{row['status']} · {row['sweep']}"
                                    if row["sweep"]
                                    else row["status"]
                                )
                                badge = ui.badge(badge_text).props(
                                    f"color={_badge_color(running, row['status'])}"
                                )
                                card_badges[n] = badge
                        if row["source_type"] == SOURCE_WIN:
                            # 中奖扫描只回扫 bot 私聊：隐藏重复参与/关键词/新参加
                            ui.label(row["task_type"]).classes("tgs-card-meta")
                            card_fields = [
                                (
                                    "账号",
                                    row["accounts_summary"],
                                    True,
                                    True,
                                    row["accounts_full"],
                                ),
                                (
                                    "监控对象",
                                    row["chats_summary"],
                                    True,
                                    True,
                                    row["chats_full"],
                                ),
                            ]
                        else:
                            repeat = (
                                "允许重复参与"
                                if row["ignore_hist"] == "是"
                                else "不允许重复参与"
                            )
                            ui.label(f"{row['task_type']} · {repeat}").classes(
                                "tgs-card-meta"
                            )
                            card_fields = [
                                (
                                    "账号",
                                    row["accounts_summary"],
                                    True,
                                    True,
                                    row["accounts_full"],
                                ),
                                (
                                    "监控对象",
                                    row["chats_summary"],
                                    True,
                                    True,
                                    row["chats_full"],
                                ),
                            ]
                            keywords = str(row["keywords"] or "")
                            if keywords and keywords not in ("—", "全部链接"):
                                card_fields.append(("关键词", keywords, True))
                            try:
                                joined = int(str(row["joined"]).strip() or 0)
                            except (TypeError, ValueError):
                                joined = 0
                            if joined > 0:
                                card_fields.append(("新参与", f"{joined} 个抽奖"))
                        mobile_card_fields(card_fields)
                        # 中奖回扫只对中奖扫描任务有意义，其余任务不再占一行「未开启」
                        sweep_text = _card_sweep_state(n)
                        if row["source_type"] == SOURCE_WIN:
                            card_sweep_els[n] = ui.html(
                                _card_sweep_html(sweep_text)
                            ).classes("w-full")
                            card_sweep_texts[n] = sweep_text
                        # 从未运行过的任务不显示空白的「执行时间 —」
                        if time_text and time_text != "—":
                            card_time_els[n] = ui.html(
                                _card_time_html(time_text)
                            ).classes("w-full")
                            card_time_texts[n] = time_text
                        with ui.row().classes("w-full mobile-card-actions"):
                            # 启动/停止两个按钮都创建，按运行状态切换显隐（创建后自动启动也能跟着变）
                            # 直接交给 NiceGUI 调度（它会带着元素槽栈上下文 await）：
                            # 自己 asyncio.create_task 会开新任务、槽栈为空，
                            # 启动流程里的 ui.notify 就抛「slot stack is empty」
                            async def _on_card_start(nn=n, cb=set_status) -> None:
                                await _card_start(nn, cb)

                            async def _on_card_stop(nn=n, cb=set_status) -> None:
                                await _card_stop(nn, cb)

                            start_btn = ui.button(
                                "启动",
                                on_click=_on_card_start,
                            ).props("flat dense color=primary")
                            stop_btn = ui.button(
                                "停止",
                                on_click=_on_card_stop,
                            ).props("flat dense color=negative")
                            if running:
                                start_btn.set_visibility(False)
                            else:
                                stop_btn.set_visibility(False)
                            card_start_btns[n] = start_btn
                            card_stop_btns[n] = stop_btn
                            ui.button(
                                "编辑",
                                on_click=lambda nn=n: edit_task(nn),
                            ).props("flat dense color=primary")
                            ui.button(
                                "明细",
                                on_click=lambda nn=n: open_detail(nn),
                            ).props("flat dense color=primary")
                            ui.button(
                                "复制",
                                on_click=lambda nn=n: duplicate_task(nn),
                            ).props("flat dense color=primary")
                            ui.element("div").classes("tgs-action-sep")
                            ui.button(
                                "删除",
                                on_click=lambda nn=n: remove_task(nn),
                            ).props("flat dense color=negative")
                limit = mobile_state["limit"]
                if len(rows) > limit:
                    ui.button(
                        f"展开更多（共 {len(rows)} 条）",
                        on_click=lambda: (
                            mobile_state.update(limit=limit + 5),
                            render_tasks(),
                        ),
                    ).props("flat dense").classes("w-full")
                elif len(rows) > 5:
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

    ui.label("监控频道抽奖链接并自动参与，支持多账号。").classes(
        "text-sm text-gray-500 tgs-tab-intro"
    )

    # —— 按任务 ID 复制 ——
    def open_copy_id_dlg() -> None:
        copy_id_input.value = None
        copy_id_dlg.open()

    def do_copy_by_id() -> None:
        """按任务 ID 复制：把该任务的参数回填到「添加任务」弹窗，确认后生成新任务。"""
        try:
            name = str(int(copy_id_input.value))
        except (TypeError, ValueError):
            ui.notify("请输入数字任务 ID", type="warning")
            return
        if name not in tasks:
            ui.notify(f"任务 #{name} 不存在", type="warning")
            return
        copy_id_dlg.close()
        duplicate_task(name)

    with (
        ui.dialog().props("transition-show=fade transition-hide=fade") as copy_id_dlg,
        ui.card().classes("w-full max-w-md"),
    ):
        add_dialog_close_button(copy_id_dlg)
        ui.label("按任务 ID 复制").classes("text-lg font-semibold")
        ui.label(
            "输入任务列表「任务」列里的编号，复制其参数到「添加任务」弹窗，"
            "确认后生成新任务。"
        ).classes("text-xs text-gray-500")
        copy_id_input = ui.number(label="任务 ID", min=1, format="%d").classes("w-full")
        with ui.row().classes("w-full justify-end"):
            ui.button("取消", on_click=copy_id_dlg.close).props("flat")
            ui.button("复制", color="primary", on_click=do_copy_by_id)

    # —— 删除任务确认：弹窗在页面级创建一次，避免列表重绘后按钮失效 ——
    delete_state: dict = {}

    def _do_remove_task() -> None:
        name = str(delete_state.pop("name", "") or "")
        delete_dlg.close()
        if not name or name not in tasks:
            return
        tasks.pop(name, None)
        _GLOBAL_REMOVED.setdefault(wd_key, set()).add(name)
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
            ui.button("删除", color="negative", on_click=_do_remove_task)

    # 顶部操作行与其它 tab 统一：主操作在左，次要操作在右，整行两端对齐
    with ui.row().classes(
        "w-full items-center justify-between gap-2 flex-wrap tgs-tab-actions"
    ):
        ui.button("添加任务", icon="add", on_click=open_add_dialog)
        ui.button(
            "按 ID 复制",
            icon="content_copy",
            on_click=open_copy_id_dlg,
        ).props("outline color=primary").tooltip("输入任务 ID，复制该任务的参数")
    task_list_container = ui.column().classes("w-full gap-2")
    mobile_state = {"limit": 5}

    ui.separator()

    def clear_log() -> None:
        log_buf.clear()
        _seen["n"] = 0

    def copy_log() -> None:
        copy_log_lines(log_buf)

    def copy_debug_log() -> None:  # tgs-io-allow: 用户点击复制调试日志时一次性读取
        """复制调试日志：环境信息 + 任务配置/状态 + 任务历史 + giveaway.log 尾部。

        手机端报错后一键复制，粘贴到电脑即可拿到定位/复现所需的全部上下文。
        """
        wd = Path(workdir)
        # tasks 里存有 UI 回调（_set_status 等 _ 前缀内部键），不能直接序列化
        serializable_tasks = {
            n: {k: v for k, v in cfg.items() if not str(k).startswith("_")}
            for n, cfg in tasks.items()
        }
        sections: list[tuple[str, str]] = [
            ("任务配置（所有抽奖任务）", pretty_json(serializable_tasks)),
            ("任务状态", pretty_json({n: _status_text(n) for n in tasks})),
        ]
        try:
            hist = json.loads(
                (wd / "webui_task_history.json").read_text(encoding="utf-8-sig")
            )
            if isinstance(hist, list) and hist:
                sections.append(("任务历史（最近15条）", pretty_json(hist[-15:])))
        except (OSError, json.JSONDecodeError):
            logger.debug("读取任务历史失败", exc_info=True)
        sections.append(
            (
                "logs/giveaway.log 最近500行",
                read_file_tail(
                    wd / "logs" / "giveaway.log", max_lines=COPY_LOG_MAX_LINES
                ),
            )
        )
        copy_text_to_clipboard(build_debug_report(wd, sections))
        ui.notify(
            "已复制调试日志（含环境信息与任务配置），粘贴给电脑即可排查",
            type="positive",
        )

    def debug_log_button() -> None:
        ui.button("复制调试信息", icon="bug_report", on_click=copy_debug_log).props(
            "flat dense"
        ).tooltip("复制环境信息+任务配置+任务历史+日志文件，粘贴到电脑排查复现")

    log_panel = LogPanel(
        "共用日志（所有任务）",
        max_lines=1000,
        height=320,
        empty_text="暂无共用日志，任务开始运行后会显示在这里",
        title_classes="font-semibold",
        row_classes="w-full items-center justify-between",
        extra_buttons=debug_log_button,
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

    async def _poll_loop() -> None:
        failures = 0
        while True:
            await asyncio.sleep(poll_delay(2.0, failures))
            if not is_client_alive(client):
                return
            failures = 0
            try:
                if not should_poll(client, "giveaway"):
                    # 页面不可见/不在该 tab 时跳过刷新，仅推进日志游标（保留最近 200 行）
                    _seen["n"] = max(_seen["n"], len(log_buf) - 200)
                    continue
                table = table_ref["table"]
                # 运行中/排队中的任务需始终置顶：顺序变化（如排队转运行）时整表重绘
                if table is not None:
                    try:
                        current = [str(r.get("name") or "") for r in table.rows]
                        if current != [str(n) for n in _ordered_task_names()]:
                            with client:
                                render_tasks()
                            table = table_ref["table"]
                    except Exception:
                        logger.debug("轮询重建任务列表排序失败", exc_info=True)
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
                                new_joined = f"{joined_count(n)} 个"
                                if r.get("joined") != new_joined:
                                    r["joined"] = new_joined
                                    changed = True
                                cfg_now = tasks[n]
                                start_ts = cfg_now.get("_start_ts")
                                if start_ts and task_running(n):
                                    dur = format_duration(time.time() - start_ts)
                                    if r.get("duration") != dur:
                                        r["duration"] = dur
                                        changed = True
                                # 移动端卡片：运行中每秒刷新耗时，结束后显示持久化时长
                                _update_card_time(
                                    n, _card_time_text(n, task_running(n))
                                )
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
                            log_panel.push(line)
                        except Exception:
                            logger.debug("推送新日志到界面日志区失败", exc_info=True)
            except Exception:
                failures += 1
                logger.exception("抽奖面板轮询刷新失败（连续 %s 次）", failures)

    create_poll_task(_poll_loop(), name="giveaway-poll", client=client)

    # —— 参与明细弹窗：按用户显示本次/上次新参加的抽奖数 ——
    with (
        ui.dialog().props("transition-show=fade transition-hide=fade") as detail_dlg,
        ui.card().classes("w-full max-w-md"),
    ):
        add_dialog_close_button(detail_dlg)
        detail_title_label = ui.label("参与明细").classes("text-lg font-semibold")
        detail_total_label = ui.label("").classes("text-sm text-gray-700")
        detail_list = ui.column().classes("w-full gap-1")

    def open_detail(name: str) -> None:  # tgs-io-allow: 对话框打开时一次性读取
        by_acct = joined_by_account(name)
        by_acct_chat = joined_by_account_chat(name)
        total = joined_count(name)
        engine = get_engine(name)
        running = engine is not None and engine.running
        live_joined = int(getattr(engine, "joined", 0) or 0) if engine else 0
        scope = "本次运行" if running else "上次运行"
        # 明细只在产生新参与时更新：运行中但本轮还没参与时，看到的是上次运行的记录
        hint = (
            "（本次运行暂无新参与，以下为上次运行记录）"
            if (running and live_joined <= 0)
            else ""
        )
        detail_title_label.text = f"任务 #{name} 参与明细"
        detail_total_label.text = f"{scope}共新参加 {total} 个抽奖{hint}"
        detail_list.clear()
        with detail_list:
            if not by_acct:
                ui.label("暂无参与记录").classes("text-sm text-gray-400 tgs-empty")
            else:
                for acct in sorted(by_acct, key=lambda a: by_acct[a], reverse=True):
                    with ui.column().classes("w-full gap-0.5"):
                        with ui.row().classes("w-full items-center justify-between"):
                            ui.label(acct).classes("text-sm font-medium")
                            ui.badge(f"{by_acct[acct]} 个抽奖", color="primary")
                        # 该账号在每个来源频道/群组新参与的抽奖数
                        chats = by_acct_chat.get(acct) or {}
                        for chat_name in sorted(
                            chats, key=lambda c: chats[c], reverse=True
                        ):
                            shown = str(chat_name)
                            if len(shown) > 24:
                                shown = shown[:24] + "…"
                            with ui.row().classes(
                                "w-full items-center justify-between pl-4"
                            ):
                                ui.label(f"└ {shown}").classes("text-xs text-gray-600")
                                ui.badge(f"{chats[chat_name]} 个", color="grey")
        detail_dlg.open()

    # —— 添加任务弹窗 ——
    with (
        ui.dialog().props("transition-show=fade transition-hide=fade") as add_dlg,
        ui.card().classes("w-full max-w-3xl tgs-dialog-card"),
    ):
        add_dialog_close_button(add_dlg)
        add_dlg_title = ui.label("添加任务").classes("text-lg font-semibold")
        with ui.row().classes("items-end w-full gap-3 flex-wrap"):
            source_type_toggle = ui.toggle(
                {
                    SOURCE_CHANNEL: "频道/群组",
                    SOURCE_BOT: "百宝箱扫描",
                    SOURCE_WIN: "中奖扫描",
                },
                value=SOURCE_CHANNEL,
                on_change=lambda _: _apply_source_visibility(),
            ).props("dense")
            bot_username_input = ui.input(
                label="机器人用户名",
                value="",
            ).classes("w-56")
            bot_scan_limit_input = ui.number(
                label="回扫消息条数",
                value=BAIBAOXIANG_SCAN_LIMIT,
                min=1,
                max=1000,
                format="%d",
            ).classes("w-44")
        with ui.row().classes("items-end w-full gap-2 no-wrap"):
            account_select = (
                ui.select(
                    label="选择账号（可多选）",
                    options=[],
                    multiple=True,
                    clearable=True,
                )
                .classes("flex-grow min-w-0")
                .props("use-chips")
            )
            attach_select_all(account_select)

        with ui.column().classes("w-full gap-2") as channel_pick_row:
            with ui.row().classes(
                "items-end w-full gap-2 no-wrap tgs-channel-pick-row"
            ):
                channel_select = (
                    ui.select(
                        label="监控频道/群组（可混选、可搜索）",
                        options={},
                        multiple=True,
                    )
                    .classes("flex-grow min-w-0")
                    .props("use-chips use-input options-dense")
                )
                channel_type_toggle = ui.toggle(
                    {"all": "全部", "channel": "仅频道", "group": "仅群组"},
                    value="all",
                    on_change=lambda _: apply_channel_filter(),
                ).props("dense")
            manual_chats_input = ui.input(
                label="手动添加频道（逗号分隔 chat_id 或 @username）",
                placeholder="-1001234567890, @somechannel",
            ).classes("w-full")

        keywords_input = ui.input(
            label="消息关键词（逗号分隔，留空=含 bot 链接就参与）",
            value="，".join(DEFAULT_KEYWORDS),
        ).classes("w-full")
        # 核心参与选项按 2×2 排布：移动端不再每个开关独占一行，
        # 首屏高度从溢出 378px 收敛到可视区内
        with ui.grid(columns=2).classes(
            "tgs-form-grid w-full gap-x-3 gap-y-1 items-center"
        ):
            max_joins_input = ui.number(
                label="参与条数上限（留空=不限）",
                value=None,
                min=0,
                max=10000,
                placeholder="不限",
                format="%d",
            ).classes("w-full")
            auto_scan_switch = ui.switch("启动时自动扫描一轮", value=True)
            auto_join_switch = ui.switch("自动加入抽奖要求的频道/群组", value=True)
            ignore_hist_switch = ui.switch(
                "允许重复参与（忽略历史成功记录）", value=True
            )

        def _range_inputs(
            title: str,
            *,
            low: int,
            high: int,
            max_value: int,
            low_cls: str = "w-24",
            high_cls: str = "w-24",
        ) -> tuple[ui.number, ui.number]:
            """上下限共用一个标签：左侧为下限、右侧为上限，用输入框前缀区分。"""
            with ui.row().classes("items-center gap-1 no-wrap"):
                ui.label(title).classes("text-sm text-gray-600 shrink-0")
                low_input = (
                    ui.number(value=low, min=0, max=max_value, format="%d")
                    .props('prefix="下限"')
                    .classes(low_cls)
                )
                ui.label("～").classes("text-gray-400 shrink-0")
                high_input = (
                    ui.number(value=high, min=0, max=max_value, format="%d")
                    .props('prefix="上限"')
                    .classes(high_cls)
                )
            return low_input, high_input

        # 高级参数（参与延迟、限流配额）统一收进折叠区：
        # 添加任务默认只需填频道与关键词，首屏不再被这些调优项撑出一屏滚动
        with ui.expansion("高级参数（延迟与限流）", icon="shield").classes(
            "w-full"
        ) as rate_limit_expansion:
            with ui.row().classes("items-end w-full gap-3 flex-wrap") as delay_row:
                delay_min_input, delay_max_input = _range_inputs(
                    "参与前随机延迟（秒）", low=3, high=10, max_value=600
                )

            with ui.row().classes("items-end w-full gap-3 flex-wrap") as join_limit_row:
                join_pace_min_input, join_pace_max_input = _range_inputs(
                    "加入间隔（秒）",
                    low=int(JOIN_PACE_RANGE[0]),
                    high=int(JOIN_PACE_RANGE[1]),
                    max_value=3600,
                )
                join_hourly_cap_input = ui.number(
                    label="每账号 1 小时加入上限（0=不限）",
                    value=JOIN_HOURLY_CAP,
                    min=0,
                    max=1000,
                    format="%d",
                ).classes("w-60")
                join_daily_cap_input = ui.number(
                    label="每账号 24 小时加入上限（0=不限）",
                    value=JOIN_DAILY_CAP,
                    min=0,
                    max=10000,
                    format="%d",
                ).classes("w-64")
            with ui.row().classes("items-end w-full gap-3 flex-wrap"):
                resolve_pace_min_input, resolve_pace_max_input = _range_inputs(
                    "解析间隔（秒）",
                    low=int(RESOLVE_PACE_RANGE[0]),
                    high=int(RESOLVE_PACE_RANGE[1]),
                    max_value=600,
                )
                join_flood_buffer_input = ui.number(
                    label="限流额外缓冲（秒）",
                    value=JOIN_FLOOD_BUFFER,
                    min=0,
                    max=600,
                    format="%d",
                ).classes("w-48")
            ui.label("间隔过小会增加限流等待；0=不限制。").classes(
                "text-xs text-gray-500"
            )

        with ui.row().classes("items-end w-full gap-3 flex-wrap"):
            win_switch = ui.switch(
                "中奖识别（私聊命中自动提醒）",
                value=True,
            )

        def _apply_source_visibility() -> None:
            """按任务类型切换表单项：机器人任务只保留与回扫相关的配置。

            中奖扫描只回扫机器人私聊里的中奖通知，不扫描频道、不参与抽奖，
            因此参与相关的关键词、参与上限、重复参与、参与延迟、限流节奏
            以及中奖识别开关都隐藏（引擎侧强制关闭/开启）。
            """
            source_type = str(source_type_toggle.value or SOURCE_CHANNEL)
            is_bot = source_type == SOURCE_BOT
            is_win = source_type == SOURCE_WIN
            is_bot_like = is_bot or is_win
            bot_username_input.visible = is_bot_like
            bot_scan_limit_input.visible = is_bot_like
            channel_pick_row.visible = not is_bot_like
            auto_join_switch.visible = not is_bot_like
            # 机器人任务不自动加群：加入配额/节奏选项都无意义
            join_limit_row.visible = not is_bot_like
            join_flood_buffer_input.visible = not is_bot_like
            # 中奖扫描：参与/频道相关选项一律隐藏
            keywords_input.visible = not is_win
            max_joins_input.visible = not is_win
            ignore_hist_switch.visible = not is_win
            auto_scan_switch.visible = not is_win
            delay_row.visible = not is_win
            rate_limit_expansion.visible = not is_win
            win_switch.visible = not is_win
            if is_bot:
                default_kw = "，".join(DEFAULT_KEYWORDS)
                if not (keywords_input.value or "").strip() or (
                    keywords_input.value == default_kw
                ):
                    keywords_input.value = BAIBAOXIANG_KEYWORD
                auto_join_switch.value = False
            if is_win:
                auto_join_switch.value = False
                auto_scan_switch.value = True
            for el in (
                bot_username_input,
                bot_scan_limit_input,
                channel_pick_row,
                auto_join_switch,
                auto_scan_switch,
                keywords_input,
                max_joins_input,
                ignore_hist_switch,
                delay_row,
                rate_limit_expansion,
                win_switch,
                join_limit_row,
                join_flood_buffer_input,
            ):
                try:
                    el.update()
                except Exception:
                    logger.debug("切换任务类型表单项失败", exc_info=True)

        _apply_source_visibility()

        with ui.expansion("参与规则与风险", icon="help_outline").classes("w-full"):
            ui.label("⚠ 参与需账号已加入频道；自动加入为激进模式，可能误加。").classes(
                "text-xs text-amber-600"
            )
            ui.label(
                "参与 = 以账号身份向抽奖机器人发送 /start（等同手动点开链接）；"
                "机器人若弹出「确认参与」类按钮会自动点击；开启自动加入后，机器人"
                "回复消息中出现的频道/群组链接会被逐一加入（激进模式，可能误加）。\n"
                "「百宝箱扫描」直接扫描该 bot 私聊里的「您已获得抽奖资格（已达标）」"
                "消息并点击「点击参与抽奖」，无需监控频道、也不会自动加群。\n"
                "「中奖扫描」只回扫该 bot 私聊里的中奖通知并提醒，不参与抽奖、不加群；"
                "机器人用户名留空时回扫全部已知机器人（即抽奖任务参与过的 bot）。\n"
                "中奖识别会在 bot 私聊出现中奖消息时转发提醒并写入消息中心；转发目标"
                "与微信推送（Server酱）在右上角消息中心统一设置，任务启动时也会回扫"
                "各 bot 私聊，补捡停机期间的中奖通知。\n"
                "请确保账号已加入所监控的频道。"
            ).classes("text-xs text-gray-500").style("white-space: pre-line")
        with ui.row().classes("w-full justify-end tgs-dialog-footer"):
            ui.button("取消", on_click=add_dlg.close).props("flat")
            add_dlg_submit = ui.button(
                "确定添加", color="primary", on_click=on_add_task
            )

    refresh_options()
    render_tasks()
    return refresh_options
