"""Check the optional private message archive across two offline process lifetimes."""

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

FIXTURE = Path(__file__).resolve().parents[3] / "tests/history_fixture/HistoryFixture/__init__.py"


async def native(root, reopen):
    sys.path.insert(0, str(root))
    from gsuid_core.utils.database import base_models

    await base_models.init_database()
    from gsuid_core.utils.database import startup
    from gsuid_core.server import GsServer

    server = GsServer()
    entry, = server.load_plugin(root / "gsuid_core/plugins/HistoryFixture")
    plugin = server.cached_import(*entry)
    await startup.create_core_tables()
    try:
        return await plugin.exercise(reopen)
    finally:
        worker = plugin.cache._worker
        if worker:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        await base_models.engine.dispose()


async def denied(call):
    from port_errors import Unsupported

    try:
        await call
    except Unsupported:
        return
    raise AssertionError("out-of-scope cache access succeeded")


async def loader(root, worker, reopen):
    sys.path.insert(0, str(worker))
    import sayu_compat
    from plugin_bindings import binding_scope
    from plugin_runtime import PluginRuntime
    from port_errors import Unsupported
    from service_settings import management_scope

    data, source = root / "data", root / "source"
    sayu_compat.install("HistoryFixture", "fixture", data, source_root=source, runtime_mode="package")
    runtime = PluginRuntime(data)
    with management_scope(writable=True):
        await runtime.start(source, "HistoryFixture")
    history = runtime.orm.history

    @contextmanager
    def delivery(actor="owner", adapter="fixture", receiver="receiver", kind="direct", pm=6,
                 account=False, private=True, preferences=True):
        ev = plugin.Event(bot_id=adapter, bot_self_id=receiver, user_id=actor, user_type=kind, user_pm=pm)
        with binding_scope(actor, adapter, private, preferences=preferences, account_records=account), history.delivery(ev):
            yield

    try:
        assert len(runtime.modules) == 1 and not any(runtime.modules.values()), runtime.modules
        assert not runtime.hook_errors
        plugin = sys.modules[next(iter(runtime.modules))]
        api = plugin.cache
        from gsuid_core.server import on_core_start
        from gsuid_core.startup_info import core_startup_info

        retained = on_core_start(priority=3)
        with delivery(), management_scope(writable=True):
            if reopen:
                # The first read of a reopened database must resume expiry
                # even when no more chat messages arrive in this partition.
                await api.CoreMessageCache.batch_insert([dict(plugin.row("stale", 70), created_at=1)])
                assert await api.cache_size() == 4
                await plugin.wait_for_count(3)
                async with asyncio.timeout(5):
                    while (await api.query_session_stats())[plugin.session]["count"] != 3:
                        await asyncio.sleep(0.02)
            result = await plugin.exercise(reopen)
            await denied(asyncio.create_task(api.cache_size()))
        await denied(api.query_messages(plugin.session, 1))
        for denied_scope in (dict(private=False), dict(preferences=False), dict(kind="group"), dict(account=True)):
            with delivery(**denied_scope):
                await denied(api.cache_size())
                await denied(api.CoreMessageCache.batch_insert([plugin.row("rejected", 100)]))
                try:
                    api.enqueue(plugin.row("rejected", 100))
                except Unsupported:
                    pass
                else:
                    raise AssertionError("accepted an unauthorized queued row")
        for separate in (dict(adapter="other"), dict(receiver="two"), dict(pm=0), dict(actor="other")):
            with delivery(**separate):
                assert not await api.cache_size()
                assert not await api.query_messages(plugin.session, 1)
        with delivery():
            assert await api.cache_size() == result["size"]
        assert not runtime.orm.owner_files()
        if reopen:
            # Both batches are admitted before the writer runs. An account
            # delivery with the same plugin callback must never be archived.
            for actor, account in (("owner", False), ("other", False), ("private", True)):
                with binding_scope(actor, "fixture", True, preferences=True, account_records=account):
                    output = await sayu_compat.dispatch("echo", actor_id=actor, adapter_id="fixture",
                                                        bot_self_id="receiver", conversation_kind="direct")
                    assert output == [{"text": "reply"}]
            for actor in ("owner", "other"):
                with delivery(actor=actor):
                    await plugin.wait_for_count(2)
                    recent = await api.query_session_stats()
                    sid, = recent
                    rows = await api.query_messages(sid, 2)
                    assert [item["content"] for item in rows] == ["echo", "reply"]
                    assert rows[0]["user_id"] == actor
            assert len(list(runtime.orm.root.glob("messages-*.sqlite3"))) == 3  # two owners and the empty schema
        with delivery():
            api.enqueue(plugin.row("pending-at-stop", 100))
    finally:
        await runtime.stop()
    assert history.cache.worker.done() and not history.cache.pending
    await denied(api.cache_size())
    if reopen:
        sayu_compat.install("HistoryFixture", "fixture", data, source_root=source, runtime_mode="package")
        replacement = PluginRuntime(data)
        with management_scope(writable=True):
            await replacement.start(source, "HistoryFixture")
        try:
            from gsuid_core.message_history import cache as current
            from gsuid_core.startup_info import core_startup_info as fresh

            assert current is not api
            assert fresh is not core_startup_info and fresh.duration is not None
            try:
                retained(plugin.echo)
            except Unsupported:
                pass
            else:
                raise AssertionError("retired lifecycle decorator accepted a registration")
            with (binding_scope("owner", "fixture", True, preferences=True),
                  replacement.orm.history.delivery(plugin.event)):
                await denied(api.CoreMessageCache.count_all())
                assert await current.cache_size() == 2
        finally:
            await replacement.stop()
    return result


async def phase(mode, worker, reopen):
    sys.addaudithook(offline)
    root = Path.cwd()
    result = await native(root, reopen) if mode == "native" else await loader(root, worker, reopen)
    Path("result.json").write_text(json.dumps(result), "utf8")


if __name__ == "__main__":
    run_contract(__file__, FIXTURE, phase, [
        "actor", "receiver", "adapter", "permissions", "task", "account exclusion",
        "dispatch capture", "simultaneous owners", "idle expiry", "retirement", "reload",
    ])
