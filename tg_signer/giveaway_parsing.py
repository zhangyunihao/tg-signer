"""自动抽奖纯解析层：抽奖帖文本/链接/口令/归属地/中奖消息的识别与提取。

所有函数不依赖网络与引擎状态，便于单测；引擎 giveaway_core 从这里引用。"""

from __future__ import annotations

import ast
import logging
import re
from datetime import datetime
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

logger = logging.getLogger(__name__)


# 命中「确认参与」类按钮的默认关键词（callback 按钮直接点击；URL 按钮仅当
# 链接指向同一 bot 的 start 深度链接时才点击，即重发 start 完成参与）
DEFAULT_CONFIRM_KEYWORDS = (
    "确认",
    "参与",
    "参加",
    "立即",
    "领取",
    "报名",
    "提交",
    "抽奖",
    "签到",
)


DEFAULT_KEYWORDS = ("上海", "现金", "红包")


# 「花费 N 积分兑换」确认提示（如 lotteryBa_bot 积分兑换）：按钮「✅ 确认」
# 虽命中确认关键词，但点击会消耗积分，不属于参与动作——整条消息不作为
# 可确认按钮来源（见 _find_confirm_button 守卫）
SCORE_SPEND_RE = re.compile(r"花费\s*\d+\s*积分")


# 「参与（100 分）」/「消耗 100 积分参与」类按钮文案：点击会扣账号积分，
# 不属于免费参与动作，按钮命中即跳过（见 _find_confirm_button 守卫）
SCORE_BUTTON_RE = re.compile(
    r"(?:花费|消耗|扣|需)\s*\d+\s*(?:积)?分|参与\s*[（(][^)）]*\d+\s*(?:积)?分"
)


# 「加入频道后重试参与」类按钮关键词：bot 明确提示「加入后需再点一次
# 我已加入 重试参与」时，优先点该按钮而不是重发 start——少触发一轮
# 防脚本验证、少消耗一条 start 消息（降低 FLOOD_WAIT 概率）
JOIN_RETRY_BUTTON_KEYWORDS = ("我已加入", "重试参与")


# 弹窗/回复提示「您未加入 XXX」「您需加入指定的群组/频道」类：参与条件
# 未满足（需先加入指定频道/群），点击并未真正参与，不能记为成功。
# 「需加入指定」来自 @LotteryBestBot 的清单回复——缺这个模式时该回复
# 落入 _verify_after_click 兜底 return True，把明确拒绝记成已参与
JOIN_REQUIRED_POPUP_RE = re.compile(
    r"未加入|未满足|请先加入|需要先加入|需加入指定|加入后.{0,6}(参与|重试)"
)


# bot 把抽奖帖原样回显（「TG抽奖福利中心…抽奖标题：X」/「🎟️ 抽奖标题：X」）
# ＝仅展示抽奖详情，不是报名确认。真实日志里 @Lottery_2_bot、
# @choujiang8_bot 的 start/点击后会先回这样一张卡，此前被当成「无法判定」
# 记成功，造成日志显示已参与、实际根本没进抽奖
ECHO_GIVEAWAY_DETAIL_RE = re.compile(r"抽奖标题[：:]")


def callback_answer_text(answer: Any) -> str:
    """取 callback 弹窗文案。

    pyrogram 的 request_callback_answer 返回 raw 类型 BotCallbackAnswer，
    其文案字段是 message；部分封装返回 CallbackQueryAnswer 时字段为 text。
    两种都读取，避免读不到弹窗导致失败提示被误判成参与成功。
    """
    return str(
        getattr(answer, "text", None) or getattr(answer, "message", None) or ""
    ).strip()


class BotPolicy:
    """单个抽奖 bot 的专属行为开关；未登记的用户名一律使用默认通用策略。"""

    __slots__ = (
        "blocked",
        "join_status_checklist",
        "restart_after_join",
        "callback_timeout",
    )

    def __init__(
        self,
        *,
        blocked: bool = False,
        join_status_checklist: bool = False,
        restart_after_join: bool = False,
        callback_timeout: Optional[float] = None,
    ) -> None:
        # 黑名单：链接不作为抽奖链接参与，整条消息跳过（不 start、不加频道）
        self.blocked = blocked
        # 回复把「加入-名称」做成带隐藏链接的 ❌/✅ 清单，需额外解析未加入行
        self.join_status_checklist = join_status_checklist
        # 即使消息里没有加频道要求，也重发一次 start 让 bot 校验参与资格
        self.restart_after_join = restart_after_join
        # 点击回调按钮后的答复超时（秒）；None=用客户端默认值。
        # 报名时要逐个校验多个频道身份的慢 bot 答复常要数十秒
        self.callback_timeout = callback_timeout


DEFAULT_BOT_POLICY = BotPolicy()


# 按小写用户名登记的 bot 专属策略（新增特判请集中加在这里，勿散落各处）
BOT_POLICIES: Dict[str, BotPolicy] = {
    # 御姐群抽奖 bot：正文链接是推广位、真实参与靠其站内按钮，start 无意义且耗时
    "yujie_feedback_search_bot": BotPolicy(blocked=True),
    # 无加入要求时也需重发 start 才会校验参与资格
    "realsaberbot": BotPolicy(restart_after_join=True),
    "lotterybestbot": BotPolicy(join_status_checklist=True, restart_after_join=True),
    # 报名时要逐个校验多个频道成员身份，回调答复常超过客户端默认超时，
    # 按默认值点击会全部超时，白白进入 60 秒冷却
    "lotteryba_bot": BotPolicy(callback_timeout=45),
    "choujiang8_bot": BotPolicy(callback_timeout=45),
}


def bot_policy(username: Any) -> BotPolicy:
    """按 bot 用户名（忽略大小写与 @ 前缀）取专属策略，未登记返回默认策略。"""
    key = str(username or "").strip().lstrip("@").lower()
    return BOT_POLICIES.get(key, DEFAULT_BOT_POLICY)


def bot_is_blocked(username: Any) -> bool:
    return bot_policy(username).blocked


