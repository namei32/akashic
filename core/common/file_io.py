"""有界文件线程；取消必须等待实际磁盘工作结束。"""

from __future__ import annotations

import asyncio
from contextvars import copy_context
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal, TypeVar, cast

T = TypeVar("T")
FileIoLane = Literal["interactive", "bulk"]


@dataclass
class _FileIoState:
    interactive_slots: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(4))
    bulk_slots: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(4))
    users: int = 0


_FILE_IO_SLOTS: dict[asyncio.AbstractEventLoop, _FileIoState] = {}


async def run_file_io(fn: Callable[[], T], *, lane: FileIoLane = "interactive") -> T:
    """交互与后台批量各自最多四个磁盘操作并行；取消后仍等物理工作结束才归还锁与 owner。"""
    if lane not in ("interactive", "bulk"):
        raise ValueError(f"未知的 file_io 通道: {lane}")
    # 1. 等待名额时可以取消；线程启动后不能把取消当作工作已结束。
    loop = asyncio.get_running_loop()
    state = _FILE_IO_SLOTS.get(loop)
    if state is None:
        state = _FILE_IO_SLOTS[loop] = _FileIoState()
    slots = state.bulk_slots if lane == "bulk" else state.interactive_slots
    state.users += 1
    try:
        async with slots:
            work = loop.run_in_executor(None, copy_context().run, fn)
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
        if state.users == 0:
            del _FILE_IO_SLOTS[loop]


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
