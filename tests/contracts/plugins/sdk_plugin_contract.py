"""Run one unchanged SDK plugin through registration, delivery, storage and shutdown."""

import asyncio
from base64 import b64decode
import json
from pathlib import Path
import sys
from unittest import TestCase

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.native_contract import offline  # noqa: E402
from contracts.support.paired_worker import compare  # noqa: E402

PLUGIN = "SdkProbe"
INPUTS = [("alice", "zzcount first"), ("bob", "zzadd second"), ("alice", "zzcount third"), ("alice", "zzquote")]


def identity(i, user, *, group=False):
    return dict(actor_id=user, adapter_id="probe", bot_self_id="receiver", group_id="room" if group else "",
                conversation_kind="group" if group else "direct", message_id=f"message-{i}")


def normalize(segment):
    kind, value = segment["type"], segment["data"]
    if kind == "reply":
        return {"quote_command": value}
    if kind == "image":
        value = value.removeprefix("base64://")
    return {kind: value}


async def native_messages(inputs=INPUTS, *, group_last=True):
    from gsuid_core.bot import _Bot
    from gsuid_core.handler import handle_event
    from gsuid_core.models import Message, MessageReceive
    from starlette.websockets import WebSocketState

    frames = []

    class Socket:
        application_state = WebSocketState.CONNECTED

        async def send_bytes(self, data):
            packet = json.loads(data)
            assert (packet["target_type"], packet["target_id"]) == (
                e["conversation_kind"], e["group_id"] or e["actor_id"],
            )
            # The adapter serializes the group both as a target and as a
            # trailing routing segment. YGL binds it on the command route.
            content = packet["content"]
            if e["group_id"]:
                *content, target = content
                assert (target["type"], target["data"]) == ("group", e["group_id"])
            frames.append([normalize(s) for s in content])

    bot = _Bot("probe", Socket())
    bot.start_send_worker()
    process = asyncio.create_task(bot._process())
    try:
        async with asyncio.timeout(20):
            for i, (user, command) in enumerate(inputs):
                e = identity(i, user, group=group_last and i == len(inputs) - 1)
                await handle_event(bot, MessageReceive(
                    bot_id=e["adapter_id"], bot_self_id=e["bot_self_id"], user_id=user,
                    user_type=e["conversation_kind"], group_id=e["group_id"] or None, user_pm=6, msg_id=e["message_id"],
                    content=[Message("text", command)],
                ))
                await bot.queue.join()
                await bot._send_queue.join()
    finally:
        process.cancel()
        bot._send_task.cancel()
        await asyncio.gather(process, bot._send_task, return_exceptions=True)
    return frames


async def loader_messages():
    import game_profile
    from port_errors import Unsupported
    from sayu_compat import dispatch
    from sayu_api.delivery import delivery_scope
    from target_transport import current_reply
    from gsuid_core.utils.database.bind import core_db
    from sqlalchemy import select

    unit = sys.modules["plugins." + PLUGIN]

    async def denied_write(bind):
        with TestCase().assertRaises(Unsupported):
            async with bind.write_session():
                raise AssertionError("database write escaped the owning command")

    frames = []
    for i, (user, command) in enumerate(INPUTS):
        event = identity(i, user, group=i == len(INPUTS) - 1)
        private = event["conversation_kind"] == "direct"
        request = dict(event=event, ordered_reply=True, owner_action=private, public_command=not private,
                       private_image=private, capability_id="direct" if private else "query")
        with delivery_scope(game_profile, request):
            route = current_reply()
            assert (route.kind, route.group) == (event["conversation_kind"], event["group_id"])
            await denied_write(core_db)
            if private:
                await asyncio.create_task(denied_write(unit.db))
                if i == 0:
                    await check_tables(unit, user)
            else:
                await denied_write(unit.db)
            result = await dispatch(command, **event)
            if private:
                async with unit.db.read_session() as session:
                    actors = await session.scalars(select(unit.hits.c.actor))
                    assert set(actors) == {user}
            assert [part for frame in route.frames for part in frame] == result
            for frame in route.frames:
                frames.append([
                    {"quote_command": route.message} if segment == {"quote_command": True} else segment
                    for segment in frame
                ])
    return frames


