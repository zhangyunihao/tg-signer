"""组合任务失败项重试的状态机与结果回写测试。"""

import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from tg_signer.webui import combo, task_history
from tg_signer.webui.common import state

SUBS = [
    {"type": "签到", "task": "A"},
    {"type": "自动化", "task": "B"},
]
LABEL_A = "签到 · A"
LABEL_B = "自动化 · B"


@pytest.fixture(autouse=True)
def _clean_retry_jobs():
    with combo._retry_lock:
        combo._retry_jobs.clear()
        combo._retry_logs.clear()
    yield
    with combo._retry_lock:
        combo._retry_jobs.clear()
        combo._retry_logs.clear()


def _detail(label, account, status, note=""):
    return {"chat": label, "account": account, "status": status, "note": note}


def test_failed_units_only_returns_failed_and_dedupes():
    details = [
        _detail(LABEL_A, "alice", "失败"),
        _detail(LABEL_A, "alice", "失败"),
        _detail(LABEL_A, "bob", "成功"),
        _detail(LABEL_B, "alice", "失败"),
        _detail("已删除的子任务 · C", "alice", "失败"),
        _detail(LABEL_A, "", "失败"),
    ]
    assert combo.combo_failed_units(details, SUBS) == [
        (LABEL_A, "alice"),
        (LABEL_B, "alice"),
    ]


def test_apply_retry_results_keeps_success_rows_untouched():
    details = [
        _detail(LABEL_A, "alice", "失败", "超时"),
        _detail(LABEL_A, "bob", "成功", "已完成"),
        _detail(LABEL_B, "alice", "成功", "已完成"),
    ]
    updates = {
        (LABEL_A, "alice"): ("成功", "重试成功"),
        (LABEL_A, "bob"): ("失败", "不应覆盖成功行"),
        (LABEL_B, "alice"): ("失败", "不应覆盖成功行"),
    }
    changed = combo.combo_apply_retry_results(details, updates)
    assert changed == 1
    assert details[0]["status"] == "成功"
    assert details[0]["note"] == "重试成功"
    assert details[1]["status"] == "成功"
    assert details[2]["status"] == "成功"


def test_parse_giveaway_chat_marker_and_progress_text():
    parsed = combo.parse_giveaway_chat_marker(
        "[12:00:00] [INFO] [#5 alice] [频道失败] [2/3] @chan"
    )
    assert parsed == ("失败", 2, 3, "@chan")
    assert combo.parse_giveaway_chat_marker(
        "[12:00:00] [INFO] [#5 alice] [频道未完成] [3/3] @chan"
    ) == ("未完成", 3, 3, "@chan")
    assert combo.parse_giveaway_chat_marker("扫描完成：本次参与 1 个") is None

    row = {"chat_total": 3, "chat_done": 2, "failed_chats": ["@chan"]}
    assert (
        combo.giveaway_progress_text(row, joined=4)
        == "频道 2/3（失败 1） · 已参与 4 个"
    )


def test_apply_retry_results_updates_channel_progress():
    """重试结果带频道进度时回写失败频道列表，成功时清空。"""
    details = [_detail(LABEL_A, "alice", "失败", "频道 1/3（失败 2）")]
    details[0].update({"chat_total": 3, "chat_done": 1, "failed_chats": ["@b", "@c"]})
    updates = {
        (LABEL_A, "alice"): combo.RetryUpdate(
            "失败",
            "重试失败（频道 2/3（失败 1））",
            chat_done=2,
            chat_total=3,
            failed_chats=["@c"],
        )
    }
    assert combo.combo_apply_retry_results(details, updates) == 1
    assert details[0]["chat_done"] == 2
    assert details[0]["failed_chats"] == ["@c"]

    done = {
        (LABEL_A, "alice"): combo.RetryUpdate(
            "成功", "重试成功（频道 3/3）", chat_done=3, chat_total=3, failed_chats=[]
        )
    }
    assert combo.combo_apply_retry_results(details, done) == 1
    assert details[0]["status"] == "成功"
    assert details[0]["failed_chats"] == []


def test_parse_chat_error_reason():
    """频道扫描失败原因从紧邻 [频道失败] 之前的错误行提取。"""
    assert (
        combo.parse_chat_error_reason(
            "[11:54:48] [INFO] [#235 旭贵11] 扫描 -1002000638616 失败: "
            "网络请求 get_chat_history 超时（30 秒，网络异常）"
        )
        == "网络请求 get_chat_history 超时（30 秒，网络异常）"
    )
    assert (
        combo.parse_chat_error_reason(
            "[11:55:26] [INFO] [#226 alice] 网络连续超时，暂停置顶扫描 @chan"
        )
        == "网络连续超时，置顶扫描未完成"
    )
    # 正常日志/完成标记不应被当成失败原因
    assert combo.parse_chat_error_reason("[INFO] [频道失败] [2/3] @chan") == ""
    assert combo.parse_chat_error_reason("扫描完成：本次参与 0 个，失败 3 个") == ""
    assert combo.parse_chat_error_reason("[INFO] 已在 @chan 中，跳过加入") == ""


def test_apply_retry_results_updates_chat_errors():
    """重试结果带回频道错误原因时覆盖旧原因，成功后清空。"""
    details = [_detail(LABEL_A, "alice", "失败", "频道 1/3（失败 2）")]
    details[0].update(
        {
            "chat_total": 3,
            "chat_done": 1,
            "failed_chats": ["@b", "@c"],
            "chat_errors": {"@b": "旧原因", "@c": "旧原因"},
        }
    )
    updates = {
        (LABEL_A, "alice"): combo.RetryUpdate(
            "失败",
            "重试失败（频道 2/3（失败 1））",
            chat_done=2,
            chat_total=3,
            failed_chats=["@c"],
            chat_errors={"@c": "网络请求 get_chat 超时（30 秒，网络异常）"},
        )
    }
    assert combo.combo_apply_retry_results(details, updates) == 1
    assert details[0]["chat_errors"] == {
        "@c": "网络请求 get_chat 超时（30 秒，网络异常）"
    }

    done = {
        (LABEL_A, "alice"): combo.RetryUpdate(
            "成功",
            "重试成功（频道 3/3）",
            chat_done=3,
            chat_total=3,
            failed_chats=[],
            chat_errors={},
        )
    }
    assert combo.combo_apply_retry_results(details, done) == 1
    assert details[0]["chat_errors"] == {}


