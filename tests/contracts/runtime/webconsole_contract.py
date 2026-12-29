"""Exercise private WebConsole jobs and model overrides without adding routes."""

import asyncio
import sys
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import replace
from datetime import datetime
from inspect import signature
from typing import get_args
from unittest import TestCase
from unittest.mock import patch

from contracts.support.runtime_fixture import installed_runtime, select_side


@asynccontextmanager
async def console(root, expected):
    import game_profile

    assert game_profile.OFFLINE and game_profile.PACKAGE == expected
    async with installed_runtime(
        root, expected, root / "data", source_root=root, runtime_mode="package"
    ) as runtime:
        from gsuid_core.webconsole.app_app import app

        routes = list(app.routes)
        yield runtime, app, routes
        assert app.routes == routes


def probes(script="tests/contracts/runtime/webconsole_contract.py::scheduler_api"):
    return (
        (
            "webconsole.scheduler_api",
            script,
            (
                "SchedulerAction SchedulerActionResult SchedulerJobRow SchedulerJobsMeta SchedulerJobsResponse "
                "SchedulerActionResponse get_job_description collect_scheduler_jobs apply_scheduler_action "
                "get_scheduler_jobs run_scheduler_job pause_scheduler_job resume_scheduler_job delete_scheduler_job"
            ),
        ),
    )