async def check_tables(unit, user):
    from plugin_bindings import binding_scope
    from port_errors import Unsupported
    from sqlalchemy import select

    denied = TestCase().assertRaises
    for begin in (unit.db.write_session, unit.db.async_maker.begin, unit.db.engine.begin):
        for model in (unit.Alerts, unit.Bookmark):
            with denied(Unsupported):
                async with begin() as session:
                    await session.execute(model.__table__.delete())
    with denied(Unsupported):
        await unit.Bookmark.read(user, "probe", "book")
    with binding_scope(user, "probe", True, uid_read=False):
        with denied(Unsupported):
            async with unit.db.read_session() as session:
                await session.scalar(select(unit.Bookmark.chapter))
    with binding_scope(user, "probe", True, account_records=True):
        if await unit.Bookmark.read(user, "probe", "book") is None:
            await unit.Bookmark.save(user, "probe", "book", 3)
        assert await unit.Bookmark.read(user, "probe", "book") == 3
        with denied(Unsupported):
            await unit.Bookmark.save("other", "probe", "book", 5)


def catalog(unit):
    import msgspec
    from gscore_sdk import Event, Message
    from gscore_sdk.plugin import get_registered_sdk_plugins
    from gsuid_core import models
    from gsuid_core.aps import scheduler
    from gsuid_core.data_store import get_res_path

    assert models.Event is Event and models.Message is Message
    assert get_registered_sdk_plugins()[PLUGIN] is unit.app
    assert unit.owner == PLUGIN
    assert [job.id for job in scheduler.get_jobs() if job.id.startswith(PLUGIN + ":")] == [PLUGIN + ":tick"]
    result = msgspec.to_builtins(unit.app.build_catalog())
    # Absolute package data roots differ between processes.
    root = get_res_path()
    result["local_db_binds"] = {
        k: Path(path).relative_to(root).as_posix() for k, path in result["local_db_binds"].items()
    }
    for cfg in result["config_groups"]:
        cfg["config_path"] = Path(cfg["config_path"]).relative_to(root).as_posix()
    return result


def remove_registration():
    from gscore_sdk.plugin import get_local_meta_service, get_registered_sdk_plugins, unregister_sdk_plugin
    from gsuid_core.aps import scheduler
    from gsuid_core.utils.plugins_config.gs_config import all_config_list

    unregister_sdk_plugin(PLUGIN.upper())
    assert PLUGIN not in get_registered_sdk_plugins()
    assert get_local_meta_service(PLUGIN, "record") is None
    assert get_local_meta_service("Formatter", "render") is not None
    assert "SdkCounts" not in all_config_list
    assert not any(job.id.startswith(PLUGIN + ":") for job in scheduler.get_jobs())
    unregister_sdk_plugin("Formatter")


def check_frames(unit, frames, hits):
    assert len(frames) == len(INPUTS), frames
    for i, value in enumerate(hits):
        body = frames[i]
        assert body[0] == {"text": f"value={value}"} and b64decode(body[1]["image"]) == unit.pixel
    assert frames[-1] == [{"quote_command": f"message-{len(hits)}"}, {"text": "complete"}], frames[-1]


async def native(_source):
    from gsuid_core import server, shutdown
    from gsuid_core.gss import gss
    from gsuid_core.utils.database import base_models

    await base_models.init_database()
    from gsuid_core.utils.database.startup import ensure_core_database_tables

    await ensure_core_database_tables()
    entry, = gss.load_plugin(PLUGIN)
    assert gss.cached_import(*entry) is not None
    unit = sys.modules["plugins." + PLUGIN]
    await server.core_start_before_execute()
    await server.core_start_execute()
    try:
        data = catalog(unit)
        frames = await native_messages()
        check_frames(unit, frames, (2, 2, 4))
        remove_registration()
    finally:
        shutdown.shutdown_event.set()
        await server.core_shutdown_execute()
        await unit.db.dispose()
        await base_models.engine.dispose()
    return dict(catalog=data, frames=frames, events=unit.events)


