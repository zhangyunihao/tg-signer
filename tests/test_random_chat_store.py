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
        "custom_phrases": [],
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
