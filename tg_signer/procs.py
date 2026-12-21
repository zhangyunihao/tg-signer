"""进程探测：谁在占用 session 文件、有没有上次没退出的任务子进程。

Telegram session 是 sqlite 文件，同一账号被多个进程同时写入时会报
``database is locked``。报错时日志只写「被其他任务占用」无法判断占用者是谁，
这里通过 ``/proc`` 找到真正持着该文件的进程（PID + 命令行）用于日志输出。

另一类问题是残留进程：WebUI 拉起的任务子进程（``task_runner`` /
``giveaway_runner`` / ``combo_runner``）在主进程退出（崩溃、关终端、系统杀
后台）后仍会继续运行，继续扫描 Telegram 并长期占着 session 文件——界面上
已经没有任务了，却一直报「被占用」。启动时用 :func:`reap_orphan_task_processes`
把这些与主进程脱离的任务进程结束掉。

只在 Linux（含 Termux/Android）可用：Windows 的子进程由 Job Object 随主进程
一起结束（见 ``webui/common.py::_assign_to_job``），这里的探测与回收统一返回空。
"""

from __future__ import annotations

import logging
import os
import signal
import sys
import time
from pathlib import Path
from typing import Iterable, List, NamedTuple, Optional

logger = logging.getLogger(__name__)

# 默认的进程信息目录；测试可传入假的目录树
PROC_ROOT = Path("/proc")

# WebUI 拉起的任务子进程入口（``python -m <模块>``）。这些进程与主进程脱离后
# 无人管理，需要回收；WebUI 自身（``tg_signer.__main__``）不在其中。
TASK_ENTRY_MODULES = (
    "tg_signer.task_runner",
    "tg_signer.giveaway_runner",
    "tg_signer.combo_runner",
)

# 回收残留进程：先 SIGTERM 等待，再 SIGKILL 等待（秒）
TERMINATE_GRACE_SECONDS = 3.0
KILL_GRACE_SECONDS = 2.0

# 日志里命令行最多保留的字符数，避免超长 JSON 参数刷屏
CMD_LINE_DISPLAY_LIMIT = 120


class ProcInfo(NamedTuple):
    """一个进程的最小描述：pid、父进程 pid、命令行。"""

    pid: int
    ppid: int
    cmdline: str


def _proc_root(proc_root: Optional[Path]) -> Optional[Path]:
    """可用的 /proc 目录；Windows 或不存在时返回 None。"""
    root = PROC_ROOT if proc_root is None else Path(proc_root)
    try:
        return root if root.is_dir() else None
    except OSError:
        return None


def _iter_pids(proc_root: Path) -> Iterable[int]:
    try:
        names = os.listdir(proc_root)
    except OSError:
        return
    for name in names:
        if name.isdigit():
            yield int(name)


def read_cmdline(pid: int, proc_root: Optional[Path] = None) -> str:
    """读取进程命令行（``/proc/<pid>/cmdline``），读不到返回空串。"""
    root = _proc_root(proc_root)
    if root is None:
        return ""
    try:
        raw = (root / str(pid) / "cmdline").read_bytes()
    except OSError:
        return ""
    return raw.replace(b"\0", b" ").decode("utf-8", "replace").strip()


def _read_stat_tail(pid: int, proc_root: Path) -> List[str]:
    """读取 ``/proc/<pid>/stat`` 中 ``comm`` 之后的字段。

    ``comm``（进程名）可能自带空格与括号，因此取最后一个 ``)`` 之后的部分：
    返回列表首项为状态码，第 2 项为父进程 pid。
    """
    try:
        raw = (proc_root / str(pid) / "stat").read_text("utf-8", "replace")
    except OSError:
        return []
    _, _, tail = raw.rpartition(")")
    return tail.split()


def read_ppid(pid: int, proc_root: Optional[Path] = None) -> int:
    """读取父进程 pid（读不到返回 0）。"""
    root = _proc_root(proc_root)
    if root is None:
        return 0
    tail = _read_stat_tail(pid, root)
    if len(tail) < 2:
        return 0
    try:
        return int(tail[1])
    except ValueError:
        return 0


def read_state(pid: int, proc_root: Optional[Path] = None) -> str:
    """读取进程状态码（R/S/Z 等，读不到返回空串）。"""
    root = _proc_root(proc_root)
    if root is None:
        return ""
    tail = _read_stat_tail(pid, root)
    return tail[0] if tail else ""


def is_task_entry(cmdline: str) -> bool:
    """命令行是否为 WebUI 拉起的任务子进程入口。"""
    tokens = cmdline.split()
    return any(module in tokens for module in TASK_ENTRY_MODULES)


def matches_workdir(cmdline: str, workdir) -> bool:
    """命令行是否属于指定工作目录的任务进程。

    任务子进程有两种传参方式：``task_runner`` 用 ``-w <workdir>``，
    抽奖/组合进程把 ``"workdir": "<workdir>"`` 放在 JSON 参数里。
    """
    raw = str(workdir or "").strip()
    if not raw:
        return False
    tokens = cmdline.split()
    for index, token in enumerate(tokens):
        if token in ("-w", "--workdir"):
            if index + 1 < len(tokens) and tokens[index + 1] == raw:
                return True
    return f'"workdir": "{raw}"' in cmdline or f'"workdir":"{raw}"' in cmdline


