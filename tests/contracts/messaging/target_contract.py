"""Compare target, attachment and interaction behavior with a pinned native Bot."""

import argparse
import asyncio
import hashlib
from io import BytesIO
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[3]
if not __package__:
    sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "scripts")]

from contracts.support.reference import COMMIT, REFERENCE, copy_reference  # noqa: E402
from contracts.support.native_contract import offline  # noqa: E402

RECIPIENT = "fixture-room"
FIXTURE = ROOT / "tests/delivery_fixture/DeliveryFixture/__init__.py"


async def targeted_cases(bot, segment):
    from PIL import Image

    await bot.target_send("first", "group", RECIPIENT)
    await bot.target_send(
        [segment.text("second"), segment.file(b"\x00fixture\xff", "sample.bin")],
        "group",
        RECIPIENT,
    )
    stream = BytesIO()
    Image.new("RGB", (8, 8), (100, 40, 90)).save(stream, "PNG")
    await bot.target_send(segment.image(stream.getvalue()), "group", RECIPIENT)


def interaction_event(event_type, user="origin-user", text="initial"):
    return event_type(
        user_type="group",
        user_id=user,
        group_id="inbound-room",
        bot_id="astrbot",
        real_bot_id="astrbot",
        bot_self_id="fixture",
        text=text,
    )


async def registry_cases(bot, event_type):
    """Feed two replies per wakeup using the adapter-facing public APIs."""
    singles = bot.get_instances()
    multis = bot.get_mutiply_instances()
    mapping = bot.get_mutiply_map()
    loop = asyncio.get_running_loop()
    observed = []

    def feed(multi):
        registry = multis if multi else singles
        observed.append([registry.get(bot.session_id) is bot, bot.receive_tag, bot.mutiply_tag])
        queue = bot.mutiply_resp if multi else bot.resp
        for text in ("first", "last"):
            queue.append(interaction_event(event_type, "probe", text))
        if multi:
            bot.set_mutiply_event()
        else:
            bot.set_event()

    loop.call_soon(feed, False)
    reply = await bot.receive_resp(timeout=2)
    assert reply.text == "last" and reply is bot.ev and not bot.resp
    assert bot.session_id not in singles
    loop.call_soon(feed, True)
    pair = [await bot.receive_mutiply_resp(timeout=2) for _ in range(2)]
    assert [p.text for p in pair] == ["first", "last"] and bot.ev is reply
    assert mapping[bot.temp_gid] == bot.session_id and not bot.mutiply_resp
    assert observed == [[True, True, False], [True, False, True]]
    state = dict(wakeups=observed, single=reply.text, multi=[p.text for p in pair],
                 current=bot.ev.text, flags=[bot.receive_tag, bot.mutiply_tag])
    replacement = type(bot)(bot.bot, bot.ev)
    assert replacement.session_id == bot.session_id
    bot.receive_tag = True
    bot.mutiply_resp.append(reply)
    singles[bot.session_id] = multis[bot.session_id] = replacement
    bot.release_waiters()
    assert not bot.receive_tag and not bot.mutiply_tag and not bot.mutiply_resp
    assert singles[bot.session_id] is replacement and multis[bot.session_id] is replacement
    assert mapping[bot.temp_gid] == replacement.session_id
    replacement.release_single_waiter()
    assert bot.session_id not in singles and multis[bot.session_id] is replacement
    mapping[bot.temp_gid] = "newer-group-session"
    replacement.release_mutiply_waiter()
    assert bot.session_id not in multis and mapping.pop(bot.temp_gid) == "newer-group-session"
    multis[bot.session_id] = bot
    mapping[bot.temp_gid] = bot.session_id
    bot.release_waiters()
    bot.release_waiters()
    assert bot.temp_gid not in mapping and bot.session_id not in multis
    state["released"] = [bot.receive_tag, bot.mutiply_tag, replacement.receive_tag, replacement.mutiply_tag]
    return state


