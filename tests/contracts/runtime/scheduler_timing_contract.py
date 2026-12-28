"""Compare scheduled execution, misfires and retirement in isolated scheduler processes."""

import asyncio
from collections import Counter, defaultdict
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from functools import partial
from importlib.metadata import version
import inspect
from pathlib import Path
import sys
import threading

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.runtime.scheduler_contract import offline, run_contract


def generation(mode, archive):
    if mode == "native":
        sys.path.insert(0, str(Path.cwd()))
        from gsuid_core import aps

        return aps.scheduler, aps.shutdown_scheduler

    sys.path.insert(0, str(archive))
    import sayu_compat
    from plugin_runtime import PluginRuntime

    root = Path.cwd()
    sayu_compat.install("Fixture", "fx", root, source_root=root)
    runtime = PluginRuntime(root)
    runtime.install(root, "Fixture")
    return runtime.scheduler, runtime.stop


async def backlog(scheduler):
    from apscheduler.events import EVENT_JOB_EXECUTED, EVENT_JOB_MISSED

    anchor = datetime.now(timezone.utc)
    events = defaultdict(list)
    calls = Counter()
    completed = asyncio.Event()
    expected = {
        "default": [[-60, "ran"]],
        "all": [[-180, "ran"], [-120, "ran"], [-60, "ran"]],
        "mixed": [[-180, "missed"], [-120, "missed"], [-60, "ran"]],
        "expired": [[-180, "missed"]],
    }

    def record(event):
        offset = (event.scheduled_run_time - anchor).total_seconds()
        kind = "ran" if event.code == EVENT_JOB_EXECUTED else "missed"
        events[event.job_id].append([offset, kind])
        if all(len(events[k]) >= len(v) for k, v in expected.items()):
            completed.set()

    async def callback(key):
        calls[key] += 1
        return key

    scheduler.add_listener(record, EVENT_JOB_EXECUTED | EVENT_JOB_MISSED)
    scheduler.start(paused=True)
    for key, start, options in (
        ("default", -180, {}),
        ("all", -180, {"coalesce": False, "misfire_grace_time": None}),
        ("mixed", -180, {"coalesce": False}),
        ("expired", -300, {}),
    ):
        # Explicit next_run_time is essential: an interval registered after its
        # start_date otherwise computes the next future occurrence and skips the backlog.
        first = anchor + timedelta(seconds=start)
        scheduler.add_job(
            callback,
            "interval",
            id=key,
            args=[key],
            seconds=60,
            start_date=first,
            end_date=first + timedelta(seconds=120),
            next_run_time=first,
            **options,
        )
    job = scheduler.get_job("default")
    defaults = [job.coalesce, job.misfire_grace_time]
    scheduler.resume()
    await asyncio.wait_for(completed.wait(), 10)
    scheduler.remove_listener(record)
    assert dict(events) == expected, events
    assert calls == {"default": 1, "all": 3, "mixed": 1}, calls
    assert defaults == [True, 90], defaults
    return {
        "defaults": defaults,
        "events": dict(events),
        "callback_counts": dict(calls),
    }


