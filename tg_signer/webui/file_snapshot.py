"""JSON 文件的内存快照与变更订阅。

频道统计、退频道任务等文件过去由界面每 3 秒在事件循环上 ``stat`` + 读盘。
改为：

- 单个后台守护线程按固定间隔只做 ``stat``（不读盘），文件指纹变化时才解析；
- 解析结果保存在内存快照里，UI 读取是纯内存操作；
- 内容变化通过 ``store_runtime`` 的订阅机制通知页面（回调在事件循环线程）；
- 本地写入后调用 :func:`set` 立即更新快照并通知，不必等下一轮检查。

``loader`` 返回 ``None`` 视为读取失败（如文件损坏），保留上一份快照。
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

from tg_signer.webui.store import runtime as store_runtime

logger = logging.getLogger(__name__)

# 文件指纹检查间隔：只 stat，命中变化才读盘解析
CHECK_INTERVAL_SEC = 1.5
DOMAIN_PREFIX = "file:"

_UNSET = object()

_lock = threading.RLock()
_entries: Dict[str, "_Entry"] = {}
_thread: Optional[threading.Thread] = None


class _Entry:
    __slots__ = ("path", "loader", "value", "fingerprint", "mtime")

    def __init__(self, path: Path, loader: Callable[[], Any], value: Any) -> None:
        self.path = path
        self.loader = loader
        self.value = value
        self.fingerprint: Optional[Tuple[int, int]] = None
        self.mtime = 0.0


def _stat(path: Path) -> Tuple[Optional[Tuple[int, int]], float]:
    try:
        st = path.stat()
    except OSError:
        return None, 0.0
    return (st.st_mtime_ns, st.st_size), st.st_mtime


def _domain(name: str) -> str:
    return DOMAIN_PREFIX + name


def register(
    name: str,
    path,
    loader: Callable[[], Any],
    *,
    initial: Any = _UNSET,
) -> Any:
    """登记快照；同一路径重复登记只更新 loader，不丢已有数据。

    ``initial`` 用于页面构建时已经把数据读进内存的场景：直接作为首份快照，
    避免后台线程再读一遍。返回当前快照值。
    """
    global _thread
    target = Path(path)
    seeded = initial is not _UNSET
    with _lock:
        previous = _entries.get(name)
        if previous is not None and previous.path == target:
            previous.loader = loader
            if seeded:
                previous.value = initial
                previous.fingerprint, previous.mtime = _stat(target)
            value = previous.value
        else:
            entry = _Entry(target, loader, None if not seeded else initial)
            if seeded:
                entry.fingerprint, entry.mtime = _stat(target)
            _entries[name] = entry
            value = entry.value
    if _thread is None:
        _start_thread()
    return value


def get(name: str, default: Any = None) -> Any:
    """读取内存快照；未登记或尚未加载时返回 ``default``。"""
    with _lock:
        entry = _entries.get(name)
        return default if entry is None else entry.value


def mtime(name: str) -> float:
    """快照对应文件的最后修改时间（秒）；未知时为 0。"""
    with _lock:
        entry = _entries.get(name)
        return 0.0 if entry is None else entry.mtime


def set(name: str, value: Any) -> None:
    """本地写入后更新快照并通知订阅者。"""
    with _lock:
        entry = _entries.get(name)
        if entry is None:
            return
        entry.value = value
        entry.fingerprint, entry.mtime = _stat(entry.path)
    store_runtime.notify(_domain(name))


def subscribe(name: str, callback: Callable[[], None]) -> Callable[[], None]:
    return store_runtime.subscribe(_domain(name), callback)


def _check() -> None:
    with _lock:
        entries = list(_entries.items())
    for name, entry in entries:
        fingerprint, mtime = _stat(entry.path)
        with _lock:
            current = _entries.get(name)
            if current is not entry or fingerprint == entry.fingerprint:
                continue
        try:
            value = entry.loader()
        except Exception:  # noqa: BLE001 - 单个文件解析失败不影响其余快照
            logger.debug("刷新文件快照失败: %s", name, exc_info=True)
            continue
        if value is None:
            # 读取失败：保留上一份可用数据，只推进指纹避免每轮重复读
            with _lock:
                if _entries.get(name) is entry:
                    entry.fingerprint, entry.mtime = fingerprint, mtime
            continue
        with _lock:
            if _entries.get(name) is not entry:
                continue
            changed = value != entry.value
            entry.value = value
            entry.fingerprint, entry.mtime = fingerprint, mtime
        if changed:
            store_runtime.notify(_domain(name))


def _watch() -> None:
    while True:
        time.sleep(CHECK_INTERVAL_SEC)
        try:
            _check()
        except Exception:  # noqa: BLE001 - 守护线程不能因单轮异常退出
            logger.debug("文件快照轮询异常", exc_info=True)


def _start_thread() -> None:
    global _thread
    thread = threading.Thread(target=_watch, name="tgs-file-snapshot", daemon=True)
    _thread = thread
    thread.start()
