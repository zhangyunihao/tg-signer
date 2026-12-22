"""账户发现目录一致性回归测试。

任务子进程固定用 ``session_dir="."``（WebUI 启动目录）找 session，
身份解析 ``account_identities`` 也默认扫 ``"."``。页面若改成扫工作目录，
工作目录与启动目录不一致时就会出现「任务里有账号、账户页里是另一个文件」。
"""

from pathlib import Path

WEBUI_DIR = Path(__file__).resolve().parents[1] / "tg_signer" / "webui"


def test_session_discovery_uses_launch_dir() -> None:
    """WebUI 内所有账户发现都必须扫描启动目录，不得改用工作目录。"""
    offenders = []
    for path in sorted(WEBUI_DIR.glob("*.py")):
        for lineno, line in enumerate(
            path.read_text(encoding="utf-8").splitlines(), start=1
        ):
            if "state.workdir" in line and '.glob("*.session")' in line:
                offenders.append(f"{path.name}:{lineno}")
    assert not offenders, (
        "以下位置从工作目录枚举 *.session，会与任务子进程的 session_dir='.' 不一致："
        f"{offenders}"
    )