async def restricted_registration(unit):
    from gscore_sdk import Plugin, meta_service
    from gscore_sdk.plugin import get_registered_sdk_plugins
    from gsuid_core.aps import scheduler
    from gsuid_core.gss import gss
    from gsuid_core.server import on_core_start
    from gsuid_core.sv import SV
    from port_errors import Unsupported
    from service_settings import management_scope

    job = scheduler.get_job(PLUGIN + ":tick")
    register = unit.app.meta_service("later")
    alias = meta_service(PLUGIN, "external")
    trigger = unit.app.on_command("later")
    before = get_registered_sdk_plugins().copy()
    connect = gss.on_bot_connect
    callbacks = gss.bot_connect_def.copy()
    with management_scope(service_read=True):
        get_registered_sdk_plugins().clear()
        assert get_registered_sdk_plugins() == before
        for action in (
            lambda: Plugin("intruder"), lambda: SV("intruder"),
            lambda: register(unit.render), lambda: alias(unit.render),
            lambda: trigger(unit.render), lambda: unit.app.on_start(unit.opened),
            lambda: connect(unit.opened),
            lambda: on_core_start(unit.opened), scheduler.pause, scheduler.remove_all_jobs,
            job.remove, job.pause, lambda: job.modify(name="late"),
            lambda: scheduler.add_job(unit.tick, "interval", hours=1),
        ):
            with TestCase().assertRaises(Unsupported):
                action()

        async def later():
            with TestCase().assertRaises(Unsupported):
                register(unit.render)
            with TestCase().assertRaises(Unsupported):
                gss.on_bot_connect(unit.opened)

        task = asyncio.create_task(later())
    await task
    assert gss.bot_connect_def == callbacks
    assert scheduler.get_job(job.id) is job
    assert "later" not in unit.app._services


