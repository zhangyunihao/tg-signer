"""组合任务子进程入口：按配置顺序逐个执行子任务。

用法（由 WebUI 的组合任务启动，每账号一个进程）:

    python -m tg_signer.combo_runner '<json spec>'

spec 格式::

    {"subs": [{"label": "签到 (run-once) · 任务A", "args": ["-w", ..., "run-once", "任务A"]},
              {"label": "自动抽奖 (giveaway run) · 1", "module": "tg_signer.giveaway_runner",
               "spec": {"account": "...", ...}}, ...]}

带 ``args`` 的子任务通过 CLI 入口执行；带 ``module`` 的子任务以
``python -m <module> '<json spec>'`` 方式执行（自动抽奖/批量退频道等
无 CLI 的任务类型）。子任务按列表顺序串行执行；任一子任务退出码非 0
时整体退出码为 1。stdout/stderr 直接透传给父进程，由 WebUI 解析
「>>> 子任务开始/结束」标记行生成明细进度。

spec 可带可选的 ``start_at``（``YYYY-MM-DD HH:MM:SS``）：进程先等待到该
时间，再探测 TG 网络；不通则按 ``network_retry_seconds``（默认 1800 秒）
间隔重试，最多 ``network_max_retries`` 次（默认 3 次），仍不通则退出码 3
（视为本次组合任务失败）。

运行中任一子任务失败（含超时强杀的退出码 124）后立即探测 TG 网络：
探测不通视为网络故障，按 ``network_retry_seconds``（缺省 300 秒、最多
``network_max_retries`` 次、缺省 3 次）等待网络恢复，恢复后补跑该子任务
（每条最多补跑 ``NETWORK_SUB_MAX_RETRIES`` 次，防止网络抖动下无限重跑）；
等待恢复失败则当前子任务按实际退出码补打结束行、剩余子任务标记为跳过
（补打开始/结束行、退出码 4）并整体退出码 3。探测到网络正常时判定为
子任务自身失败，照常继续下一条。退出码 4（网络未完成）不探测网络，
一律按网络故障退避补跑未完成部分。

补跑期间只输出普通日志行，不重复打「>>> 子任务开始/结束」标记行——
WebUI 明细进度与失败项重试都按标记行做下标映射，重复标记会打乱映射。
抽奖子任务的补跑会按子进程输出的「[频道完成]」标记收窄监控对象，只重跑
本轮未完成的频道/群组，已成功的不再重复扫描。
"""

import json
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime

from tg_signer import NET_UNFINISHED_EXIT_CODE

# 开始时间到达后若 TG 网络不通：默认每 30 分钟重试一次，最多重试 3 次；
# 可通过 spec 的 network_retry_seconds / network_max_retries 覆盖
NETWORK_RETRY_INTERVAL = 30 * 60
NETWORK_MAX_RETRIES = 3
NETWORK_PROBE_TIMEOUT = 8.0
# 运行中子任务失败后立即探测网络，网络不通则退避等待恢复再补跑该子任务；
# 每条子任务最多补跑该次数，防止网络抖动下对同一条子任务无限重跑
NETWORK_SUB_MAX_RETRIES = 2
# 运行中网络不通时的退避间隔与最大重试次数（区别于开跑前的 30 分钟重试）；
# 同样可被 spec 的 network_retry_seconds / network_max_retries 覆盖
NETWORK_BACKOFF_INTERVAL = 5 * 60
NETWORK_BACKOFF_MAX_RETRIES = 3
# 等待开始时间期间输出剩余时间的间隔（秒）
_WAIT_LOG_INTERVAL = 600

# 抽奖子进程的单频道结果标记（与 webui.combo.parse_giveaway_chat_marker 一致）：
# 「[频道完成] [3/5] 频道名」/「[频道失败] [3/5] 频道名」
_CHAT_MARKER_RE = re.compile(r"\[频道(完成|失败)\]\s*\[(\d+)/(\d+)\]\s*(.*)$")

_START_AT_FORMATS = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M")


