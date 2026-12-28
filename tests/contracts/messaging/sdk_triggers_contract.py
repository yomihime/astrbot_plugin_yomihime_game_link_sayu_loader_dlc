"""Compare one SDK plugin on the native event queue and packaged Loader dispatcher."""

import asyncio
from dataclasses import dataclass
import json
from pathlib import Path
import sys
from unittest import TestCase

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.native_contract import offline  # noqa: E402
from contracts.support.paired_worker import compare  # noqa: E402
from contracts.plugins.sdk_plugin_contract import PLUGIN, identity, normalize  # noqa: E402


def probes(script="tests/contracts/messaging/sdk_triggers_contract.py"):
    return (
        ("gscore_sdk.plugin.Plugin", script, (
            "on_prefix on_suffix on_keyword on_regex on_file on_meta on_message dispatch_trigger"
        )),
    )


@dataclass(frozen=True)
class Case:
    text: str
    handlers: str
    mention: bool = False
    file: str = ""
    meta: str = ""
    pm: int = 3
    group: bool = True


CASES = (
    Case("zzreader more", "observer prefix-reader prefix-read"),
    Case("zzread", "observer"),
    Case("read more", "observer"),
    Case("!　查 A 42", "observer prefix-查A"),
    Case("zzread tag", "observer stop"),
    Case("tag done", "observer suffix replacement"),
    Case("tag slow done", "observer replacement suffix"),
    Case("done", "observer"),
    Case("tag code=12-blue", "observer regex replacement"),
    Case("code=9 code=17-red", "observer regex"),
    Case("?ask me", "observer"),
    Case("?ask me", "observer directed", mention=True),
    Case("?ask tag done", "observer suffix directed replacement", mention=True),
    Case("?ask tag slow done", "observer directed replacement suffix", mention=True),
    Case("tag", "observer replacement file", file="notes.v1.txt"),
    Case("", "observer file", file="notes.txt"),
    Case("zzreader code=31", "observer prefix-read file prefix-reader regex", file="notes.txt", pm=2),
    Case("ordinary", "observer", file="notes.TXT"),
    Case("zzreplay", "observer original replacement"),
    Case("tag", "poke", meta="poke"),
    Case("tag", "", meta="other"),
    Case("tag", "", pm=6),
    Case("?ask me", "", pm=6, mention=True, file="notes.txt"),
    Case("tag", "", pm=6, meta="poke"),
    Case("tag", "", group=False),
)


def inputs():
    from gsuid_core.models import Message, MessageReceive

    for i, case in enumerate(CASES):
        event = identity(i, "alice", group=case.group)
        content = [Message("text", case.text)]
        attachments = []
        if case.mention:
            content.append(Message("at", event["bot_self_id"]))
            attachments.append(dict(kind="mention_receiver"))
        if case.file:
            content.append(Message("file", case.file + "|YWJj"))
            attachments.append(dict(kind="file", name=case.file, data="YWJj"))
        if case.meta:
            content.append(Message("meta-" + case.meta, {"actor": "visitor"}))
        sender = {}
        if case.group:
            sender["role"] = event["group_role"] = {2: "owner", 3: "admin", 6: "member"}[case.pm]
        yield case, event, attachments, MessageReceive(
            bot_id=event["adapter_id"], bot_self_id=event["bot_self_id"], user_id=event["actor_id"],
            user_type=event["conversation_kind"], group_id=event["group_id"] or None, sender=sender,
            user_pm=case.pm, msg_id=event["message_id"], content=content,
        )


async def native_messages():
    from gsuid_core.bot import _Bot
    from gsuid_core.handler import handle_event
    from starlette.websockets import WebSocketState

    frames = []

    class Socket:
        application_state = WebSocketState.CONNECTED

        async def send_bytes(self, data):
            packet = json.loads(data)
            assert (packet["target_type"], packet["target_id"]) == ("group", event["group_id"])
            *parts, target = packet["content"]
            assert (target["type"], target["data"]) == ("group", event["group_id"])
            frames[-1].append([normalize(part) for part in parts])

    bot = _Bot("probe", Socket())
    bot.start_send_worker()
    process = asyncio.create_task(bot._process())
    try:
        async with asyncio.timeout(30):
            for _, event, _, message in inputs():
                frames.append([])
                await handle_event(bot, message)
                await bot.queue.join()
                await bot._send_queue.join()
    finally:
        process.cancel()
        bot._send_task.cancel()
        await asyncio.gather(process, bot._send_task, return_exceptions=True)
    return frames


