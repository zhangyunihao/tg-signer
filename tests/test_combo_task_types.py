"""组合任务新增子任务类型（自动抽奖/批量退频道）的 spec 构建与 runner 纯函数测试。"""

import asyncio
import json
from pathlib import Path

from tg_signer.giveaway_runner import engine_kwargs_from_spec
from tg_signer.leave_runner import filter_candidates
from tg_signer.webui import task_panel as sign_mod
from tg_signer.webui.sign import TaskRunnerBlock, build_combo_sub_spec


def test_build_combo_sub_spec_leave(tmp_path):
    """批量退频道子任务：优先按任务名读取任务配置；「默认配置」回退全局配置。"""
    from tg_signer.webui.auto_leave import (
        UNSELECT_KEYWORDS,
        save_config,
        save_leave_tasks,
    )

    save_config(tmp_path, {"days": 14, "include_groups": True, "skip_pinned": False})
    # 无同名任务 → 回退全局配置
    spec = build_combo_sub_spec(
        "alice",
        {"type": "批量退频道 (auto leave)", "task": "默认配置"},
        tmp_path,
    )
    assert spec is not None
    assert spec["module"] == "tg_signer.leave_runner"
    assert spec["label"] == "批量退频道 (auto leave) · 默认配置"
    inner = spec["spec"]
    assert inner["account"] == "alice"
    assert inner["session_dir"] == "."
    assert inner["workdir"] == str(tmp_path)  # 限流同步到账户页用
    assert inner["days"] == 14
    assert inner["include_groups"] is True
    assert inner["skip_pinned"] is False
    assert inner["exclude_keywords"] == list(UNSELECT_KEYWORDS)

    # 按任务名命中 → 使用该任务自己的配置
    save_leave_tasks(
        tmp_path,
        [
            {
                "id": "leave_test1",
                "name": "夜世轩任务",
                "accounts": ["alice"],
                "days": 30,
                "include_groups": False,
                "skip_pinned": True,
                "keywords": ["抽奖", "榜"],
                "auto_leave": False,
            }
        ],
    )
    spec = build_combo_sub_spec(
        "alice",
        {"type": "批量退频道 (auto leave)", "task": "夜世轩任务"},
        tmp_path,
    )
    assert spec is not None
    inner = spec["spec"]
    assert inner["days"] == 30
    assert inner["include_groups"] is False
    assert inner["scan_types"] == "channel"  # 旧任务 include_groups=False → 仅频道
    assert inner["include_keywords"] == []
    assert inner["skip_pinned"] is True
    assert inner["exclude_keywords"] == ["抽奖", "榜"]
    assert inner["auto_leave"] is False  # 仅扫描，不自动退出


def test_scan_types_of_mapping():
    """扫描范围推导：显式 scan_types 优先；旧 include_groups 布尔回退推导。"""
    from tg_signer.webui.auto_leave import _scan_types_of

    assert _scan_types_of({"scan_types": "group"}) == "group"
    assert _scan_types_of({"scan_types": "both", "include_groups": False}) == "both"
    assert _scan_types_of({"include_groups": True}) == "both"
    assert _scan_types_of({}) == "channel"
    assert _scan_types_of({"scan_types": "非法值"}) == "channel"