async def broken_sibling(source):
    import sayu_compat
    from plugin_runtime import PluginRuntime
    from service_settings import management_scope

    data = source.parent / "sibling-data"
    directory = source / PLUGIN
    (source / "_sdk_external.py").write_text("marker = object()\n", encoding="utf8")
    (directory / "__full__.py").touch()
    (directory / "__init__.py").write_text("""
from gscore_sdk import ConfigField, Plugin, TypedConfig
from gsuid_core.utils.plugins_config.gs_config import all_config_list

app = Plugin('SdkProbe')
cfg = app.attach_config(TypedConfig(app.name, {'n': ConfigField('n', '', 1)}))
view = all_config_list[app.name]
from . import stable
events = stable.events

@app.cron('tick', 'interval', hours=1)
async def tick(): pass
""", encoding="utf8")
    (directory / "stable.py").write_text("""
from . import app
events = []

@app.on_start
async def started(): events.append('started')

@app.meta_service('read')
async def read(): return 'ready'

@app.on_command('read')
async def good(ctx, ev): await ctx.send('ready')
""", encoding="utf8")
    (directory / "helper.py").write_text("""
from . import app, stable

@app.on_command('helper')
async def command(ctx, ev): await ctx.send('helper ready')

@app.meta_service('helper')
async def read(): return 'helper ready'

@app.on_shutdown
async def shutdown(): stable.events.append('helper stopped')
""", encoding="utf8")
    broken = directory / "broken"
    broken.mkdir()
    (broken / "__init__.py").write_text("""
from pathlib import Path
from gscore_sdk import ConfigField, Plugin, TypedConfig, meta_service
from gscore_sdk.plugin import get_registered_sdk_plugins
from gsuid_core.gss import gss
from plugins.SdkProbe.SdkProbe import helper, stable
import _sdk_external

if Path(__file__).with_name('nested').exists():
    declaration = next(d for d in gss.load_plugin('SdkProbe') if d[0].endswith('.nested'))
    nested = gss.cached_import(*declaration)
    if not Path(__file__).with_name('retry').exists():
        raise ValueError('nested rollback')

app = get_registered_sdk_plugins()['SdkProbe']
new = Plugin('Orphan')
app.attach_config(TypedConfig(app.name, {'n': ConfigField('n', '', 2)}))

@app.meta_service('read')
@meta_service('Orphan', 'bad')
async def wrong(): return 'replacement'

@app.on_start
async def late():
    app.meta_service('read')(wrong)

@gss.on_bot_connect
@app.on_start_before
@app.on_shutdown
@app.cron('tick', 'interval', hours=2)
async def extra(): pass

@app.on_command('read')
@new.on_command('orphan')
async def command(ctx, ev): await ctx.send('replacement')

if not Path(__file__).with_name('retry').exists():
    new.database()
    raise ValueError('broken entry')
""", encoding="utf8")
    sayu_compat.install(PLUGIN, "", data, source_root=source, runtime_mode="package")
    runtime = PluginRuntime(data)
    with management_scope(writable=True):
        await runtime.start(source, PLUGIN)
    try:
        from gscore_sdk.plugin import get_registered_sdk_plugins, get_local_meta_service
        from gsuid_core.aps import scheduler
        from gsuid_core.gss import gss
        from gsuid_core.sv import SL, config_plugins
        from gsuid_core.utils.database import iter_database_binds
        from gsuid_core.utils.plugins_config.gs_config import all_config_list

        assert runtime.modules == {
            "plugins.SdkProbe.SdkProbe": None, "plugins.SdkProbe.broken": "ValueError",
        }, runtime.modules
        assert "Orphan" not in get_registered_sdk_plugins()
        assert get_local_meta_service("Orphan", "bad") is None
        assert await get_local_meta_service(PLUGIN, "read")() == "ready"
        assert await runtime.sdk.supervisor.call_plugin_service(PLUGIN, "read", {}) == "ready"
        unit = sys.modules["plugins.SdkProbe.SdkProbe"]
        stable = sys.modules[unit.__name__ + ".stable"]
        external = sys.modules["_sdk_external"]
        assert unit.stable is stable
        assert unit.__name__ + ".helper" not in sys.modules and "helper" not in vars(unit)
        assert get_local_meta_service(PLUGIN, "helper") is None
        assert unit.events == ["started"]
        assert scheduler.get_job(PLUGIN + ":tick").func is unit.tick
        assert not gss.bot_connect_def
        assert not iter_database_binds(include_core=False)
        assert "Orphan" not in SL.lst and "Orphan" not in SL.plugins
        assert "Orphan" not in config_plugins[PLUGIN]["sv"]
        assert unit.view is all_config_list[PLUGIN] and unit.view["n"].data == unit.cfg.get("n") == 1
        catalog = unit.app.build_catalog()
        assert not catalog.has_start_before_hooks and not catalog.has_shutdown_hooks
        assert len(catalog.svs[0].triggers) == 1
        assert await sayu_compat.dispatch("read") == [{"text": "ready"}]

        # A nested cached_import succeeds, but the enclosing entry still fails.
        nested = directory / "nested"
        nested.mkdir()
        (nested / "__init__.py").write_text("""
from plugins.SdkProbe.SdkProbe import app

@app.meta_service('nested')
async def read(): return 'nested ready'
""", encoding="utf8")
        (broken / "nested").touch()
        with management_scope(writable=True):
            entry = next(d for d in gss.load_plugin(PLUGIN) if d[0].endswith(".broken"))
            with TestCase().assertRaisesRegex(ValueError, "nested rollback"):
                gss.cached_import(*entry)
        assert "plugins.SdkProbe.nested" not in sys.modules
        assert get_local_meta_service(PLUGIN, "nested") is None
        assert unit.__name__ + ".helper" not in sys.modules and "helper" not in vars(unit)

        # Retry the very same entry in the running generation.
        (broken / "retry").touch()
        with management_scope(writable=True):
            runtime.load(source, PLUGIN)
        assert not any(runtime.modules.values()), runtime.modules
        peer = sys.modules["plugins.SdkProbe.broken"]
        assert peer.stable is unit.stable is stable
        assert peer._sdk_external is external
        assert peer.helper is unit.helper is sys.modules[unit.__name__ + ".helper"]
        assert peer.nested is sys.modules["plugins.SdkProbe.nested"]
        assert await get_local_meta_service(PLUGIN, "nested")() == "nested ready"
        assert await runtime.sdk.supervisor.call_plugin_service(PLUGIN, "helper", {}) == "helper ready"
        assert sum(t.keyword == "helper" for sv in unit.app.build_catalog().svs for t in sv.triggers) == 1
        assert await sayu_compat.dispatch("helper") == [{"text": "helper ready"}]
        assert scheduler.get_job(PLUGIN + ":tick").func is peer.extra
        assert gss.bot_connect_def == {peer.extra}
        assert all_config_list[PLUGIN]["n"].data == 2
        assert await runtime.sdk.supervisor.call_plugin_service(PLUGIN, "read", {}) == "replacement"
        assert await sayu_compat.dispatch("orphan") == [{"text": "replacement"}]
    finally:
        await runtime.stop()
        sys.modules.pop("_sdk_external", None)
    assert unit.events == ["started", "helper stopped"]