async def check_jobs(api):
    from gsuid_core.aps import scheduler

    assert api.scheduler is scheduler
    assert get_args(api.SchedulerAction) == ("run", "pause", "resume", "delete")
    assert get_args(api.SchedulerActionResult) == ("ok", "missing")
    handlers = [
        api.run_scheduler_job,
        api.pause_scheduler_job,
        api.resume_scheduler_job,
        api.delete_scheduler_job,
    ]
    for handler in [api.get_scheduler_jobs, *handlers]:
        dependency = signature(handler).parameters["_user"].default.dependency
        assert dependency is (
            api.require_auth if handler is api.get_scheduler_jobs else api.require_admin
        )
    foreground = ContextVar("management_caller", default=None)
    executed = asyncio.get_running_loop().create_future()

    async def tick():
        """Blue signal"""
        executed.set_result(foreground.get())

    scheduler.start(paused=True)
    once = scheduler.add_job(
        tick, "date", id="once", name="Single", run_date="2090-01-02T00:00:00+00:00"
    )
    scheduler.add_job(
        tick, "interval", id="cycle", name="Repeat", minutes=75, start_date="2091-01-02T00:00:00+00:00"
    )
    weekly = scheduler.add_job(
        lambda: None,
        "cron",
        id="weekly",
        name="Blue calendar",
        year=2092,
        day_of_week="wed",
        hour=14,
        minute=30,
    )
    assert api.get_job_description(once) == "Blue signal" and api.get_job_description(weekly) == ""
    rows = api.collect_scheduler_jobs()
    assert [row["id"] for row in rows] == ["once", "cycle", "weekly"]
    assert all(row.keys() == api.SchedulerJobRow.__required_keys__ for row in rows)
    assert api.apply_scheduler_action("cycle", "pause") == "ok"
    pages = [
        await api.get_scheduler_jobs(None, search=term, limit=limit, offset=offset)
        for term, limit, offset in (
            (None, None, 0),
            ("  SIGNAL ", 1, 0),
            ("blue", 2, 1),
            ("absent", 1, 0),
        )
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
    assert (
        scheduler.get_job("cycle") is None
        and api.apply_scheduler_action("cycle", "delete") == "missing"
    )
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
    assert all(
        result.keys() == api.SchedulerActionResponse.__required_keys__ and result["status"] == 0
        for result in actions
    )
    return dict(
        rows=rows, pages=pages, actions=actions, missing=missing, final=api.collect_scheduler_jobs()
    )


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


async def exercise_scheduler_api(side, worker):
    root = select_side(side, worker)
    if side == "native":
        from gsuid_core.aps import shutdown_scheduler
        from gsuid_core.webconsole import scheduler_api

        try:
            result = await check_jobs(scheduler_api)
            assert "gsuid_core.runtime_bridge.supervisor" not in sys.modules
            return result
        finally:
            await shutdown_scheduler()
            await asyncio.sleep(0)

    from port_errors import Unsupported
    from service_settings import management_scope

    async with console(root, "SdkProbe") as (runtime, app, routes):
        from gsuid_core.runtime_bridge import supervisor

        with patch.object(
            supervisor, "get_plugin_supervisor", side_effect=AssertionError("supervisor used")
        ) as rpc:
            from gsuid_core.webconsole import scheduler_api

            assert app.routes == routes and not runtime.scheduler.running
            with management_scope(writable=True):
                result = await check_jobs(scheduler_api)
            await restrictions(scheduler_api, runtime)
            rpc.assert_not_called()
    with TestCase().assertRaises(Unsupported):
        await scheduler_api.get_scheduler_jobs(None)
    with TestCase().assertRaises(Unsupported):
        await scheduler_api.run_scheduler_job(None, "weekly")
    assert not runtime.scheduler.running
    return result


async def check_models(owner):
    from gsuid_core.ai_core import resource, session_logger
    from gsuid_core.ai_core.agent_node import (
        AgentNode,
        register_agent_node,
        unregister_agent_node,
    )
    from gsuid_core.ai_core.configs import models
    from gsuid_core.ai_core.configs.ai_config import ai_config
    from gsuid_core.ai_core.configs.provider_config_manager import provider_manager
    from gsuid_core.webconsole import ai_task_models_api as api
    from gsuid_core.webconsole.provider_config_api import set_task_config

    for key in ("AI_SESSION_LOGS_PATH", "AI_SUBAGENT_LOGS_PATH", "AI_SESSION_IMAGES_PATH"):
        assert getattr(session_logger, key) == getattr(resource, key)

    for name in ("Primary", "Backup", "Fast", "New"):
        provider_manager("openai").get_config(name)
    for level, name in (("high", "Primary"), ("low", "Backup")):
        assert ai_config.set_config(f"{level}_level_provider_config_name", "openai++" + name)

    snap = await api.set_ai_task_model("subagent", api.TaskOverrideBody(primary="Primary"))
    graph = snap["data"]["graph"]
    assert graph["edges"]["subagent"] != "slot_high"
    assert models.save_task_model_overrides(
        {
            "image_understand": models.TaskModelOverride("openai++Fast", ""),
            "uninstalled": models.TaskModelOverride("@low", ""),
        }
    )
    child = "capability_agent:helper"
    register_agent_node(
        AgentNode(
            node_id="helper",
            display_name="Helper",
            prompt="test",
            when_to_use="test",
            source="plugin",
            plugin=owner,
        )
    )
    try:
        body = api.TaskGraphBody(
            nodes=[
                api.TaskGraphNodeIn(id="a", primary="Primary", role="high"),
                api.TaskGraphNodeIn(id="b", primary="Backup", role="low"),
                api.TaskGraphNodeIn(id="c", primary="Fast", pos={"x": 10, "y": -5}),
            ],
            edges={
                "chat": "a",
                "turn_router": "b",
                "subagent": "b",
                "eval_judge": "a",
                "autonomy": "a",
                "scheduled_task": "c",
                child: "b",
            },
            split_subagents=[child],
            task_positions={"subagent": {"x": 20, "y": 30}},
        )
        saved = await api.save_ai_task_model_graph(body)
        assert saved["status"] == 0
        overrides = models.get_task_model_overrides()
        assert overrides["subagent"].primary == overrides[child].primary == "@low"
        assert overrides["eval_judge"].primary == "@high" and "autonomy" not in overrides
        assert overrides["scheduled_task"].primary == "openai++Fast"
        assert overrides["image_understand"].primary == "openai++Fast"
        assert "uninstalled" in saved["data"]["orphans"]
        assert (await set_task_config("low", {"config_name": "New"}))["status"] == 0
        assert models.resolve_task_route("high", "subagent").primary == "openai++New"
        assert models.resolve_task_route("high", "scheduled_task").primary == "openai++Fast"
        stored = models.get_task_model_graph()
        assert next(n for n in stored.nodes if n.id == "b").primary == "openai++New"
        edges = dict(stored.edges)
        del edges["scheduled_task"]
        assert models.save_task_model_graph(replace(stored, edges=edges))
        read = (await api.get_ai_task_models())["data"]
        assert read["graph"]["edges"]["scheduled_task"] == "c"
        errors = [
            await api.set_ai_task_model("image_understand", api.TaskOverrideBody(primary="Fast")),
            await api.save_ai_task_model_graph(api.TaskGraphBody(nodes=body.nodes * 2)),
            await api.set_ai_task_model("chat", api.TaskOverrideBody(primary="Missing")),
        ]
        assert all(item["status"] == 1 for item in errors)
        assert (await api.get_ai_task_models())["data"] == read
        updated = await api.set_ai_task_model(child, api.TaskOverrideBody(primary="Fast"))
        assert updated["data"]["graph"]["edges"][child] == "c"
        assert models.get_task_model_overrides()[child].primary == "openai++Fast"
        cleared = await api.clear_ai_task_model("subagent")
        assert "subagent" not in models.get_task_model_overrides()
        reset = await api.clear_all_ai_task_models()
        assert models.get_task_model_graph() is None and not models.get_task_model_overrides()
        return dict(
            initial=graph,
            saved=saved["data"],
            read=read,
            errors=errors,
            cleared=cleared["data"]["graph"],
            reset=reset["data"]["graph"],
        )
    finally:
        unregister_agent_node("helper")


async def exercise_task_models(side, worker):
    root = select_side(side, worker)
    if side == "native":
        return await check_models("LocalTools")

    from port_errors import Unsupported
    from service_settings import management_scope

    async with console(root, "LocalTools") as (_, app, routes):
        with management_scope(writable=True):
            result = await check_models("LocalTools")
        from gsuid_core.webconsole import ai_task_models_api as api
        from gsuid_core.webconsole import provider_config_api as slots

        assert app.routes == routes
        with management_scope():
            before = await api.get_ai_task_models()
            forged = {"user": {"role": "admin"}}
            for fn, args in (
                (api.set_ai_task_model, ("subagent", api.TaskOverrideBody(primary="@low"))),
                (api.save_ai_task_model_graph, (api.TaskGraphBody(nodes=[]),)),
                (api.clear_ai_task_model, ("subagent",)),
                (api.clear_all_ai_task_models, ()),
                (slots.set_task_config, ("low", {"config_name": "Fast"})),
                (slots.get_task_config, ("low",)),
                (slots.get_config_detail, ("openai", "Primary")),
                (
                    slots.create_or_update_config,
                    ("openai", "Primary", {"config": {"model_name": "other"}}),
                ),
                (slots.delete_config, ("openai", "Primary")),
                (slots.probe_vertex_models, (slots.VertexProbeRequest(api_key="local"),)),
            ):
                with TestCase().assertRaises(Unsupported):
                    await fn(*args, forged)
            assert await api.get_ai_task_models() == before
    with TestCase().assertRaises(Unsupported):
        await api.get_ai_task_models()
    return result
