from tg_signer.webui.task_history import today_sign_progress


def _record(
    *,
    task_type: str = "签到 (run-once)",
    start_time: str = "2026-12-06 09:00:00",
    accounts: list[str] | None = None,
    statuses: list[str] | None = None,
) -> dict:
    details = [
        {"account": "a", "chat": str(i), "status": s}
        for i, s in enumerate(statuses or [])
    ]
    return {
        "task_type": task_type,
        "start_time": start_time,
        "accounts": ", ".join(accounts or []),
        "details": details,
    }


def test_today_sign_progress_empty_history() -> None:
    assert today_sign_progress([], today="2026-12-06") == (0, 0)


def test_today_sign_progress_counts_accounts_and_successes() -> None:
    items = [
        _record(
            accounts=["a", "b", "c", "d", "e"],
            statuses=["成功"] * 150,
        ),
    ]
    assert today_sign_progress(items, today="2026-12-06") == (5, 150)


def test_today_sign_progress_dedupes_accounts_across_retries() -> None:
    items = [
        _record(accounts=["a", "b"], statuses=["成功", "失败"]),
        _record(
            task_type="签到 (失败重试)",
            accounts=["b", "c"],
            statuses=["成功"],
        ),
    ]
    assert today_sign_progress(items, today="2026-12-06") == (3, 2)


def test_today_sign_progress_ignores_other_days_and_combo_records() -> None:
    items = [
        _record(
            start_time="2026-12-05 23:59:59",
            accounts=["old"],
            statuses=["成功"] * 200,
        ),
        _record(
            task_type="组合任务",
            accounts=["combo"],
            statuses=["成功"] * 200,
        ),
        _record(task_type="签到 (run 定时)", accounts=["a"], statuses=["成功"]),
    ]
    assert today_sign_progress(items, today="2026-12-06") == (1, 1)


def test_today_sign_progress_treats_missing_details_as_zero() -> None:
    items = [
        {
            "task_type": "签到 (run-once)",
            "start_time": "2026-12-06 10:00:00",
            "accounts": "a, b",
            "status": "运行中",
        }
    ]
    assert today_sign_progress(items, today="2026-12-06") == (2, 0)
