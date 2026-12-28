"""Compare native APS public helpers and real APScheduler Job objects."""

import argparse
import asyncio
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import inspect
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import ModuleType
from unittest import TestCase

ROOT = Path(__file__).resolve().parents[3]
if not __package__:
    sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "scripts")]

from build_local import worker_archive  # noqa: E402
from contracts.support.reference import COMMIT, REFERENCE, copy_reference  # noqa: E402
from contracts.support.native_contract import offline  # noqa: E402


async def job_a():
    return "a"


async def job_b():
    return "b"


async def reconfigure(aps, mode):
    from apscheduler.events import EVENT_EXECUTOR_ADDED, EVENT_JOBSTORE_ADDED
    from apscheduler.schedulers import SchedulerAlreadyRunningError

    scheduler = aps.scheduler
    denied = TestCase().assertRaises
    events = []

    def registered(event):
        if mode == "loader":
            # APScheduler dispatches these listeners synchronously during start.
            with denied(Unsupported):
                scheduler.add_jobstore("memory", "foreign")
            with denied(Unsupported):
                scheduler.remove_executor("default")
        events.append((event.code, event.alias))

    scheduler.add_listener(registered, EVENT_EXECUTOR_ADDED | EVENT_JOBSTORE_ADDED)
    before = scheduler.add_job(job_a, "date", run_date="2090-01-01", id="before")
    scheduler.configure({
        "local.timezone": "Asia/Shanghai",
        "local.job_defaults.coalesce": "false",
        "local.job_defaults.max_instances": "3",
        "local.job_defaults.misfire_grace_time": "19",
        "local.jobstore_retry_interval": "2.5",
        "other.job_defaults.max_instances": "9",
    }, prefix="local.", timezone="UTC")
    after = scheduler.add_job(job_b, "date", run_date="2090-01-01", id="after", max_instances=2)
    assert not events and before.pending and after.pending
    if mode == "loader":
        from port_errors import Unsupported
        from service_settings import management_scope

        with management_scope(service_read=True), denied(Unsupported):
            scheduler.configure(timezone="Asia/Shanghai")
        for option in ("executors.foreign.type", "jobstores.foreign.type", "event_loop"):
            with denied(Unsupported):
                scheduler.configure({"apscheduler." + option: "foreign"})
        with denied(Unsupported):
            scheduler.configure(jobstores={"default": {"type": "memory"}})
    scheduler.start(paused=True)
    assert events == [(EVENT_EXECUTOR_ADDED, "default"), (EVENT_JOBSTORE_ADDED, "default")]
    scheduler.remove_listener(registered)
    with denied(SchedulerAlreadyRunningError):
        scheduler.configure(timezone="Asia/Shanghai")
    jobs = [
        [j.id, j.next_run_time.isoformat(), j.coalesce, j.misfire_grace_time, j.max_instances]
        for j in (before, after)
    ]
    assert jobs == [
        ["before", "2090-01-01T00:00:00+08:00", False, 19, 3],
        ["after", "2090-01-01T00:00:00+00:00", False, 19, 2],
    ]
    result = dict(events=events, jobs=jobs, retry=scheduler.jobstore_retry_interval)
    await aps.shutdown_scheduler()
    await asyncio.sleep(0)
    scheduler.configure(job_defaults=aps.job_defaults, timezone="Asia/Shanghai")
    return result


