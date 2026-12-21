"""自动抽奖子任务入口（组合任务用，每账号一个进程）。

用法（由 WebUI 的组合任务启动）::

    python -m tg_signer.giveaway_runner '<json spec>'

spec 为所选抽奖任务配置加上账号与工作目录::

    {"account": "账号名", "workdir": "工作目录", "task": "任务ID",
     "session_dir": ".", "chats": [...], "keywords": [...],
     "auto_scan": true, "auto_join": true, "ignore_history": true,
     "max_joins": null, "delay_min": 3, "delay_max": 10,
     "confirm_wait": 8, "win_detect": true}

中奖消息转发目标为全局设置（工作目录 webui_win_settings.json，右上角
「设置」弹窗配置，多目标列表），启动时统一读取，不随任务配置传递。

加载任务配置后运行 GiveawayEngine 至本轮扫描结束（扫描完成后任务结束），
日志输出到 stdout 并同步落盘到工作目录 logs/giveaway.log。
"""

import asyncio
import json
import logging
import sys
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

from tg_signer import NET_UNFINISHED_EXIT_CODE
from tg_signer.giveaway_core import GiveawayEngine
from tg_signer.giveaway_state import GiveawayState
from tg_signer.logger import make_task_logger

logger = logging.getLogger(__name__)

# 网络异常导致本轮扫描未完成时的退出码（来自 tg_signer 包根）：组合任务按
# 「退出码非 0 即失败」展示进度，若不区分，网络超时导致的空扫描会被当成成功子任务；
# 退频道子任务与组合任务的网络退避共用同一语义
# 部分频道扫描失败（非断网）：同样按子任务失败结束，组合任务重试时只重跑
# 这些失败频道
GIVEAWAY_CHAT_FAILED_EXIT_CODE = 5


def engine_kwargs_from_spec(spec: dict) -> Dict[str, Any]:
    """把 JSON spec 映射为 GiveawayEngine.start 的关键字参数（纯函数，便于测试）。"""
    max_joins = spec.get("max_joins")

    def _optional_range(prefix: str) -> Optional[Tuple[float, float]]:
        """限流节奏区间：两项都缺省时返回 None（沿用引擎默认值）。"""
        lo = spec.get(f"{prefix}_min")
        hi = spec.get(f"{prefix}_max")
        if lo is None and hi is None:
            return None
        return (float(lo or 0), float(hi or 0))

    def _optional_int(key: str) -> Optional[int]:
        val = spec.get(key)
        if val is None or val == "":
            return None
        return int(val)

    # 兼容单账号（组合任务）与多账号（WebUI 抽奖任务）两种 spec
    if spec.get("accounts") is not None:
        accounts = [
            str(a).strip() for a in spec.get("accounts") or [] if str(a).strip()
        ]
    else:
        accounts = [str(spec.get("account") or "")]
    return {
        "accounts": accounts,
        "chats": [str(c) for c in (spec.get("chats") or [])],
        "session_dir": Path(str(spec.get("session_dir") or ".")),
        "keywords": [str(k) for k in (spec.get("keywords") or [])],
        # 任务类型：channel=频道/群组，bot=百宝箱扫描，win=中奖扫描
        "source_type": str(spec.get("source_type") or "channel"),
        "bot_username": str(spec.get("bot_username") or ""),
        "scan_limit": spec.get("scan_limit"),
        "expired_stop_streak": _optional_int("expired_stop_streak"),
        "auto_scan": bool(spec.get("auto_scan", True)),
        "auto_join": bool(spec.get("auto_join", True)),
        "ignore_history": bool(spec.get("ignore_history", True)),
        "max_joins": (int(max_joins) if max_joins else None),
        "delay_range": tuple(
            sorted(
                (
                    float(spec.get("delay_min") or 0),
                    float(spec.get("delay_max") or 0),
                )
            )
        ),
        # 加入/解析限流保护（任务级配置，缺省沿用引擎默认值）
        "join_pace_range": _optional_range("join_pace"),
        "resolve_pace_range": _optional_range("resolve_pace"),
        "join_hourly_cap": _optional_int("join_hourly_cap"),
        "join_daily_cap": _optional_int("join_daily_cap"),
        "join_flood_buffer": _optional_int("join_flood_buffer"),
        "confirm_wait": (
            int(spec["confirm_wait"]) if spec.get("confirm_wait") is not None else 8
        ),
        "win_detect": bool(spec.get("win_detect", True)),
    }


