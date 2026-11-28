"""账号频道/群组已满（CHANNELS_TOO_MUCH）→ 消息提醒 + 自动退频道的回归测试。"""

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone

from tg_signer.giveaway_core import GiveawayEngine
from tg_signer.webui import auto_leave, giveaway
from tg_signer.webui.messages import collect_messages, message_sort_key


class _FullClient:
    """加入任何频道都回报频道数已满的假客户端。"""

    def __init__(self):
        self.calls = 0

    async def join_chat(self, target):
        self.calls += 1
        raise RuntimeError(
            "[400 CHANNELS_TOO_MUCH] You have joined too many channels/groups"
        )


def _engine(events, logs):
    engine = GiveawayEngine(state=None)
    engine.on_event = events.append
    engine.log = logs.append
    engine.join_pace_range = (0.0, 0.0)
    engine.resolve_pace_range = (0.0, 0.0)
    return engine


def test_join_reports_channels_full_once():
    events, logs = [], []
    engine = _engine(events, logs)
    client = _FullClient()
    assert asyncio.run(
        engine._join_single_target("alice", client, "@chan", "测试")
    ) == (False, False)
    assert client.calls == 1
    full = [e for e in events if e.get("type") == "channels_full"]
    assert len(full) == 1
    assert full[0]["account"] == "alice"
    assert "@chan" in full[0]["detail"]
    # 同一账号本轮不再重复回报，也不重复触发自动退频道
    assert asyncio.run(
        engine._join_single_target("alice", _FullClient(), "@chan2", "测试")
    ) == (False, False)
    assert len([e for e in events if e.get("type") == "channels_full"]) == 1


def test_monitor_join_channels_full_stops_retry():
    events, logs = [], []
    engine = _engine(events, logs)
    exc = RuntimeError("[400 CHANNELS_TOO_MUCH] You have joined too many channels")
    assert engine._monitor_join_error_handled("bob", "@chan", "bob|@chan", exc) is True
    assert "bob|@chan" in engine._join_cache
    assert [e["type"] for e in events] == ["channels_full"]


def test_create_auto_leave_task_defaults_and_dedupe(tmp_path):
    task = auto_leave.create_auto_leave_task(tmp_path, "alice", detail="加入 @chan")
    assert task is not None
    assert task["days"] == 1
    assert task["scan_types"] == "channel"
    assert task["auto_leave"] is True
    assert task["skip_pinned"] is True
    assert task["keywords"] == list(auto_leave.UNSELECT_KEYWORDS)
    assert task["accounts"] == ["alice"]
    assert task["trigger"] == "channels_full"
    assert task["status"] == "待执行"
    # 同账号已有排队/运行中的自动任务：不重复创建
    assert auto_leave.create_auto_leave_task(tmp_path, "alice") is None
    # 上个任务进入终态后可再次创建
    auto_leave._patch_leave_task(
        tmp_path, task["id"], status="完成：自动退出 2 个，待确认 0 个"
    )
    assert auto_leave.create_auto_leave_task(tmp_path, "alice") is not None
    assert len(auto_leave.load_leave_tasks(tmp_path)) == 2


def test_run_auto_leave_task_leaves_unprotected(tmp_path, monkeypatch):
    task = auto_leave.create_auto_leave_task(tmp_path, "alice", status="待执行")
    found = [
        {
            "key": "alice:1",
            "account": "alice",
            "chat_id": 1,
            "title": "抽奖频道",
            "type": "CHANNEL",
            "age_days": 3,
        },
        {
            "key": "alice:2",
            "account": "alice",
            "chat_id": 2,
            "title": "普通频道",
            "type": "CHANNEL",
            "age_days": 4,
        },
    ]
    calls = {}

    async def fake_scan(
        account,
        session_dir,
        days,
        scan_types,
        skip_pinned,
        log,
        skip_keywords=None,
        workdir=None,
    ):
        calls.update(
            account=account,
            days=days,
            scan_types=scan_types,
            skip_pinned=skip_pinned,
            skip_keywords=skip_keywords,
            workdir=workdir,
        )
        return [dict(r) for r in found]

    async def fake_leave(
        account, session_dir, rows, log, should_stop=None, workdir=None
    ):
        calls["left"] = [r["title"] for r in rows]
        return {r["key"] for r in rows}

    monkeypatch.setattr(auto_leave, "scan_stale_chats", fake_scan)
    monkeypatch.setattr(auto_leave, "_leave_rows", fake_leave)

    asyncio.run(auto_leave.run_auto_leave_task(tmp_path, tmp_path, task["id"]))

    saved = auto_leave.load_leave_tasks(tmp_path)[0]
    assert saved["status"] == "完成：自动退出 1 个，待确认 1 个"
    assert [r["title"] for r in saved["rows"]] == ["抽奖频道"]
    assert saved["start_time"]
    assert calls["days"] == 1
    assert calls["scan_types"] == "channel"
    assert calls["workdir"] == tmp_path
    assert calls["left"] == ["普通频道"]


