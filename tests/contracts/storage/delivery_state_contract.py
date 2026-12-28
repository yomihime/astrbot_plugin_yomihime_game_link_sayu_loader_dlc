"""Check traffic statistics and private history across two database lifetimes."""

import asyncio
import json
import sys
from contextlib import contextmanager
from functools import partial
from pathlib import Path

from contracts.storage.database_bind_contract import run_contract
from contracts.support.runtime_fixture import select_side, started_plugin
from contracts.support.worker_cases import denied, denied_call

TRAFFIC = Path(__file__).resolve().parents[3] / "tests/traffic_fixture/TrafficFixture/__init__.py"
HISTORY = Path(__file__).resolve().parents[3] / "tests/history_fixture/HistoryFixture/__init__.py"


async def statistics(plugin, reopen):
    from gsuid_core import data_store, global_val

    folder = global_val.global_val_path
    assert folder.is_dir() and global_val.get_res_path is data_store.get_res_path
    result = await plugin.exercise(reopen)
    result["global_val_path"] = folder.relative_to(data_store.get_res_path()).as_posix()
    return result


async def native(fixture, root, reopen):
    from gsuid_core.utils.database import base_models

    await base_models.init_database()
    try:
        from gsuid_core.server import GsServer
        from gsuid_core.utils.database import startup

        server = GsServer()
        (entry,) = server.load_plugin(root / "gsuid_core/plugins" / fixture.parent.name)
        plugin = server.cached_import(*entry)
        await startup.create_core_tables()
        if fixture == TRAFFIC:
            await plugin.seed()
            await startup.purge_uuid4_command_stats()
            await plugin.inspect_tables()
            return await statistics(plugin, reopen)
        try:
            return await plugin.exercise(reopen)
        finally:
            writer = plugin.cache._worker
            if writer:
                writer.cancel()
                await asyncio.gather(writer, return_exceptions=True)
    finally:
        await base_models.engine.dispose()


@contextmanager
def deliver(
    history,
    event_type,
    receiver,
    *,
    actor="owner",
    adapter="fixture",
    kind="direct",
    pm=6,
    account=False,
    private=True,
    preferences=True,
):
    from plugin_bindings import binding_scope

    event = event_type(bot_id=adapter, bot_self_id=receiver, user_id=actor, user_type=kind, user_pm=pm)
    with (
        binding_scope(actor, adapter, private, preferences=preferences, account_records=account),
        history.delivery(event),
    ):
        yield


async def traffic_counts(plugin, delivery, reopen):
    read = plugin.CoreDataSummary.get_all_bots
    with delivery():
        result = await statistics(plugin, reopen)
        await denied(plugin.WebUser.get_user_by_email(plugin.ADDRESS))
        await denied(plugin.WebUser.update_name(plugin.ADDRESS, "denied"))
        await denied(asyncio.create_task(read()))
        await denied(asyncio.create_task(plugin.counts.load_all_global_val()))
    for other in (
        dict(actor="other"),
        dict(adapter="another"),
        dict(receiver="two"),
        dict(pm=1),
        dict(preferences=False),
    ):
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
    return result


async def history_rows(runtime, plugin, delivery, reopen):
    import sayu_compat
    from plugin_bindings import binding_scope
    from service_settings import management_scope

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
    for denied_scope in (
        dict(private=False),
        dict(preferences=False),
        dict(kind="group"),
        dict(account=True),
    ):
        with delivery(**denied_scope):
            await denied(api.cache_size())
            await denied(api.CoreMessageCache.batch_insert([plugin.row("rejected", 100)]))
            denied_call(api.enqueue, plugin.row("rejected", 100))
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
                output = await sayu_compat.dispatch(
                    "echo",
                    actor_id=actor,
                    adapter_id="fixture",
                    bot_self_id="receiver",
                    conversation_kind="direct",
                )
                assert output == [{"text": "reply"}]
        for actor in ("owner", "other"):
            with delivery(actor=actor):
                await plugin.wait_for_count(2)
                recent = await api.query_session_stats()
                (sid,) = recent
                rows = await api.query_messages(sid, 2)
                assert [item["content"] for item in rows] == ["echo", "reply"]
                assert rows[0]["user_id"] == actor
        assert (
            len(list(runtime.orm.root.glob("messages-*.sqlite3"))) == 3
        )  # two owners and the empty schema
    with delivery():
        api.enqueue(plugin.row("pending-at-stop", 100))

    return result, retained, core_startup_info


async def loader(fixture, root, reopen):
    from plugin_bindings import binding_scope

    start = partial(
        started_plugin,
        root / "source",
        fixture.parent.name,
        root / "data",
        "fixture",
        runtime_mode="package",
    )
    async with start() as runtime:
        assert len(runtime.modules) == 1 and not any(runtime.modules.values()), runtime.modules
        assert not runtime.hook_errors
        plugin = sys.modules[next(iter(runtime.modules))]
        history = runtime.orm.history
        if fixture == TRAFFIC:
            from gsuid_core.models import Event

            delivery = partial(deliver, history, Event, receiver="one")
            result = await traffic_counts(plugin, delivery, reopen)
            assert not runtime.orm.owner_files()
        else:
            delivery = partial(deliver, history, plugin.Event, receiver="receiver")
            result, retained, core_startup_info = await history_rows(runtime, plugin, delivery, reopen)

    if fixture == TRAFFIC:
        await denied(plugin.counts.load_all_global_val())
        await denied(plugin.WebUser.get_user_by_email(plugin.ADDRESS))
        await denied(plugin.startup.purge_uuid4_command_stats())
        return result

    api = plugin.cache
    assert history.cache.worker.done() and not history.cache.pending
    await denied(api.cache_size())
    if reopen:
        async with start() as replacement:
            from gsuid_core.message_history import cache as current
            from gsuid_core.startup_info import core_startup_info as fresh

            assert current is not api
            assert fresh is not core_startup_info and fresh.duration is not None
            denied_call(retained, plugin.echo)
            with (
                binding_scope("owner", "fixture", True, preferences=True),
                replacement.orm.history.delivery(plugin.event),
            ):
                await denied(api.CoreMessageCache.count_all())
                assert await current.cache_size() == 2
    return result


async def phase(fixture, mode, worker, reopen):
    root = select_side(mode, worker)
    observe = native if mode == "native" else loader
    result = await observe(fixture, root, reopen)
    Path("result.json").write_text(json.dumps(result), "utf8")


def run_traffic(parser):
    run_contract(
        parser,
        TRAFFIC,
        partial(phase, TRAFFIC),
        [
            "actor",
            "adapter",
            "receiver",
            "permission",
            "storage grant",
            "task",
            "retirement",
            "account separation",
            "plugin console table access denied during delivery",
        ],
    )


def run_history_cache(parser):
    run_contract(
        parser,
        HISTORY,
        partial(phase, HISTORY),
        [
            "actor",
            "receiver",
            "adapter",
            "permissions",
            "task",
            "account exclusion",
            "dispatch capture",
            "simultaneous owners",
            "idle expiry",
            "retirement",
            "reload",
        ],
    )