async def loader_messages():
    import game_profile
    import msgspec
    from plugin_inbound import EventResources, TrustedAdapterRoles, decode_adapter_event
    from sayu_api.delivery import delivery_scope
    from sayu_compat import NoMatch, dispatch, dispatch_event
    from target_transport import current_reply

    frames = []
    for case, event, attachments, message in inputs():
        request = dict(event=event, ordered_reply=True, public_command=True, private_image=False,
                       attachments=attachments, capability_id="query")
        with delivery_scope(game_profile, request):
            route = current_reply()
            try:
                if case.meta or not case.group:
                    # Meta frames and privileged direct roles exist only on the adapter path.
                    incoming = decode_adapter_event(
                        msgspec.json.encode(message), connection_id=message.bot_id,
                        resources=EventResources(), roles=TrustedAdapterRoles(),
                    )
                    result = await dispatch_event(incoming, mapped=True)
                else:
                    result = await dispatch(case.text, attachments=attachments, **event)
            except NoMatch:
                assert not case.handlers, case
                result = []
            assert [part for frame in route.frames for part in frame] == result
            frames.append(route.frames.copy())
    return frames


def report(unit, frames):
    import msgspec

    assert len(frames) == len(CASES)
    for i, (case, replies) in enumerate(zip(CASES, frames)):
        expected = case.handlers.split()
        assert replies == [[{"text": label}] for label in expected], (case, replies)
        observed = [e["handler"] for e in unit.events if e["message"] == f"message-{i}"]
        assert observed == expected, (case, observed)
    assert [value for _, value in unit.replayed] == ["original", "replacement", "'Trigger not found: missing'"]
    assert unit.replayed[0][0] != unit.replayed[1][0]
    return dict(catalog=msgspec.to_builtins(unit.app.build_catalog()), replayed=unit.replayed,
                events=unit.events, frames=frames)


async def native():
    from gsuid_core import server, shutdown
    from gsuid_core.gss import gss
    from gsuid_core.utils.database import base_models

    await base_models.init_database()
    from gsuid_core.utils.database.startup import ensure_core_database_tables

    await ensure_core_database_tables()
    entry, = gss.load_plugin(PLUGIN)
    assert gss.cached_import(*entry) is not None
    await server.core_start_before_execute()
    await server.core_start_execute()
    try:
        return report(sys.modules["plugins." + PLUGIN], await native_messages())
    finally:
        shutdown.shutdown_event.set()
        await server.core_shutdown_execute()
        await base_models.engine.dispose()


async def loader(source):
    import sayu_compat
    from plugin_runtime import PluginRuntime
    from port_errors import Unsupported
    from service_settings import management_scope

    data = source.parent / "data"
    sayu_compat.install(PLUGIN, "", data, source_root=source, runtime_mode="package")
    runtime = PluginRuntime(data)
    with management_scope(writable=True):
        await runtime.start(source, PLUGIN)
    try:
        assert not runtime.hook_errors, runtime.hook_errors
        unit = sys.modules["plugins." + PLUGIN]
        result = report(unit, await loader_messages())
    finally:
        await runtime.stop()
    with TestCase().assertRaises(Unsupported):
        await unit.app.dispatch_trigger(unit.replayed[0][0], None, None)
    return result


async def exercise(side, worker):
    sys.addaudithook(offline)
    source = Path.cwd() / "gsuid_core/plugins"
    entry = source / PLUGIN / "__init__.py"
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.write_bytes((Path(__file__).resolve().parents[3] / "tests/sdk_triggers_fixture.py").read_bytes())
    sys.path.insert(0, str(worker if side == "loader" else Path.cwd()))
    return await (loader(source) if side == "loader" else native())


if __name__ == "__main__":
    compare(__file__, exercise, __doc__)
