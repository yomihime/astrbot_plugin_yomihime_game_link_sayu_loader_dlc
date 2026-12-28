"""Compare WebConsole's local job snapshots, actions and in-process missing results."""

import asyncio
from contextvars import ContextVar
from datetime import datetime
from inspect import signature
from pathlib import Path
import sys
from typing import get_args
from unittest import TestCase
from unittest.mock import patch

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.native_contract import offline  # noqa: E402
from contracts.support.paired_worker import compare  # noqa: E402


def probes(script="tests/contracts/runtime/scheduler_api_contract.py"):
    return (("webconsole.scheduler_api", script, (
        "SchedulerAction SchedulerActionResult SchedulerJobRow SchedulerJobsMeta SchedulerJobsResponse "
        "SchedulerActionResponse get_job_description collect_scheduler_jobs apply_scheduler_action "
        "get_scheduler_jobs run_scheduler_job pause_scheduler_job resume_scheduler_job delete_scheduler_job"
    )),)


async def observe(api):
    from gsuid_core.aps import scheduler

    assert api.scheduler is scheduler
    assert get_args(api.SchedulerAction) == ("run", "pause", "resume", "delete")
    assert get_args(api.SchedulerActionResult) == ("ok", "missing")
    handlers = [api.run_scheduler_job, api.pause_scheduler_job, api.resume_scheduler_job, api.delete_scheduler_job]
    for handler in [api.get_scheduler_jobs, *handlers]:
        dependency = signature(handler).parameters["_user"].default.dependency
        assert dependency is (api.require_auth if handler is api.get_scheduler_jobs else api.require_admin)
    foreground = ContextVar("management_caller", default=None)
    executed = asyncio.get_running_loop().create_future()

    async def tick():
        """  Blue signal  """
        executed.set_result(foreground.get())

    scheduler.start(paused=True)
    once = scheduler.add_job(tick, "date", id="once", name="Single", run_date="2090-01-02T00:00:00+00:00")
    scheduler.add_job(tick, "interval", id="cycle", name="Repeat", minutes=75,
                      start_date="2091-01-02T00:00:00+00:00")
    weekly = scheduler.add_job(lambda: None, "cron", id="weekly", name="Blue calendar", year=2092,
                               day_of_week="wed", hour=14, minute=30)
    assert api.get_job_description(once) == "Blue signal" and api.get_job_description(weekly) == ""
    rows = api.collect_scheduler_jobs()
    assert [row["id"] for row in rows] == ["once", "cycle", "weekly"]
    assert all(row.keys() == api.SchedulerJobRow.__required_keys__ for row in rows)
    assert api.apply_scheduler_action("cycle", "pause") == "ok"
    pages = [
        await api.get_scheduler_jobs(None, search=term, limit=limit, offset=offset)
        for term, limit, offset in ((None, None, 0), ("  SIGNAL ", 1, 0), ("blue", 2, 1), ("absent", 1, 0))
    ]
    for page in pages:
        assert page.keys() == api.SchedulerJobsResponse.__required_keys__
        assert page["meta"].keys() == api.SchedulerJobsMeta.__required_keys__
        assert page["meta"]["counts"] == dict(total=3, running=2, paused=1, error=0)
    assert pages[1]["meta"]["has_more"] and pages[1]["meta"]["total"] == 2
    assert pages[2]["meta"]["total"] == 3 and not pages[3]["data"]
    assert api.apply_scheduler_action("cycle", "resume") == "ok"
    paused = await api.pause_scheduler_job(None, "weekly")
    assert weekly.next_run_time is None
    resumed = await api.resume_scheduler_job(None, "weekly")
    assert weekly.next_run_time is not None and api.collect_scheduler_jobs() == rows
    deleted = await api.delete_scheduler_job(None, "cycle")
    assert scheduler.get_job("cycle") is None and api.apply_scheduler_action("cycle", "delete") == "missing"
    missing = [await fn(None, key) for fn in handlers for key in ("cycle", "worker:other:once")]
    assert all(result["status"] == 1 for result in missing)

    # A manual trigger changes the due time. The scheduler still controls
    # actual execution, including the callback's clean context.
    token = foreground.set("caller")
    try:
        before = datetime.now(scheduler.timezone)
        run = await api.run_scheduler_job(None, "once")
        assert before <= once.next_run_time <= datetime.now(scheduler.timezone)
        assert not executed.done()
        scheduler.resume()
        assert await asyncio.wait_for(executed, 5) is None
    finally:
        foreground.reset(token)
    assert scheduler.get_job("once") is None
    actions = [paused, resumed, deleted, run]
    assert all(result.keys() == api.SchedulerActionResponse.__required_keys__ and result["status"] == 0
               for result in actions)
    return dict(rows=rows, pages=pages, actions=actions, missing=missing, final=api.collect_scheduler_jobs())


