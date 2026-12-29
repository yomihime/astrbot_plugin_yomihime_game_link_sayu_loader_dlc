"""Check hooks, SDK services and registration retirement across generations."""

import argparse
import asyncio
import inspect
import json
import os
import sys
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from weakref import ref

from contracts.cli import observe_child
from contracts.support.native_contract import ROOT
from contracts.support.reference import COMMIT, REFERENCE, copy_reference
from contracts.support.runtime_fixture import select_side, started_plugin
from contracts.support.worker_cases import denied_call

PLUGIN = "LifeProbe"


FIXTURE = """
from gscore_sdk import Plugin

app = Plugin("LifeProbe", prefix=["zz"])
events = []

@app.on_start_before
async def before():
    events.append("before")

@app.on_start
async def start():
    events.append("start")

@app.on_shutdown
async def close():
    events.append("shutdown")

@app.meta_service("read")
async def read():
    return list(events)

@app.on_command("probe", sv_name="LifeCommand")
async def probe(ctx, ev):
    await ctx.send("ok")
"""


def stage(source, name, body, *, single=False):
    target = source / (name + ".py" if single else name + "/__init__.py")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(body)


def load_native(name):
    from gsuid_core.gss import gss

    (declaration,) = gss.load_plugin(name)
    gss.cached_import(*declaration)


def public_api():
    from gsuid_core import app_life, gss, i18n, logger, server, shutdown, web_app
    from gsuid_core.ai_core.gate import is_ai_enabled
    from gsuid_core.http_trace_middleware import HttpTraceMiddleware
    from gsuid_core.utils.plugins_config.gs_config import core_plugins_config
    from gsuid_core.web_cors_middleware import WebCorsMiddleware

    assert server.core_plugins_config is core_plugins_config
    assert server.discover_and_register_plugin_locales is i18n.discover_and_register_plugin_locales
    assert app_life.app is web_app.app and isinstance(web_app.app, app_life.FastAPI)
    assert app_life.logger is logger.logger and app_life.t is i18n.t
    assert app_life.clean_trace_collector is logger.clean_trace_collector
    assert app_life.HttpTraceMiddleware is HttpTraceMiddleware
    assert app_life.WebCorsMiddleware is WebCorsMiddleware and app_life.is_ai_enabled is is_ai_enabled
    assert app_life.shutdown_event is shutdown.shutdown_event
    api = {"on_bot_connect": str(inspect.signature(gss.gss.on_bot_connect))}
    for phase in ("start_before", "start", "shutdown"):
        for key in ("on_core_" + phase, "core_" + phase + "_execute"):
            method = getattr(server, key)
            assert method.__module__ == server.__name__ and method.__qualname__ == key
            api[key] = str(inspect.signature(method))
            if key.endswith("_execute"):
                assert getattr(app_life, key) is method
    app = app_life.app
    api["docs"] = [app.docs_url, app.redoc_url, app.openapi_url]
    return api


async def observe_hooks(side, worker):
    loader = side == "loader"
    root = select_side("loader" if loader else "native", worker)
    old = None
    cases = {}
    for kind in ("single", "package") if loader else (side,):
        os.environ["GSUID_ENABLE_OPENAPI"] = "YeS" if kind == "package" else "0"
        base = root / (kind if loader else "gsuid_core")
        source = base / "plugins"
        name = "HookProbe"
        stage(
            source,
            name,
            (ROOT / "tests/lifecycle_hook_fixture.py").read_bytes(),
            single=kind == "single",
        )
        generation = started_plugin(source, name, base / "data") if loader else nullcontext()
        async with generation as runtime:
            if loader:
                from service_settings import management_scope

                assert runtime.hook_errors == {"start": "ValueError"}
            from gsuid_core import app_life, server, shutdown
            from gsuid_core.gss import gss

            if not loader:
                load_native(name)
                await server.core_start_before_execute()
                await server.core_start_execute()
            unit = sys.modules["plugins." + name]
            assert unit.started.is_set() and not unit.task.done()
            assert gss.bot_connect_def == {unit.connected}
            api = public_api()
            assert api["docs"] == (
                ["/docs", "/redoc", "/openapi.json"] if kind == "package" else [None] * 3
            )
            if old is not None:
                assert old.shutdown_event is not shutdown.shutdown_event and old.shutdown_event.is_set()
                with management_scope(writable=True):
                    for register in (old.gss.on_bot_connect, old.on_core_start, old.on_core_shutdown):
                        denied_call(register, old.connected)
                assert gss.bot_connect_def == {unit.connected} and not old.gss.bot_connect_def
        if loader:
            assert unit.task.cancelled() and app_life.retired
            assert "plugins." + name not in sys.modules
            old = unit
        else:
            shutdown.shutdown_event.set()
            await server.core_shutdown_execute()
            # The native process ends after shutdown. An in-process worker
            # must drain this peer before returning control to its next owner.
            unit.task.cancel()
            await asyncio.gather(unit.task, return_exceptions=True)
        assert unit.events == [
            ["sync", True],
            ["async", True],
            ["failure", False],
            ["shutdown", True],
            ["retired", True],
        ]
        cases[kind] = {"api": api, "events": unit.events}
    return cases


