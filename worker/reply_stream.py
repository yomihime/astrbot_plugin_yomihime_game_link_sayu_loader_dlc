"""Serialize ownership of an already requested frame on the worker's stdin."""

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar

from port_errors import Unsupported


_lock = ContextVar("command_reply_pipe", default=None)


@contextmanager
def reply_channel():
    """All ports multiplexed on one command's stdin share the same lock."""
    lock = _lock.get()
    if lock is not None:
        yield lock
        return
    lock = asyncio.Lock()
    token = _lock.set(lock)
    try:
        yield lock
    finally:
        _lock.reset(token)


def reply_lock():
    lock = _lock.get()
    if lock is None:
        raise Unsupported("reply outside the worker request")
    return lock


async def read_reply(stream, limit, *, revoke=None):
    """Drain the pending reply before a cancelled callback can reuse the pipe.

    Cancelling to_thread cannot stop a blocking read. A local timeout must
    not let that read consume the next invocation, even on a second cancel.
    On host cancellation YGL closes the pipe and retires the worker.
    """
    pending = asyncio.create_task(asyncio.to_thread(stream.readline, limit))
    try:
        return await asyncio.shield(pending)
    except asyncio.CancelledError:
        if revoke is not None:
            revoke()
        while not pending.done():
            try:
                await asyncio.shield(pending)
            except asyncio.CancelledError:
                continue
        raise