def test_days_threshold_supports_fractional_values(tmp_path, monkeypatch):
    task = auto_leave.create_auto_leave_task(tmp_path, "alice", days=0.5)
    assert task["days"] == 0.5
    calls = {}

    async def fake_scan(
        account,
        session_dir,
        days,
        scan_types,
        skip_pinned,
        log,
        skip_keywords=None,
        workdir=None,
    ):
        calls["days"] = days
        return []

    monkeypatch.setattr(auto_leave, "scan_stale_chats", fake_scan)
    asyncio.run(auto_leave.run_auto_leave_task(tmp_path, tmp_path, task["id"]))
    assert calls["days"] == 0.5

    assert auto_leave._to_days("0.5", 7) == 0.5
    assert auto_leave._to_days(None, 7) == 7
    assert auto_leave._fmt_days(1.5) == "1.5"
    assert auto_leave._fmt_days(2.0) == "2"


def test_legacy_config_zero_days_migrates_without_becoming_default(tmp_path):
    # 旧配置里的 0（扫描全部）迁移成任务后必须仍是 0，不能被 `or 7` 兜底成 7
    (tmp_path / auto_leave.CONFIG_NAME).write_text(
        json.dumps({"accounts": ["alice"], "days": 0}), encoding="utf-8"
    )
    tasks = auto_leave.load_leave_tasks(tmp_path)
    assert len(tasks) == 1
    assert tasks[0]["days"] == 0


def test_as_utc_handles_pyrogram_message_dates():
    # Pyrogram 2.x 的 message.date 由 datetime.fromtimestamp(ts) 生成（本地时区 naive）
    ts = 1792000000
    assert auto_leave._as_utc(datetime.fromtimestamp(ts)) == datetime.fromtimestamp(
        ts, timezone.utc
    )
    # aware datetime 也能直接换算，不受本地时区影响
    aware = datetime.fromtimestamp(ts, timezone(timedelta(hours=8)))
    assert auto_leave._as_utc(aware) == datetime.fromtimestamp(ts, timezone.utc)


def test_channels_full_alert_message_deduped(tmp_path):
    # client=None：顶部通知在无浏览器上下文时静默失败，不影响持久化
    giveaway._handle_channels_full_event(
        None, tmp_path, {"account": "alice", "detail": "加入 @a"}
    )
    giveaway._handle_channels_full_event(
        None, tmp_path, {"account": "alice", "detail": "加入 @b"}
    )
    alerts = giveaway.load_channels_full_alerts(tmp_path)
    assert len(alerts) == 1
    assert alerts[0]["detail"] == "加入 @b"

    msgs = [m for m in collect_messages(tmp_path) if m["tag"] == "频道已满"]
    assert len(msgs) == 1
    assert "alice" in msgs[0]["text"]
    assert "退频道任务" in msgs[0]["text"]


class _FakeChat:
    def __init__(self, chat_id, title, ctype="CHANNEL", creator=False):
        self.id = chat_id
        self.title = title
        self.type = f"ChatType.{ctype}"
        self.is_creator = creator


class _FakeDialog:
    def __init__(self, chat, days_ago=5):
        self.chat = chat
        self.pinned_message = None
        self.top_message = type(
            "_Msg", (), {"date": datetime.now(timezone.utc) - timedelta(days=days_ago)}
        )()


class _FakeDialogsClient:
    def __init__(self, dialogs):
        self._dialogs = dialogs

    async def connect(self):
        return True

    async def get_dialogs(self):
        for dialog in self._dialogs:
            yield dialog


def test_skip_keywords_config_roundtrip(tmp_path):
    assert auto_leave.load_skip_keywords(tmp_path) == []
    cfg = auto_leave.load_config(tmp_path)
    cfg["skip_keywords"] = ["鲸鱼", "yy"]
    auto_leave.save_config(tmp_path, cfg)
    assert auto_leave.load_skip_keywords(tmp_path) == ["鲸鱼", "yy"]


def test_default_keywords_config_roundtrip(tmp_path):
    # 未配置时回落到内置默认值
    assert auto_leave.load_default_keywords(tmp_path) == list(
        auto_leave.UNSELECT_KEYWORDS
    )
    cfg = auto_leave.load_config(tmp_path)
    cfg["default_keywords"] = ["自定义保护字"]
    auto_leave.save_config(tmp_path, cfg)
    assert auto_leave.load_default_keywords(tmp_path) == ["自定义保护字"]
    # 频道已满自动任务与迁移出的默认任务都使用页面级配置
    task = auto_leave.create_auto_leave_task(tmp_path, "alice")
    assert task["keywords"] == ["自定义保护字"]
    # 配置为空时回落内置默认
    cfg["default_keywords"] = []
    auto_leave.save_config(tmp_path, cfg)
    assert auto_leave.load_default_keywords(tmp_path) == list(
        auto_leave.UNSELECT_KEYWORDS
    )