# —— 中奖识别 ——
# bot 私聊中奖消息的默认识别正则（样本来自 @LotteryBestBot：标题行为
# 「💐💐💐 中奖提醒 💐💐💐」，正文有「恭喜您中奖了！」与「🔖 防伪编号：H…」；
# @Lottery8Bot：「💐💐💐你中奖了💐💐💐」标题 + 「活动中您赢得了奖品:」；
# @yujie_lottery_bot：「恭喜您在御姐群中获得了 …」这类用「获得」而非
# 「中奖/赢得」的私信同样按中奖处理；
# @choujiangs_bot：「恭喜！你在「天河 晶晶 @xxx」中奖了」把中奖人写在
# 「恭喜」与「中奖了」之间，中间隔了群名，需单独收一条「恭喜…你…中奖了」；
# @lycj_bot：「扣扣，恭喜您，参加抽奖活动<群名+@用户名>优惠券抽奖中奖了」
# 「您」到「中奖了」之间 31 字，后半窗口需放宽到 40；
# 注意「防伪编号」也会出现在开奖结果公告里，公告由 WIN_ANNOUNCE_RE 排除。
# 「你/您中奖了」排除「如果/假如你中奖了」这类规则说明句式（前一字为 果/如）；
# 「恭喜…获得」排除「获得参与资格/抽奖机会」这类非中奖告知；
# 「你在「浦东金桥糖糖 18元奶茶红包」抽中了 一等奖：…」用「抽中了」而非
# 「中奖/赢得」，收一条「你/您…抽中了」，同样排除假设句式；限定「你/您」
# 在开头，避免开奖公告里列举他人「某某 抽中了」时误报
WIN_MESSAGE_RE = re.compile(
    r"中奖提醒|恭喜.{0,8}中奖|防伪编号|(?<![果如])(?:你|您)中奖了|赢得了?奖品"
    r"|恭喜[^\n]{0,12}获得(?!参与|资格|抽奖|名额)"
    r"|恭喜[^\n]{0,30}(?:你|您)[^\n]{0,40}中奖了"
    r"|(?<![果如])(?:你|您)[^\n]{0,40}抽中了?"
)


# 开奖结果公告（bot 群发给全体参与者的「🎉 开奖通知 🎉」，列出的是他人
# 中奖名单与防伪编号）不是个人中奖：含公告特征但无「恭喜…中奖/中奖提醒/
# 中奖人：」等个人化标记时，不按中奖处理（曾把 @shlldqbot 的开奖通知
# 误判为中奖转发进中奖群）
WIN_ANNOUNCE_RE = re.compile(r"开奖通知|开奖结果|中奖名单")


WIN_PERSONAL_RE = re.compile(
    r"恭喜.{0,8}中奖|中奖提醒|中奖人[：:]|(?<![果如])(?:你|您)中奖了|赢得了?奖品"
    r"|恭喜[^\n]{0,12}获得(?!参与|资格|抽奖|名额)"
    r"|恭喜[^\n]{0,30}(?:你|您)[^\n]{0,40}中奖了"
    r"|(?<![果如])(?:你|您)[^\n]{0,40}抽中了?"
)


# 中奖奖品为站内虚拟积分（「嫩妹币」「花币」）时不认定为有效中奖（用户明确
# 不关注此类奖励）：只按奖品行判断，避免说明段提及虚拟积分被误过滤
WIN_IGNORE_PRIZE_RE = re.compile(
    r"(?:中奖奖品|中得奖品|获得奖品|赢得了?奖品|奖品|"
    r"[一二三四五六七八九十0-9]{1,3}等奖|特等奖)[：:][^\n]*(?:嫩妹币|花币)"
    r"|奖品为[^，。；\n]*(?:嫩妹币|花币)"
)


# 中奖消息里的奖品行（如「中奖奖品：18.8」「获得奖品：夜减500优惠券」
# 「🎁奖品: 现金红包20*1」「一等奖：18元奶茶红包」）：消息中心据此把奖品加重
# 展示，提醒文案也把奖品提到最前。奖品值可能紧跟冒号 / 冒号后空一格，也可能
# 换行写在下一行（@Lottery8Bot「…您赢得了奖品:」换行后才是「🎁 500元优惠券」），
# 故值先取同行、为空再取下一行。@lotteryBa_bot 只写「奖品:」不带中奖/获得等
# 前缀，故「奖品」也单列为标签（排在最后，让更长的标签优先匹配）；
# 「一等奖：/特等奖：」这类只写奖项等级的写法同样按奖品行处理。
WIN_PRIZE_RE = re.compile(
    r"(?:中奖奖品|中得奖品|获得奖品|赢得了?奖品|奖品|[一二三四五六七八九十0-9]{1,3}等奖|特等奖)"
    r"\s*[：:][ \t]*(?P<value>[^\n]*)"
)

# 不带冒号、直接写「奖品为 X」的句式（@shdaoyou_bot「…中奖了，奖品为 半价福利
# （限P），请联系发起人领取奖品」）：奖品值截到第一个逗号/分号/句号/感叹号为止，
# 避免把后半句的领奖说明一起当成奖品。
WIN_PRIZE_IS_RE = re.compile(r"奖品为\s*[：:]?\s*(?P<value>[^\n，。；,;！!]*)")


def extract_win_prize(raw: str) -> str:
    """从中奖原消息文本中取出奖品行（含标签前缀）；无奖品行返回空串。

    返回值按消息中心展示用的单行形式拼装（换行归一为空格），保证能在
    format_win_alert 压平后的正文中作为子串命中并加重。
    """
    raw = raw or ""
    match = WIN_PRIZE_RE.search(raw)
    if match is None:
        match = WIN_PRIZE_IS_RE.search(raw)
        if match is None or not match.group("value").strip():
            return ""
        return " ".join(match.group(0).split())
    value = match.group("value").strip()
    label = match.group(0)[: match.start("value") - match.start()].rstrip()
    if value:
        # 值与标签同行：保留原文里冒号后的空格写法，避免提醒文案去重时对不上
        return " ".join(match.group(0).split())
    # 冒号后换行：取下一行非空内容作为奖品值，拼接时补一个空格对齐压平后的正文
    for line in raw[match.end() :].splitlines():
        line = line.strip()
        if line:
            return " ".join(f"{label} {line}".split())
    return label


# 站内虚拟积分奖品（用户明确不关注）：中奖消息不转发、不推送
VIRTUAL_PRIZE_TOKENS = ("嫩妹币", "花币")


def win_prize_is_virtual(raw: str) -> bool:
    """奖品行是否为站内虚拟积分（嫩妹币/花币）。

    与 extract_win_prize 共用「同行优先、为空取下一行」的解析口径：
    @Lottery8Bot 等把奖品值换行写在下一行（「您赢得了奖品:」换行后
    「🎁 300花币」），只按同行匹配会漏过滤；奖品值内部的空格也忽略。
    """
    raw = raw or ""
    values: List[str] = []
    for match in WIN_PRIZE_RE.finditer(raw):
        value = match.group("value").strip()
        if not value:
            for line in raw[match.end() :].splitlines():
                line = line.strip()
                if line:
                    value = line
                    break
        if value:
            values.append(value)
    for match in WIN_PRIZE_IS_RE.finditer(raw):
        value = match.group("value").strip()
        if value:
            values.append(value)
    for value in values:
        compact = re.sub(r"\s+", "", value)
        if any(token in compact for token in VIRTUAL_PRIZE_TOKENS):
            return True
    return False


