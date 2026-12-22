"""随机发言任务配置的跨会话合并写入测试。

多标签页/刷新前后的旧会话各自持有一份内存快照，整文件覆盖写会抹掉
其它会话新建的任务（表现为运行中的任务从列表里消失）。
"""

from tg_signer.webui import random_chat


def _cfg(name: str) -> dict:
    return {
        "accounts": ["acc"],
        "chat_id": -1001234567890 + int(name),
        "interval": 5,
        "delete_after": 0,
        "total_count": 8,
        "repeat_count": 0,
        "repeat_interval": 0,
        "session_dir": ".",
    }


def test_merge_keeps_tasks_saved_by_other_session(tmp_path):
    """旧会话收尾落盘时不能抹掉新会话刚创建的任务。"""
    # 会话 A 的磁盘快照：只有任务 1
    random_chat.save_task_store(tmp_path, {"seq": 2, "tasks": {"1": _cfg("1")}})
    # 会话 B 新建任务 2 并落盘
    random_chat.save_task_store(
        tmp_path, {"seq": 3, "tasks": {"1": _cfg("1"), "2": _cfg("2")}}
    )

    # 会话 A 用旧快照（只有任务 1）保存
    saved = random_chat.merge_task_store(tmp_path, {"1": _cfg("1")}, seq=2)

    assert set(saved["tasks"]) == {"1", "2"}
    assert saved["seq"] == 3
    on_disk = random_chat.load_task_store(tmp_path)
    assert set(on_disk["tasks"]) == {"1", "2"}
    assert on_disk["seq"] == 3


def test_merge_overwrites_memory_task_and_drops_deleted(tmp_path):
    """同一名字以内存为准；显式删除的名字从磁盘移除。"""
    random_chat.save_task_store(
        tmp_path,
        {"seq": 4, "tasks": {"1": _cfg("1"), "2": _cfg("2"), "3": _cfg("3")}},
    )
    updated = _cfg("1")
    updated["total_count"] = 99

    saved = random_chat.merge_task_store(tmp_path, {"1": updated}, seq=4, deleted={"2"})

    assert set(saved["tasks"]) == {"1", "3"}
    assert saved["tasks"]["1"]["total_count"] == 99


def test_merge_on_missing_store_creates_file(tmp_path):
    """工作目录没有配置文件时按内存任务初始化，seq 不小于传入值。"""
    saved = random_chat.merge_task_store(tmp_path, {"1": _cfg("1")}, seq=7)

    assert set(saved["tasks"]) == {"1"}
    assert saved["seq"] == 7
    assert random_chat.load_task_store(tmp_path)["tasks"]


def test_merge_keeps_finished_result_over_stale_snapshot(tmp_path):
    """旧页面快照（启动时的 0 条/空结果）不能覆盖别的会话已写入的结束结果。"""
    ran = _cfg("1")
    ran.update(
        {
            "last_start_time": "2026-12-23 01:34:42",
            "last_sent": 5,
            "last_outcome": "已停止",
            "last_duration": "4分10秒",
        }
    )
    random_chat.save_task_store(tmp_path, {"seq": 2, "tasks": {"1": ran}})
    # 旧会话的内存快照：同一次启动时间，计数仍停在启动时的 0
    stale = _cfg("1")
    stale.update(
        {
            "last_start_time": "2026-12-23 01:34:42",
            "last_sent": 0,
            "last_outcome": "",
            "last_duration": "",
        }
    )

    saved = random_chat.merge_task_store(tmp_path, {"1": stale}, seq=2)

    task = saved["tasks"]["1"]
    assert task["last_sent"] == 5
    assert task["last_outcome"] == "已停止"
    assert task["last_duration"] == "4分10秒"


def test_merge_allows_new_run_to_reset_result(tmp_path):
    """重新启动（启动时间更新）时允许把上一次的结束结果重置为 0/空。"""
    old = _cfg("1")
    old.update(
        {
            "last_start_time": "2026-12-23 01:00:00",
            "last_sent": 5,
            "last_outcome": "已完成",
            "last_duration": "4分10秒",
        }
    )
    random_chat.save_task_store(tmp_path, {"seq": 2, "tasks": {"1": old}})
    new = _cfg("1")
    new.update(
        {
            "last_start_time": "2026-12-23 02:00:00",
            "last_sent": 0,
            "last_outcome": "",
            "last_duration": "",
        }
    )

    saved = random_chat.merge_task_store(tmp_path, {"1": new}, seq=2)

    task = saved["tasks"]["1"]
    assert task["last_sent"] == 0
    assert task["last_outcome"] == ""


def test_recent_task_chat_ids_order_limit_and_dedupe(tmp_path):
    """按任务由近及远返回 chat_id，传入 limit 时仅统计最近 limit 个任务并去重。"""
    tasks = {str(i): _cfg(str(i)) for i in range(1, 106)}
    tasks["105"]["chat_id"] = -1000000000001
    tasks["104"]["chat_id"] = -1000000000002
    tasks["103"]["chat_id"] = -1000000000001  # 与任务 105 重复
    tasks["5"]["chat_id"] = -1000000000003  # 第 101 新的任务，超出范围
    random_chat.save_task_store(tmp_path, {"seq": 106, "tasks": tasks})

    ids = random_chat.recent_task_chat_ids(tmp_path, limit=100)

    assert ids[0] == "-1000000000001"  # 最新任务优先，重复项保留最近的位置
    assert ids[1] == "-1000000000002"
    assert "-1000000000003" not in ids
    assert len(ids) == len(set(ids))
    assert len(ids) == 99  # 100 个任务中有 1 个群组重复


def test_recent_task_chat_ids_default_covers_all_tasks(tmp_path):
    """默认不限条数：超出最近 100 个的更早任务同样参与置顶排序。"""
    tasks = {str(i): _cfg(str(i)) for i in range(1, 106)}
    tasks["105"]["chat_id"] = -1000000000001
    tasks["104"]["chat_id"] = -1000000000002
    tasks["103"]["chat_id"] = -1000000000001
    tasks["5"]["chat_id"] = -1000000000003
    random_chat.save_task_store(tmp_path, {"seq": 106, "tasks": tasks})

    ids = random_chat.recent_task_chat_ids(tmp_path)

    assert ids[0] == "-1000000000001"
    assert ids[1] == "-1000000000002"
    assert ids[99] == "-1000000000003"  # 最老任务用过的群组也纳入，排在最后
    assert len(ids) == len(set(ids))
    assert len(ids) == 104  # 105 个任务中有 1 个群组重复
