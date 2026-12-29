"""Compare one SDK plugin on the native event queue and packaged Loader dispatcher."""

import asyncio
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from unittest import TestCase

from contextlib import asynccontextmanager
from contracts.messaging.command_fixture import drain, process_messages
from contracts.support.runtime_fixture import select_side, started_plugin


PLUGIN = "SdkProbe"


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


def text_inputs(inputs, group_last):
    from gsuid_core.models import Message, MessageReceive

    for i, (user, command) in enumerate(inputs):
        event = identity(i, user, group=group_last and i == len(inputs) - 1)
        yield event, MessageReceive(
            bot_id=event["adapter_id"], bot_self_id=event["bot_self_id"], user_id=user,
            user_type=event["conversation_kind"], group_id=event["group_id"] or None,
            user_pm=6, msg_id=event["message_id"], content=[Message("text", command)],
        )


async def native_messages(messages, *, grouped=False):
    """Drain each input separately so a no-match or a late extra frame stays observable."""
    from gsuid_core.bot import _Bot
    from gsuid_core.handler import handle_event
    from starlette.websockets import WebSocketState

    frames = []

    class Socket:
        application_state = WebSocketState.CONNECTED

        async def send_bytes(self, data):
            packet = json.loads(data)
            if grouped:
                assert event["conversation_kind"] == "group"
            assert (packet["target_type"], packet["target_id"]) == (
                event["conversation_kind"], event["group_id"] or event["actor_id"],
            )
            content = packet["content"]
            if event["group_id"]:
                *content, target = content
                assert (target["type"], target["data"]) == ("group", event["group_id"])
            frames[-1].append([normalize(item) for item in content])

    bot = _Bot("probe", Socket())
    async with process_messages(bot), asyncio.timeout(30 if grouped else 20):
        for event, message in messages:
            frames.append([])
            await handle_event(bot, message)
            await drain(bot)
    return frames if grouped else [frame for turn in frames for frame in turn]


@asynccontextmanager
async def native_plugins(names, *, databases=()):
    """Use the native database and hook runner, leaving no live scheduler callbacks."""
    from gsuid_core import server, shutdown
    from gsuid_core.gss import gss
    from gsuid_core.utils.database import base_models

    await base_models.init_database()
    try:
        from gsuid_core.utils.database.startup import ensure_core_database_tables
        await ensure_core_database_tables()
        for name in names:
            entry, = gss.load_plugin(name)
            assert gss.cached_import(*entry) is not None
        try:
            await server.core_start_before_execute()
            await server.core_start_execute()
            yield
        finally:
            shutdown.shutdown_event.set()
            await server.core_shutdown_execute()
            for name in databases:
                await sys.modules["plugins." + name].db.dispose()
    finally:
        await base_models.engine.dispose()


def sdk_fixture(side, worker, filename):
    source = select_side(side, worker) / "gsuid_core/plugins"
    entry = source / PLUGIN / "__init__.py"
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.write_bytes((Path(__file__).resolve().parents[3] / "tests" / filename).read_bytes())
    return source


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


async def exercise(side, worker):
    source = sdk_fixture(side, worker, "sdk_triggers_fixture.py")
    if side == "native":
        async with native_plugins((PLUGIN,)):
            messages = ((event, message) for _, event, _, message in inputs())
            return report(sys.modules["plugins." + PLUGIN], await native_messages(messages, grouped=True))

    from port_errors import Unsupported
    async with started_plugin(source, PLUGIN, source.parent / "data", runtime_mode="package") as runtime:
        assert not runtime.hook_errors, runtime.hook_errors
        unit = sys.modules["plugins." + PLUGIN]
        result = report(unit, await loader_messages())
    with TestCase().assertRaises(Unsupported):
        await unit.app.dispatch_trigger(unit.replayed[0][0], None, None)
    return result