def test_giveaway_retry_only_runs_failed_chats(tmp_path, monkeypatch):
    """抽奖子任务重试：按明细里的失败频道收窄 chats，不重扫已成功频道。"""
    subs = [{"type": "自动抽奖 (giveaway run)", "task": "5"}]
    label = "自动抽奖 (giveaway run) · 5"
    rid = "rid-giveaway-chats"
    details = [
        {
            "chat": label,
            "account": "alice",
            "status": "失败",
            "note": "频道 1/3（失败 2）",
            "chat_total": 3,
            "chat_done": 1,
            "failed_chats": ["@b", "@c"],
        }
    ]
    record = {
        "id": rid,
        "task_type": "组合任务",
        "task_name": "抽奖频道重试",
        "status": "失败",
        "details": [dict(d) for d in details],
    }
    view = _make_retry_workspace(tmp_path, monkeypatch, subs, details, record)
    (tmp_path / "giveaway_tasks.json").write_text(
        json.dumps(
            {
                "seq": 2,
                "tasks": {
                    "5": {
                        "accounts": ["alice"],
                        "chats": ["@a", "@b", "@c"],
                        "session_dir": ".",
                    }
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    captured: list[dict] = []

    def fake_batch(_record_id, _task_name, groups):
        captured.extend(built for items in groups.values() for _, built in items)
        keys = [key for items in groups.values() for key, _ in items]
        return dict.fromkeys(keys, ("成功", "重试成功"))

    monkeypatch.setattr(combo, "_run_retry_batch", fake_batch)
    run = {"record": record, "details": record["details"]}
    units = combo.combo_failed_units(record["details"], subs)
    assert combo.request_combo_retry(view, run, subs, units) == 1
    _wait_retry_idle(rid)

    assert captured and captured[0]["spec"]["chats"] == ["@b", "@c"]
    # 收窄重试仍保留原总频道数与已成功数，展示的是整体进度
    assert captured[0]["retry_chat_total"] == 3
    assert captured[0]["retry_chat_base_done"] == 1


def test_interrupted_giveaway_retry_skips_finished_chats(tmp_path, monkeypatch):
    """手动停止（中断）的抽奖子任务重试时，同样只跑该账号未完成的频道。"""
    subs = [{"type": "自动抽奖 (giveaway run)", "task": "5"}]
    label = "自动抽奖 (giveaway run) · 5"
    rid = "rid-giveaway-interrupted"
    details = [
        {
            "chat": label,
            "account": "alice",
            "status": "中断",
            "note": "频道 1/3",
            "chat_total": 3,
            "chat_done": 1,
            "failed_chats": ["@b", "@c"],
        }
    ]
    record = {
        "id": rid,
        "task_type": "组合任务",
        "task_name": "中断抽奖重试",
        "status": "已停止",
        "details": [dict(d) for d in details],
    }
    view = _make_retry_workspace(tmp_path, monkeypatch, subs, details, record)
    (tmp_path / "giveaway_tasks.json").write_text(
        json.dumps(
            {
                "seq": 2,
                "tasks": {
                    "5": {
                        "accounts": ["alice"],
                        "chats": ["@a", "@b", "@c"],
                        "session_dir": ".",
                    }
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    captured: list[dict] = []
    messages: list[tuple[str, str]] = []
    monkeypatch.setattr(
        combo,
        "_safe_notify",
        lambda _client, message, type_="info": messages.append((message, type_)),
    )

    def fake_batch(_record_id, _task_name, groups):
        captured.extend(built for items in groups.values() for _, built in items)
        keys = [key for items in groups.values() for key, _ in items]
        return dict.fromkeys(keys, ("成功", "重试成功"))

    monkeypatch.setattr(combo, "_run_retry_batch", fake_batch)
    run = {"record": record, "details": record["details"]}
    units = combo.combo_failed_units(record["details"], subs)
    assert units == [(label, "alice")]
    assert combo.request_combo_retry(view, run, subs, units) == 1
    _wait_retry_idle(rid)

    # 已完成的 @a 不再重跑，只重试 @b/@c
    assert captured and captured[0]["spec"]["chats"] == ["@b", "@c"]
    assert captured[0]["retry_chat_total"] == 3
    assert captured[0]["retry_chat_base_done"] == 1
    # 中断项重试成功后，已停止的记录收尾为已完成
    rec = _current_record(rid)
    assert rec["status"] == "已完成"
    assert rec["details"][0]["status"] == "成功"


def test_record_status_flips_only_when_no_failure_remains():
    record = {
        "status": "失败",
        "result": "2 个失败",
        "details": [
            _detail(LABEL_A, "alice", "失败"),
            _detail(LABEL_B, "alice", "成功"),
        ],
    }
    combo.combo_refresh_record_status(record)
    assert record["status"] == "失败"

    record["details"][0]["status"] = "成功"
    combo.combo_refresh_record_status(record)
    assert record["status"] == "已完成"
    assert "失败项重试后全部成功" in record["result"]

    # 手动停止的记录：仍有「中断」未处理时保持已停止，全部重试成功后才收尾
    stopped = {
        "status": "已停止",
        "details": [_detail(LABEL_A, "alice", "中断")],
    }
    combo.combo_refresh_record_status(stopped)
    assert stopped["status"] == "已停止"
    stopped["details"][0]["status"] = "成功"
    combo.combo_refresh_record_status(stopped)
    assert stopped["status"] == "已完成"


def test_result_progress_rewritten_after_retry():
    """重试成功后结果里的「进度 a/b · 失败 n」要按明细校正，不能停在收尾快照。"""
    record = {
        "status": "失败",
        "result": "进度 1/2 · 失败 1，返回码: 0, 1，耗时 90分13秒",
        "details": [
            _detail(LABEL_A, "alice", "失败"),
            _detail(LABEL_B, "alice", "成功"),
        ],
    }
    combo.combo_refresh_result_progress(record)
    assert record["result"].startswith("进度 1/2 · 失败 1")
    combo.combo_apply_retry_results(
        record["details"], {(LABEL_A, "alice"): ("成功", "重试成功")}
    )
    combo.combo_refresh_result_progress(record)
    combo.combo_refresh_record_status(record)
    assert record["status"] == "已完成"
    assert record["result"] == (
        "进度 2/2 · 失败 0，返回码: 0, 1，耗时 90分13秒，失败项重试后全部成功"
    )

    # 不是「进度 …」开头的结果（如手动停止）原样保留
    stopped = {"status": "已停止", "result": "服务重启，任务已中断", "details": []}
    combo.combo_refresh_result_progress(stopped)
    assert stopped["result"] == "服务重启，任务已中断"


def test_interrupted_units_are_retryable_and_updated():
    """「中断」的子任务与失败项一样可重试，重试结果能写回原明细。"""
    details = [
        _detail(LABEL_A, "alice", "中断"),
        _detail(LABEL_B, "alice", "成功"),
    ]
    assert combo.combo_failed_units(details, SUBS) == [(LABEL_A, "alice")]
    updates = {(LABEL_A, "alice"): ("成功", "重试成功")}
    assert combo.combo_apply_retry_results(details, updates) == 1
    assert details[0]["status"] == "成功"
    assert details[1]["status"] == "成功"


def test_failure_reason_prefers_error_line():
    lines = [
        "正在执行...",
        "[错误] TimeoutError: 连接超时",
        "统计：0 个",
    ]
    assert "TimeoutError" in combo.combo_failure_reason(lines)
    assert combo.combo_failure_reason(["最后一行"]) == "最后一行"
    assert combo.combo_failure_reason([]) == ""


def test_retry_logs_are_kept_per_record_after_job_ends():
    rid_a, rid_b = "rid-a", "rid-b"
    combo._append_retry_log(rid_a, "[任务:alice] 重试开始")
    combo._append_retry_log(rid_b, "[任务:bob] 重试开始")
    combo._append_retry_log(rid_a, "[任务:alice] 重试完成")
    # 任务结束后重试任务注册表被清空，日志仍可按记录读到
    with combo._retry_lock:
        combo._retry_jobs.clear()
    assert combo.combo_retry_log_lines(rid_a) == [
        "[任务:alice] 重试开始",
        "[任务:alice] 重试完成",
    ]
    assert combo.combo_retry_log_lines(rid_b) == ["[任务:bob] 重试开始"]
    assert combo.combo_retry_log_lines("missing") == []


def test_clear_retry_logs_only_clears_target_record():
    combo._append_retry_log("rid-clear", "[任务:alice] 重试开始")
    combo._append_retry_log("rid-keep", "[任务:bob] 重试开始")

    combo.clear_combo_retry_logs("rid-clear")

    assert combo.combo_retry_log_lines("rid-clear") == []
    assert combo.combo_retry_log_lines("rid-keep") == ["[任务:bob] 重试开始"]
    # 空记录 id 与已不存在的记录都不报错
    combo.clear_combo_retry_logs("")


def test_retry_logs_truncate_and_evict_oldest_record():
    rid = "rid-truncate"
    for i in range(combo._RETRY_LOG_LINES + 10):
        combo._append_retry_log(rid, f"line {i}")
    lines = combo.combo_retry_log_lines(rid, limit=combo._RETRY_LOG_LINES)
    assert len(lines) == combo._RETRY_LOG_LINES
    assert lines[-1] == f"line {combo._RETRY_LOG_LINES + 9}"

    for i in range(combo._RETRY_LOG_RECORDS):
        combo._append_retry_log(f"rid-{i}", "x")
    # 超出记录上限时淘汰最久未更新的记录
    assert combo.combo_retry_log_lines(rid) == []


def test_retry_state_registry_reports_queue_and_running():
    rid = "rid-1"
    with combo._retry_lock:
        combo._retry_jobs[rid] = {
            "units": {
                (LABEL_A, "alice"): {
                    "state": combo.COMBO_RETRY_QUEUED,
                    "account": "alice",
                },
                (LABEL_B, "alice"): {
                    "state": combo.COMBO_RETRY_RUNNING,
                    "account": "alice",
                },
            },
            "pending": [],
            "spawned": {},
            "thread": None,
            "client": None,
        }
    assert combo.combo_retry_unit_state(rid, LABEL_A, "alice") == "排队重试中"
    assert combo.combo_retry_unit_state(rid, LABEL_B, "alice") == "重试中"
    assert combo.combo_retry_unit_state(rid, LABEL_A, "bob") == ""
    assert combo.combo_retry_active_count(rid) == 2
    assert combo.combo_retry_signature(rid) == (
        (LABEL_A, "alice", "排队重试中"),
        (LABEL_B, "alice", "重试中"),
    )
    with combo._retry_lock:
        combo._retry_jobs[rid]["units"][(LABEL_A, "alice")]["state"] = "成功"
    assert combo.combo_retry_unit_state(rid, LABEL_A, "alice") == ""
    assert combo.combo_retry_active_count(rid) == 1


def test_card_status_shows_retrying_instead_of_failed(tmp_path):
    """失败项重试期间，组合任务列表卡片的状态应显示「重试中」而不是「失败」。"""

    class _Runner:
        runs: dict = {}

    view = combo.ComboTaskBlock.headless(tmp_path)
    view.runner = _Runner()
    rec = {"id": "rid-2", "status": "失败"}
    assert view._record_status(rec) == "失败"
    before = view._hist_signature([rec])

    with combo._retry_lock:
        combo._retry_jobs["rid-2"] = {
            "units": {
                (LABEL_A, "alice"): {
                    "state": combo.COMBO_RETRY_QUEUED,
                    "account": "alice",
                }
            },
            "pending": [],
            "spawned": {},
            "thread": None,
            "client": None,
        }
    assert view._record_status(rec) == "重试中"
    assert view.STATUS_COLOR["重试中"] == "info"
    # 签名要随之变化，页面轮询才会重绘卡片
    assert view._hist_signature([rec]) != before

    # 重试全部成功后记录被校正为已完成，卡片状态随记录走
    with combo._retry_lock:
        combo._retry_jobs.pop("rid-2", None)
    rec["status"] = "已完成"
    assert view._record_status(rec) == "已完成"


def test_card_status_shows_retrying_for_stopped_record(tmp_path):
    """手动停止（已停止）的记录重试时，卡片状态也要显示「重试中」。"""

    class _Runner:
        runs: dict = {}

    view = combo.ComboTaskBlock.headless(tmp_path)
    view.runner = _Runner()
    rid = "rid-stopped"
    rec = {"id": rid, "status": "已停止"}
    assert view._record_status(rec) == "已停止"
    before = view._hist_signature([rec])

    with combo._retry_lock:
        combo._retry_jobs[rid] = {
            "units": {
                (LABEL_A, "alice"): {
                    "state": combo.COMBO_RETRY_QUEUED,
                    "account": "alice",
                }
            },
            "pending": [],
            "spawned": {},
            "thread": None,
            "client": None,
        }
    assert view._record_status(rec) == "重试中"
    assert view._hist_signature([rec]) != before

    # 原任务仍在运行时保持「运行中」，不被排队中的重试覆盖
    rec["status"] = "运行中"
    assert view._record_status(rec) == "运行中"


def test_retry_unit_display_covers_interrupted_units():
    """手动停止留下的「中断」单元重试时展示重试状态，其余状态原样返回。"""
    rid = "rid-interrupted"
    with combo._retry_lock:
        combo._retry_jobs[rid] = {
            "units": {
                (LABEL_A, "alice"): {
                    "state": combo.COMBO_RETRY_RUNNING,
                    "account": "alice",
                }
            },
            "pending": [],
            "spawned": {},
            "thread": None,
            "client": None,
        }
    assert combo.combo_retry_unit_display(rid, LABEL_A, "alice", "中断") == "重试中"
    assert combo.combo_retry_unit_display(rid, LABEL_A, "bob", "中断") == "中断"
    assert combo.combo_retry_unit_display(rid, LABEL_A, "alice", "成功") == "成功"
    assert combo.combo_retry_unit_display("", LABEL_A, "alice", "中断") == "中断"


# ---- 子任务粒度标色 ----


def _unit_run(status: str, waiting=None, pending=None, accounts=None) -> dict:
    label = "签到 (run-once) · A"
    return {
        "record": {"id": "rid-color", "status": status},
        "details": [],
        "waiting": list(waiting or []),
        "pending": list(pending or []),
        "sub_account_sets": {label: accounts or ["alice", "bob", "carol", "dave"]},
        "combo_subs": [{"type": "签到 (run-once)", "task": "A"}],
    }


def test_unit_colors_distinguish_running_queued_and_not_started(tmp_path):
    """运行中/排队中/未开始三态各自取不同颜色，不都落到灰色。"""
    view = combo.ComboTaskBlock.headless(tmp_path)
    label = "签到 (run-once) · A"
    run = _unit_run("运行中", waiting=["bob"], pending=["carol"])
    run["details"] = [_detail(label, "alice", "进行中")]

    assert view._acc_sub_status(run, "alice", label) == "进行中"
    assert view._acc_sub_status(run, "bob", label) == "排队中"
    assert view._acc_sub_status(run, "carol", label) == "排队中"
    assert view._acc_sub_status(run, "dave", label) == "未开始"

    colors = view.UNIT_STATUS_COLOR
    assert colors["进行中"] == "info"
    assert colors["排队中"] == "warning"
    assert colors["未开始"] == "grey-6"
    assert colors["成功"] == "positive"
    assert colors["失败"] == "negative"
    # 三态颜色互不相同，且都不同于灰色兜底
    assert len({colors["进行中"], colors["排队中"], colors["未开始"]}) == 3


def test_subtask_status_keeps_per_subtask_colors(tmp_path):
    """记录级「失败」不覆盖各子任务：成功的仍为成功，排队的仍为排队中。"""
    view = combo.ComboTaskBlock.headless(tmp_path)
    ok_label = "签到 (run-once) · OK"
    bad_label = "签到 (run-once) · BAD"
    q_label = "签到 (run-once) · QUEUED"
    run = {
        "record": {"id": "rid-color-2", "status": "失败"},
        "details": [
            _detail(ok_label, "alice", "成功"),
            _detail(ok_label, "bob", "成功"),
            _detail(bad_label, "alice", "成功"),
            _detail(bad_label, "bob", "失败"),
        ],
        "waiting": ["carol"],
        "pending": [],
        "sub_account_sets": {
            ok_label: ["alice", "bob"],
            bad_label: ["alice", "bob"],
            q_label: ["carol"],
        },
        "combo_subs": [
            {"type": "签到 (run-once)", "task": "OK"},
            {"type": "签到 (run-once)", "task": "BAD"},
            {"type": "签到 (run-once)", "task": "QUEUED"},
        ],
    }
    subs = run["combo_subs"]
    assert view._sub_run_status(subs[0], run) == "成功"
    assert view._sub_run_status(subs[1], run) == "失败"
    assert view._sub_run_status(subs[2], run) == "排队中"
    # 记录汇总仍是失败，但汇总只影响卡片头部/整体进度条
    assert run["record"]["status"] == "失败"
    summary = view._progress_summary(run, subs)
    assert summary["counts"]["成功"] == 3
    assert summary["counts"]["失败"] == 1
    assert summary["counts"]["排队中"] == 1


# ---- 两轮「重试全部失败项」端到端 ----


def _make_retry_workspace(tmp_path, monkeypatch, subs, details, record):
    monkeypatch.setattr(state, "workdir", tmp_path)
    monkeypatch.chdir(tmp_path)
    for acc in ("alice", "bob"):
        Path(tmp_path / f"{acc}.session").write_text("dummy", encoding="utf-8")
    task_history.save_task_history([record])
    task_history.flush_task_history()
    combo.save_combo_progress(
        {
            record["id"]: {
                "id": record["id"],
                "record": dict(record),
                "details": [dict(d) for d in details],
                "combo_subs": [dict(s) for s in subs],
                "logs": [],
            }
        },
        tmp_path,
    )
    return SimpleNamespace(workdir=tmp_path)


def _current_record(record_id):
    return next(
        r for r in task_history.load_task_history() if str(r.get("id")) == record_id
    )


def _wait_retry_idle(record_id, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        with combo._retry_lock:
            if record_id not in combo._retry_jobs:
                return
        time.sleep(0.02)
    raise AssertionError("重试后台线程未在超时内结束")


def _button_state(record_id, details, subs):
    """复刻进度页按钮：有重试中 → 禁用；有失败项 → 可用并显示新计数。"""
    active = combo.combo_retry_active_count(record_id)
    failed = combo.combo_failed_units(details, subs)
    if active:
        return {"enabled": False, "label": f"重试全部失败项（{active}）"}
    if failed:
        return {"enabled": True, "label": f"重试全部失败项（{len(failed)}）"}
    return {"enabled": False, "label": ""}


def test_two_round_retry_button_count_and_no_new_record(tmp_path, monkeypatch):
    """两轮重试：计数随新失败数更新、重试中禁用、成功后不再新增记录。"""
    subs = [
        {"type": "签到 (run-once)", "task": "A"},
        {"type": "签到 (run-once)", "task": "B"},
    ]
    label_a, label_b = "签到 (run-once) · A", "签到 (run-once) · B"
    rid = "rid-two-round"
    details = [
        _detail(label_a, "alice", "失败", "首次失败"),
        _detail(label_b, "alice", "失败", "首次失败"),
        _detail(label_a, "bob", "成功"),
        _detail(label_b, "bob", "成功"),
    ]
    record = {
        "id": rid,
        "task_type": "组合任务",
        "task_name": "两轮重试",
        "accounts": "alice, bob",
        "status": "失败",
        "result": "2 个失败",
        "details": [dict(d) for d in details],
    }
    view = _make_retry_workspace(tmp_path, monkeypatch, subs, details, record)

    gate = threading.Event()
    calls: list[list[tuple[str, str]]] = []

    def fake_batch(_record_id, _task_name, groups):
        keys = [key for items in groups.values() for key, _ in items]
        calls.append(keys)
        if len(calls) == 1:
            gate.wait(timeout=3.0)
            return {
                key: (
                    ("成功", "重试成功")
                    if key[0] == label_a
                    else ("失败", "重试失败：超时")
                )
                for key in keys
            }
        if len(calls) == 2:
            return dict.fromkeys(keys, ("失败", "重试再次失败：超时"))
        return dict.fromkeys(keys, ("成功", "重试成功"))

    monkeypatch.setattr(combo, "_run_retry_batch", fake_batch)

    run = {"record": record, "details": record["details"]}
    units = combo.combo_failed_units(record["details"], subs)
    assert units == [(label_a, "alice"), (label_b, "alice")]

    # 第 1 轮：2 个失败项入队；执行期间按钮禁用，重复点击不重复排队
    count = combo.request_combo_retry(view, run, subs, units)
    assert count == 2
    assert combo.combo_retry_active_count(rid) == 2
    assert combo.request_combo_retry(view, run, subs, units) == 0
    with combo._retry_lock:
        queued_keys = set(combo._retry_jobs[rid]["units"])
    # 重复点击没有把同一批失败项再排一遍
    assert queued_keys == {(label_a, "alice"), (label_b, "alice")}
    gate.set()
    _wait_retry_idle(rid)

    # 第 1 轮结束：A 成功、B 失败；按钮重新可用且计数为新的失败数 1
    rec1 = _current_record(rid)
    rows1 = {(d["chat"], d["account"]): d["status"] for d in rec1["details"]}
    assert rows1[(label_a, "alice")] == "成功"
    assert rows1[(label_b, "alice")] == "失败"
    assert rec1["status"] == "失败"
    assert len(task_history.load_task_history()) == 1
    failed1 = combo.combo_failed_units(rec1["details"], subs)
    assert failed1 == [(label_b, "alice")]
    assert _button_state(rid, rec1["details"], subs) == {
        "enabled": True,
        "label": "重试全部失败项（1）",
    }

    # 第 2 轮：B 再次失败；按钮仍可点，计数仍为 1（不是累计 2）
    run2 = {"record": rec1, "details": rec1["details"]}
    assert combo.request_combo_retry(view, run2, subs, failed1) == 1
    assert combo.combo_retry_active_count(rid) == 1
    _wait_retry_idle(rid)
    rec2 = _current_record(rid)
    assert rec2["status"] == "失败"
    assert len(task_history.load_task_history()) == 1
    failed2 = combo.combo_failed_units(rec2["details"], subs)
    assert failed2 == [(label_b, "alice")]
    assert _button_state(rid, rec2["details"], subs) == {
        "enabled": True,
        "label": "重试全部失败项（1）",
    }

    # 第 3 轮：B 成功；记录就地校正为已完成，按钮消失，仍只有 1 条记录
    run3 = {"record": rec2, "details": rec2["details"]}
    assert combo.request_combo_retry(view, run3, subs, failed2) == 1
    _wait_retry_idle(rid)
    rec3 = _current_record(rid)
    assert rec3["status"] == "已完成"
    assert "失败项重试后全部成功" in rec3["result"]
    assert all(d["status"] == "成功" for d in rec3["details"])
    assert combo.combo_failed_units(rec3["details"], subs) == []
    assert _button_state(rid, rec3["details"], subs) == {"enabled": False, "label": ""}
    history = task_history.load_task_history()
    assert len(history) == 1
    assert history[0]["id"] == rid

    # 进度快照同步回写，且没有新增快照条目
    snap_store = combo.load_combo_progress(tmp_path)
    assert list(snap_store) == [rid]
    snap_rows = {
        (d["chat"], d["account"]): d["status"] for d in snap_store[rid]["details"]
    }
    assert all(status == "成功" for status in snap_rows.values())
    assert combo._retry_jobs == {}


# ---- 重试异常路径 ----


def _capture_notify(monkeypatch):
    messages: list[tuple[str, str]] = []

    def fake_notify(client, message, type_="info"):
        messages.append((message, type_))

    monkeypatch.setattr(combo, "_safe_notify", fake_notify)
    return messages


def test_thread_start_failure_clears_retry_registry(tmp_path, monkeypatch):
    """线程起不来时不能留下 QUEUED 单元，否则按钮永久停在「重试进行中」。"""
    subs = [{"type": "签到 (run-once)", "task": "A"}]
    label = "签到 (run-once) · A"
    rid = "rid-start-fail"
    details = [_detail(label, "alice", "失败", "首次失败")]
    record = {
        "id": rid,
        "task_type": "组合任务",
        "task_name": "线程启动失败",
        "status": "失败",
        "details": [dict(d) for d in details],
    }
    view = _make_retry_workspace(tmp_path, monkeypatch, subs, details, record)
    messages = _capture_notify(monkeypatch)

    class _BoomThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            raise RuntimeError("cannot start thread")

        def is_alive(self):
            return False

    monkeypatch.setattr(
        combo,
        "threading",
        SimpleNamespace(Thread=_BoomThread, Event=threading.Event),
    )

    units = combo.combo_failed_units(record["details"], subs)
    run = {"record": record, "details": record["details"]}
    assert combo.request_combo_retry(view, run, subs, units) == 0
    assert combo._retry_jobs == {}
    assert combo.combo_retry_active_count(rid) == 0
    # 失败明细保持原样，按钮下次渲染仍可用并显示同一个失败数
    rec = _current_record(rid)
    assert rec["details"][0]["status"] == "失败"
    assert messages and "无法启动重试线程" in messages[-1][0]


def test_retry_wait_for_run_times_out_and_releases_units(tmp_path, monkeypatch):
    """原组合任务一直不结束：超时后清空在途单元并写回失败原因。"""
    subs = [{"type": "签到 (run-once)", "task": "A"}]
    label = "签到 (run-once) · A"
    rid = "rid-wait-timeout"
    details = [_detail(label, "alice", "失败")]
    record = {
        "id": rid,
        "task_type": "组合任务",
        "task_name": "等待超时",
        "status": "失败",
        "details": [dict(d) for d in details],
    }
    _make_retry_workspace(tmp_path, monkeypatch, subs, details, record)
    messages = _capture_notify(monkeypatch)
    monkeypatch.setattr(combo, "_combo_run_active", lambda _rid: True)
    monkeypatch.setattr(combo, "_RETRY_WAIT_RUN_TIMEOUT", 0)

    with combo._retry_lock:
        combo._retry_jobs[rid] = {
            "record_id": rid,
            "task_name": "等待超时",
            "units": {(label, "alice"): {"state": combo.COMBO_RETRY_QUEUED}},
            "spawned": {(label, "alice"): {"label": label}},
            "pending": [(label, "alice")],
            "thread": None,
            "client": None,
        }

    combo._retry_worker(rid)

    assert combo._retry_jobs == {}
    assert combo.combo_retry_active_count(rid) == 0
    rec = _current_record(rid)
    row = next(d for d in rec["details"] if d["account"] == "alice")
    assert row["status"] == "失败"
    assert "等待原任务结束超时" in row["note"]
    assert messages and "重试未执行" in messages[-1][0]


def test_retry_batch_timeout_marks_account_units_failed(tmp_path, monkeypatch):
    """账号线程超时：终止子进程路径被调用，该账号所有单元按失败返回。"""
    label = "签到 (run-once) · A"
    key = (label, "alice")
    gate = threading.Event()
    calls: list = []

    def fake_account_retry(
        record_id, task_name, account, items, procs=None, heartbeat=None
    ):
        calls.append(account)
        gate.wait(timeout=5.0)
        return {k: ("成功", "不应生效") for k, _ in items}

    monkeypatch.setattr(combo, "_run_account_retry", fake_account_retry)
    monkeypatch.setattr(combo, "_RETRY_ACCOUNT_TIMEOUT", 0.05)
    monkeypatch.setattr(combo, "_RETRY_KILL_GRACE_SEC", 0.05)
    terminate_calls: list = []
    monkeypatch.setattr(combo, "_terminate_retry_proc", terminate_calls.append)

    groups = {"alice": [(key, {"label": label})]}
    try:
        results = combo._run_retry_batch("rid-batch-timeout", "任务", groups)
    finally:
        gate.set()

    assert calls == ["alice"]
    assert terminate_calls == [None]
    assert results[key][0] == "失败"
    assert "重试执行超时" in results[key][1]


def test_retry_batch_keeps_waiting_while_output_continues(monkeypatch):
    """只要账号还有输出就不算超时：整批耗时超过上限也不能被误杀。"""
    label = "签到 (run-once) · A"
    key = (label, "alice")
    terminate_calls: list = []

    def fake_account_retry(
        record_id, task_name, account, items, procs=None, heartbeat=None
    ):
        # 持续输出：总耗时（0.3s）远超无输出上限（0.1s），但每次都刷新心跳
        for _ in range(6):
            time.sleep(0.05)
            if heartbeat is not None:
                heartbeat[account] = time.monotonic()
        return {k: ("成功", "重试成功") for k, _ in items}

    monkeypatch.setattr(combo, "_run_account_retry", fake_account_retry)
    monkeypatch.setattr(combo, "_RETRY_ACCOUNT_TIMEOUT", 0.1)
    monkeypatch.setattr(combo, "_RETRY_KILL_GRACE_SEC", 0.05)
    monkeypatch.setattr(combo, "_terminate_retry_proc", terminate_calls.append)

    groups = {"alice": [(key, {"label": label})]}
    results = combo._run_retry_batch("rid-batch-live", "任务", groups)

    assert terminate_calls == []
    assert results[key] == ("成功", "重试成功")


def test_terminate_retry_proc_kills_whole_tree(monkeypatch):
    """Windows 下按进程树结束：避免只杀 combo_runner、孙进程继续跑。"""
    calls: list = []

    class _Proc:
        pid = 4321

        def poll(self):
            return None

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(combo, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(
        combo.subprocess, "call", lambda cmd, **kwargs: calls.append(cmd) or 0
    )

    combo._terminate_retry_proc(_Proc())

    assert calls == [["taskkill", "/F", "/T", "/PID", "4321"]]


def test_missing_session_reports_account_and_file(tmp_path, monkeypatch):
    """缺会话文件时，提示必须点名账号与期望的文件路径。"""
    subs = [{"type": "签到 (run-once)", "task": "A"}]
    label = "签到 (run-once) · A"
    rid = "rid-missing-session"
    details = [_detail(label, "alice", "失败")]
    record = {
        "id": rid,
        "task_type": "组合任务",
        "task_name": "缺会话",
        "status": "失败",
        "details": [dict(d) for d in details],
    }
    view = _make_retry_workspace(tmp_path, monkeypatch, subs, details, record)
    (tmp_path / "alice.session").unlink()
    messages = _capture_notify(monkeypatch)

    units = combo.combo_failed_units(record["details"], subs)
    run = {"record": record, "details": record["details"]}
    assert combo.request_combo_retry(view, run, subs, units) == 0
    assert combo._retry_jobs == {}
    assert messages and "账号 alice" in messages[-1][0]
    assert "alice.session" in messages[-1][0]


def test_missing_giveaway_config_reports_task_and_file(tmp_path, monkeypatch):
    """缺抽奖任务配置时，提示必须点名任务名与配置文件。"""
    subs = [{"type": "自动抽奖 (giveaway run)", "task": "G1"}]
    label = "自动抽奖 (giveaway run) · G1"
    rid = "rid-missing-giveaway"
    details = [_detail(label, "alice", "失败")]
    record = {
        "id": rid,
        "task_type": "组合任务",
        "task_name": "缺抽奖配置",
        "status": "失败",
        "details": [dict(d) for d in details],
    }
    view = _make_retry_workspace(tmp_path, monkeypatch, subs, details, record)
    messages = _capture_notify(monkeypatch)

    units = combo.combo_failed_units(record["details"], subs)
    run = {"record": record, "details": record["details"]}
    assert combo.request_combo_retry(view, run, subs, units) == 0
    assert combo._retry_jobs == {}
    assert messages and "G1" in messages[-1][0]
    assert "giveaway_tasks.json" in messages[-1][0]


def test_correct_result_units_rewrites_stale_denominator():
    """历史结果里的「进度 a/b」按快照实际单元数校正；非进度文本保持原样。"""
    summary = {"done": 65, "total": 65}
    text = "进度 65/72 · 失败 0，返回码: 0，耗时 37分10秒"
    assert (
        combo.ComboTaskBlock._correct_result_units(text, summary)
        == "进度 65/65 · 失败 0，返回码: 0，耗时 37分10秒"
    )
    # 中断记录没有进度分数，原样展示
    assert (
        combo.ComboTaskBlock._correct_result_units("服务重启，任务已中断", summary)
        == "服务重启，任务已中断"
    )
    # 快照里没有任何单元时不做校正，避免把分母改写为 0
    assert (
        combo.ComboTaskBlock._correct_result_units(text, {"done": 0, "total": 0})
        == text
    )


# ---- 失败自动重试 ----


def test_normalize_auto_retry_times_defaults_and_clamps():
    """自动重试次数：默认 1 次，非整数回退默认，负数归零，过大夹到上限。"""
    assert combo.normalize_auto_retry_times(None) == 1
    assert combo.normalize_auto_retry_times("") == 1
    assert combo.normalize_auto_retry_times("3") == 3
    assert combo.normalize_auto_retry_times(0) == 0
    assert combo.normalize_auto_retry_times(-5) == 0
    assert combo.normalize_auto_retry_times(999) == combo.COMBO_AUTO_RETRY_MAX


@pytest.mark.parametrize(("auto_retries", "rounds"), [(0, 1), (1, 1), (2, 2), (3, 3)])
def test_auto_retry_rounds_follow_budget(tmp_path, monkeypatch, auto_retries, rounds):
    """自动重试轮数 = 配置次数：首次提交算 1 轮，用完后保留失败项。"""
    subs = [{"type": "签到 (run-once)", "task": "A"}]
    label = "签到 (run-once) · A"
    rid = f"rid-auto-{auto_retries}"
    details = [_detail(label, "alice", "失败", "首次失败")]
    record = {
        "id": rid,
        "task_type": "组合任务",
        "task_name": "自动重试",
        "accounts": "alice",
        "status": "失败",
        "details": [dict(d) for d in details],
    }
    view = _make_retry_workspace(tmp_path, monkeypatch, subs, details, record)
    calls: list[list[tuple[str, str]]] = []

    def fake_batch(_record_id, _task_name, groups):
        keys = [key for items in groups.values() for key, _ in items]
        calls.append(keys)
        return dict.fromkeys(keys, ("失败", "重试失败：超时"))

    monkeypatch.setattr(combo, "_run_retry_batch", fake_batch)
    units = combo.combo_failed_units(record["details"], subs)
    run = {"record": record, "details": record["details"]}
    count = combo.request_combo_retry(view, run, subs, units, auto_retries=auto_retries)
    assert count == 1
    _wait_retry_idle(rid)

    assert len(calls) == rounds
    assert rid not in combo._retry_jobs
    assert combo.combo_retry_active_count(rid) == 0
    rec = _current_record(rid)
    assert rec["status"] == "失败"
    assert combo.combo_failed_units(rec["details"], subs) == [(label, "alice")]


def test_schedule_auto_retry_retries_failed_record(tmp_path, monkeypatch):
    """收尾后自动重试：读取失败记录，自动跑一轮并回写成功。"""
    subs = [{"type": "签到 (run-once)", "task": "A"}]
    label = "签到 (run-once) · A"
    rid = "rid-auto-schedule"
    details = [_detail(label, "alice", "失败", "首次失败")]
    record = {
        "id": rid,
        "task_type": "组合任务",
        "task_name": "自动重试提交",
        "accounts": "alice",
        "status": "失败",
        "details": [dict(d) for d in details],
    }
    _make_retry_workspace(tmp_path, monkeypatch, subs, details, record)
    calls: list[list[tuple[str, str]]] = []

    def fake_batch(_record_id, _task_name, groups):
        keys = [key for items in groups.values() for key, _ in items]
        calls.append(keys)
        return dict.fromkeys(keys, ("成功", "重试成功"))

    monkeypatch.setattr(combo, "_run_retry_batch", fake_batch)
    combo.schedule_auto_retry(rid, subs, tmp_path, 1)

    deadline = time.time() + 5.0
    while not calls and time.time() < deadline:
        time.sleep(0.02)
    _wait_retry_idle(rid)
    assert calls == [[(label, "alice")]]
    rec = _current_record(rid)
    assert rec["status"] == "已完成"


def test_schedule_auto_retry_skips_when_disabled(tmp_path, monkeypatch):
    """自动重试次数为 0 时不提交任何重试任务。"""
    subs = [{"type": "签到 (run-once)", "task": "A"}]
    label = "签到 (run-once) · A"
    rid = "rid-auto-off"
    details = [_detail(label, "alice", "失败")]
    record = {
        "id": rid,
        "task_type": "组合任务",
        "task_name": "关闭自动重试",
        "status": "失败",
        "details": [dict(d) for d in details],
    }
    _make_retry_workspace(tmp_path, monkeypatch, subs, details, record)
    combo.schedule_auto_retry(rid, subs, tmp_path, 0)
    time.sleep(0.1)
    assert rid not in combo._retry_jobs


# ---- 重试中手动停止 ----


def _queued_job(rid, task_name, units, procs=None):
    return {
        "record_id": rid,
        "task_name": task_name,
        "units": dict(units),
        "spawned": {},
        "pending": [],
        "thread": None,
        "client": None,
        "cancel": threading.Event(),
        "procs": dict(procs or {}),
    }


def test_cancel_combo_retry_stops_procs_and_writes_back_failed(tmp_path, monkeypatch):
    """重试中「停止」：结束在途进程、排队与执行中单元按失败收尾、注册表清空。"""
    subs = [{"type": "签到 (run-once)", "task": "A"}]
    label = "签到 (run-once) · A"
    rid = "rid-cancel"
    details = [_detail(label, "alice", "失败", "首次失败")]
    record = {
        "id": rid,
        "task_type": "组合任务",
        "task_name": "停止重试",
        "accounts": "alice, bob",
        "status": "失败",
        "details": [dict(d) for d in details],
    }
    _make_retry_workspace(tmp_path, monkeypatch, subs, details, record)
    messages = _capture_notify(monkeypatch)
    terminated: list = []
    monkeypatch.setattr(combo, "_terminate_retry_proc", terminated.append)

    class _Proc:
        pid = 1

        def poll(self):
            return None

    with combo._retry_lock:
        combo._retry_jobs[rid] = _queued_job(
            rid,
            "停止重试",
            {
                (label, "alice"): {
                    "state": combo.COMBO_RETRY_RUNNING,
                    "account": "alice",
                },
                (label, "bob"): {
                    "state": combo.COMBO_RETRY_QUEUED,
                    "account": "bob",
                },
            },
            {"alice": _Proc()},
        )

    assert combo.cancel_combo_retry(rid) is True
    # 在途子进程被结束；注册表清空后按钮不再停在「重试进行中」
    assert len(terminated) == 1
    assert rid not in combo._retry_jobs
    assert combo.combo_retry_active_count(rid) == 0
    # 剩余单元按失败写回，并带上「已手动停止」的原因
    rec = _current_record(rid)
    assert rec["status"] == "失败"
    assert rec["details"][0]["status"] == "失败"
    assert "已手动停止重试" in rec["details"][0]["note"]
    # 停止由页面回调提示，不再额外弹窗（message 为空时不通知）
    assert messages == []
    assert "已手动停止失败项重试" in combo.combo_retry_log_lines(rid)[-1]
    # 没有重试任务时再次停止返回 False，不影响已结束的记录
    assert combo.cancel_combo_retry(rid) is False


def test_run_retry_batch_aborts_inflight_on_cancel(monkeypatch):
    """重试执行中取消：结束在途进程，未完成单元按「已手动停止重试」返回。"""
    label = "签到 (run-once) · A"
    key = (label, "alice")
    gate = threading.Event()
    terminated: list = []

    def fake_account_retry(
        record_id, task_name, account, items, procs=None, heartbeat=None
    ):
        gate.wait(timeout=5.0)
        return {}

    monkeypatch.setattr(combo, "_run_account_retry", fake_account_retry)
    monkeypatch.setattr(combo, "_terminate_retry_proc", terminated.append)
    monkeypatch.setattr(combo, "_RETRY_KILL_GRACE_SEC", 0.1)

    rid = "rid-batch-cancel"
    with combo._retry_lock:
        job = _queued_job(rid, "任务", {})
        combo._retry_jobs[rid] = job
    cancel = job["cancel"]

    def _cancel_soon():
        time.sleep(0.1)
        cancel.set()

    threading.Thread(target=_cancel_soon, daemon=True).start()
    try:
        results = combo._run_retry_batch(
            rid, "任务", {"alice": [(key, {"label": label})]}
        )
    finally:
        gate.set()

    assert results[key] == ("失败", "已手动停止重试")


# ---- 排队重试中 / 重试中 区分 ----


def test_retry_shows_queued_until_subtask_starts(tmp_path, monkeypatch):
    """子进程真正开始某项前保持「排队重试中」，开始后才切「重试中」。

    重试批次是整批并发启动的，之前一启动就把所有单元标成「重试中」，
    进度矩阵里永远看不到「排队重试中」，与图例不符。
    """
    subs = [
        {"type": "签到 (run-once)", "task": "A"},
        {"type": "签到 (run-once)", "task": "B"},
    ]
    label_a = "签到 (run-once) · A"
    label_b = "签到 (run-once) · B"
    rid = "rid-started-only"
    details = [
        _detail(label_a, "alice", "失败", "首次失败"),
        _detail(label_b, "alice", "失败", "首次失败"),
    ]
    record = {
        "id": rid,
        "task_type": "组合任务",
        "task_name": "逐个开始",
        "accounts": "alice",
        "status": "失败",
        "details": [dict(d) for d in details],
    }
    _make_retry_workspace(tmp_path, monkeypatch, subs, details, record)

    started = threading.Event()
    release = threading.Event()

    def _stdout():
        yield ">>> 子任务开始 A\n"
        started.set()
        release.wait(timeout=5.0)
        yield ">>> 子任务结束，退出码 0\n"

    class _Proc:
        returncode = 0

        def __init__(self):
            self.stdout = _stdout()

        def wait(self):
            return 0

        def poll(self):
            return 0

    monkeypatch.setattr(combo.subprocess, "Popen", lambda *a, **k: _Proc())

    with combo._retry_lock:
        combo._retry_jobs[rid] = _queued_job(
            rid,
            "逐个开始",
            {
                (label_a, "alice"): {
                    "state": combo.COMBO_RETRY_QUEUED,
                    "account": "alice",
                },
                (label_b, "alice"): {
                    "state": combo.COMBO_RETRY_QUEUED,
                    "account": "alice",
                },
            },
        )

    results: dict = {}
    worker = threading.Thread(
        target=lambda: results.update(
            combo._run_account_retry(
                rid,
                "逐个开始",
                "alice",
                [
                    ((label_a, "alice"), {"label": label_a}),
                    ((label_b, "alice"), {"label": label_b}),
                ],
            )
        ),
        daemon=True,
    )
    worker.start()
    try:
        assert started.wait(timeout=5.0)
        # A 已经开始执行：重试中；B 还没轮到：仍是排队重试中
        assert (
            combo.combo_retry_unit_state(rid, label_a, "alice")
            == combo.COMBO_RETRY_RUNNING
        )
        assert (
            combo.combo_retry_unit_state(rid, label_b, "alice")
            == combo.COMBO_RETRY_QUEUED
        )
    finally:
        release.set()
    worker.join(timeout=5.0)

    assert results[(label_a, "alice")][0] == "成功"
    # 单项结束立即写回并退出重试态，不必等整批收尾
    assert combo.combo_retry_unit_state(rid, label_a, "alice") == ""
    rec = _current_record(rid)
    assert next(d for d in rec["details"] if d["chat"] == label_a)["status"] == "成功"


# ---- 重试历史 ----


def test_retry_history_records_success_count_per_round(tmp_path, monkeypatch):
    """每轮重试结束都记一条历史：提交数、成功数、失败数，并持久化到记录。"""
    subs = [{"type": "签到 (run-once)", "task": "A"}]
    label = "签到 (run-once) · A"
    rid = "rid-retry-history"
    details = [_detail(label, "alice", "失败", "首次失败")]
    record = {
        "id": rid,
        "task_type": "组合任务",
        "task_name": "重试历史",
        "accounts": "alice",
        "status": "失败",
        "details": [dict(d) for d in details],
    }
    view = _make_retry_workspace(tmp_path, monkeypatch, subs, details, record)

    calls: list[int] = []

    def fake_batch(_record_id, _task_name, groups):
        keys = [key for items in groups.values() for key, _ in items]
        calls.append(len(keys))
        if len(calls) == 1:
            return dict.fromkeys(keys, ("失败", "重试再次失败：超时"))
        return dict.fromkeys(keys, ("成功", "重试成功"))

    monkeypatch.setattr(combo, "_run_retry_batch", fake_batch)

    run = {"record": record, "details": record["details"]}
    units = combo.combo_failed_units(record["details"], subs)
    assert combo.request_combo_retry(view, run, subs, units) == 1
    _wait_retry_idle(rid)

    rec1 = _current_record(rid)
    history1 = rec1.get("retry_history") or []
    assert [(h["total"], h["success"], h["failed"]) for h in history1] == [(1, 0, 1)]
    assert history1[0].get("time")

    # 第 2 轮成功：历史累加，最新一条记录成功数 1，记录校正为已完成
    run2 = {"record": rec1, "details": rec1["details"]}
    units2 = combo.combo_failed_units(rec1["details"], subs)
    assert combo.request_combo_retry(view, run2, subs, units2) == 1
    _wait_retry_idle(rid)

    rec2 = _current_record(rid)
    history2 = rec2.get("retry_history") or []
    assert [(h["total"], h["success"], h["failed"]) for h in history2] == [
        (1, 0, 1),
        (1, 1, 0),
    ]
    assert rec2["status"] == "已完成"
    # 历史同步进进度快照，任务结束后重开进度页仍可展示
    snap = (combo.load_combo_progress(tmp_path) or {}).get(rid) or {}
    assert len((snap.get("record") or {}).get("retry_history") or []) == 2


# ---- 停止后重试：未开始的单元一并补跑 ----


def _stopped_run(record, *, accounts=("alice",), labels=(LABEL_A, LABEL_B)):
    """已停止任务的进度视图：进程记录了账号要跑的子任务，明细只到执行过的那步。"""
    return {
        "record": record,
        "details": record["details"],
        "procs": [{"account": acc, "sub_labels": list(labels)} for acc in accounts],
        "pending": [],
        "waiting": [],
        "sub_account_sets": {label: list(accounts) for label in labels},
    }


def test_retryable_units_include_unstarted_only_after_run_finishes():
    details = [_detail(LABEL_A, "alice", "失败")]
    stopped = _stopped_run({"id": "rid", "status": "已停止", "details": details})
    # 停止后：失败项 + 没轮到的「未开始」单元都要能重试
    assert combo.combo_retryable_units(stopped, SUBS) == [
        (LABEL_A, "alice"),
        (LABEL_B, "alice"),
    ]
    # 运行中：未开始只是还没轮到，不能提前提交重试
    running = {**stopped, "record": {"id": "rid", "status": "运行中"}}
    assert combo.combo_retryable_units(running, SUBS) == [(LABEL_A, "alice")]


def test_apply_retry_results_appends_row_for_unstarted_unit():
    details = [_detail(LABEL_A, "alice", "成功")]
    updates = {(LABEL_B, "alice"): ("成功", "重试成功")}
    assert combo.combo_apply_retry_results(details, updates) == 1
    assert details[-1] == {
        "chat": LABEL_B,
        "account": "alice",
        "status": "成功",
        "note": "重试成功",
    }
    # 已有成功行的单元不追加也不覆盖
    assert (
        combo.combo_apply_retry_results(details, {(LABEL_A, "alice"): ("失败", "x")})
        == 0
    )
    assert len(details) == 2


def test_progress_matrix_lists_never_started_accounts(tmp_path):
    """停止时还没启动的账号也出现在进度矩阵里，并计入「未开始」。"""
    view = combo.ComboTaskBlock.headless(tmp_path)
    run = {
        "record": {"id": "rid-never", "status": "已停止"},
        "details": [_detail(LABEL_A, "alice", "成功")],
        "procs": [{"account": "alice", "sub_labels": [LABEL_A, LABEL_B]}],
        "pending": [],
        "waiting": [],
        "sub_account_sets": {LABEL_A: ["alice", "bob"], LABEL_B: ["alice", "bob"]},
        "combo_subs": [dict(s) for s in SUBS],
    }
    entries = view._account_progress(run, SUBS)
    assert [e["account"] for e in entries] == ["alice", "bob"]
    assert next(e for e in entries if e["account"] == "bob")["status"] == "未开始"
    summary = view._progress_summary(run, SUBS)
    assert summary["counts"]["未开始"] == 3
    assert combo.combo_retryable_units(run, SUBS) == [
        (LABEL_A, "bob"),
        (LABEL_B, "alice"),
        (LABEL_B, "bob"),
    ]


def test_finalize_snapshot_keeps_planned_accounts(tmp_path, monkeypatch):
    """停止收尾后快照保留参与账号映射，重开进度页仍能看到/重试未开始单元。"""
    view = combo.ComboTaskBlock.headless(tmp_path)
    rid = "rid-finalize"
    record = {
        "id": rid,
        "task_type": "组合任务",
        "task_name": "快照",
        "status": "已停止",
        "details": [_detail(LABEL_A, "alice", "中断")],
    }
    view._live_names[rid] = "快照"
    monkeypatch.setattr(view, "_combo_history_records", lambda: [record])
    combo.save_combo_progress(
        {
            rid: {
                "id": rid,
                "record": dict(record),
                "details": [dict(d) for d in record["details"]],
                "procs": [{"account": "alice", "sub_labels": [LABEL_A, LABEL_B]}],
                "sub_account_sets": {
                    LABEL_A: ["alice", "bob"],
                    LABEL_B: ["alice", "bob"],
                },
                "combo_subs": [dict(s) for s in SUBS],
                "pending": ["bob"],
                "waiting": [],
                "logs": [],
            }
        },
        tmp_path,
    )
    view._finalize_snapshot(rid)

    snap = (combo.load_combo_progress(tmp_path) or {}).get(rid) or {}
    assert snap["sub_account_sets"] == {
        LABEL_A: ["alice", "bob"],
        LABEL_B: ["alice", "bob"],
    }
    # 停止后不再显示「排队中」，bob 的单元以「未开始」展示
    assert not snap.get("pending") and not snap.get("waiting")


def test_snapshot_view_turns_queued_accounts_into_unstarted(tmp_path):
    """停止后的快照视图不再保留排队态：排队账号的单元按「未开始」可重试。"""
    view = combo.ComboTaskBlock.headless(tmp_path)
    rid = "rid-view"
    details = [_detail(LABEL_A, "alice", "中断")]
    combo.save_combo_progress(
        {
            rid: {
                "id": rid,
                "record": {"id": rid, "status": "已停止"},
                "details": [dict(d) for d in details],
                "procs": [{"account": "alice", "sub_labels": [LABEL_A, LABEL_B]}],
                "sub_account_sets": {
                    LABEL_A: ["alice", "bob"],
                    LABEL_B: ["alice", "bob"],
                },
                "combo_subs": [dict(s) for s in SUBS],
                "pending": ["bob"],
                "waiting": [],
                "logs": [],
            }
        },
        tmp_path,
    )
    run = view._snapshot_run_view({"id": rid, "status": "已停止", "details": details})
    assert run is not None
    assert run["pending"] == [] and run["waiting"] == []
    assert run["record"]["status"] == "已停止"
    assert combo.combo_retryable_units(run, SUBS) == [
        (LABEL_A, "alice"),
        (LABEL_A, "bob"),
        (LABEL_B, "alice"),
        (LABEL_B, "bob"),
    ]


def test_stopped_task_retry_all_includes_unstarted_units(tmp_path, monkeypatch):
    """停止后点「重试全部」：失败项和未开始单元一起排队并写回明细。"""
    rid = "rid-unstarted"
    subs = [
        {"type": "签到 (run-once)", "task": "A"},
        {"type": "签到 (run-once)", "task": "B"},
    ]
    label_a, label_b = "签到 (run-once) · A", "签到 (run-once) · B"
    details = [_detail(label_a, "alice", "失败", "首次失败")]
    record = {
        "id": rid,
        "task_type": "组合任务",
        "task_name": "停止后补跑",
        "accounts": "alice",
        "status": "已停止",
        "details": [dict(d) for d in details],
    }
    view = _make_retry_workspace(tmp_path, monkeypatch, subs, details, record)
    captured: list[tuple[str, str]] = []

    def fake_batch(_record_id, _task_name, groups):
        keys = [key for items in groups.values() for key, _ in items]
        captured.extend(keys)
        return dict.fromkeys(keys, ("成功", "重试成功"))

    monkeypatch.setattr(combo, "_run_retry_batch", fake_batch)

    run = _stopped_run(record, labels=(label_a, label_b))
    units = combo.combo_retryable_units(run, subs)
    assert units == [(label_a, "alice"), (label_b, "alice")]
    assert combo.request_combo_retry(view, run, subs, units) == 2
    _wait_retry_idle(rid)

    rec = _current_record(rid)
    rows = {(d["chat"], d["account"]): d["status"] for d in rec["details"]}
    assert rows[(label_a, "alice")] == "成功"
    # 未开始单元重试后补出明细行，进度矩阵不再停在灰色
    assert rows[(label_b, "alice")] == "成功"
    assert rec["status"] == "已完成"


def test_partial_retry_keeps_stopped_status_when_unstarted_remain(
    tmp_path, monkeypatch
):
    """只重试失败项时，仍有未开始单元就不应把记录收尾成已完成。"""
    rid = "rid-partial"
    subs = [
        {"type": "签到 (run-once)", "task": "A"},
        {"type": "签到 (run-once)", "task": "B"},
    ]
    label_a, label_b = "签到 (run-once) · A", "签到 (run-once) · B"
    details = [_detail(label_a, "alice", "失败", "首次失败")]
    record = {
        "id": rid,
        "task_type": "组合任务",
        "task_name": "部分重试",
        "accounts": "alice",
        "status": "已停止",
        "details": [dict(d) for d in details],
    }
    _make_retry_workspace(tmp_path, monkeypatch, subs, details, record)
    # 进度快照保留参与账号映射，收尾判断才看得到剩下的未开始单元
    combo.save_combo_progress(
        {
            rid: {
                "id": rid,
                "record": dict(record),
                "details": [dict(d) for d in details],
                "procs": [{"account": "alice", "sub_labels": [label_a, label_b]}],
                "sub_account_sets": {label_a: ["alice"], label_b: ["alice"]},
                "combo_subs": [dict(s) for s in subs],
                "logs": [],
            }
        },
        tmp_path,
    )
    monkeypatch.setattr(
        combo,
        "_run_retry_batch",
        lambda _rid, _name, groups: dict.fromkeys(
            [key for items in groups.values() for key, _ in items],
            ("成功", "重试成功"),
        ),
    )
    view = SimpleNamespace(workdir=tmp_path)
    run = _stopped_run(record, labels=(label_a, label_b))
    failed = combo.combo_failed_units(record["details"], subs)
    assert failed == [(label_a, "alice")]
    assert combo.request_combo_retry(view, run, subs, failed) == 1
    _wait_retry_idle(rid)

    rec = _current_record(rid)
    assert rec["details"][0]["status"] == "成功"
    # label_b 仍是未开始，记录保持已停止，等待继续重试
    assert rec["status"] == "已停止"