async def interaction_cases(bot, deliver):
    def state():
        return dict(
            single=bot.receive_tag,
            multi=bot.mutiply_tag,
            current=bot.ev.text,
        )

    rows = []
    for multi, action in (
        (False, "success"),
        (False, "timeout"),
        (False, "cancel"),
        (True, "success"),
        (True, "success"),
        (True, "timeout"),
        (True, "cancel"),
        (False, "success"),
    ):
        row = dict(action=action, multi=multi, before=state())
        method = bot.receive_mutiply_resp if multi else bot.receive_resp
        waiting = asyncio.create_task(
            method(timeout=0.02 if action == "timeout" else 2)
        )
        await asyncio.sleep(0)
        row["waiting"] = state()
        if action == "success":
            deliver(multi, "origin-user", "answer-" + str(len(rows)))
        if action == "cancel":
            waiting.cancel()
        try:
            answer = await waiting
        except (asyncio.CancelledError, TimeoutError) as exc:
            row["result"] = type(exc).__name__
        else:
            row["result"] = None if answer is None else [answer.user_id, answer.text]
            if answer is not None:
                row["current_is_reply"] = bot.ev is answer
        row["after"] = state()
        rows.append(row)
    return rows


async def other_participant_case(bot, deliver):
    waiting = asyncio.create_task(bot.receive_mutiply_resp(timeout=2))
    await asyncio.sleep(0)
    deliver(True, "second-user", "group-answer")
    try:
        event = await waiting
    except ValueError as exc:
        return type(exc).__name__
    return (
        "other_participant_returned" if event.user_id == "second-user" else "unexpected"
    )


async def direct_cases(bot, segment, observe):
    results = []
    at = segment.at("origin-user")
    for action in (
        bot.send([at, segment.text("hello"), at], at_sender=True),
        bot.send(at),
        bot.send(segment.node([at, segment.text("inside")])),
        bot.send(["first", "second"]),
        bot.receive_resp("one-way", is_recive=False, at_sender=True),
        bot.receive_resp(None, ["a", "b"], is_recive=False, timeout=7),
        bot.receive_resp("choose", ["a", "b"], True, is_recive=False, sep="/"),
    ):
        assert await action is None
        results.append(await observe())
    return results


def summaries(convert, message):
    return [
        convert([]),
        convert(
            [
                message("text", "first"),
                message("image", "private-image"),
                message("record", "private-audio"),
                message("video", "private-video"),
                message("file", "name.txt|private-file"),
                message("file", None),
                message("node", [message("text", "inner")]),
                message("at", "actor"),
                message("text", 9),
            ]
        ),
    ]


async def native():
    sys.addaudithook(offline)
    sys.path.insert(0, str(Path.cwd()))
    from gsuid_core.bot import Bot, _Bot, message_list_to_str
    from gsuid_core.models import Event, Message
    from gsuid_core.segment import MessageSegment
    from starlette.websockets import WebSocketState

    frames = []

    class Adapter:
        application_state = WebSocketState.CONNECTED

        async def send_bytes(self, data):
            packet = json.loads(data)
            frames.append(
                {key: packet[key] for key in ("target_type", "target_id", "content")}
            )

    transport = _Bot("offline-contract", Adapter())
    ev = interaction_event(Event)
    bot = Bot(transport, ev)
    transport.start_send_worker()
    try:
        await targeted_cases(bot, MessageSegment)
        await asyncio.wait_for(transport._send_queue.join(), 5)

        def deliver(multi, user, text):
            response = interaction_event(Event, user, text)
            if multi:
                assert bot.get_mutiply_instances()[bot.session_id] is bot
                bot.mutiply_resp.append(response)
                bot.set_mutiply_event()
            else:
                assert bot.get_instances()[bot.session_id] is bot
                bot.resp.append(response)
                bot.set_event()

        probe = Bot(transport, interaction_event(Event, "probe"))
        registry = await registry_cases(probe, Event)
        responses = await interaction_cases(bot, deliver)
        participant = await other_participant_case(bot, deliver)
        saved_frames = frames.copy()
        frames.clear()
        direct = Bot(
            transport,
            Event(
                bot_id="astrbot",
                real_bot_id="astrbot",
                bot_self_id="fixture",
                user_type="direct",
                user_id="origin-user",
            ),
        )

        async def observe_direct():
            await asyncio.wait_for(transport._send_queue.join(), 5)
            assert all(
                f["target_type"] == "direct" and f["target_id"] == "origin-user"
                for f in frames
            )
            parts = [part for frame in frames for part in frame["content"]]
            frames.clear()
            return parts

        direct_messages = await direct_cases(direct, MessageSegment, observe_direct)
        from gsuid_core.server import GsServer

        server = GsServer()
        entries = server.load_plugin(Path.cwd() / "gsuid_core/plugins/DeliveryFixture")
        assert len(entries) == 1
        module = server.cached_import(*entries[0])
        await module.deliver(direct, direct.ev)
        command = await observe_direct()
        assert [part["data"] for part in command] == ["first", "second", "third"]
    finally:
        transport._send_task.cancel()
        await asyncio.gather(transport._send_task, return_exceptions=True)
    return {
        "frames": saved_frames,
        "interactive": responses,
        "registry": registry,
        "group_other_participant": participant,
        "direct": direct_messages,
        "command": command,
        "summaries": summaries(message_list_to_str, Message),
    }