async def observe(mode, archive):
    sys.addaudithook(offline)
    work = Path.cwd()
    if mode == "native":
        sys.path.insert(0, str(work))
    else:
        sys.path.insert(0, str(archive))
        import sayu_compat
        from plugin_runtime import PluginRuntime

        sayu_compat.install("Fixture", "fx", work, source_root=work)
        PluginRuntime(work).install(work, "Fixture")
    from gsuid_core import aps

    scheduler = aps.scheduler
    scheduler.wakeup()

    def listing():
        jobs = aps.get_all_aps_job()
        return [
            type(jobs).__name__,
            [(type(j).__module__, type(j).__name__, j.id, j.name) for j in jobs],
        ]

    results = {
        "configure": await reconfigure(aps, mode),
        "defaults": [aps.misfire_grace_time, aps.job_defaults],
        "list_parameters": list(inspect.signature(aps.get_all_aps_job).parameters),
        "add_parameters": list(inspect.signature(aps.add_scheduled_job).parameters),
    }

    async def make(key, year, func=job_a, **kw):
        return await aps.add_scheduled_job(
            None, func, "date", key, run_date=f"{year}-01-02T12:00:00+00:00", **kw
        )

    await make("later", 2091)
    await make("early", 2090)
    results["pending"] = listing()
    scheduler.start(paused=True)
    results["sorted"] = listing()
    job = scheduler.get_job("early")
    assert isinstance(job, aps.Job)
    job.modify(name="changed")
    job.pause()
    results["paused"] = listing()
    job.resume()
    job.reschedule("date", run_date=datetime(2092, 1, 1, tzinfo=timezone.utc))
    results["rescheduled"] = listing()
    results["replaced"] = (await make("later", 2091, job_b, job_name="other")).name
    results["conflict"] = (await make("later", 2091, replace_existing=False)) is None
    results["bad_trigger"] = [
        (await aps.add_scheduled_job(None, job_a, "invalid")) is None,
        (await aps.add_scheduled_job(None, job_a, "date")) is None,
        (await aps.add_scheduled_job(None, job_b, "cron", hour="27")) is None,
    ]
    await make("dup_a", 2091, job_name="same")
    await make("dup_b", 2092, job_b, job_name="same")
    aps.remove_repeat_job()
    results["deduplicated"] = listing()
    job.remove()
    try:
        scheduler.remove_job("missing")
    except Exception as error:
        results["missing"] = type(error).__name__
    results["deleted"] = listing()
    interval = await aps.add_scheduled_job(
        None,
        job_a,
        "interval",
        job_id="recur",
        hours=1,
        start_date="2090-01-01T00:00:00+00:00",
    )
    cron = await aps.add_scheduled_job(
        None, job_b, "cron", job_id="weekly", day_of_week="wed", hour="16"
    )
    results["descriptions"] = [
        aps._get_trigger_description(x.trigger) for x in (interval, cron)
    ]
    results["decorated"] = (
        scheduler.scheduled_job(
            "cron", id="decorated", replace_existing=False, hour="23"
        )(job_a)
        is job_a
    )
    await aps.shutdown_scheduler()
    await asyncio.sleep(0)
    scheduler.wakeup()
    results["stopped"] = [scheduler.running, listing()]
    await aps.start_scheduler()
    await aps.start_scheduler()
    results["restarted"] = scheduler.running
    if mode == "loader":
        from gsuid_core.models import Message
        from gsuid_core.utils.boardcast.send_msg import send_board_cast_msg
        from plugin_bindings import binding_scope
        from plugin_scheduler import GenerationScheduler, install_scheduler
        from plugin_subscribe import SubscriptionRoute, target_scope
        from port_errors import Unsupported

        owner = ContextVar("fixture_owner", default=None)
        fired = asyncio.get_running_loop().create_future()
        deliveries = []

        async def emit(parts, metadata):
            deliveries.append(parts)

        async def detached():
            body = {"bot_id": "adapter", "messages": [Message("text", "fixture")]}
            try:
                await send_board_cast_msg({"private_msg_dict": {"actor": [body]}, "group_msg_dict": {}})
            except Unsupported:
                fired.set_result(owner.get())
            else:
                fired.set_exception(AssertionError("scheduled job borrowed foreground delivery"))

        token = owner.set("private")
        try:
            route = SubscriptionRoute("ws", "adapter", "self", "direct", "actor", emit)
            with binding_scope("actor", "adapter", True), target_scope(route):
                scheduler.add_job(
                    detached,
                    "date",
                    id="fire",
                    run_date=datetime.now(timezone.utc) + timedelta(milliseconds=35),
                )
                assert await asyncio.wait_for(fired, 5) is None and not deliveries
        finally:
            owner.reset(token)
        other = GenerationScheduler()
        port = install_scheduler(ModuleType("aps"), other)
        other.add_job(
            job_a,
            "date",
            id="other",
            run_date=datetime(2090, 1, 1, tzinfo=timezone.utc),
        )
        scheduler.add_job(
            job_b,
            "date",
            id="other",
            run_date=datetime(2091, 1, 1, tzinfo=timezone.utc),
        )
        assert [x.func for x in port.get_all_aps_job()] == [job_a]
        assert [x.func for x in aps.get_all_aps_job()] == [job_b]
        other.get_job("other").remove()
        assert not port.get_all_aps_job() and scheduler.get_job("other").func is job_b
        try:
            other.add_jobstore("memory", "foreign")
        except Unsupported:
            pass
        else:
            raise AssertionError("unexpected extra job store")
        other.remove_all_jobs()
    await aps.shutdown_scheduler()
    await asyncio.sleep(0)
    return results


def run_contract(script, observe, description):
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--mode", choices=("native", "loader"))
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--reference", type=Path, default=REFERENCE)
    parser.add_argument("--loader-python", type=Path, default=Path(sys.executable))
    parser.add_argument("--worker-sha256")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.mode:
        result = asyncio.run(observe(args.mode, args.archive))
    else:
        result = {"reference": COMMIT}
        with tempfile.TemporaryDirectory(prefix="sayu-aps-") as t:
            root = Path(t)
            archive = root / "worker.pyz"
            blob = args.archive.read_bytes() if args.archive else worker_archive(
                {"package": "Fixture", "prefix": "fx"}
            )
            result["worker_sha256"] = sha256(blob).hexdigest()
            if args.worker_sha256 and args.worker_sha256 != result["worker_sha256"]:
                parser.error("worker digest mismatch")
            archive.write_bytes(blob)
            for mode in ("native", "loader"):
                work = root / mode
                work.mkdir()
                if mode == "native":
                    result.update(copy_reference(args.reference.resolve(), work))
                out = work / "result.json"
                subprocess.run(
                    [
                        sys.executable if mode == "native" else str(args.loader_python.resolve()),
                        "-IB",
                        "-X",
                        "utf8",
                        str(Path(script).resolve()),
                        "--mode",
                        mode,
                        "--archive",
                        str(archive),
                        "--output",
                        str(out),
                    ],
                    cwd=work,
                    timeout=60,
                    check=True,
                )
                result[mode] = json.loads(out.read_bytes())
        if result["native"] != result["loader"]:
            raise AssertionError(result)
    args.output.write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf8"
    )


if __name__ == "__main__":
    run_contract(__file__, observe, __doc__)