async def retirement(mode, archive, old, stop):
    from apscheduler.events import EVENT_SCHEDULER_SHUTDOWN
    from gsuid_core import aps

    loop = asyncio.get_running_loop()
    async_entered, async_cancelled = asyncio.Event(), asyncio.Event()
    sync_entered, sync_done = asyncio.Event(), asyncio.Event()
    stopped, replacement_tick = asyncio.Event(), asyncio.Event()
    release = threading.Event()
    calls = []

    async def in_flight():
        async_entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            async_cancelled.set()
            raise

    def sync_in_flight():
        loop.call_soon_threadsafe(sync_entered.set)
        if not release.wait(15):
            raise TimeoutError("test did not release the running synchronous callback")
        loop.call_soon_threadsafe(sync_done.set)

    async def tick(label):
        calls.append(label)
        if label == "new":
            replacement_tick.set()

    old.add_listener(lambda _: stopped.set(), EVENT_SCHEDULER_SHUTDOWN)
    old.add_job(in_flight, "date", id="already-running")
    old.add_job(sync_in_flight, "date", id="sync-running")
    try:
        await asyncio.wait_for(
            asyncio.gather(async_entered.wait(), sync_entered.wait()), 10
        )
        # Keep a repeating timer armed for an actual deadline after retirement.
        due = datetime.now(timezone.utc) + timedelta(seconds=1)
        old.add_job(
            tick,
            "interval",
            id="same-id",
            args=["old"],
            start_date=due,
            next_run_time=due,
            seconds=0.1,
        )
        await asyncio.sleep(0)
        await stop()
        await asyncio.wait_for(stopped.wait(), 5)
        await asyncio.wait_for(async_cancelled.wait(), 5)
        assert not old.running and old.get_jobs() == []
        if mode == "loader":
            from port_errors import Unsupported

            for operation in (old.start, old.resume, old.configure, lambda: old.add_job(in_flight, "date")):
                try:
                    operation()
                except Unsupported:
                    continue
                raise AssertionError("retired scheduler accepted more work")
            try:
                await aps.start_scheduler()
            except Unsupported:
                pass
            else:
                raise AssertionError("borrowed scheduler helper restarted a stopped runtime")
    finally:
        release.set()
    await asyncio.wait_for(sync_done.wait(), 5)

    new, stop_new = generation(mode, archive)
    new.start()
    try:
        # Reuse the retired id, then wait until its old recurring interval would
        # also have elapsed. Only the replacement generation may call tick().
        new.add_job(
            tick,
            "date",
            id="same-id",
            args=["new"],
            run_date=due + timedelta(milliseconds=250),
            misfire_grace_time=None,
        )
        await asyncio.wait_for(replacement_tick.wait(), 10)
        await asyncio.sleep(0.25)
        assert calls == ["new"], calls
    finally:
        await stop_new()
        await asyncio.sleep(0)
    return {
        "shutdown_event": stopped.is_set(),
        "async_inflight_cancelled": async_cancelled.is_set(),
        "sync_inflight_finished_after_stop": sync_done.is_set(),
        "callbacks": calls,
    }


async def callback_cases(scheduler):
    from apscheduler.events import EVENT_JOB_EXECUTED, EVENT_JOB_ERROR

    context = ContextVar("chat", default=None)
    order, completed = [], {}
    done = asyncio.Event()

    async def callback(prefix, key, *, value):
        assert context.get() is None
        order.append(key)
        await asyncio.sleep(0)
        if key == "b":
            raise ValueError("fixture")
        return [prefix, key, value]

    def factory(key, *, value):
        assert context.get() is None

        async def result():
            return [key, value]

        # APS treats a sync function's return value as event data. Its caller
        # decides whether to await it, even when the value is a coroutine.
        return result()

    def record(event):
        assert context.get() is None
        completed[event.job_id] = event
        if len(completed) == 4:
            done.set()

    scheduler.pause()
    scheduler.add_listener(record, EVENT_JOB_EXECUTED | EVENT_JOB_ERROR)
    token = context.set("private")
    try:
        when = datetime.now(timezone.utc)
        for key in ("c", "a", "b"):
            scheduler.add_job(partial(callback, "prefix"), "date", id=key,
                              args=[key], kwargs={"value": 9}, run_date=when)
        scheduler.add_job(factory, "date", id="sync", args=["x"],
                          kwargs={"value": 4}, run_date=when)
        try:
            scheduler.add_job(callback, "date", args=["missing"])
        except ValueError:
            pass
        else:
            raise AssertionError("missing required parameters accepted")
        scheduler.resume()
        await asyncio.wait_for(done.wait(), 5)
        assert order == ["a", "b", "c"] and context.get() == "private"
        returned = completed["sync"].retval
        assert inspect.isawaitable(returned)
        result = await returned
        assert result == ["x", 4]
        assert type(completed["b"].exception) is ValueError
        return {"order": order, "factory": result,
                "results": [completed[key].retval for key in order]}
    finally:
        scheduler.remove_listener(record)
        context.reset(token)


async def observe(mode, archive):
    sys.addaudithook(offline)
    scheduler, stop = generation(mode, archive)
    return {
        "apscheduler": version("apscheduler"),
        "backlog": await backlog(scheduler),
        "callbacks": await callback_cases(scheduler),
        "retirement": await retirement(mode, archive, scheduler, stop),
    }


if __name__ == "__main__":
    run_contract(__file__, observe, __doc__)