def _parse_start_at(value) -> datetime | None:
    """解析可选的计划开始时间（完整日期时间）；空值返回 None。"""
    text = str(value or "").strip()
    if not text:
        return None
    for fmt in _START_AT_FORMATS:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _parse_retry_settings(
    spec: dict,
    default_interval: int = NETWORK_RETRY_INTERVAL,
    default_retries: int = NETWORK_MAX_RETRIES,
) -> tuple[int, int]:
    """读取网络重试间隔（秒）与次数；缺失或非法时用默认值，负值归零。

    默认值可传入（运行中网络退避用更短的间隔），spec 显式配置始终优先。
    """
    try:
        interval = int(spec.get("network_retry_seconds"))
    except (TypeError, ValueError):
        interval = default_interval
    try:
        retries = int(spec.get("network_max_retries"))
    except (TypeError, ValueError):
        retries = default_retries
    return max(1, interval), max(0, retries)


def _fmt_remaining(seconds: float) -> str:
    total = int(max(0, seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}小时{minutes}分钟"
    if minutes:
        return f"{minutes}分钟"
    return f"{secs}秒"


def _wait_until_start(start_at: datetime) -> None:
    """阻塞等待到计划开始时间，期间每 10 分钟输出一次剩余时间。"""
    print(f">>> 等待开始时间 {start_at:%Y-%m-%d %H:%M:%S}", flush=True)
    last_log = time.monotonic()
    while True:
        remaining = (start_at - datetime.now()).total_seconds()
        if remaining <= 0:
            return
        if time.monotonic() - last_log >= _WAIT_LOG_INTERVAL:
            print(f">>> 距开始时间还有 {_fmt_remaining(remaining)}", flush=True)
            last_log = time.monotonic()
        time.sleep(min(remaining, 60))


def _check_telegram_network() -> tuple[bool, str]:
    """通过当前代理配置探测 Telegram DC 是否可连接。"""
    from tg_signer.netcheck import check_telegram_connectivity

    return check_telegram_connectivity(NETWORK_PROBE_TIMEOUT)


def _fmt_interval(seconds: int) -> str:
    """把重试间隔格式化为「N 分钟」或「N 秒」。"""
    if seconds % 60 == 0:
        return f"{seconds // 60} 分钟"
    return f"{seconds} 秒"


def _wait_for_network(interval: int, max_retries: int) -> bool:
    """探测 TG 网络是否可用（开跑前与运行中退避共用）；不通则按 interval 秒重试，最多 max_retries 次。"""
    ok, detail = _check_telegram_network()
    retry = 0
    while not ok and retry < max_retries:
        retry += 1
        print(
            f">>> TG 网络不通（{detail}），{_fmt_interval(interval)}后"
            f"第 {retry}/{max_retries} 次重试",
            flush=True,
        )
        time.sleep(interval)
        ok, detail = _check_telegram_network()
    if not ok:
        print(
            f">>> TG 网络连续 {max_retries + 1} 次不通（{detail}），放弃执行",
            flush=True,
        )
        return False
    print(f">>> TG 网络正常（{detail}）", flush=True)
    return True


def _terminate(proc: subprocess.Popen) -> None:
    """超时后强杀子进程及其进程树。"""
    try:
        if os.name == "nt":
            subprocess.call(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        else:
            proc.kill()
    except OSError:
        proc.kill()


def _run_with_timeout(
    cmd: list[str], timeout: int | None = None, capture: list[str] | None = None
) -> int:
    """运行子进程并等待退出；timeout（秒）为空/<=0 时不限时长。

    超时强杀整个进程树（子任务进程及其子进程），返回 124 作为超时退出码。
    子进程输出逐行转写到当前 stdout（保持 WebUI 实时日志），同时追加到
    capture（若提供），供补跑时按「[频道完成]」标记收窄未完成对象。
    """
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )

    def _pump() -> None:
        stream = proc.stdout
        if stream is None:
            return
        try:
            for raw in stream:
                line = raw.rstrip("\r\n")
                if capture is not None:
                    capture.append(line)
                print(line, flush=True)
        except (OSError, ValueError):
            pass

    reader = threading.Thread(target=_pump, daemon=True)
    reader.start()
    try:
        if timeout and timeout > 0:
            return proc.wait(timeout=timeout)
        return proc.wait()
    except subprocess.TimeoutExpired:
        _terminate(proc)
        proc.wait()
        return 124
    finally:
        reader.join(timeout=5)


def _sub_label(sub: dict) -> str:
    """子任务展示标签：优先 label，退回拼接后的 args。"""
    return str(sub.get("label") or " ".join(sub.get("args") or []))


def _print_skipped_subs(subs: list[dict], start_index: int, total: int) -> None:
    """为未执行的子任务补打「开始/结束」标记行，保证 WebUI 明细不残留「进行中」。"""
    for j in range(start_index, total + 1):
        print(f">>> 子任务开始 [{j}/{total}]: {_sub_label(subs[j - 1])}", flush=True)
        print("    网络不可用，跳过该子任务", flush=True)
        print(
            f">>> 子任务结束 [{j}/{total}] 退出码 {NET_UNFINISHED_EXIT_CODE}",
            flush=True,
        )


def _build_sub_cmd(sub: dict) -> list[str]:
    """按子任务类型构造子进程命令：module 型走 python -m，其余走 task_runner。"""
    if sub.get("module"):
        return [
            sys.executable,
            "-m",
            str(sub["module"]),
            json.dumps(sub.get("spec") or {}, ensure_ascii=False),
        ]
    return [sys.executable, "-m", "tg_signer.task_runner"] + list(sub.get("args") or [])


def _sub_timeout(sub: dict) -> int | None:
    """子任务可选超时（秒）：仅对配置了 timeout 的子任务生效（如自动抽奖）。

    超时强杀并记为失败（退出码 124），后续子任务继续执行；未配置/非法返回 None。
    """
    raw = sub.get("timeout")
    try:
        timeout = int(raw) if raw else None
    except (TypeError, ValueError):
        return None
    return timeout if timeout and timeout > 0 else None


def _unfinished_giveaway_chats(sub: dict, lines: list[str]) -> list[str]:
    """抽奖子任务中本轮未完成的监控对象（没有「[频道完成]」标记的对象）。"""
    if str(sub.get("module") or "") != "tg_signer.giveaway_runner":
        return []
    chats = [
        str(c).strip()
        for c in ((sub.get("spec") or {}).get("chats") or [])
        if str(c).strip()
    ]
    if not chats:
        return []
    done: set[str] = set()
    for line in lines:
        match = _CHAT_MARKER_RE.search(line)
        if match and match.group(1) == "完成":
            done.add(match.group(4).strip())
    return [c for c in chats if c not in done]


def _narrow_to_chats(sub: dict, chats: list[str]) -> dict:
    """把抽奖子任务 spec 收窄到指定监控对象；其他类型子任务原样返回。"""
    spec = dict(sub.get("spec") or {})
    spec["chats"] = list(chats)
    return {**sub, "spec": spec}


def _narrow_retry_sub(sub: dict, pos: str, lines: list[str]) -> dict:
    """补跑前把抽奖子任务收窄到未完成的监控对象。

    返回原子任务表示没有可收窄的空间（全部未完成、非抽奖类型或没有标记）。
    """
    unfinished = _unfinished_giveaway_chats(sub, lines)
    total = len((sub.get("spec") or {}).get("chats") or [])
    if not unfinished or not total or len(unfinished) >= total:
        return sub
    print(
        f">>> 补跑仅重试未完成的 {len(unfinished)}/{total} 个监控对象："
        + "、".join(unfinished),
        flush=True,
    )
    return _narrow_to_chats(sub, unfinished)


def _run_sub(sub: dict, pos: str, capture: list[str] | None = None) -> int:
    """执行单个子任务并返回退出码；超时强杀返回 124。pos 为 [i/total] 展示串。"""
    timeout = _sub_timeout(sub)
    if timeout:
        print(f"    子任务超时限制：{timeout} 秒", flush=True)
    code = _run_with_timeout(_build_sub_cmd(sub), timeout, capture)
    if code == 124:
        print(f">>> 子任务超时 {pos} 已达 {timeout} 秒强制退出", flush=True)
    return code


def main() -> None:
    # 主进程退出时本进程一起退出，避免残留进程（连同它拉起的子任务）继续
    # 扫描并占着 session 文件
    from tg_signer.procs import install_parent_death_signal

    install_parent_death_signal()

    # 子进程输出改由本进程逐行转写，stdout 必须是 UTF-8，否则中文/表情在
    # WebUI 侧解码为乱码（Windows 管道默认 GBK）
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    if len(sys.argv) < 2:
        print("缺少组合任务参数", flush=True)
        raise SystemExit(2)
    try:
        spec = json.loads(sys.argv[1])
    except json.JSONDecodeError as exc:
        print(f"组合任务参数解析失败: {exc}", flush=True)
        raise SystemExit(2)
    raw_start_at = spec.get("start_at")
    start_at = _parse_start_at(raw_start_at)
    if raw_start_at and start_at is None:
        print(f"开始时间格式无效: {raw_start_at}", flush=True)
        raise SystemExit(2)
    if start_at is not None:
        _wait_until_start(start_at)
        interval, retries = _parse_retry_settings(spec)
        if not _wait_for_network(interval, retries):
            raise SystemExit(3)
        print(">>> 开始执行子任务", flush=True)
    subs = spec.get("subs") or []
    total = len(subs)
    codes: list[int] = []
    for i, sub in enumerate(subs, 1):
        pos = f"[{i}/{total}]"
        label = _sub_label(sub)
        print(f">>> 子任务开始 {pos}: {label}", flush=True)
        current = sub
        lines: list[str] = []
        code = _run_sub(current, pos, capture=lines)
        # 任意失败（含 124 超时强杀）立即探测网络：不通视为网络故障，
        # 退避等待恢复后补跑该子任务；网络正常则判定为子任务自身失败。
        # 退出码 4 是子任务自己判定的「网络未完成」，不再探测（链路可能在
        # 收尾时短暂恢复，探测会把它误判成任务自身失败、不给补跑机会）。
        # 补跑只输出普通日志行、不重复打开始/结束标记行，保证 WebUI 明细
        # 进度与失败项重试的下标映射不被打乱
        net_retries = 0
        while code != 0:
            if code == NET_UNFINISHED_EXIT_CODE:
                print(
                    f">>> 子任务 {pos} 网络未完成（退出码 {code}），"
                    "按网络故障处理，等待恢复后补跑未完成部分",
                    flush=True,
                )
            else:
                ok, detail = _check_telegram_network()
                if ok:
                    print(
                        f">>> 网络正常（{detail}），判定为子任务自身失败"
                        f"（退出码 {code}）",
                        flush=True,
                    )
                    break
                print(f">>> 子任务 {pos} 失败且网络不可用（{detail}）", flush=True)
            if net_retries >= NETWORK_SUB_MAX_RETRIES:
                print(
                    f">>> 已补跑 {net_retries} 次仍失败，放弃补跑该子任务",
                    flush=True,
                )
                break
            interval, retries = _parse_retry_settings(
                spec, NETWORK_BACKOFF_INTERVAL, NETWORK_BACKOFF_MAX_RETRIES
            )
            print(
                f">>> 等待网络恢复（{_fmt_interval(interval)}，最多 {retries} 次探测）",
                flush=True,
            )
            if not _wait_for_network(interval, retries):
                print(f">>> 子任务结束 {pos} 退出码 {code}", flush=True)
                print(f">>> 网络仍不可用，跳过剩余 {total - i} 个子任务", flush=True)
                _print_skipped_subs(subs, i + 1, total)
                raise SystemExit(3)
            net_retries += 1
            print(
                f">>> 网络已恢复，补跑该子任务"
                f"（第 {net_retries}/{NETWORK_SUB_MAX_RETRIES} 次）",
                flush=True,
            )
            # 补跑只重试本轮未完成部分：按「[频道完成]」标记收窄抽奖任务的
            # 监控对象，已成功的频道不再重复扫描
            current = _narrow_retry_sub(current, pos, lines)
            lines = []
            code = _run_sub(current, pos, capture=lines)
        codes.append(code)
        # 多账号错峰延迟只对首个子任务生效，避免后续串行子任务重复等待
        if i == 1:
            os.environ.pop("TG_SIGNER_START_DELAY", None)
        print(f">>> 子任务结束 {pos} 退出码 {code}", flush=True)
    raise SystemExit(0 if all(c == 0 for c in codes) else 1)


if __name__ == "__main__":
    main()
