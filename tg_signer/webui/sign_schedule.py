"""每日定时签到：配置读写与到点判定。

只做数据层：把「启用/执行时间/任务/账号/上次执行」落在工作目录的
``webui_sign_schedule.json``，并提供到点判断与下次执行时间计算。
真正的启动由 ``TaskRunnerBlock`` 的服务端调度循环完成，不依赖浏览器会话
（页面关闭、手机锁屏时到点照样执行）。
"""

import json
import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

from tg_signer.locks import file_lock
from tg_signer.utils import atomic_write_json
from tg_signer.webui.common import state
from tg_signer.webui.data import get_workdir

logger = logging.getLogger(__name__)

SIGN_SCHEDULE_FILE = "webui_sign_schedule.json"
# 默认定时时刻：早上 6 点
DEFAULT_SIGN_TIME = "06:30"


def sign_schedule_path() -> Path:
    return get_workdir(state.workdir) / SIGN_SCHEDULE_FILE


def load_sign_schedule() -> dict:
    path = sign_schedule_path()
    if not path.is_file():
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fp:
            data = json.load(fp)
    except (json.JSONDecodeError, OSError):
        logger.debug("读取每日定时签到配置失败", exc_info=True)
        return {}
    return data if isinstance(data, dict) else {}


def save_sign_schedule(cfg: dict) -> None:
    path = sign_schedule_path()
    with file_lock(path):
        atomic_write_json(path, cfg)


def update_sign_schedule(**fields) -> dict:
    """读-改-写（跨进程互斥）：只覆盖传入字段，保留上次执行记录。"""
    path = sign_schedule_path()
    with file_lock(path):
        cfg = load_sign_schedule()
        cfg.update(fields)
        atomic_write_json(path, cfg)
    return cfg


def parse_hhmm(value: object) -> Optional[tuple[int, int]]:
    """把 ``HH:mm`` 文本解析为 ``(时, 分)``；非法返回 None。"""
    parts = str(value or "").strip().split(":")
    if len(parts) < 2:
        return None
    try:
        hour, minute = int(parts[0]), int(parts[1])
    except ValueError:
        return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour, minute


def due_now(cfg: dict, now: Optional[datetime] = None) -> bool:
    """今天是否已到执行时刻且今日尚未执行过。

    当天错过了执行时刻（服务当时没开/任务启动失败）也会在之后补执行一次。
    """
    if not cfg.get("enabled"):
        return False
    hhmm = parse_hhmm(cfg.get("time"))
    if hhmm is None:
        return False
    now = now or datetime.now()
    if str(cfg.get("last_run_date") or "") == f"{now:%Y-%m-%d}":
        return False
    return (now.hour, now.minute) >= hhmm


def next_run_at(cfg: dict, now: Optional[datetime] = None) -> Optional[datetime]:
    hhmm = parse_hhmm(cfg.get("time"))
    if hhmm is None:
        return None
    now = now or datetime.now()
    candidate = now.replace(hour=hhmm[0], minute=hhmm[1], second=0, microsecond=0)
    if candidate <= now or str(cfg.get("last_run_date") or "") == f"{now:%Y-%m-%d}":
        candidate += timedelta(days=1)
    return candidate


def describe_next_run(cfg: dict, now: Optional[datetime] = None) -> str:
    """给界面展示的「下次执行」文案。"""
    if not cfg.get("enabled"):
        return "未启用"
    now = now or datetime.now()
    if due_now(cfg, now):
        return "今日待执行"
    nxt = next_run_at(cfg, now)
    if nxt is None:
        return "执行时间无效"
    return f"{nxt:%m-%d %H:%M}"