# 中奖提醒入库正文的长度上限：中奖私信前半段常是「抽奖说明」等长文案，
# 奖品行往往落在 300 字之后，直接按 300 字截断会把奖品整段丢掉
# （消息中心只看到规则说明、看不到中了什么）。
WIN_ALERT_TEXT_MAX = 1000
WIN_ALERT_TEXT_HEAD = 300


def win_alert_text(raw: str) -> str:
    """中奖提醒入库正文：截断到长度上限，但保证奖品行不被截掉。

    超长时保留开头（标题/防伪编号/抽奖名称）并补上奖品行；奖品行本来就在
    开头范围内时按普通截断处理。
    """
    text = str(raw or "")
    if len(text) <= WIN_ALERT_TEXT_MAX:
        return text
    head = text[:WIN_ALERT_TEXT_HEAD]
    prize = extract_win_prize(text)
    if prize and prize not in head:
        return f"{head}\n…{prize}"[:WIN_ALERT_TEXT_MAX]
    return head


# URL 主体合法字符（不含空白与非西文字符）：链接紧贴中文/全角标点时在此截断
_URL_BODY = r"[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]*"


# t.me/<username> + 后续路径/查询（用户名 5~32 位，字母/数字/下划线）
_TME_RE = re.compile(
    r"(?:https?://)?t\.me/(?P<name>[A-Za-z0-9_]{5,32})(?P<rest>[/?#]"
    + _URL_BODY
    + r")?",
    re.IGNORECASE,
)


# tg://resolve?domain=<u>&start=<p> 形式
_TG_RESOLVE_RE = re.compile(r"tg://resolve\?", re.IGNORECASE)


_TG_RESOLVE_FULL_RE = re.compile(r"tg://resolve\?" + _URL_BODY, re.IGNORECASE)


# start 参数合法字符：字母数字下划线短横；URL 紧贴中文时取首个非法字符之前部分
_START_PARAM_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")


# t.me 频道/群组目标：邀请链接（+hash / joinchat/hash）或公开用户名
_TME_CHANNEL_RE = re.compile(
    r"(?:https?://)?t\.me/(?P<target>\+[A-Za-z0-9_-]{8,64}|joinchat/[A-Za-z0-9_-]{8,64}|[A-Za-z0-9_]{5,32})"
    r"(?P<rest>[/?#]\S*)?",
    re.IGNORECASE,
)


# 文本中的 @username（前后排除仅限 ASCII 词符与 @，避免紧贴中文时被漏掉）
_AT_CHANNEL_RE = re.compile(r"(?<![A-Za-z0-9_@])@([A-Za-z0-9_]{5,32})(?![A-Za-z0-9_])")


# 开奖日期解析：仅在文本含「开奖/公布/抽出/揭晓」提示词时尝试
_DRAW_HINT_RE = re.compile(r"开奖|公布|抽出|揭晓")


# 日期：2026-01-01 / 2026年1月1日 / 1月1日（年份可选）
_DATE_YMD_RE = re.compile(
    r"(?:(?P<y>20\d{2})\s*[-/.年]\s*)?(?P<m>\d{1,2})\s*[-/.月]\s*(?P<d>\d{1,2})\s*[日号]?"
)


# 时间：20:00 / 20点30分 / 8点
_TIME_HM_RE = re.compile(
    r"(?P<h>\d{1,2})\s*[:点时]\s*(?P<mi>\d{1,2})\s*分?|(?P<h2>\d{1,2})点"
)


def parse_draw_date(text: str, now: Optional[datetime] = None) -> Optional[datetime]:
    """解析消息文本中的开奖日期；无提示词或解析不出返回 None。

    支持 2026-01-01、2026年1月1日、1月1日（默认当年），可带 20:00 / 20点30分；
    无时间的日期按当天 23:59:59 处理（保守：当天内不视为已开奖）。
    无年份的日期一律按当年理解：过期即视为旧帖跳过（宁可漏不可错参与）。
    提示词可能有多个（如 @choujiangs_bot 说明段「3日后开奖了」在前、
    「开奖时间：2026-09-30 12:00」在后）：逐个提示词位置尝试解析，
    取第一个能解析出的日期；窗口内无法构成合法日期的数字
    （如奖品行「18.8」）跳过继续，不中断整体解析。

    窗口向后取 80 字符（老猫福利榜帖「📅 开奖日期:(UTC+8)⏎2026年10月26日…」
    的前缀「日期:(UTC+8)」+换行恰好吃掉 13 字符，旧版 +20 窗口把
    「10月26日」截成「10月2」误判为已开奖）；窗口因长度上限被截断时，
    贴边（起止顶到窗口边界）的匹配视为残缺日期跳过，不参与判定。
    """
    if not text or not _DRAW_HINT_RE.search(text):
        return None
    now = now or datetime.now()
    for hint in _DRAW_HINT_RE.finditer(text):
        start = max(0, hint.start() - 20)
        end = min(len(text), hint.end() + 80)
        # 窗口是否因 +80 上限被截断（截断时贴边匹配不可信）
        truncated = end < len(text)
        window = text[start:end]
        for dm in _DATE_YMD_RE.finditer(window):
            if truncated and (
                dm.end() == len(window) or (dm.start() == 0 and start > 0)
            ):
                continue  # 贴窗口边界的日期可能被截断，宁可不判不误判
            year = int(dm.group("y")) if dm.group("y") else now.year
            try:
                dt = datetime(year, int(dm.group("m")), int(dm.group("d")))
            except ValueError:
                continue
            tail = window[dm.end() : dm.end() + 12]
            tm = _TIME_HM_RE.search(tail)
            if tm is not None:
                hour = int(tm.group("h") or tm.group("h2") or 0)
                minute = int(tm.group("mi") or 0)
                try:
                    dt = dt.replace(hour=hour, minute=minute)
                except ValueError:
                    dt = dt.replace(hour=23, minute=59, second=59)
            else:
                dt = dt.replace(hour=23, minute=59, second=59)
            return dt
    return None


