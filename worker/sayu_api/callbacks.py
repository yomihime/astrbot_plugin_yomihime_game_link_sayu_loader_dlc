"""Callback tasks owned by a single, already admitted bot event."""

import asyncio
from builtins import ExceptionGroup
from contextvars import ContextVar
from dataclasses import dataclass, replace
from heapq import heappop

import plugin_bindings
from plugin_enumeration import callback_inventory
from port_errors import Unsupported


@dataclass(slots=True)
class _Callback:
    parent: asyncio.Task
    task: asyncio.Task
    active: bool = True


_callback = ContextVar("sayu_dispatched_handler", default=None)


def command_task(task=None, *, cleanup=False):
    """Recognize only the dispatcher-created task, never its descendants."""
    task = asyncio.current_task() if task is None else task
    callback = _callback.get()
    if callback is not None and callback.active and callback.task is task:
        if not cleanup and (task.cancelling() or callback.parent.cancelling()):
            return None
        return callback.parent
    return task


async def run_callbacks(queue, invoke, limit):
    """Use the native bot's per-event concurrency inside the host command.

    Siblings share a reply route, not a database session. The worker may not
    read the next command until these tasks and their cleanup have finished.
    """
    if not queue:
        return
    if limit < 1:
        raise Unsupported("command semaphore does not admit callbacks")
    parent = command_task()
    owner = plugin_bindings._current.get()
    if parent is None or owner is not None and owner.task is not asyncio.current_task():
        raise Unsupported("callback queue is outside the initiating event")

    async def run_one(item):
        task = asyncio.current_task()
        link = _Callback(parent, task)
        key = _callback.set(link)
        child = replace(owner, task=task) if owner is not None else None
        token = plugin_bindings._current.set(child)
        try:
            with callback_inventory(owner, child):
                await invoke(item)
        finally:
            link.active = False
            if child is not None:
                child.active = False
            plugin_bindings._current.reset(token)
            _callback.reset(key)

    # Even a sole callback may cancel itself. Like _Bot._safe_run, its
    # cancellation ends only that callback. TaskGroup still propagates
    # cancellation of the enclosing command and joins all of its children.
    try:
        async with asyncio.TaskGroup() as group:
            active = set()
            while queue or active:
                while queue and len(active) < limit:
                    active.add(group.create_task(run_one(heappop(queue))))
                # Keep the group body alive until its last callback finishes.
                # On Python 3.12 a child failing during TaskGroup.__aexit__
                # can leave the command marked as cancelling on the next frame.
                _, active = await asyncio.wait(active, return_when=asyncio.FIRST_COMPLETED)
    except ExceptionGroup as failures:
        # Preserve the worker protocol's error classification. TaskGroup
        # has already cancelled and joined the other callbacks.
        raise failures.exceptions[0] from None
