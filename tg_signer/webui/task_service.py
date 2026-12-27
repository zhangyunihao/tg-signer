"""七类任务的租约接线统一入口。

签到、组合、抽奖、退频道、统计、随机发言、加群原先把
``account_queue`` 的 request / poll / acquire_wait / release / ensure_available
拼在各自的启动、轮询与收尾路径里。这里把「一个任务如何申请、等待、释放租约」
收敛成 :class:`LeaseSession`，由 :class:`TaskService` 统一创建。

``account_queue`` 仍是唯一的租约状态源，本模块只做接线收敛，不改语义：
FIFO 放行、全局并发上限、排队条目上限、失败路径释放全部租约，
均沿用 ``account_queue`` 的既有实现。
"""

from typing import Callable, Iterable, List, Optional, Tuple

from tg_signer.webui import account_queue

# 供调用方按任务语义捕获，避免各自再导入底层队列模块
AccountBusyError = account_queue.AccountBusyError
QueueLimitError = account_queue.QueueLimitError


class LeaseSession:
    """一个任务运行期内对账号租约的操作入口。

    ``task_id`` 既是租约持有者的标识，也是等待条目与释放时的键；同一任务
    的所有账号共用这个会话。``queue_cap`` / ``reject_overlap`` 未显式传入时
    在首次使用时从全局设置读取并缓存，与各任务原先「启动时读一次」一致。
    """

    __slots__ = (
        "task_id",
        "task_name",
        "task_type",
        "workdir",
        "_queue_cap",
        "_reject_overlap",
    )

    def __init__(
        self,
        task_id: str,
        task_name: str,
        task_type: str,
        workdir=None,
        *,
        queue_cap: Optional[int] = None,
        reject_overlap: Optional[bool] = None,
    ) -> None:
        self.task_id = str(task_id)
        self.task_name = str(task_name)
        self.task_type = str(task_type)
        self.workdir = workdir
        self._queue_cap = queue_cap
        self._reject_overlap = reject_overlap

    @property
    def queue_cap(self) -> int:
        """全局「最大排队账号条目」，0 表示不限。"""
        if self._queue_cap is None:
            self._queue_cap = account_queue.queue_cap(self.workdir)
        return int(self._queue_cap)

    @property
    def reject_overlap(self) -> bool:
        """是否「账号被占用时直接报错（不排队）」。"""
        if self._reject_overlap is None:
            self._reject_overlap = account_queue.reject_on_overlap(self.workdir)
        return bool(self._reject_overlap)

    def ensure_available(self, accounts: Iterable[str]) -> None:
        """开启「账号重叠直接报错」时，任一账号被占用即抛 AccountBusyError。"""
        account_queue.ensure_available(self.workdir, accounts)

    def headroom(self, probe_accounts: Iterable[str]) -> Tuple[bool, int, int]:
        """启动前预检排队上限，返回 ``(是否可登记, 已等待条目, 上限)``。

        只检查本次即将启动的账号（``probe_accounts``）是否已被占用；
        上限为 0 时不拦。
        """
        cap = self.queue_cap
        probe = list(probe_accounts)
        busy = sum(1 for a in probe if account_queue.blocked_by(a) is not None)
        waiting = account_queue.waiting_count()
        return not (cap > 0 and busy and waiting + busy > cap), waiting, cap

    def request(
        self, accounts: Iterable[str], *, max_entries: Optional[int] = None
    ) -> Tuple[List[str], List[str]]:
        """批量申请租约，返回 ``(已授予账号, 已排队账号)``。"""
        return account_queue.request(
            self.task_id,
            self.task_name,
            self.task_type,
            accounts,
            max_entries=self.queue_cap if max_entries is None else max_entries,
        )

    def poll(self, account: str) -> bool:
        """等待方轮询：排到该账号队首且账号空闲时授予租约。"""
        return account_queue.poll(self.task_id, account)

    def request_all_or_none(self, accounts: Iterable[str]) -> Tuple[bool, List[str]]:
        """批量申请：要么全部授予，要么一个都不授予。

        被占用账号仍会登记等待条目，已空闲的部分立刻放回：整轮持有全部账号
        的任务排队期间不占账号，避免其它任务被排队中的任务堵住。
        """
        return account_queue.request_all_or_none(
            self.task_id,
            self.task_name,
            self.task_type,
            accounts,
            max_entries=self.queue_cap,
        )

    def try_acquire(self, account: str) -> bool:
        """单账号非阻塞申请：立即授予或已在队首时返回 True。

        队列已满时返回 False（不登记条目），由调用方稍后重试。
        """
        try:
            granted, _queued = self.request([account])
        except account_queue.QueueLimitError:
            return False
        return True if granted else self.poll(account)

    async def wait(
        self,
        account: str,
        *,
        should_stop: Optional[Callable[[], bool]] = None,
        on_wait: Optional[Callable[[str], None]] = None,
        poll_interval: float = 1.0,
    ) -> bool:
        """异步等待单个账号租约；任务停止时取消等待并返回 False。"""
        return await account_queue.acquire_wait(
            self.task_id,
            self.task_name,
            self.task_type,
            account,
            max_entries=self.queue_cap,
            should_stop=should_stop,
            on_wait=on_wait,
            poll_interval=poll_interval,
        )

    def release(self, accounts: Optional[Iterable[str]] = None) -> List[str]:
        """释放该任务持有的租约，返回实际释放的账号。"""
        return account_queue.release(self.task_id, accounts)

    def release_all(self) -> None:
        """任务结束/停止/失败：释放全部租约并取消尚未轮到的等待条目。"""
        account_queue.release_all(self.task_id)

    def cancel_waiting(self, account: str) -> bool:
        """取消本任务对单个账号的等待条目（不释放已持有的租约）。"""
        return account_queue.cancel(self.task_id, [account]) > 0

    def blocked_by(self, account: str) -> Optional[str]:
        """返回占用该账号的任务展示文本（无占用返回 None）。"""
        return account_queue.blocked_by(account)

    def state(self) -> dict:
        """该任务当前的租约与排队明细，供任务列表/进度页展示。"""
        return account_queue.task_state(self.task_id)


