"""有界文件线程；取消必须等待实际磁盘工作结束。"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from collections.abc import Callable
from dataclasses import dataclass, field
import threading
from typing import TypeVar, cast
from weakref import WeakKeyDictionary

T = TypeVar("T")

_BULK_EXECUTOR_LOCK = threading.Lock()
_BULK_EXECUTOR: ThreadPoolExecutor | None = None


def _bulk_executor() -> ThreadPoolExecutor:
    global _BULK_EXECUTOR
    executor = _BULK_EXECUTOR
    if executor is None:
        with _BULK_EXECUTOR_LOCK:
            executor = _BULK_EXECUTOR
            if executor is None:
                executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="akashic-bulk-io")
                _BULK_EXECUTOR = executor
    return executor


@dataclass
class _FileIoState:
    slots: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(4))
    bulk_slots: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(2))
    users: int = 0
    contended: bool = False


_FILE_IO_SLOTS: WeakKeyDictionary[asyncio.AbstractEventLoop, _FileIoState] = WeakKeyDictionary()


async def run_file_io(fn: Callable[[], T], *, bulk: bool = False) -> T:
    """交互通道最多四并发，后台批量通道独立两并发；取消后仍等物理工作结束才归还锁与 owner。"""
    # 1. 等待名额时可以取消；线程启动后不能把取消当作工作已结束。
    loop = asyncio.get_running_loop()
    state = _FILE_IO_SLOTS.get(loop)
    if state is None:
        state = _FILE_IO_SLOTS[loop] = _FileIoState()
    state.users += 1
    slots = state.bulk_slots if bulk else state.slots
    executor = _bulk_executor() if bulk else None
    if slots.locked():
        state.contended = True
    try:
        async with slots:
            work = loop.run_in_executor(executor, copy_context().run, fn)
            cancelled: asyncio.CancelledError | None = None
            while not work.done():
                try:
                    await asyncio.shield(work)
                except asyncio.CancelledError as exc:
                    cancelled = exc
                except Exception:
                    # 实际错误由 result 取回；同时发生取消时保留两种失败。
                    break
            # 2. 到这里线程已结束，外层才可以释放文件锁和 manager operation。
            try:
                result = work.result()
            except Exception as exc:
                if cancelled is not None:
                    raise BaseExceptionGroup("文件操作取消且物理工作失败", [cancelled, exc]) from None
                raise
            if cancelled is not None:
                raise cancelled
            return result
    finally:
        state.users -= 1
        # A semaphore that had waiters holds its loop strongly, defeating the weak key.
        if state.users == 0 and state.contended:
            del _FILE_IO_SLOTS[loop]


async def run_bulk_file_io(fn: Callable[[], T]) -> T:
    """后台扫描与批量落盘专用通道；与交互前景磁盘操作隔离，不抢占前景名额。"""
    return await run_file_io(fn, bulk=True)


async def shield_until_done(
    work: asyncio.Future[T] | asyncio.Task[T],
    *,
    ignore_task_cancel: bool = False,
) -> T:
    """屏蔽外层重复取消直到任务物理完成，随后恢复调用方的 CancelledError。"""
    cancelled = False
    # 子任务取消由 result() 处理；等待期间抛出的取消只属于调用方。
    settled = asyncio.gather(work, return_exceptions=True)
    while not work.done():
        try:
            await asyncio.shield(settled)
        except asyncio.CancelledError:
            cancelled = True
    try:
        result = work.result()
    except asyncio.CancelledError:
        if not ignore_task_cancel:
            raise
        result = cast(T, None)
    if cancelled:
        raise asyncio.CancelledError
    return result


async def drain_uninterruptible(work: asyncio.Future[T] | asyncio.Task[T]) -> T:
    """在异常回滚或监听器排空路径中等待任务完成，忽略外层重复注入的取消。"""
    while not work.done():
        try:
            await asyncio.shield(work)
        except asyncio.CancelledError:
            continue
    return work.result()
