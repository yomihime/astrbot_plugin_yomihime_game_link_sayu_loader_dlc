"""Compare the same statistics plugin on private storage and a native database."""

import asyncio
from contextlib import contextmanager
import json
from pathlib import Path
import sys

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.storage.database_bind_contract import run_contract
from contracts.support.native_contract import offline

FIXTURE = Path(__file__).resolve().parents[3] / "tests/traffic_fixture/TrafficFixture/__init__.py"


async def exercise(plugin, reopen):
    from gsuid_core import data_store, global_val

    folder = global_val.global_val_path
    assert folder.is_dir() and global_val.get_res_path is data_store.get_res_path
    result = await plugin.exercise(reopen)
    result["global_val_path"] = folder.relative_to(data_store.get_res_path()).as_posix()
    return result


async def loader(root, worker, reopen):
    sys.path.insert(0, str(worker))
    import sayu_compat
    from plugin_bindings import binding_scope
    from plugin_runtime import PluginRuntime
    from port_errors import Unsupported
    from service_settings import management_scope

    source, data = root / "source", root / "data"
    sayu_compat.install("TrafficFixture", "fixture", data, source_root=source, runtime_mode="package")
    runtime = PluginRuntime(data)
    with management_scope(writable=True):
        await runtime.start(source, "TrafficFixture")
    from gsuid_core.models import Event

    @contextmanager
    def delivery(actor="owner", adapter="fixture", receiver="one", pm=6, preferences=True):
        event = Event(bot_id=adapter, bot_self_id=receiver, user_id=actor, user_type="direct", user_pm=pm)
        with binding_scope(actor, adapter, True, preferences=preferences), runtime.orm.history.delivery(event):
            yield

    async def denied(call):
        try:
            await call
        except Unsupported:
            return
        raise AssertionError("unauthorized statistics operation succeeded")

    try:
        assert len(runtime.modules) == 1 and not any(runtime.modules.values()), runtime.modules
        assert not runtime.hook_errors
        plugin = sys.modules[next(iter(runtime.modules))]
        read = plugin.CoreDataSummary.get_all_bots
        with delivery():
            result = await exercise(plugin, reopen)
            await denied(plugin.WebUser.get_user_by_email(plugin.ADDRESS))
            await denied(plugin.WebUser.update_name(plugin.ADDRESS, "denied"))
            await denied(asyncio.create_task(read()))
            await denied(asyncio.create_task(plugin.counts.load_all_global_val()))
        for other in (dict(actor="other"), dict(adapter="another"), dict(receiver="two"),
                      dict(pm=1), dict(preferences=False)):
            with delivery(**other):
                assert not await read() and not plugin.bot_val and not plugin.bot_loaded
                assert not plugin.bot_traffic["total_count"]
                assert await plugin.counts.load_all_global_val()
                assert not (await plugin.counts.get_global_val(None, None))["command"]
                if not other.get("preferences", True):
                    plugin.counts.get_platform_val("fixture", "one")["user"] = {"u": {"run": 1}}
                    dirty = (plugin.DataType.USER, "u", "run")
                    plugin.counts.mark_command_dirty("fixture", "one", *dirty)
                    await denied(plugin.counts.save_all_global_val())
                    assert plugin.counts.bot_dirty["fixture"]["one"] == {dirty}
                    assert not await read() and not await plugin.CoreDataAnalysis.select_rows()
        with delivery():
            assert await read() == result["all_bots"]
        await denied(read())
        assert not runtime.orm.owner_files()
    finally:
        await runtime.stop()
    await denied(plugin.counts.load_all_global_val())
    await denied(plugin.WebUser.get_user_by_email(plugin.ADDRESS))
    await denied(plugin.startup.purge_uuid4_command_stats())
    return result


async def phase(mode, worker, reopen):
    sys.addaudithook(offline)
    root = Path.cwd()
    if mode == "native":
        sys.path.insert(0, str(root))
        from gsuid_core.utils.database import base_models as base

        await base.init_database()
        from gsuid_core.utils.database import startup
        from gsuid_core.server import GsServer

        server = GsServer()
        entry, = server.load_plugin(root / "gsuid_core/plugins/TrafficFixture")
        plugin = server.cached_import(*entry)
        await startup.create_core_tables()
        try:
            await plugin.seed()
            await startup.purge_uuid4_command_stats()
            await plugin.inspect_tables()
            result = await exercise(plugin, reopen)
        finally:
            await base.engine.dispose()
    else:
        result = await loader(root, worker, reopen)
    Path("result.json").write_text(json.dumps(result), "utf8")


if __name__ == "__main__":
    run_contract(__file__, FIXTURE, phase, [
        "actor", "adapter", "receiver", "permission", "storage grant", "task", "retirement", "account separation",
        "plugin console table access denied during delivery",
    ])