def test_build_combo_sub_spec_giveaway(tmp_path):
    """自动抽奖子任务：按任务名加载抽奖任务配置。"""
    store_path = tmp_path / "giveaway_tasks.json"
    store_path.write_text(
        json.dumps(
            {
                "seq": 2,
                "tasks": {
                    "5": {
                        "accounts": ["alice"],
                        "chats": ["-100123", "@chan"],
                        "session_dir": ".",
                        "keywords": ["上海"],
                        "auto_scan": True,
                        "auto_join": True,
                        "ignore_history": True,
                        "max_joins": None,
                        "delay_min": 3,
                        "delay_max": 10,
                        "confirm_wait": 8,
                    }
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    spec = build_combo_sub_spec(
        "alice", {"type": "自动抽奖 (giveaway run)", "task": "5"}, tmp_path
    )
    assert spec is not None
    assert spec["module"] == "tg_signer.giveaway_runner"
    inner = spec["spec"]
    assert inner["account"] == "alice"
    assert inner["workdir"] == str(tmp_path)
    assert inner["task"] == "5"
    assert inner["chats"] == ["-100123", "@chan"]
    assert inner["keywords"] == ["上海"]
    assert inner["delay_min"] == 3 and inner["delay_max"] == 10

    # 任务不存在 → None
    assert (
        build_combo_sub_spec(
            "alice", {"type": "自动抽奖 (giveaway run)", "task": "999"}, tmp_path
        )
        is None
    )


def test_build_combo_sub_spec_cli_types(tmp_path):
    """原有 CLI 型子任务的参数构建不变。"""
    spec = build_combo_sub_spec(
        "bob", {"type": "签到 (run-once)", "task": "任务A"}, tmp_path
    )
    assert spec == {
        "label": "签到 (run-once) · 任务A",
        "args": ["-w", str(tmp_path), "-a", "bob", "run-once", "任务A"],
    }
    assert (
        build_combo_sub_spec("bob", {"type": "未知类型", "task": "x"}, tmp_path) is None
    )


def test_leave_runner_filter_candidates():
    rows = [
        {"title": "普通频道A", "key": "1"},
        {"title": "某抽奖频道", "key": "2"},
        {"title": "某某榜", "key": "3"},
        {"title": "普通群B", "key": "4"},
    ]
    out = filter_candidates(rows, ["抽奖", "榜"])
    assert [r["key"] for r in out] == ["1", "4"]
    assert filter_candidates(rows, []) == rows
    assert filter_candidates(rows, ["不存在词"])[0]["key"] in {"1", "2", "3", "4"}


def test_combo_runonce_lists_history_tasks(monkeypatch):
    """签到 (run-once) 的组合任务下拉应列出 signs/ 下所有签到任务（含从未执行过的），
    并合并历史执行过的任务名，附账号/频道摘要。"""
    monkeypatch.setattr(
        sign_mod,
        "load_task_history",
        lambda: [
            {
                "task_type": "签到 (run-once)",
                "task_name": "旧任务",
                "accounts": "",
            },
            {"task_type": "签到 (run 定时)", "task_name": "定时任务"},
            {"task_type": "自动抽奖 (giveaway run)", "task_name": "3"},
            {"task_type": "签到 (run-once)", "task_name": "my-sign", "accounts": ""},
            {
                "task_type": "签到 (run-once)",
                "task_name": "旧任务",
                "accounts": "alice, bob",
            },
        ],
    )
    monkeypatch.setattr(sign_mod, "load_task_accounts", dict)
    monkeypatch.setattr(
        sign_mod, "list_task_names", lambda kind, wd: ["my-sign", "new-task"]
    )

    class _FakeEntry:
        payload = {
            "chats": [
                {"name": "频道A"},
                {"name": None, "chat_id": -100123},
            ]
        }

    monkeypatch.setattr(sign_mod, "load_config", lambda *a, **k: _FakeEntry())

    # 跳过 __init__（不建 UI），仅用方法逻辑
    blk = TaskRunnerBlock.__new__(TaskRunnerBlock)

    names = blk._get_combo_task_names("签到 (run-once)")
    assert names == {
        "my-sign": "my-sign｜账号：未绑定｜频道：频道A、-100123",
        "new-task": "new-task｜账号：未绑定｜频道：频道A、-100123",
        "旧任务": "旧任务｜账号：alice, bob｜频道：频道A、-100123",
    }  # 配置里的任务按名称排序在前，仅出现在历史中的任务排后

    # 有账号绑定的任务优先显示绑定账号（而非历史执行账号）
    monkeypatch.setattr(
        sign_mod,
        "load_task_accounts",
        lambda: {"签到 (run-once)|my-sign": ["alice"]},
    )
    names = blk._get_combo_task_names("签到 (run-once)")
    assert names["my-sign"].startswith("my-sign｜账号：alice")

    # 配置读取失败时频道显示「未设置」，不影响任务列出
    def _boom(*a, **k):
        raise FileNotFoundError("x")

    monkeypatch.setattr(sign_mod, "load_config", _boom)
    names = blk._get_combo_task_names("签到 (run-once)")
    assert names["my-sign"].endswith("频道：未设置")

    # 退频道类型：任务列表模式，仅列出「自动退出」任务（排除仅扫描任务）
    monkeypatch.setattr(
        sign_mod,
        "_load_leave_tasks",
        lambda _wd: [
            {
                "id": "leave_t1",
                "name": "夜世轩任务",
                "accounts": ["alice"],
                "days": 30,
                "auto_leave": False,
            },
            {
                "id": "leave_t2",
                "name": "自动退任务",
                "accounts": ["bob"],
                "days": 14,
                "auto_leave": True,
            },
        ],
    )
    opts = blk._get_combo_task_names("批量退频道 (auto leave)")
    assert opts == {
        # 序号与「批量退频道」tab 一致：按创建顺序编号（leave_t2 是第 2 个任务），
        # 与自动抽奖风格一致，不带井号
        "自动退任务": "2｜自动退任务（14天｜自动退出｜账号：bob）",
    }  # 仅自动退出任务列出，仅扫描任务被排除
    # 无任务时返回空（无兜底项）
    monkeypatch.setattr(sign_mod, "_load_leave_tasks", lambda _wd: [])
    assert blk._get_combo_task_names("批量退频道 (auto leave)") == {}


def test_combo_giveaway_options_show_accounts_chats(monkeypatch):
    """自动抽奖的任务下拉应显示「编号｜账号｜监控对象（优先名称）」，选中值仍是任务编号。"""
    monkeypatch.setattr(
        sign_mod,
        "_load_giveaway_store",
        lambda _wd: {
            "tasks": {
                "3": {"accounts": ["alice", "bob"], "chats": ["@c1", "-100x"]},
                "7": {"accounts": [], "chats": []},
            }
        },
    )
    # 已缓存的 chat_id 显示名称，未缓存的保留原 id
    monkeypatch.setattr(
        sign_mod,
        "_chat_title_map",
        lambda _wd: {"-100x": "鲸鱼群组"},
    )

    blk = TaskRunnerBlock.__new__(TaskRunnerBlock)

    opts = blk._get_combo_task_names("自动抽奖 (giveaway run)")
    assert opts["3"] == "3｜频道/群组｜账号：alice、bob｜监控：@c1、鲸鱼群组"
    assert opts["7"] == "7｜频道/群组｜账号：未设置｜监控：未设置"
    # 超过 5 个监控对象截断显示
    monkeypatch.setattr(
        sign_mod,
        "_load_giveaway_store",
        lambda _wd: {
            "tasks": {"2": {"accounts": ["a"], "chats": [f"@c{i}" for i in range(7)]}}
        },
    )
    opts = blk._get_combo_task_names("自动抽奖 (giveaway run)")
    assert opts["2"].endswith("等7个")


def test_combo_giveaway_options_show_source_type(monkeypatch):
    """组合任务选择抽奖子任务时标注三种类型，构建 spec 时带上类型字段。"""
    monkeypatch.setattr(
        sign_mod,
        "_load_giveaway_store",
        lambda _wd: {
            "tasks": {
                "1": {"accounts": ["a"], "chats": ["-1001"]},
                "2": {
                    "accounts": ["a"],
                    "chats": ["BaibaoxiangCjBot"],
                    "source_type": "bot",
                    "bot_username": "BaibaoxiangCjBot",
                    "scan_limit": 200,
                },
                "3": {
                    "accounts": ["a"],
                    "chats": ["BaibaoxiangCjBot"],
                    "source_type": "win",
                    "bot_username": "BaibaoxiangCjBot",
                    "scan_limit": 200,
                },
            }
        },
    )
    monkeypatch.setattr(sign_mod, "_chat_title_map", lambda _wd: {})
    blk = TaskRunnerBlock.__new__(TaskRunnerBlock)
    opts = blk._get_combo_task_names("自动抽奖 (giveaway run)")
    assert "频道/群组" in opts["1"]
    assert "百宝箱扫描" in opts["2"]
    assert "中奖扫描" in opts["3"]

    spec = build_combo_sub_spec(
        "a", {"type": "自动抽奖 (giveaway run)", "task": "3"}, "."
    )
    assert spec is not None
    inner = spec["spec"]
    assert inner["source_type"] == "win"
    assert inner["bot_username"] == "BaibaoxiangCjBot"
    assert inner["scan_limit"] == 200


def test_combo_sub_accounts_resolution(monkeypatch):
    """组合子任务使用自身绑定的账号：抽奖取任务配置、退频道取任务账号、
    签到 run-once 取任务绑定（无绑定时回退最近一次执行记录）。"""
    monkeypatch.setattr(
        sign_mod,
        "_load_giveaway_store",
        lambda _wd: {"tasks": {"6": {"accounts": ["鲸鱼cinq"]}, "8": {}}},
    )
    monkeypatch.setattr(
        sign_mod,
        "_load_leave_tasks",
        lambda _wd: [
            {"name": "仅扫描任务", "accounts": ["alice"], "auto_leave": False},
            {"name": "退频道任务", "accounts": ["bob"], "auto_leave": True},
        ],
    )
    monkeypatch.setattr(
        sign_mod, "_load_leave_config", lambda _wd: {"accounts": ["legacy"]}
    )
    monkeypatch.setattr(
        sign_mod,
        "load_task_accounts",
        lambda: {"签到 (run-once)|任务A": ["alice", "bob"]},
    )
    monkeypatch.setattr(
        sign_mod,
        "load_task_history",
        lambda: [
            {"task_type": "签到 (run-once)", "task_name": "任务B", "accounts": ""},
            {
                "task_type": "签到 (run-once)",
                "task_name": "任务B",
                "accounts": "carol, dave",
            },
        ],
    )

    # 抽奖：取任务配置中的账号
    assert sign_mod._combo_sub_accounts(
        {"type": "自动抽奖 (giveaway run)", "task": "6"}, None
    ) == ["鲸鱼cinq"]
    # 抽奖任务未设置账号 → 空
    assert (
        sign_mod._combo_sub_accounts(
            {"type": "自动抽奖 (giveaway run)", "task": "8"}, None
        )
        == []
    )
    # 退频道：按任务名取账号
    assert sign_mod._combo_sub_accounts(
        {"type": "批量退频道 (auto leave)", "task": "退频道任务"}, None
    ) == ["bob"]
    # 退频道任务不存在 → 回退旧版全局配置
    assert sign_mod._combo_sub_accounts(
        {"type": "批量退频道 (auto leave)", "task": "不存在"}, None
    ) == ["legacy"]
    # 签到 run-once：优先任务绑定账号
    assert sign_mod._combo_sub_accounts(
        {"type": "签到 (run-once)", "task": "任务A"}, None
    ) == ["alice", "bob"]
    # 无绑定时回退最近一次执行记录（最新记录在前，取第一个命中的）
    assert sign_mod._combo_sub_accounts(
        {"type": "签到 (run-once)", "task": "任务B"}, None
    ) == ["carol", "dave"]
    # 完全无来源 → 空
    assert (
        sign_mod._combo_sub_accounts({"type": "签到 (run-once)", "task": "任务C"}, None)
        == []
    )


def test_giveaway_runner_engine_kwargs():
    kwargs = engine_kwargs_from_spec(
        {
            "account": "alice",
            "chats": ["-100123"],
            "keywords": ["上海", "红包"],
            "delay_min": 10,
            "delay_max": 3,
            "max_joins": "",
            "confirm_wait": 0,
        }
    )
    assert kwargs["accounts"] == ["alice"]
    assert kwargs["delay_range"] == (3.0, 10.0)  # 上下限自动归序
    assert kwargs["max_joins"] is None  # 空值 → 无上限
    assert kwargs["confirm_wait"] == 0
    # 旧任务未配置限流保护：保持 None，由引擎使用默认常量
    assert kwargs["join_pace_range"] is None
    assert kwargs["resolve_pace_range"] is None
    assert kwargs["join_hourly_cap"] is None
    assert kwargs["join_daily_cap"] is None
    assert kwargs["join_flood_buffer"] is None


def test_giveaway_runner_limits_from_spec():
    """任务级限流保护参数（WebUI 配置）要透传到引擎。"""
    kwargs = engine_kwargs_from_spec(
        {
            "account": "alice",
            "join_pace_min": 60,
            "join_pace_max": 30,
            "resolve_pace_min": 1,
            "resolve_pace_max": 3,
            "join_hourly_cap": 4,
            "join_daily_cap": 12,
            "join_flood_buffer": 0,
        }
    )
    assert kwargs["join_pace_range"] == (60.0, 30.0)  # 引擎内部再归序
    assert kwargs["resolve_pace_range"] == (1.0, 3.0)
    assert kwargs["join_hourly_cap"] == 4
    assert kwargs["join_daily_cap"] == 12
    assert kwargs["join_flood_buffer"] == 0


def test_giveaway_runner_expired_stop_streak_from_spec():
    """连续已开奖止损条数随任务配置透传；旧任务缺省由引擎回退默认值。"""
    kwargs = engine_kwargs_from_spec({"account": "alice", "expired_stop_streak": "3"})
    assert kwargs["expired_stop_streak"] == 3
    kwargs = engine_kwargs_from_spec({"account": "alice"})
    assert kwargs["expired_stop_streak"] is None


def test_giveaway_runner_engine_kwargs_multi_accounts():
    """WebUI 抽奖任务把账号列表传给子进程（而非单个 account）。"""
    kwargs = engine_kwargs_from_spec(
        {"accounts": ["alice", " bob ", ""], "chats": ["-100123"]}
    )
    assert kwargs["accounts"] == ["alice", "bob"]


def test_build_combo_sub_spec_giveaway_narrow_chats(tmp_path):
    """失败重试：chats 覆盖只保留失败频道，其余配置保持不变。"""
    store_path = tmp_path / "giveaway_tasks.json"
    store_path.write_text(
        json.dumps(
            {
                "seq": 2,
                "tasks": {
                    "5": {
                        "accounts": ["alice"],
                        "chats": ["-100123", "@chan", "@other"],
                        "session_dir": ".",
                    }
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    spec = build_combo_sub_spec(
        "alice",
        {"type": "自动抽奖 (giveaway run)", "task": "5"},
        tmp_path,
        chats=["@other"],
    )
    assert spec is not None
    assert spec["spec"]["chats"] == ["@other"]


def test_build_combo_sub_spec_giveaway_qps_override(tmp_path):
    """组合任务启动页填写的 QPS 覆盖值写进抽奖子任务 spec；留空不写。"""
    store_path = tmp_path / "giveaway_tasks.json"
    store_path.write_text(
        json.dumps(
            {
                "seq": 2,
                "tasks": {
                    "5": {
                        "accounts": ["alice"],
                        "chats": ["-100123"],
                        "session_dir": ".",
                    }
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    sub = {"type": "自动抽奖 (giveaway run)", "task": "5"}
    spec = build_combo_sub_spec(
        "alice", sub, tmp_path, global_qps=12.5, account_qps=0.5
    )
    assert spec is not None
    assert spec["spec"]["global_qps"] == 12.5
    assert spec["spec"]["account_qps"] == 0.5
    # 未覆盖：不带该键，giveaway_runner 按全局设置读取
    spec = build_combo_sub_spec("alice", sub, tmp_path)
    assert spec is not None
    assert "global_qps" not in spec["spec"]
    assert "account_qps" not in spec["spec"]


def test_build_combo_sub_spec_giveaway_expired_stop_streak(tmp_path):
    """组合任务启动时的止损快照优先；旧运行缺字段时回退抽奖任务配置。"""
    store_path = tmp_path / "giveaway_tasks.json"
    store_path.write_text(
        json.dumps(
            {
                "seq": 2,
                "tasks": {
                    "5": {
                        "accounts": ["alice"],
                        "chats": ["-100123"],
                        "session_dir": ".",
                        "expired_stop_streak": 5,
                    }
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    sub = {
        "type": "自动抽奖 (giveaway run)",
        "task": "5",
        "expired_stop_streak": 8,
    }
    spec = build_combo_sub_spec("alice", sub, tmp_path)
    assert spec is not None
    assert spec["spec"]["expired_stop_streak"] == 8
    # 旧组合/旧运行快照里没有该字段：沿用抽奖任务保存时的值
    spec = build_combo_sub_spec(
        "alice", {"type": "自动抽奖 (giveaway run)", "task": "5"}, tmp_path
    )
    assert spec is not None
    assert spec["spec"]["expired_stop_streak"] == 5


def test_giveaway_runner_exit_code_on_net_interrupt():
    """网络异常导致扫描未完成时返回非 0，组合任务才把该子任务标为失败。"""
    from types import SimpleNamespace

    from tg_signer.giveaway_runner import (
        NET_UNFINISHED_EXIT_CODE,
        unfinished_net_exit_code,
    )

    assert unfinished_net_exit_code(SimpleNamespace(net_interrupted={})) == 0
    assert (
        unfinished_net_exit_code(SimpleNamespace(net_interrupted={"a": "扫描失败"}))
        == NET_UNFINISHED_EXIT_CODE
    )
    # 仅部分频道扫描失败：返回频道失败退出码，重试只跑失败频道
    from tg_signer.giveaway_runner import GIVEAWAY_CHAT_FAILED_EXIT_CODE

    assert (
        unfinished_net_exit_code(
            SimpleNamespace(net_interrupted={}, chat_failures={"a": ["@b"]})
        )
        == GIVEAWAY_CHAT_FAILED_EXIT_CODE
    )


def test_giveaway_process_spec_and_stats(tmp_path):
    """子进程 spec 构建与统计回报解析：WebUI 只持有展示所需的快照。"""
    from tg_signer.webui.giveaway_process import GiveawayProcess

    proc = GiveawayProcess("t1", tmp_path)
    spec = proc._build_spec(
        {
            "accounts": ["alice"],
            "chats": [123],
            "keywords": ["上海"],
            "session_dir": ".sessions",
            "max_joins": "5",
            "expired_stop_streak": 9,
            "delay_min": 1,
            "delay_max": 2,
            "auto_scan": False,
            "join_pace_min": 20,
            "join_pace_max": 60,
            "join_hourly_cap": 8,
            "join_daily_cap": 20,
            "join_flood_buffer": 15,
            "resolve_pace_min": 2,
            "resolve_pace_max": 5,
        }
    )
    assert spec["accounts"] == ["alice"]
    assert spec["chats"] == ["123"]
    assert spec["task"] == "t1"
    assert spec["session_dir"] == str(Path(".sessions"))
    assert spec["auto_scan"] is False
    assert spec["max_joins"] == "5"
    assert spec["expired_stop_streak"] == 9
    # 限流保护配置原样透传（缺省 None → 引擎用默认值）
    assert spec["join_pace_min"] == 20 and spec["join_pace_max"] == 60
    assert spec["join_hourly_cap"] == 8 and spec["join_daily_cap"] == 20
    assert spec["join_flood_buffer"] == 15
    assert spec["resolve_pace_min"] == 2 and spec["resolve_pace_max"] == 5

    proc._apply_stats(
        {
            "joined": 3,
            "by_account": {"alice": 3},
            "by_chat": {"alice": {"-100123": 2}},
            "progress": "扫描中",
        }
    )
    assert proc.joined == 3
    assert proc.joined_by_account == {"alice": 3}
    assert proc.joined_by_account_chat == {"alice": {"-100123": 2}}
    assert proc.progress_text() == "扫描中"
    assert not proc.running


def test_giveaway_process_reports_stats_to_caller(tmp_path):
    """统计回报会回调上层，便于参与明细边跑边落盘（不依赖运行结束）。"""
    import asyncio

    from tg_signer.webui.giveaway_process import GiveawayProcess

    async def _run() -> list:
        proc = GiveawayProcess("t1", tmp_path)
        seen: list = []
        proc._on_stats = seen.append
        proc._loop = asyncio.get_running_loop()
        proc._apply_stats(
            {"joined": 2, "by_account": {"alice": 2}, "by_chat": {}, "progress": ""}
        )
        await asyncio.sleep(0)
        return seen

    seen = asyncio.run(_run())
    assert seen and seen[0]["joined"] == 2


def test_giveaway_process_finalizes_without_events_file(tmp_path):
    """子进程没来得及写 events 文件就退出时，也要触发结束回调。"""

    class _DeadProc:
        def poll(self):
            return 0

    from tg_signer.webui.giveaway_process import GiveawayProcess

    proc = GiveawayProcess("t1", tmp_path)
    proc.proc = _DeadProc()
    proc._events_file = tmp_path / "missing.jsonl"
    called = []
    proc._on_finish = lambda: called.append(True)
    proc._read_events()
    assert called == [True]


def test_make_log_rotates_instead_of_dropping(tmp_path):
    """日志超过上限时滚动为 .1，而不是静默停止写入（标准库 RotatingFileHandler）。"""
    from tg_signer.logger import make_task_logger

    log = make_task_logger(
        str(tmp_path),
        task_name="1",
        log_file="giveaway.log",
        max_bytes=10,
        backup_count=1,
    )
    log("第一条")
    log_file = tmp_path / "logs" / "giveaway.log"
    assert log_file.exists() and log_file.stat().st_size >= 10

    log("第二条")
    backup = tmp_path / "logs" / "giveaway.log.1"
    assert backup.exists()
    assert "第二条" in log_file.read_text(encoding="utf-8")


def test_drain_output_collects_logs_without_dashboard_polling():
    """组合任务在非签到 tab 运行、主控台已关闭时，输出仍要转存到共享日志缓冲，
    否则进度页只能显示「暂无日志输出」。"""
    import queue

    saved_runs = dict(TaskRunnerBlock.runs)
    saved_lines = list(TaskRunnerBlock.output_lines)
    saved_seq = TaskRunnerBlock._line_seq
    try:
        TaskRunnerBlock.runs.clear()
        TaskRunnerBlock.output_lines.clear()
        q: queue.Queue = queue.Queue()
        q.put("[组合A:alice] 开始签到")
        q.put("[组合A:alice] 签到完成")
        TaskRunnerBlock.runs["rid"] = {"queue": q}

        TaskRunnerBlock.drain_output()

        assert list(TaskRunnerBlock.output_lines) == [
            "[组合A:alice] 开始签到",
            "[组合A:alice] 签到完成",
        ]
        assert q.empty()
    finally:
        TaskRunnerBlock.runs.clear()
        TaskRunnerBlock.runs.update(saved_runs)
        TaskRunnerBlock.output_lines.clear()
        TaskRunnerBlock.output_lines.extend(saved_lines)
        TaskRunnerBlock._line_seq = saved_seq


def test_clear_output_lines_only_removes_matching_task():
    """进度页「清空日志」只清本任务的共享缓冲行，其他任务日志保留。"""
    saved_lines = list(TaskRunnerBlock.output_lines)
    saved_seq = TaskRunnerBlock._line_seq
    saved_clear_seq = TaskRunnerBlock._clear_seq
    try:
        TaskRunnerBlock.output_lines.clear()
        TaskRunnerBlock.output_lines.extend(
            ["[组合A:alice] 开始", "[组合B:bob] 开始", "[组合A:alice] 结束"]
        )

        from tg_signer.webui.combo import _SharedRunner

        _SharedRunner.clear_output_lines("[组合A:")

        assert list(TaskRunnerBlock.output_lines) == ["[组合B:bob] 开始"]
        # 缓冲被重排：代次递增，主控台日志区会全量重绘
        assert TaskRunnerBlock._clear_seq == saved_clear_seq + 1
    finally:
        TaskRunnerBlock.output_lines.clear()
        TaskRunnerBlock.output_lines.extend(saved_lines)
        TaskRunnerBlock._line_seq = saved_seq
        TaskRunnerBlock._clear_seq = saved_clear_seq


def test_pending_accounts_launch_without_browser_session(monkeypatch):
    """服务端补位：没有任何浏览器会话时（ui.notify 抛 RuntimeError）仍要拉起账号。

    否则手机锁屏/切后台、页面被回收后，超出「同时扫描账号数」的 pending 账号
    会一直停在等待，直到页面重新连上才一次性补起。
    """
    launched: list[str] = []

    class _Lease:
        def poll(self, account):
            return True

        def request(self, accounts):
            return True, None

        def release(self, accounts):
            return None

    class _Service:
        @staticmethod
        def session(*args, **kwargs):
            return _Lease()

    saved_runs = dict(TaskRunnerBlock.runs)
    try:
        TaskRunnerBlock.runs.clear()
        monkeypatch.setattr(sign_mod.task_service, "TaskService", _Service)

        def _boom(exc):
            raise RuntimeError("No slot context")

        monkeypatch.setattr(sign_mod, "notify_error", _boom)
        run = {
            "record": {
                "id": "rid",
                "task_name": "demo",
                "task_type": "组合任务 · demo",
            },
            "procs": [],
            "pending": ["alice"],
            "waiting": [],
            "limit": 0,
            "queue_cap": 0,
            "launcher": lambda account: launched.append(account) or {"proc": None},
        }
        TaskRunnerBlock.runs["rid"] = run

        TaskRunnerBlock.start_pending_accounts_all()

        assert launched == ["alice"]
        assert run["pending"] == []
    finally:
        TaskRunnerBlock.runs.clear()
        TaskRunnerBlock.runs.update(saved_runs)


def test_pending_scheduler_backfills_without_client(monkeypatch):
    """服务端常驻补位任务只启动一次，且完全没有浏览器会话时也会定期补位。"""
    import asyncio

    calls: list[str] = []
    saved_runs = dict(TaskRunnerBlock.runs)
    saved_task = TaskRunnerBlock._pending_scheduler_task
    saved_interval = TaskRunnerBlock.PENDING_SCHEDULER_INTERVAL
    try:
        TaskRunnerBlock.runs.clear()
        TaskRunnerBlock.runs["rid"] = {"record": {"id": "rid"}}
        TaskRunnerBlock._pending_scheduler_task = None
        TaskRunnerBlock.PENDING_SCHEDULER_INTERVAL = 0.01
        monkeypatch.setattr(
            TaskRunnerBlock, "drain_output", lambda: calls.append("drain")
        )
        monkeypatch.setattr(
            TaskRunnerBlock,
            "start_pending_accounts_all",
            lambda: calls.append("pending"),
        )
        monkeypatch.setattr(
            TaskRunnerBlock,
            "finalize_finished_runs",
            lambda **kwargs: calls.append("final"),
        )

        async def _run():
            TaskRunnerBlock.start_pending_scheduler()
            task = TaskRunnerBlock._pending_scheduler_task
            assert task is not None
            TaskRunnerBlock.start_pending_scheduler()  # 重复调用不得再起一个
            assert TaskRunnerBlock._pending_scheduler_task is task
            await asyncio.sleep(0.05)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        asyncio.run(_run())

        assert "pending" in calls
        assert "final" in calls
    finally:
        TaskRunnerBlock.runs.clear()
        TaskRunnerBlock.runs.update(saved_runs)
        TaskRunnerBlock._pending_scheduler_task = saved_task
        TaskRunnerBlock.PENDING_SCHEDULER_INTERVAL = saved_interval


def _combo_run(record_id="rid", *, task_type="组合任务 · demo", alive=False):
    """构造一个已结束（或仍在运行）的组合任务运行 dict，供收尾逻辑测试。"""

    class _Proc:
        returncode = None if alive else 1

        def poll(self):
            return None if alive else 1

    class _Reader:
        def is_alive(self):
            return alive

    return {
        "record": {
            "id": record_id,
            "task_name": "demo",
            "task_type": task_type,
            "accounts": "alice",
            "start_time": "11-05 10:00:00",
        },
        "start_ts": 1000.0,
        "total_chats": 1,
        "details": [{"chat": "抽奖 · 1", "account": "alice", "status": "失败"}],
        "procs": [
            {
                "proc": _Proc(),
                "reader": _Reader(),
                "stats": {"started": 1, "failed": 1, "current_pos": None},
            }
        ],
    }


def test_finalize_finished_runs_writes_terminal_state(monkeypatch):
    """运行收尾与 tab / 页面可见性解耦：不经过任何界面轮询也要把终态写入历史。

    否则任务在「组合任务」tab 或独立进度页结束时会一直停在「运行中」，
    进度页的失败项重试（排队等待原运行结束）永远等不到开始。
    """
    saved_runs = dict(TaskRunnerBlock.runs)
    written: list[dict] = []
    try:
        TaskRunnerBlock.runs.clear()
        TaskRunnerBlock.runs["rid"] = _combo_run()
        monkeypatch.setattr(sign_mod, "update_task_history", written.append)

        done = TaskRunnerBlock.finalize_finished_runs(combo_only=True)

        assert done == ["rid"]
        assert "rid" not in TaskRunnerBlock.runs
        assert written and written[0]["id"] == "rid"
        assert written[0]["status"] == "失败"  # 返回码 1 → 失败
    finally:
        TaskRunnerBlock.runs.clear()
        TaskRunnerBlock.runs.update(saved_runs)


def test_finalize_finished_runs_skips_live_run(monkeypatch):
    """进程还在跑（或输出线程未结束）时不得提前收尾。"""
    saved_runs = dict(TaskRunnerBlock.runs)
    written: list[dict] = []
    try:
        TaskRunnerBlock.runs.clear()
        TaskRunnerBlock.runs["rid"] = _combo_run(alive=True)
        monkeypatch.setattr(sign_mod, "update_task_history", written.append)

        assert TaskRunnerBlock.finalize_finished_runs() == []
        assert "rid" in TaskRunnerBlock.runs
        assert not written
    finally:
        TaskRunnerBlock.runs.clear()
        TaskRunnerBlock.runs.update(saved_runs)


def test_finalize_finished_runs_combo_only_skips_sign_run(monkeypatch):
    """组合任务侧只收尾组合记录，避免签到任务的主控台表格行漏掉刷新。"""
    saved_runs = dict(TaskRunnerBlock.runs)
    written: list[dict] = []
    try:
        TaskRunnerBlock.runs.clear()
        TaskRunnerBlock.runs["rid"] = _combo_run(task_type="签到 (run-once)")
        monkeypatch.setattr(sign_mod, "update_task_history", written.append)

        assert TaskRunnerBlock.finalize_finished_runs(combo_only=True) == []
        assert "rid" in TaskRunnerBlock.runs
        assert TaskRunnerBlock.finalize_finished_runs() == ["rid"]
        assert "rid" not in TaskRunnerBlock.runs
    finally:
        TaskRunnerBlock.runs.clear()
        TaskRunnerBlock.runs.update(saved_runs)


def test_progress_page_sync_finalizes_finished_run(tmp_path, monkeypatch):
    """独立进度页不依赖主控台轮询：_sync_progress_snapshots 里就要收尾，
    否则进度页永远显示「运行中」，点重试只会一直排队不执行。"""
    from tg_signer.webui.combo import ComboTaskBlock

    saved_runs = dict(TaskRunnerBlock.runs)
    written: list[dict] = []
    try:
        TaskRunnerBlock.runs.clear()
        TaskRunnerBlock.runs["rid"] = _combo_run()
        monkeypatch.setattr(sign_mod, "update_task_history", written.append)
        view = ComboTaskBlock.headless(tmp_path)

        view._sync_progress_snapshots()

        assert "rid" not in TaskRunnerBlock.runs
        assert written and written[0]["id"] == "rid"
    finally:
        TaskRunnerBlock.runs.clear()
        TaskRunnerBlock.runs.update(saved_runs)


def test_poll_forever_finalizes_when_on_other_tab(monkeypatch):
    """主控台轮询在「非签到 tab」跳过界面刷新，但已结束的运行仍要收尾。"""
    import asyncio

    saved_runs = dict(TaskRunnerBlock.runs)
    written: list[dict] = []
    try:
        TaskRunnerBlock.runs.clear()
        TaskRunnerBlock.runs["rid"] = _combo_run()
        panel = TaskRunnerBlock.__new__(TaskRunnerBlock)

        class _Ctx:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        refreshed: list[str] = []
        panel._poll_client = _Ctx()
        panel._poll_enabled = True
        panel._refresh_history_table = lambda: refreshed.append("table")
        panel._update_status = lambda: refreshed.append("status")
        monkeypatch.setattr(sign_mod, "update_task_history", written.append)
        monkeypatch.setattr(sign_mod, "should_poll", lambda *a, **k: False)
        monkeypatch.setattr(sign_mod, "poll_delay", lambda *a, **k: 0)
        alive = iter([True, False])
        monkeypatch.setattr(sign_mod, "is_client_alive", lambda c: next(alive))

        asyncio.run(panel._poll_forever())

        assert "rid" not in TaskRunnerBlock.runs
        assert written and written[0]["id"] == "rid"
        assert refreshed == ["table", "status"]
    finally:
        TaskRunnerBlock.runs.clear()
        TaskRunnerBlock.runs.update(saved_runs)


def test_combo_giveaway_events_reach_message_center(tmp_path):
    """组合任务抽奖子进程的 speech_required 事件要进入消息中心提醒。"""

    class _DeadProc:
        def poll(self):
            return 0

    class _FakeLoop:
        def __init__(self):
            self.calls = []

        def call_soon_threadsafe(self, fn, *args):
            self.calls.append((fn, args))

    from tg_signer.webui.task_panel import (
        handle_giveaway_event,
        watch_combo_giveaway_events,
    )

    events = tmp_path / "giveaway-combo.jsonl"
    events.write_text(
        json.dumps(
            {
                "kind": "event",
                "event": {
                    "type": "speech_required",
                    "account": "alice",
                    "bot": "LotteryBot",
                    "title": "上海抽奖",
                    "group": "上海群",
                    "required": 6,
                },
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    loop = _FakeLoop()
    watch_combo_giveaway_events(_DeadProc(), events, None, loop, str(tmp_path))

    assert loop.calls
    fn, args = loop.calls[0]
    assert fn is handle_giveaway_event
    fn(*args)
    alerts = json.loads(
        (tmp_path / "webui_speech_alerts.json").read_text(encoding="utf-8")
    )["alerts"]
    assert alerts[0]["group"] == "上海群" and alerts[0]["required"] == 6
    assert not events.exists()  # 事件文件读取完即清理


def test_combo_start_ignores_double_click(tmp_path, monkeypatch):
    """「启动」连点两次只下发一次任务，弹窗重开后才允许再次启动。"""
    from tg_signer.webui import combo as combo_mod

    view = combo_mod.ComboTaskBlock.headless(tmp_path)
    notices: list[str] = []
    monkeypatch.setattr(combo_mod.ui, "notify", lambda m, **k: notices.append(str(m)))

    class _Btn:
        disabled = False

        def disable(self):
            self.disabled = True

        def enable(self):
            self.disabled = False

        def props(self, *args, **kwargs):
            return self

    class _Val:
        def __init__(self, value):
            self.value = value

    launched: list[str] = []
    view.new_task_start_btn = _Btn()
    view.new_task_dialog = type("D", (), {"close": lambda s: None})()
    view.new_task_template = _Val("tpl")
    view._new_task_checks = {}
    view.new_task_start_time = _Val("")
    view.new_task_accounts = _Val([])
    view.new_task_retry_interval = _Val(30)
    view.new_task_retry_times = _Val(3)
    view.new_task_max_accounts = _Val(None)
    view.new_task_qps = _Val(None)
    view.new_task_account_qps = _Val(None)
    view._render_history = lambda: None
    view.runner = type(
        "R",
        (),
        {"_launch": staticmethod(lambda *a, **k: launched.append(a[1]) or True)},
    )()

    asyncio.run(view._start_new_task())
    asyncio.run(view._start_new_task())  # 第二次点击：弹窗尚未重新打开

    assert launched == ["tpl"]
    assert view.new_task_start_btn.disabled is True

    # 弹窗重新打开后复位，允许再次启动
    view.new_task_dialog = type("D", (), {"close": lambda s: None})()
    view.new_task_start_btn.enable()
    view._new_task_starting = False
    asyncio.run(view._start_new_task())
    assert launched == ["tpl", "tpl"]


def test_combo_start_forwards_concurrency_and_qps_overrides(tmp_path, monkeypatch):
    """启动页填写的并发/QPS 覆盖值透传给 _launch；留空则传 None 沿用全局设置。"""
    from tg_signer.webui import combo as combo_mod

    view = combo_mod.ComboTaskBlock.headless(tmp_path)
    monkeypatch.setattr(combo_mod.ui, "notify", lambda m, **k: None)

    class _Btn:
        disabled = False

        def disable(self):
            self.disabled = True

        def enable(self):
            self.disabled = False

        def props(self, *args, **kwargs):
            return self

    class _Val:
        def __init__(self, value):
            self.value = value

    calls: list[dict] = []
    view.new_task_start_btn = _Btn()
    view.new_task_dialog = type("D", (), {"close": lambda s: None})()
    view.new_task_template = _Val("tpl")
    view._new_task_checks = {}
    view.new_task_start_time = _Val("")
    view.new_task_accounts = _Val([])
    view.new_task_retry_interval = _Val(30)
    view.new_task_retry_times = _Val(3)
    view._render_history = lambda: None
    view.runner = type(
        "R",
        (),
        {"_launch": staticmethod(lambda *a, **k: calls.append(k) or True)},
    )()

    view.new_task_max_accounts = _Val(6)
    view.new_task_qps = _Val(12.5)
    view.new_task_account_qps = _Val(0.5)
    asyncio.run(view._start_new_task())
    assert calls[-1]["max_accounts"] == 6
    assert calls[-1]["global_qps"] == 12.5
    assert calls[-1]["account_qps"] == 0.5

    # 清空输入：沿用全局设置
    view._new_task_starting = False
    view.new_task_start_btn.enable()
    view.new_task_max_accounts = _Val(None)
    view.new_task_qps = _Val("")
    view.new_task_account_qps = _Val(None)
    asyncio.run(view._start_new_task())
    assert calls[-1]["max_accounts"] is None
    assert calls[-1]["global_qps"] is None
    assert calls[-1]["account_qps"] is None


def test_combo_prefills_max_qps_by_selected_accounts(tmp_path, monkeypatch):
    """选账号后按 账号数×4 预填最大 QPS，超过全局值时填全局值；提交按输入框。"""
    from tg_signer.webui import combo as combo_mod
    from tg_signer.webui.giveaway import save_giveaway_global_qps

    class _Val:
        def __init__(self, value):
            self.value = value

        def set_value(self, value):
            self.value = value

    save_giveaway_global_qps(tmp_path, 8)
    view = combo_mod.ComboTaskBlock.headless(tmp_path)
    monkeypatch.setattr(combo_mod.ui, "notify", lambda m, **k: None)

    view.new_task_qps = _Val(None)
    view.new_task_accounts = _Val(["alice", "bob"])
    view._prefill_qps_from_accounts()
    assert view.new_task_qps.value == 8.0

    # 账号数×4 超过全局值：预填全局值
    view.new_task_accounts = _Val(["a", "b", "c", "d", "e"])
    view._prefill_qps_from_accounts()
    assert view.new_task_qps.value == 8.0

    # 账号少时按 账号数×4 预填（1 个账号 → 4）
    view.new_task_accounts = _Val(["alice"])
    view._prefill_qps_from_accounts()
    assert view.new_task_qps.value == 4.0

    # 全局 0=不限：不封顶
    save_giveaway_global_qps(tmp_path, 0)
    view.new_task_accounts = _Val(["a", "b", "c", "d", "e"])
    view._prefill_qps_from_accounts()
    assert view.new_task_qps.value == 20.0

    # 账号清空：输入框回到「留空沿用全局」
    view.new_task_accounts = _Val([])
    view._prefill_qps_from_accounts()
    assert view.new_task_qps.value is None

    # 用户改写预填值后按改写值启动（不再被账号数覆盖）
    save_giveaway_global_qps(tmp_path, 8)
    calls: list[dict] = []
    view.new_task_dialog = type("D", (), {"close": lambda s: None})()
    view.new_task_template = _Val("tpl")
    view._new_task_checks = {}
    view.new_task_start_time = _Val("")
    view.new_task_accounts = _Val(["alice", "bob"])
    view._prefill_qps_from_accounts()
    view.new_task_qps.set_value(6)
    view.new_task_retry_interval = _Val(30)
    view.new_task_retry_times = _Val(3)
    view.new_task_max_accounts = _Val(None)
    view.new_task_account_qps = _Val(None)
    view._render_history = lambda: None
    view.runner = type(
        "R",
        (),
        {"_launch": staticmethod(lambda *a, **k: calls.append(k) or True)},
    )()

    assert view._start_new_task_now() is True
    assert calls[-1]["global_qps"] == 6.0


def test_combo_start_reenables_on_validation_failure(tmp_path, monkeypatch):
    """校验未通过（如未选模板）时恢复按钮，不能把入口锁死。"""
    from tg_signer.webui import combo as combo_mod

    view = combo_mod.ComboTaskBlock.headless(tmp_path)
    monkeypatch.setattr(combo_mod.ui, "notify", lambda m, **k: None)

    class _Btn:
        disabled = False

        def disable(self):
            self.disabled = True

        def enable(self):
            self.disabled = False

        def props(self, *args, **kwargs):
            return self

    view.new_task_start_btn = _Btn()
    view.new_task_template = type("V", (), {"value": ""})()

    asyncio.run(view._start_new_task())

    assert view._new_task_starting is False
    assert view.new_task_start_btn.disabled is False


def test_combo_save_ignores_double_click(tmp_path, monkeypatch):
    """「保存」连点两次只写入一次模板，避免重复提示。"""
    from tg_signer.webui import combo as combo_mod

    view = combo_mod.ComboTaskBlock.headless(tmp_path)
    notices: list[str] = []
    monkeypatch.setattr(combo_mod.ui, "notify", lambda m, **k: notices.append(str(m)))

    class _Btn:
        disabled = False

        def disable(self):
            self.disabled = True

        def enable(self):
            self.disabled = False

    saves: list[list[dict]] = []
    view.combo_save_btn = _Btn()
    view.combo_dialog = type("D", (), {"close": lambda s: None})()
    view.combo_name_input = type("V", (), {"value": " 测试组合 "})()
    view.combo_auto_retry_input = type("V", (), {"value": 1})()
    view._combo_subs = [{"type": "抽奖", "task": "t1"}]
    view._render_template_list = lambda: None
    view._save = saves.append

    view._save_combo()
    view._save_combo()  # 第二次点击：弹窗已关闭、未重开

    assert len(saves) == 1
    assert saves[0][0]["name"] == "测试组合"
    assert len(notices) == 1
    assert view.combo_save_btn.disabled is True


def test_giveaway_sub_note_shows_type_chats_and_repeat(tmp_path):
    """启动弹窗勾选列表：抽奖子任务展示子类型、监控对象、是否允许重复参与。"""
    from tg_signer.webui.combo import _giveaway_sub_note

    store = {
        "tasks": {
            "1": {"chats": ["@c1", "-100x"], "ignore_history": False},
            "2": {
                "chats": ["BaibaoxiangCjBot"],
                "source_type": "bot",
                "bot_username": "BaibaoxiangCjBot",
            },
        }
    }
    (tmp_path / "giveaway_tasks.json").write_text(
        json.dumps(store, ensure_ascii=False), encoding="utf-8"
    )

    note = _giveaway_sub_note(
        {"type": "自动抽奖 (giveaway run)", "task": "1"}, tmp_path
    )
    assert note == "频道/群组｜监控对象：@c1、-100x｜允许重复参与：否"

    # 机器人类来源展示机器人用户名；未配置时默认允许重复参与
    note = _giveaway_sub_note(
        {"type": "自动抽奖 (giveaway run)", "task": "2"}, tmp_path
    )
    assert note == "百宝箱扫描｜机器人 @BaibaoxiangCjBot｜允许重复参与：是"

    # 任务不存在 → 无补充说明（不影响勾选）
    assert (
        _giveaway_sub_note({"type": "自动抽奖 (giveaway run)", "task": "9"}, tmp_path)
        == ""
    )


def test_leave_detail_targets_skip_checked_rows():
    """退频道明细：勾选（skipped）的频道不退出，仅退出未勾选的。"""
    from tg_signer.webui.combo import _leave_targets

    rows = [
        {"key": "a", "title": "频道A"},
        {"key": "b", "title": "频道B"},
        {"key": "c", "title": "频道C"},
    ]
    assert _leave_targets(rows, set()) == rows
    assert _leave_targets(rows, {"b"}) == [rows[0], rows[2]]
    # 全部勾选跳过 → 没有要退出的频道
    assert _leave_targets(rows, {"a", "b", "c"}) == []


def test_find_leave_task_by_name(tmp_path):
    """按名称查找组合退频道子任务绑定的任务配置。"""
    from tg_signer.webui.auto_leave import save_leave_tasks
    from tg_signer.webui.combo import _find_leave_task

    save_leave_tasks(
        tmp_path,
        [
            {
                "id": "leave_t1",
                "name": "退频道任务 10-20 01:35",
                "accounts": ["alice"],
                "rows": [{"key": "a", "title": "频道A", "account": "alice"}],
            }
        ],
    )
    task = _find_leave_task("退频道任务 10-20 01:35", tmp_path)
    assert task is not None and task["id"] == "leave_t1"
    assert task["rows"] == [{"key": "a", "title": "频道A", "account": "alice"}]
    assert _find_leave_task("不存在", tmp_path) is None


def test_combo_total_units_counts_bound_account_pairs():
    """组合任务总步数只算「该子任务绑定的账号」，不再用子任务数 × 全部账号数。"""
    subs = [
        {"type": "签到 (run-once)", "task": "A"},
        {"type": "自动抽奖", "task": "B"},
        {"type": "批量退频道 (auto leave)", "task": "C"},
    ]
    # 子任务 B 只绑 1 个账号：实际 2 + 1 + 2 = 5 个单元，而非 3 × 2 = 6
    sets = [["alice", "bob"], ["alice"], ["alice", "bob"]]
    assert sign_mod.combo_total_units(subs, sets, ["alice", "bob"]) == 5
    # 不在可用账号列表里的绑定账号不计入
    assert sign_mod.combo_total_units(subs, sets, ["alice"]) == 3
    # 子任务重复出现、账号重复绑定时，同一单元只计一次
    dup_subs = [subs[1], subs[1]]
    assert sign_mod.combo_total_units(dup_subs, [["alice"], ["alice"]], ["alice"]) == 1