def run_case(parser):
    parser.worker()
    parser.loader_python()
    parser.paths("output")
    parser.add_argument("--side", choices=("loader", "single", "package"), help=argparse.SUPPRESS)
    args = parser.parse_args()
    worker = parser.verified_worker(args)
    if args.side:
        report = asyncio.run(observe_hooks(args.side, worker))
    else:
        report = {"reference": COMMIT, "worker_sha256": args.worker_sha256, "native": {}, "loader": {}}
        with TemporaryDirectory(prefix="sayu-hooks-") as tmp:
            for side in ("single", "package", "loader"):
                work = Path(tmp) / side
                work.mkdir()
                if side != "loader":
                    report.update(copy_reference(REFERENCE, work))
                exe = args.loader_python.resolve() if side == "loader" else sys.executable
                output = work / "observed.json"
                report["loader" if side == "loader" else "native"].update(
                    observe_child(
                        exe,
                        "--worker",
                        worker,
                        "--worker-sha256",
                        args.worker_sha256,
                        "--side",
                        side,
                        output=output,
                        cwd=work,
                        timeout=90,
                    )
                )
        assert report["native"] == report["loader"]
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")


async def exercise_registry_retirement(side, worker):
    loader = side == "loader"
    root = select_side(side, worker)
    source = root / "gsuid_core/plugins"
    stage(source, PLUGIN, FIXTURE.encode("utf8"))
    results = []
    retired = previous = None
    for _ in range(2):
        generation = nullcontext()
        if loader:
            import sayu_compat
            from port_errors import Unsupported

            generation = started_plugin(source, PLUGIN, source.parent / "data", runtime_mode="package")
        async with generation as runtime:
            if loader:
                with TestCase().assertRaises(Unsupported):
                    runtime.registry_scope.retire()
                if retired is not None:
                    old_scope, old_sv, old_index, old_sdk = retired
                    routes = sayu_compat.registered_triggers()
                    old_scope.retire()
                    old_sv._retire_services()
                    assert sayu_compat.registered_triggers() == routes
                    with TestCase().assertRaises(Unsupported):
                        old_index.reset_trigger_index()
                    with TestCase().assertRaises(Unsupported):
                        old_sdk.get_local_meta_service(PLUGIN, "read")
            else:
                from gsuid_core.utils.plugins_update import reload_plugin

                load_native(PLUGIN)

            from gscore_sdk import plugin as sdk
            from gsuid_core import server, sv, trigger_index

            unit = sys.modules["plugins." + PLUGIN]
            hooks = (server.core_start_before_def, server.core_start_def, server.core_shutdown_def)
            callbacks = (unit.before, unit.start, unit.close)
            assert all(
                any(h.func is callback for h in group) for group, callback in zip(hooks, callbacks)
            )
            if not loader:
                await reload_plugin._run_plugin_start_before_hooks(PLUGIN)
                assert reload_plugin._schedule_plugin_start_hooks(PLUGIN, prepare_db=False)
                await reload_plugin._get_loop_state(asyncio.get_running_loop()).start_tasks[PLUGIN]
            assert sdk.get_registered_sdk_plugins()[PLUGIN] is unit.app
            assert sdk.get_local_meta_service(PLUGIN, "read") is unit.read
            assert await unit.read() == ["before", "start"]
            services = sv.SL.lst
            owners = sv.SL.plugins
            details = sv.SL.detail_lst
            owner = owners[PLUGIN]
            command = services["LifeCommand"]
            assert command.is_initialized and command in details[owner]
            assert services[PLUGIN].plugins is owner
            if previous is not None:
                assert command is not previous and not previous.is_initialized
            if loader:
                cached = ref(trigger_index.get_trigger_index())
                assert cached() is not None
        if loader:
            assert cached() is None
            retired = runtime.registry_scope, sv, trigger_index, sdk
            assert not sayu_compat.registered_triggers()
        else:
            _, detached = reload_plugin._detach_plugin_registrations(PLUGIN)
            await reload_plugin._run_shutdown_hooks(PLUGIN, detached)
            reload_plugin._purge_plugin_modules(PLUGIN)
        assert unit.events == ["before", "start", "shutdown"]
        assert not any(h.func in callbacks for group in hooks for h in group)
        assert PLUGIN not in sdk._REGISTERED_PLUGINS
        assert (PLUGIN, "read") not in sdk._LOCAL_META_SERVICES
        assert PLUGIN not in services and "LifeCommand" not in services
        assert PLUGIN not in owners and owner not in details and not command.is_initialized
        assert "plugins." + PLUGIN not in sys.modules
        results.append({"events": unit.events, "initialized": command.is_initialized})
        previous = command
    return {"generations": results}