class TaskService:
    """任务租约接线的统一入口（七类任务共用）。

    无任务上下文的查询（启动前检查、运行/排队面板）走类方法；
    一个任务的申请/等待/释放先 :meth:`session` 建会话，再由会话操作。
    """

    TASK_SIGN = "签到"
    TASK_COMBO = "组合"
    TASK_GIVEAWAY = "自动抽奖"
    TASK_LEAVE = "批量退频道"
    TASK_STATS = "更新统计"
    TASK_RANDOM_CHAT = "随机发言"
    TASK_JOIN = "加群"
    TASK_KINDS = (
        TASK_SIGN,
        TASK_COMBO,
        TASK_GIVEAWAY,
        TASK_LEAVE,
        TASK_STATS,
        TASK_RANDOM_CHAT,
        TASK_JOIN,
    )

    @classmethod
    def session(
        cls,
        task_id: str,
        task_name: str,
        task_type: str,
        workdir=None,
        *,
        queue_cap: Optional[int] = None,
        reject_overlap: Optional[bool] = None,
    ) -> LeaseSession:
        """为一个任务创建租约会话。"""
        return LeaseSession(
            task_id,
            task_name,
            task_type,
            workdir,
            queue_cap=queue_cap,
            reject_overlap=reject_overlap,
        )

    @classmethod
    def queue_cap(cls, workdir) -> int:
        return account_queue.queue_cap(workdir)

    @classmethod
    def reject_on_overlap(cls, workdir) -> bool:
        return account_queue.reject_on_overlap(workdir)

    @classmethod
    def ensure_available(cls, workdir, accounts: Iterable[str]) -> None:
        account_queue.ensure_available(workdir, accounts)

    @classmethod
    def blocked_by(cls, account: str) -> Optional[str]:
        return account_queue.blocked_by(account)

    @classmethod
    def waiting_count(cls) -> int:
        return account_queue.waiting_count()

    @classmethod
    def release_all(cls, task_id: str) -> None:
        """失败路径兜底释放：会话已丢失时按任务 id 清空租约与等待条目。"""
        account_queue.release_all(task_id)

    @classmethod
    def release_accounts(cls, task_id: str, accounts: Iterable[str]) -> List[str]:
        """释放任务持有的部分账号租约（账号子进程结束时调用）。"""
        return account_queue.release(task_id, accounts)

    @classmethod
    def cancel_waiting(cls, task_id: str, account: str) -> bool:
        """取消某任务里单个账号的等待条目，返回是否真的取消了一条。"""
        return account_queue.cancel(task_id, [account]) > 0

    @classmethod
    def snapshot(cls) -> dict:
        return account_queue.snapshot()