def parse_bot_start_link(url: str) -> Optional[Tuple[str, str]]:
    """解析 bot 深度链接，返回 (用户名(不带@), start参数)；不是则返回 None。

    支持：
      https://t.me/SomeBot?start=abc
      http://t.me/SomeBot?start=abc
      t.me/SomeBot?start=abc
      tg://resolve?domain=SomeBot&start=abc
    不支持 startgroup/startapp（拉群/小程序，语义不同）与路径型链接
    （如 t.me/SomeBot/123 是消息/邀请类链接）。
    """
    if not url or not isinstance(url, str):
        return None
    raw = url.strip()
    if _TG_RESOLVE_RE.search(raw):
        query = parse_qs(urlparse(raw).query)
        domain = (query.get("domain") or [""])[0]
        param = (query.get("start") or [""])[0]
    else:
        m = _TME_RE.search(raw)
        if not m:
            return None
        domain = m.group("name")
        rest = m.group("rest") or ""
        # 路径型（t.me/Bot/xxx、t.me/joinchat/...）不是 start 深度链接
        if rest.startswith("/"):
            return None
        query = parse_qs(urlparse(rest).query) if rest.startswith("?") else {}
        param = (query.get("start") or [""])[0]
    if not re.fullmatch(r"[A-Za-z0-9_]{5,32}", domain or ""):
        return None
    if not param:
        return None
    mparam = _START_PARAM_RE.match(param)
    if mparam is None:
        return None
    return domain, mparam.group(0)


def _message_text(message: Any) -> str:
    return str(
        getattr(message, "text", None) or getattr(message, "caption", None) or ""
    )


def _giveaway_title(message: Any, limit: int = 30) -> str:
    """截取抽奖帖标题：消息文本压成单行取前 limit 字，空文本返回空串。"""
    text = _message_text(message).strip()
    if not text:
        return ""
    snippet = re.sub(r"\s+", " ", text)
    return snippet if len(snippet) <= limit else snippet[:limit] + "…"


# 「🎟️ 抽奖标题：xxx」式标题行（@choujiang8_bot 等）：标题写在冒号后，
# 行首 emoji 不限于 🎰/🎉/🎊
_GIVEAWAY_TITLE_LABEL_RE = re.compile(r"抽奖标题\s*[：:]\s*(.+)")


def extract_giveaway_title(message: Any, limit: int = 40) -> str:
    """提取抽奖标题行，取不到返回空串。

    支持两种写法：以 🎰/🎉/🎊 开头的标题行，以及「🎟️ 抽奖标题：xxx」
    标签式标题行（标签式不限 emoji，其他 emoji 开头的行同样命中）。
    """
    text = _message_text(message)
    for raw_line in text.split("\n"):
        line = raw_line.strip()
        if not line:
            continue
        title = ""
        if line.startswith(("🎰", "🎉", "🎊")):
            title = line.lstrip("🎰🎉🎊").strip()
        else:
            tm = _GIVEAWAY_TITLE_LABEL_RE.search(line)
            if tm:
                title = tm.group(1).strip()
        if title:
            return title if len(title) <= limit else title[:limit] + "…"
    return ""


def _iter_candidate_urls(message: Any) -> Iterable[str]:
    """从消息中枚举可能含 bot 链接的 URL：明文文本 + 隐藏超链接实体 + 内联按钮。"""
    text = _message_text(message)
    if text:
        yield text
    for attr in ("entities", "caption_entities"):
        for ent in getattr(message, attr, None) or []:
            ent_type = str(getattr(ent, "type", ""))
            url = getattr(ent, "url", None)
            # 文本超链接实体（pyrogram: TEXT_LINK；telethon: TEXT_URL）
            if (
                "TEXT_URL" in ent_type.upper() or "TEXT_LINK" in ent_type.upper()
            ) and url:
                yield str(url)
    reply_markup = getattr(message, "reply_markup", None)
    for row in getattr(reply_markup, "inline_keyboard", None) or []:
        for btn in row or []:
            url = getattr(btn, "url", None)
            if url:
                yield str(url)


def extract_bot_links(message: Any) -> List[Tuple[str, str]]:
    """提取消息中全部去重后的 (用户名, start参数)，按出现顺序排列。

    对整段候选文本做全局正则扫描：多个链接紧挨着（仅以中文标点等
    非 URL 字符分隔、无空格）也能逐个取出，不漏掉后面的链接。
    """
    found: List[Tuple[str, str]] = []
    seen: set = set()

    def _push(parsed: Optional[Tuple[str, str]]) -> None:
        if parsed is None:
            return
        key = (parsed[0].lower(), parsed[1])
        if key not in seen:
            seen.add(key)
            found.append(parsed)

    for candidate in _iter_candidate_urls(message):
        # 两种链接一起按出现位置排序，保持消息中的先后顺序
        hits: List[Tuple[int, Tuple[str, str]]] = []
        for m in _TME_RE.finditer(candidate):
            parsed = parse_bot_start_link(m.group(0))
            if parsed is not None:
                hits.append((m.start(), parsed))
        for m in _TG_RESOLVE_FULL_RE.finditer(candidate):
            parsed = parse_bot_start_link(m.group(0))
            if parsed is not None:
                hits.append((m.start(), parsed))
        for _, parsed in sorted(hits, key=lambda x: x[0]):
            _push(parsed)
    return found


def message_matches_keywords(message: Any, keywords: Iterable[str]) -> bool:
    """消息文本是否包含任一关键词；关键词为空表示全部放行。

    匹配时剔除「抽奖说明」段落：该段落是规则描述，常出现与奖品无关的
    关键字（如说明里提到群内每日现金红包），不应据此判定抽奖命中关键词。
    """
    kws = [str(k).strip() for k in (keywords or []) if str(k).strip()]
    if not kws:
        return True
    text = strip_rules_section(_message_text(message))
    return any(kw in text for kw in kws)


# 「抽奖说明」段落边界：段头行含「抽奖说明」，段落延续到下一个
# 「行首 emoji + 文字 + 冒号」的段头（如 🔋人品加成 / 💁参与情况 / 📅开奖日期），
# 无后续段头则到文本末尾。
_RULES_HEADER_RE = re.compile(r"抽奖说明")


_SECTION_HEADER_RE = re.compile(r"^[^\w\s\u4e00-\u9fff]+\s*\S*[：:]", re.MULTILINE)


def strip_rules_section(text: str) -> str:
    """剔除抽奖帖「抽奖说明」段落（含段头行），只保留其余内容。"""
    if not text:
        return text
    lines = text.splitlines()
    for idx, line in enumerate(lines):
        if not _RULES_HEADER_RE.search(line):
            continue
        end = len(lines)
        for j in range(idx + 1, len(lines)):
            if _SECTION_HEADER_RE.match(lines[j]):
                end = j
                break
        return "\n".join(lines[:idx] + lines[end:])
    return text