async def private_command(worker, work):
    from target_transport import UnsupportedMessage

    namespace = {"__name__": "delivery_worker"}
    with ZipFile(worker) as bundle:
        exec(compile(bundle.read("__main__.py"), "worker.pyz/__main__.py", "exec"), namespace)
    target = work / "plugins/DeliveryFixture/__init__.py"
    target.parent.mkdir(parents=True)
    target.write_bytes(FIXTURE.read_bytes())
    runtime = namespace["Worker"](work / "plugins", work / "data")
    await runtime.start()
    try:
        assert len(runtime.plugin.modules) == 1 and not any(runtime.plugin.modules.values())
        assert not runtime.plugin.hook_errors
        event = dict(actor_id="origin-user", adapter_id="astrbot", bot_self_id="fixture",
                     message_id="first", conversation_kind="direct", group_id="")
        request = dict(owner_action=True, private_image=True, event=event, capability_id="direct", text="deliver")
        result = await runtime.handle(request)
        for overrides in (
            {"owner_action": False}, {"private_image": False}, {"capability_id": "query"},
            {"event": dict(event, group_id="room", conversation_kind="group")},
            {"event": dict(event, message_id="")}, {"text": "foreign"},
            {"text": "detached"}, {"text": "expired"},
        ):
            try:
                await runtime.handle({**request, **overrides})
            except UnsupportedMessage:
                continue
            raise AssertionError("unbound or expired target delivery accepted")
        for receiver in ("", None):
            later = dict(event, message_id="next", bot_self_id=receiver)
            if receiver is None:
                del later["bot_self_id"]
            assert await runtime.handle(dict(request, event=later)) == result
        assert target.read_bytes() == FIXTURE.read_bytes()
        return [{"type": "text", "data": part["text"]} for part in result["parts"]]
    finally:
        await runtime.plugin.stop()


