"""A successful before hook and a same-priority startup failure with a live peer."""

import asyncio
import threading

from gsuid_core.gss import gss
from gsuid_core.server import on_core_shutdown, on_core_start, on_core_start_before
from gsuid_core.shutdown import shutdown_event

thread = threading.get_ident()
started = asyncio.Event()
events = []


@on_core_start_before(priority=1)
def synchronous():
    events.append(["sync", thread != threading.get_ident()])


@on_core_start_before(priority=2)
async def asynchronous():
    events.append(["async", thread == threading.get_ident()])


@gss.on_bot_connect
def connected():
    events.append(["unexpected adapter"])


@on_core_start
async def peer():
    global task
    task = asyncio.current_task()
    started.set()
    try:
        await asyncio.Event().wait()
    finally:
        events.append(["retired", shutdown_event.is_set()])


@on_core_start
async def failing():
    await started.wait()
    events.append(["failure", shutdown_event.is_set()])
    raise ValueError("fixture failure")


@on_core_start(priority=1)
async def skipped():
    events.append(["unexpected next priority"])


@on_core_shutdown(priority=1)
async def close():
    events.append(["shutdown", shutdown_event.is_set()])


assert on_core_shutdown(priority=5)(f=close) is close