def _is_orphan(ppid: int, proc_root: Path, self_pid: int) -> bool:
    """父进程已退出/已成僵尸的进程视为与主进程脱离。"""
    if ppid <= 0 or ppid == self_pid:
        return False
    if ppid == 1:
        return True
    if not (proc_root / str(ppid)).exists():
        return True
    return read_state(ppid, proc_root) == "Z"


def find_orphan_task_processes(
    workdir,
    *,
    proc_root: Optional[Path] = None,
    self_pid: Optional[int] = None,
) -> List[ProcInfo]:
    """找出该工作目录下与主进程脱离的任务子进程（不结束它们）。"""
    root = _proc_root(proc_root)
    if root is None:
        return []
    me = os.getpid() if self_pid is None else int(self_pid)
    found: List[ProcInfo] = []
    for pid in _iter_pids(root):
        if pid == me:
            continue
        cmdline = read_cmdline(pid, root)
        if not cmdline or not is_task_entry(cmdline):
            continue
        if not matches_workdir(cmdline, workdir):
            continue
        ppid = read_ppid(pid, root)
        if not _is_orphan(ppid, root, me):
            continue
        found.append(ProcInfo(pid=pid, ppid=ppid, cmdline=cmdline))
    return found


def find_session_holders(
    database,
    *,
    proc_root: Optional[Path] = None,
    self_pid: Optional[int] = None,
) -> List[ProcInfo]:
    """找出打开着该 session 文件（含 ``-wal``/``-shm``）的其它进程。"""
    root = _proc_root(proc_root)
    if root is None:
        return []
    try:
        target = str(Path(database).resolve())
    except OSError:
        return []
    names = {target, f"{target}-wal", f"{target}-shm"}
    me = os.getpid() if self_pid is None else int(self_pid)
    holders: List[ProcInfo] = []
    for pid in _iter_pids(root):
        if pid == me:
            continue
        fd_dir = root / str(pid) / "fd"
        try:
            fds = os.listdir(fd_dir)
        except OSError:
            continue
        for fd in fds:
            try:
                link = os.readlink(fd_dir / fd)
            except OSError:
                continue
            if link not in names:
                continue
            holders.append(
                ProcInfo(
                    pid=pid,
                    ppid=read_ppid(pid, root),
                    cmdline=read_cmdline(pid, root),
                )
            )
            break
    return holders


def describe_proc(info: ProcInfo, limit: int = CMD_LINE_DISPLAY_LIMIT) -> str:
    """进程的可读描述，用于日志：``PID 1234 python -m tg_signer.xxx …``。"""
    cmdline = info.cmdline or "（命令行不可读）"
    if len(cmdline) > limit:
        cmdline = f"{cmdline[:limit]}…"
    return f"PID {info.pid} {cmdline}"


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _wait_gone(pids: Iterable[int], timeout: float) -> List[int]:
    """等待进程退出，返回超时后仍存活的 pid。"""
    remaining = list(pids)
    deadline = time.monotonic() + timeout
    while remaining and time.monotonic() < deadline:
        remaining = [pid for pid in remaining if _pid_alive(pid)]
        if remaining:
            time.sleep(0.1)
    return remaining


def terminate_processes(
    pids: Iterable[int],
    *,
    grace: float = TERMINATE_GRACE_SECONDS,
    kill_grace: float = KILL_GRACE_SECONDS,
) -> List[int]:
    """先 SIGTERM、超时再 SIGKILL，返回未能结束的 pid。"""
    targets = [int(pid) for pid in pids if int(pid) > 0]
    if not targets:
        return []
    for pid in targets:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            logger.debug("发送 SIGTERM 失败: %s", pid, exc_info=True)
    remaining = _wait_gone(targets, grace)
    for pid in remaining:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            logger.debug("发送 SIGKILL 失败: %s", pid, exc_info=True)
    return _wait_gone(remaining, kill_grace)


def reap_orphan_task_processes(workdir) -> List[ProcInfo]:
    """结束该工作目录下与主进程脱离的任务子进程，返回被结束的进程。"""
    orphans = find_orphan_task_processes(workdir)
    if not orphans:
        return []
    for info in orphans:
        logger.warning("结束上次未退出的任务进程：%s", describe_proc(info))
    left = terminate_processes(info.pid for info in orphans)
    if left:
        logger.warning("残留任务进程未能结束：%s", ", ".join(map(str, left)))
    return [info for info in orphans if info.pid not in set(left)]


# Linux 内核 prctl 选项：父进程退出时给自己发信号
_PR_SET_PDEATHSIG = 1


def install_parent_death_signal(sig: int = signal.SIGTERM) -> bool:
    """让任务子进程随主进程退出（Linux；其它平台返回 False）。

    WebUI 崩溃、关终端、被系统杀后台时，子进程原本会继续跑并长期占着
    session 文件，界面上一没有任务就报「被占用」。这里由子进程向内核登记：
    父进程一退出就收到 SIGTERM，从源头上避免残留。
    """
    if not sys.platform.startswith("linux"):
        return False
    try:
        import ctypes

        # CDLL(None) 取主程序已加载的 libc 符号，Android/Termux 上同样可用
        ctypes.CDLL(None).prctl(_PR_SET_PDEATHSIG, int(sig), 0, 0, 0)
    except Exception:
        logger.debug("登记父进程退出信号失败", exc_info=True)
        return False
    return True
