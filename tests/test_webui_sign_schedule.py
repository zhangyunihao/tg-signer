"""每日定时签到：到点判定、下次时间文案与启动账号解析。"""

from datetime import datetime

from tg_signer.webui import sign_schedule as ss
from tg_signer.webui import task_panel as tp
from tg_signer.webui.common import state


def test_parse_hhmm_accepts_valid_values() -> None:
    assert ss.parse_hhmm("06:30") == (6, 30)
    assert ss.parse_hhmm("6:5") == (6, 5)
    assert ss.parse_hhmm("00:00") == (0, 0)
    assert ss.parse_hhmm("23:59") == (23, 59)


def test_parse_hhmm_rejects_invalid_values() -> None:
    assert ss.parse_hhmm(None) is None
    assert ss.parse_hhmm("") is None
    assert ss.parse_hhmm("0630") is None
    assert ss.parse_hhmm("aa:bb") is None
    assert ss.parse_hhmm("24:00") is None
    assert ss.parse_hhmm("06:60") is None


def test_due_now_requires_enabled_and_time_reached() -> None:
    cfg = {"enabled": True, "time": "06:30"}
    assert not ss.due_now(cfg, datetime(2026, 12, 16, 6, 29))
    assert ss.due_now(cfg, datetime(2026, 12, 16, 6, 30))
    assert not ss.due_now({**cfg, "enabled": False}, datetime(2026, 12, 16, 7, 0))
    assert not ss.due_now(
        {**cfg, "last_run_date": "2026-12-16"}, datetime(2026, 12, 16, 7, 0)
    )


def test_due_now_catches_up_after_missed_time() -> None:
    cfg = {"enabled": True, "time": "06:30"}
    assert ss.due_now(cfg, datetime(2026, 12, 16, 22, 0))
    # 昨天执行过不影响今天
    assert ss.due_now(
        {**cfg, "last_run_date": "2026-12-15"}, datetime(2026, 12, 16, 22, 0)
    )


def test_next_run_at_rolls_to_tomorrow() -> None:
    cfg = {"enabled": True, "time": "06:30"}
    assert ss.next_run_at(cfg, datetime(2026, 12, 16, 5, 0)) == datetime(
        2026, 12, 16, 6, 30
    )
    assert ss.next_run_at(cfg, datetime(2026, 12, 16, 7, 0)) == datetime(
        2026, 12, 17, 6, 30
    )
    # 今日已执行：即使未到点也排到明天
    ran = {**cfg, "last_run_date": "2026-12-16"}
    assert ss.next_run_at(ran, datetime(2026, 12, 16, 5, 0)) == datetime(
        2026, 12, 17, 6, 30
    )
    assert ss.next_run_at({"time": "bad"}, datetime(2026, 12, 16, 5, 0)) is None


def test_describe_next_run_states() -> None:
    now = datetime(2026, 12, 16, 6, 31)
    assert ss.describe_next_run({"enabled": False}, now) == "未启用"
    assert ss.describe_next_run({"enabled": True, "time": "06:30"}, now) == "今日待执行"
    assert (
        ss.describe_next_run(
            {"enabled": True, "time": "06:30", "last_run_date": "2026-12-16"}, now
        )
        == "12-17 06:30"
    )
    assert ss.describe_next_run({"enabled": True, "time": "bad"}, now) == "执行时间无效"


def test_schedule_roundtrip_and_update_keeps_last_run(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(state, "workdir", tmp_path)
    assert ss.load_sign_schedule() == {}
    ss.save_sign_schedule({"enabled": True, "time": "06:30", "task": "demo"})
    assert ss.load_sign_schedule()["task"] == "demo"
    ss.update_sign_schedule(
        last_run_date="2026-12-16", last_run_at="2026-12-16 06:30:00"
    )
    cfg = ss.load_sign_schedule()
    assert cfg["task"] == "demo"
    assert cfg["last_run_date"] == "2026-12-16"
    assert cfg["last_run_at"] == "2026-12-16 06:30:00"


def test_load_sign_schedule_tolerates_corrupt_or_non_dict(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(state, "workdir", tmp_path)
    path = tmp_path / ss.SIGN_SCHEDULE_FILE
    path.write_text("{not json", encoding="utf-8")
    assert ss.load_sign_schedule() == {}
    path.write_text("[]", encoding="utf-8")
    assert ss.load_sign_schedule() == {}


def _capture_launch(monkeypatch, available: list[str], bound: dict | None):
    captured: dict = {}

    def fake_launch(self, task_type, task_name, accounts, **kwargs):
        captured.update(task_type=task_type, task_name=task_name, accounts=accounts)
        return True

    monkeypatch.setattr(
        tp.TaskRunnerBlock, "_get_account_names", lambda self: available
    )
    monkeypatch.setattr(tp.TaskRunnerBlock, "_launch", fake_launch)
    monkeypatch.setattr(tp, "load_task_accounts", lambda: bound or {})
    return captured


def test_launch_daily_sign_uses_selected_accounts(monkeypatch) -> None:
    captured = _capture_launch(monkeypatch, ["a", "b", "c"], {})
    cfg = {"enabled": True, "time": "06:30", "task": "demo", "accounts": ["c", "x"]}
    assert tp.TaskRunnerBlock.launch_daily_sign(cfg) is True
    assert captured["task_type"] == "签到 (run-once)"
    assert captured["task_name"] == "demo"
    # 不存在的账号被过滤，顺序按账号管理顺序
    assert captured["accounts"] == ["c"]


def test_launch_daily_sign_falls_back_to_binding_then_all(monkeypatch) -> None:
    captured = _capture_launch(
        monkeypatch, ["a", "b", "c"], {"签到 (run-once)|demo": ["b"]}
    )
    cfg = {"enabled": True, "time": "06:30", "task": "demo", "accounts": []}
    assert tp.TaskRunnerBlock.launch_daily_sign(cfg) is True
    assert captured["accounts"] == ["b"]

    captured = _capture_launch(monkeypatch, ["a", "b", "c"], {})
    assert tp.TaskRunnerBlock.launch_daily_sign(cfg) is True
    assert captured["accounts"] == ["a", "b", "c"]


def test_launch_daily_sign_requires_task(monkeypatch) -> None:
    captured = _capture_launch(monkeypatch, ["a"], {})
    assert (
        tp.TaskRunnerBlock.launch_daily_sign({"enabled": True, "time": "06:30"})
        is False
    )
    assert captured == {}
