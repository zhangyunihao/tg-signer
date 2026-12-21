"""进程探测与残留任务进程回收的单元测试（假的 /proc 目录树）。"""

import os
from pathlib import Path

import pytest

from tg_signer import procs


def _write_proc(
    root: Path,
    pid: int,
    args: list[str],
    ppid: int,
    state: str = "S",
) -> None:
    """在假 /proc 下写一个进程的 cmdline 与 stat。"""
    proc_dir = root / str(pid)
    proc_dir.mkdir(parents=True, exist_ok=True)
    (proc_dir / "cmdline").write_bytes(
        b"".join(arg.encode("utf-8") + b"\0" for arg in args)
    )
    (proc_dir / "stat").write_text(
        f"{pid} (python) {state} {ppid} {pid} {pid} 0 -1 4194560",
        encoding="utf-8",
    )


def test_is_task_entry_matches_only_task_runner_modules():
    assert procs.is_task_entry("/usr/bin/python -m tg_signer.task_runner -w x")
    assert procs.is_task_entry("python -m tg_signer.giveaway_runner {}")
    assert procs.is_task_entry("python -m tg_signer.combo_runner {}")
    # WebUI 自身与其它脚本不是任务子进程
    assert not procs.is_task_entry("python -m tg_signer.__main__")
    assert not procs.is_task_entry("python scripts/tg_signer.task_runner.bak")


def test_matches_workdir_supports_dash_w_and_json(tmp_path):
    workdir = tmp_path / "signer"
    raw = str(workdir)
    assert procs.matches_workdir(f"python -m tg_signer.task_runner -w {raw}", workdir)
    assert procs.matches_workdir(
        f'python -m tg_signer.giveaway_runner {{"workdir": "{raw}"}}', workdir
    )
    assert procs.matches_workdir(
        f'python -m tg_signer.giveaway_runner {{"workdir":"{raw}"}}', workdir
    )
    assert not procs.matches_workdir(
        f"python -m tg_signer.task_runner -w {raw}2", workdir
    )


def test_matches_workdir_relative_dot(tmp_path):
    assert procs.matches_workdir("python -m tg_signer.task_runner -w .", ".")
    assert procs.matches_workdir(
        'python -m tg_signer.giveaway_runner {"workdir": "."}', "."
    )
    assert not procs.matches_workdir("python -m tg_signer.task_runner -w .signer", ".")


def test_read_ppid_handles_comm_with_spaces(tmp_path):
    root = tmp_path / "proc"
    proc_dir = root / "42"
    proc_dir.mkdir(parents=True)
    (proc_dir / "stat").write_text("42 (my py) S 7 42 42 0 -1", encoding="utf-8")
    assert procs.read_ppid(42, root) == 7
    assert procs.read_state(42, root) == "S"


def test_find_orphan_task_processes_detects_detached_children(tmp_path):
    root = tmp_path / "proc"
    workdir = tmp_path / "wd"
    root.mkdir()
    _write_proc(root, 1, ["/init"], ppid=0)
    # 父进程已退出（被 init 接管）的抽奖子进程
    _write_proc(
        root,
        4242,
        ["python", "-m", "tg_signer.giveaway_runner", f'{{"workdir": "{workdir}"}}'],
        ppid=1,
    )
    # 父进程已消失的签到子进程
    _write_proc(
        root,
        4343,
        ["python", "-m", "tg_signer.task_runner", "-w", str(workdir)],
        ppid=4141,
    )
    # 父进程仍在的同类进程：属于正在运行的另一个 WebUI，不能动
    _write_proc(root, 5151, ["python", "-m", "tg_signer.task_runner"], ppid=6161)
    _write_proc(root, 6363, ["python", "-m", "tg_signer.__main__"], ppid=1)
    _write_proc(
        root,
        6161,
        ["python", "-m", "tg_signer.task_runner", "-w", str(workdir)],
        ppid=6363,
    )
    # 父进程是僵尸同属脱离
    _write_proc(
        root,
        7171,
        ["python", "-m", "tg_signer.combo_runner", f'{{"workdir": "{workdir}"}}'],
        ppid=7272,
    )
    _write_proc(
        root, 7272, ["python", "-m", "tg_signer.task_runner"], ppid=1, state="Z"
    )
    # 别的工作目录、非任务入口、自身 pid 都不算
    _write_proc(
        root,
        8181,
        ["python", "-m", "tg_signer.task_runner", "-w", str(tmp_path / "other")],
        ppid=1,
    )
    _write_proc(root, 8282, ["python", "-m", "tg_signer.__main__"], ppid=1)
    _write_proc(
        root,
        8383,
        ["python", "-m", "tg_signer.task_runner", "-w", str(workdir)],
        ppid=1,
    )

    found = procs.find_orphan_task_processes(workdir, proc_root=root, self_pid=8383)
    assert sorted(item.pid for item in found) == [4242, 4343, 7171]


def test_find_orphan_task_processes_without_proc_root(tmp_path):
    assert procs.find_orphan_task_processes(tmp_path, proc_root=tmp_path / "none") == []


def test_describe_proc_truncates_long_cmdline():
    info = procs.ProcInfo(pid=7, ppid=1, cmdline="x" * 500)
    text = procs.describe_proc(info, limit=20)
    assert text.startswith("PID 7 ")
    assert text.endswith("…")
    assert len(text) < 40


@pytest.mark.skipif(os.name == "nt", reason="需要 /proc 与文件描述符软链接")
def test_find_session_holders_ignores_self(tmp_path):
    root = tmp_path / "proc"
    root.mkdir()
    session = tmp_path / "acc.session"
    session.write_bytes(b"")
    _write_proc(root, 1234, ["python", "-m", "tg_signer.task_runner"], ppid=1)
    fd_dir = root / "1234" / "fd"
    fd_dir.mkdir()
    os.symlink(session, fd_dir / "7")
    _write_proc(root, 5678, ["python", "-m", "tg_signer.__main__"], ppid=1)
    self_fd_dir = root / "5678" / "fd"
    self_fd_dir.mkdir()
    os.symlink(session, self_fd_dir / "9")

    holders = procs.find_session_holders(session, proc_root=root, self_pid=5678)
    assert [item.pid for item in holders] == [1234]


@pytest.mark.skipif(os.name != "nt", reason="Windows 由 Job Object 保证子进程退出")
def test_reap_orphan_task_processes_is_noop_without_proc(tmp_path):
    assert procs.reap_orphan_task_processes(tmp_path) == []


@pytest.mark.skipif(os.name != "nt", reason="prctl 仅 Linux 可用")
def test_install_parent_death_signal_is_noop_outside_linux():
    assert procs.install_parent_death_signal() is False