def test_scan_stale_chats_skips_configured_titles(tmp_path, monkeypatch):
    dialogs = [
        _FakeDialog(_FakeChat(1, "鲸鱼福利频道")),
        _FakeDialog(_FakeChat(2, "YY 通知")),
        _FakeDialog(_FakeChat(3, "普通频道")),
    ]
    logs = []
    monkeypatch.setattr(
        auto_leave, "get_client", lambda *a, **k: _FakeDialogsClient(dialogs)
    )

    async def _noop_disconnect(*_a, **_k):
        return None

    monkeypatch.setattr(auto_leave, "safe_disconnect", _noop_disconnect)

    rows = asyncio.run(
        auto_leave.scan_stale_chats(
            "alice",
            tmp_path,
            1,
            "channel",
            True,
            logs.append,
            skip_keywords=["鲸鱼", "yy"],
        )
    )
    assert [r["title"] for r in rows] == ["普通频道"]
    assert any("跳过指定频道/群组" in line for line in logs)


def _read_limits(workdir):
    from tg_signer.giveaway_state import GiveawayState

    state = GiveawayState(workdir)
    try:
        return state.active_account_limits()
    finally:
        state.close()


def test_leave_one_floodwait_records_account_limit(tmp_path, monkeypatch):
    """退出时的 FloodWait 同步写入 account_limits（账户页可展示）。"""
    from pyrogram.errors import FloodWait

    class FloodLeaveClient:
        async def leave_chat(self, chat_id):
            raise FloodWait(value=2)

    async def fake_sleep(seconds):
        return None

    monkeypatch.setattr(auto_leave.asyncio, "sleep", fake_sleep)

    logs = []
    ok = asyncio.run(
        auto_leave.leave_one(
            FloodLeaveClient(),
            -100123,
            "测试频道",
            logs.append,
            account="alice",
            workdir=tmp_path,
        )
    )
    assert ok is False
    entry = _read_limits(tmp_path)["alice"][0]
    assert entry["kind"] == "flood_wait"
    assert entry["note"] == "测试频道"
    assert entry["until"] > time.time()