async def restrictions(api, runtime):
    from port_errors import Unsupported
    from service_settings import management_scope

    denied = TestCase().assertRaises
    forged = {"user": {"role": "admin"}}
    baseline = api.collect_scheduler_jobs()
    with denied(Unsupported):
        api.apply_scheduler_action("weekly", "delete")
    for readonly in (management_scope(), management_scope(service_read=True)):
        with readonly:
            assert (await api.get_scheduler_jobs(None))["data"] == baseline
            for action in get_args(api.SchedulerAction):
                with denied(Unsupported):
                    api.apply_scheduler_action("weekly", action)
                with denied(Unsupported):
                    await getattr(api, action + "_scheduler_job")(None, "weekly", forged)
    with management_scope(writable=True):
        with denied(Unsupported):
            api.apply_scheduler_action("weekly", "invalid")
        late = asyncio.create_task(api.run_scheduler_job(None, "weekly"))
    with denied(Unsupported):
        await late
    assert api.collect_scheduler_jobs() == baseline

    loop = asyncio.get_running_loop()
    collect = api.collect_scheduler_jobs

    def retiring_snapshot():
        rows = collect()
        # Signal shutdown on the event loop before to_thread delivers the rows.
        loop.call_soon_threadsafe(runtime.shutdown_event.set)
        return rows

    with patch.object(api, "collect_scheduler_jobs", retiring_snapshot), denied(Unsupported):
        await api.get_scheduler_jobs(None)
    assert runtime.shutdown_event.is_set()
    with management_scope(writable=True):
        with denied(Unsupported):
            await api.run_scheduler_job(None, "weekly")
        with denied(Unsupported):
            api.apply_scheduler_action("weekly", "delete")


async def exercise(side, worker):
    sys.addaudithook(offline)
    root = Path.cwd()
    if side == "native":
        sys.path.insert(0, str(root))
        from gsuid_core.aps import shutdown_scheduler
        from gsuid_core.webconsole import scheduler_api

        try:
            result = await observe(scheduler_api)
            assert "gsuid_core.runtime_bridge.supervisor" not in sys.modules
            return result
        finally:
            await shutdown_scheduler()
            await asyncio.sleep(0)

    sys.path.insert(0, str(worker))
    import game_profile
    import sayu_compat
    from plugin_runtime import PluginRuntime
    from port_errors import Unsupported
    from service_settings import management_scope

    assert game_profile.OFFLINE and game_profile.PACKAGE == "SdkProbe"
    data = root / "data"
    sayu_compat.install(game_profile.PACKAGE, "", data, source_root=root, runtime_mode="package")
    runtime = PluginRuntime(data)
    runtime.install(root, game_profile.PACKAGE)
    try:
        from gsuid_core.runtime_bridge import supervisor
        from gsuid_core.webconsole.app_app import app

        routes = list(app.routes)
        with patch.object(supervisor, "get_plugin_supervisor", side_effect=AssertionError("supervisor used")) as rpc:
            from gsuid_core.webconsole import scheduler_api

            assert app.routes == routes and not runtime.scheduler.running
            with management_scope(writable=True):
                result = await observe(scheduler_api)
            await restrictions(scheduler_api, runtime)
            rpc.assert_not_called()
    finally:
        await runtime.stop()
    with TestCase().assertRaises(Unsupported):
        await scheduler_api.get_scheduler_jobs(None)
    with TestCase().assertRaises(Unsupported):
        await scheduler_api.run_scheduler_job(None, "weekly")
    assert not runtime.scheduler.running
    return result


if __name__ == "__main__":
    compare(__file__, exercise, __doc__)