# —— 开奖结果公告过滤 ——
# bot 群发给全体参与者的开奖结果公告（如「🎉🎉🎉 开奖通知 🎉🎉🎉」+ 防伪编号 +
# 他人中奖名单）：抽奖已结束，参与无意义。置顶路径不受关键词过滤，且公告帖
# 可能残留参与按钮或客服 start 链接，须在链接提取前显式拦截。仅按剔除
# 「抽奖说明」段后的文本判断，避免活跃帖说明段里提及「开奖通知」被误过滤。
DRAW_ANNOUNCE_RE = re.compile(r"开奖通知|开奖结果|中奖名单")


def message_is_draw_announce(message: Any) -> bool:
    """消息是否为开奖结果公告（非活跃抽奖帖）。"""
    text = strip_rules_section(_message_text(message))
    return bool(text and DRAW_ANNOUNCE_RE.search(text))


# —— 归属地限制过滤 ——
# 消息中出现「归属地 xxx」行（如「归属地 陕西」「归属地 上海,江苏」）视为地区限制抽奖：
# 无该行 = 不限地区；有该行时仅当受限地区包含白名单地区（或写明全国/不限）才参与。
# 允许行首有至多 4 个非中文字符的装饰（emoji、符号等），「归属地」必须位于行首附近，
# 避免句子中间提及「归属地」被误判为限制声明。
REGION_LIMIT_RE = re.compile(
    r"^[^\u4e00-\u9fff\n]{0,4}归属地\s*[:：]?\s*(\S.*)$", re.MULTILINE
)


REGION_SPLIT_RE = re.compile(r"[，,、/|\s]+")


ALLOWED_REGIONS = ("上海",)


REGION_UNLIMITED_WORDS = ("全国", "不限", "所有", "全部")


def parse_region_limits(text: str) -> Optional[List[List[str]]]:
    """提取文本中全部「归属地」行的地区列表；无该行返回 None（不限地区）。"""
    limits: List[List[str]] = []
    for m in REGION_LIMIT_RE.finditer(text or ""):
        regions = [r for r in REGION_SPLIT_RE.split(m.group(1).strip()) if r]
        if regions:
            limits.append(regions)
    return limits or None


def message_region_allowed(message: Any) -> bool:
    """归属地限制过滤：无「归属地」行，或任一行的地区含白名单地区/全国不限时放行。"""
    limits = parse_region_limits(_message_text(message))
    if limits is None:
        return True
    for regions in limits:
        if any(any(w in r for w in REGION_UNLIMITED_WORDS) for r in regions):
            return True
        if any(any(want in r for r in regions) for want in ALLOWED_REGIONS):
            return True
    return False


# —— 发言数要求检测 ——
# 抽奖帖含「发言数大于 N 条」「发言数超过 N 条」等参与条件时，双向账号
# （隐私设置导致无法被 bot/群成员主动私聊核实）无法达标，需自动跳过。
SPEECH_REQUIRE_RE = re.compile(r"发言数?\s*(?:大于等于|不少于|大于|超过|>=|>)\s*\d+")


# 清单/原帖中的发言数任务行，捕获要求条数（「发言数大于 6 条」→ 6）
SPEECH_TASK_RE = re.compile(
    r"发言数?\s*(?:大于等于|不少于|大于|超过|>=|>)\s*(\d+)\s*条?"
)


def message_requires_speech(message: Any) -> bool:
    """消息是否带「发言数」类参与条件。"""
    return bool(SPEECH_REQUIRE_RE.search(_message_text(message) or ""))


# 口令参与条件：「发送口令﹝xx﹞」「发送口令激活」及「口令提示」段落头，
# 出现即代表参与需先发送口令（双向账号无法完成该私聊互动）。
PASSWORD_REQUIRE_RE = re.compile(r"发送口令|口令提示")


def message_requires_password(message: Any) -> bool:
    """消息是否带「发送口令」类参与条件。"""
    return bool(PASSWORD_REQUIRE_RE.search(_message_text(message) or ""))


# 账号必须设置 @用户名 才能参与的条件（如「🪪 必须设置用户名」）。
# 未设置用户名的账号无论点多少次都进不去，应提前跳过
USERNAME_REQUIRE_RE = re.compile(r"(必须|需|需要)\s*设置\s*用户名")


def message_requires_username(message: Any) -> bool:
    """消息是否带「必须设置用户名」类参与条件。"""
    return bool(USERNAME_REQUIRE_RE.search(_message_text(message) or ""))


# 需要扣除积分的参与条件（如「参与（100 分）」「花费 100 积分」）：
# 自动参与不应消耗账号积分，出现即跳过
SCORE_REQUIRE_RE = re.compile(
    r"参与\s*[（(]\s*\d+\s*分[)）]|花费\s*\d+\s*积分|消耗\s*\d+\s*积分"
)


def message_requires_score(message: Any) -> bool:
    """消息是否带「扣除积分」类参与条件。"""
    return bool(SCORE_REQUIRE_RE.search(_message_text(message) or ""))


# —— 口令任务解析 ——
# 「└  🔑 发送口令﹝出击泡芙宝宝﹞」子行归属上方最近的「🎫 加入-名称」行，
# 得到（群名 → 口令文本）对应关系，加入该群组后发送口令完成激活。
# 口令文本支持 ﹝﹞「」『』【】（）() 等括号变体；「发送口令激活」类
# 无括号写法不视为携带口令文本。
PASSWORD_TEXT_RE = re.compile(r"发送口令\s*[﹝「『【（(]\s*(.+?)\s*[﹞」』】）)]")


JOIN_ROW_RE = re.compile(r"加入\s*[-–—:：]\s*(.+?)\s*[❌✅]?\s*$")


# 私有邀请链接（t.me/+hash、t.me/joinchat/hash）：send_message 无法用链接
# 字符串解析 peer（kurigram 会剥掉 + 误走 contacts.ResolveUsername 抛
# USERNAME_INVALID），必须先解析成真实 chat id 再发送
_INVITE_LINK_RE = re.compile(
    r"^(?:https?://)?t\.me/(?:joinchat/|\+)([A-Za-z0-9_-]+)$", re.IGNORECASE
)


# send_message 对字符串 peer 的解析类错误：触发「按群名匹配已加入会话」
# 兜底（群改名/收回公开用户名时清单链接已失效，但账号已在真实群组中）
_USERNAME_RESOLVE_ERRORS = (
    "USERNAME_INVALID",
    "USERNAME_NOT_OCCUPIED",
    "CHANNEL_INVALID",
    "PEER_ID_INVALID",
)


