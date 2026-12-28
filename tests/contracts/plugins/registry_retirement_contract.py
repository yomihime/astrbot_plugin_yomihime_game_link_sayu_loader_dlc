"""Compare native in-process detachment with two private worker generations."""

import asyncio
from pathlib import Path
import sys
from unittest import TestCase
from weakref import ref

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.native_contract import offline  # noqa: E402
from contracts.support.paired_worker import compare  # noqa: E402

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


async def exercise(side, worker):
    sys.addaudithook(offline)
    loader = side == "loader"
    sys.path.insert(0, str(worker if loader else Path.cwd()))
    source = Path.cwd() / "gsuid_core/plugins"
    entry = source / PLUGIN / "__init__.py"
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.write_text(FIXTURE, encoding="utf8")
    results = []
    retired = previous = None
    for _ in range(2):
        if loader:
            import sayu_compat
            from plugin_runtime import PluginRuntime
            from port_errors import Unsupported
            from service_settings import management_scope

            data = source.parent / "data"
            sayu_compat.install(PLUGIN, "", data, source_root=source, runtime_mode="package")
            runtime = PluginRuntime(data)
            with management_scope(writable=True):
                await runtime.start(source, PLUGIN)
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
            from gsuid_core.gss import gss
            from gsuid_core.utils.plugins_update import reload_plugin

            declaration, = gss.load_plugin(PLUGIN)
            gss.cached_import(*declaration)

        from gscore_sdk import plugin as sdk
        from gsuid_core import server, sv, trigger_index

        unit = sys.modules["plugins." + PLUGIN]
        hooks = (server.core_start_before_def, server.core_start_def, server.core_shutdown_def)
        callbacks = (unit.before, unit.start, unit.close)
        assert all(any(h.func is callback for h in group) for group, callback in zip(hooks, callbacks))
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
            await runtime.stop()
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


if __name__ == "__main__":
    compare(__file__, exercise, __doc__)
