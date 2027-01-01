"""Use finished event loops again on Windows (#1912).

Every new asyncio loop opens a local TCP pair there (``socket.socketpair``), and its
ports stay in use for minutes after the loop is closed. One loop per request used up
to a third of all local ports. A loop has one user from ``take`` to ``give_back``:
only idle loops are kept, never a running one.
"""
from __future__ import annotations

import asyncio
import queue
from typing import Any

_IDLE: queue.LifoQueue[asyncio.AbstractEventLoop] = queue.LifoQueue(maxsize=32)


def take() -> asyncio.AbstractEventLoop:
    try:
        return _IDLE.get_nowait()
    except queue.Empty:
        return asyncio.new_event_loop()


def give_back(loop: asyncio.AbstractEventLoop, *, reusable: bool = True) -> None:
    """Keep the loop only if nothing of its last user is left on it; else close it."""
    if reusable and not asyncio.all_tasks(loop):
        try:
            _IDLE.put_nowait(loop)
            return
        except queue.Full:
            pass
    try:
        # Same end state as asyncio.run: no task of this user may live on.
        tasks = asyncio.all_tasks(loop)
        for task in tasks:
            task.cancel()
        if tasks:
            loop.run_until_complete(asyncio.gather(*tasks, return_exceptions=True))
    finally:
        loop.close()


def run(coro: Any) -> Any:
    loop = take()
    try:
        return loop.run_until_complete(coro)
    finally:
        give_back(loop)