def _event_writer(path: Optional[str]) -> Callable[[dict], None]:
    """事件通道：向 JSONL 文件追加一条记录（WebUI 父进程轮询读取）。

    未指定 events_file 时（组合任务）返回空实现，不产生额外 IO。
    """
    if not path:
        return lambda payload: None

    def _emit(payload: dict) -> None:
        try:
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(payload, ensure_ascii=False) + "\n")
        except OSError:
            pass

    return _emit


def _stats_payload(engine: GiveawayEngine) -> Dict[str, Any]:
    return {
        "joined": int(engine.joined),
        "by_account": dict(engine.joined_by_account),
        "by_chat": {k: dict(v) for k, v in engine.joined_by_account_chat.items()},
        "progress": engine.progress_text() or "",
        # 中奖消息回扫进度（与频道扫描分开显示）
        "sweep": engine.win_sweep_text or "",
    }


async def _stats_loop(engine: GiveawayEngine, emit: Callable[[dict], None]) -> None:
    """每秒回报一次运行统计，供 WebUI 实时展示进度与参与数。"""
    while engine.running:
        emit({"kind": "stats", **_stats_payload(engine)})
        await asyncio.sleep(1)


def unfinished_net_exit_code(engine: GiveawayEngine) -> int:
    """本轮扫描未完整完成时的失败退出码，否则返回 0。

    断网未完成优先按网络退出码（组合任务会做网络退避）；仅部分频道扫描失败
    时返回频道失败退出码，重试只跑失败频道。
    """
    if engine.net_interrupted:
        return NET_UNFINISHED_EXIT_CODE
    if getattr(engine, "chat_failures", None):
        return GIVEAWAY_CHAT_FAILED_EXIT_CODE
    return 0


def _chat_label_with_name(chat: str, names: Dict[str, str]) -> str:
    """失败频道展示串：有缓存名称时补成「id（名称）」，便于直接定位频道。"""
    name = str(names.get(str(chat)) or "").strip()
    return f"{chat}（{name}）" if name and name != str(chat) else str(chat)


def _attach_settings_store(workdir: str):
    """读全局设置前临时接入 WebUI Store；无库或打开失败返回 None。

    1.0.139 起 WebUI 的全局设置只写入 ``webui_state.db``，旧
    ``webui_win_settings.json`` 不再更新。子进程若继续按文件读取，会把
    「跳过关键字」「中奖转发目标」等设置读成空，导致配置静默失效。
    """
    if not (Path(workdir) / "webui_state.db").is_file():
        return None
    from tg_signer.webui import state_cache
    from tg_signer.webui.store import open_store

    try:
        store = open_store(workdir, import_legacy=False)
    except Exception:  # noqa: BLE001 - 打开失败沿用旧文件路径
        logger.warning("打开 WebUI 存储失败，全局设置回退旧文件", exc_info=True)
        return None
    if not store.available:
        store.close()
        return None
    state_cache.attach_store(store)
    return store


