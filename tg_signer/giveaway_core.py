"""自动抽奖引擎：识别频道消息中的 t.me/<bot>?start=<参数> 链接并自动参与。

典型链路：频道抽奖帖 -> 消息文本/隐藏超链接/内联按钮中的 bot 深度链接 ->
调用 messages.StartBot（等价于点开链接）-> 机器人若回复带「确认参与」类
回调按钮，再自动点击一次。

本模块只保留引擎（连接、扫描、去重、参与）与运行期调优常量；
纯文本/链接解析在 giveaway_parsing，参与记录持久化在 giveaway_state。

触发方式：启动时自动扫描最近消息并参与，本轮扫描完成后任务结束；
同一引擎在运行期间保持连接，便于完成本轮全部参与动作。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import random
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional, Tuple

from tg_signer.core import get_client, safe_disconnect
from tg_signer.giveaway_parsing import (
    _INVITE_LINK_RE,
    _POPUP_ENDED_RE,
    _POPUP_FAILED_RE,
    _POPUP_SUCCESS_RE,
    _TME_RE,
    DEFAULT_CONFIRM_KEYWORDS,
    DEFAULT_KEYWORDS,
    ECHO_GIVEAWAY_DETAIL_RE,
    JOIN_REQUIRED_POPUP_RE,
    JOIN_RETRY_BUTTON_KEYWORDS,
    PASSWORD_REQUIRE_RE,
    SCORE_BUTTON_RE,
    SCORE_SPEND_RE,
    WIN_ANNOUNCE_RE,
    WIN_MESSAGE_RE,
    WIN_PERSONAL_RE,
    _extract_emoji_order,
    _giveaway_title,
    _is_username_resolve_error,
    _message_text,
    _utf16_to_index,
    bot_is_blocked,
    bot_policy,
    callback_answer_text,
    extract_bot_links,
    extract_channel_targets,
    extract_giveaway_title,
    extract_join_name_links,
    extract_join_status_targets,
    extract_password_tasks,
    extract_speech_tasks,
    has_unactionable_checklist,
    is_emoji_verify_message,
    is_math_verify_message,
    math_verify_answer,
    message_is_draw_announce,
    message_matches_keywords,
    message_region_allowed,
    message_requires_password,
    message_requires_score,
    message_requires_speech,
    message_requires_username,
    parse_bot_start_link,
    parse_draw_date,
    reply_says_ended,
    reply_says_signup_success,
    win_alert_text,
    win_prize_is_virtual,
)
from tg_signer.giveaway_state import (
    JOIN_LOG_WINDOW,
    GiveawayState,
)
from tg_signer.locks import file_lock
from tg_signer.utils import atomic_write_json

logger = logging.getLogger(__name__)


# 同一 bot 连续 FLOOD_WAIT 达到该次数后，本轮运行熔断（不再对其 start_bot）
MAX_FLOOD_STRIKES = 3


# 单次限流要求等待超过该秒数时立即熔断该 bot（不必等满 MAX_FLOOD_STRIKES 次）
FLOOD_HARD_BLOCK_SECONDS = 300


# 同一 bot 相邻两次 StartBot 的最小间隔（秒）：一次参与流程会连发
# 1~3 次 start（初次 / 加入后重发 / 点参与按钮），间隔过密会触发账号级限流
START_MIN_INTERVAL = 8.0


# 确认按钮点击失败（网络超时/抖动/RPC 异常）后的 bot 级冷却（秒）：
# 冷却期内该账号对该 bot 不再发 start/点按钮。没有冷却时「加入成功→
# 重发 start→点击超时 30 秒→下一轮扫描立刻重试」会形成重试风暴，
# 每轮白烧一次完整超时且无法收敛（FLOOD 有冷却，网络超时没有）。
CLICK_FAILURE_COOLDOWN = 60


# 「点击后仍是参与入口卡片」连续失败熔断：同一（账号, bot, start 参数）
# 连续多次点击后 bot 都回同一张入口卡片，说明参与条件疑似永久不满足
# （加入目标已失效、未设置用户名、归属地不符等），每轮重复参与都会
# 白烧一次 start 且永不收敛。达到次数后进入冷却，冷却期内不再对该
# 抽奖发 start；参与成功后计数清零（重复参与重新计算）。
ENTRY_CARD_FAIL_LIMIT = 3
ENTRY_CARD_COOLDOWN = 1800


# 入口卡片 bot 级熔断：同一（账号, bot）对多个**不同抽奖**都只回入口卡片
# （如 @jdcj555_bot 每条抽奖都回同一张卡片），说明该 bot 的报名入口整体
# 不可用或需要未暴露的前置条件；逐条抽奖重试只会白烧点击、放大风控。
# 按不同 start 参数计数（同一抽奖重复失败只算一次），达到上限后本轮跳过
# 该 bot；任一抽奖参与成功即清零。
ENTRY_CARD_BOT_FAIL_LIMIT = 3
ENTRY_CARD_BOT_COOLDOWN = 1800


# 审批制私有群提交加入申请后、审批通过前的重试冷却（秒）：期间不重复
# 提交加入申请，也不把「申请已提交」当作已加入去发 start/点按钮
JOIN_PENDING_RETRY = 1800


# _try_confirm_button 遇到「抽奖已结束」弹窗时返回的未完成原因标记：
# 上层据此走已结束终态处理（不记参与、不重试），而不是按参与成功记录
CONFIRM_REASON_ENDED = "__ended__"


# _click_confirm 遇到「加入清单只有名称、没有任何可加入链接」时返回的原因：
# 这类回复无法加入也无法报名，不能记参与成功；上层标记为不可操作并进入
# 冷却，避免每轮重发 start 空转
CONFIRM_REASON_UNACTIONABLE = "__unactionable__"
UNACTIONABLE_COOLDOWN = 1800


# —— 加入频道限流保护 ——
# 抽奖参与通常要先加入条件频道；短时间大量 JoinChannel 会触发 FLOOD_WAIT，
# 更严重时触发不可重试的 PEER_FLOOD（该账号数小时到数天不能加群/参与）。
# 默认开启节流（见下），配额默认 0=不限制。
# 相邻两次 JoinChannel 的最小间隔（秒，区间内随机取值，模拟人工节奏）
JOIN_PACE_RANGE = (2.0, 5.0)


# 单账号滚动 1 小时内最多加入的频道/群组数（突发保护），0=不限制
JOIN_HOURLY_CAP = 0


# 单账号滚动 24 小时内最多加入的频道/群组数（跨进程重启同样生效），0=不限制
JOIN_DAILY_CAP = 0


# 加入类调用触发 FLOOD_WAIT 后，在 Telegram 要求的等待时间之外再缓冲的秒数
# （与加限流保护前一致：等待 wait+10 秒）
JOIN_FLOOD_BUFFER = 10


# 解析类调用（get_users/get_chat 等）的账号级最小间隔（秒），
# 避免一条消息里十几条链接连续 resolve 触发限流；默认开启
RESOLVE_PACE_RANGE = (4.0, 8.0)

# 单账号每 60 秒最多解析多少个目标（get_chat/get_users）；0=不限制。
# 解析间隔只约束相邻两次调用的空隙，长时间扫描累计解析量仍会很大；
# 实际间隔取「任务配置的随机间隔」与「60/该上限」的较大值，从源头平滑降速。
DEFAULT_RESOLVE_PER_MINUTE = 12

# 解析失败目标在账号内的冷却（秒）：同一账号对同一目标解析失败后，
# 冷却期内不再重复发起解析，避免坏目标每轮白白消耗解析配额。
RESOLVE_FAIL_COOLDOWN = 1800

# 解析结果持久化缓存（workdir 下的 JSON，按账号+目标隔离）：
# 跨任务/跨进程复用，避免每次重跑都把同一批目标重新解析一遍。
RESOLVE_CACHE_TTL = 7 * 86400
RESOLVE_CACHE_FILE = "giveaway_resolve_cache.json"


# —— 整批限流（共享出口/批量风控）联合冷却 ——
# 多账号并行扫描同一批导航频道时，往往在几分钟内一个接一个被 Telegram
# 罚 FLOOD_WAIT（日志表现：6 个账号同时「解析目标」限流 30~60 分钟）。
# 这是共享出口/整批行为触发的风控，而不是单账号偶发：继续让其余账号
# 扫描加入只会继续撞墙，且 Telegram 会把等待时间越罚越长。
# 判定：CLUSTER_FLOOD_WINDOW 秒内有 >= CLUSTER_FLOOD_ACCOUNT_LIMIT 个
# 账号被限流（记录跨进程落盘），则全局暂停加入与目标解析 CLUSTER_FLOOD_COOLDOWN 秒。
CLUSTER_FLOOD_ACCOUNT_LIMIT = 3
CLUSTER_FLOOD_WINDOW = 600
CLUSTER_FLOOD_COOLDOWN = 300.0
CLUSTER_FLOOD_CHECK_INTERVAL = 30.0


# 多账号向同一个群发送口令的最小间隔（秒，区间内随机）：各账号相互独立、
# 并行扫描时会同时命中同一条抽奖，几秒内扎堆发言容易被当成刷屏/机器人
PASSWORD_SEND_GAP_RANGE = (20.0, 45.0)


# 同一 bot 累计收到该次数「抽奖已结束」类回复后，本轮运行熔断该 bot
# （如 @Lottery8Bot 对所有 start 一律回复 "The event has ended or does not exist"）
MAX_ENDED_STRIKES = 3


# 扫描停止条件的默认值：连续这么多条「已开奖」的抽奖帖后，
# 认为再往前都是旧抽奖；WebUI 设置可覆盖，任务创建时写入任务配置
EXPIRED_STOP_STREAK = 5


# 单频道单次扫描的硬上限（条），防止无开奖日期标注时无限回溯
SCAN_HARD_CAP = 1000

# 频道/群组单轮每频道的默认扫描上限（条）：全局设置可覆盖
# （关键词未命中时不会触发「连续已开奖」止损，靠该上限兜底）
DEFAULT_SCAN_CAP = 500

# 抽奖消息过滤文本默认值（全局设置可增删）：扫描到的消息正文包含任一
# 文本即整条跳过——用于过滤节日推广等刷屏文案，按整段文本匹配（含标点）
DEFAULT_FILTER_TEXTS = ("新春将至，猫鼠王国迎来一年一度的福运庆典。",)

# 单频道扫描结果标记（组合任务解析后展示频道级数字进度，并用于失败重试
# 只重跑失败的频道）。格式：[频道完成] [3/5] 频道名称
CHAT_DONE_TAG = "[频道完成]"
CHAT_FAILED_TAG = "[频道失败]"
# 网络中断导致「没扫到」的对象：既不是成功也不是任务自身失败，单独标记，
# 由组合任务展示为未完成并只重跑这些对象
CHAT_UNFINISHED_TAG = "[频道未完成]"


# —— 账号级网络超时熔断 ——
# 同一账号连续 NET_TIMEOUT_PAUSE_STREAK 次网络超时/连接失败后，暂停该账号
# 扫描，避免整体断网时仍逐条硬等 30 秒超时把整轮任务空转到数小时。
# 暂停后按指数退避等待网络恢复再续扫剩余监控对象；累计等待超过
# NET_RESUME_TOTAL_SECONDS 仍未恢复才判定本轮扫描未完成（而不是提前放弃，
# 手机代理切换/运营商抖经常常要几分钟才恢复）。
NET_TIMEOUT_PAUSE_STREAK = 3

NET_TIMEOUT_PAUSE_SECONDS = 300

NET_RESUME_WAIT_SECONDS = 60

# 单次等待的退避上限（秒）：60 → 120 → 240 → 300 → 300…
NET_RESUME_MAX_WAIT_SECONDS = 300

# 每账号每轮最多等待网络恢复的总时长（秒），避免网络长时间不可用时无限占用任务
NET_RESUME_TOTAL_SECONDS = 600


# —— session 数据库被其他任务占用 ——
# 同一账号被另一个任务（中奖扫描、另一轮组合任务等）同时打开时，
# session 数据库会报 "database is locked"。连接阶段遇到该错误时按退避重试，
# 否则组合里的抽奖/中奖回扫子任务会在一次锁冲突后直接「没有可用账号，任务结束」。
# 重试次数与等待区间（秒，区间内随机取值，避免多账号同一时刻一起重连）
CONNECT_LOCK_RETRIES = 4
CONNECT_LOCK_RETRY_RANGE = (5.0, 15.0)


SEEN_CAP_PER_CHAT = 500  # 每频道保留的已处理消息 id 上限


# 首次记录某 bot 时的回看消息条数（初始基线）；之后按水位线增量扫描，
# 只处理比上次扫到的消息 id 更新的消息，该值不再参与日常回扫
WIN_SWEEP_LIMIT = 50


WIN_SWEEP_PAGE = 100  # 增量回扫单页拉取的消息条数


WIN_SWEEP_PAGE_MAX = 20  # 增量回扫最多翻页数（防水位线异常时无限翻页）

# 回扫相邻 bot 之间的随机间隔（秒）：避免单账号短时间内连发多次
# GetHistory，把连接打到 Transport flood 429
WIN_SWEEP_BOT_GAP_RANGE = (1.0, 2.0)

# 429 明细日志：同账号 60 秒内只记一条；60 秒窗口内 ≥3 个账号被 429 视为
# 「共享出口/IP 层风控」，否则视为单账号请求过密
TRANSPORT_FLOOD_LOG_INTERVAL = 60
TRANSPORT_FLOOD_CLUSTER_WINDOW = 60
TRANSPORT_FLOOD_CLUSTER_SIZE = 3
# 429 主动提醒节流（秒）：单账号 15 分钟一次，多账号同批 10 分钟一次，
# 避免限流期间又用有限配额刷自己的通知
TRANSPORT_FLOOD_ALERT_INTERVAL_SINGLE = 900
TRANSPORT_FLOOD_ALERT_INTERVAL_CLUSTER = 600


# —— 全局调用节奏（同进程内跨账号共享）——
# 所有账号合计每秒最多发起的 API 调用数；0=不限制。
# Transport flood 429 按出口 IP 计，账号一多单账号节流就管不住聚合速率，
# 默认 8 QPS 约为「4 个账号同时满速」的水平（单账号自然约 2 QPS）。
DEFAULT_GLOBAL_QPS = 8.0


# 同时进行扫描/回扫的账号数上限；0=不限制。
# 与 DEFAULT_GLOBAL_QPS 匹配：4 个账号并行即可打满令牌桶，再开更多只会排队。
DEFAULT_MAX_CONCURRENT_ACCOUNTS = 4


# 单账号 API 调用上限（次/秒）；0=不限制。
# 与「全局调用上限」互补：全局限住所有账号的合计速率，单账号上限防止某个
# 账号在别的账号排队时独自猛冲（单账号累计请求过密是解析限流的主要成因）。
DEFAULT_ACCOUNT_QPS = 1.0


# 全局限速游标文件（位于 workdir）：并行运行的多个抽奖任务进程共用同一
# 令牌桶，让「全局调用上限」按所有任务合计生效（锁文件为 <name>.lock）。
SHARED_RATE_FILE = "giveaway_global_rate.json"

# 共享游标距当前超过该秒数视为异常（时钟跳变/历史残留），直接重置，
# 避免任务长时间等待。12 账号 × 8 次/秒的排队量远小于该值。
SHARED_RATE_MAX_WAIT = 10.0


# —— 网络调用统一超时 ——
# 半开连接（手机切换网络/代理僵死）下 Pyrogram 请求可能永久挂起，导致引擎
# 任务协程卡死、WebUI 状态永不收敛。所有经引擎客户端发出的请求统一加超时：
# 单次请求超过 NET_CALL_TIMEOUT 秒按网络异常抛错，由各调用点的既有异常处理兜底。
# 默认 30 秒（原 90 秒）：限流/网络故障时快速失败，避免单请求卡 90 秒
# 导致连接堆积、触发更多超时请求形成雪崩。
NET_CALL_TIMEOUT = 30

# —— 账号级 API 统一节流（_TimeoutClient 层）——
# GiveawayEngine 自建的 _TimeoutClient 直接包 Pyrogram，不走 core.py
# BaseUserWorker._call_telegram_api 的统一限流。这里在 _TimeoutClient 层
# 补齐：per-account 串行锁 + 最小调用间隔，以及 Transport flood 429
# 识别与指数退避。
_CLIENT_API_LOCKS: Dict[str, asyncio.Lock] = {}
_CLIENT_API_LAST_CALL: Dict[str, float] = {}
_CLIENT_API_MIN_INTERVAL = 0.35  # 相邻 API 调用最小间隔（秒）
_CLIENT_TRANSPORT_FLOOD_BACKOFF = [5, 10, 20, 30]  # Transport 429 指数退避（秒）
# 网络超时后的重试退避（秒）：连续超时逐级加大，成功一次即清零。
# 网络差时 Pyrogram 会反复重试同一请求，不加退避会形成重试风暴。
_CLIENT_TIMEOUT_BACKOFF = [2, 5, 10, 20]
# 部分调用的独立超时（秒）：callback 答复默认与普通请求齐平（30 秒），
# 需校验多个频道身份的慢 bot 再按 bot 策略放宽（见 BotPolicy.callback_timeout）
_CALL_TIMEOUT_OVERRIDES: Dict[str, float] = {"request_callback_answer": 30}


async def _timeout_aiter(agen: Any, timeout: float, name: str = "") -> Any:
    """包装异步迭代器（如 get_chat_history）：每一批拉取限时，防遍历永久卡住。"""
    while True:
        try:
            item = await asyncio.wait_for(agen.__anext__(), timeout)
        except StopAsyncIteration:
            return
        except asyncio.TimeoutError:
            raise RuntimeError(
                f"网络请求 {name or '消息拉取'} 超时（{timeout:.0f} 秒，网络异常）"
            ) from None
        yield item


def _is_network_failure(exc: BaseException) -> bool:
    """判断异常是否为网络类失败（超时/连接断开/代理僵死）。

    _TimeoutClient 会把网络超时包成 RuntimeError，消息含「网络请求 … 超时」
    「网络异常」；原生 TimeoutError/ConnectionError/OSError 作为兜底。
    """
    msg = str(exc)
    if "网络请求" in msg and "超时" in msg:
        return True
    if "网络异常" in msg:
        return True
    return isinstance(
        exc, (asyncio.TimeoutError, TimeoutError, ConnectionError, OSError)
    )


def _is_db_locked_error(exc: BaseException) -> bool:
    """判断异常是否为 session 数据库被其他任务占用（sqlite database is locked）。

    多个任务使用同一账号时 session 文件互斥：连接阶段抛该错误不代表账号
    不可用，稍后重连通常即可恢复（见 CONNECT_LOCK_RETRIES）。
    """
    text = str(exc).lower()
    return "database is locked" in text or "database table is locked" in text


def _is_transport_flood(exc: BaseException) -> bool:
    """判断异常是否为 Telegram MTProto Transport flood 429 限流。

    Transport flood 发生在协议层而非 API 层，Pyrogram 不会把它映射成
    errors.FloodWait，错误消息里通常含 "429"、"Transport flood" 或
    "Please slow down"。识别后可触发指数退避而非落入通用重试逻辑。
    """
    msg = str(exc).lower()
    return any(k in msg for k in ("transport flood", "429", "please slow down"))


def _button_texts(message: Any) -> set:
    """消息内联按钮文案集合（用于比较 bot 是否把按钮改成「已参加」）。"""
    markup = getattr(message, "reply_markup", None)
    return {
        str(getattr(btn, "text", "") or "")
        for row in getattr(markup, "inline_keyboard", None) or []
        for btn in row or []
    }


def _text_says_click_success(text: str) -> bool:
    """点击后 bot 的回复/弹窗/被编辑卡片是否明确表示参与成功。

    口径与弹窗一致（已参加/已参与/参与成功/报名成功…），但排除
    「已参与人数」这类统计文案，以及「参与失败」类明确失败提示。
    """
    if not text or _POPUP_FAILED_RE.search(text):
        return False
    if "已参与人数" in text or "已参加人数" in text:
        return False
    return bool(_POPUP_SUCCESS_RE.search(text))


def _is_win_text(text: str) -> bool:
    """文本是否具备个人中奖特征（开奖公告与虚拟积分奖品不算）。"""
    if not text or not WIN_MESSAGE_RE.search(text):
        return False
    # 开奖结果公告（含防伪编号但恭喜的是别人）：跳过，不按中奖处理
    if WIN_ANNOUNCE_RE.search(text) and not WIN_PERSONAL_RE.search(text):
        return False
    # 奖品为站内虚拟积分「嫩妹币」「花币」：不转发、不推送
    # （奖品值换行写在下一行的写法同样识别）
    return not win_prize_is_virtual(text)


def _draw_expire_iso(draw: Optional[datetime]) -> str:
    """开奖时间 → 发言提醒的过期时间（ISO 字符串）；未解析出开奖时间时为空串。

    消息中心据此丢弃「抽奖早已开奖」的发言数提醒，避免过期任务一直提示。
    """
    return draw.isoformat(timespec="seconds") if draw is not None else ""


def _join_kind(chat: Any) -> str:
    """加入成功目标的类型：channel / supergroup / group（供统计 +1 用）。"""
    ctype = str(getattr(chat, "type", "")).upper().replace("CHATTYPE.", "")
    if ctype == "CHANNEL":
        return "channel"
    if ctype == "SUPERGROUP":
        return "supergroup"
    if ctype == "GROUP":
        return "group"
    return ""


# Transport flood 429 出现后多久内发生的会话重连/请求失败，视为该账号被限流
_TRANSPORT_FLOOD_ATTRIBUTION_WINDOW = 15.0

# 只有「请求超时」类失败才允许在窗口内直接归属，避免把别的账号的 429 算错
_TRANSPORT_FLOOD_TIMEOUT_WINDOW = 5.0

# 账户页展示的 Transport flood 限流时长（秒）：每次 429 重新计时
_TRANSPORT_FLOOD_LIMIT_SECONDS = 60

# 不可访问目标（CHANNEL_PRIVATE/CHANNEL_INVALID）的跳过有效期（秒）：
# 到期后允许再试一次加入，失败则重新计时，避免永久放弃或每轮撞墙
UNREACHABLE_TARGET_TTL = 24 * 3600

# 最近一次 Transport flood 429 的时刻（monotonic 秒），由日志探针写入
_LAST_TRANSPORT_FLOOD_AT = 0.0

_PROBE_INSTALLED = False


class _TransportFloodProbe(logging.Handler):
    """监听 Pyrogram 会话日志中的 429 Transport flood。

    协议层的 429 不会作为异常抛给调用方：Pyrogram 只打一条
    `Server sent transport error: 429 (Transport flood...)` 并重启会话，
    调用方最终拿到的是「Request timed out」。因此只能从日志里捕获时间点，
    再由 _TimeoutClient 结合「会话连接对象是否被替换」判断是哪个账号被限流。
    """

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)

    def emit(self, record: logging.LogRecord) -> None:
        global _LAST_TRANSPORT_FLOOD_AT
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - 日志格式化失败不影响业务
            return
        if "429" in message and "flood" in message.lower():
            _LAST_TRANSPORT_FLOOD_AT = time.monotonic()


def _install_transport_flood_probe() -> None:
    """安装一次日志探针（幂等），用于把协议层 429 同步到账号限流状态。"""
    global _PROBE_INSTALLED
    if _PROBE_INSTALLED:
        return
    _PROBE_INSTALLED = True
    logging.getLogger("pyrogram.session").addHandler(_TransportFloodProbe())


class _GlobalRateLimiter:
    """跨账号（可选跨进程）的令牌桶：限制所有账号合计的 API 发起速率。

    在锁内预约「下次可用时刻」并把游标推进一个间隔，睡眠放在锁外，
    因此多个账号是排队等待而非串行执行；rate<=0 表示不限制。

    传入 ``shared_path`` 时把游标落盘到 workdir 下的状态文件（带文件锁），
    同目录下并行运行的多个抽奖任务进程共用同一个令牌桶，避免多任务叠加
    击穿出口 IP 的 429 阈值。文件不可用时自动退化为进程内限速。
    """

    def __init__(self, qps: float, shared_path: Optional[Path] = None) -> None:
        self.qps = max(0.0, float(qps))
        self.interval = 1.0 / self.qps if self.qps > 0 else 0.0
        self.shared_path = Path(shared_path) if shared_path else None
        self._next_at = 0.0
        self._lock: Optional[asyncio.Lock] = None

    async def wait(self) -> None:
        if self.interval <= 0:
            return
        delay: Optional[float] = None
        if self.shared_path is not None:
            # 文件锁是阻塞式 IO，放线程池里避免卡住事件循环
            delay = await asyncio.to_thread(self._reserve_shared)
        if delay is None:
            delay = await self._reserve_local()
        if delay > 0:
            await asyncio.sleep(delay)

    async def _reserve_local(self) -> float:
        """进程内预约一个槽位（跨进程不可用时的退化路径）。"""
        if self._lock is None:
            self._lock = asyncio.Lock()
        loop = asyncio.get_running_loop()
        async with self._lock:
            start = max(loop.time(), self._next_at)
            self._next_at = start + self.interval
        return start - loop.time()

    def _reserve_shared(self) -> Optional[float]:
        """跨进程预约一个调用槽位，返回需要等待的秒数。

        读写失败返回 None，由调用方退化为进程内限速，避免限速状态文件异常
        直接把任务卡死。
        """
        now = time.time()
        try:
            with file_lock(self.shared_path):
                try:
                    data = json.loads(self.shared_path.read_text(encoding="utf-8"))
                    next_at = float(data.get("next_at") or 0.0)
                except (OSError, ValueError, TypeError):
                    next_at = 0.0
                # 残留的远未来游标（时钟跳变/文件损坏）直接重置，避免长时间卡住
                if next_at - now > SHARED_RATE_MAX_WAIT:
                    next_at = now
                slot = max(now, next_at)
                atomic_write_json(self.shared_path, {"next_at": slot + self.interval})
            return slot - now
        except (OSError, ValueError, TimeoutError):
            logger.debug("跨进程限速状态读写失败，退化为进程内限速", exc_info=True)
            return None


class _TimeoutClient:
    """Pyrogram 客户端代理：超时 + 账号级统一节流 + Transport flood 退避。

    内置 per-account asyncio.Lock + 最小调用间隔，让 GiveawayEngine
    的所有 API 调用都受统一节流（否则会绕过 core.py 的 _call_telegram_api）。
    Transport flood 429 被识别后执行指数退避，避免重试风暴。
    """

    def __init__(
        self,
        client: Any,
        timeout: float = NET_CALL_TIMEOUT,
        account: str = "",
        on_transport_flood: Optional[Callable[[str, float], None]] = None,
        global_limiter: Optional[_GlobalRateLimiter] = None,
        on_net_result: Optional[Callable[[str, bool], None]] = None,
        min_interval: float = _CLIENT_API_MIN_INTERVAL,
    ) -> None:
        self._raw = client
        self._timeout = timeout
        self._account = account or "default"
        # 跨账号共享的全局令牌桶：限制同进程所有账号的合计调用速率
        self._global_limiter = global_limiter
        # 账号级最小调用间隔（由「单账号调用上限」换算，0=不限制）
        self._min_interval = max(0.0, float(min_interval))
        # 每次调用成功/网络失败回写引擎，用于账号级连续超时熔断
        self._on_net_result = on_net_result

        # 每个 _TimeoutClient 实例共享 per-account 锁（GiveawayEngine
        # 里通常一账号一 client，所以 key 就是 account）
        self._lock = _CLIENT_API_LOCKS.setdefault(self._account, asyncio.Lock())
        self._backoff_idx = 0  # 当前账号 Transport flood 退避等级
        self._last_transport_flood_at = 0.0
        self._timeout_backoff_idx = 0  # 当前账号网络超时退避等级
        self._last_timeout_at = 0.0
        # 协议层 429 被识别后回调，用于把限流状态同步到账户页
        self._on_transport_flood = on_transport_flood

    def __getattr__(self, item: str) -> Any:
        attr = getattr(self._raw, item)
        if not callable(attr):
            return attr

        def method(*args: Any, **kwargs: Any) -> Any:
            result = attr(*args, **kwargs)
            if hasattr(result, "__anext__"):
                return self._throttled_aiter(result, item)
            if inspect.isawaitable(result):
                return self._throttled_bounded(result, item, kwargs)
            return result

        return method

    async def _throttled_bounded(
        self, coro: Any, name: str, kwargs: Optional[Dict[str, Any]] = None
    ) -> Any:
        """带统一节流的单次 API 调用。"""
        async with self._lock:
            # 1) 最小间隔补齐
            await self._wait_min_interval()
            # 2) Transport flood 冷却期：如果刚被限流过，先 sleep
            await self._wait_transport_cooldown()
            # 2.5) 网络超时冷却期：连续超时时按等级退避，压住重试风暴
            await self._wait_timeout_cooldown()
            # 2.6) 全局令牌桶：跨账号共享，压住同 IP 的聚合速率
            await self._wait_global()
            # 3) 执行带超时的调用；记录调用前的会话连接对象，
            #    调用期间被 429 重启会话时据此判定是本账号被限流
            await self._throttled_enter()
            conn_before = self._connection_ref()
            timeout = self._call_timeout(name, kwargs or {})
            # 记录「本次尝试发起」时刻：失败/超时同样占用调用配额，否则限流
            # 期间的连续失败会绕开最小间隔，形成重试风暴
            _CLIENT_API_LAST_CALL[self._account] = self._loop_time()
            try:
                result = await asyncio.wait_for(coro, timeout)
            except asyncio.TimeoutError:
                self._on_timeout()
                self._note_transport_flood(conn_before, timeout_failure=True)
                self._report_net_result(False)
                raise RuntimeError(
                    f"网络请求 {name} 超时（{timeout:.0f} 秒，网络异常）"
                ) from None
            except BaseException as exc:
                self._on_call_exception(exc)
                self._note_transport_flood(conn_before, timeout_failure=True)
                if _is_network_failure(exc):
                    self._report_net_result(False)
                raise
            else:
                self._note_transport_flood(conn_before, timeout_failure=False)
                self._backoff_idx = 0
                self._timeout_backoff_idx = 0
                self._report_net_result(True)
                return result

    def _call_timeout(self, name: str, kwargs: Dict[str, Any]) -> float:
        """单次调用超时（秒）：callback 答复按目标 bot 的专属策略放宽。"""
        if name == "request_callback_answer":
            policy = bot_policy(kwargs.get("chat_id"))
            if policy.callback_timeout is not None:
                return float(policy.callback_timeout)
        return _CALL_TIMEOUT_OVERRIDES.get(name, self._timeout)

    async def _throttled_aiter(self, agen: Any, name: str) -> Any:
        """带统一节流的异步迭代器（get_chat_history 等）。

        锁只覆盖单次拉取，yield 放在锁外：调用方会在遍历循环体内发起
        同账号的其它 API 请求（如 get_users/start_bot），若整段迭代都持锁，
        循环体内的请求会等待自己未释放的锁而永久挂起（asyncio.Lock 不可重入，
        且等锁不触发网络超时）。
        """
        while True:
            async with self._lock:
                await self._wait_min_interval()
                await self._wait_transport_cooldown()
                await self._wait_timeout_cooldown()
                await self._wait_global()
                await self._throttled_enter()
                conn_before = self._connection_ref()
                # 同 _throttled_bounded：按「尝试发起」计配额，失败也限速
                _CLIENT_API_LAST_CALL[self._account] = self._loop_time()
                try:
                    item = await asyncio.wait_for(agen.__anext__(), self._timeout)
                except StopAsyncIteration:
                    self._backoff_idx = 0
                    self._timeout_backoff_idx = 0
                    return
                except asyncio.TimeoutError:
                    self._on_timeout()
                    self._note_transport_flood(conn_before, timeout_failure=True)
                    self._report_net_result(False)
                    raise RuntimeError(
                        f"网络请求 {name or '数据拉取'} 超时"
                        f"（{self._timeout:.0f} 秒，网络异常）"
                    ) from None
                except BaseException as exc:
                    self._on_call_exception(exc)
                    self._note_transport_flood(conn_before, timeout_failure=True)
                    if _is_network_failure(exc):
                        self._report_net_result(False)
                    raise
                self._note_transport_flood(conn_before, timeout_failure=False)
                self._timeout_backoff_idx = 0
                self._report_net_result(True)
            yield item

    # —— 节流内部辅助 ——

    def _report_net_result(self, ok: bool) -> None:
        """把单次调用的网络结果回写引擎，用于账号级连续超时熔断。"""
        if self._on_net_result is None:
            return
        try:
            self._on_net_result(self._account, ok)
        except Exception:
            logger.debug("网络结果回调执行失败", exc_info=True)

    async def _wait_global(self) -> None:
        """全局令牌桶等待：所有账号共享同一速率上限。"""
        if self._global_limiter is not None:
            await self._global_limiter.wait()

    async def _wait_min_interval(self) -> None:
        loop = asyncio.get_running_loop()
        last = _CLIENT_API_LAST_CALL.get(self._account)
        if last is not None and self._min_interval > 0:
            gap = self._min_interval - (loop.time() - last)
            if gap > 0:
                await asyncio.sleep(gap)

    async def _wait_transport_cooldown(self) -> None:
        """刚被 Transport flood 限流后，按指数退避等待。"""
        now = time.monotonic()
        idx = self._backoff_idx
        if idx > 0 and idx - 1 < len(_CLIENT_TRANSPORT_FLOOD_BACKOFF):
            # 距离上次 flood 不久才需要退避；过了就自然过期
            since = now - self._last_transport_flood_at
            need = _CLIENT_TRANSPORT_FLOOD_BACKOFF[
                min(idx - 1, len(_CLIENT_TRANSPORT_FLOOD_BACKOFF) - 1)
            ]
            if since < need:
                await asyncio.sleep(need - since)

    async def _wait_timeout_cooldown(self) -> None:
        """网络超时后按等级退避：避免网络差时连续重试形成请求风暴。"""
        idx = self._timeout_backoff_idx
        if idx <= 0:
            return
        need = _CLIENT_TIMEOUT_BACKOFF[min(idx - 1, len(_CLIENT_TIMEOUT_BACKOFF) - 1)]
        since = time.monotonic() - self._last_timeout_at
        if since < need:
            await asyncio.sleep(need - since)

    def _on_timeout(self) -> None:
        """请求超时：升级网络超时退避等级（成功一次即由调用方清零）。"""
        self._timeout_backoff_idx = min(
            self._timeout_backoff_idx + 1, len(_CLIENT_TIMEOUT_BACKOFF)
        )
        self._last_timeout_at = time.monotonic()

    def _on_call_exception(self, exc: BaseException) -> None:
        """调用异常后更新状态：Transport flood 升级退避等级。"""
        if _is_transport_flood(exc):
            self._backoff_idx = min(
                self._backoff_idx + 1, len(_CLIENT_TRANSPORT_FLOOD_BACKOFF)
            )
            self._last_transport_flood_at = time.monotonic()
            level = min(self._backoff_idx, len(_CLIENT_TRANSPORT_FLOOD_BACKOFF))
            wait = _CLIENT_TRANSPORT_FLOOD_BACKOFF[level - 1]
            logger.warning(
                "[%s] Transport flood 429 限流（第 %d 级退避 %d 秒）：%s",
                self._account,
                self._backoff_idx,
                wait,
                str(exc)[:80],
            )
            # 异常本身带 429 信息时直接同步（多数情况是日志里的 transport 429，
            # 见 _note_transport_flood）
            self._emit_transport_flood()

    def _connection_ref(self) -> Any:
        """当前会话的底层连接对象；429 后 Pyrogram 会重启会话并替换它。"""
        session = getattr(self._raw, "session", None)
        return getattr(session, "connection", None)

    def _note_transport_flood(self, conn_before: Any, timeout_failure: bool) -> None:
        """把「协议层 429 导致本账号会话重连/请求超时」同步为账号限流。

        Pyrogram 收到 `429 Transport flood` 时不会抛给调用方，只会重启会话，
        于是账号页看不到任何限流。这里用两个信号定位到具体账号：
        1) 调用期间会话连接对象被替换（说明 429 触发了本账号重连）；
        2) 紧接着出现请求超时（429 重连途中在途请求必然超时）。
        """
        now = time.monotonic()
        since = now - _LAST_TRANSPORT_FLOOD_AT
        if not _LAST_TRANSPORT_FLOOD_AT or since > _TRANSPORT_FLOOD_ATTRIBUTION_WINDOW:
            return
        conn_after = self._connection_ref()
        restarted = (
            conn_before is not None
            and conn_after is not None
            and conn_after is not conn_before
        )
        if restarted or (timeout_failure and since <= _TRANSPORT_FLOOD_TIMEOUT_WINDOW):
            self._last_transport_flood_at = now
            self._emit_transport_flood()

    def _emit_transport_flood(self) -> None:
        """通知引擎把本账号标记为限流（账户页展示剩余时长）。"""
        if self._on_transport_flood is None:
            return
        try:
            self._on_transport_flood(self._account, _TRANSPORT_FLOOD_LIMIT_SECONDS)
        except Exception:  # noqa: BLE001 - 状态同步失败不能影响参与流程
            logger.debug("同步 Transport flood 限流状态失败", exc_info=True)

    async def _throttled_enter(self) -> None:
        """调用前的统一钩子（给子类/测试扩展用）。"""
        pass

    @staticmethod
    def _loop_time() -> float:
        loop = asyncio.get_running_loop()
        return loop.time()


class GiveawayEngine:
    """自动抽奖后台引擎：每账号一个连接，启动时历史扫描并自动参与。"""

    CONNECT_TIMEOUT = 30

    def __init__(self, state: Optional[GiveawayState] = None) -> None:
        self._state = state
        self._task: Optional[asyncio.Task] = None
        self._stop: Optional[asyncio.Event] = None
        self._stopping = False
        self._clients: Dict[str, Any] = {}
        # 429 提醒发送任务（fire-and-forget，持有引用防被 GC）
        self._flood_alert_tasks: set = set()
        self._locks: Dict[str, asyncio.Lock] = {}
        # bot 身份内存缓存：{account|username_lower: True/False}，避免反复 resolve
        self._bot_cache: Dict[str, bool] = {}
        # 本次运行已处理过的加入目标：{account|target_lower}，避免重复 join
        self._join_cache: set = set()
        # 已发送过口令的群组：{account|bot|群名_lower}，重复参与不重复发言
        self._password_sent: set = set()
        # 同群口令发言排期：{群名/目标: 下一个可发言时刻（monotonic 秒）}，
        # 多账号并行命中同一条抽奖时按群组错峰，避免几个账号扎堆发口令
        self._password_gate_until: Dict[str, float] = {}
        self.password_send_gap: Tuple[float, float] = PASSWORD_SEND_GAP_RANGE
        # 已处理过点击的防脚本验证消息：{account|bot|msg_id}，进程内去重
        # （重发 start 后旧验证消息仍在候选里，避免误点过期验证按钮）
        self._emoji_verify_handled: set = set()
        # 已回复过答案的算术验证消息：{account|bot|msg_id}，进程内去重
        # （重发 start 后旧验证题仍在候选里，避免重复回复过期题目）
        self._math_verify_handled: set = set()
        # 自动加入频道的限流暂停：JoinChannel FLOOD_WAIT 后暂停该账号的加入
        # {account: 恢复时刻（monotonic 秒）}，只影响触发限流的账号
        self._join_suspended: Dict[str, float] = {}
        self._join_suspend_logged: set = set()
        # 私有邀请链接（+hash）单独计数：这类加入被限时不暂停 @username 加入
        self._invite_suspended: Dict[str, float] = {}
        self._invite_suspend_logged: set = set()
        # PEER_FLOOD 强制限流账号：本轮运行停止该账号的一切加入与参与
        self._peer_flood_accounts: set = set()
        # 频道/群组已满提醒去重：本轮运行每账号只回报一次（WebUI 据此自动退频道）
        self._channels_full_notified: set = set()
        # 加入频道时间日志（state 不可用时的内存兜底）{account: [epoch 秒...]}
        self._join_events: Dict[str, List[float]] = {}
        # 协议层 Transport flood 429 提示节流：{account: 上次提示的 monotonic 秒}
        self._transport_flood_logged: Dict[str, float] = {}
        # 429 明细日志节流：{account: 上次记录的 monotonic 秒}
        self._transport_flood_429_logged: Dict[str, float] = {}
        # 最近 429 的账号与时刻（epoch 秒），用于判断是单账号过密还是多账号同时被风控
        self._transport_flood_hits: Dict[str, float] = {}
        # 429 主动提醒节流：{"cluster" 或 "single:账号": 上次提醒的 monotonic 秒}
        self._transport_flood_alerted: Dict[str, float] = {}
        # 不可访问目标（CHANNEL_PRIVATE/CHANNEL_INVALID）：{账号|目标_lower: 到期时间戳}，
        # 未加入/被踢/链接失效，冷却期内直接跳过，到期（24 小时）后再试一次
        self._unreachable_targets: Dict[str, float] = {}
        # 加入节奏与配额（任务级可配置，默认取模块常量）
        self.join_pace_range: Tuple[float, float] = JOIN_PACE_RANGE
        self.resolve_pace_range: Tuple[float, float] = RESOLVE_PACE_RANGE
        self.join_hourly_cap: int = JOIN_HOURLY_CAP
        self.join_daily_cap: int = JOIN_DAILY_CAP
        self.join_flood_buffer: int = JOIN_FLOOD_BUFFER
        # 全局调用节奏（右上角「设置」全局配置）：跨账号共享的 QPS 上限与并扫账号数
        self.global_qps: float = DEFAULT_GLOBAL_QPS
        self.max_concurrent_accounts: int = DEFAULT_MAX_CONCURRENT_ACCOUNTS
        self._api_limiter = _GlobalRateLimiter(self.global_qps)
        self._account_slots: Optional[asyncio.Semaphore] = None
        # 解析类调用上次发起时刻（monotonic 秒），用于账号级最小间隔
        self._last_resolve_at: Dict[str, float] = {}
        # 单账号 API 调用上限（次/秒，全局设置）：0=不限制
        self.account_qps: float = DEFAULT_ACCOUNT_QPS
        self._account_min_interval: float = _CLIENT_API_MIN_INTERVAL
        # 单账号每分钟解析上限（全局设置）：0=不限制
        self.resolve_per_minute: int = DEFAULT_RESOLVE_PER_MINUTE
        # 账号级解析滑动窗口：{account: [monotonic 秒...]}（只保留最近 60 秒）
        self._resolve_events: Dict[str, List[float]] = {}
        # 解析临时失败目标的冷却：{account|target_lower: 恢复时刻（monotonic 秒）}
        self._resolve_fail_until: Dict[str, float] = {}
        # 解析连续失败次数：{account|target_lower: 次数}，连续失败才进冷却，
        # 单次网络抖动仍按原逻辑下一轮重试（避免一次超时把有效目标判死）
        self._resolve_fail_streak: Dict[str, int] = {}
        # 解析结果持久化缓存的到期时刻（epoch 秒）：{account|target_lower: 到期}
        self._resolve_cache_until: Dict[str, float] = {}
        self._resolve_cache_dirty = 0
        # 同一加入目标上次 join_chat 时刻（monotonic 秒）：跨账号错峰，
        # 多账号并行扫描常在同一秒撞同一条邀请链接触发整批 FLOOD_WAIT
        self._last_target_join_at: Dict[str, float] = {}
        # FLOOD_WAIT 熔断：{account|bot_lower: 连续次数}；达到上限加入 _flood_bots
        self._flood_counts: Dict[str, int] = {}
        self._flood_bots: set = set()
        # 限流暂停：{account|bot_lower: 恢复时刻（monotonic 秒）}，到期自动解除；
        # 按 bot 级别而非单条链接，避免刚被罚就换 param 继续打同一个 bot
        self._flood_until: Dict[str, float] = {}
        # 同一 bot 上次 StartBot 时刻（monotonic 秒），用于强制最小间隔
        self._last_start_at: Dict[str, float] = {}
        # 确认按钮点击失败后的 bot 级冷却：{account|bot_lower: 恢复时刻}
        self._click_failed_until: Dict[str, float] = {}
        # 「点击后仍是参与入口卡片」熔断：{account|bot|param: 连续失败次数}
        # 与冷却恢复时刻（monotonic 秒）；键含 start 参数，同一 bot 上
        # 不同抽奖互不影响
        self._entry_card_fails: Dict[str, int] = {}
        self._entry_card_until: Dict[str, float] = {}
        # 清单不可操作（只有名称没有可加入链接）的冷却，键同入口卡片参数级键
        self._unactionable_until: Dict[str, float] = {}
        # 入口卡片 bot 级熔断：{account|bot_lower: 仅回入口卡片的不同抽奖参数}
        # 与冷却恢复时刻
        self._entry_card_bot_params: Dict[str, set] = {}
        self._entry_card_bot_until: Dict[str, float] = {}
        # 「已结束」回复熔断：{account|bot_lower: 次数}；达到上限加入 _ended_bots
        self._ended_counts: Dict[str, int] = {}
        self._ended_bots: set = set()
        # 跳过提示去重（已开奖消息/参与上限），避免每轮扫描重复刷日志
        self._skip_logged: set = set()
        # 已处理消息 id 水位线 {account|chat_key: {msg_id: None}（保序）}
        self._seen_msgs: Dict[str, Dict[int, None]] = {}
        # 完整扫描水位线 {account|chat_key: 上次历史扫描扫到的最大消息 id}；
        # 仅「不重复参与」（ignore_history=False）时用于到水位线提前停止
        self._scan_watermarks: Dict[str, int] = {}
        # 账号级网络超时熔断：{account: 连续失败次数} / {account: 暂停恢复时刻}
        self._net_timeout_streak: Dict[str, int] = {}
        self._net_paused_until: Dict[str, datetime] = {}
        # 暂停后已等待恢复的累计秒数与轮次 {account: 秒} / {account: 轮次}
        self._net_resume_waited: Dict[str, float] = {}
        self._net_resume_rounds: Dict[str, int] = {}
        self.net_resume_wait_seconds: int = NET_RESUME_WAIT_SECONDS
        self.net_resume_total_seconds: int = NET_RESUME_TOTAL_SECONDS
        # 账号级解析限流退避 {account: 恢复时刻（monotonic 秒）}：解析加入
        # 目标被 420 FLOOD_WAIT 命中后，暂停期内不再逐个目标发起解析
        self._resolve_flood_until: Dict[str, float] = {}
        # 整批限流全局冷却：多账号短时间内相继被限流时暂停加入与解析
        self._cluster_cooldown_until: float = 0.0
        self._cluster_check_at: float = float("-inf")
        # 聊天类型缓存 {str(chat): 是否群组}：群组只扫置顶，频道才全量扫描
        self._chat_types: Dict[str, bool] = {}
        # 监控对象 chat_id -> @username 映射（来自用户缓存）：数字 id 无法加入时兜底
        self.chat_usernames: Dict[str, str] = {}
        # 监控对象 chat_id -> 展示名（来自用户缓存/识别结果）：频道多以数字 id
        # 配置，日志里只有 id 无法定位是哪个频道，失败时用它补上可读名称
        self.chat_names: Dict[str, str] = {}
        # 加入目标的类型缓存 {"account|target_lower": 类型名}：过滤个人用户与失效目标。
        # 只缓存「确认失效」的结果；网络超时/限流等临时失败不写缓存，避免一次
        # 抖动把有效频道在整个任务里判死；按账号隔离，因为私有频道对已加入账
        # 号可解析、对未加入账号不可解析
        self._join_target_types: Dict[str, Optional[str]] = {}
        # 私有群/频道加入申请待审批的截止时刻 {"account|target": monotonic 秒}
        self._join_pending_until: Dict[str, float] = {}
        # 各账号最近一次提交加入申请的时刻 {account: monotonic 秒}
        self._join_pending_hits: Dict[str, float] = {}
        # 各账号的 @用户名（连接时缓存；None=未知）。用于提前跳过「必须设置用户
        # 名」类抽奖，避免每轮白发 start
        self._account_usernames: Dict[str, Optional[str]] = {}
        # 忽略历史成功记录（start 时可覆盖）：默认 True＝已参与过的链接允许重新参与
        self.ignore_history = True
        # 中奖识别：bot 私聊消息命中关键词时转发提醒（默认开启，转发到收藏夹）
        self.win_detect = True
        self.win_forward_targets: List[Any] = ["me"]
        # 中奖回扫条数：每次回扫各 bot 私聊最近多少条消息找中奖通知
        self.win_sweep_limit = WIN_SWEEP_LIMIT
        # 中奖扫描额外机器人：除任务扫到的 bot 外也回扫这些 bot（全局设置）
        self.win_extra_bots: Tuple[str, ...] = ()
        # 抽奖贴跳过关键字：扫描时帖子文本命中任一关键字即不参与（全局设置）
        self.post_skip_keywords: Tuple[str, ...] = ()
        # 抽奖消息过滤文本：消息正文包含任一文本即整条跳过（全局设置）
        self.post_filter_texts: Tuple[str, ...] = DEFAULT_FILTER_TEXTS
        # 已处理的中奖消息：{account|bot|msg_id}，进程内去重（跨重启靠状态文件）
        self._win_handled: set = set()
        # 中奖消息转发失败待重试的目标：[{account, bot, chat_id, mid, targets,
        # client}]，下一轮回扫开始时重试一次（避免一次性抖动漏转发）
        self._win_fwd_retries: List[dict] = []
        # 标记为「双向」的账户集合：发言数要求类抽奖自动跳过
        self.two_way_accounts: set = set()
        # 双向账户跳过关键字：帖文命中任一关键字时，双向账户不参与
        self.two_way_skip_keywords: Tuple[str, ...] = ()
        self.chats: List = []
        # 原始监控对象名称（与 chats 一一对应）：组合任务据此展示频道级进度，
        # 数字 id/名称(id) 被解析后仍保留配置里的可读写法供失败重试定位
        self.chat_labels: List[str] = []
        # 监控来源类型：channel=频道/群组（默认），bot=百宝箱扫描，win=中奖扫描
        self.source_type = "channel"
        # 机器人私聊来源时的目标用户名（不含 @），只参与该 bot 的抽奖链接
        self.bot_username = ""
        # 机器人私聊来源时的历史回扫条数上限（None=沿用 SCAN_HARD_CAP）
        self.scan_limit: Optional[int] = None
        # 频道/群组每轮每频道的扫描上限（全局设置，默认 DEFAULT_SCAN_CAP）
        self.scan_cap: int = DEFAULT_SCAN_CAP
        # 连续多少条已开奖帖后停止扫描该频道（全局设置，启动时传入，默认 5）
        self.expired_stop_streak: int = EXPIRED_STOP_STREAK
        self.keywords: Tuple[str, ...] = DEFAULT_KEYWORDS
        self.max_joins: Optional[int] = None
        self.confirm_keywords: Tuple[str, ...] = DEFAULT_CONFIRM_KEYWORDS
        self.confirm_wait = 8
        self.delay_range = (3.0, 10.0)
        self.auto_join = True
        self.session_dir: Optional[Path] = None
        self.log: Callable[[str], None] = lambda _m: None
        self.on_event: Optional[Callable[[dict], None]] = None
        # 本轮运行统计
        self.joined = 0
        # 本轮各账号新参与数：{account: count}，供明细展示
        self.joined_by_account: Dict[str, int] = {}
        # 本轮各账号按来源频道/群组的新参与数：{account: {chat标题: count}}
        self.joined_by_account_chat: Dict[str, Dict[str, int]] = {}
        self.failed = 0
        # 本轮因网络异常中断的扫描：{account: 原因}（首次原因），
        # 供组合任务判定「网络超时导致扫描未完成」的子任务为失败
        self.net_interrupted: Dict[str, str] = {}
        # 本轮扫描失败的频道：{account: [频道标签]}；组合任务据此只重试失败频道
        self.chat_failures: Dict[str, List[str]] = {}
        # 本轮没扫到的对象 {account: [频道名]}：网络中断、或账号加入被限流导致
        # 数字 id 无法解析时的对象。不算失败、也不算完成，组合任务展示为
        # 「未完成」并在补跑时只重跑这些对象
        self.chat_unfinished: Dict[str, List[str]] = {}
        self.scanning = False
        self.scan_text = ""
        # 中奖回扫进度（与频道扫描分开显示）：分母=本轮待回扫的账号×bot 数，
        # 分子=已回扫完成的 bot 数；本轮结束后保留完成进度继续展示
        self.win_sweep_text = ""
        self.win_sweep_done = 0
        self.win_sweep_total = 0
        # 多账号并行：参与条数上限用同步名额预留保证不超额（_participate）；
        # 不对 bot 请求加串行锁——各账号与 bot 独立私聊、Telegram 限流按账号独立，
        # 请求错峰靠随机延迟实现

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def progress_text(self) -> Optional[str]:
        if not self.running:
            return None
        if self._stopping:
            return "停止中"
        if self.source_type == "win":
            # 中奖扫描进度：只回扫中奖通知，不展示参与数
            if self.scanning:
                return f"中奖回扫中 {self.scan_text}".strip()
            return "中奖回扫完成"
        if self.scanning:
            return f"扫描中 {self.scan_text}".strip()
        return f"运行中（已参与{self.joined}）"

    async def start(
        self,
        accounts: List[str],
        chats: List,
        session_dir: Path,
        log: Callable[[str], None],
        *,
        chat_labels: Optional[Iterable[str]] = None,
        keywords: Optional[Iterable[str]] = None,
        source_type: str = "channel",
        bot_username: Optional[str] = None,
        scan_limit: Optional[int] = None,
        scan_cap: Optional[int] = None,
        expired_stop_streak: Optional[int] = None,
        auto_scan: bool = True,
        auto_join: bool = True,
        max_joins: Optional[int] = None,
        delay_range: Tuple[float, float] = (3.0, 10.0),
        join_pace_range: Optional[Tuple[float, float]] = None,
        resolve_pace_range: Optional[Tuple[float, float]] = None,
        join_hourly_cap: Optional[int] = None,
        join_daily_cap: Optional[int] = None,
        join_flood_buffer: Optional[int] = None,
        global_qps: Optional[float] = None,
        max_concurrent_accounts: Optional[int] = None,
        account_qps: Optional[float] = None,
        resolve_per_minute: Optional[int] = None,
        confirm_wait: int = 8,
        confirm_keywords: Optional[Iterable[str]] = None,
        ignore_history: bool = True,
        win_detect: bool = True,
        win_forward_target=None,
        win_sweep_limit: Optional[int] = None,
        win_extra_bots: Optional[Iterable[str]] = None,
        post_skip_keywords: Optional[Iterable[str]] = None,
        post_filter_texts: Optional[Iterable[str]] = None,
        two_way_skip_keywords: Optional[Iterable[str]] = None,
        two_way_accounts: Optional[Iterable[str]] = None,
        chat_usernames: Optional[Dict[str, str]] = None,
        chat_names: Optional[Dict[str, str]] = None,
        state: Optional[GiveawayState] = None,
        on_event: Optional[Callable[[dict], None]] = None,
        on_finish: Optional[Callable[[], None]] = None,
    ) -> bool:
        if self.running:
            log("任务已在运行中")
            return False
        self._state = state or self._state
        self.source_type = str(source_type or "channel").strip().lower()
        self.bot_username = str(bot_username or "").lstrip("@").strip()
        self.scan_limit = max(1, int(scan_limit)) if scan_limit else None
        # 频道/群组单轮扫描上限：全局设置为空时沿用默认值
        self.scan_cap = max(1, int(scan_cap)) if scan_cap else DEFAULT_SCAN_CAP
        # 连续已开奖止损条数：任务未配置时沿用默认值
        self.expired_stop_streak = (
            max(1, int(expired_stop_streak))
            if expired_stop_streak
            else EXPIRED_STOP_STREAK
        )
        self.chats = list(chats)
        # 组合任务传入原始配置写法作为频道标签；长度不匹配时退回解析后的值
        labels = [str(x) for x in (chat_labels or ())]
        self.chat_labels = (
            labels if len(labels) == len(self.chats) else [str(c) for c in self.chats]
        )
        self.keywords = tuple(
            str(k).strip() for k in (keywords or ()) if str(k).strip()
        )
        self.confirm_keywords = tuple(confirm_keywords or DEFAULT_CONFIRM_KEYWORDS)
        self.confirm_wait = max(0, int(confirm_wait))
        # 机器人私聊来源不做自动加入：消息里的 ✅ 清单与推广链接都不是
        # 本次任务的加入目标，避免误加频道/群组；中奖扫描根本不参与抽奖
        self.auto_join = bool(auto_join) and self.source_type not in ("bot", "win")
        # 忽略历史成功记录：开启后已参与过的抽奖链接允许重新参与
        self.ignore_history = bool(ignore_history)
        # 中奖识别配置：转发目标列表，"me" = 收藏夹（Saved Messages），
        # 兼容旧的单目标字符串配置；中奖扫描类型必须开启，否则无任何动作
        self.win_detect = bool(win_detect) or self.source_type == "win"
        self.win_forward_targets = self._normalize_win_forward_targets(
            win_forward_target
        )
        # 中奖回扫条数：0/None/非法值回退默认
        self.win_sweep_limit = (
            max(1, int(win_sweep_limit)) if win_sweep_limit else WIN_SWEEP_LIMIT
        )
        # 中奖扫描额外机器人：去 @、按大小写去重后保存
        extra_bots: List[str] = []
        seen_bots = set()
        for item in win_extra_bots or ():
            name = str(item).strip().lstrip("@").strip()
            if name and name.lower() not in seen_bots:
                seen_bots.add(name.lower())
                extra_bots.append(name)
        self.win_extra_bots = tuple(extra_bots)
        # 抽奖贴跳过关键字：扫描到的帖子命中任一关键字即跳过、不参与（含置顶）
        self.post_skip_keywords = tuple(
            str(k).strip() for k in (post_skip_keywords or ()) if str(k).strip()
        )
        # 抽奖消息过滤文本：消息正文包含任一文本即整条跳过（含置顶）；
        # 未传时沿用默认过滤文案，传空列表表示不过滤
        self.post_filter_texts = tuple(
            str(t).strip()
            for t in (
                post_filter_texts
                if post_filter_texts is not None
                else DEFAULT_FILTER_TEXTS
            )
            if str(t).strip()
        )
        self._win_handled.clear()
        self._win_fwd_retries.clear()
        # 口令错峰排期按运行周期重置，避免上一轮残留的等待时刻拖慢本次启动
        self._password_gate_until.clear()
        # 双向账户集合：发言数要求类抽奖自动跳过
        self.two_way_accounts = {str(a) for a in (two_way_accounts or ())}
        # 双向账户跳过关键字：命中任一关键字时该双向账户不参与（含置顶）
        self.two_way_skip_keywords = tuple(
            str(k).strip() for k in (two_way_skip_keywords or ()) if str(k).strip()
        )
        self.max_joins = max(0, int(max_joins)) if max_joins else None
        lo, hi = delay_range
        self.delay_range = (min(lo, hi), max(lo, hi))
        # 限流保护参数：None 表示沿用模块默认值（UI 未传时保持原行为）
        if join_pace_range is not None:
            lo, hi = join_pace_range
            self.join_pace_range = (max(0.0, min(lo, hi)), max(0.0, lo, hi))
        if resolve_pace_range is not None:
            lo, hi = resolve_pace_range
            self.resolve_pace_range = (max(0.0, min(lo, hi)), max(0.0, lo, hi))
        if join_hourly_cap is not None:
            self.join_hourly_cap = max(0, int(join_hourly_cap))
        if join_daily_cap is not None:
            self.join_daily_cap = max(0, int(join_daily_cap))
        if join_flood_buffer is not None:
            self.join_flood_buffer = max(0, int(join_flood_buffer))
        # 全局限速：None 沿用默认值；0 表示不限制
        self.global_qps = (
            max(0.0, float(global_qps))
            if global_qps is not None
            else DEFAULT_GLOBAL_QPS
        )
        # 跨进程共享游标：同 workdir 下并行运行的抽奖任务共用同一令牌桶
        shared_path = (
            self._state.path.parent / SHARED_RATE_FILE
            if self._state is not None
            else None
        )
        self._api_limiter = _GlobalRateLimiter(self.global_qps, shared_path)
        self.max_concurrent_accounts = (
            max(0, int(max_concurrent_accounts))
            if max_concurrent_accounts is not None
            else DEFAULT_MAX_CONCURRENT_ACCOUNTS
        )
        self._account_slots = (
            asyncio.Semaphore(self.max_concurrent_accounts)
            if self.max_concurrent_accounts > 0
            else None
        )
        # 单账号调用上限（次/秒）：0=不限制；换算成网络层最小调用间隔。
        # 全局 QPS 管所有账号合计速率，这里再管单个账号，防止它独自猛冲。
        self.account_qps = (
            max(0.0, float(account_qps))
            if account_qps is not None
            else DEFAULT_ACCOUNT_QPS
        )
        self._account_min_interval = (
            1.0 / self.account_qps if self.account_qps > 0 else 0.0
        )
        # 单账号每分钟解析上限：0=不限制
        self.resolve_per_minute = (
            max(0, int(resolve_per_minute))
            if resolve_per_minute is not None
            else DEFAULT_RESOLVE_PER_MINUTE
        )
        # 解析结果持久化缓存：跨任务/跨进程复用（按账号+目标隔离，7 天过期）
        await asyncio.to_thread(self._load_resolve_cache)
        self.session_dir = Path(session_dir)
        self.log = log
        self.on_event = on_event
        self.joined = 0
        self.joined_by_account = {}
        self.failed = 0
        self.net_interrupted.clear()
        self.chat_failures.clear()
        self.chat_unfinished.clear()
        self._net_timeout_streak.clear()
        self._net_paused_until.clear()
        self._net_resume_waited.clear()
        self._net_resume_rounds.clear()
        self._resolve_flood_until.clear()
        self._cluster_cooldown_until = 0.0
        self._cluster_check_at = float("-inf")
        self.scan_text = ""
        self._stopping = False
        self._flood_counts.clear()
        self._flood_bots.clear()
        self._flood_until.clear()
        self._last_start_at.clear()
        self._click_failed_until.clear()
        self._entry_card_fails.clear()
        self._entry_card_until.clear()
        self._entry_card_bot_params.clear()
        self._entry_card_bot_until.clear()
        self._ended_counts.clear()
        self._ended_bots.clear()
        self._seen_msgs.clear()
        self._scan_watermarks.clear()
        # 每次启动重新尝试自动加入监控对象（账号可能已手动加入/限流已解除）
        self._join_cache.clear()
        self._join_suspended.clear()
        self._join_suspend_logged.clear()
        self._invite_suspended.clear()
        self._invite_suspend_logged.clear()
        self._peer_flood_accounts.clear()
        self._join_events.clear()
        self._last_resolve_at.clear()
        self._resolve_events.clear()
        self._resolve_fail_until.clear()
        self._resolve_fail_streak.clear()
        self._last_target_join_at.clear()
        # 账号级限流跨运行生效：不回填未到期的限流，新任务会立刻重试同一
        # 被限流账号，Telegram 会把等待时间越罚越长
        self._restore_account_limits()
        # 监控对象 chat_id -> @username：数字 id 无法直接加入时兜底
        self.chat_usernames = self._normalize_chat_usernames(chat_usernames)
        # 监控对象 chat_id -> 名称：仅用于日志展示，让失败频道能直接看出是哪个
        self.chat_names = {
            str(k).strip(): str(v).strip()
            for k, v in (chat_names or {}).items()
            if str(k).strip() and str(v).strip()
        }
        self._stop = asyncio.Event()
        self._task = asyncio.create_task(self._run(accounts, bool(auto_scan)))
        if on_finish is not None:
            self._task.add_done_callback(lambda _t: on_finish())
        return True

    @staticmethod
    def _normalize_chat_usernames(
        chat_usernames: Optional[Dict[str, str]],
    ) -> Dict[str, str]:
        """归一化监控对象 chat_id -> @username 映射（去掉 @ 前缀与空白）。"""
        return {
            str(k).strip(): str(v).lstrip("@").strip()
            for k, v in (chat_usernames or {}).items()
            if str(v).strip().lstrip("@").strip()
        }

    @staticmethod
    def _normalize_win_forward_targets(win_forward_target: Any) -> List[Any]:
        """归一化中奖转发目标为列表，"me" = 收藏夹（Saved Messages）。

        兼容旧的单目标字符串配置；空列表回退为 ["me"]。
        """
        raw_targets = win_forward_target or "me"
        if isinstance(raw_targets, str):
            raw_targets = [raw_targets]
        targets = []
        for item in raw_targets:
            # 数字目标（如 -100xxx 频道 id）必须保留为 int：字符串形式的
            # 数字会被 Telethon 当作手机号 resolve 而报 PHONE_NOT_OCCUPIED
            if isinstance(item, int):
                target: Any = item
            else:
                target = str(item).strip()
                if target and re.fullmatch(r"-?\d+", target):
                    target = int(target)
            if target and target not in targets:
                targets.append(target)
        return targets or ["me"]

    async def stop(self) -> None:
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
            logger.debug("等待抽奖任务收尾时任务异常退出", exc_info=True)
        if self._task is task:
            self._task = None
        # 收尾把本轮解析结果落盘，下一轮/下一个任务可直接复用
        await self._flush_resolve_cache()

    def _emit(self, payload: dict) -> None:
        if self.on_event is not None:
            try:
                self.on_event(payload)
            except Exception:
                logger.debug("事件回调 on_event 执行失败", exc_info=True)

    def _session_lock_holder(self, account: str) -> str:
        """占用该账号 session 文件的进程描述（找不到或平台不支持返回空串）。

        「界面上没有任务却在报占用」多半是上次没退出的残留任务进程，
        日志里直接给出 PID 与命令行，便于确认到底是谁占着文件。
        """
        if os.name == "nt":
            return ""
        try:
            from tg_signer import procs

            path = Path(self.session_dir or ".") / f"{account}.session"
            holders = procs.find_session_holders(path, self_pid=os.getpid())
            return "；".join(procs.describe_proc(item) for item in holders[:2])
        except Exception:
            logger.debug("查找 session 占用进程失败", exc_info=True)
            return ""

    async def _connect_accounts(self, accounts: List[str]) -> None:
        """多账号并行连接（各账号客户端相互独立，连接超时互不拖累）。"""
        # 协议层 429 只写日志不抛异常，先装上探针才能同步到账号限流状态
        _install_transport_flood_probe()

        async def _connect_one(account: str) -> None:
            client = None
            attempt = 0
            while True:
                attempt += 1
                try:
                    client = get_client(account, workdir=str(self.session_dir))
                    ok = await asyncio.wait_for(
                        client.connect(), timeout=self.CONNECT_TIMEOUT
                    )
                    if not ok:
                        self.log(f"「{account}」会话未授权，已跳过")
                        await safe_disconnect(client)
                        return
                    # 连接成功即纳入账号表；昵称仅用于展示，获取失败不断开。
                    # 统一包一层网络超时代理，防半开连接永久挂起任务协程；
                    # 传入 account 让 _TimeoutClient 复用账号级节流锁与最小调用间隔。
                    # on_transport_flood：协议层 429 不抛异常，需由日志探针+会话
                    # 重连判定后回写账号限流，否则账户页会显示「正常」。
                    self._clients[account] = _TimeoutClient(
                        client,
                        account=account,
                        on_transport_flood=self._note_transport_flood,
                        global_limiter=self._api_limiter,
                        # 单账号调用上限换算出的最小调用间隔（0=不限制）
                        min_interval=self._account_min_interval,
                        # 连续网络超时回写：达到阈值后暂停该账号本轮扫描
                        on_net_result=self._note_net_call_result,
                    )
                    self._locks[account] = asyncio.Lock()
                    try:
                        me = await asyncio.wait_for(
                            client.get_me(), timeout=self.CONNECT_TIMEOUT
                        )
                        nickname = getattr(me, "first_name", "") or ""
                        # 缓存 @用户名：用于提前跳过「必须设置用户名」类抽奖
                        self._account_usernames[account] = str(
                            getattr(me, "username", "") or ""
                        )
                        self.log(f"「{account}」已连接（{nickname}）")
                    except Exception:
                        self._account_usernames.setdefault(account, None)
                        self.log(f"「{account}」已连接（昵称获取超时，已忽略）")
                    return
                except asyncio.TimeoutError:
                    self._note_net_interrupt(account, "连接超时，未扫描")
                    self.log(f"「{account}」连接超时（网络或代理异常），已跳过")
                    if client is not None:
                        await safe_disconnect(client)
                    return
                except Exception as exc:
                    # 连接失败可能留下半开连接/未关闭的 session 句柄，先断开再判断
                    if client is not None:
                        await safe_disconnect(client)
                    if _is_db_locked_error(exc) and attempt <= CONNECT_LOCK_RETRIES:
                        delay = random.uniform(*CONNECT_LOCK_RETRY_RANGE)
                        holder = self._session_lock_holder(account)
                        self.log(
                            f"「{account}」session 数据库被其他进程占用"
                            f"{'（占用者：' + holder + '）' if holder else ''}，"
                            f"{delay:.0f} 秒后重连"
                            f"（第 {attempt}/{CONNECT_LOCK_RETRIES} 次）"
                        )
                        try:
                            await asyncio.wait_for(self._stop.wait(), timeout=delay)
                        except asyncio.TimeoutError:
                            pass
                        if self._stop.is_set():
                            self.log(f"「{account}」任务已停止，放弃重连")
                            return
                        continue
                    if _is_network_failure(exc):
                        self._note_net_interrupt(account, "连接失败，未扫描")
                    self.log(f"「{account}」连接失败: {exc}")
                    return

        await asyncio.gather(*[_connect_one(account) for account in accounts])

    async def _ensure_connected(self, client: Any) -> bool:
        """确保 client 可用；断线时尝试重连一次。"""
        if getattr(client, "is_connected", False):
            return True
        try:
            await asyncio.wait_for(client.connect(), timeout=self.CONNECT_TIMEOUT)
        except Exception:
            logger.debug("重连客户端连接失败", exc_info=True)
        return bool(getattr(client, "is_connected", False))

    def _note_net_call_result(self, account: str, ok: bool) -> None:
        """记录单次网络调用结果；连续失败达阈值则暂停该账号的扫描。

        暂停只表示「先停下来等网络恢复」，不直接判定本轮扫描失败：
        恢复后续扫剩余监控对象，多次等待仍不可用才计入 net_interrupted
        （见 _await_net_recovery）。
        """
        if ok:
            self._net_timeout_streak.pop(account, None)
            # 网络已恢复：清空等待预算，下次抖动重新按 60 秒起等
            self._net_resume_waited.pop(account, None)
            self._net_resume_rounds.pop(account, None)
            return
        if self._is_net_paused(account):
            return
        streak = self._net_timeout_streak.get(account, 0) + 1
        self._net_timeout_streak[account] = streak
        if streak < NET_TIMEOUT_PAUSE_STREAK:
            return
        self._net_timeout_streak.pop(account, None)
        until = datetime.now() + timedelta(seconds=NET_TIMEOUT_PAUSE_SECONDS)
        self._net_paused_until[account] = until
        self.log(
            f"[{account}] 连续 {NET_TIMEOUT_PAUSE_STREAK} 次网络超时，"
            f"暂停该账号扫描，等待 {self.net_resume_wait_seconds} 秒后续扫剩余监控对象"
        )

    def _is_net_paused(self, account: str) -> bool:
        """账号是否处于网络超时暂停期；到期自动解除并清理计数。"""
        until = self._net_paused_until.get(account)
        if until is None:
            return False
        if datetime.now() >= until:
            self._net_paused_until.pop(account, None)
            self._net_timeout_streak.pop(account, None)
            self.log(f"[{account}] 网络超时暂停结束，恢复扫描")
            return False
        return True

    def _note_net_interrupt(self, account: str, reason: str) -> None:
        """记录账号因网络异常未完成扫描（只留首次原因，避免重复刷记录）。

        net_interrupted 非空表示本轮扫描被网络问题打断，组合任务据此把
        该账号的自动抽奖子任务判定为失败，而不是按退出码 0 当成功。
        """
        if account in self.net_interrupted:
            return
        self.net_interrupted[account] = reason

    async def _await_net_recovery(self, account: str) -> bool:
        """账号进入网络超时暂停后等待恢复，再续扫剩余监控对象。

        等待按指数退避递增（60 → 120 → 240 → 300 秒），累计等待超过
        self.net_resume_total_seconds 仍未恢复时才记录 net_interrupted
        （本轮扫描未完成）并返回 False；在此之前一律等待后继续，
        不提前中止该账号的剩余扫描。
        """
        if not self._is_net_paused(account):
            return True
        waited = self._net_resume_waited.get(account, 0.0)
        if waited >= self.net_resume_total_seconds:
            self._note_net_interrupt(account, "网络持续异常，本轮扫描未完成")
            self.log(
                f"[{account}] 网络已累计等待 {int(waited)} 秒仍未恢复，"
                "结束该账号本轮剩余扫描（未扫描的对象标记为未完成）"
            )
            return False
        rounds = self._net_resume_rounds.get(account, 0)
        delay = self.net_resume_wait_seconds
        if delay > 0:
            delay = min(NET_RESUME_MAX_WAIT_SECONDS, delay * (2**rounds))
        self._net_resume_rounds[account] = rounds + 1
        self._net_resume_waited[account] = waited + max(delay, 1)
        self.log(
            f"[{account}] 网络超时暂停，等待 {delay} 秒后续扫剩余监控对象"
            f"（累计 {int(self._net_resume_waited[account])}/"
            f"{int(self.net_resume_total_seconds)} 秒）"
        )
        if delay > 0:
            await asyncio.sleep(delay)
        self._net_paused_until.pop(account, None)
        self._net_timeout_streak.pop(account, None)
        return True

    async def _run(self, accounts: List[str], auto_scan: bool) -> None:
        try:
            await self._connect_accounts(accounts)
            if not self._clients:
                self.log("没有可用账号，任务结束")
                return
            if self.source_type == "win":
                # 中奖扫描：只回扫机器人私聊的中奖通知，不扫描频道、不参与抽奖
                target = (
                    f"@{self.bot_username}" if self.bot_username else "全部已知 bot"
                )
                self.log(
                    f"任务已启动：中奖扫描（{len(self._clients)} 个账号，回扫 {target}）"
                )
                if not self._stop.is_set():
                    self.scanning = True
                    try:
                        await self._sweep_all_accounts()
                    finally:
                        self.scanning = False
                if not self._stop.is_set():
                    self.log("中奖回扫完成，任务结束")
                return
            mode_kw = "，".join(self.keywords) if self.keywords else "全部 bot 链接"
            source_desc = (
                f"机器人 @{self.bot_username}"
                if self.source_type == "bot"
                else f"{len(self.chats)} 个监控对象"
            )
            self.log(
                f"任务已启动：{len(self._clients)} 个账号、{source_desc}，"
                f"关键词：{mode_kw}"
            )
            # 中奖回扫：开奖常在参与后数日，先补捡停机期间 bot 私聊的中奖通知
            if not self._stop.is_set():
                await self._sweep_all_accounts()
            if auto_scan and not self._stop.is_set():
                # 首扫新增的 bot 无水位线，下次任务启动时会按回扫条数建基线
                await self.scan_now()
            if not self._stop.is_set():
                self.log("本轮扫描完成，任务结束")
        finally:
            # 本轮解析结果落盘：下一轮/下一个任务可直接复用，减少重复解析
            await self._flush_resolve_cache()
            for client in self._clients.values():
                await safe_disconnect(client)
            self._clients.clear()
            self.log("自动抽奖已停止")

    async def _with_account_slot(
        self, fn: Callable[..., Awaitable[None]], *args: Any, **kwargs: Any
    ) -> None:
        """在全局账号窗口内执行单账号任务；窗口满时排队，避免账号数即并发数。"""
        slots = self._account_slots
        if slots is None:
            await fn(*args, **kwargs)
            return
        async with slots:
            await fn(*args, **kwargs)

    async def scan_now(self) -> None:
        """对所有账号 × 频道回溯扫描历史消息并自动参与（多账号并行扫描）。

        每个频道持续向前扫描，直到满足任一停止条件：
          - 不重复参与（ignore_history=False）时，扫到上次完整扫描的水位线
          - 参与数达到参与条数上限（若设置）
          - 连续 expired_stop_streak 条已开奖的抽奖帖（默认 5，再往前都是旧抽奖）
          - 达到单频道扫描上限（全局设置，默认 DEFAULT_SCAN_CAP 条；
            关键词未命中时同样生效，防止翻完整个频道历史）
        """
        if self.scanning or not self._clients:
            return
        if self.source_type == "win":
            # 中奖扫描不扫描频道/群组，也不参与抽奖
            return
        self.scanning = True
        try:
            total = len(self._clients) * max(1, len(self.chats))
            done: Dict[str, int] = {"n": 0}
            joined_before = self.joined
            account_items = list(self._clients.items())
            # 多账号错峰启动：各账号协程自己先 sleep idx*5 秒，
            # 避免 asyncio.gather 把所有账号的 API 调用同时打出去触发限流；
            # 真正并发数再由全局账号窗口（max_concurrent_accounts）限制
            tasks = []
            for idx, (account, client) in enumerate(account_items):
                if idx == 0:
                    tasks.append(
                        self._with_account_slot(
                            self._scan_one, account, client, done, total
                        )
                    )
                else:
                    tasks.append(
                        self._scan_one_delayed(idx, account, client, done, total)
                    )
            await asyncio.gather(*tasks)
            self.scan_text = ""
            gained = self.joined - joined_before
            unfinished = sum(len(v) for v in self.chat_unfinished.values())
            self.log(
                f"扫描完成：本次参与 {gained} 个"
                + (f"，失败 {self.failed} 个" if self.failed else "")
                + (f"，未完成 {unfinished} 个" if unfinished else "")
            )
        finally:
            self.scanning = False
            self.scan_text = ""
            if self._state is not None:
                self._state.save()

    async def _scan_one(
        self, account: str, client: Any, done: Dict[str, int], total: int
    ) -> None:
        """单账号扫描全部监控对象（scan_now 的并行子任务）。"""
        if not await self._ensure_connected(client):
            self._note_net_interrupt(account, "连接不可用，未扫描")
            self.log(f"[{account}] 连接不可用，跳过该账号本轮扫描")
            self._mark_remaining_chats_unfinished(account, 1, len(self.chats))
            return
        chat_total = len(self.chats)
        if self._is_net_paused(account) and not await self._await_net_recovery(account):
            self._mark_remaining_chats_unfinished(account, 1, chat_total)
            return
        for idx, chat in enumerate(self.chats, 1):
            if self._stop is not None and self._stop.is_set():
                return
            if self._is_net_paused(account):
                if not await self._await_net_recovery(account):
                    self._mark_remaining_chats_unfinished(account, idx, chat_total)
                    return
                if not await self._ensure_connected(client):
                    self._note_net_interrupt(account, "重连失败，未扫描")
                    self.log(f"[{account}] 网络恢复后重连失败，跳过剩余监控对象")
                    self._mark_remaining_chats_unfinished(account, idx, chat_total)
                    return
            ok = True
            skipped = False
            join_blocked = False
            try:
                if self.source_type == "bot":
                    # 机器人私聊：无需加入，也不走群组置顶逻辑，直接回扫历史消息
                    done["n"] += 1
                    self.scan_text = f"({done['n']}/{total})"
                    ok = await self._scan_chat_history(account, client, chat)
                else:
                    # 监控对象成员检查：账号未加入该频道/群组时自动尝试加入。
                    # 返回 True 表示本轮因限流/配额等原因没能加入：此时数字 id
                    # 无法解析，扫描失败不算任务失败，稍后恢复再扫
                    join_blocked = await self._ensure_monitor_membership(
                        account, client, chat
                    )
                    done["n"] += 1
                    self.scan_text = f"({done['n']}/{total})"
                    # 识别聊天类型：群组仍只扫置顶；频道忽略置顶（多为长期
                    # 挂着的旧抽奖帖），直接从最新历史消息开始扫
                    is_group, chat_info = await self._detect_chat_type(
                        account, client, chat
                    )
                    if is_group:
                        ok = await self._scan_pinned(
                            account, client, chat, chat_info=chat_info
                        )
                    if (
                        ok
                        and not is_group
                        and not (
                            self.max_joins is not None and self.joined >= self.max_joins
                        )
                    ):
                        # 群组只扫指定（置顶）消息；达到上限也不再扫历史
                        result = await self._scan_chat_history(
                            account, client, chat, join_blocked=join_blocked
                        )
                        if result is None:
                            skipped = True
                        else:
                            ok = result
            except Exception as exc:
                if join_blocked and self._is_unreachable_target_error(exc):
                    skipped = True
                else:
                    ok = False
                    self.log(f"[{account}] 扫描 {chat} 失败: {exc}")
            # 记录频道级结果：组合任务据此展示数字进度、重试只跑失败频道
            if skipped:
                self._log_chat_unfinished(account, idx, chat_total, chat)
            else:
                self._log_chat_result(account, idx, chat_total, chat, ok)
            if self._stop is not None and self._stop.is_set():
                return

    def _log_chat_result(
        self, account: str, idx: int, total: int, chat: Any, ok: bool
    ) -> None:
        """输出单频道扫描结果标记；失败重试按标记里的频道名收窄范围。"""
        label = self._chat_label(idx, chat)
        tag = CHAT_DONE_TAG if ok else CHAT_FAILED_TAG
        self.log(f"[{account}] {tag} [{idx}/{total}] {label}")
        if not ok:
            # 频道多以数字 id 配置，单看 id 无法定位是哪个频道；补一行可读名称，
            # 名称来自本地会话缓存或本轮识别结果，取不到时明确标注
            name = self._chat_name(chat)
            detail = (
                f"{name}（{label}）"
                if name and name != label
                else f"{label}（本地缓存与识别均无名称，数字 id 无法反查）"
            )
            self.log(f"[{account}] 失败频道定位 [{idx}/{total}] {detail}")
        if not ok and self.source_type == "channel":
            # 只有频道/群组巡检需要频道级重试；机器人/中奖扫描保持原语义
            failed = self.chat_failures.setdefault(account, [])
            if label not in failed:
                failed.append(label)

    def _chat_name(self, chat: Any) -> str:
        """监控对象的人类可读名称：优先本地缓存标题，其次缓存 @username。"""
        key = str(chat)
        name = str(self.chat_names.get(key) or "").strip()
        if name:
            return name
        uname = str(self.chat_usernames.get(key) or "").strip()
        return f"@{uname}" if uname else ""

    def _chat_label(self, idx: int, chat: Any) -> str:
        """取频道/群组的展示名（优先任务里配置的原始标签）。"""
        return (
            self.chat_labels[idx - 1] if 0 < idx <= len(self.chat_labels) else str(chat)
        )

    def _log_chat_unfinished(
        self, account: str, idx: int, total: int, chat: Any
    ) -> None:
        """输出「未完成」标记：网络中断导致没扫到，不算成功也不算失败。"""
        label = self._chat_label(idx, chat)
        self.log(f"[{account}] {CHAT_UNFINISHED_TAG} [{idx}/{total}] {label}")
        if self.source_type != "channel":
            return
        unfinished = self.chat_unfinished.setdefault(account, [])
        if label not in unfinished:
            unfinished.append(label)

    def _mark_remaining_chats_unfinished(
        self, account: str, start_idx: int, total: int
    ) -> None:
        """网络中断导致剩余监控对象未扫描时补打「未完成」标记。

        这些对象是「没扫到」而不是「扫失败」：网络原因不该记为任务自身失败，
        组合任务据此展示为未完成，并在补跑时只重跑这些对象（补跑按
        「[频道完成]」收窄范围，未扫描对象天然不在完成集合里）。
        """
        for idx in range(start_idx, total + 1):
            self._log_chat_unfinished(account, idx, total, self.chats[idx - 1])

    async def _scan_one_delayed(
        self, idx: int, account: str, client: Any, done: Dict[str, int], total: int
    ) -> None:
        """错峰启动：idx > 0 的账号先 sleep idx*5 秒再进入全局账号窗口扫描。"""
        await asyncio.sleep(idx * 5)
        await self._with_account_slot(self._scan_one, account, client, done, total)

    async def _scan_chat_history(
        self,
        account: str,
        client: Any,
        chat: Any,
        join_blocked: bool = False,
    ) -> Optional[bool]:
        """单频道回溯扫描历史消息：水位线去重 + 处理，命中停止条件即止。

        不重复参与（ignore_history=False）时按上次完整扫描水位线增量扫描，
        到达该水位线即停止；允许重复参与时仍每轮按上限回扫。
        返回 True/False 表示该频道是否完整处理（供失败重试精确定位）；
        返回 None 表示账号加入被限流、目标又无法解析（数字 id 未加入），
        本轮没扫到但不算失败，恢复后下一轮自动重扫。
        """
        expired_streak = 0
        scanned = 0
        # 机器人私聊来源可单独限制回扫条数；频道/群组按全局扫描上限兜底，
        # 关键词未命中时不会触发「连续已开奖」止损，仍需按条数截断
        if self.source_type == "bot":
            hard_cap = (
                min(SCAN_HARD_CAP, self.scan_limit)
                if self.scan_limit is not None
                else SCAN_HARD_CAP
            )
        else:
            hard_cap = self.scan_cap
        # 不重复参与时按上次完整扫描的水位线做增量扫描：新消息处理完、
        # 到达上次扫过的最大消息 id 即停止，避免每轮重复回扫旧消息
        watermark_key = f"{account}|{chat}"
        stop_mark = (
            None if self.ignore_history else self._scan_watermarks.get(watermark_key)
        )
        try:
            async for message in client.get_chat_history(chat):
                if self._is_net_paused(account):
                    self.log(f"[{account}] 网络连续超时，暂停扫描 {chat}")
                    return False
                mid = getattr(message, "id", None)
                if stop_mark is not None and mid is not None and mid <= stop_mark:
                    self.log(
                        f"[{account}] {chat} 已到上次扫描水位线 {stop_mark}，停止扫描"
                    )
                    break
                scanned += 1
                if scanned > hard_cap:
                    self.log(
                        f"[{account}] {chat} 已扫描 {hard_cap} 条，停止该频道本轮扫描"
                    )
                    if self.source_type != "bot":
                        # 达到全局扫描上限：通知消息中心，避免任务静默截断
                        chat_title = self._chat_title(message)
                        self._emit(
                            {
                                "type": "scan_cap",
                                "account": account,
                                "chat": str(chat),
                                "title": "" if chat_title == str(chat) else chat_title,
                                "cap": hard_cap,
                            }
                        )
                    break
                if mid is not None:
                    self._mark_seen(account, str(chat), mid)
                outcome = await self._process_message(account, client, message)
                if mid is not None and not self.ignore_history:
                    prev = self._scan_watermarks.get(watermark_key, mid)
                    self._scan_watermarks[watermark_key] = max(prev, mid)
                expired_streak, stop = self._advance_expired_streak(
                    account, chat, outcome, expired_streak
                )
                if stop:
                    break
                if self.max_joins is not None and self.joined >= self.max_joins:
                    break
        except Exception as exc:
            # 账号本轮加入被限流、目标是未加入的数字 id：无法解析访问凭据，
            # 这不是频道本身的问题，也不算任务失败，标记未完成等恢复后再扫
            if join_blocked and self._is_unreachable_target_error(exc):
                self.log(
                    f"[{account}] {chat} 本轮未加入且自动加入被限流，无法解析，"
                    "跳过扫描（标记未完成，恢复后下一轮自动重扫）"
                )
                return None
            # 单个监控对象失败不判定整轮扫描失败：其余对象继续扫，
            # 只有账号级暂停后多次等待仍无法恢复才计入 net_interrupted
            self.log(f"[{account}] 扫描 {chat} 失败: {exc}")
            return False
        return True

    def _advance_expired_streak(
        self, account: str, chat: Any, outcome: Optional[str], expired_streak: int
    ) -> Tuple[int, bool]:
        """按消息处理结果推进「连续已开奖」计数。返回 (新计数, 是否停止扫描)。

        连续 expired_stop_streak 条（默认 5）已开奖的抽奖帖后，
        认为再往前都是旧抽奖。
        """
        if outcome == "joined":
            return 0, False
        if outcome != "expired":
            return expired_streak, False
        expired_streak += 1
        if expired_streak >= self.expired_stop_streak:
            self.log(f"[{account}] 连续 {expired_streak} 条已开奖，停止扫描 {chat}")
            return expired_streak, True
        return expired_streak, False

    async def _detect_chat_type(
        self, account: str, client: Any, chat: Any
    ) -> tuple[Optional[bool], Any]:
        """get_chat 识别聊天类型并缓存。

        群组返回 (True, chat_info)、频道返回 (False, chat_info)、
        获取失败返回 (None, None)（沿用缓存的旧类型，无法识别时为 None）。
        """
        try:
            chat_info = await client.get_chat(chat)
        except Exception as exc:
            # 类型识别失败只跳过当前对象，不判定整轮扫描失败
            self.log(f"[{account}] 获取 {chat} 信息失败，跳过类型识别: {exc}")
            return self._chat_types.get(str(chat)), None
        type_name = getattr(getattr(chat_info, "type", None), "name", "")
        is_group = type_name in ("GROUP", "SUPERGROUP")
        first_detect = str(chat) not in self._chat_types
        self._chat_types[str(chat)] = is_group
        title = getattr(chat_info, "title", "") or ""
        if title:
            # 记下识别到的频道/群组名称：后续该对象扫描失败时日志可直接给出名称
            self.chat_names.setdefault(str(chat), str(title))
        if first_detect:
            kind = "群组（仅扫置顶）" if is_group else "频道（仅历史，忽略置顶）"
            self.log(f"[{account}] 识别 {chat} 类型：{kind}「{title or str(chat)}」")
        return is_group, chat_info

    async def _scan_pinned(
        self, account: str, client: Any, chat: Any, chat_info: Any = None
    ) -> bool:
        """扫描群组的置顶消息并参与（群组只扫指定/置顶消息）。

        置顶消息与历史消息走同一套处理流程（关键词过滤、开奖日期跳过、
        去重、自动加入）。聊天类型识别由 _detect_chat_type 完成。
        返回是否完整处理（网络暂停返回 False，供失败重试定位）。
        """
        pinned_list = await self._collect_pinned_messages(
            account, client, chat, chat_info
        )
        for msg in pinned_list:
            if self._stop is not None and self._stop.is_set():
                break
            if self._is_net_paused(account):
                self.log(f"[{account}] 网络连续超时，暂停置顶扫描 {chat}")
                return False
            if not self._mark_seen(account, str(chat), getattr(msg, "id", None)):
                self.log(
                    f"[{account}] 置顶消息 {getattr(msg, 'id', '?')} 本轮已处理过，跳过"
                )
                continue  # 本轮会话中已处理过
            try:
                await self._process_message(
                    account,
                    client,
                    msg,
                    skip_keywords=True,
                    log_skips=True,
                )  # 仅群组走此路径：置顶不受关键词过滤，且逐条打印跳过原因
            except Exception as exc:
                self.log(f"[{account}] 处理 {chat} 置顶消息失败: {exc}")
        return True

    async def _collect_pinned_messages(
        self, account: str, client: Any, chat: Any, chat_info: Any
    ) -> List[Any]:
        """收集群组全部置顶消息；聊天信息获取失败返回空列表（跳过扫描）。"""
        if chat_info is None:
            try:
                chat_info = await client.get_chat(chat)
            except Exception as exc:
                # 置顶扫描是附加能力，失败只跳过当前对象
                self.log(f"[{account}] 获取 {chat} 信息失败，跳过置顶扫描: {exc}")
                return []
        pinned = getattr(chat_info, "pinned_message", None)
        # 枚举全部置顶消息：get_chat 只返回最新一条置顶，而群/频道可置顶多条，
        # 其余置顶只有通过 PINNED 过滤搜索才能拿到
        pinned_list: List[Any] = []
        try:
            from pyrogram.enums import MessagesFilter

            async for m in client.search_messages(chat, filter=MessagesFilter.PINNED):
                pinned_list.append(m)
        except Exception as exc:
            self.log(f"[{account}] 枚举置顶消息失败，仅处理最新置顶: {exc}")
            pinned_list = []
        latest_id = getattr(pinned, "id", None)
        if pinned is not None and all(
            getattr(m, "id", None) != latest_id for m in pinned_list
        ):
            pinned_list.append(pinned)  # 兜底：确保最新置顶一定被处理
        if pinned_list:
            self.log(
                f"[{account}] 「{getattr(chat_info, 'title', '') or chat}」"
                f"共有 {len(pinned_list)} 条置顶消息"
            )
        return pinned_list

    async def _participate_via_source_button(
        self,
        account: str,
        client: Any,
        message: Any,
        tag: str = "",
        log_skips: bool = False,
    ) -> None:
        """群组置顶的「按钮型」抽奖：帖上「参与抽奖」按钮就在群聊消息里，
        直接点击源帖按钮完成参与（无需向任何 bot 发 start）。

        callback 按钮发送 callback 并读取弹窗文案（终态弹窗＝抽奖已结束）；
        URL 按钮若解析为 bot start 深度链接（非黑名单 bot）则走常规
        _participate 流程。以 source_btn|chat|msg_id 持久化去重，
        避免每轮扫描重复点击同一帖。log_skips=True 时逐条打印未参与原因
        （置顶排查），避免被「无可用抽奖 bot 链接，跳过」盖住真实入口。
        """
        ctx = await self._source_button_ctx(account, message, tag, log_skips)
        if ctx is None:
            return
        chat_id, msg_id, btn = ctx
        channel = self._chat_title(message)
        title = _giveaway_title(message)
        # URL 按钮：解析为 bot start 链接则等同普通链接参与
        url = str(getattr(btn, "url", "") or "").strip()
        if url and not getattr(btn, "callback_data", None):
            await self._join_via_source_url(
                account, client, url, channel, title, message, tag, log_skips
            )
            return
        await self._click_source_button(
            account, client, message, btn, chat_id, msg_id, channel, title
        )

    async def _source_button_ctx(
        self,
        account: str,
        message: Any,
        tag: str = "",
        log_skips: bool = False,
    ) -> Optional[Tuple[int, int, Any]]:
        """按钮型抽奖参与前的守卫检查；返回 (chat_id, msg_id, 按钮)，跳过时 None。"""
        if self._stop is not None and self._stop.is_set():
            self._log_source_button_skip(account, tag, "任务已停止", log_skips)
            return None
        chat_id = getattr(getattr(message, "chat", None), "id", None)
        msg_id = getattr(message, "id", None)
        if chat_id is None or msg_id is None:
            self._log_source_button_skip(
                account, tag, "置顶帖缺少 chat/id，无法定位按钮", log_skips
            )
            return None
        state_key = f"{chat_id}|{msg_id}"
        if self._source_btn_seen(account, state_key):
            self._log_source_button_skip(
                account, tag, "该帖已在参与记录中（已参与或已结束）", log_skips
            )
            return None
        if self.max_joins is not None and self.joined >= self.max_joins:
            self._log_source_button_skip(
                account, tag, f"已达参与上限 {self.max_joins} 个", log_skips
            )
            return None
        btn = self._find_confirm_button(message)
        if btn is None:
            self._log_source_button_skip(
                account, tag, "帖内没有「参与/确认」类按钮", log_skips
            )
            return None
        return chat_id, msg_id, btn

    def _log_source_button_skip(
        self, account: str, tag: str, reason: str, log_skips: bool
    ) -> None:
        if not log_skips:
            return
        prefix = f"[{account}]" + (f" {tag}" if tag else "")
        self.log(f"{prefix} {reason}，跳过")

    def _source_btn_seen(self, account: str, state_key: str) -> bool:
        """该置顶帖是否已处理过/已终态（source_btn 持久化去重）。

        与普通链接口径一致：开启「允许重复参与」（ignore_history）后，
        已参与的置顶帖不再跳过，允许再次点击；bot 回复「已结束」的终态
        记录不受该开关影响，仍然跳过。
        """
        if self._state is None:
            return False
        if self._state.is_ended(account, "source_btn", state_key):
            return True
        return not self.ignore_history and self._state.has(
            account, "source_btn", state_key
        )

    async def _join_via_source_url(
        self,
        account: str,
        client: Any,
        url: str,
        channel: str,
        title: str,
        message: Any,
        tag: str = "",
        log_skips: bool = False,
    ) -> None:
        """URL 按钮指向 bot start 深度链接（非黑名单 bot）时走常规参与流程。"""
        link = parse_bot_start_link(url)
        if link is not None and not bot_is_blocked(link[0]):
            await self._participate(
                account,
                client,
                link[0],
                link[1],
                channel,
                title,
                source_message=message,
            )
            return
        self._log_source_button_skip(
            account,
            tag,
            f"按钮链接 {url[:60]} 不是可参与的 bot start 链接（或该 bot 已列入黑名单）",
            log_skips,
        )

    async def _click_source_button(
        self,
        account: str,
        client: Any,
        message: Any,
        btn: Any,
        chat_id: int,
        msg_id: int,
        channel: str,
        title: str,
    ) -> None:
        """callback 按钮参与：模拟节奏点击并按弹窗文案判定结果。"""
        if account in self._peer_flood_accounts:
            return  # 账号已被 PEER_FLOOD 熔断
        state_key = f"{chat_id}|{msg_id}"
        # 先按帖内频道/群组链接自动加入：按钮型抽奖点击后 bot 会校验
        # 「您未加入 XXX」，不先加入则点击无效
        if self.auto_join:
            joined, _blocked = await self._join_from_message(
                account, client, "", message
            )
            if joined:
                await asyncio.sleep(2)
        # 模拟人工点击节奏，避免连点触发风控
        lo, hi = self.delay_range
        if hi > 0:
            await asyncio.sleep(random.uniform(lo, max(lo, hi)))
        if self._stop is not None and self._stop.is_set():
            return
        # 同步预留参与名额（与 _participate 同口径），失败时归还
        reserved = self.max_joins is not None
        if reserved:
            self.joined += 1
        popup = await self._request_source_btn_answer(
            account, client, btn, chat_id, msg_id
        )
        if popup is None:
            return
        if self._source_btn_popup_blocked(
            account, btn, popup, state_key, channel, reserved, title, message
        ):
            return
        self._record_source_btn_join(
            account, btn, state_key, channel, title, popup, reserved
        )

    async def _request_source_btn_answer(
        self, account: str, client: Any, btn: Any, chat_id: int, msg_id: int
    ) -> Optional[str]:
        """点击 callback 按钮并读取弹窗文案；失败时归还预留名额并计数。

        返回弹窗文案，点击失败返回 None。
        """
        try:
            answer = await client.request_callback_answer(
                chat_id=chat_id,
                message_id=msg_id,
                callback_data=btn.callback_data,
            )
        except Exception as exc:
            if self.max_joins is not None:
                self.joined -= 1
            self.failed += 1
            if self._is_peer_flood(exc):
                self._block_peer_flood(account, f"点击按钮「{btn.text}」")
                return None
            self.log(f"[{account}] 点击置顶抽奖帖「{btn.text}」按钮失败: {exc}")
            return None
        return callback_answer_text(answer)

    def _source_btn_popup_blocked(
        self,
        account: str,
        btn: Any,
        popup: str,
        state_key: str,
        channel: str,
        reserved: bool,
        title: str = "",
        source_message: Any = None,
    ) -> bool:
        """终态/条件未满足弹窗处理：归还名额并记录，返回 True 表示终止参与。"""
        if popup and _POPUP_ENDED_RE.search(popup):
            if reserved:
                self.joined -= 1
            if self._state is not None:
                self._state.add(
                    account, "source_btn", state_key, channel=channel, note="ended"
                )
                self._state.save()
            self.log(
                f"[{account}] 置顶抽奖帖「{btn.text}」弹窗提示「{popup[:40]}」，"
                "抽奖已结束，跳过"
            )
            # 抽奖结束：通知消息中心清理该帖此前推送的「还需发言 N 条」提醒
            display_title = (
                extract_giveaway_title(source_message)
                if source_message is not None
                else ""
            )
            self._emit(
                {
                    "type": "giveaway_ended",
                    "account": account,
                    "bot": "source_button",
                    "channel": channel,
                    "title": display_title or title,
                    "match": title,
                }
            )
            return True
        # 「参与失败」类弹窗（如「您的发言数:0 反馈数:0 参与失败」）：点击发生了
        # 但条件未达标，既不是成功也不是终态，不能记「已参与」
        if popup and _POPUP_FAILED_RE.search(popup):
            if reserved:
                self.joined -= 1
            self.failed += 1
            self.log(
                f"[{account}] 置顶抽奖帖「{btn.text}」弹窗提示「{popup[:60]}」，"
                "参与未成功（发言数/反馈数等条件未达标），稍后重试"
            )
            # 事件带 type：WebUI 消息中心据此新增「发言数不够」类别提醒
            self._emit(
                {
                    "type": "speech_insufficient",
                    "account": account,
                    "bot": "source_button",
                    "button": str(getattr(btn, "text", "") or ""),
                    "channel": channel,
                    "title": title,
                    "detail": popup[:200],
                    "ok": False,
                    "error": "参与失败（发言数/反馈数等条件未达标），稍后重试",
                }
            )
            return True
        # 「您未加入 XXX」类弹窗：参与条件未满足，点击未生效，不能记为成功
        if popup and JOIN_REQUIRED_POPUP_RE.search(popup):
            if reserved:
                self.joined -= 1
            self.failed += 1
            self.log(
                f"[{account}] 置顶抽奖帖「{btn.text}」弹窗提示「{popup[:60]}」，"
                "参与条件未满足（未加入指定对象），未参与成功"
            )
            return True
        return False

    def _record_source_btn_join(
        self,
        account: str,
        btn: Any,
        state_key: str,
        channel: str,
        title: str,
        popup: str,
        reserved: bool,
    ) -> None:
        """记录按钮型参与成功：持久化去重、计数与事件推送。"""
        if self._state is not None:
            self._state.add(
                account,
                "source_btn",
                state_key,
                channel=channel,
                note="btn_joined",
            )
            self._state.save()
        if not reserved:  # 已设上限时名额在预留时计入
            self.joined += 1
        self.joined_by_account[account] = self.joined_by_account.get(account, 0) + 1
        chat_counts = self.joined_by_account_chat.setdefault(account, {})
        chat_key = channel or "未知频道"
        chat_counts[chat_key] = chat_counts.get(chat_key, 0) + 1
        popup_part = f"，弹窗：{popup[:40]}" if popup else ""
        self.log(
            f"{datetime.now():%H:%M:%S} [已参与] {account} -> 置顶抽奖帖"
            f"「{btn.text}」按钮（来自 {channel or '未知频道'}{popup_part}）"
        )
        self._emit(
            {
                "account": account,
                "bot": "source_button",
                "channel": channel,
                "title": title,
                "ok": True,
            }
        )

    def _mark_seen(self, account: str, chat_key: str, message_id: int) -> bool:
        """记录消息已处理（水位线）。返回 False 表示本轮此前已见过，应跳过。"""
        if message_id is None:
            return True
        key = f"{account}|{chat_key}"
        bucket = self._seen_msgs.setdefault(key, {})
        if message_id in bucket:
            return False
        bucket[message_id] = None
        if len(bucket) > SEEN_CAP_PER_CHAT:
            # dict 保序：最先插入的是最旧的消息，超出容量丢弃最旧的
            for old in list(bucket)[: len(bucket) - SEEN_CAP_PER_CHAT]:
                bucket.pop(old, None)
        return True

    # —— 中奖识别 ——

    async def _check_win_message(
        self, account: str, client: Any, bot_username: str, message: Any
    ) -> None:
        """中奖识别：bot 私聊消息命中关键词时转发提醒并推送到消息中心。

        去重两级：进程内 _win_handled（同一消息重复轮询只处理一次）+
        状态文件 win:<msg_id> 记录（跨重启不重复转发/推送）。
        """
        if not self.win_detect:
            return
        text = _message_text(message)
        if not _is_win_text(text):
            return
        mid = getattr(message, "id", None)
        if not self._mark_win_handled(account, bot_username, mid, text):
            return
        summary = " ".join(text.split())
        if len(summary) > 80:
            summary = summary[:80] + "…"
        self.log(f"[{account}] 检测到中奖消息（@{bot_username}）：{summary}")
        # 转发原消息到各转发目标（默认收藏夹），单个失败不阻断其余目标与提醒
        chat_id = getattr(getattr(message, "chat", None), "id", None) or bot_username
        failures: List[Dict[str, str]] = []
        if mid is not None:
            failures = await self._forward_win_message(account, client, chat_id, mid)
        payload = {
            "type": "win",
            "account": account,
            "bot": bot_username,
            # 原始消息 id：消息中心据此做去重与稳定的已读键，回扫重复识别不产生新未读
            "mid": mid,
            # 截断时保留奖品行：奖品常写在长段抽奖说明之后，直接截断会丢掉中奖内容
            "text": win_alert_text(text),
        }
        if failures:
            # 转发失败原因随事件带出，消息中心直接展示（而不是只写日志）
            payload["fwd_failures"] = [
                f"{f['name']}：{f['error']}"[:200] for f in failures[:5]
            ]
            # 失败目标登记待重试：下一轮回扫开始时重试一次，避免一次性抖动漏转发
            self._win_fwd_retries.append(
                {
                    "account": account,
                    "bot": bot_username,
                    "chat_id": chat_id,
                    "mid": mid,
                    "targets": [f["target"] for f in failures],
                    "client": client,
                }
            )
        self._emit(payload)

    def _mark_win_handled(
        self, account: str, bot_username: str, mid: Optional[int], text: str
    ) -> bool:
        """中奖消息去重并落盘：进程内 _win_handled + 状态文件 win:<msg_id>。

        返回 False 表示该消息已处理过，应跳过转发/推送。
        """
        dedup_key = (
            f"{account}|{bot_username.lower()}|{mid if mid is not None else hash(text)}"
        )
        if dedup_key in self._win_handled:
            return False
        if (
            mid is not None
            and self._state is not None
            and self._state.has(account, bot_username, f"win:{mid}")
        ):
            self._win_handled.add(dedup_key)
            return False
        self._win_handled.add(dedup_key)
        if mid is not None and self._state is not None:
            self._state.add(account, bot_username, f"win:{mid}", note="win")
            self._state.save()
        return True

    async def _forward_win_message(
        self,
        account: str,
        client: Any,
        chat_id: Any,
        mid: int,
        targets: Optional[List[Any]] = None,
    ) -> List[Dict[str, str]]:
        """转发中奖原消息到各转发目标（默认收藏夹），单个失败不阻断其余。

        单个目标失败时先换其他在线账号重试（见 _forward_win_to_target）；
        返回仍失败的目标清单 [{"target", "name", "error"}]，由调用方写进
        win 事件供消息中心展示，并登记到下一轮回扫重试一次。
        """
        failures: List[Dict[str, str]] = []
        for target in self.win_forward_targets if targets is None else targets:
            name = "收藏夹" if target == "me" else str(target)
            error = await self._forward_win_to_target(
                account, client, chat_id, mid, target, name
            )
            if error:
                failures.append({"target": target, "name": name, "error": error})
        return failures

    async def _forward_win_to_target(
        self,
        account: str,
        client: Any,
        chat_id: Any,
        mid: int,
        target: Any,
        name: str,
    ) -> str:
        """向单个目标转发中奖原消息：成功返回空串，否则返回失败原因。

        检测账号失败时依次换其他在线账号转发（多账号任务里单账号无权限/
        网络抖动不致漏通知），全部账号都失败才记为失败。
        """
        candidates: List[Tuple[str, Any]] = [(account, client)]
        candidates.extend(
            (acc, cl) for acc, cl in list(self._clients.items()) if cl is not client
        )
        last_error = ""
        for acc, cl in candidates:
            try:
                await cl.forward_messages(
                    chat_id=target,
                    from_chat_id=chat_id,
                    message_ids=[mid],
                )
            except Exception as exc:
                last_error = str(exc) or type(exc).__name__
                self.log(f"[{acc}] 中奖消息转发到 {name} 失败: {exc}")
                logger.debug("中奖消息转发失败", exc_info=True)
                continue
            self.log(
                f"[{acc}] 中奖消息已转发到 {name}"
                + ("" if acc == account else f"（代 {account} 转发）")
            )
            return ""
        return last_error or "无可用账号"

    async def _retry_win_forward_failures(self) -> None:
        """回扫开始时对上一轮转发失败的目标重试一次，避免一次性抖动漏通知。

        每条中奖消息只重试一次：仍失败则保留消息中心已展示的失败原因，
        不再无限重试。
        """
        pending, self._win_fwd_retries = self._win_fwd_retries, []
        for item in pending:
            client = self._clients.get(item["account"]) or item["client"]
            failures = await self._forward_win_message(
                item["account"],
                client,
                item["chat_id"],
                item["mid"],
                targets=item["targets"],
            )
            if not failures:
                self.log(f"[{item['account']}] 中奖消息转发重试成功（@{item['bot']}）")
            else:
                detail = "；".join(f"{f['name']}：{f['error']}" for f in failures)
                self.log(
                    f"[{item['account']}] 中奖消息转发重试仍失败"
                    f"（@{item['bot']}）：{detail}"[:500]
                )

    def _win_sweep_bots(self, account: str) -> List[str]:
        """该账号本轮待回扫的 bot 列表（机器人任务只回扫目标 bot）。

        全局设置里的「中奖扫描额外机器人」无条件追加到列表末尾：这些 bot
        可能从未在该账号下参与过抽奖（状态库无记录），用户显式配置后仍要
        回扫其私聊，补齐抽奖任务扫不到的中奖通知。
        """
        bots: List[str] = (
            list(self._state.bots_for(account)) if self._state is not None else []
        )
        if self.source_type in ("bot", "win") and self.bot_username:
            # 机器人类型任务只关心目标 bot 的中奖通知：不回扫账号历史上
            # 参与过的其他 bot，避免启动阶段被十几个 bot 拖住几分钟；
            # 中奖扫描任务可能从未参与过该 bot，没有记录时也直接回扫目标
            target = self.bot_username.lower()
            bots = [b for b in bots if str(b).lower() == target] or (
                [self.bot_username] if self.source_type == "win" else []
            )
        seen = {str(b).lower() for b in bots}
        for bot in self.win_extra_bots:
            if bot.lower() not in seen:
                seen.add(bot.lower())
                bots.append(bot)
        return bots

    def _begin_win_sweep(self, total: int) -> Dict[str, int]:
        """开始一轮中奖回扫：记录分母，返回本轮已完成计数。"""
        self.win_sweep_total = total
        self.win_sweep_done = 0
        if total:
            self.win_sweep_text = f"中奖回扫 (0/{total})"
        return {"n": 0}

    def _advance_win_sweep(self, progress: Dict[str, int]) -> None:
        """完成一个 bot 的回扫后推进中奖回扫进度。"""
        progress["n"] += 1
        self.win_sweep_done = progress["n"]
        self.win_sweep_text = f"中奖回扫 ({progress['n']}/{self.win_sweep_total})"

    def _end_win_sweep(self) -> None:
        """本轮中奖回扫结束：保留进度文案，界面在回扫结束后继续展示。"""
        if self.win_sweep_total > 0:
            if self.win_sweep_done >= self.win_sweep_total:
                self.win_sweep_text = (
                    f"中奖回扫完成 ({self.win_sweep_done}/{self.win_sweep_total})"
                )
            else:
                # 中途停止/异常退出：保留已扫进度，不标「完成」
                self.win_sweep_text = (
                    f"中奖回扫 ({self.win_sweep_done}/{self.win_sweep_total})"
                )

    async def _sweep_all_accounts(self) -> None:
        """全部已连接账号并行回扫中奖消息，并单独维护该轮进度。"""
        if not self.win_detect or self._state is None:
            return
        # 先把上一轮转发失败的目标重试一次（避免一次性抖动漏通知）
        await self._retry_win_forward_failures()
        pairs = [
            (account, client, self._win_sweep_bots(account))
            for account, client in list(self._clients.items())
        ]
        total = sum(len(bots) for _, _, bots in pairs)
        if total == 0:
            # 保留原有「暂无 bot 记录」日志
            for account, client, _ in pairs:
                await self._sweep_bot_wins(account, client, bots=[])
            return
        progress = self._begin_win_sweep(total)
        try:
            await asyncio.gather(
                *[
                    self._with_account_slot(
                        self._sweep_bot_wins,
                        account,
                        client,
                        bots=bots,
                        progress=progress,
                    )
                    for account, client, bots in pairs
                ]
            )
        finally:
            self._end_win_sweep()

    async def _sweep_bot_wins(
        self,
        account: str,
        client: Any,
        *,
        bots: Optional[List[str]] = None,
        progress: Optional[Dict[str, int]] = None,
    ) -> None:
        """增量回扫该账号全部已知 bot 的私聊消息，补捡错过的中奖通知。

        在任务启动时执行：开奖常在参与后数日，中奖私信到达时
        任务可能早已结束，靠回扫兜底。每账号 × bot 持久化水位线（上次扫到
        的消息 id），本轮只处理比水位线新的消息并推进水位线；首次见到某
        bot（无水位线）时才用回扫条数 win_sweep_limit 做初始基线。回扫条
        数同时作为每轮扫描量下限：水位线后新消息不足下限时继续向更旧消息
        补扫（已处理过的中奖消息靠状态去重）。bot 从未开过会话/已失效等
        拉取失败静默跳过（调试日志），不影响其他 bot。
        """
        if not self.win_detect or self._state is None:
            return
        if bots is None:
            bots = self._win_sweep_bots(account)
        if not bots:
            # 无任何交互记录（含保留的 win: 去重）时没有回扫目标，等账号参与后重建
            self.log(f"[{account}] 回扫：暂无 bot 记录（等待账号参与后重建）")
            return
        for idx, bot in enumerate(bots):
            if self._stop is not None and self._stop.is_set():
                return
            if self._is_net_paused(account):
                if not await self._await_net_recovery(account):
                    return
                if not await self._ensure_connected(client):
                    self._note_net_interrupt(account, "重连失败，未回扫")
                    self.log(f"[{account}] 网络恢复后重连失败，结束该账号中奖回扫")
                    return
            # bot 之间随机间隔：一个账号 10+ 个 bot 连发 GetHistory 会在很短的
            # 时间内把连接打到 Transport flood 429（尤其多个账号同时回扫时）
            if idx > 0:
                await asyncio.sleep(random.uniform(*WIN_SWEEP_BOT_GAP_RANGE))
            await self._sweep_bot_messages(account, client, bot)
            if progress is not None:
                self._advance_win_sweep(progress)

    async def _sweep_bot_messages(self, account: str, client: Any, bot: str) -> None:
        """回扫单个 bot 的私聊消息：拉取批次并按时间正序处理、推进水位线。

        bot 从未开过会话/已失效等拉取失败静默跳过（调试日志），不影响其他 bot。
        """
        watermark = self._state.win_watermark(account, bot)
        try:
            if watermark is None:
                # 首次见到该 bot：按回扫条数建初始基线
                batch: List[Any] = []
                async for message in client.get_chat_history(
                    bot, limit=self.win_sweep_limit
                ):
                    batch.append(message)
            else:
                batch = await self._fetch_newer_bot_messages(
                    client, bot, watermark, min_count=self.win_sweep_limit
                )
            await self._process_sweep_batch(account, client, bot, watermark, batch)
        except Exception as exc:
            # 记一行可见日志：回扫失败时该 bot 的中奖通知会被整轮跳过，
            # 只有调试日志的话界面上完全看不出来
            self.log(f"[{account}] 回扫 @{bot} 私聊失败（本轮跳过）: {str(exc)[:120]}")
            logger.debug(f"回扫 @{bot} 私聊中奖消息失败", exc_info=True)

    async def _process_sweep_batch(
        self,
        account: str,
        client: Any,
        bot: str,
        watermark: Optional[int],
        batch: List[Any],
    ) -> None:
        """按时间正序处理回扫批次，记录结果并推进水位线。"""
        # batch 从新到旧，按时间正序处理
        for message in reversed(batch):
            await self._check_win_message(account, client, bot, message)
        # 回扫本身静默，记一行结果便于确认扫描在按配置执行
        new_n = (
            len(batch)
            if watermark is None
            else sum(1 for m in batch if (getattr(m, "id", 0) or 0) > watermark)
        )
        self.log(
            f"[{account}] 回扫 @{bot} 私聊：扫描 {len(batch)} 条"
            + (f"（新 {new_n} 条）" if watermark is not None else "（首次建基线）")
        )
        newest = getattr(batch[0], "id", None) if batch else None
        if newest is not None:
            self._state.set_win_watermark(account, bot, newest)
            # 立即落盘：处理中奖消息时会顺带 save 旧水位线
            self._state.save()

    async def _fetch_newer_bot_messages(
        self, client: Any, bot: str, watermark: int, min_count: int = 0
    ) -> List[Any]:
        """拉取 bot 私聊中比水位线新的消息（返回结果从新到旧）。

        get_chat_history 只能从新到旧翻页：逐页向后翻，遇到不新于水位线
        的消息且累计扫描量已达 min_count 时停。min_count 为本轮扫描量
        下限（即回扫条数 win_sweep_limit）：水位线后新消息不足下限时
        越过水位线继续向更旧消息补扫，旧消息靠状态去重不会重复提醒；
        最多翻 WIN_SWEEP_PAGE_MAX 页兜底（防水位线异常时无限翻页）。
        """
        batch: List[Any] = []
        max_id = 0
        reached = False
        for _ in range(WIN_SWEEP_PAGE_MAX):
            page: List[Any] = []
            async for message in client.get_chat_history(
                bot, max_id=max_id, limit=WIN_SWEEP_PAGE
            ):
                page.append(message)
            if not page:
                break
            reached, stop = self._absorb_history_page(
                batch, page, watermark, min_count, reached
            )
            if stop:
                break
            # max_id 为闭区间（含 max_id 本身）；下一页取 id 严格小于本页最旧消息。
            oldest_id = getattr(page[-1], "id", 0) or 0
            if oldest_id <= 1:
                break
            max_id = oldest_id - 1
        return batch

    @staticmethod
    def _absorb_history_page(
        batch: List[Any],
        page: List[Any],
        watermark: int,
        min_count: int,
        reached: bool,
    ) -> Tuple[bool, bool]:
        """吸收一页历史消息进 batch。返回 (reached, stop)。

        reached：本页是否碰到不新于水位线的消息；stop：累计扫描量已达
        min_count 下限，应停止翻页。
        """
        for message in page:
            mid = getattr(message, "id", None)
            if not reached and mid is not None and mid <= watermark:
                reached = True
                if len(batch) >= min_count:
                    break
            batch.append(message)
        return reached, reached and len(batch) >= min_count

    async def _resolve_join_target_type(
        self, client: Any, target: str, account: str = ""
    ) -> Tuple[Optional[str], bool]:
        """识别加入目标的聊天类型名（GROUP/SUPERGROUP/CHANNEL/USER/BOT）。

        返回（类型名, 是否临时失败）。只有「确认失效」（用户名不存在等）
        才写入缓存并把类型名置 None；网络超时、Transport flood、FLOOD_WAIT
        等临时异常返回 (None, True) 且不缓存——否则一次抖动就会把有效频道
        在整个任务里判死（日志表现为同一目标其他账号能正常加入、该账号却
        连续报「无法解析或已失效」）。缓存按账号隔离：私有频道对已加入账号
        可解析、对未加入账号不可解析，共用缓存会互相污染。
        """
        key = self._resolve_key(account, target)
        if key in self._join_target_types:
            until = self._resolve_cache_until.get(key)
            if until is None or until > time.time():
                return self._join_target_types[key], False
            # 持久化缓存已过期：移除后重新解析
            self._join_target_types.pop(key, None)
            self._resolve_cache_until.pop(key, None)
        await self._maybe_cluster_cooldown()
        if self._cluster_cooling():
            # 整批风控冷却期间不再发起任何解析请求（解析限流是本轮最主要的
            # 罚点），按临时失败跳过，冷却结束后下一轮扫描自动重试
            return None, True
        if account and self._resolve_suspended(account):
            # 账号处于解析限流/强制限流期间不再逐个目标发起解析，
            # 直接按临时失败跳过
            return None, True
        if self._resolve_cooling(account, target):
            # 该目标刚解析失败过：冷却期内不再重复请求，避免坏目标反复消耗配额
            return None, True
        try:
            # 解析目标同样计入账号级最小间隔：一条消息可能挂多个目标，
            # 多账号在同一秒解析同一批目标最容易触发 420 解析限流
            await self._pace_resolve(account)
            chat_info = await client.get_chat(target)
            type_name = getattr(getattr(chat_info, "type", None), "name", "") or None
        except Exception as exc:
            msg = str(exc).upper()
            if account and self._is_peer_flood(exc):
                # 解析用户名被 PEER_FLOOD 拦截：账号级强制限流，写账户页并
                # 停止本轮加入/参与，避免继续逐个目标白刷请求
                self._block_peer_flood(account, f"解析目标 {target}")
                return None, True
            flood_wait = self._flood_seconds(exc)
            if account and (flood_wait > 0 or _is_transport_flood(exc)):
                # 解析类调用被限流：暂停该账号所有目标解析，避免逐个目标
                # 白白消耗请求、持续刷「解析目标失败」并延长限流
                self._pause_resolve(account, flood_wait or 60, target)
                return None, True
            permanent = _is_username_resolve_error(exc) or any(
                code in msg
                for code in (
                    "PEER_ID_INVALID",
                    "CHANNEL_INVALID",
                    "CHAT_INVALID",
                    "USER_NOT_FOUND",
                )
            )
            if not permanent:
                # 临时失败（网络/超时等）：该目标冷却一段时间再试，
                # 避免每轮扫描都对同一个坏目标重复发起解析
                self._note_resolve_failure(key)
                return None, True
            type_name = None
        self._join_target_types[key] = type_name
        self._resolve_fail_streak.pop(key, None)
        await self._note_resolve_cached(key, type_name)
        return type_name, False

    def _resolve_suspended(self, account: str) -> bool:
        """该账号是否应暂停目标解析（PEER_FLOOD 或 420 解析限流）。"""
        return account in self._peer_flood_accounts or self._resolve_flood_paused(
            account
        )

    def _resolve_flood_paused(self, account: str) -> bool:
        """账号是否处于解析限流暂停期；到期自动解除。"""
        until = self._resolve_flood_until.get(account)
        if until is None:
            return False
        if time.monotonic() >= until:
            self._resolve_flood_until.pop(account, None)
            return False
        return True

    def _pause_resolve(self, account: str, wait: int, target: str = "") -> None:
        """解析目标命中限流：暂停该账号的目标解析并同步到账户页。"""
        wait = max(1, int(wait)) + self.join_flood_buffer
        self._resolve_flood_until[account] = time.monotonic() + wait
        if self._state is not None:
            # 落盘账号限流，账户页才能显示「限流中」而不是「正常」
            self._state.set_account_limit(
                account,
                "flood_wait",
                time.time() + wait,
                f"解析目标 {target}" if target else "解析目标",
            )
        resume = datetime.now() + timedelta(seconds=wait)
        self.log(
            f"[{account}] 解析目标触发 Telegram 限流（需等待 {wait} 秒），"
            f"暂停该账号目标解析至 {resume:%H:%M:%S}"
        )

    def _restore_account_limits(self) -> None:
        """把账户页里仍未到期的账号限流回填到本次运行的内存暂停表。

        限流记录是跨进程落盘的（账户页展示用），但运行时暂停表只在内存中；
        启动时不回填的话，新任务会继续解析/加入被限流的账号，Telegram 会把
        等待时间越罚越长（几十分钟 → 数小时）。
        """
        if self._state is None:
            return
        try:
            limits = self._state.active_account_limits()
        except Exception:
            # 限流状态读取失败不应阻塞任务启动，按无历史限流处理
            logger.debug("读取账号限流状态失败", exc_info=True)
            return
        if not limits:
            return
        now = time.time()
        mono = time.monotonic()
        labels: Dict[str, List[str]] = {}
        for account, items in limits.items():
            for item in items:
                remaining = float(item.get("until") or 0.0) - now
                if remaining <= 0:
                    continue
                kind = str(item.get("kind") or "")
                note = str(item.get("note") or "")
                until = mono + remaining
                if kind == "peer_flood":
                    self._peer_flood_accounts.add(account)
                    label = "强制限流"
                elif kind == "flood_wait" and note.startswith("解析目标"):
                    self._resolve_flood_until[account] = max(
                        self._resolve_flood_until.get(account, 0.0), until
                    )
                    label = "解析目标"
                elif kind == "join_flood":
                    if note.startswith("邀请链接"):
                        self._invite_suspended[account] = max(
                            self._invite_suspended.get(account, 0.0), until
                        )
                        label = "邀请链接加入"
                    else:
                        self._join_suspended[account] = max(
                            self._join_suspended.get(account, 0.0), until
                        )
                        label = "加入"
                else:
                    # 登录/扫描/退频道等其它限流不影响本轮抽奖操作
                    continue
                labels.setdefault(account, []).append(label)
        if labels:
            detail = "、".join(
                f"{acc}[{'/'.join(dict.fromkeys(parts))}]"
                for acc, parts in labels.items()
            )
            self.log(f"沿用账号页未到期的限流状态：{detail}，到期前跳过对应操作")

    def _cluster_cooling(self) -> bool:
        """整批限流全局冷却是否生效（到期自动解除）。"""
        until = self._cluster_cooldown_until
        if until <= 0.0:
            return False
        if time.monotonic() >= until:
            self._cluster_cooldown_until = 0.0
            return False
        return True

    @staticmethod
    def _fmt_resume(seconds: float) -> str:
        """把「还要等多少秒」格式化成可读的恢复时刻（HH:MM）。"""
        return f"{(datetime.now() + timedelta(seconds=max(0.0, seconds))):%H:%M}"

    async def _maybe_cluster_cooldown(self) -> None:
        """多账号短时间内相继被限流时判定为整批风控，全局冷却加入/解析。

        限流记录落盘在 account_limits（跨进程共享），同一 workdir 下并行
        运行的其它账号任务会在下次检查时同步冷却，不会一个接一个撞墙。
        """
        if self._state is None:
            return
        now = time.monotonic()
        if now - self._cluster_check_at < CLUSTER_FLOOD_CHECK_INTERVAL:
            return
        self._cluster_check_at = now
        try:
            accounts = await asyncio.to_thread(
                self._state.recent_flood_accounts, CLUSTER_FLOOD_WINDOW
            )
        except Exception:
            logger.debug("读取近期限流账号失败", exc_info=True)
            return
        if len(accounts) < CLUSTER_FLOOD_ACCOUNT_LIMIT:
            return
        if now < self._cluster_cooldown_until:
            return
        self._cluster_cooldown_until = now + CLUSTER_FLOOD_COOLDOWN
        self.log(
            f"最近 {CLUSTER_FLOOD_WINDOW // 60} 分钟内有 {len(accounts)} 个账号被 "
            f"Telegram 限流（{'、'.join(sorted(accounts))}），判定为整批/共享出口"
            f"风控：暂停自动加入与目标解析至 "
            f"{self._fmt_resume(CLUSTER_FLOOD_COOLDOWN)}，到期自动恢复"
        )

    def _join_block_reason(self, account: str) -> str:
        """当前阻断自动加入的具体原因（空串＝未被阻断，用于日志如实说明）。"""
        now = time.monotonic()
        if self._cluster_cooling():
            return (
                "整批限流全局冷却中"
                f"（{self._fmt_resume(self._cluster_cooldown_until - now)} 恢复）"
            )
        if account in self._peer_flood_accounts:
            return "PEER_FLOOD 强制限流（建议停用 24 小时以上）"
        if self._resolve_suspended(account):
            until = self._resolve_flood_until.get(account)
            left = (until - now) if until is not None else 0.0
            return f"解析目标被限流暂停中（{self._fmt_resume(left)} 恢复）"
        until = self._join_suspended.get(account)
        if until is not None and now < until:
            return f"本账号加入被限流暂停中（{self._fmt_resume(until - now)} 恢复）"
        # 滚动配额只在任务显式配置上限时才计算（默认 0=不限制，避免每次读库）
        if self.join_hourly_cap > 0 or self.join_daily_cap > 0:
            events = self._account_join_events(account)
            wall = time.time()
            hourly = sum(1 for t in events if t > wall - 3600)
            daily = sum(1 for t in events if t > wall - 86400)
            if self.join_hourly_cap > 0 and hourly >= self.join_hourly_cap:
                return f"最近 1 小时加入已达上限（{hourly}/{self.join_hourly_cap}）"
            if self.join_daily_cap > 0 and daily >= self.join_daily_cap:
                return f"最近 24 小时加入已达上限（{daily}/{self.join_daily_cap}）"
        return ""

    def _join_capability_block(
        self, account: str, bot_username: str, source_message: Any
    ) -> str:
        """参与前预判：账号完全无法加入时，跳过明确要求先加入的抽奖。

        解析目标/加入被限流或处于整批冷却期间，这类抽奖必然走成
        「发 start → bot 回加入清单 → 自动加入未完成」，白烧一次 start
        并继续放大风控；直接跳过，恢复后下一轮扫描自动重试。
        """
        if source_message is None:
            return ""
        reason = self._join_block_reason(account)
        if not reason:
            return ""
        targets = [
            t
            for t in extract_channel_targets(source_message)
            if str(t).lower().lstrip("@") != bot_username.lower()
        ]
        return reason if targets else ""

    def _chat_title(self, message: Any) -> str:
        chat = getattr(message, "chat", None)
        if self.source_type == "bot":
            username = getattr(chat, "username", None) or self.bot_username
            if username:
                return f"@{username}"
        return str(getattr(chat, "title", "") or getattr(chat, "id", "") or "")

    async def _process_message(
        self,
        account: str,
        client: Any,
        message: Any,
        skip_keywords: bool = False,
        log_skips: bool = False,
    ) -> Optional[str]:
        """处理单条消息。返回 "joined"（本次有参与）/"expired"（已开奖跳过）/None。

        skip_keywords=True 时跳过关键词过滤（用于群组置顶消息：不受关键词影响）。
        log_skips=True 时逐条打印跳过原因（用于置顶消息排查，历史扫描仍静默）；
        例外：已开奖跳过始终记录诊断日志（带解析出的开奖时间），用于排查
        「连续已开奖止损」是否漏扫未开奖旧帖。
        """
        if self._stop is not None and self._stop.is_set():
            return None
        tag = self._message_log_tag(message, skip_keywords)
        # 开奖结果公告（抽奖已结束）：链接/按钮提取前直接过滤，置顶路径同样生效
        if message_is_draw_announce(message):
            if log_skips:
                self.log(f"[{account}] {tag} 开奖结果公告，跳过")
            return None
        # 抽奖贴跳过关键字：帖文命中任一关键字即不参与（置顶路径同样生效）
        text = _message_text(message) or ""
        if any(kw in text for kw in self.post_skip_keywords):
            self.log(f"[{account}] {tag} 命中跳过关键字，跳过")
            return None
        # 抽奖消息过滤文本（全局设置）：正文包含即整条跳过（置顶路径同样生效）
        if any(ft in text for ft in self.post_filter_texts):
            self.log(f"[{account}] {tag} 命中过滤文本，跳过")
            return None
        # 双向账号跳过关键字（全局设置）：仅对标记为「双向」的账号生效
        if account in self.two_way_accounts and any(
            kw in text for kw in self.two_way_skip_keywords
        ):
            self.log(f"[{account}] {tag} 命中双向账号跳过关键字，跳过")
            return None
        links = self._candidate_bot_links(message)
        if not links:
            await self._handle_missing_bot_links(
                account, client, message, tag, skip_keywords, log_skips
            )
            return None
        return await self._process_giveaway_links(
            account, client, message, tag, links, skip_keywords, log_skips
        )

    async def _process_giveaway_links(
        self,
        account: str,
        client: Any,
        message: Any,
        tag: str,
        links: list,
        skip_keywords: bool,
        log_skips: bool,
    ) -> Optional[str]:
        """消息含抽奖链接时的过滤与参与流程。返回 "joined"/"expired"/None。"""
        if self.source_type == "bot":
            # 机器人私聊的「已达标」消息已完成口令/发言/地区任务，
            # 只按关键词与开奖时间过滤，不再套用频道帖的参与条件检查
            if not skip_keywords and not message_matches_keywords(
                message, self.keywords
            ):
                return None
        elif self._message_filtered_out(
            account, message, tag, skip_keywords, log_skips
        ):
            return None
        channel = self._chat_title(message)
        title = _giveaway_title(message)
        expired = self._expired_draw_status(account, message, tag)
        if expired is not None:
            return expired
        # 原帖带「发言数大于 N 条」即建任务提醒（不等参与成功）：参与成功
        # 才提醒会漏掉弹窗成功/无确认按钮/已参与过等不读回复清单的路径
        self._emit_source_speech_tasks(account, message, links)
        if self._join_cap_reached(account):
            return None
        # 先过滤出可参与的链接（未参与过/未冷却/未熔断），全部不可参与时
        # 连「命中」日志也静默，避免熔断或历史去重期间刷屏
        actionable = self._filter_actionable_links(account, links)
        if not actionable:
            if log_skips:
                self.log(
                    f"[{account}] {tag} 命中 {len(links)} 个链接但均不可参与"
                    "（已参与过/已结束/限流熔断），跳过"
                )
            return None
        participated = await self._participate_actionable_links(
            account, client, message, channel, title, actionable
        )
        return "joined" if participated else None

    def _message_log_tag(self, message: Any, skip_keywords: bool) -> str:
        text = " ".join((_message_text(message) or "").split())
        mid = getattr(message, "id", None)
        # 置顶路径标「置顶消息」，历史扫描标「消息」，便于区分日志来源
        return (
            ("置顶消息 " if skip_keywords else "消息 ")
            + (str(mid) if mid is not None else "?")
            + (
                f"「{text[:30]}…」"
                if len(text) > 30
                else (f"「{text}」" if text else "")
            )
        )

    def _candidate_bot_links(self, message: Any) -> list:
        links = extract_bot_links(message)
        # 黑名单 bot 的链接不作为抽奖链接（整条消息无可用链接时直接跳过）
        links = [ln for ln in links if not bot_is_blocked(ln[0])]
        if self.source_type == "bot":
            # 机器人私聊来源：只参与当前机器人自己的抽奖入口，
            # 避免误点消息里夹带的其他推广 bot 链接
            target = self.bot_username.lower()
            links = [ln for ln in links if ln[0].lower() == target]
        return links

    async def _handle_missing_bot_links(
        self,
        account: str,
        client: Any,
        message: Any,
        tag: str,
        skip_keywords: bool,
        log_skips: bool,
    ) -> None:
        if skip_keywords:
            # 群组置顶的「按钮型」抽奖：帖内无可 start 的 bot 链接
            # （或仅剩黑名单推广链接），但帖上带「参与抽奖」按钮，
            # 直接点击源帖按钮完成参与。这里不再笼统打「跳过」：
            # 由按钮流程按实际结果输出（参与成功/参与失败/已处理/无按钮）
            self._emit_source_speech_tasks(account, message, [])
            await self._participate_via_source_button(
                account, client, message, tag, log_skips
            )
            return
        if log_skips:
            self.log(f"[{account}] {tag} 无可用抽奖 bot 链接，跳过")
        if self.source_type == "bot":
            # 机器人私聊的「按钮型」抽奖（按钮为 callback，无 start 链接）：
            # 与历史帖同一口径，先过关键词与开奖时间，再点击参与按钮
            if not message_matches_keywords(message, self.keywords):
                return
            if self._expired_draw_status(account, message, tag) is not None:
                return
            self._emit_source_speech_tasks(account, message, [])
            await self._participate_via_source_button(
                account, client, message, tag, log_skips
            )

    def _message_filtered_out(
        self,
        account: str,
        message: Any,
        tag: str,
        skip_keywords: bool,
        log_skips: bool,
    ) -> bool:
        if not skip_keywords and not message_matches_keywords(message, self.keywords):
            # 消息含 bot 链接但关键词未命中：静默跳过（日志逐条刷屏，不再打印）
            return True
        # 归属地限制过滤：仅参与无地区限制或含白名单地区的抽奖（对群组置顶同样生效）
        if not message_region_allowed(message):
            if log_skips:
                self.log(f"[{account}] {tag} 含地区限制，跳过")
            return True
        # 必须设置用户名：账号没有 @用户名时点多少次都进不去，提前跳过。
        # 用户名未知（连接时 get_me 超时）时不跳过，避免误杀
        if message_requires_username(message):
            username = self._account_usernames.get(account)
            if username is not None and not username:
                if log_skips:
                    self.log(f"[{account}] {tag} 要求设置用户名，该账号未设置，跳过")
                return True
        # 需扣除积分：自动参与不应消耗账号积分
        if message_requires_score(message):
            if log_skips:
                self.log(f"[{account}] {tag} 需消耗积分，跳过")
            return True
        # 发言数要求/口令要求 + 双向账户：无法达标，自动跳过（对群组置顶同样生效）
        if account in self.two_way_accounts and (
            message_requires_speech(message) or message_requires_password(message)
        ):
            if log_skips:
                self.log(f"[{account}] {tag} 需发言数/口令，双向账户无法达标，跳过")
            return True
        return False

    def _expired_draw_status(
        self, account: str, message: Any, tag: str
    ) -> Optional[str]:
        # 开奖日期早于当前时间：自动跳过（始终带诊断日志，见下方注释）
        draw_dt = parse_draw_date(_message_text(message))
        if draw_dt is not None and draw_dt < datetime.now():
            # 已开奖跳过始终记录（不收 log_skips 门控）：排查止损漏扫问题
            self.log(
                f"[{account}] {tag} 开奖时间已过"
                f"（{draw_dt.strftime('%Y-%m-%d %H:%M')}），跳过"
            )
            # 该帖曾推送过「发言数大于 N 条」提醒：抽奖已开奖，提醒作废，
            # 通知消息中心清理（按标题快照匹配，不影响其他抽奖的提醒）。
            # title 用展示标题（旧提醒只有该字段），match 用原帖首段快照
            # （新提醒额外记录，标题行缺失时也能匹配）。
            if extract_speech_tasks(message):
                match = _giveaway_title(message)
                self._emit(
                    {
                        "type": "giveaway_ended",
                        "account": account,
                        "title": extract_giveaway_title(message) or match,
                        "match": match,
                    }
                )
            return "expired"
        return None

    def _join_cap_reached(self, account: str) -> bool:
        # 参与条数上限（None = 不限），达到后本轮不再参与
        if self.max_joins is not None and self.joined >= self.max_joins:
            cap_key = ("cap", account)
            if cap_key not in self._skip_logged:
                self._skip_logged.add(cap_key)
                self.log(
                    f"[{account}] 已达参与上限 {self.max_joins} 个，后续命中不再参与"
                )
            return True
        return False

    def _filter_actionable_links(self, account: str, links: list) -> list:
        actionable: list = []
        for username, param in links:
            if self._stop is not None and self._stop.is_set():
                break
            if self.max_joins is not None and self.joined >= self.max_joins:
                break
            if not self._link_is_actionable(account, username, param):
                continue
            actionable.append((username, param))
        return actionable

    def _link_is_actionable(self, account: str, username: str, param: str) -> bool:
        if self._state is not None and self._state.is_ended(account, username, param):
            return False  # bot 曾回复「已结束」＝终态，静默跳过
        if self._participated_before(account, username, param):
            return False  # 已参与过且未忽略历史，静默跳过
        if self._state is not None and self._state.is_blocked(account, username, param):
            return False
        if self._flood_key(account, username) in self._flood_bots:
            return False
        if account in self._peer_flood_accounts:
            return False  # 账号已被 PEER_FLOOD 熔断，本轮不再参与任何抽奖
        if self._flood_paused(account, username):
            return False  # 该 bot 仍在限流暂停期内，等恢复后下一轮再试
        if self._entry_card_paused(account, username, param):
            # 该抽奖已连续多次停在入口卡片（参与条件疑似永久不满足），
            # 冷却期内不再发 start，避免每轮白烧一次点击
            return False
        if self._entry_card_bot_paused(account, username):
            # 该 bot 多个不同抽奖都只回入口卡片（报名入口整体不可用），
            # 冷却期内跳过该 bot 的所有抽奖
            return False
        if self._flood_key(account, username) in self._ended_bots:
            return False  # 已结束回复熔断的 bot，静默跳过
        return True

    async def _participate_actionable_links(
        self,
        account: str,
        client: Any,
        message: Any,
        channel: str,
        title: str,
        actionable: list,
    ) -> int:
        # 命中多少个抽奖入口一目了然
        self.log(
            f"[{account}] 命中 {len(actionable)} 个抽奖链接："
            + "、".join(f"@{u}" for u, _ in actionable)
        )
        participated = 0
        for username, param in actionable:
            # 名额上限在此快速检查；同步预留与失败归还在 _participate 内完成
            if self.max_joins is not None and self.joined >= self.max_joins:
                break
            before = self.joined
            await self._participate(
                account,
                client,
                username,
                param,
                channel,
                title,
                # 机器人私聊消息本身就是参与入口（按钮即本次 start 参数），
                # 不把它当作「参与条件帖」再做加入/重发跟进
                source_message=None if self.source_type == "bot" else message,
            )
            if self.joined > before:
                participated += 1
        return participated

    async def _is_bot(self, account: str, client: Any, username: str) -> Optional[bool]:
        """判断链接目标是否为机器人；返回三态便于区分失败原因。

        get_users 在限流/网络超时时会抛错。此前把任何异常都当成「不是机器人」
        并写入 _bot_cache，导致该账号本轮任务内永久跳过这条链接（日志反复出现
        「跳过非机器人链接 @Lottery_2_bot」）。这里区分异常类型：
        解析成功 → True/False 并缓存；用户名无效/不存在 → 缓存 False；
        其余临时异常（限流/超时/网络抖动）→ 返回 None（不缓存，仅本次跳过）。
        """
        cache_key = f"{account}|{username.lower()}"
        cached = self._bot_cache.get(cache_key)
        if cached is not None:
            return cached
        if self._resolve_suspended(account):
            # 账号解析限流/强制限流期间不再发 get_users，避免罚时越滚越长；
            # 返回 None 表示本次跳过、不写缓存，恢复后下一轮自动重试
            return None
        try:
            # 通过 get_users 拿到 is_bot 标记（不同层的 InputPeer 标记不统一）
            await self._pace_resolve(account)
            users = await client.get_users(username)
        except Exception as exc:
            if _is_username_resolve_error(exc):
                self._bot_cache[cache_key] = False
                return False
            logger.debug(
                "[%s] 解析 @%s 是否为机器人失败（不缓存，稍后重试）：%s",
                account,
                username,
                exc,
            )
            return None
        is_bot = bool(getattr(users, "is_bot", False))
        self._bot_cache[cache_key] = is_bot
        return is_bot

    @staticmethod
    def _flood_key(account: str, username: str) -> str:
        return f"{account}|{username.lower()}"

    @staticmethod
    def _is_peer_flood(exc: Exception) -> bool:
        """PEER_FLOOD 为不可重试的账号级强制限流（没有 wait 秒数）。"""
        return "PEER_FLOOD" in str(exc).upper()

    @staticmethod
    def _is_channels_too_much(exc: Exception) -> bool:
        """账号已加入的频道/群组数达到 Telegram 上限（CHANNELS_TOO_MUCH）。"""
        return "CHANNELS_TOO_MUCH" in str(exc).upper()

    @staticmethod
    def _is_unreachable_target_error(exc: Exception) -> bool:
        """目标群组不可访问且本任务内重试无意义。

        CHANNEL_PRIVATE 表示账号未加入/已被踢出/链接已失效，
        CHANNEL_INVALID 表示目标已不存在；两者重试都不会成功，
        继续每轮尝试只会白白消耗请求额度并触发限流，直接跳过。
        """
        msg = str(exc).upper()
        return "CHANNEL_PRIVATE" in msg or "CHANNEL_INVALID" in msg

    @staticmethod
    def _is_guard_bot_join_error(exc: Exception) -> bool:
        """加入是否被「守卫机器人网页确认」拦截（kurigram 层不匹配 bug）。

        kurigram 2.2.26 的 ChatJoinResult._parse 仍读 result.webview，而生成
        类型 ChatInviteJoinResultWebView 的字段是 bot_id/query_id/users，于是
        抛 ``'ChatInviteJoinResultWebView' object has no attribute 'webview'``。
        语义上该群/频道必须经守卫机器人 Web App 确认，纯 MTProto 无法自动
        加入，重试也不会成功；单独识别可避免误报成普通「加入失败」。
        """
        text = str(exc)
        return "ChatInviteJoinResultWebView" in text and "webview" in text

    @staticmethod
    def _is_network_timeout(exc: Exception) -> bool:
        """判断异常是否为网络临时异常（超时/连接断开/代理僵死等）。

        网络异常是瞬时的，账号/频道本身没有问题，应该允许下次重试，
        不应记入持久化的「加入失败」提醒或消耗 _join_cache 尝试机会。
        目前 GiveawayEngine 的 _TimeoutClient 会把 asyncio.TimeoutError
        包装成 RuntimeError，消息含「网络请求 … 超时」「网络异常」关键字；
        同时识别原生 TimeoutError / ConnectionError 作为兜底。
        """
        msg = str(exc)
        if "网络请求" in msg and "超时" in msg:
            return True
        if "网络异常" in msg:
            return True
        if isinstance(exc, (asyncio.TimeoutError, ConnectionError, OSError)):
            return True
        return False

    def _note_channels_full(
        self, account: str, exc: Exception, where: str = ""
    ) -> bool:
        """识别账号频道/群组已满：每账号本轮只回报一次，交由 WebUI 自动退频道。"""
        if not self._is_channels_too_much(exc):
            return False
        if account not in self._channels_full_notified:
            self._channels_full_notified.add(account)
            detail = f"（{where}）" if where else ""
            self.log(
                f"[{account}] 已加入的频道/群组达到 Telegram 上限，无法继续加入{detail}"
            )
            self._emit(
                {
                    "type": "channels_full",
                    "account": account,
                    "detail": where,
                    "error": str(exc)[:120],
                    "session_dir": str(self.session_dir or "."),
                }
            )
        return True

    def _block_peer_flood(self, account: str, detail: str = "") -> None:
        """PEER_FLOOD 熔断：本轮运行停止该账号的一切加入与参与。"""
        if account in self._peer_flood_accounts:
            return
        self._peer_flood_accounts.add(account)
        if self._state is not None:
            # PEER_FLOOD 没有官方解封时间，按建议的 24 小时记录，供账户页展示
            self._state.set_account_limit(
                account,
                "peer_flood",
                time.time() + 24 * 3600,
                "强制限流，建议停用 24 小时以上",
            )
        where = f"（{detail}）" if detail else ""
        self.log(
            f"[{account}] 触发 Telegram 强制限流 PEER_FLOOD{where}："
            "本账号本轮运行停止加入与参与，建议至少停用 24 小时后再试"
        )

    def _log_once(self, key: str, message: str) -> None:
        """同一原因只提示一次，避免每轮扫描重复刷日志。"""
        if key in self._skip_logged:
            return
        self._skip_logged.add(key)
        self.log(message)

    async def _pace_resolve(self, account: str) -> None:
        """解析类调用（get_users/get_chat 等）的账号级节流。

        三层保护：
        1. 任务配置的随机最小间隔（resolve_pace_range）；
        2. 单账号每分钟解析上限（全局设置）：把随机间隔抬到 60/上限，
           长时间扫描时从源头平滑降速（默认 12 次/分钟 ≈ 每 5 秒一次）；
        3. 滚动窗口兜底：窗口已满时等到最早的解析滑出窗口再继续。
        """
        lo, hi = self.resolve_pace_range
        if hi <= 0:
            return
        cap = self.resolve_per_minute
        min_gap = 60.0 / cap if cap > 0 else 0.0
        interval = max(random.uniform(lo, max(lo, hi)), min_gap)
        now = time.monotonic()
        gap = 0.0
        last = self._last_resolve_at.get(account)
        if last is not None:
            gap = interval - (now - last)
        if cap > 0:
            cutoff = now - 60.0
            events = [t for t in self._resolve_events.get(account, []) if t >= cutoff]
            self._resolve_events[account] = events
            if len(events) >= cap:
                # 窗口已满：等最早一次解析过期，继续发起只会延长限流罚时
                gap = max(gap, events[0] + 60.0 - now)
        if gap > 0:
            await self._sleep_paced(gap)
        self._last_resolve_at[account] = time.monotonic()
        self._resolve_events.setdefault(account, []).append(
            self._last_resolve_at[account]
        )

    async def _sleep_paced(self, seconds: float) -> None:
        """分批等待节流空隙：停止任务时立即返回，避免收尾被最长 60 秒拖住。"""
        deadline = time.monotonic() + seconds
        while not self._stopping:
            left = deadline - time.monotonic()
            if left <= 0:
                return
            await asyncio.sleep(min(left, 5.0))

    @staticmethod
    def _resolve_key(account: str, target: str) -> str:
        """解析缓存键：按账号隔离（私有频道对未加入账号不可解析）。"""
        text = str(target or "").lower()
        return f"{account}|{text}" if account else text

    def _note_resolve_failure(self, key: str) -> None:
        """解析临时失败：连续失败达到 2 次才冷却，单次抖动仍下一轮重试。"""
        streak = self._resolve_fail_streak.get(key, 0) + 1
        self._resolve_fail_streak[key] = streak
        if streak >= 2:
            self._resolve_fail_until[key] = time.monotonic() + RESOLVE_FAIL_COOLDOWN

    def _resolve_cooling(self, account: str, target: str) -> bool:
        """该账号对该目标是否仍在解析失败冷却期内（到期自动解除）。"""
        key = self._resolve_key(account, target)
        until = self._resolve_fail_until.get(key)
        if until is None:
            return False
        if time.monotonic() >= until:
            self._resolve_fail_until.pop(key, None)
            return False
        return True

    def _resolve_cache_file(self) -> Optional[Path]:
        """解析缓存的落盘路径（workdir 下）；没有状态存储时不做持久化。"""
        if self._state is None:
            return None
        return self._state.path.parent / RESOLVE_CACHE_FILE

    def _load_resolve_cache(self) -> None:
        """启动时载入解析缓存：7 天有效，避免每次重跑都重新解析同一批目标。"""
        self._join_target_types.clear()
        self._resolve_cache_until.clear()
        path = self._resolve_cache_file()
        if path is None:
            return
        now = time.time()
        try:
            if not path.is_file():
                return
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            logger.debug("读取解析缓存失败，按空缓存启动", exc_info=True)
            return
        entries = raw.get("entries") if isinstance(raw, dict) else None
        if not isinstance(entries, dict):
            return
        loaded = 0
        for key, item in entries.items():
            if not isinstance(item, dict):
                continue
            try:
                until = float(item.get("until") or 0)
            except (TypeError, ValueError):
                continue
            if until <= now:
                continue
            kind = item.get("type")
            self._join_target_types[str(key)] = None if kind is None else str(kind)
            self._resolve_cache_until[str(key)] = until
            loaded += 1
        if loaded:
            logger.debug("载入解析缓存 %d 条（7 天内有效）", loaded)

    async def _note_resolve_cached(self, key: str, type_name: Optional[str]) -> None:
        """记录一次成功解析，攒够 10 条落盘一次。

        只持久化「解析成功」的目标：确认失效（None）可能是尚未加入的私有
        频道，跨任务持久化会把本可加入的目标判死一整天，仅在本次运行内缓存。
        """
        if self._state is None or type_name is None:
            return
        self._resolve_cache_until[key] = time.time() + RESOLVE_CACHE_TTL
        self._resolve_cache_dirty += 1
        if self._resolve_cache_dirty >= 10:
            await self._flush_resolve_cache()

    async def _flush_resolve_cache(self) -> None:
        """把本轮解析结果落盘；快照在事件循环内取，磁盘读写放到线程池。"""
        if self._state is None:
            return
        now = time.time()
        snapshot = {
            key: (self._join_target_types.get(key), until)
            for key, until in list(self._resolve_cache_until.items())
            if until > now
        }
        self._resolve_cache_dirty = 0
        await asyncio.to_thread(self._write_resolve_cache, snapshot)

    def _write_resolve_cache(
        self, snapshot: Dict[str, Tuple[Optional[str], float]]
    ) -> None:
        """与磁盘现有条目合并后写回：多账号进程共用同一文件，不能互相覆盖。"""
        path = self._resolve_cache_file()
        if path is None:
            return
        now = time.time()
        entries: Dict[str, dict] = {}
        try:
            with file_lock(path):
                if path.is_file():
                    try:
                        raw = json.loads(path.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        logger.debug("解析缓存文件损坏，重新写入", exc_info=True)
                        raw = {}
                    disk = raw.get("entries") if isinstance(raw, dict) else None
                    if isinstance(disk, dict):
                        for key, item in disk.items():
                            if not isinstance(item, dict):
                                continue
                            try:
                                until = float(item.get("until") or 0)
                            except (TypeError, ValueError):
                                continue
                            if until > now:
                                entries[str(key)] = item
                for key, (kind, until) in snapshot.items():
                    entries[key] = {"type": kind, "until": until}
                atomic_write_json(path, {"entries": entries})
        except (OSError, ValueError):
            logger.debug("写入解析缓存失败（不影响任务）", exc_info=True)

    def _account_join_events(self, account: str) -> List[float]:
        """该账号滚动窗口内的加入时间，优先读持久化状态（跨重启生效）。"""
        if self._state is not None:
            return self._state.join_events(account)
        cutoff = time.time() - JOIN_LOG_WINDOW
        kept = [t for t in self._join_events.get(account, []) if t >= cutoff]
        self._join_events[account] = kept
        return kept

    def _note_join_attempt(self, account: str) -> None:
        """记录一次加入尝试（失败也计入配额：Telegram 按请求次数限流）。"""
        if self._state is not None:
            self._state.add_join_event(account)
            self._state.save()
        else:
            self._join_events.setdefault(account, []).append(time.time())

    @staticmethod
    def _is_invite_target(target: Any) -> bool:
        """私有邀请链接（t.me/+hash、joinchat、http(s)://）目标。"""
        text = str(target or "").strip().lower()
        return text.startswith(("http://", "https://")) or "joinchat" in text

    def _suspend_joins(self, account: str, wait: int, target: Any = "") -> None:
        """加入触发 FLOOD_WAIT：只暂停该账号的加入，其它账号照常。

        私有邀请链接的限流通常只作用于 ImportChatInvite，不波及 @username
        的 JoinChannel，因此单独暂停：期间邀请链接跳过，用户名加入继续。
        """
        pause = max(1, int(wait)) + self.join_flood_buffer
        until = time.monotonic() + pause
        resume_at = datetime.now() + timedelta(seconds=pause)
        if self._state is not None:
            self._state.set_account_limit(
                account,
                "join_flood",
                time.time() + pause,
                f"邀请链接 {target}（@username 加入不受影响）"
                if self._is_invite_target(target)
                else f"加入 {target}",
            )
        if self._is_invite_target(target):
            self._invite_suspended[account] = max(
                self._invite_suspended.get(account, 0.0), until
            )
            self._invite_suspend_logged.discard(account)
            self.log(
                f"[{account}] 邀请链接加入 {target} 触发限流（需等待 {wait} 秒），"
                f"邀请链接暂停至 {resume_at:%H:%M}（@username 加入照常）"
            )
            return
        self._join_suspended[account] = max(
            self._join_suspended.get(account, 0.0), until
        )
        self._join_suspend_logged.discard(account)
        self.log(
            f"[{account}] 加入 {target} 触发限流（需等待 {wait} 秒），"
            f"本账号自动加入暂停至 {resume_at:%H:%M}"
        )

    def _invite_blocked(self, account: str, target: Any) -> bool:
        """该目标是否因邀请链接限流而被挡住（仅影响邀请链接目标）。"""
        if not self._is_invite_target(target):
            return False
        until = self._invite_suspended.get(account)
        if until is None:
            return False
        left = until - time.monotonic()
        if left <= 0:
            self._invite_suspended.pop(account, None)
            return False
        if account not in self._invite_suspend_logged:
            self._invite_suspend_logged.add(account)
            resume_at = datetime.now() + timedelta(seconds=left)
            self.log(
                f"[{account}] 邀请链接加入限流暂停中，恢复时间 "
                f"{resume_at:%H:%M}（期间只跳过邀请链接，@username 照常）"
            )
        return True

    async def _join_ready(self, account: str, target: Any = "") -> bool:
        """加入前统一闸门，返回是否允许本次加入（需要时已按节奏等待）。

        - PEER_FLOOD 账号：直接拒绝
        - FLOOD_WAIT 暂停期内：直接拒绝
        - 滚动 1 小时 / 24 小时配额（0=不限制）：达上限后拒绝
        - 相邻两次加入的最小随机间隔：不足则先 sleep 补齐
        """
        if account in self._peer_flood_accounts:
            return False
        await self._maybe_cluster_cooldown()
        if self._cluster_cooling():
            return False
        if self._invite_blocked(account, target):
            return False
        until = self._join_suspended.get(account)
        if until is not None:
            if time.monotonic() < until:
                return False
            self._join_suspended.pop(account, None)
        events = self._account_join_events(account)
        wall = time.time()
        hourly = sum(1 for t in events if t > wall - 3600)
        daily = sum(1 for t in events if t > wall - 86400)
        if self.join_hourly_cap > 0 and hourly >= self.join_hourly_cap:
            self._log_once(
                f"join_hourly_cap|{account}",
                f"[{account}] 最近 1 小时已加入 {hourly} 个频道/群组"
                f"（上限 {self.join_hourly_cap}），本轮暂停自动加入",
            )
            return False
        if self.join_daily_cap > 0 and daily >= self.join_daily_cap:
            self._log_once(
                f"join_daily_cap|{account}",
                f"[{account}] 最近 24 小时已加入 {daily} 个频道/群组"
                f"（上限 {self.join_daily_cap}），为避免被限流今日不再自动加入",
            )
            return False
        lo, hi = self.join_pace_range
        if hi > 0 and events:
            gap = random.uniform(lo, max(lo, hi)) - (wall - events[-1])
            if gap > 0:
                await asyncio.sleep(gap)
        return True

    def _participated_before(self, account: str, username: str, param: str) -> bool:
        """该链接是否视为「已参与过」需要跳过。

        历史成功记录默认生效（参与过即跳过）；开启 ignore_history
        （忽略历史成功记录）后不再视为已参与，允许重复参与。
        bot 回复「已结束」的终态记录不受该开关影响，由 is_ended 单独判断。
        """
        if self._state is None or self.ignore_history:
            return False
        return self._state.has(account, username, param)

    def _note_ended(self, account: str, username: str) -> None:
        """记录 bot 一次「已结束」回复；累计达上限后本轮运行熔断该 bot。

        与 FLOOD_WAIT 熔断同口径：计数不因参与成功重置，跨轮扫描累计，
        达到 MAX_ENDED_STRIKES 后本运行内不再向该 bot 发 start。
        """
        fkey = self._flood_key(account, username)
        if fkey in self._ended_bots:
            return
        strikes = self._ended_counts.get(fkey, 0) + 1
        self._ended_counts[fkey] = strikes
        if strikes >= MAX_ENDED_STRIKES:
            self._ended_bots.add(fkey)
            self.log(
                f"[{account}] @{username} 已 {strikes} 次回复抽奖已结束，"
                "本轮运行跳过该 bot"
            )

    @staticmethod
    def _flood_seconds(exc: Exception) -> int:
        """从 FLOOD_WAIT 异常中提取需等待秒数；不是限流异常返回 0"""
        value = getattr(exc, "value", None)
        try:
            return int(value)
        except (TypeError, ValueError):
            # 兼容「A wait of 808 seconds is required」这类无 value 的包装异常
            m = re.search(r"wait (?:of )?(\d+) seconds", str(exc), re.IGNORECASE)
            return int(m.group(1)) if m else 0

    def _flood_paused(self, account: str, username: str) -> bool:
        """该账号对该 bot 是否仍在限流暂停期内（到期自动解除）。"""
        fkey = self._flood_key(account, username)
        until = self._flood_until.get(fkey)
        if until is None:
            return False
        if time.monotonic() >= until:
            self._flood_until.pop(fkey, None)
            return False
        return True

    def _click_failed_paused(self, account: str, username: str) -> bool:
        """确认按钮点击失败后的冷却是否仍生效（到期自动解除）。"""
        fkey = self._flood_key(account, username)
        until = self._click_failed_until.get(fkey)
        if until is None:
            return False
        if time.monotonic() >= until:
            self._click_failed_until.pop(fkey, None)
            return False
        return True

    def _entry_card_key(self, account: str, username: str, param: str) -> str:
        """入口卡片熔断键：账号 + bot + start 参数（同一 bot 不同抽奖互不影响）。"""
        return f"{self._flood_key(account, username)}|{param}"

    def _entry_card_paused(self, account: str, username: str, param: str) -> bool:
        """「点击后仍是参与入口卡片」熔断冷却是否生效（到期自动解除并清零计数）。

        冷却到期后再给几次重试机会，避免条件后来满足了却永久跳过。
        """
        key = self._entry_card_key(account, username, param)
        until = self._entry_card_until.get(key)
        if until is None:
            return False
        if time.monotonic() >= until:
            self._entry_card_until.pop(key, None)
            self._entry_card_fails.pop(key, None)
            return False
        return True

    def _note_entry_card_fail(self, account: str, username: str, param: str) -> None:
        """记录一次「点击后仍是参与入口卡片」；连续达到上限后进入冷却。"""
        key = self._entry_card_key(account, username, param)
        if key in self._entry_card_until:
            return  # 已在冷却中
        fails = self._entry_card_fails.get(key, 0) + 1
        self._entry_card_fails[key] = fails
        if fails >= ENTRY_CARD_FAIL_LIMIT:
            self._entry_card_until[key] = time.monotonic() + ENTRY_CARD_COOLDOWN
            self.log(
                f"[{account}] @{username}（{param or '无参数'}）连续 {fails} 次"
                "点击后仍为参与入口卡片（参与条件疑似永久不满足），"
                f"冷却 {ENTRY_CARD_COOLDOWN // 60} 分钟内不再尝试该抽奖"
            )
        self._note_entry_card_bot_fail(account, username, param)

    def _entry_card_bot_key(self, account: str, username: str) -> str:
        """入口卡片 bot 级熔断键：账号 + bot（不区分抽奖参数）。"""
        return self._flood_key(account, username)

    def _entry_card_bot_paused(self, account: str, username: str) -> bool:
        """bot 级入口卡片熔断冷却是否生效（到期自动解除并清空计数）。"""
        key = self._entry_card_bot_key(account, username)
        until = self._entry_card_bot_until.get(key)
        if until is None:
            return False
        if time.monotonic() >= until:
            self._entry_card_bot_until.pop(key, None)
            self._entry_card_bot_params.pop(key, None)
            return False
        return True

    def _note_entry_card_bot_fail(
        self, account: str, username: str, param: str
    ) -> None:
        """记录该 bot 有一个不同抽奖只回入口卡片。

        按**不同 start 参数**计数：同一抽奖反复失败只算一次（那由参数级
        熔断负责）；多个不同抽奖都失败说明该 bot 整体不可用（如
        @jdcj555_bot 对每条抽奖都回同一张入口卡片），达到上限后本轮
        跳过该 bot，避免逐条白烧点击。
        """
        key = self._entry_card_bot_key(account, username)
        if key in self._entry_card_bot_until:
            return  # 已在冷却中
        params = self._entry_card_bot_params.setdefault(key, set())
        params.add(param)
        fails = len(params)
        if fails >= ENTRY_CARD_BOT_FAIL_LIMIT:
            self._entry_card_bot_until[key] = time.monotonic() + ENTRY_CARD_BOT_COOLDOWN
            self.log(
                f"[{account}] @{username} 已有 {fails} 个不同抽奖点击后仍只回"
                "参与入口卡片（该 bot 报名入口疑似整体不可用），"
                f"本轮跳过该 bot（冷却 {ENTRY_CARD_BOT_COOLDOWN // 60} 分钟）"
            )

    def _reset_entry_card_fails(self, account: str, username: str, param: str) -> None:
        """参与成功后清零入口卡片失败计数与冷却（重复参与重新计算）。"""
        key = self._entry_card_key(account, username, param)
        self._entry_card_fails.pop(key, None)
        self._entry_card_until.pop(key, None)
        # 参与成功说明清单有可操作路径，清掉不可操作冷却
        self._unactionable_until.pop(key, None)
        # 任一抽奖真正参与成功即证明该 bot 报名入口可用，清掉 bot 级计数
        bot_key = self._entry_card_bot_key(account, username)
        self._entry_card_bot_params.pop(bot_key, None)
        self._entry_card_bot_until.pop(bot_key, None)

    def _unactionable_paused(self, account: str, username: str, param: str) -> bool:
        """清单不可操作冷却是否生效（到期自动解除）。"""
        key = self._entry_card_key(account, username, param)
        until = self._unactionable_until.get(key)
        if until is None:
            return False
        if time.monotonic() >= until:
            self._unactionable_until.pop(key, None)
            return False
        return True

    def _note_unactionable(self, account: str, username: str, param: str) -> None:
        """记录一次「清单只有名称、没有可加入链接」，进入冷却避免每轮空转。"""
        key = self._entry_card_key(account, username, param)
        if key in self._unactionable_until:
            return  # 已在冷却中
        self._unactionable_until[key] = time.monotonic() + UNACTIONABLE_COOLDOWN
        self.log(
            f"[{account}] @{username}（{param or '无参数'}）bot 回复的加入清单"
            f"没有可加入链接，无法加入；冷却 {UNACTIONABLE_COOLDOWN // 60} 分钟内"
            "不再尝试该抽奖"
        )

    def _log_transport_flood_429(self, account: str) -> None:
        """记录每次 429 的账号与时刻，并区分「单账号过密」和「多账号同时被风控」。

        Pyrogram 的 429 只打一行无账号前缀的会话日志，事后无法判断是哪个账号、
        也无法判断是否集中在同一时段，因此这里补一条带账号和时刻的明细。
        """
        now = time.monotonic()
        wall = time.time()
        self._transport_flood_hits[account] = wall
        window = TRANSPORT_FLOOD_CLUSTER_WINDOW
        recent = {
            acc: at
            for acc, at in self._transport_flood_hits.items()
            if wall - at <= window
        }
        self._transport_flood_hits = recent
        # 用 -inf 作为「从未记录」的哨兵：monotonic 在 Windows 是开机时长，
        # 开机未满节流窗口时 0.0 会被误当成「刚记录过」而吞掉首批告警
        if (
            now - self._transport_flood_429_logged.get(account, float("-inf"))
            < TRANSPORT_FLOOD_LOG_INTERVAL
        ):
            return
        self._transport_flood_429_logged[account] = now
        if len(recent) >= TRANSPORT_FLOOD_CLUSTER_SIZE:
            accounts = "、".join(sorted(recent))
            text = (
                f"[429] {window:.0f} 秒内 {len(recent)} 个账号触发 Transport flood"
                f"（{accounts}）：疑似共享出口/IP 层风控，建议减少同时在线账号数或换出口"
            )
            alert_key = "cluster"
            alert_interval = TRANSPORT_FLOOD_ALERT_INTERVAL_CLUSTER
        else:
            text = (
                f"[429] [{account}] 触发 Transport flood"
                f"（{datetime.fromtimestamp(wall):%H:%M:%S}），单账号请求过密，"
                "已按退避放缓"
            )
            alert_key = f"single:{account}"
            alert_interval = TRANSPORT_FLOOD_ALERT_INTERVAL_SINGLE
        self.log(text)
        if (
            now - self._transport_flood_alerted.get(alert_key, float("-inf"))
            < alert_interval
        ):
            return
        self._transport_flood_alerted[alert_key] = now
        self._spawn_flood_alert(text)

    def _spawn_flood_alert(self, text: str) -> None:
        """把 429 判定发到自己的通知目标（默认收藏夹）。

        限流期间发送本身也消耗配额，因此只在判定为「单账号/多账号」的那一刻
        发一条，并交给独立任务执行，不阻塞请求链路。
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self._send_flood_alert(text))
        self._flood_alert_tasks.add(task)
        task.add_done_callback(self._flood_alert_tasks.discard)

    async def _send_flood_alert(self, text: str) -> None:
        """用未处于限流状态的账号把 429 提醒发到通知目标（默认收藏夹）。"""
        candidates = [
            (acc, client)
            for acc, client in list(self._clients.items())
            if acc not in self._transport_flood_hits
        ]
        for target in self.win_forward_targets:
            name = "收藏夹" if target == "me" else target
            for account, client in candidates:
                try:
                    await client.send_message(target, text)
                    self.log(f"[{account}] 429 提醒已发送到 {name}")
                    break
                except Exception:  # noqa: BLE001 - 提醒失败不影响业务
                    logger.debug("429 提醒发送失败", exc_info=True)
                    continue
            else:
                self.log(f"429 提醒发送到 {name} 失败：没有可用账号（均在限流或断连）")

    def _note_transport_flood(self, account: str, seconds: float) -> None:
        """协议层 Transport flood 429：落盘账号限流，账户页才能显示「限流中」。

        Pyrogram 收到 429 只重启会话、不抛异常，调用方拿到的是「请求超时」，
        因此这条链路必须单独回写，否则账户页始终显示「限流：正常」。
        """
        resume_at = datetime.now() + timedelta(seconds=seconds)
        if self._state is not None:
            self._state.set_account_limit(
                account,
                "flood_wait",
                time.time() + seconds,
                "Transport flood 429（协议层限流）",
            )
        now = time.monotonic()
        self._log_transport_flood_429(account)
        if now - self._transport_flood_logged.get(account, float("-inf")) < 300:
            return
        self._transport_flood_logged[account] = now
        self.log(
            f"[{account}] Telegram 协议层限流（Transport flood 429），"
            f"已同步到账户页（约至 {resume_at:%H:%M}）"
        )

    def _record_flood(
        self,
        account: str,
        username: str,
        param: str,
        channel: str,
        exc: Exception,
        label: str = "参与失败",
    ) -> bool:
        """统一登记一次 FLOOD_WAIT：计入熔断次数、按 bot 级别暂停、持久化冷却。

        返回 True 表示确是限流异常（调用方据此跳过后续跟进而不要当普通错误）。
        Transport flood 429 也按 FLOOD_WAIT 处理：Pyrogram 不会把它映射成
        errors.FloodWait，需要显式识别并给默认等待秒数。
        """
        # PEER_FLOOD 没有 wait 秒数、重试也不会恢复：按账号整体熔断
        if self._is_peer_flood(exc):
            self._block_peer_flood(account, f"{label} @{username}")
            return True
        wait = self._flood_seconds(exc)
        if wait <= 0 and _is_transport_flood(exc):
            # Transport flood 429：协议层限流，默认等 30 秒（指数退避已由
            # _TimeoutClient 在上游执行，这里只需要登记熔断计数避免继续打）
            wait = 30
        if wait <= 0:
            return False
        fkey = self._flood_key(account, username)
        strikes = self._flood_counts.get(fkey, 0) + 1
        self._flood_counts[fkey] = strikes
        # 按 bot 级别暂停到限流解除：暂停期间同账号不再对该 bot 发 start
        resume_at = time.monotonic() + wait
        self._flood_until[fkey] = max(self._flood_until.get(fkey, 0.0), resume_at)
        if self._state is not None:
            # 落盘账号级限流，供账户页展示剩余时长（落盘用 wall clock）
            self._state.set_account_limit(
                account, "flood_wait", time.time() + wait, f"@{username}（{param}）"
            )
        # 已参与（joined）或已结束（ended）的记录不能被限流记录覆盖，
        # 否则会把成功状态翻成失败并在冷却后重复参与
        if self._state is not None and not self._state.has(account, username, param):
            self._state.add(
                account,
                username,
                param,
                channel=channel,
                note=f"flood_wait:{wait}",
            )
            self._state.save()
        self.log(
            f"[{account}] {label} @{username}（{param}）: "
            f"Telegram 限流，需等待 {wait} 秒"
            f"（连续第 {strikes} 次）"
        )
        if wait >= FLOOD_HARD_BLOCK_SECONDS:
            if fkey not in self._flood_bots:
                self._flood_bots.add(fkey)
                self.log(
                    f"[{account}] @{username} 限流需等待 {wait} 秒"
                    f"（≥{FLOOD_HARD_BLOCK_SECONDS} 秒），本轮运行直接跳过该 bot"
                )
        elif strikes >= MAX_FLOOD_STRIKES:
            if fkey not in self._flood_bots:
                self._flood_bots.add(fkey)
                self.log(
                    f"[{account}] @{username} 连续限流 {strikes} 次，本轮运行跳过该 bot"
                )
        return True

    async def _start_bot(
        self, client: Any, account: str, username: str, param: str
    ) -> Any:
        """带最小间隔的 StartBot：同一 bot 相邻两次调用至少间隔 START_MIN_INTERVAL。"""
        fkey = self._flood_key(account, username)
        last = self._last_start_at.get(fkey)
        if last is not None:
            gap = START_MIN_INTERVAL - (time.monotonic() - last)
            if gap > 0:
                await asyncio.sleep(gap)
        self._last_start_at[fkey] = time.monotonic()
        return await client.start_bot(username, param)

    async def _participate(
        self,
        account: str,
        client: Any,
        username: str,
        param: str,
        channel: str,
        title: str = "",
        source_message: Any = None,
    ) -> None:
        if not self._can_participate_link(account, username, param):
            return
        # 加入能力整体不可用（解析限流/加入限流/整批冷却/配额已满）时，
        # 明确要求先加入的抽奖必然失败：不发 start，免得换回一条注定打不开
        # 的加入清单并继续放大风控；恢复后下一轮扫描自动重试
        blocked_reason = self._join_capability_block(account, username, source_message)
        if blocked_reason:
            self._log_once(
                f"join_capability|{account}|{channel}|{blocked_reason.split('（')[0]}",
                f"[{account}] {blocked_reason}，暂停参与需要加入频道的抽奖"
                "（恢复后下一轮扫描自动重试）",
            )
            return
        is_bot = await self._is_bot(account, client, username)
        if is_bot is None:
            self.log(
                f"[{account}] 解析 @{username} 是否为机器人失败（网络异常），"
                "本次跳过，稍后重试"
            )
            return
        if not is_bot:
            self.log(f"[{account}] 跳过非机器人链接 @{username}")
            return
        lo, hi = self.delay_range
        if hi > 0:
            await asyncio.sleep(random.uniform(lo, max(lo, hi)))
        if self._stop is not None and self._stop.is_set():
            return
        # 同步预留参与名额：检查与自增之间无 await，事件循环内天然原子，
        # 多账号并发扫描也不会突破「参与条数上限」；start 失败时归还名额
        reserved = False
        if self.max_joins is not None:
            if self.joined >= self.max_joins:
                return
            self.joined += 1
            reserved = True
        try:
            start_msg = await self._start_bot(client, account, username, param)
        except Exception as exc:
            self._participate_start_failed(
                account, username, param, channel, exc, reserved
            )
            return
        await self._handle_start_reply(
            account,
            client,
            username,
            param,
            channel,
            title,
            reserved,
            start_msg,
            source_message,
        )

    def _can_participate_link(self, account: str, username: str, param: str) -> bool:
        """发 start 前的本地守卫：已参与过（未忽略历史）或 bot 终态「已结束」时跳过。"""
        if account in self._peer_flood_accounts:
            return False  # 账号已被 PEER_FLOOD 熔断，本轮不再发任何 start
        if self._participated_before(account, username, param):
            return False
        if self._state is not None and self._state.is_ended(account, username, param):
            # bot 曾回复「已结束」＝终态，无论是否忽略历史都不再发 start
            return False
        if self._flood_paused(account, username):
            return False
        if self._click_failed_paused(account, username):
            # 确认按钮刚点击失败（超时/网络异常）：冷却期内不重发 start，
            # 避免「start→点击超时 30 秒→下一轮扫描立刻重试」的重试风暴
            return False
        if self._entry_card_paused(account, username, param):
            # 该抽奖已连续多次停在入口卡片（参与条件疑似永久不满足），
            # 冷却期内不再发 start，避免每轮白烧一次 start
            return False
        if self._entry_card_bot_paused(account, username):
            # 该 bot 多个不同抽奖都只回入口卡片（报名入口整体不可用），
            # 冷却期内跳过该 bot 的所有抽奖
            return False
        if self._unactionable_paused(account, username, param):
            # bot 的加入清单只有名称、没有可加入链接（无法加入也无法报名），
            # 冷却期内不重发 start，避免每轮空转
            return False
        return True

    async def _handle_start_reply(
        self,
        account: str,
        client: Any,
        username: str,
        param: str,
        channel: str,
        title: str,
        reserved: bool,
        start_msg: Any,
        source_message: Any,
    ) -> None:
        """start 发出后的回复分流：已结束终态 / 参与成功记录 / 点确认按钮。"""
        # bot 对本次 start 直接回复「已结束」（如 @Lottery8Bot 的
        # "The event has ended or does not exist"）＝终态：归还名额、
        # 不记已参与，持久化标记防止今后重试，并累计 bot 熔断计数
        if reply_says_ended(start_msg):
            self._handle_start_ended(
                account, username, param, channel, title, reserved, source_message
            )
            return
        completed, fail_reason = await self._click_confirm(
            account, client, username, start_msg, param, source_message=source_message
        )
        if not completed:
            if fail_reason == CONFIRM_REASON_ENDED:
                # 确认按钮弹窗报「已结束」＝终态：按已结束处理，不能记「已参与」
                self._handle_start_ended(
                    account,
                    username,
                    param,
                    channel,
                    title,
                    reserved,
                    source_message,
                )
                return
            if fail_reason == CONFIRM_REASON_UNACTIONABLE:
                # bot 的加入清单只剩名称、没有可加入链接：无法加入也无法报名。
                # 不记参与成功，进入该抽奖的冷却，并推送消息中心提醒用户手动处理
                self._note_unactionable(account, username, param)
                self._emit(
                    {
                        "type": "checklist_unactionable",
                        "account": account,
                        "bot": username,
                        "param": param,
                        "channel": channel,
                        "title": title,
                    }
                )
                self._handle_join_blocked(
                    account,
                    username,
                    channel,
                    title,
                    reserved,
                    "bot 回复的加入清单没有可加入链接，无法加入",
                )
                return
            # 跟进未完成（加入未生效/点击超时/仍要求加入等）：不能记「已参与」，
            # 否则后续扫描会当成功跳过、用户看到假成功；具体原因透传到日志
            self._handle_join_blocked(
                account, username, channel, title, reserved, fail_reason
            )
            return
        if self._flood_paused(account, username):
            # 跟进期间触发限流（重发 start/点按钮被 FLOOD_WAIT 打断）：
            # _record_flood 已写入 flood_wait 冷却记录，这里若记成功会把它
            # 覆盖成「已参与」造成假成功，必须按未完成处理
            self._handle_join_blocked(
                account,
                username,
                channel,
                title,
                reserved,
                "跟进期间触发限流（该 bot 已进入冷却）",
            )
            return
        self._record_participate_success(
            account, username, param, channel, title, reserved
        )

    def _participate_start_failed(
        self,
        account: str,
        username: str,
        param: str,
        channel: str,
        exc: Exception,
        reserved: bool,
    ) -> None:
        """start 失败处理：归还名额、失败计数、FLOOD_WAIT 熔断判定与事件推送。"""
        if reserved:
            self.joined -= 1
        self.failed += 1
        if not self._record_flood(account, username, param, channel, exc):
            self.log(f"[{account}] 参与失败 @{username}（{param}）: {exc}")
        self._emit(
            {
                "account": account,
                "bot": username,
                "channel": channel,
                "ok": False,
                "error": str(exc),
            }
        )

    def _handle_start_ended(
        self,
        account: str,
        username: str,
        param: str,
        channel: str,
        title: str,
        reserved: bool,
        source_message: Any = None,
    ) -> None:
        """start 回复「已结束」终态处理：归还名额、持久化标记并累计熔断计数。"""
        if reserved:
            self.joined -= 1
        if self._state is not None:
            self._state.add(account, username, param, channel=channel, note="ended")
            self._state.save()
        self._note_ended(account, username)
        from_part = f"来自 {channel or '未知频道'}"
        if title:
            from_part += f"：{title}"
        self.log(
            f"{datetime.now():%H:%M:%S} [已结束] {account} -> @{username} "
            f"回复抽奖已结束，跳过（{from_part}）"
        )
        display_title = (
            extract_giveaway_title(source_message) if source_message is not None else ""
        )
        self._emit(
            {
                "type": "giveaway_ended",
                "account": account,
                "bot": username,
                "channel": channel,
                # title 用展示标题（旧提醒只有该字段），match 用原帖首段快照
                "title": display_title or title,
                "match": title,
                "ok": False,
                "error": "抽奖已结束",
            }
        )

    def _record_participate_success(
        self,
        account: str,
        username: str,
        param: str,
        channel: str,
        title: str,
        reserved: bool,
    ) -> None:
        """记录参与成功：持久化记录、计数与事件推送。"""
        # 真实参与成功：清零该抽奖的入口卡片熔断计数（若此前连续失败，
        # 之后再出现失败需重新计数，不能沿用旧计数立即触发冷却）
        self._reset_entry_card_fails(account, username, param)
        if self._state is not None:
            self._state.add(account, username, param, channel=channel)
            self._state.save()
        if not reserved:  # 已设上限时名额在预留时计入
            self.joined += 1
        self.joined_by_account[account] = self.joined_by_account.get(account, 0) + 1
        chat_counts = self.joined_by_account_chat.setdefault(account, {})
        chat_key = channel or "未知频道"
        chat_counts[chat_key] = chat_counts.get(chat_key, 0) + 1
        from_part = f"来自 {channel or '未知频道'}"
        if title:
            from_part += f"：{title}"
        self.log(
            f"{datetime.now():%H:%M:%S} [已参与] {account} -> @{username} "
            f"（{from_part}）"
        )
        self._emit(
            {
                "account": account,
                "bot": username,
                "channel": channel,
                "title": title,
                "ok": True,
            }
        )

    def _handle_join_blocked(
        self,
        account: str,
        username: str,
        channel: str,
        title: str,
        reserved: bool,
        reason: str = "",
    ) -> None:
        """参与跟进未完成：归还名额、不记成功，保留重试。

        reason 是跟进失败的真实原因（加入暂停/点击超时/仍要求加入/限流等），
        用于把 [未参与] 日志与实际原因对齐——此前一律报「bot 要求加入频道
        但本次未生效」，点击超时也被误标成加入问题，排障时严重误导。
        任何原因都不能写参与记录，否则后续扫描会把它当成功跳过。
        """
        if reserved:
            self.joined -= 1
        self.failed += 1
        from_part = f"来自 {channel or '未知频道'}"
        if title:
            from_part += f"：{title}"
        detail = reason or "bot 要求加入频道但本次未生效"
        self.log(
            f"{datetime.now():%H:%M:%S} [未参与] {account} -> @{username} "
            f"（{from_part}）: {detail}，稍后重试"
        )
        self._emit(
            {
                "account": account,
                "bot": username,
                "channel": channel,
                "title": title,
                "ok": False,
                "error": f"{detail}，稍后重试",
            }
        )

    async def _join_from_message(
        self, account: str, client: Any, bot_username: str, message: Any
    ) -> Tuple[bool, bool]:
        """激进模式：把消息中出现的频道/群组链接逐个加入。

        返回（是否发生加入，是否因限流/配额拦截而未能完成加入）。
        """
        joined_any = False
        blocked = False
        label = f"@{bot_username}" if bot_username else "置顶抽奖帖"
        if self._join_paused(account):
            return False, True
        targets = self._join_targets(account, bot_username, message)
        for target in targets:
            if target.lower().lstrip("@") == bot_username.lower():
                continue  # 跳过 bot 自己
            key = f"{account}|{target.lower()}"
            if key in self._join_cache:
                continue
            # 已判定不可访问（私密/失效）：冷却期内不再重复尝试，也不消耗加入配额
            if self._target_unreachable(account, target):
                continue
            # 私有群加入申请待审批：审批通过前不重复提交，也不当作已加入
            if self._join_pending(account, target):
                continue
            should_join, transient = await self._should_join_target(
                account, client, target, label
            )
            if not should_join:
                # 临时失败（网络超时/限流）不占去重缓存：下一轮扫描仍会重试，
                # 否则一次抖动就把有效目标在该账号上永久判死
                if not transient:
                    self._join_cache.add(key)
                if self._resolve_suspended(account):
                    # PEER_FLOOD / 解析限流：不再逐个目标继续解析
                    blocked = True
                    break
                continue
            self._join_cache.add(key)
            joined, flood_paused = await self._join_single_target(
                account, client, target, label
            )
            if joined:
                joined_any = True
            if flood_paused:
                # 限流/配额拦截不消耗尝试机会：恢复后（下一轮扫描）重试
                self._join_cache.discard(key)
                blocked = True
                break
        return joined_any, blocked

    @staticmethod
    def _target_key(account: str, target: Any) -> str:
        return f"{account}|{str(target).strip().lower()}"

    def _mark_unreachable(self, account: str, *targets: Any) -> bool:
        """标记目标不可访问（TTL 内跳过），返回是否首次标记。"""
        first = False
        until = time.time() + UNREACHABLE_TARGET_TTL
        for target in targets:
            key = self._target_key(account, target)
            # 释放加入缓存：否则 TTL 到期后仍被 _join_cache 永久拦下
            self._join_cache.discard(f"{account}|{str(target).lower()}")
            if key in self._unreachable_targets:
                continue
            self._unreachable_targets[key] = until
            first = True
        return first

    def _target_unreachable(self, account: str, *targets: Any) -> bool:
        """目标是否仍在不可访问冷却期内；过期条目顺手清理，到期后可再试。"""
        now = time.time()
        for target in targets:
            key = self._target_key(account, target)
            until = self._unreachable_targets.get(key)
            if until is None:
                continue
            if until > now:
                return True
            self._unreachable_targets.pop(key, None)
        return False

    def _mark_join_pending(self, account: str, target: Any) -> None:
        """标记「加入申请已提交、待管理员审批」。

        审批制私有群调用 join_chat 只会返回 INVITE_REQUEST_SENT，账号此时
        还不是成员。按已加入处理会立刻重发 start/点按钮，bot 校验不过又记
        未参与，还会反复提交加入申请；这里单独记状态，审批通过前不再提交。
        """
        now = time.monotonic()
        self._join_pending_until[self._target_key(account, target)] = (
            now + JOIN_PENDING_RETRY
        )
        self._join_pending_hits[account] = now

    def _join_pending(self, account: str, target: Any) -> bool:
        """目标是否仍在加入申请审批冷却期内；过期条目顺手清理。"""
        key = self._target_key(account, target)
        until = self._join_pending_until.get(key)
        if until is None:
            return False
        if time.monotonic() >= until:
            self._join_pending_until.pop(key, None)
            return False
        return True

    def _account_join_pending(self, account: str) -> bool:
        """该账号是否刚提交过加入申请（避免去点注定失败的参与按钮）。"""
        hit = self._join_pending_hits.get(account)
        return hit is not None and (time.monotonic() - hit) < 60.0

    def _join_flood_paused(self, account: str) -> bool:
        """是否因限流（PEER_FLOOD / JoinChannel FLOOD_WAIT）暂停加入，不写日志。

        仅用于区分日志原因：网络异常也会阻塞加入，但不应报成「限流」。
        """
        if account in self._peer_flood_accounts:
            return True
        until = self._join_suspended.get(account)
        return until is not None and until > time.monotonic()

    def _join_paused(self, account: str) -> bool:
        if account in self._peer_flood_accounts:
            return True
        until = self._join_suspended.get(account)
        if until is None:
            return False
        left = until - time.monotonic()
        if left <= 0:
            self._join_suspended.pop(account, None)
            return False
        if account not in self._join_suspend_logged:
            self._join_suspend_logged.add(account)
            resume_at = datetime.now() + timedelta(seconds=left)
            self.log(
                f"[{account}] 自动加入被限流暂停中，恢复时间 "
                f"{resume_at:%H:%M}（暂停期间跳过该账号的所有加入）"
            )
        return True

    def _join_targets(self, account: str, bot_username: str, message: Any) -> List[str]:
        targets = extract_channel_targets(message)
        if not bot_policy(bot_username).join_status_checklist:
            return targets
        # LotteryBestBot 的回复把「加入-名称」做成带隐藏链接的❌/✅清单，
        # 补充提取其中 ❌（未加入）行的链接目标
        known = {t.lower() for t in targets}
        status_targets = [
            t for t in extract_join_status_targets(message) if t.lower() not in known
        ]
        if not status_targets:
            self._log_join_status_diagnostic(account, message)
        return targets + status_targets

    def _log_join_status_diagnostic(self, account: str, message: Any) -> None:
        raw = _message_text(message)
        # 「└ 🎟️ 发言数大于 N 条 ❌」等激活任务子行也带 ❌，但不含
        # 「加入」，属于正常状态不是未加入频道行；仅当存在真正的
        # 「加入-名称 ❌」行却提取不到链接时才报诊断，避免发言任务
        # 行触发解析失败误报
        has_unjoined_row = bool(raw) and any(
            "加入" in ln and "❌" in ln and "✅" not in ln for ln in raw.split("\n")
        )
        if not (raw and has_unjoined_row):
            return
        detail = self._describe_unjoined_rows(raw, message)
        self.log(
            f"[{account}] @LotteryBestBot 清单含未加入(❌)行但未解析到"
            f"链接（逐行明细：{detail}）"
        )

    def _describe_unjoined_rows(self, raw: str, message: Any) -> str:
        # 逐行明细：每行文本 + 挂在该行上的链接实体，
        # 用于定位 ❌ 行是链接缺失还是行匹配失败
        ents = list(getattr(message, "entities", None) or []) + list(
            getattr(message, "caption_entities", None) or []
        )
        line_urls: Dict[int, List[str]] = {}
        bounds: List[Tuple[int, int]] = []
        pos = 0
        for ln in raw.split("\n"):
            bounds.append((pos, pos + len(ln)))
            pos += len(ln) + 1
        for ent in ents:
            url = getattr(ent, "url", None)
            if not url:
                continue
            off = _utf16_to_index(raw, int(getattr(ent, "offset", 0) or 0))
            for idx, (ls, le) in enumerate(bounds):
                if ls <= off <= le:
                    line_urls.setdefault(idx, []).append(str(url))
                    break
        return "；".join(
            "L{}`{}`{}`".format(
                i + 1,
                raw[ls:le].strip()[:36],
                ("→" + "、".join(line_urls[i])) if i in line_urls else "",
            )
            for i, (ls, le) in enumerate(bounds)
            if "❌" in raw[ls:le] or "✅" in raw[ls:le] or i in line_urls
        )

    async def _should_join_target(
        self, account: str, client: Any, target: str, label: str
    ) -> Tuple[bool, bool]:
        """加入前预检；返回（是否继续加入, 是否临时失败可稍后重试）。"""
        # 用户名目标先识别类型：个人用户/机器人/失效目标直接跳过，
        # 避免发出注定失败的 JoinChannel（CHANNEL_INVALID 噪音）。
        # 私有邀请链接（+hash/joinchat）无法预解析，仍直接尝试加入。
        if not target.lower().startswith(("http://", "https://")):
            # 冷却中的目标直接跳过、不再刷同一条失败日志
            cooling = self._resolve_cooling(account, target)
            type_name, transient = await self._resolve_join_target_type(
                client, target, account
            )
            if transient:
                # 账号被限流暂停 / 该目标已在失败冷却期时不再逐条打印，
                # 避免几十个目标重复刷屏；首次失败仍保留一条可定位日志
                if not cooling and not self._resolve_suspended(account):
                    self.log(
                        f"[{account}] 解析目标 {target} 失败（网络异常或限流），"
                        "本轮跳过，稍后重试"
                    )
                return False, True
            if type_name is None:
                self.log(f"[{account}] 跳过无效目标 {target}（无法解析或已失效）")
                return False, False
            if type_name not in ("GROUP", "SUPERGROUP", "CHANNEL"):
                return False, False  # 个人用户/机器人，静默跳过
            # 加入前检查成员身份：能看到哪些目标还没加入（bot 常要求
            # 加入频道后才给抽奖资格）
            already_member = await self._is_member(client, target)
            if already_member:
                self.log(f"[{account}] 已在 {target} 中，跳过加入")
                return False, False
            self.log(
                f"[{account}] 尚未加入 {target}"
                f"（{label} 要求加入后才能参与，自动加入中）"
            )
        return True, False

    async def _wait_same_target_gap(self, target: str) -> None:
        """同一加入目标跨账号错峰：多账号并行扫描常在同一秒加入同一条邀请
        链接，整批撞同链接会触发成片 FLOOD_WAIT（6 个账号同时等 100+ 秒）。

        预约时刻在无 await 的区间内更新，后到账号排队等待而非同时放行；
        join_pace 配置为 0（含单测）时完全不生效。
        """
        lo, hi = self.join_pace_range
        if hi <= 0:
            return
        key = str(target).strip().lower()
        now = time.monotonic()
        gap = random.uniform(lo, hi)
        start = max(now, self._last_target_join_at.get(key, 0.0) + gap)
        self._last_target_join_at[key] = start
        delay = start - now
        if delay > 0:
            await asyncio.sleep(min(delay, 30.0))

    async def _join_single_target(
        self, account: str, client: Any, target: str, label: str
    ) -> Tuple[bool, bool]:
        """加入单个目标，返回（是否发生加入，是否因限流/配额中断后续目标）。"""
        if not await self._join_ready(account, target):
            if self._invite_blocked(account, target):
                # 邀请链接限流只挡这一条，继续处理后面的 @username 目标
                self.log(
                    f"[{account}] 邀请链接加入限流中，跳过 {target}"
                    "（@username 加入照常）"
                )
                return False, False
            return False, True
        # 闸门放行后先记账：Telegram 按请求次数限流，失败请求同样消耗额度
        self._note_join_attempt(account)
        # 同一目标跨账号错峰，避免多账号同秒撞同一条链接
        await self._wait_same_target_gap(target)
        try:
            chat = await client.join_chat(target)
            title = str(getattr(chat, "title", "") or target)
            self.log(f"[{account}] 已加入 {title}（来自 {label}）")
            # 发生真实加入：WebUI 据此把该账号的频道统计 +1
            self._emit(
                {
                    "type": "join_success",
                    "account": account,
                    "chat": str(target),
                    "kind": _join_kind(chat),
                }
            )
            return True, False
        except Exception as exc:
            msg = str(exc)
            if self._is_peer_flood(exc):
                self._block_peer_flood(account, f"加入 {target}")
                return False, True
            if self._note_channels_full(account, exc, f"加入 {target}"):
                return False, False
            if "ALREADY_PARTICIPANT" in msg or "already" in msg.lower():
                self.log(f"[{account}] 已在 {target} 中，跳过加入")
            elif "INVITE_REQUEST_SENT" in msg:
                # 审批制私有群：申请已提交但尚未通过，账号还不是成员。不能
                # 当作已加入，否则会立刻重发 start/点按钮，bot 校验不过又记
                # 未参与，并反复提交加入申请
                self._mark_join_pending(account, target)
                self.log(
                    f"[{account}] 已提交加入 {target} 的申请"
                    "（私有群/频道，待管理员审批；审批通过前不再参与该目标）"
                )
                return False, False
            elif "FLOOD_WAIT" in msg or _is_transport_flood(exc):
                wait = self._flood_seconds(exc) or 60
                self._suspend_joins(account, wait, target)
                return False, True
            elif self._is_network_timeout(exc):
                # 网络临时异常：类似限流，不消耗 _join_cache 尝试机会。
                # 必须可见地打出来：上游汇总会报「自动加入未完成（网络异常
                # 或已达加入配额）」，若这里只有 debug 日志，用户会看到
                # 「已在 X 中跳过」紧接着「自动加入未完成」的矛盾输出
                self.log(
                    f"[{account}] 加入 {target} 网络异常（超时），"
                    "本轮跳过该目标，稍后重试"
                )
                return False, True
            elif self._is_guard_bot_join_error(exc):
                # 需守卫机器人网页确认才能加入：本工具无法完成该流程，
                # 本任务内直接跳过，免得每轮都记一条误导性的「加入失败」
                self._mark_unreachable(account, target)
                self.log(
                    f"[{account}] {target} 需守卫机器人网页确认才能加入，"
                    "无法自动加入，本任务内跳过"
                )
                return False, False
            elif self._is_unreachable_target_error(exc):
                # 私密/已失效群组：加入永远失败，本任务内直接跳过
                self._mark_unreachable(account, target)
                self.log(f"[{account}] {target} 不可访问（私密/已失效，本任务内跳过）")
                return False, False
            else:
                self.log(f"[{account}] 加入 {target} 失败: {msg[:120]}")
            return False, False

    async def _send_password_tasks(
        self,
        account: str,
        client: Any,
        username: str,
        source_message: Any,
        bot_messages: List[Any],
        ignore_sent: bool = False,
        link_messages: Optional[List[Any]] = None,
    ) -> None:
        """回复清单/帖内口令任务：定位口令群组并发送口令文本。

        时序遵循「请先参与抽奖，再发送口令激活」：start 已发、加入完成
        后在此发送口令，随后由重发 start 让 bot 核验。每账号×bot×群组×
        口令文本只发送一次（进程内去重），避免重复参与时反复发言——
        同一群组常被多个抽奖复用且各带不同口令，去重键必须含口令文本。
        报名成功后的激活清单补发场景传 ignore_sent=True 忽略去重
        （清单仍标 ❌ 即代表 bot 未计入此前发送，需要重发）。
        """
        # 双向账户一律不执行口令任务：无法主动发言/私聊，避免反复触发
        # Telegram 风控（USER_BANNED_IN_CHANNEL），跳过保持静默
        if account in self.two_way_accounts:
            return
        tasks = self._collect_password_tasks(bot_messages, source_message)
        if not tasks:
            return
        name_links = self._collect_join_name_links(bot_messages, link_messages)
        for group_name, password in tasks:
            sent_key = f"{account}|{username}|{group_name.lower()}|{password}"
            if not ignore_sent and sent_key in self._password_sent:
                continue
            # 该群已判定不可访问（被踢/链接失效）：冷却期内不再尝试
            if self._target_unreachable(account, group_name):
                continue
            target = self._match_password_target(group_name, name_links)
            if target is None:
                self._log_missing_password_target(account, group_name, password)
                continue
            send_target = await self._prepare_password_send_target(
                account, client, group_name, password, target
            )
            if send_target is None:
                continue
            await self._send_password_to_target(
                account, client, username, group_name, password, sent_key, send_target
            )

    def _collect_password_tasks(
        self, bot_messages: List[Any], source_message: Any
    ) -> List[Tuple[str, str]]:
        # 口令任务以 bot 回复清单为准（原帖与回复都可能出现「发送口令﹝xx﹞」行）：
        # bot 返回了口令任务（❌ 未完成行）才发送，✅ 行已发送过自动跳过。
        # 仅当 bot 回复完全不带口令要求时才回退解析原始抽奖帖，兼容帖内
        # 直接带口令任务的 bot；bot 回复出现口令字样但解析不到文本时不回退
        # （如 ✅ 已完成行被跳过，避免借原帖重发）。
        tasks: List[Tuple[str, str]] = []
        bot_mentions_password = False
        for message in bot_messages or []:
            text = _message_text(message) or ""
            if not bot_mentions_password and PASSWORD_REQUIRE_RE.search(text):
                bot_mentions_password = True
            for task in extract_password_tasks(message):
                if task not in tasks:
                    tasks.append(task)
        if not tasks and not bot_mentions_password and source_message is not None:
            tasks = extract_password_tasks(source_message)
        return tasks

    def _collect_join_name_links(
        self, bot_messages: List[Any], link_messages: Optional[List[Any]]
    ) -> Dict[str, str]:
        # bot 回复清单「加入-名称」行的（名称 → 目标）映射，❌/✅ 行均收集：
        # 口令群即使已加入（✅）也需拿到目标才能发言；补发场景可传入
        # 更早的回复一并定位（link_messages 优先级高于 bot_messages）
        if link_messages is None:
            link_sources = list(bot_messages)
        else:
            link_sources = list(link_messages)
        name_links: Dict[str, str] = {}
        for message in link_sources:
            for name, target in extract_join_name_links(message):
                name_links.setdefault(name.lower(), target)
        return name_links

    @staticmethod
    def _match_password_target(
        group_name: str, name_links: Dict[str, str]
    ) -> Optional[str]:
        target = name_links.get(group_name.lower())
        if target is not None:
            return target
        # 名称不完全一致时按包含关系模糊匹配（帖子群名 vs 清单行名）
        return next(
            (t for n, t in name_links.items() if group_name in n or n in group_name),
            None,
        )

    def _log_missing_password_target(
        self, account: str, group_name: str, password: str
    ) -> None:
        self.log(
            f"[{account}] 口令群「{group_name}」未在清单中定位到链接，跳过发送口令"
        )
        # 记录未完成发言任务（消息中心展示，发送成功后自动消除）
        self._emit(
            {
                "type": "speak_failed",
                "account": account,
                "group": group_name,
                "password": password,
                "error": "未在清单中定位到口令群组链接",
                "session_dir": str(self.session_dir or "."),
            }
        )

    def _log_password_group_join_failure(
        self, account: str, group_name: str, password: str, detail: str
    ) -> None:
        self.log(f"[{account}] 加入口令群「{group_name}」失败，无法发送口令: {detail}")
        self._emit(
            {
                "type": "speak_failed",
                "account": account,
                "group": group_name,
                "password": password,
                "error": f"加入口令群失败: {detail}",
                "session_dir": str(self.session_dir or "."),
            }
        )

    async def _prepare_password_send_target(
        self, account: str, client: Any, group_name: str, password: str, target: str
    ) -> Any:
        # 私有邀请链接目标：先解析成真实 chat id（未加入则顺带加入），
        # 直接拿链接字符串 send_message 会误走用户名解析必失败
        send_target: Any = target
        if self._target_unreachable(account, group_name, target):
            return None
        invite_match = _INVITE_LINK_RE.match(str(target).strip())
        if invite_match:
            send_target = await self._resolve_invite_target(
                account, client, invite_match.group(1), str(target).strip()
            )
            if send_target is None:
                self._log_password_group_join_failure(
                    account,
                    group_name,
                    password,
                    "邀请链接解析失败（私有群可能需管理员审批）",
                )
                return None
            # 解析即加入：无需再做成员检查/二次 join
            already = True
        else:
            already = await self._is_member(client, send_target)
        # 成员检查返回 None（无法判断）时也要尝试加入：直接发消息会拿到
        # CHANNEL_PRIVATE 并每轮重复失败，先 join 一次更可靠
        if already is not True:
            try:
                joined_chat = await client.join_chat(send_target)
                self.log(f"[{account}] 已加入口令群「{group_name}」")
                self._emit(
                    {
                        "type": "join_success",
                        "account": account,
                        "chat": str(send_target),
                        "kind": _join_kind(joined_chat),
                    }
                )
                # 成员状态同步后再发言，避免 bot 侧校验不到
                await asyncio.sleep(3)
            except Exception as exc:
                if self._is_unreachable_target_error(exc):
                    self._mark_unreachable(account, group_name, target, send_target)
                    self.log(
                        f"[{account}] 口令群「{group_name}」不可访问"
                        "（私密/已失效，本任务内跳过）"
                    )
                    return None
                self._note_channels_full(account, exc, f"加入口令群「{group_name}」")
                self._log_password_group_join_failure(
                    account, group_name, password, str(exc)[:120]
                )
                return None
        return send_target

    @staticmethod
    def _password_gate_keys(group_name: str, send_target: Any) -> Tuple[str, str]:
        """口令发言排期的两个键：群名 + 目标，覆盖同一群组的不同解析路径。"""
        return (
            f"name:{group_name.strip().lower()}",
            f"target:{str(send_target).strip().lower()}",
        )

    async def _wait_password_send_slot(
        self, account: str, group_name: str, send_target: Any
    ) -> bool:
        """同群口令发言错峰排期；返回 False 表示任务已停止、放弃本次发送。

        多账号并行扫描时会几乎同时命中同一条抽奖，若都在几秒内往同一个群
        发口令，看起来就是几个账号扎堆刷屏。这里把群组当作共享资源：每个
        账号先同步预约自己的发言时段（检查与写入之间无 await，单事件循环内
        天然原子），再按排期等待，后到者在上一个账号的随机间隔走完后再发。
        等待只阻塞当前账号，其他群组的参与不受影响。
        """
        keys = sorted(self._password_gate_keys(group_name, send_target))
        now = time.monotonic()
        due = max(self._password_gate_until.get(key, 0.0) for key in keys)
        slot_at = max(now, due)
        lo, hi = self.password_send_gap
        gap = random.uniform(lo, max(lo, hi))
        for key in keys:
            self._password_gate_until[key] = slot_at + gap
        wait = slot_at - now + random.uniform(2.0, 6.0)
        if wait >= 5:
            self.log(f"[{account}] 口令群「{group_name}」错峰等待 {wait:.0f} 秒")
        if self._stop is not None:
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=wait)
            except asyncio.TimeoutError:
                pass
            else:
                return False
        else:
            await asyncio.sleep(wait)
        return True

    async def _send_password_to_target(
        self,
        account: str,
        client: Any,
        username: str,
        group_name: str,
        password: str,
        sent_key: str,
        send_target: Any,
    ) -> None:
        try:
            # 同群错峰：多账号不在同一时刻向同群发言，也不扎堆连续发言
            if not await self._wait_password_send_slot(
                account, group_name, send_target
            ):
                return
            try:
                await client.send_message(send_target, password)
            except Exception as resolve_exc:
                # 公开用户名失效（群改名/收回用户名）：按群名在账号已
                # 加入会话中精确匹配兜底；其余异常原样抛出
                if not _is_username_resolve_error(resolve_exc):
                    raise
                fallback = await self._find_dialog_by_title(client, group_name)
                if fallback is None:
                    raise
                self.log(
                    f"[{account}] 口令群「{group_name}」链接解析失败，"
                    "已按群名匹配已加入会话兜底发送"
                )
                await client.send_message(fallback, password)
            self._password_sent.add(sent_key)
            self.log(
                f"[{account}] 已在「{group_name}」发送口令"
                f"（@{username} 要求：{password}）"
            )
            self._emit(
                {
                    "type": "speak_done",
                    "account": account,
                    "group": group_name,
                    "password": password,
                }
            )
        except Exception as exc:
            if self._is_unreachable_target_error(exc):
                # 群组已不可访问（被踢/链接失效）：标记后本任务内不再尝试
                fresh = self._mark_unreachable(account, group_name, send_target)
                if fresh:
                    self.log(
                        f"[{account}] 口令群「{group_name}」不可访问"
                        "（私密/已失效，本任务内跳过）"
                    )
                return
            self.log(f"[{account}] 发送口令失败（{group_name}）: {str(exc)[:120]}")
            self._emit(
                {
                    "type": "speak_failed",
                    "account": account,
                    "group": group_name,
                    "password": password,
                    "error": str(exc)[:120],
                    # 重试按钮需要原始发送目标与会话目录（消息中心里直接重发口令）
                    "target": str(send_target),
                    "session_dir": str(self.session_dir or "."),
                }
            )

    async def _resolve_invite_target(
        self, account: str, client: Any, invite_hash: str, invite_link: str
    ) -> Optional[int]:
        """私有邀请链接 → 真实 chat id（未加入则先加入）。

        CheckChatInvite 已加入时直接返回群组；未加入走 join_chat 后再查。
        审批类链接（JoinRequest）拿不到 chat 时返回 None。
        """
        try:
            from pyrogram import raw as _raw
            from pyrogram import utils as _utils

            r = await client.invoke(
                _raw.functions.messages.CheckChatInvite(hash=invite_hash)
            )
            chat = getattr(r, "chat", None)
            if chat is None:
                joined_chat = await client.join_chat(invite_link)
                self._emit(
                    {
                        "type": "join_success",
                        "account": account,
                        "chat": str(invite_link),
                        "kind": _join_kind(joined_chat),
                    }
                )
                await asyncio.sleep(3)
                r = await client.invoke(
                    _raw.functions.messages.CheckChatInvite(hash=invite_hash)
                )
                chat = getattr(r, "chat", None)
            if chat is None:
                return None
            # CheckChatInvite 的 chat 是 raw Chat/Channel（非 Peer），
            # 需按类型换算成带 -100 前缀的标记 id
            if isinstance(chat, _raw.types.Channel):
                return _utils.get_channel_id(chat.id)
            if isinstance(chat, _raw.types.Chat):
                return -chat.id
            return None
        except Exception as exc:
            if self._is_unreachable_target_error(exc):
                # 私密/失效邀请链接：重试不会成功，本任务内不再尝试
                self._mark_unreachable(account, invite_link)
            self._note_channels_full(account, exc, "加入私有邀请链接")
            logger.debug("私有邀请链接解析口令群失败", exc_info=True)
            return None

    async def _find_dialog_by_title(self, client: Any, title: str) -> Optional[int]:
        """按群名在账号已加入会话中精确匹配，返回 chat id（找不到返回 None）。"""
        target_title = (title or "").strip()
        if not target_title:
            return None
        try:
            async for dlg in client.get_dialogs(limit=300):
                chat = getattr(dlg, "chat", None)
                chat_title = (getattr(chat, "title", "") or "").strip()
                chat_id = getattr(chat, "id", None)
                if chat_title == target_title and chat_id is not None:
                    return chat_id
        except Exception:
            logger.debug("按群名遍历会话匹配口令群失败", exc_info=True)
        return None

    async def _is_member(self, client: Any, target: str) -> Optional[bool]:
        """检查当前账号是否已是 target 的成员。

        返回 True（已加入）/ False（未加入）/ None（无法判断，按未处理继续）。
        """
        try:
            await client.get_chat_member(target, "me")
            return True
        except Exception as exc:
            msg = str(exc).upper()
            if "NOT_PARTICIPANT" in msg or "USER_NOT_PARTICIPANT" in msg:
                return False
            return None  # 权限不足/无法解析等，交给 join 环节处理

    async def _ensure_monitor_membership(
        self, account: str, client: Any, chat: Any
    ) -> bool:
        """任务监控对象成员检查：账号未加入该频道/群组时自动尝试加入。

        每个账号 × 监控对象每次启动只尝试一次（_join_cache 去重，限流除外）；
        数字 chat_id 在账号未加入的情况下无法解析，优先用缓存的 @username
        兜底加入（公开频道/群组），两者都失败才记失败日志。
        返回 True 表示本轮因限流/配额等原因没能加入：该对象随后无法解析，
        扫描应按「未完成」处理而不是频道失败。
        """
        key = f"{account}|monitor|{str(chat).lower()}"
        if key in self._join_cache:
            return False
        # 该账号自动加入被限流暂停中：不消耗本次尝试机会，恢复后重试
        if self._join_paused(account):
            return True
        already = await self._is_member(client, chat)
        if already is True:
            self._join_cache.add(key)
            self._emit({"type": "join_resolved", "account": account, "chat": str(chat)})
            return False
        # 数字 chat_id 无法解析时无法直接 join，优先尝试 @username（公开频道）
        uname = self.chat_usernames.get(str(chat))
        candidates: List[Any] = []
        if uname:
            candidates.append(f"@{uname}")
        candidates.append(chat)
        return await self._join_monitor_candidates(
            account, client, chat, key, candidates
        )

    async def _join_monitor_candidates(
        self,
        account: str,
        client: Any,
        chat: Any,
        key: str,
        candidates: List[Any],
    ) -> bool:
        """逐个候选目标尝试加入监控对象；全部失败才记失败日志。

        返回 True 表示加入被限流/配额闸门挡住（本轮没加入成功，稍后重试有效）。
        """
        last_exc: Optional[Exception] = None
        blocked = False
        for cand in candidates:
            # 与消息链接加入共用同一闸门：配额/限流期间整体暂停，恢复后重试
            if not await self._join_ready(account, cand):
                blocked = True
                if self._invite_blocked(account, cand):
                    continue  # 仅邀请链接被限，继续试下一个候选（如 @username）
                return True
            self._note_join_attempt(account)
            try:
                joined = await client.join_chat(cand)
                title = str(getattr(joined, "title", "") or chat)
                self._join_cache.add(key)
                self.log(f"[{account}] 未加入监控对象「{title}」，已自动加入")
                self._emit(
                    {"type": "join_resolved", "account": account, "chat": str(chat)}
                )
                self._emit(
                    {
                        "type": "join_success",
                        "account": account,
                        "chat": str(chat),
                        "kind": _join_kind(joined),
                    }
                )
                return False
            except Exception as exc:
                last_exc = exc
                if self._monitor_join_error_handled(account, chat, key, exc):
                    # 限流触发的暂停：本轮没加入，恢复后重试；其它终态不算
                    return self._join_paused(account)
                # 其他失败（如数字 id 无法解析）：还有候选目标则继续尝试
        # 全部候选失败：区分网络异常 vs 真实失败
        if last_exc is not None and self._is_network_timeout(last_exc):
            # 网络临时异常：不记入持久化的「加入失败」提醒，允许下次重试
            logger.debug(
                "监控对象加入全部候选遇网络异常，跳过本轮：account=%s chat=%s err=%s",
                account,
                chat,
                str(last_exc)[:120],
            )
            return False
        if last_exc is None and blocked:
            # 所有候选都被加入闸门挡住（邀请链接限流等）：本轮根本没发出加入请求
            return True
        self._join_cache.add(key)
        self.log(
            f"[{account}] 自动加入监控对象 {chat} 失败: {str(last_exc)[:120]}"
            "（私有频道仅凭数字 chat_id 无法加入，请账号先加入一次或手动填写 @username）"
        )
        self._emit(
            {
                "type": "join_failed",
                "account": account,
                "chat": str(chat),
                "error": str(last_exc)[:120],
            }
        )
        return False

    def _monitor_join_error_handled(
        self, account: str, chat: Any, key: str, exc: Exception
    ) -> bool:
        """监控对象加入失败的分类处理。返回 True 表示已终态、停止尝试更多候选。"""
        msg = str(exc)
        if self._is_peer_flood(exc):
            self._block_peer_flood(account, f"加入监控对象 {chat}")
            self._join_cache.discard(key)  # 熔断不消耗尝试机会
            return True
        if self._note_channels_full(account, exc, f"加入监控对象 {chat}"):
            self._join_cache.add(key)  # 已满：本轮不再对该对象重试
            return True
        if "ALREADY_PARTICIPANT" in msg or "already" in msg.lower():
            self._join_cache.add(key)
            self._emit({"type": "join_resolved", "account": account, "chat": str(chat)})
            return True
        if "INVITE_REQUEST_SENT" in msg:
            self._join_cache.add(key)
            self.log(
                f"[{account}] 已提交加入 {chat} 的申请（私有群/频道，待管理员审批）"
            )
            self._emit({"type": "join_resolved", "account": account, "chat": str(chat)})
            return True
        if "FLOOD_WAIT" in msg or _is_transport_flood(exc):
            wait = self._flood_seconds(exc) or 60
            self._suspend_joins(account, wait, f"监控对象 {chat}")
            self._emit(
                {
                    "type": "join_failed",
                    "account": account,
                    "chat": str(chat),
                    "error": f"触发限流，需等待 {wait} 秒后重试",
                }
            )
            self._join_cache.discard(key)  # 限流不消耗尝试机会，恢复后重试
            return True
        if self._is_network_timeout(exc):
            # 网络临时异常：账号/频道本身没问题，允许下次重试，
            # 不消耗 _join_cache 尝试机会，不写入持久化的「加入失败」提醒。
            logger.debug(
                "监控对象加入触发网络异常，跳过本轮：account=%s chat=%s err=%s",
                account,
                chat,
                str(exc)[:120],
            )
            self._join_cache.discard(key)
            return True
        return False

    async def _append_recent_bot_messages(
        self, account: str, client: Any, username: str, candidates: List[Any]
    ) -> None:
        """拉取 bot 最新 4 条消息并入候选尾部（失败仅 debug 日志）。"""
        try:
            async for recent in client.get_chat_history(username, limit=4):
                candidates.append(recent)
                await self._check_win_message(account, client, username, recent)
        except Exception:
            logger.debug("拉取 bot 最新消息失败", exc_info=True)

    async def _handle_emoji_verification(
        self,
        account: str,
        client: Any,
        username: str,
        messages: List[Any],
    ) -> bool:
        """处理 bot 的「防脚本验证」（按正文顺序点击 emoji 回调按钮）。

        返回是否命中验证消息。按候选中最新一条验证消息的按钮顺序点击；
        解析不出顺序或缺按钮时不乱点（点错有冷却惩罚），只记日志。
        同一条验证消息进程内只点击一次，防止重发 start 后误点旧验证。
        """
        verify_msgs = [m for m in messages if is_emoji_verify_message(m)]
        if not verify_msgs:
            return False
        # 防脚本验证响应的是本次 start：取候选里最新一条，避免点到旧验证
        message = max(verify_msgs, key=lambda m: getattr(m, "id", 0) or 0)
        msg_key = f"{account}|{username}|{getattr(message, 'id', 0)}"
        if msg_key in self._emoji_verify_handled:
            return True
        self._emoji_verify_handled.add(msg_key)
        order = _extract_emoji_order(_message_text(message) or "")
        if not order:
            self.log(f"[{account}] @{username} 防脚本验证：未能解析点击顺序，跳过")
            return True
        targets = self._collect_verify_targets(account, username, message, order)
        if targets is None:
            return True
        self.log(f"[{account}] @{username} 防脚本验证：按顺序点击 {' → '.join(order)}")
        await self._click_verify_buttons(account, client, username, message, targets)
        return True

    async def _handle_math_verification(
        self,
        account: str,
        client: Any,
        username: str,
        messages: List[Any],
        param: str = "",
        attempt: int = 1,
    ) -> bool:
        """处理 bot 的「算术验证」（如 @mianfeichoujiang_bot）。

        start 后 bot 回复「请计算：18 + 9 = ？直接回复答案数字。」，需在私聊
        直接发送计算结果；题目随机变化，本地安全求值后回复。同一条验证消息
        进程内只回复一次，避免重发 start 后重复回复过期题目。
        bot 回复「验证过期」时重发一次 start 换取新题再答（attempt 限 2 次）。
        """
        verify_msgs = [m for m in messages if is_math_verify_message(m)]
        if not verify_msgs:
            return False
        # 取最新一条，避免候选中残留的上一次题目被当成本次验证
        message = max(verify_msgs, key=lambda m: getattr(m, "id", 0) or 0)
        msg_key = f"{account}|{username}|{getattr(message, 'id', 0)}"
        if msg_key in self._math_verify_handled:
            return True
        answer = math_verify_answer(message)
        if answer is None:
            self.log(f"[{account}] @{username} 算术验证：未能解析题目，跳过")
            return True
        self._math_verify_handled.add(msg_key)
        try:
            await client.send_message(username, answer)
        except Exception as exc:
            self.log(f"[{account}] @{username} 算术验证：回复 {answer} 失败: {exc}")
            return True
        self.log(f"[{account}] @{username} 算术验证：已回复答案 {answer}")
        await asyncio.sleep(2)
        fresh = await self._refresh_after_verify_reply(
            account, client, username, messages
        )
        latest = next((m for m in fresh if not getattr(m, "outgoing", False)), None)
        if attempt <= 1 and "验证过期" in (_message_text(latest) or ""):
            self.log(f"[{account}] @{username} 算术验证已过期，重发 start 换取新题")
            try:
                await self._start_bot(client, account, username, param)
            except Exception as exc:
                self.log(f"重新参与 @{username} 失败: {exc}")
                return True
            await asyncio.sleep(2)
            await self._refresh_after_verify_reply(account, client, username, messages)
            return await self._handle_math_verification(
                account, client, username, messages, param, attempt + 1
            )
        return True

    async def _refresh_after_verify_reply(
        self,
        account: str,
        client: Any,
        username: str,
        messages: List[Any],
    ) -> List[Any]:
        """验证回复后拉取 bot 最新消息并入候选（失败仅 debug 日志）。"""
        fresh: List[Any] = []
        try:
            async for recent in client.get_chat_history(username, limit=2):
                fresh.append(recent)
                messages.append(recent)
                await self._check_win_message(account, client, username, recent)
        except Exception:
            logger.debug("拉取验证回复后的 bot 消息失败", exc_info=True)
        return fresh

    def _collect_verify_targets(
        self, account: str, username: str, message: Any, order: List[str]
    ) -> Optional[List[Tuple[str, Any]]]:
        """按正文 emoji 顺序在键盘上匹配回调按钮；缺任一按钮返回 None（不乱点）。"""
        all_btns: List[Any] = []
        markup = getattr(message, "reply_markup", None)
        for row in getattr(markup, "inline_keyboard", None) or []:
            all_btns.extend(row or [])
        targets: List[Tuple[str, Any]] = []
        for emoji in order:
            match = next(
                (
                    btn
                    for btn in all_btns
                    if emoji in str(getattr(btn, "text", "") or "")
                    and getattr(btn, "callback_data", None)
                ),
                None,
            )
            if match is None:
                self.log(
                    f"[{account}] @{username} 防脚本验证：键盘上没有「{emoji}」按钮，"
                    "不乱点（点错会冷却），跳过"
                )
                return None
            targets.append((emoji, match))
        return targets

    async def _click_verify_buttons(
        self,
        account: str,
        client: Any,
        username: str,
        message: Any,
        targets: List[Tuple[str, Any]],
    ) -> None:
        """按匹配好的顺序逐个点击验证按钮；单个失败即止，模拟人工点击节奏。"""
        for emoji, btn in targets:
            if self._stop is not None and self._stop.is_set():
                return
            try:
                await client.request_callback_answer(
                    chat_id=username,
                    message_id=getattr(message, "id", None),
                    callback_data=btn.callback_data,
                )
            except Exception as exc:
                self.log(f"[{account}] @{username} 点击验证按钮「{emoji}」失败: {exc}")
                return
            # 模拟人工点击节奏，避免过快触发风控
            await asyncio.sleep(random.uniform(0.8, 1.6))

    async def _click_join_retry_button(
        self,
        account: str,
        client: Any,
        username: str,
        candidates: List[Any],
        param: str = "",
    ) -> Tuple[bool, bool]:
        """优先点击「我已加入/重试参与」按钮完成重试参与。

        部分抽奖 bot（如 @dbchoujiang123_bot）在要求加入频道后提示
        「需要再点一次 我已加入 重试参与」：这是 bot 设计的重试入口，
        点击比重发 start 少触发一轮防脚本验证。取候选中最新一条带该
        按钮的消息点击（callback 按钮），点击后刷新候选并核对回复。

        返回（是否已点击，参与是否完成）。已点击时无需再重发 start；
        点击失败返回（False, True），由调用方兜底重发 start。
        """
        for message in reversed(candidates):
            markup = getattr(message, "reply_markup", None)
            for row in getattr(markup, "inline_keyboard", None) or []:
                for btn in row or []:
                    text = str(getattr(btn, "text", "") or "")
                    if not any(kw in text for kw in JOIN_RETRY_BUTTON_KEYWORDS):
                        continue
                    if not getattr(btn, "callback_data", None):
                        continue
                    try:
                        answer = await client.request_callback_answer(
                            chat_id=username,
                            message_id=getattr(message, "id", None),
                            callback_data=btn.callback_data,
                        )
                        # 弹窗提示终态（抽奖已结束）＝不再跟进
                        popup = callback_answer_text(answer)
                        if popup and _POPUP_ENDED_RE.search(popup):
                            self._note_ended(account, username)
                            self.log(
                                f"[{account}] @{username} 弹窗提示「{popup[:40]}」，"
                                "抽奖已结束，跳过后续跟进"
                            )
                            return True, True
                        self.log(
                            f"[{account}] 已点击 @{username} 的重试按钮「{text}」"
                            "（我已加入，重试参与）"
                        )
                        await asyncio.sleep(2)
                        await self._append_recent_bot_messages(
                            account, client, username, candidates
                        )
                        return True, await self._verify_after_click(
                            account, client, username, candidates, param=param
                        )
                    except Exception as exc:
                        self.log(
                            f"点击 @{username} 重试按钮失败，改用重发 start: {exc}"
                        )
                        return False, True
        return False, True

    async def _click_confirm(
        self,
        account: str,
        client: Any,
        username: str,
        start_msg: Any,
        param: str = "",
        source_message: Any = None,
    ) -> Tuple[bool, str]:
        """start 后跟进：自动加入 bot 消息中的频道（若开启），并点确认按钮。

        返回（是否完成，未完成原因）：completed=False 表示 bot 要求加入频道
        但本次未生效（加入被暂停、点击超时、点击后仍要求先加入等），原因
        字符串用于把上层 [未参与] 日志与真实故障对齐；completed=True 时
        原因为空。bot 回复/弹窗报「已结束」属终态，返回
        (False, CONFIRM_REASON_ENDED) 交给上层按已结束处理——此前这里返回
        True，会被 _handle_start_reply 记成 [已参与]（假成功）。
        """
        ended, candidates = self._initial_confirm_candidates(
            account, username, start_msg, source_message
        )
        if ended:
            return False, CONFIRM_REASON_ENDED
        if self.confirm_wait > 0:
            if await self._poll_confirm_candidates(
                account, client, username, candidates
            ):
                return False, CONFIRM_REASON_ENDED
        # 「防脚本验证」（如 @dbchoujiang123_bot）：按正文顺序点击 emoji 按钮
        # 完成人机校验，再刷新候选，让后续加入/确认流程看到验证后的消息
        await self._refresh_candidates_after_verification(
            account, client, username, candidates, param
        )
        # 关闭自动加群时不会走 _auto_join_and_restart，这里必须先有默认值，
        # 否则后面读取会触发 UnboundLocalError（机器人类型任务即此路径）
        had_join_targets = False
        if self.auto_join:
            # 多轮循环：一次 start 后 bot 可能要求加入多个频道（如 @lycj_bot
            # 每轮 start 只露出一个前置频道），必须在单次 _click_confirm 内
            # 循环「扫目标→加入→重发 start」直到 bot 不再有新加入要求，否则
            # 要靠多轮任务扫描才能跑完所有前置频道，效率极低且易错过开奖。
            # _join_cache 保证同一 target 不会重复尝试加入；did_join 在本轮
            # 没真加入任何新频道时为 False（哪怕 had_join_targets 因旧消息
            # 残留仍为 True），配合硬上限防止 bot 无限循环或 FakeClient 类
            # 测试场景死循环。
            _MAX_AUTO_JOIN_ROUNDS = 5
            for _round in range(_MAX_AUTO_JOIN_ROUNDS):
                (
                    stop,
                    did_join,
                    had_join_targets,
                    candidates,
                    block_reason,
                ) = await self._auto_join_and_restart(
                    account, client, username, param, source_message, candidates
                )
                # 未完成原因优先于 stop 判定：重试按钮路径会同时给出
                # stop=True 与原因，先看 stop 会把「点了重试按钮但 bot 仍
                # 要求加入」当成完成、记成假成功
                if block_reason:
                    return False, (
                        block_reason
                        if isinstance(block_reason, str)
                        else "自动加入被限流/配额阻塞，参与未完成"
                    )
                if stop:
                    return True, ""
                # 本轮没有真的加入任何新频道：要么 bot 不再出新需求，
                # 要么候选都是旧消息残留但已全被 join_cache 挡住，两种
                # 情况都应该退出循环，交给后续点确认按钮流程兜底。
                if not did_join:
                    break
            else:
                # 达到硬上限仍在加新频道（罕见）：记录熔断日志但不崩，
                # 继续尝试点按钮（可能已满足，也可能失败——由后续链路兜底）
                self.log(
                    f"[{account}] @{username} 连续 {_MAX_AUTO_JOIN_ROUNDS} 轮仍在"
                    f"加入新频道，强制结束跟进"
                )
        stop_set = self._stop is not None and self._stop.is_set()
        if had_join_targets and not stop_set:
            # 加入频道后稍等再点确认按钮，给 bot 侧成员状态同步留时间，
            # 避免「立刻参加抽奖」点了却因身份未同步而不生效
            await asyncio.sleep(5)
        return await self._click_first_confirm_button(
            account, client, username, candidates, param
        )

    def _initial_confirm_candidates(
        self,
        account: str,
        username: str,
        start_msg: Any,
        source_message: Any,
    ) -> Tuple[bool, List[Any]]:
        candidates: List[Any] = []
        # bot 回复优先于原始抽奖帖：原始帖里的「👉参与抽奖👈」多是带 start
        # 参数的入口链接，点它只是再发一次 start、bot 又回一张同样的卡片，
        # 永远点不到真正的报名按钮；只有 bot 回复里的 callback 按钮才是
        # 报名动作（曾因此把「点击后回复仍是入口卡片」误记成已参与）
        if start_msg is not None:
            candidates.append(start_msg)
            # bot 直接回复「已结束」（活动提前结束）＝终态，立即返回，
            # 不轮询、不加入、不重发 start
            if reply_says_ended(start_msg):
                # 熔断计数统一在 _handle_start_ended 里做，这里只负责识别终态，
                # 避免同一事件被计两次（3 次熔断会因此提前到 2 次触发）
                self.log(f"[{account}] @{username} 回复抽奖已结束，跳过后续跟进")
                return True, candidates
        # 原始抽奖帖参与条件中的频道（如「加入：xx 频道」）与 bot 回复一并进行提取，
        # 否则只覆盖 bot 回复会漏加原始帖列出的频道
        if source_message is not None:
            candidates.append(source_message)
        return False, candidates

    async def _poll_confirm_candidates(
        self, account: str, client: Any, username: str, candidates: List[Any]
    ) -> bool:
        """轮询 bot 最新消息直到出现确认按钮/验证；返回是否因已结束而中止。"""
        # 按 confirm_wait 换算固定轮询次数（而非读墙钟）：总等待时长不变，
        # 但不再依赖真实时间流逝，单测注入 no-op sleep 时行为完全确定
        poll_times = max(1, int(round(self.confirm_wait / 1.5)))
        for _ in range(poll_times):
            await asyncio.sleep(1.5)
            fresh: List[Any] = []
            try:
                async for recent in client.get_chat_history(username, limit=4):
                    fresh.append(recent)
                    await self._check_win_message(account, client, username, recent)
            except Exception:
                logger.debug("轮询拉取 bot 最新消息失败", exc_info=True)
            candidates.extend(fresh)
            # 仅核对最新一条（get_chat_history 按新到旧返回）：
            # 会话里历史遗留的旧「已结束」回复不应误杀本次参与
            if fresh and reply_says_ended(fresh[0]):
                # 同上：终态计数由 _handle_start_ended 统一处理
                self.log(f"[{account}] @{username} 回复抽奖已结束，跳过后续跟进")
                return True
            # 只有出现 callback 报名按钮才提前结束轮询：入口卡片的 URL
            # 按钮只等于「再发一次 start」，bot 常在 /start 后先回入口卡片、
            # 稍后才发带「立刻参加抽奖」callback 的卡片（@lotterybestbot
            # 即如此）。看到 URL 按钮就 break 会让后续流程一直点入口，
            # 真正的报名按钮永远进不了候选（日志表现：反复「仍是入口卡片」）
            if any(self._find_callback_confirm_button(m) for m in candidates):
                break
            # 防脚本验证/算术验证消息没有确认按钮：提前结束轮询交给验证处理
            if any(is_emoji_verify_message(m) for m in candidates) or any(
                is_math_verify_message(m) for m in candidates
            ):
                break
        return False

    async def _refresh_candidates_after_verification(
        self,
        account: str,
        client: Any,
        username: str,
        candidates: List[Any],
        param: str = "",
    ) -> None:
        handled = await self._handle_math_verification(
            account, client, username, candidates, param
        )
        if not handled:
            handled = await self._handle_emoji_verification(
                account, client, username, candidates
            )
        if handled:
            await asyncio.sleep(2)
            await self._append_recent_bot_messages(
                account, client, username, candidates
            )

    async def _auto_join_and_restart(
        self,
        account: str,
        client: Any,
        username: str,
        param: str,
        source_message: Any,
        candidates: List[Any],
    ) -> Tuple[bool, bool, bool, List[Any], str]:
        """自动加入候选消息中的目标，必要时重发 start。

        返回（是否应直接结束跟进，本轮是否实际加入了新频道，
        当前是否仍存在加入目标，更新后的候选，
        跟进未完成的原因（空串＝未被阻塞））。
        did_join 与 had_join_targets 分离：前者仅在本轮真的执行了
        新加入时为 True（join_cache 挡住的不计），后者反映 candidates
        中是否还存在未处理的加入要求（可能只是旧消息残留）。
        """
        did_join, had_join_targets, blocked = await self._auto_join_candidates(
            account, client, username, candidates
        )
        if had_join_targets and blocked:
            # 加入被暂停时重发 start/点按钮都不会生效（bot 仍判定未加入），
            # 还会白白消耗一次 start 并触发重复按钮跳过；直接按未完成返回，
            # 由上层归还名额且不记「已参与」，等恢复后重试。
            # 原因必须如实说明：解析限流/整批冷却/配额都会被归到同一分支，
            # 只报「网络异常或已达加入配额」会让用户误判为网络问题
            reason = self._join_block_reason(account) or (
                "自动加入未完成（网络异常或已达加入配额）"
            )
            self.log(
                f"[{account}] @{username} 需要加入频道才能参与，但{reason}，"
                "本次跳过，稍后重试"
            )
            return (False, did_join, had_join_targets, candidates, reason)
        if did_join:
            # 加入后稍等，再拉一轮消息（bot 可能更新了按钮/提示）
            await asyncio.sleep(3)
            try:
                async for recent in client.get_chat_history(username, limit=4):
                    candidates.append(recent)
                    await self._check_win_message(account, client, username, recent)
            except Exception:
                logger.debug("加入频道后拉取 bot 最新消息失败", exc_info=True)
        # 帖内口令任务：加入完成后按 bot 清单定位口令群组并发送口令，
        # 发送后的重发 start（下方）让 bot 核验口令达标
        await self._send_password_tasks(
            account, client, username, source_message, candidates
        )
        # 通用策略：多数抽奖 bot 要求「先加入频道再点一次抽奖」——
        # bot 消息里出现过加入要求时，加入校验完成后优先点
        # 「我已加入/重试参与」按钮完成重试（bot 设计的重试入口）；
        # 没有该按钮时兜底重发一次 start 完成参与（此前可能已全部
        # 加入过，不必本次有新加入）。注意：只有本轮真加入了新频道
        # （did_join=True）才重发 start——bot 判定身份需要新的 start
        # 触发；旧消息残留被 join_cache 挡住（did_join=False）不算。
        # 有加入申请刚提交、还在等管理员审批：账号还不是成员，此时发 start
        # 或点按钮注定被 bot 拒回「仍需加入」，直接跳过本轮参与，审批后再试
        if had_join_targets and self._account_join_pending(account):
            self.log(
                f"[{account}] @{username} 加入申请待管理员审批，本次跳过参与"
                "（审批通过后自动重试）"
            )
            return (
                False,
                did_join,
                had_join_targets,
                candidates,
                "加入申请待管理员审批（审批通过后重试）",
            )
        if had_join_targets and did_join:
            retried, retry_completed = await self._click_join_retry_button(
                account, client, username, candidates, param=param
            )
            if retried:
                return (
                    True,
                    did_join,
                    had_join_targets,
                    candidates,
                    (
                        ""
                        if retry_completed
                        else "点击「我已加入/重试参与」按钮后 bot 仍未确认参与"
                    ),
                )
            self.log(f"[{account}] @{username} 要求加入频道后重新参与，再次发送 start")
            stop, had_join_targets, candidates = await self._restart_after_join(
                account, client, username, param, candidates, had_join_targets
            )
            return stop, did_join, had_join_targets, candidates, ""
        if bot_policy(username).restart_after_join and did_join:
            # 强制名单：本轮真加入了频道时（did_join=True），
            # 额外重发一次 start 让 bot 校验参与资格（即使 bot 消息里没有
            # 显式加入要求）。LotteryBestBot 之类有清单的 bot 会因上面
            # had_join_targets 分支已触发过 start，这里天然跳过；
            # realsaberbot 这类完全不发加入要求的 bot，did_join=False 也
            # 跳过（它通常也没什么好加的）。
            self.log(f"[{account}] @{username} 加入校验完成，重新发送 start")
            stop, had_join_targets, candidates = await self._restart_after_join(
                account, client, username, param, candidates, had_join_targets
            )
            return stop, did_join, had_join_targets, candidates, ""
        return False, did_join, had_join_targets, candidates, ""

    async def _auto_join_candidates(
        self, account: str, client: Any, username: str, candidates: List[Any]
    ) -> Tuple[bool, bool, bool]:
        did_join = False
        had_join_targets = False
        blocked = False
        for message in candidates:
            # 排除指向当前 bot 自身的 t.me 链接（按钮「点击参与抽奖」等）：
            # 那是参与入口不是加入目标，交给下方 URL 按钮点击逻辑处理
            join_targets = [
                t
                for t in extract_channel_targets(message)
                if str(t).lower().lstrip("@") != username.lower()
            ]
            if join_targets or (
                bot_policy(username).join_status_checklist
                and extract_join_status_targets(message)
            ):
                had_join_targets = True
            joined, message_blocked = await self._join_from_message(
                account, client, username, message
            )
            if joined:
                did_join = True
            if message_blocked:
                blocked = True
        return did_join, had_join_targets, blocked

    async def _restart_after_join(
        self,
        account: str,
        client: Any,
        username: str,
        param: str,
        candidates: List[Any],
        had_join_targets: bool,
    ) -> Tuple[bool, bool, List[Any]]:
        stop, candidates = await self._restart_start_and_refresh(
            account, client, username, param, candidates
        )
        return stop, had_join_targets, candidates

    async def _restart_start_and_refresh(
        self,
        account: str,
        client: Any,
        username: str,
        param: str,
        candidates: List[Any],
    ) -> Tuple[bool, List[Any]]:
        """重发 start 并刷新候选；返回（是否中止后续跟进，更新后的候选）。

        bot 终态回复或触发 FLOOD_WAIT 时返回 True 中止，避免继续打同一个 bot。
        """
        try:
            restart_msg = await self._start_bot(client, account, username, param)
            if restart_msg is not None and reply_says_ended(restart_msg):
                # 加入期间活动提前结束，bot 终态回复，不再点按钮
                self._note_ended(account, username)
                self.log(f"[{account}] @{username} 回复抽奖已结束，跳过后续跟进")
                return True, candidates
            # 重发 start 后：新回复与最新历史优先；重发前的消息保留在
            # 候选末尾兜底——部分 bot（如百宝箱抽奖「全部关注后请点击
            # 重新参与抽奖」）对重复 start 不再回复带按钮的新消息，
            # 只有原消息上的「重新参与抽奖」按钮可点
            pre_restart = candidates
            candidates = [restart_msg] if restart_msg is not None else []
            await asyncio.sleep(2)
            async for recent in client.get_chat_history(username, limit=4):
                candidates.append(recent)
                await self._check_win_message(account, client, username, recent)
            candidates.extend(pre_restart)
            # 重发 start 可能再次触发防脚本/算术验证：完成后刷新候选
            handled = await self._handle_math_verification(
                account, client, username, candidates, param
            )
            if not handled:
                handled = await self._handle_emoji_verification(
                    account, client, username, candidates
                )
            if handled:
                await asyncio.sleep(2)
                await self._append_recent_bot_messages(
                    account, client, username, candidates
                )
        except Exception as exc:
            # 限流也走统一登记（计数 + bot 级暂停 + 冷却落盘），并中止后续跟进
            if self._record_flood(account, username, param, "", exc, label="重新参与"):
                return True, candidates
            self.log(f"重新参与 @{username} 失败: {exc}")
        return False, candidates

    async def _click_first_confirm_button(
        self,
        account: str,
        client: Any,
        username: str,
        candidates: List[Any],
        param: str = "",
    ) -> Tuple[bool, str]:
        """找到并处理确认按钮；返回（参与是否真正完成，未完成原因）。

        优先在所有候选消息里找 callback 报名按钮（「立刻参加抽奖」），
        全部候选都没有 callback 时才退回 URL 入口按钮（「👉 点击参与抽奖」）。
        按候选顺序遇到第一个按钮就点，会先点入口卡片的 URL 按钮 → bot 又回
        一张同样的入口卡片，真正的报名按钮永远点不到（@lotterybestbot 的
        真实失败链路：20:09:23 点入口 → 20:09:29 仍是入口卡片）。
        """
        if self._flood_paused(account, username):
            return True, ""  # 该 bot 已被限流，暂停期内不再发起任何 start/点击
        if self._click_failed_paused(account, username):
            # 按钮刚点击失败（超时/网络异常），冷却期内不重复点击
            return False, "确认按钮点击失败后的冷却期内，跳过本次点击"
        url_fallback: Optional[Tuple[Any, Any]] = None
        for message in candidates:
            btn = self._find_confirm_button(message)
            if btn is None:
                continue
            if getattr(btn, "callback_data", None):
                stop, completed, reason = await self._try_confirm_button(
                    account, client, username, message, btn, candidates, param
                )
                if stop:
                    return completed, reason
                continue
            if url_fallback is None:
                url_fallback = (message, btn)
        if url_fallback is not None:
            _, completed, reason = await self._try_confirm_button(
                account,
                client,
                username,
                url_fallback[0],
                url_fallback[1],
                candidates,
                param,
            )
            return completed, reason
        # 没有任何可点按钮时不能直接记成功：若 bot 最新回复是「需加入」清单
        # 且只剩下名称、解析不到可加入链接，说明无法加入也无法报名，
        # 按不可操作处理（上层标记未参与 + 冷却 + 推送提醒）
        for message in candidates:
            if has_unactionable_checklist(message) and JOIN_REQUIRED_POPUP_RE.search(
                _message_text(message) or ""
            ):
                return False, CONFIRM_REASON_UNACTIONABLE
        return True, ""

    async def _click_callback_after_restart(
        self,
        account: str,
        client: Any,
        username: str,
        candidates: List[Any],
        param: str = "",
    ) -> Optional[Tuple[bool, bool, str]]:
        """重发 start 后，从 bot 新回复里找 callback 报名按钮并点击一次。

        @lotterybestbot 这类 bot 的入口卡片只有「👉 点击参与抽奖」URL 按钮，
        真正的报名按钮「立刻参加抽奖」在随后的新卡片里。旧流程重发 start 后
        直接核对，读到入口卡片就判「仍是参与入口卡片」，永远点不到报名按钮。
        返回 None 表示新回复里没有 callback 按钮，交给通用核对兜底。
        """
        checked_ids = {getattr(m, "id", None) for m in candidates if m is not None}
        # 等待轮数按 confirm_wait 换算，但最多 3 轮（≤4.5 秒）：
        # 真正的报名卡片紧跟 start 回复，等太久只会拖慢整轮扫描
        rounds = min(3, max(1, int(round(self.confirm_wait / 1.5))))
        for _ in range(rounds):
            await asyncio.sleep(1.5)
            fresh: List[Any] = []
            try:
                async for recent in client.get_chat_history(username, limit=4):
                    fresh.append(recent)
                    await self._check_win_message(account, client, username, recent)
            except Exception:
                logger.debug("重发 start 后拉取 bot 回复失败", exc_info=True)
                continue
            candidates.extend(fresh)
            if fresh and reply_says_ended(fresh[0]):
                self.log(f"[{account}] @{username} 回复抽奖已结束，跳过后续跟进")
                return True, False, CONFIRM_REASON_ENDED
            for message in sorted(
                fresh, key=lambda m: getattr(m, "id", 0) or 0, reverse=True
            ):
                if getattr(message, "id", None) in checked_ids:
                    continue
                checked_ids.add(getattr(message, "id", None))
                btn = self._find_callback_confirm_button(message)
                if btn is None:
                    continue
                return await self._try_confirm_button(
                    account, client, username, message, btn, candidates, param
                )
        return None

    async def _try_confirm_button(
        self,
        account: str,
        client: Any,
        username: str,
        message: Any,
        btn: Any,
        candidates: List[Any],
        param: str = "",
    ) -> Tuple[bool, bool, str]:
        """处理单个确认按钮；返回（是否结束整个跟进流程，参与是否完成，未完成原因）。"""
        try:
            if getattr(btn, "callback_data", None):
                answer = await client.request_callback_answer(
                    chat_id=username,
                    message_id=message.id,
                    callback_data=btn.callback_data,
                )
                # 抽奖结束后部分 bot 只弹窗提示、不发新消息：读弹窗文案，
                # 命中终态即返回，不进入回复核对（避免误读旧消息）
                popup = callback_answer_text(answer)
                if popup and _POPUP_ENDED_RE.search(popup):
                    self.log(
                        f"[{account}] @{username} 弹窗提示「{popup[:40]}」，"
                        "抽奖已结束，跳过后续跟进"
                    )
                    return True, False, CONFIRM_REASON_ENDED
                if popup and _POPUP_SUCCESS_RE.search(popup):
                    # 部分 bot 只弹窗确认、不再发新消息：弹窗即成功凭据，
                    # 否则后续核对读不到新回复会把成功误判成未完成
                    self.log(f"@{username} 参与成功（弹窗：{popup[:40]}）")
                    return True, True, ""
                self.log(self._format_confirm_button_log(username, btn.text))
                completed = await self._verify_after_click(
                    account, client, username, candidates, param=param
                )
                return (
                    True,
                    completed,
                    (
                        ""
                        if completed
                        else "点击后 bot 未确认参与（仍要求加入或未回复）"
                    ),
                )
            # URL 按钮：仅当链接指向同一 bot（含/不含 start 参数）时才「点击」
            # （等同按链接参数重发 start 完成参与），其他链接一律不碰
            url_btn = str(getattr(btn, "url", "") or "").strip()
            link = parse_bot_start_link(url_btn)
            plain_same_bot = False
            if link is None:
                m = _TME_RE.search(url_btn)
                if m and not (m.group("rest") or ""):
                    plain_same_bot = m.group("name").lower() == username.lower()
            if link is not None and link[0].lower() == username.lower():
                # 参数与本次已发的 start 相同也照样再发一次：百宝箱这类 bot
                # 要求「加入频道后重新参与」，加入生效后正是这次 start 才真正
                # 报名成功，跳过会导致显示已参与、实际没进抽奖
                await self._start_bot(client, account, username, link[1])
                self.log(
                    f"已点击 @{username} 的参与按钮「{btn.text}」（按链接参数重新参与）"
                )
                follow = await self._click_callback_after_restart(
                    account, client, username, candidates, param
                )
                if follow is not None:
                    return follow
                completed = await self._verify_after_click(
                    account, client, username, candidates, param=param
                )
                return (
                    True,
                    completed,
                    (
                        ""
                        if completed
                        else "点击后 bot 未确认参与（仍要求加入或未回复）"
                    ),
                )
            if plain_same_bot:
                await self._start_bot(client, account, username, "")
                self.log(f"已点击 @{username} 的参与按钮「{btn.text}」（重发 start）")
                follow = await self._click_callback_after_restart(
                    account, client, username, candidates, param
                )
                if follow is not None:
                    return follow
                completed = await self._verify_after_click(
                    account, client, username, candidates, param=param
                )
                return (
                    True,
                    completed,
                    (
                        ""
                        if completed
                        else "点击后 bot 未确认参与（仍要求加入或未回复）"
                    ),
                )
        except Exception as exc:
            # 限流同样登记（计数 + bot 级暂停 + 冷却落盘），避免异常被吞后
            # 继续对同一个 bot 发请求把短限流拖成小时级。
            # 限流按未完成返回：completed=True 会被上层记「已参与」，覆盖
            # _record_flood 刚写入的 flood_wait 冷却记录造成假成功；bot 级
            # 熔断已登记，重试等冷却结束。
            if self._record_flood(
                account, username, param, "", exc, label="点击确认按钮"
            ):
                return True, False, "点击确认按钮触发限流（该 bot 已进入冷却）"
            # 网络超时（如 @Lottery_2_bot 首次报名要逐个校验多个频道身份，
            # 回调答复常超过 15 秒而抛超时）：点击可能已在 bot 侧生效，
            # bot 稍后会补发「参加抽奖成功…」新消息。直接按失败处理会漏记
            # 参与并进入冷却，日志显示未参与但实际已报名，故先短轮询核对；
            # 仍无凭据时再点一次同一按钮拿明确答复（@lotteryBa_bot 这类
            # 慢 bot 第一次答复超时、实际已参与，二次点击会立刻回「已参与」
            # 弹窗，避免把成功误报成失败）。
            if self._is_network_timeout(exc):
                if await self._confirm_after_timeout(
                    account, client, username, message
                ):
                    return True, True, ""
                retried = await self._retry_confirm_after_timeout(
                    account, client, username, message, btn, candidates, param
                )
                if retried is not None:
                    return True, retried[0], retried[1]
            # 非限流异常（超时/网络抖动/RPC 偶发故障）：按钮点击实际没成功，
            # 必须返回 completed=False，让上层走 _handle_join_blocked 归还
            # 名额并保留重试可能。绝不能记「已参与」持久化记录，否则下一轮
            # 扫描会把它当真成功跳过，参与请求彻底丢失。
            self._click_failed_until[self._flood_key(account, username)] = (
                time.monotonic() + CLICK_FAILURE_COOLDOWN
            )
            self.log(
                f"点击 @{username} 确认按钮失败: {exc}"
                f"（{CLICK_FAILURE_COOLDOWN} 秒内不再重试该 bot）"
            )
            return True, False, f"点击确认按钮失败：{str(exc)[:80]}"
        return False, True, ""

    @staticmethod
    def _format_confirm_button_log(username: str, text: str) -> str:
        """按钮文字含「已参加」= bot 已确认参与成功，日志按成功口径输出。"""
        if "已参加" in text:
            return f"@{username} 参与成功（{text}）"
        return f"已点击 @{username} 的确认按钮「{text}」"

    def _emit_speech_tasks(self, account: str, bot_username: str, message: Any) -> None:
        """报名成功回复中的发言数任务 → 消息中心提醒（还需发言条数）。

        回复里写明开奖时间且已过＝抽奖结束，再提醒发言已无意义，直接跳过；
        未过期时把开奖时间与标题快照一并带上，消息中心据此在开奖后自动清理。
        """
        tasks = extract_speech_tasks(message)
        if not tasks:
            return
        draw = parse_draw_date(_message_text(message))
        if draw is not None and draw < datetime.now():
            return
        title = extract_giveaway_title(message)
        match = _giveaway_title(message)
        expire = _draw_expire_iso(draw)
        for group, required in tasks:
            self._emit(
                {
                    "type": "speech_required",
                    "account": account,
                    "bot": bot_username,
                    "title": title,
                    "match": match,
                    "expire": expire,
                    "group": group,
                    "required": required,
                }
            )

    def _emit_source_speech_tasks(
        self, account: str, message: Any, links: list
    ) -> None:
        """扫描到原帖即推送发言数任务提醒（不等参与成功）。

        双向账号无法在群里发言，不建任务；title/bot 口径与报名成功清单
        的 _emit_speech_tasks 一致，消息中心按同键去重不重复弹窗。
        原帖已过开奖时间时不再建提醒（置顶路径此前没有过期检查，会留下
        永远无法完成的发言任务）。
        """
        if account in self.two_way_accounts:
            return
        tasks = extract_speech_tasks(message)
        if not tasks:
            return
        draw = parse_draw_date(_message_text(message))
        if draw is not None and draw < datetime.now():
            return
        title = extract_giveaway_title(message)
        match = _giveaway_title(message)
        bot = str(links[0][0]) if links else ""
        expire = _draw_expire_iso(draw)
        for group, required in tasks:
            self._emit(
                {
                    "type": "speech_required",
                    "account": account,
                    "bot": bot,
                    "title": title,
                    "match": match,
                    "expire": expire,
                    "group": group,
                    "required": required,
                }
            )

    async def _confirm_after_timeout(
        self, account: str, client: Any, username: str, message: Any
    ) -> bool:
        """点击回调超时后兜底核对：bot 可能已受理并补发成功消息。

        @Lottery_2_bot 这类 bot 首次报名要逐个校验多个频道成员身份，
        GetBotCallbackAnswer 常要 10 秒以上，超过客户端超时直接抛错；
        但点击在 bot 侧已生效，稍后会发「参加抽奖成功…抽奖编号…」。
        只认被点击消息之后的新消息，避免把历史成功误当本次结果；
        bot 也可能原地编辑被点击的卡片（按钮改成「已参加」、正文补
        「参与成功」），同一条消息的内容变化同样是本次点击生效的凭据。
        """
        clicked_id = int(getattr(message, "id", 0) or 0)
        clicked_text = _message_text(message) or ""
        clicked_buttons = _button_texts(message)
        # 慢校验 bot 的回调答复本身可能要数十秒，成功消息来得更晚，
        # 核对窗口相应放宽（短 bot 仍用 4×3 秒，避免无谓空等）
        if bot_policy(username).callback_timeout is not None:
            attempts, interval = 6, 5.0
        else:
            attempts, interval = 4, 3.0
        for _ in range(attempts):
            await asyncio.sleep(interval)
            if self._stop is not None and self._stop.is_set():
                return False
            try:
                async for item in client.get_chat_history(username, limit=6):
                    if getattr(item, "outgoing", False):
                        continue
                    item_id = int(getattr(item, "id", 0) or 0)
                    text = _message_text(item) or ""
                    if item_id == clicked_id:
                        # 被点击卡片被 bot 原地编辑：正文出现成功文案，或
                        # 按钮被改成「已参加/已参与」，都说明点击已生效
                        buttons = _button_texts(item)
                        edited = text != clicked_text or buttons != clicked_buttons
                        if edited and (
                            _text_says_click_success(text)
                            or any(
                                _text_says_click_success(btn)
                                for btn in buttons - clicked_buttons
                            )
                        ):
                            flat = " ".join(str(text).split())[:40]
                            self.log(
                                f"@{username} 参与成功"
                                f"（{flat or '按钮已变更为已参与'}）"
                            )
                            return True
                        continue
                    if item_id <= clicked_id:
                        continue
                    if reply_says_signup_success(item) or _text_says_click_success(
                        text
                    ):
                        flat = " ".join(str(text).split())[:40]
                        self.log(f"@{username} 参与成功（{flat}）")
                        return True
            except Exception:
                logger.debug("点击超时后核对 bot 回复失败", exc_info=True)
        return False

    async def _retry_confirm_after_timeout(
        self,
        account: str,
        client: Any,
        username: str,
        message: Any,
        btn: Any,
        candidates: List[Any],
        param: str = "",
    ) -> Optional[Tuple[bool, str]]:
        """超时后再点一次同一回调按钮，返回（是否完成，未完成原因）。

        首次点击超时多半只是 bot 的答复没在时限内回来（点击已在 bot 侧
        生效）：此时二次点击通常立刻返回「已参与/参与成功」弹窗，能把
        「实际已报名、界面显示未参与」的假失败纠正过来。若首次点击确实
        没生效，这次点击就是一次正常报名。两次都拿不到明确结果才按失败
        处理。返回 None 表示仍无法判定，交给失败兜底与冷却。
        """
        await asyncio.sleep(3)
        if self._stop is not None and self._stop.is_set():
            return None
        try:
            answer = await client.request_callback_answer(
                chat_id=username,
                message_id=message.id,
                callback_data=btn.callback_data,
            )
        except Exception as exc:
            if self._record_flood(
                account, username, "", "", exc, label="重试点击确认按钮"
            ):
                return False, "点击确认按钮触发限流（该 bot 已进入冷却）"
            logger.debug("超时后重试点击确认按钮失败", exc_info=True)
            return None
        popup = callback_answer_text(answer)
        if popup and _POPUP_ENDED_RE.search(popup):
            self.log(
                f"[{account}] @{username} 弹窗提示「{popup[:40]}」，"
                "抽奖已结束，跳过后续跟进"
            )
            return False, CONFIRM_REASON_ENDED
        if popup and _POPUP_FAILED_RE.search(popup):
            self.log(f"@{username} 参与未成功（弹窗：{popup[:40]}）")
            return False, "点击后参与未成功（发言数/反馈数等条件未达标）"
        if popup and _text_says_click_success(popup):
            self.log(f"@{username} 参与成功（弹窗：{popup[:40]}）")
            return True, ""
        if popup and JOIN_REQUIRED_POPUP_RE.search(popup):
            self.log(f"@{username} 参与条件未满足（弹窗：{popup[:40]}）")
            return False, "参与条件未满足（未加入指定对象），未参与成功"
        completed = await self._verify_after_click(
            account, client, username, candidates, param=param
        )
        if completed:
            return True, ""
        return False, "点击后 bot 未确认参与（仍要求加入或未回复）"

    async def _wait_signup_success(
        self, account: str, client: Any, username: str
    ) -> bool:
        """bot 回显抽奖详情后的短轮询：慢校验 bot 的成功回复可能晚几秒到。

        只认被点回复之后新到的 bot 消息中的报名成功文案；轮询结束仍未见
        成功回复返回 False（本次不记已参与，留给下一轮重试）。
        """
        for _ in range(3):
            await asyncio.sleep(3)
            if self._stop is not None and self._stop.is_set():
                return False
            try:
                async for item in client.get_chat_history(username, limit=4):
                    if getattr(item, "outgoing", False):
                        continue
                    text = str(_message_text(item) or "")
                    if "已参加" in text or reply_says_signup_success(item):
                        flat = " ".join(text.split())[:40]
                        self.log(f"@{username} 参与成功（{flat}）")
                        return True
            except Exception:
                logger.debug("轮询报名成功回复失败", exc_info=True)
        return False

    async def _verify_after_click(
        self,
        account: str,
        client: Any,
        username: str,
        candidates: Optional[List[Any]] = None,
        param: str = "",
        allow_join_retry: bool = True,
    ) -> bool:
        """点击确认/参与按钮后核对 bot 回复，把结果写进日志（不再盲点）。

        返回 False 表示本次点击未生效（bot 仍要求先加入频道、对本次操作
        没有回复、最新消息只是自己发出的 /start，或仅回显抽奖详情而未给出
        报名确认）；其余情况返回 True（成功、终态或无法判定，沿用原来的
        完成口径）。
        """
        try:
            await asyncio.sleep(3)
            if self._stop is not None and self._stop.is_set():
                return True
            recent: List[Any] = []
            async for item in client.get_chat_history(username, limit=4):
                recent.append(item)
            if not recent:
                return True
            # 「您已成功报名抽奖（未达标）…发言数大于 N 条 ❌」不一定恰好是
            # 最新一条（其后可能还有自己重发的 /start、bot 的其他回复），
            # 只看最新一条会漏掉：逐条扫描近期 bot 回复，凡解析出发言任务
            # 即推提醒（消息中心按账号|bot|群组|条数|标题去重，不重复弹窗）
            for item in recent:
                if getattr(item, "outgoing", False):
                    continue
                self._emit_speech_tasks(account, username, item)
            msg = recent[0]
            await self._check_win_message(account, client, username, msg)
            if getattr(msg, "outgoing", False):
                # 最新消息是自己刚发出的（如 URL 参与按钮重发的 /start）：
                # bot 对本次操作尚未回复，不能拿自己的消息当「点击后回复」
                # 判成功——真实日志里出现过回复内容就是 /start 的假成功
                self.log(f"@{username} 点击后 bot 未回复本次操作，参与未确认，稍后重试")
                return False
            text = (_message_text(msg) or "").strip()
            if not text:
                return True
            flat = " ".join(str(text).split())[:40]
            if is_emoji_verify_message(msg) or is_math_verify_message(msg):
                # bot 在点击后才要求人机校验（防脚本 emoji / 算术）：这不是
                # 报名确认。先完成校验，再等 bot 给出明确的成功回复；没有
                # 明确确认就不能记「已参与」——否则持久化后下一轮扫描永久
                # 跳过，而实际只停在验证入口（真实日志出现过这种假成功）
                self.log(f"@{username} 点击后要求人机校验，本次报名尚未确认：{flat}")
                handled = await self._handle_math_verification(
                    account, client, username, [msg], param
                )
                if not handled:
                    handled = await self._handle_emoji_verification(
                        account, client, username, [msg]
                    )
                if handled and await self._wait_signup_success(
                    account, client, username
                ):
                    return True
                self.log(f"@{username} 人机校验后仍未收到报名成功回复，稍后重试")
                return False
            if "已参加" in text or reply_says_signup_success(msg):
                # 「已参加…」或「已成功报名抽奖（未达标）/已获得抽奖资格」
                # 均为参与成功（未达标仅剩发言数等激活任务，标记为完成）
                self.log(f"@{username} 参与成功（{flat}）")
                # 报名成功后的激活任务清单若仍列出 ❌ 口令任务
                # （发送口令﹝xx﹞），说明 bot 未计入此前发送的口令
                # （部分 bot 只核验报名之后在群里的发言），立即按清单
                # 补发一次；✅ 已完成行由解析自动跳过，发言数等其余
                # 激活任务不处理
                try:
                    await self._send_password_tasks(
                        account,
                        client,
                        username,
                        None,
                        [msg],
                        ignore_sent=True,
                        link_messages=[msg, *(candidates or [])],
                    )
                except Exception:
                    logger.debug("报名成功后补发口令任务失败", exc_info=True)
                return True
            if JOIN_REQUIRED_POPUP_RE.search(text):
                # bot 仍在要求加入频道：这次 start/点击没有真正报名成功，
                # 不能记「已参与」。LotteryBestBot 常在点「立刻参加抽奖」后
                # 才回「您需加入指定的群组/频道」清单，旧流程只记未参与等
                # 下一轮，导致每轮都只点击不加入——这里就地补加入并重试一次
                self.log(f"@{username} 仍要求加入频道，本次参与未生效：{flat}")
                if allow_join_retry and await self._join_after_click_and_retry(
                    account, client, username, msg, candidates, param
                ):
                    return True
                return False
            if self._find_confirm_button(msg) is not None:
                # 回复仍是带「参与」按钮的入口卡片 = 本次点击没生效（
                # @Lottery_2_bot 会一直重发同一张卡片）。按「无法判定」记成功
                # 会造成日志显示已参与、实际根本没报名，必须判未完成。
                # 卡片里若带 ❌ 加入清单，说明卡在频道成员校验：先补加入
                # 再重发 start，仍失败才计入入口卡片熔断
                self.log(f"@{username} 点击后仍是参与入口卡片，本次未真正报名：{flat}")
                if (
                    allow_join_retry
                    and extract_join_status_targets(msg)
                    and await self._join_after_click_and_retry(
                        account, client, username, msg, candidates, param
                    )
                ):
                    return True
                self._note_entry_card_fail(account, username, param)
                return False
            if ECHO_GIVEAWAY_DETAIL_RE.search(text):
                # 详情卡上没有可点的确认按钮：bot 只把抽奖帖原样回显
                # （「抽奖标题：…」），不是报名确认。@Lottery_2_bot 首次要
                # 逐个校验多个频道身份，真正的成功消息（「参加抽奖成功…」）
                # 可能晚几秒到，先短轮询一次；仍无成功回复则判未完成，
                # 否则会记「已参与」并持久化，后续扫描永久跳过，
                # 实际根本没进抽奖
                if await self._wait_signup_success(account, client, username):
                    return True
                self.log(f"@{username} 点击后仅回显抽奖详情，未确认报名：{flat}")
                return False
            if not reply_says_ended(msg):
                self.log(f"@{username} 点击后回复：{flat}")
            return True
        except Exception:
            logger.debug("核对确认按钮回复失败", exc_info=True)
        return True

    async def _join_after_click_and_retry(
        self,
        account: str,
        client: Any,
        username: str,
        message: Any,
        candidates: Optional[List[Any]],
        param: str,
    ) -> bool:
        """点击后才暴露的加入要求：就地补加入并重发 start 复核一次。

        LotteryBestBot 等 bot 常在点「立刻参加抽奖」后才回「您需加入指定的
        群组/频道」清单。旧流程只记未参与、等下一轮扫描，而下一轮又是
        start→点击→仍要求加入，永远加不进这个频道，于是一整天 0 参与。
        返回 True 表示补加入后复核通过（已确认参与）。
        """
        if not self.auto_join or self._join_paused(account):
            return False
        if self._account_join_pending(account):
            self.log(f"[{account}] @{username} 加入申请待管理员审批，本次不重试参与")
            return False
        try:
            did_join, had_targets, blocked = await self._auto_join_candidates(
                account, client, username, [message]
            )
            if not did_join:
                if had_targets and blocked:
                    self.log(
                        f"[{account}] @{username} 点击后补加入被限流/配额阻塞，"
                        "本轮记未参与，稍后重试"
                    )
                return False
            self.log(
                f"[{account}] @{username} 点击后要求加入频道，已补加入，"
                "重新发送 start 复核"
            )
            await asyncio.sleep(3)
            restart_msg = await self._start_bot(client, account, username, param)
            retry_candidates: List[Any] = (
                [restart_msg] if restart_msg is not None else []
            )
            try:
                async for recent in client.get_chat_history(username, limit=4):
                    retry_candidates.append(recent)
                    await self._check_win_message(account, client, username, recent)
            except Exception:
                logger.debug("补加入后拉取 bot 最新消息失败", exc_info=True)
            retry_candidates.extend(candidates or [])
            retry_candidates.append(message)
            await self._send_password_tasks(
                account, client, username, None, retry_candidates
            )
            # 只允许补加入一次，避免 bot 每次回复都要求新频道时无限循环
            return await self._verify_after_click(
                account,
                client,
                username,
                retry_candidates,
                param=param,
                allow_join_retry=False,
            )
        except Exception as exc:
            self.log(f"[{account}] @{username} 补加入后重试参与失败：{exc}")
            return False

    def _find_confirm_button(self, message: Any) -> Optional[Any]:
        # 「花费 N 积分」确认提示（如积分兑换）：点「确认」会消耗积分，
        # 不属于参与动作，返回 None 跳过（覆盖确认按钮的全部调用点）
        if SCORE_SPEND_RE.search(_message_text(message) or ""):
            return None
        reply_markup = getattr(message, "reply_markup", None)
        matched: List[Any] = []
        for row in getattr(reply_markup, "inline_keyboard", None) or []:
            for btn in row or []:
                text = str(getattr(btn, "text", "") or "")
                if not (
                    getattr(btn, "callback_data", None) or getattr(btn, "url", None)
                ):
                    continue
                # 「参与（100 分）」类扣分按钮：不自动点击，避免消耗账号积分
                if SCORE_BUTTON_RE.search(text):
                    continue
                if any(kw in text for kw in self.confirm_keywords):
                    matched.append(btn)
        # callback 按钮才是真正的报名动作；URL 按钮只是「按链接重发 start」
        # 的入口（如 @Lottery_2_bot 的「👉参与抽奖👈」），点了只会再回一张
        # 同样的卡片。优先点 callback，没有时才退回 URL 按钮
        for btn in matched:
            if getattr(btn, "callback_data", None):
                return btn
        return matched[0] if matched else None

    def _find_callback_confirm_button(self, message: Any) -> Optional[Any]:
        """只返回 callback 型确认按钮；URL 入口按钮不算真正的报名动作。"""
        btn = self._find_confirm_button(message)
        if btn is not None and getattr(btn, "callback_data", None):
            return btn
        return None