async def loader(source):
    import sayu_compat
    from plugin_runtime import PluginRuntime
    from port_errors import Unsupported
    from service_settings import management_scope

    data = source.parent / "data"
    report = retired = None
    for hits in ((2, 2, 4), (6, 4, 8)):
        sayu_compat.install(PLUGIN, "", data, source_root=source, runtime_mode="package")
        runtime = PluginRuntime(data)
        with management_scope(writable=True):
            await runtime.start(source, PLUGIN)
        try:
            from gscore_sdk.plugin import get_local_meta_service, set_active_worker_backend
            from gsuid_core.utils.plugins_config.gs_config import all_config_list

            unit = sys.modules["plugins." + PLUGIN]
            assert not runtime.hook_errors, runtime.hook_errors
            await restricted_registration(unit)
            with TestCase().assertRaises(Unsupported):
                set_active_worker_backend(object())
            if retired is not None:
                retained, old_context, retained_service = retired
                with TestCase().assertRaises(Unsupported):
                    await retained_service(value=123)
                with TestCase().assertRaises(Unsupported):
                    retained.on_prefix("stale")(unit.count)
                with TestCase().assertRaises(Unsupported):
                    await retained.dispatch_service("record", {"actor": "alice", "step": 1})
                with TestCase().assertRaises(Unsupported):
                    await old_context.rm.aregister(b"late")
            entries = catalog(unit)
            frames = await loader_messages()
            check_frames(unit, frames, hits)
            assert len(unit.contexts) == len(hits)
            old_context = unit.contexts[-1]
            retained_service = get_local_meta_service("Formatter", "render")
            assert retained_service is unit.render
            retired = unit.app, old_context, retained_service
            with TestCase().assertRaises(Unsupported):
                await old_context.send("late")
            with TestCase().assertRaises(Unsupported):
                old_context.ai_return("late")
            if report is not None:
                with management_scope(writable=True):
                    remove_registration()
        finally:
            await runtime.stop()
        assert "SdkCounts" not in all_config_list
        assert unit.events[:2] == ["before", "started"] and unit.events[-1] == "closed"
        if report is None:
            report = dict(catalog=entries, frames=frames, events=unit.events)
    await broken_sibling(source)
    return report


async def exercise(side, worker):
    sys.addaudithook(offline)
    source = Path.cwd() / "gsuid_core/plugins"
    entry = source / PLUGIN / "__init__.py"
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.write_bytes((Path(__file__).resolve().parents[3] / "tests/sdk_plugin_fixture.py").read_bytes())
    sys.path.insert(0, str(worker if side == "loader" else Path.cwd()))
    return await (loader if side == "loader" else native)(source)


if __name__ == "__main__":
    compare(__file__, exercise, __doc__)