async def loader(worker):
    sys.addaudithook(offline)
    sys.path.insert(0, str(worker))
    from sayu_compat import (
        Bot,
        Event,
        Message,
        MessageSegment,
        UnsupportedMessage,
        message_list_to_str,
    )
    from plugin_interaction import Conversation
    from target_transport import BoundTarget

    frames = []

    async def emit(parts):
        frames.append(
            {"target_type": "group", "target_id": RECIPIENT, "content": parts}
        )

    class Interaction:
        def __init__(self):
            self.events = {False: asyncio.Queue(), True: asyncio.Queue()}

        def deliver(self, multi, user, text):
            self.events[multi].put_nowait(interaction_event(Event, user, text))

        async def receive(self, multi):
            return await self.events[multi].get()

    port = Conversation(
        BoundTarget("group", "inbound-room", emit), adapter="astrbot", receiver="fixture",
        actor="probe", message_id="reg",
    )
    with port.open(dict(
        adapter_id="astrbot", bot_self_id="fixture", actor_id="probe", message_id="reg",
        group_id="inbound-room", conversation_kind="group",
    )):
        registry = await registry_cases(Bot._bound(ev=interaction_event(Event, "probe"), interaction=port), Event)
    assert not port.waiters.mutiply_instances and not port.waiters.mutiply_map
    conversation = Interaction()
    bound = Bot._bound(
        ev=interaction_event(Event),
        target_transport=BoundTarget("group", RECIPIENT, emit, images=True),
        interaction=conversation,
    )
    await targeted_cases(bound, MessageSegment)
    responses = await interaction_cases(bound, conversation.deliver)
    participant = await other_participant_case(bound, conversation.deliver)
    production = Bot(None, Event())
    refused = []
    for name, operation in (
        ("unbound_target", production.target_send("test", "group", RECIPIENT)),
        ("different_target", bound.target_send("test", "group", "other")),
        ("different_kind", bound.target_send("test", "direct", RECIPIENT)),
        ("recall", bound.target_send("test", "group", RECIPIENT, wait_recall=True)),
        (
            "current_reply_file",
            production.send(MessageSegment.file(b"x", "sample.bin")),
        ),
        ("receive_resp", production.receive_resp("prompt", timeout=2)),
        ("receive_mutiply_resp", production.receive_mutiply_resp("prompt", timeout=2)),
    ):
        try:
            await operation
        except UnsupportedMessage:
            refused.append(name)
        else:
            raise AssertionError(f"unexpected success for {name}")
    assert not production.messages and not bound.messages and len(frames) == 3
    direct = Bot(None, Event(user_type="direct", user_id="origin-user"))

    def as_wire(part):
        kind, data = next(iter(part.items()))
        return {
            "type": kind,
            "data": [as_wire(p) for p in data] if kind == "node" else data,
        }

    async def observe_direct():
        parts = [as_wire(p) for p in direct.messages]
        direct.messages.clear()
        return parts

    direct_messages = await direct_cases(direct, MessageSegment, observe_direct)
    with tempfile.TemporaryDirectory() as folder:
        command = await private_command(worker, Path(folder))
    return {
        "frames": frames,
        "interactive": responses,
        "registry": registry,
        "group_other_participant": participant,
        "direct": direct_messages,
        "command": command,
        "summaries": summaries(message_list_to_str, Message),
        "explicitly_unsupported": refused,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--reference", type=Path, default=REFERENCE
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--worker", type=Path, help="Use the exact packaged worker archive"
    )
    parser.add_argument("--native-child", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.native_child:
        receipt = asyncio.run(native())
    else:
        if args.worker is None:
            parser.error("--worker requires a DeliveryFixture archive with the direct capability")
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            sources = copy_reference(args.reference, work)
            target = work / "gsuid_core/plugins/DeliveryFixture/__init__.py"
            target.parent.mkdir(parents=True)
            target.write_bytes(FIXTURE.read_bytes())
            output = work / "native.json"
            subprocess.run(
                [
                    sys.executable,
                    "-IB",
                    "-X",
                    "utf8",
                    __file__,
                    "--native-child",
                    "--output",
                    str(output),
                ],
                cwd=work,
                timeout=120,
                check=True,
            )
            observed = json.loads(output.read_bytes())
        projected = asyncio.run(loader(args.worker))
        differences = [
            key
            for key in ("frames", "interactive", "registry", "direct", "summaries", "command")
            if observed[key] != projected[key]
        ]
        if (
            observed["group_other_participant"] != "other_participant_returned"
            or projected["group_other_participant"] != "UnsupportedMessage"
        ):
            differences.append("participant_authority")
        receipt = {
            "reference": COMMIT,
            "fixture_sha256": hashlib.sha256(FIXTURE.read_bytes()).hexdigest(),
            "sources": sources,
            "worker_sha256": hashlib.sha256(args.worker.read_bytes()).hexdigest(),
            "differences": differences,
            "native": observed,
            "loader": projected,
        }
    args.output.write_text(
        json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    if receipt.get("differences"):
        raise AssertionError(
            "native and Loader differ: " + ", ".join(receipt["differences"])
        )


if __name__ == "__main__":
    main()