def _is_username_resolve_error(exc: BaseException) -> bool:
    msg = str(exc).upper()
    return any(code in msg for code in _USERNAME_RESOLVE_ERRORS)


def extract_password_tasks(message: Any) -> List[Tuple[str, str]]:
    """解析抽奖帖中的口令任务，返回 [(群组名称, 口令文本)]。

    「发送口令﹝xx﹞」子行归属上方最近的「加入-名称」行；多个群组
    各带口令时逐个返回。无口令任务时返回 []。
    """
    text = _message_text(message)
    if not text or "发送口令" not in text:
        return []
    tasks: List[Tuple[str, str]] = []
    seen: set = set()
    current_group = ""
    for raw_line in text.split("\n"):
        line = raw_line.strip()
        jm = JOIN_ROW_RE.search(line)
        if jm and jm.group(1).strip():
            current_group = jm.group(1).strip()
        pm = PASSWORD_TEXT_RE.search(line)
        if pm:
            if "✅" in line:
                # bot 回复清单中口令行标 ✅＝口令已发送过，不重复发
                continue
            password = pm.group(1).strip()
            if current_group and password:
                key = (current_group.lower(), password)
                if key not in seen:
                    seen.add(key)
                    tasks.append((current_group, password))
    return tasks


def extract_speech_tasks(message: Any) -> List[Tuple[str, int]]:
    """解析清单/原帖中的发言数任务，返回 [(群组名称, 要求条数)]。

    「发言数大于 N 条」子行归属上方最近的「(已)加入-名称」行；
    ✅ 行代表已达标跳过。无群组归属的孤立要求不处理。
    """
    text = _message_text(message)
    if not text or "发言" not in text:
        return []
    tasks: List[Tuple[str, int]] = []
    seen: set = set()
    current_group = ""
    for raw_line in text.split("\n"):
        line = raw_line.strip()
        jm = JOIN_ROW_RE.search(line)
        if jm and jm.group(1).strip():
            current_group = jm.group(1).strip()
        sm = SPEECH_TASK_RE.search(line)
        if sm is None or "✅" in line or not current_group:
            continue
        try:
            required = int(sm.group(1))
        except ValueError:
            continue
        key = (current_group.lower(), required)
        if key not in seen:
            seen.add(key)
            tasks.append((current_group, required))
    return tasks


def _tme_join_target(url: str) -> Optional[str]:
    """t.me / tg://resolve 链接 → 可 join 的目标（用户名或私有邀请链接）。

    帖子路径（t.me/x/123）、bot 深度链接、无效域名返回 None。
    """
    url_s = str(url)
    if url_s.lower().startswith("tg://resolve"):
        query = parse_qs(urlparse(url_s).query)
        domain = (query.get("domain") or [""])[0]
        if re.fullmatch(r"[A-Za-z0-9_]{5,32}", domain or ""):
            return domain
        return None
    m = _TME_CHANNEL_RE.search(url_s)
    if m is None:
        return None
    target = m.group("target")
    rest = m.group("rest") or ""
    if target.lower().startswith(("+", "joinchat/")):
        return f"https://t.me/{target}"
    if rest not in ("", "/"):
        return None
    return target


def _line_bounds(text: str) -> List[Tuple[int, int, str]]:
    """按换行切出每行 (起始, 结束, 内容) 区间表，供实体 offset 定位所在行。"""
    bounds: List[Tuple[int, int, str]] = []
    start = 0
    for i, ch in enumerate(text):
        if ch == "\n":
            bounds.append((start, i, text[start:i]))
            start = i + 1
    bounds.append((start, len(text), text[start:]))
    return bounds


def extract_join_name_links(message: Any) -> List[Tuple[str, str]]:
    """解析「加入-名称」隐藏链接行的（名称, 加入目标）对应关系。

    ❌（未加入）/✅（已加入）行均收集——口令群即使已加入也需定位目标
    才能发送口令。仅处理带 TEXT_URL/TEXT_LINK 实体的行；无实体的普通
    文本行（原始帖只有群名没链接）忽略。
    """
    text = _message_text(message)
    if not text or "加入" not in text:
        return []
    bounds = _line_bounds(text)
    results: List[Tuple[str, str]] = []
    seen: set = set()
    for attr in ("entities", "caption_entities"):
        for ent in getattr(message, attr, None) or []:
            parsed = _join_row_name_link(text, bounds, ent)
            if parsed is None:
                continue
            name, target = parsed
            key = name.lower()
            if key not in seen:
                seen.add(key)
                results.append((name, target))
    return results


def _join_row_name_link(
    text: str, bounds: List[Tuple[int, int, str]], ent: Any
) -> Optional[Tuple[str, str]]:
    """单个隐藏链接实体 → 所在「加入-名称」行的（名称, 加入目标）。

    非 TEXT_URL/TEXT_LINK 实体、无 url 或所在行非「加入-名称」格式
    时返回 None。
    """
    # 隐藏链接实体：Pyrogram 叫 TEXT_LINK，Telethon 叫 TEXT_URL
    ent_type = str(getattr(ent, "type", "")).upper()
    if "TEXT_URL" not in ent_type and "TEXT_LINK" not in ent_type:
        return None
    url = getattr(ent, "url", None)
    if not url:
        return None
    offset = _utf16_to_index(text, int(getattr(ent, "offset", 0) or 0))
    line = next((lt for ls, le, lt in bounds if ls <= offset < le), "")
    if "加入" not in line:
        return None
    jm = JOIN_ROW_RE.search(line.strip())
    if jm is None:
        return None
    name = jm.group(1).strip()
    target = _tme_join_target(str(url))
    if name and target:
        return (name, target)
    return None


# bot 回复「抽奖活动已结束」类文案（活动可能提前结束）＝终态：
# 跳过加入、重发、点按钮等一切后续跟进，避免对已结束的抽奖反复发 start
# 中文与英文文案均覆盖（如 @Lottery8Bot 的 "The event has ended or does not exist"
# 与中文「该活动已经结束或不存在」，「已结束/已经结束」两种变体均命中）
ENDED_REPLY_RE = re.compile(
    r"抽奖活动已(?:经)?结束|活动已(?:经)?结束|抽奖已(?:经)?结束"
    r"|event\s+has\s+ended|giveaway\s+has\s+ended|lottery\s+has\s+ended"
    r"|已过期",
    re.IGNORECASE,
)


def reply_says_ended(message: Any) -> bool:
    """bot 回复是否表明该抽奖已结束（终态）。"""
    return bool(ENDED_REPLY_RE.search(_message_text(message) or ""))