def test_scan_stale_chats_floodwait_records_account_limit(tmp_path, monkeypatch):
    """扫描对话时的 FloodWait 同步写入 account_limits（账户页可展示）。"""
    from pyrogram.errors import FloodWait

    class FloodDialogsClient:
        async def connect(self):
            return True

        async def get_dialogs(self):
            raise FloodWait(value=5)
            yield  # pragma: no cover

    async def fake_sleep(seconds):
        return None

    monkeypatch.setattr(auto_leave.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(auto_leave, "get_client", lambda *a, **k: FloodDialogsClient())

    async def _noop_disconnect(*_a, **_k):
        return None

    monkeypatch.setattr(auto_leave, "safe_disconnect", _noop_disconnect)

    logs = []
    rows = asyncio.run(
        auto_leave.scan_stale_chats(
            "alice",
            tmp_path,
            1,
            "channel",
            True,
            logs.append,
            workdir=tmp_path,
        )
    )
    assert rows == []
    assert any("扫描触发限流" in line for line in logs)
    entry = _read_limits(tmp_path)["alice"][0]
    assert entry["kind"] == "flood_wait"
    assert entry["until"] > time.time()


_DETAIL_ROWS = [
    {
        "key": "alice:1",
        "account": "alice",
        "chat_id": 1,
        "title": "福利抽奖频道",
        "type": "CHANNEL",
        "age_days": 30.0,
    },
    {
        "key": "alice:2",
        "account": "alice",
        "chat_id": 2,
        "title": "技术交流群",
        "type": "SUPERGROUP",
        "age_days": 12.0,
    },
    {
        "key": "bob:1",
        "account": "bob",
        "chat_id": 1,
        "title": "福利抽奖频道",
        "type": "CHANNEL",
        "age_days": 30.0,
    },
]


def test_filter_detail_rows_fuzzy_text_matches_title_and_account():
    """模糊搜索：分词后全部命中频道名或账号名才保留，且不区分大小写。"""
    assert [r["key"] for r in auto_leave.filter_detail_rows(_DETAIL_ROWS, "抽奖")] == [
        "alice:1",
        "bob:1",
    ]
    assert [r["key"] for r in auto_leave.filter_detail_rows(_DETAIL_ROWS, "bob")] == [
        "bob:1"
    ]
    # 多个关键词需要同时命中（标题 + 账号）
    assert [
        r["key"] for r in auto_leave.filter_detail_rows(_DETAIL_ROWS, "福利 alice")
    ] == ["alice:1"]
    assert auto_leave.filter_detail_rows(_DETAIL_ROWS, "不存在的关键词") == []
    # 空关键字表示不过滤
    assert len(auto_leave.filter_detail_rows(_DETAIL_ROWS, "   ")) == 3


def test_filter_detail_rows_account_and_type_filters():
    """账号/类型筛选可与关键字叠加，任一为空表示该项不过滤。"""
    assert [
        r["key"] for r in auto_leave.filter_detail_rows(_DETAIL_ROWS, account="bob")
    ] == ["bob:1"]
    assert [
        r["key"]
        for r in auto_leave.filter_detail_rows(_DETAIL_ROWS, chat_type="SUPERGROUP")
    ] == ["alice:2"]
    assert [
        r["key"]
        for r in auto_leave.filter_detail_rows(
            _DETAIL_ROWS, text="频道", account="alice", chat_type="CHANNEL"
        )
    ] == ["alice:1"]


def test_chat_type_label_maps_known_types():
    assert auto_leave.chat_type_label("CHANNEL") == "频道"
    assert auto_leave.chat_type_label("GROUP") == "群组"
    assert auto_leave.chat_type_label("SUPERGROUP") == "超级群组"
    assert auto_leave.chat_type_label("") == "—"
    assert auto_leave.chat_type_label("CHAT") == "CHAT"


def test_message_sort_key_orders_by_time_without_strptime():
    """消息时间（%m-%d %H:%M:%S）排序：手工解析，不触发 Python 3.14 的弃用警告。"""
    keys = [
        {"key": "a", "tag": "消息", "time": "10-29 08:00:00"},
        {"key": "b", "tag": "消息", "time": "10-29 21:30:00"},
        {"key": "c", "tag": "消息", "time": "10-28 23:59:59"},
        {"key": "d", "tag": "消息", "time": "坏数据"},
    ]
    ordered = [
        m["key"]
        for m in sorted(
            keys,
            key=lambda m: message_sort_key(m, read_keys=set(), pin_keys=frozenset()),
        )
    ]
    # 同组内按时间倒序（新消息在前），无法解析的排在最后
    assert ordered == ["b", "a", "c", "d"]


def _seed_channel_stats(workdir, account="alice"):
    from tg_signer.webui.channel_stats import STATS_FILE

    data = {
        "updated_at": "2026-11-24 10:00:00",
        "accounts": {
            account: {
                "account": account,
                "joined": 12,
                "limit": 500,
                "premium": False,
                "channel": 10,
                "supergroup": 2,
                "basic_group": 3,
                "private": 5,
                "scanned": 20,
                "updated_at": "2026-11-24 10:00:00",
                "error": "",
            }
        },
    }
    (workdir / STATS_FILE).write_text(json.dumps(data), encoding="utf-8")


def _stats_record(workdir, account="alice"):
    from tg_signer.webui.channel_stats import load_stats

    return load_stats(workdir)["accounts"][account]


def test_drop_joined_stats_decrements_and_clamps(tmp_path):
    """退出频道后统计就地 -1（频道与其名额），计数为 0 时不再减成负数。"""
    from tg_signer.webui.channel_stats import drop_joined_stats, load_stats

    _seed_channel_stats(tmp_path)
    drop_joined_stats(tmp_path, "alice", "CHANNEL")
    rec = _stats_record(tmp_path)
    assert rec["channel"] == 9
    assert rec["joined"] == 11
    # 基础群不计入名额，只减自身计数
    drop_joined_stats(tmp_path, "alice", "GROUP")
    rec = _stats_record(tmp_path)
    assert rec["basic_group"] == 2
    assert rec["joined"] == 11
    # 未统计过的账号：没有基数可减，不凭空造记录
    drop_joined_stats(tmp_path, "bob", "CHANNEL")
    assert "bob" not in load_stats(tmp_path)["accounts"]


def test_leave_one_success_updates_channel_stats(tmp_path):
    """真实退出成功后自动把该账号统计 -1，无需再手动「更新统计」。"""
    from tg_signer.webui.channel_stats import load_stats, load_stats_log

    _seed_channel_stats(tmp_path)

    class OkLeaveClient:
        async def leave_chat(self, chat_id):
            return True

    logs = []
    ok = asyncio.run(
        auto_leave.leave_one(
            OkLeaveClient(),
            -100123,
            "测试频道",
            logs.append,
            account="alice",
            workdir=tmp_path,
            kind="CHANNEL",
        )
    )
    assert ok is True
    rec = load_stats(tmp_path)["accounts"]["alice"]
    assert rec["channel"] == 9
    assert rec["joined"] == 11
    # 统计日志里留痕，便于在频道统计页回看
    assert any("统计 -1" in line for line in load_stats_log(tmp_path))