async def run_giveaway(spec: dict) -> int:
    account = str(spec.get("account") or "")
    accounts = spec.get("accounts")
    if accounts is not None:
        accounts = [str(a).strip() for a in accounts if str(a).strip()]
    else:
        accounts = [account] if account else []
    workdir = str(spec.get("workdir") or ".")
    if not accounts:
        print("缺少账号", flush=True)
        return 2
    from tg_signer.webui.data import (
        chat_name_map,
        chat_username_map,
        load_two_way_accounts,
    )
    from tg_signer.webui.giveaway import (
        load_giveaway_account_qps,
        load_giveaway_expired_stop_streak,
        load_giveaway_global_qps,
        load_giveaway_max_concurrent,
        load_giveaway_resolve_per_minute,
        load_giveaway_scan_cap,
        load_post_filter_texts,
        load_post_skip_keywords,
        load_two_way_skip_keywords,
        load_win_extra_bots,
        load_win_forward_targets,
        load_win_sweep_limit,
    )
    from tg_signer.webui.random_chat import parse_chat_id

    emit = _event_writer(spec.get("events_file"))
    kwargs = engine_kwargs_from_spec(spec)
    if kwargs["source_type"] in ("bot", "win") and kwargs["bot_username"]:
        # 机器人私聊来源/中奖扫描：监控对象固定为该机器人本身
        kwargs["chats"] = [kwargs["bot_username"]]
    # 原始配置写法传给引擎：频道级进度标记与失败重试都按该名称定位
    kwargs["chat_labels"] = [str(c) for c in kwargs["chats"]]
    kwargs["chats"] = [
        parse_chat_id(c) if parse_chat_id(c) is not None else c for c in kwargs["chats"]
    ]
    # 全局设置在 1.0.139 之后只落 webui_state.db：临时接入 Store 读取，
    # 读完立即断开，避免子进程长时间占用数据库连接
    settings_store = _attach_settings_store(workdir)
    try:
        win_targets = load_win_forward_targets(workdir)
        win_sweep_limit = load_win_sweep_limit(workdir)
        win_extra_bots = load_win_extra_bots(workdir)
        post_skip_keywords = load_post_skip_keywords(workdir)
        post_filter_texts = load_post_filter_texts(workdir)
        two_way_skip_keywords = load_two_way_skip_keywords(workdir)
        scan_cap = load_giveaway_scan_cap(workdir)
        expired_stop_streak = load_giveaway_expired_stop_streak(workdir)
        global_qps = load_giveaway_global_qps(workdir)
        max_concurrent = load_giveaway_max_concurrent(workdir)
        account_qps = load_giveaway_account_qps(workdir)
        resolve_per_minute = load_giveaway_resolve_per_minute(workdir)
        two_way_accounts = sorted(load_two_way_accounts(workdir))
    finally:
        if settings_store is not None:
            from tg_signer.webui import state_cache

            state_cache.detach_store()
            settings_store.close()
    # 中奖消息转发目标：全局设置（右上角「设置」弹窗配置），多目标列表
    # 数字目标（如 -100xxx 频道 id）需转为 int，否则 Telethon 会当作手机号 resolve
    kwargs["win_forward_target"] = [
        parse_chat_id(t) if parse_chat_id(t) is not None else t for t in win_targets
    ]
    # 中奖回扫条数：全局设置，回扫各 bot 私聊最近 N 条消息找中奖通知
    kwargs["win_sweep_limit"] = win_sweep_limit
    # 中奖扫描额外机器人：全局设置，除任务扫到的 bot 外也回扫这些 bot
    kwargs["win_extra_bots"] = win_extra_bots
    # 抽奖贴跳过关键字：全局设置，扫描时命中任一关键字的帖子不参与
    kwargs["post_skip_keywords"] = post_skip_keywords
    # 抽奖消息过滤文本：全局设置，正文包含任一文本的消息整条跳过
    kwargs["post_filter_texts"] = post_filter_texts
    # 双向账号跳过关键字：全局设置，仅双向账号命中即不参与
    kwargs["two_way_skip_keywords"] = two_way_skip_keywords
    # 频道/群组单轮扫描上限：全局设置，关键词未命中时也按此条数截断
    kwargs["scan_cap"] = scan_cap
    # 连续已开奖止损条数：全局设置实时读取，覆盖任务创建/组合启动时的旧快照，
    # 避免「改了设置但老任务仍按 5 条停止」
    kwargs["expired_stop_streak"] = expired_stop_streak
    # 全局调用节奏：右上角「设置」配置，覆盖任务级旧配置（跨账号共享）；
    # 组合任务启动页可填写覆盖值（spec 的 global_qps），有值时优先使用
    spec_qps = spec.get("global_qps")
    if spec_qps is not None and spec_qps != "":
        try:
            global_qps = max(0.0, float(spec_qps))
        except (TypeError, ValueError):
            logger.warning("组合任务覆盖的 QPS 非法，沿用全局设置: %r", spec_qps)
    kwargs["global_qps"] = global_qps
    kwargs["max_concurrent_accounts"] = max_concurrent
    # 单账号调用上限：右上角「设置」配置；组合任务启动页可填写覆盖值
    spec_account_qps = spec.get("account_qps")
    if spec_account_qps is not None and spec_account_qps != "":
        try:
            account_qps = max(0.0, float(spec_account_qps))
        except (TypeError, ValueError):
            logger.warning(
                "组合任务覆盖的单账号 QPS 非法，沿用全局设置: %r", spec_account_qps
            )
    kwargs["account_qps"] = account_qps
    # 单账号每分钟解析上限：全局设置，超限时自动等到窗口释放
    kwargs["resolve_per_minute"] = resolve_per_minute
    engine = GiveawayEngine()
    finished = asyncio.Event()

    def _on_finish() -> None:
        emit({"kind": "stats", **_stats_payload(engine)})
        emit({"kind": "finish"})
        finished.set()

    kwargs["state"] = GiveawayState(workdir)
    kwargs["log"] = make_task_logger(
        workdir,
        task_name=str(spec.get("task") or accounts[0]),
        account=account or accounts[0],
        log_file="giveaway.log",
    )
    kwargs["on_finish"] = _on_finish
    events_file = spec.get("events_file")

    def _on_event(ev: dict) -> None:
        # 组合任务没有事件通道：加入成功时直接就地 +1，不做全量扫描；
        # WebUI 抽奖任务的事件由父进程接收后更新，避免重复计数
        if ev.get("type") == "join_success" and not events_file:
            from tg_signer.webui.channel_stats import bump_joined_stats

            try:
                asyncio.get_running_loop().run_in_executor(
                    None,
                    bump_joined_stats,
                    workdir,
                    str(ev.get("account") or ""),
                    str(ev.get("kind") or ""),
                )
            except RuntimeError:
                bump_joined_stats(
                    workdir,
                    str(ev.get("account") or ""),
                    str(ev.get("kind") or ""),
                )
        emit({"kind": "event", "event": ev})

    kwargs["on_event"] = _on_event
    # 频道多以数字 id 配置：名称映射只用于失败日志/收尾汇总，把失败对象打印成人能看懂的名字
    chat_names = chat_name_map(workdir)
    started = await engine.start(
        two_way_accounts=two_way_accounts,
        chat_usernames=chat_username_map(workdir),
        chat_names=chat_names,
        **kwargs,
    )
    if not started:
        print(f"任务 #{spec.get('task')} 未能启动（可能配置为空）", flush=True)
        return 1
    stats_task = asyncio.create_task(_stats_loop(engine, emit))
    try:
        await finished.wait()
    finally:
        stats_task.cancel()
    if engine.net_interrupted:
        accounts = "、".join(engine.net_interrupted)
        print(
            f"网络异常导致扫描未完成（账号：{accounts}），"
            f"未扫描的对象按未完成处理（退出码 {NET_UNFINISHED_EXIT_CODE}），"
            "稍后由组合任务补跑",
            flush=True,
        )
    elif engine.chat_failures:
        detail = "、".join(
            f"{acc}（{len(chats)} 个频道："
            + "、".join(_chat_label_with_name(c, chat_names) for c in chats)
            + "）"
            for acc, chats in engine.chat_failures.items()
        )
        print(
            f"部分频道扫描失败（{detail}），子任务按失败结束，重试仅重跑失败频道",
            flush=True,
        )
    return unfinished_net_exit_code(engine)


def main() -> None:
    # 主进程退出时本进程一起退出，避免残留进程继续扫描并占着 session 文件
    from tg_signer.procs import install_parent_death_signal

    install_parent_death_signal()

    # Windows 下 stdout 为管道时默认按 GBK 编码，WebUI 侧按 UTF-8 解码会导致中文日志乱码
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    if len(sys.argv) < 2:
        print("缺少自动抽奖任务参数", flush=True)
        raise SystemExit(2)
    try:
        spec = json.loads(sys.argv[1])
    except json.JSONDecodeError as exc:
        print(f"自动抽奖任务参数解析失败: {exc}", flush=True)
        raise SystemExit(2)

    from tg_signer.locks import acquire_task_locks, release_task_locks

    task = str(spec.get("task") or "")
    accounts = [a for a in engine_kwargs_from_spec(spec)["accounts"] if a]
    locks = acquire_task_locks(spec.get("workdir") or ".", accounts, "giveaway", task)
    if locks is None:
        print(f"任务 #{task} 已在运行，拒绝重复启动", flush=True)
        raise SystemExit(3)
    try:
        raise SystemExit(asyncio.run(run_giveaway(spec)))
    finally:
        release_task_locks(locks)


if __name__ == "__main__":
    main()