# 点击确认按钮后的弹窗提示（callback answer alert，非新消息）中的终态文案。
# 部分抽奖 bot（如 @choujiangs_bot）抽奖结束后不回复新消息，仅弹窗提示；
# 弹窗为即时短文本，匹配可比消息回复更宽（含「已开奖」），误判风险极低
_POPUP_ENDED_RE = re.compile(
    r"已结束|已开奖|已过期|has\s+ended",
    re.IGNORECASE,
)


# callback 弹窗直接确认参与成功（部分 bot 只弹窗、不再发新消息）：
# 弹窗是此时唯一成功凭据，不识别会让后续核对读不到新回复而误判未完成
_POPUP_SUCCESS_RE = re.compile(
    r"已参加|已参与|参与成功|参加抽奖成功|已成功报名|报名成功|已获得抽奖资格"
)


# callback 弹窗明确表示参与失败（如「您的发言数:0 反馈数:0 参与失败」）：
# 点击确实发生了但条件未达标，既不是终态也不能记成功
_POPUP_FAILED_RE = re.compile(r"参与失败|发言数不足|反馈数不足")


# bot 回复「您已成功报名抽奖（未达标β）您还需完成激活任务才能抽奖！」
# 「您已获得抽奖资格（已达标）」等 ＝ 报名已成功：未达标仅剩发言数这类
# 激活任务（❌ 标在「└ 🎟️ 发言数大于 N 条」子行上，非未加入频道），
# 系统按参与成功标记，不再以中性行「点击后回复」呈现
SIGNUP_SUCCESS_RE = re.compile(r"已成功报名|报名成功|已获得抽奖资格|参加抽奖成功")


def reply_says_signup_success(message: Any) -> bool:
    """bot 回复是否表明报名成功（未达标仅剩激活任务时同样算已参与）。"""
    return bool(SIGNUP_SUCCESS_RE.search(_message_text(message) or ""))


# —— 防脚本验证（按顺序点击 emoji，如 @dbchoujiang123_bot）——
# start 后 bot 回复「🤖 防脚本验证\n请按顺序点击：【🎯、🐻、🐴】\n
# 点错会冷却 30 秒。」，需按正文给出的顺序依次点击该消息内联键盘上的
# 对应 emoji 回调按钮；点错有冷却惩罚，解析不出顺序或缺按钮时不乱点。
EMOJI_VERIFY_RE = re.compile(r"防脚本验证|按顺序点击")


# 点击顺序写在【…】内
EMOJI_ORDER_RE = re.compile(r"【([^】]+)】")


# emoji 主体字符（符号区 + 补充符号区）与修饰符（变体选择符/ZWJ/肤色/键帽）
_EMOJI_BASE_RE = re.compile(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF]")


_EMOJI_MOD_RE = re.compile(r"[\uFE0F\u200D\U0001F3FB-\U0001F3FF\u20E3]")


def _extract_emoji_order(text: str) -> List[str]:
    """从「请按顺序点击：【🎯、🐻、🐴】」提取需按序点击的 emoji 列表。

    支持 、，, 空格等分隔，也支持无分隔连写；无【】括号返回空列表。
    """
    if not text:
        return []
    m = EMOJI_ORDER_RE.search(text)
    if not m:
        return []
    order: List[str] = []
    for part in re.split(r"[、，,\s|·•/]+", m.group(1)):
        cur = ""
        for ch in part:
            if _EMOJI_BASE_RE.match(ch):
                # ZWJ 连接的复合 emoji（当前 token 以 ZWJ 结尾）并入 token
                if cur and not cur.endswith("\u200d"):
                    order.append(cur)
                    cur = ""
                cur += ch
            elif cur and _EMOJI_MOD_RE.match(ch):
                cur += ch
        if cur:
            order.append(cur)
    return order


def is_emoji_verify_message(message: Any) -> bool:
    """bot 回复是否为「防脚本验证」（要求按顺序点击 emoji 按钮）。"""
    return bool(EMOJI_VERIFY_RE.search(_message_text(message) or ""))


# —— 算术验证（如 @mianfeichoujiang_bot）——
# start 后 bot 回复「请计算：18 + 9 = ？直接回复答案数字。」，需在私聊里
# 直接发送计算结果。题目每次随机生成，答案由本地安全求值得出（不用 eval
# 执行任意输入，只允许 + - * / 与括号组成的算术表达式）。
MATH_VERIFY_RE = re.compile(r"请计算|直接回复答案数字")

# 题目表达式：中文提示后的数字/运算符，直到「= ？」为止；兼容全角字符
_MATH_EXPR_RE = re.compile(
    r"请计算\s*[:：]?\s*(?P<expr>[0-9０-９（(][0-9０-９+\-−＋－＊×xX✕÷/／％%（）()\s.]*?)"
    r"\s*[=＝]\s*[?？]"
)

# 全角数字/运算符 → 半角（×÷ 也一并转换）
_MATH_TRANSLATE = str.maketrans(
    "０１２３４５６７８９＋－＝×÷（）％＊／", "0123456789+-=*/()%*/"
)


def is_math_verify_message(message: Any) -> bool:
    """bot 回复是否为算术验证（要求直接回复答案数字）。"""
    return bool(MATH_VERIFY_RE.search(_message_text(message) or ""))


def extract_math_expression(message: Any) -> Optional[str]:
    """从「请计算：18 + 9 = ？直接回复答案数字。」提取算式（归一化为半角）。"""
    m = _MATH_EXPR_RE.search(_message_text(message) or "")
    if not m:
        return None
    expr = m.group("expr").translate(_MATH_TRANSLATE)
    expr = expr.replace("−", "-").replace("✕", "*").replace("×", "*")
    expr = re.sub(r"[xX]", "*", expr).replace("÷", "/").strip()
    return expr or None


def solve_math_expression(expr: str) -> Optional[str]:
    """安全求值四则运算表达式，返回答案字符串；无法解析时返回 None。

    只放行数字常量、+ - * / 与括号（含一元正负号），不执行函数调用、
    变量、幂运算等，避免把 bot 文本当代码执行。
    """
    expr = (expr or "").strip()
    if not expr or len(expr) > 64:
        return None
    try:
        tree = ast.parse(expr, mode="eval")
    except (SyntaxError, ValueError, TypeError):
        return None
    for node in ast.walk(tree):
        if isinstance(node, ast.Expression):
            continue
        # ast.walk 会单独遍历运算符节点（Add/Sub/…），需放行
        if isinstance(
            node,
            (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.UAdd, ast.USub),
        ):
            continue
        if isinstance(node, ast.BinOp) and isinstance(
            node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div)
        ):
            continue
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            continue
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            continue
        return None
    try:
        result = eval(  # noqa: S307 - 已按 AST 白名单校验，仅四则运算
            compile(tree, "<math-verify>", "eval"), {"__builtins__": {}}, {}
        )
    except Exception:
        return None
    if isinstance(result, float):
        result = round(result, 6)
        if result.is_integer():
            result = int(result)
    return str(result)


def math_verify_answer(message: Any) -> Optional[str]:
    """算术验证消息 → 应回复的答案字符串；非验证消息返回 None。"""
    expr = extract_math_expression(message)
    if not expr:
        return None
    return solve_math_expression(expr)


# —— LotteryBestBot 式回复解析 ——
# start 后不满足条件时 bot 回复「您需加入指定的群组/频道」，逐行列出
# 「🎫 加入-名称 ❌/✅」，名称是带 TEXT_URL 隐藏链接的文本。只提取
# ❌（未加入）行的链接目标，✅ 已加入行跳过；无链接实体的行不处理。
# 哪些 bot 使用该格式由 BOT_POLICIES 的 join_status_checklist 决定。


def _utf16_to_index(text: str, u16_offset: int) -> int:
    """Telegram 实体 offset 按 UTF-16 code units 计，转成 Python 字符索引。

    消息里含 🎫🎰🧸 等 emoji（UTF-16 占 2 位）时，直接用实体 offset 对齐
    Python 行区间会逐行漂移，导致实体被错分到相邻行而丢失加入目标。
    """
    if u16_offset <= 0:
        return 0
    units = 0
    for i, ch in enumerate(text):
        if units >= u16_offset:
            return i
        units += 2 if ord(ch) > 0xFFFF else 1
    return len(text)


def extract_join_status_targets(message: Any) -> List[str]:
    """从「加入-名称 ❌」式回复提取隐藏链接加入目标（仅未加入行）。"""
    text = _message_text(message)
    if not text or "加入" not in text:
        return []
    # 行区间表：实体 offset 定位所在行，据此判断该行是否为 ❌ 未加入
    bounds = _line_bounds(text)
    targets: List[str] = []
    seen: set = set()
    for attr in ("entities", "caption_entities"):
        for ent in getattr(message, attr, None) or []:
            target = _unjoined_row_target(text, bounds, ent)
            if target is None:
                continue
            key = target.lower()
            if key not in seen:
                seen.add(key)
                targets.append(target)
    return targets


def has_unactionable_checklist(message: Any) -> bool:
    """清单里有「加入-名称 ❌」未加入行，却解析不出任何可加入链接。

    @LotteryBestBot 式回复可能只列频道名称、不暴露 t.me 链接（或链接实体
    格式异常）。这种情况既无法加入，也不能当作参与成功：调用方应标记为
    不可操作并进入冷却，避免每轮重复 start 空转。
    发言数子行（不含「加入」）不算清单行；消息里存在任意可加入目标
    （隐藏链接/可见链接/按钮）时都不算不可操作。
    """
    text = _message_text(message)
    if not text or "加入" not in text or "❌" not in text:
        return False
    if extract_join_status_targets(message) or extract_channel_targets(message):
        return False
    return any(
        "加入" in line and "❌" in line and "✅" not in line
        for _ls, _le, line in _line_bounds(text)
    )


def _unjoined_row_target(
    text: str, bounds: List[Tuple[int, int, str]], ent: Any
) -> Optional[str]:
    """单个隐藏链接实体 → 所在「加入-名称 ❌」（未加入）行的链接目标。

    非 TEXT_URL/TEXT_LINK 实体、无 url 或所在行非未加入行（已加入 ✅
    或非加入行）时返回 None。
    """
    # 隐藏链接实体：Pyrogram 叫 TEXT_LINK，Telethon 叫 TEXT_URL
    ent_type = str(getattr(ent, "type", "")).upper()
    if "TEXT_URL" not in ent_type and "TEXT_LINK" not in ent_type:
        return None
    url = getattr(ent, "url", None)
    if not url:
        return None
    offset = _utf16_to_index(text, int(getattr(ent, "offset", 0) or 0))
    line = next((lt for ls, le, lt in bounds if ls <= offset < le), "")
    if "加入" not in line or "❌" not in line or "✅" in line:
        return None
    return _tme_join_target(str(url))


def extract_channel_targets(message: Any) -> List[str]:
    """从消息文本/实体/按钮中提取频道与群组加入目标（激进模式）。

    返回可供 join_chat 的目标列表：
      - 公开频道/群组用户名（"SomeChannel"，不带 @）
      - 私有邀请链接（"https://t.me/+hash" 或 "https://t.me/joinchat/hash"）
    排除：start/startgroup/startapp 深度链接、帖子路径链接（t.me/x/123）。
    """
    targets: List[str] = []
    seen: set = set()

    def _add(item: str) -> None:
        key = item.lower()
        if key not in seen:
            seen.add(key)
            targets.append(item)

    for candidate in _iter_candidate_urls(message):
        if candidate.lower().startswith("tg://resolve"):
            # tg://resolve?domain=xxx 形态的隐藏链接
            query = parse_qs(urlparse(candidate).query)
            domain = (query.get("domain") or [""])[0]
            if re.fullmatch(r"[A-Za-z0-9_]{5,32}", domain or ""):
                _add(domain)
            continue
        for match in re.finditer(r"\S+", candidate):
            _collect_channel_piece(match.group(0), _add)
    return targets


def _collect_channel_piece(piece: str, add: Callable[[str], None]) -> None:
    """解析单个空白分隔词元，把其中可 join 的频道/群组目标经 add 收集。

    t.me 帖子路径链接（t.me/x/123）与 start/startgroup/startapp bot
    深度链接不属于加入目标，跳过；私有邀请链接转成完整 https 链接。
    """
    m = _TME_CHANNEL_RE.search(piece)
    if m is not None:
        target = m.group("target")
        rest = m.group("rest") or ""
        if target.lower().startswith(("+", "joinchat/")):
            # 私有邀请链接
            add(f"https://t.me/{target}")
            return
        if rest not in ("", "/") and not rest.startswith("?"):
            return  # 帖子/消息路径链接（t.me/x/123），不能 join
        if rest.startswith("?"):
            query = parse_qs(urlparse(rest).query)
            if any(k in query for k in ("start", "startgroup", "startapp")):
                return  # bot 深度链接，不属于加入目标
        add(target)
    for am in _AT_CHANNEL_RE.finditer(piece):
        add(am.group(1))
