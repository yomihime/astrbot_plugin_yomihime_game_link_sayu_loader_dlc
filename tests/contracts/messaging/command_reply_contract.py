"""Compare ordered segments, attachments and reply frames on the native and YGL routes."""

import asyncio
import subprocess
from hashlib import sha256
import json
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
from types import ModuleType, SimpleNamespace
from unittest.mock import patch


from build_local import ROOT

from contracts.cli import current_command
from contracts.support.reference import copy_reference
from contracts.support.worker_cases import raises
from contracts.messaging.command_fixture import (
    At, File, Group, Image, Plain, Reply, Video, IMAGE, INPUT, component, image_frame,
    command_arguments, native_reference, mounted, packaged_fixture, drain, process_messages,
)
from contracts.support.native_contract import offline

SOURCE = ROOT / "tests/parcel_fixture.py"
CASES = ("parcel", "inspect", "question", "upload", "channel", "motion", "inline", "attribution", "user-list")


def cases(kind):
    return (*CASES, "identity", "followup", "group-list") if kind == "group" else CASES


async def native():
    sys.addaudithook(offline)
    sys.path.insert(0, str(Path.cwd()))
    from gsuid_core.handler import handle_event
    from gsuid_core.models import Message, MessageReceive
    from gsuid_core.server import GsServer
    from starlette.websockets import WebSocketState

    server = GsServer()
    entry, = server.load_plugin(Path.cwd() / "gsuid_core/plugins/ParcelFixture.py")
    assert server.cached_import(*entry) is not None
    observed = {}

    async def deliver(text, receiver="fixture-bot", actor="alice"):
        parts = [Message("text", text)]
        if text == "motion":
            parts.append(Message("video", Video.file))
        if text in ("inspect", "answer", ""):
            parts.extend([Message("image", IMAGE), Message("file", "sample.bin|" + INPUT)])
        if text == "identity":
            parts = [
                Message("reply_id", "older"), Message("at", "fixture-bot"),
                *parts, Message("at", "alice"),
            ]
        role = {"role": "admin"} if kind == "group" else {}
        await handle_event(transport, MessageReceive(
            bot_id="test-platform-1", bot_self_id=receiver, user_id=actor,
            user_type=kind, user_pm=3 if role else 6, msg_id="message-" + text,
            sender={"nickname": "Example", **role},
            group_id="room" if kind == "group" else None, content=parts,
        ))

    class Socket:
        application_state = WebSocketState.CONNECTED

        async def accept(self):
            assert self.application_state is WebSocketState.CONNECTED

        async def send_bytes(self, data):
            packet = json.loads(data)
            assert packet["target_type"] == kind
            assert packet["target_id"] == ("room" if kind == "group" else "alice")
            parts = []
            for p in packet["content"]:
                if p["type"] == "group":
                    assert kind == "group" and p["data"] == "room"
                else:
                    parts.append(component(p["type"], p["data"]))
            frames.append(parts)
            if ["text", "which?"] in parts:
                await deliver("" if request == "upload" else "answer")

    transport = await server.connect(Socket(), "test-platform-1")
    # The host gives no platform IDs. Exercise the native adapter after it
    # has established the same absence of receipt support.
    transport._supports_recall = False
    async with process_messages(transport, connected=True):
        async with asyncio.timeout(30):
            for kind in ("direct", "group"):
                for request in cases(kind):
                    frames = observed[f"{kind}/{request}"] = []
                    await deliver(request)
                    await drain(transport)
                frames = []
                await deliver("channel", "blocked-bot")
                await deliver("user-list", actor="bob")
                if kind == "group":
                    await deliver("group-list", actor="bob")
                await drain(transport)
                assert not frames, frames
        return observed


async def exercise(root, checkout, local):
    def setup():
        return packaged_fixture(root, local, "parcel", SOURCE, "ParcelFixture.py", public=True)

    def read(part):
        if hasattr(part, "text"):
            return component("text", part.text)
        if part[0] == "node":
            assert part[1] == "fixture-bot"
            return ["node", [read(item) for item in part[2]]]
        if part[0] == "file":
            _, name, path = part
            staged.append(Path(path))
            return ["file", name, sha256(Path(path).read_bytes()).hexdigest()]
        return component(*part)

    components = {
        "image_factory": image_frame,
        "audio_factory": lambda data: ("record", "base64://" + data),
        "video_factory": lambda data: ("video", "base64://" + data),
        "forward_factory": lambda sender, entries: ("node", sender, entries),
        "file_factory": lambda name, path: ("file", name, path),
        "mention_factory": lambda actor: ("at", actor),
        "quote_factory": lambda message: ("reply", message),
    }
    modules = {"astrbot.api.message_components": SimpleNamespace(
        Image=Image, File=File, Record=type("Record", (), {}), Video=Video,
        At=At, AtAll=type("AtAll", (), {}), Reply=Reply, Plain=Plain,
    ), "astrbot.core.platform.astrbot_message": SimpleNamespace(Group=Group)}
    observed, staged = {}, []
    with patch.dict(sys.modules, modules):
        async with mounted(root, checkout, "parcel", setup, components=components) as fixture:
            adapter = fixture.adapter

            def event(text, *, actor="alice", group="room", receiver="fixture-bot", upload=False):
                direct = kind == "direct"
                e = fixture.event("FriendMessage" if direct else "GroupMessage", message=text)
                e.get_self_id = lambda: receiver
                e.get_platform_name = lambda: "aiocqhttp"
                e.sender, e.conversation = actor, actor if direct else group
                e.message_obj = SimpleNamespace(
                    message_id="message-" + text.split()[-1],
                    sender=SimpleNamespace(user_id=actor, nickname="Example"),
                    group=None if direct else Group(),
                )
                e.should_call_llm = lambda suppressed: setattr(e, "call_llm", suppressed)
                if upload or text.endswith((" inspect", " answer")):
                    e.get_messages = lambda: [Plain(text), Image(), File()]
                elif text.endswith(" identity"):
                    e.get_messages = lambda: [Reply(), At(receiver), Plain(text), At(actor)]
                elif text.endswith(" motion"):
                    e.get_messages = lambda: [Plain(text), Video()]

                async def send(chain):
                    assert e.sender == "alice" and receiver == "fixture-bot"
                    assert e.conversation == ("alice" if direct else "room")
                    frames.append([read(p) for p in chain.chain])
                    return True

                e.send = send
                return e

            for kind, operation in (("direct", "direct"), ("group", "query")):
                for request in cases(kind):
                    frames = observed[f"{kind}/{request}"] = []
                    task = asyncio.create_task(adapter.handle_event(event(f"/ygl parcel {operation} {request}")))
                    try:
                        if request in ("question", "upload", "followup"):
                            async with asyncio.timeout(12):
                                while len(frames) < 2 and not task.done():
                                    await asyncio.sleep(0.01)
                            assert len(frames) == 2, frames
                            instruction, = frames.pop()
                            code = re.search(r"/ygl ![0-9a-f]{16}", instruction[1])
                            assert code, instruction
                            answer = code[0] if request == "upload" else f"{code[0]} answer"
                            if request == "upload":
                                assert await adapter.handle_event(event(answer))
                            assert await adapter.handle_event(event(answer, actor="bob"))
                            assert await adapter.handle_event(event(answer, receiver="different"))
                            if kind == "group":
                                assert await adapter.handle_event(event(answer, group="other"))
                            accepted = event(answer, upload=True)
                            assert await adapter.handle_event(accepted) is None
                            assert accepted.call_llm is True
                            assert await adapter.handle_event(event(answer, upload=True))
                        assert await asyncio.wait_for(task, 30) is None
                        assert not fixture.core.command_dialogues.pending
                    finally:
                        if not task.done():
                            task.cancel()
                            await asyncio.gather(task, return_exceptions=True)
                refusals = ("wrong", "unbound", "forged", "user-list")
                if kind == "group":
                    refusals += ("channel", "group-list")
                for refused in refusals:
                    frames = []
                    denied = event(
                        f"/ygl parcel {operation} {refused}",
                        actor="bob" if refused.endswith("-list") else "alice",
                        receiver="blocked-bot" if refused == "channel" else "fixture-bot",
                    )
                    action = adapter._bridge.parse(denied)
                    rejected = await fixture.core.invoke_command(
                        action.module_id, action.operation_path, action.parameters,
                        ingress=adapter._make_ingress(denied),
                    )
                    from yomihime_game_link_sdk import ErrorCode

                    if refused in ("channel", "group-list", "user-list"):
                        assert rejected.result.error.code is ErrorCode.NOT_FOUND, rejected
                    else:
                        assert rejected.result.error.code is ErrorCode.UNSUPPORTED, rejected
                    assert "escaped" not in str(frames) and "escaped" not in str(fixture.context.calls)
            await fixture.enable(False)
    assert len(staged) == 8 and all(not path.exists() for path in staged), staged
    return observed


def run_case(parser):
    args = command_arguments(parser, native)
    if args is None:
        return
    _, expected = native_reference(args.native, {"ParcelFixture.py": SOURCE.read_bytes()})
    for target in ("direct", "group"):
        frame_counts = {"parcel": 3 if target == "direct" else 4, "inspect": 2, "question": 3, "upload": 3, "attribution": 4}
        for command, count in frame_counts.items():
            assert len(expected[f"{target}/{command}"]) == count, (target, command, count)
        assert expected[target + "/user-list"] == [[["text", "matched user-list"]]]
        assert expected[target + "/inline"] == [
            [["file", f"sample-{i}.txt", sha256(b"a").hexdigest()]] for i in range(3)
        ]
        motion = expected[target + "/motion"]
        assert [frame[0][0] for frame in motion] == ["video", "node", "image"], motion
        assert motion[0][0] == component("video", Video.file), motion
        assert [p[0] for p in motion[1][0][1]] == ["text", "image", "text"], motion
        assert expected[target + "/channel"] == [
            [["text", text]] for text in ("no receipt", "same route", "connected unsupported")
        ], expected
    assert expected["group/group-list"] == [[["text", "matched group-list"]]]
    assert expected["group/followup"] == [
        [["text", "which?"]],
        [["reply", "message-followup"], ["text", "answer"]],
    ], expected["group/followup"]
    assert expected["group/identity"][0] == [["text", "Example admin 3"]], expected
    with TemporaryDirectory() as temp:
        results = asyncio.run(exercise(Path(temp), args.core.resolve(), args.local.resolve()))
    for key in expected:
        assert results[key] == expected[key], (key, results[key], expected[key])
    print(json.dumps({key: len(frames) for key, frames in results.items()}, sort_keys=True))


async def spacing_cases(bot, segment):
    await bot.send([segment.text("title"), segment.text("\n"), segment.text("body")])
    await bot.send([segment.text(" \t"), segment.image(IMAGE), segment.text("\r\n")])


async def native_spacing():
    sys.addaudithook(offline)
    sys.path.insert(0, str(Path.cwd()))
    from gsuid_core.bot import Bot, _Bot
    from gsuid_core.models import Event
    from gsuid_core.segment import MessageSegment
    from starlette.websockets import WebSocketState

    frames = []

    class Adapter:
        application_state = WebSocketState.CONNECTED

        async def send_bytes(self, data):
            frames.append(json.loads(data)["content"])

    transport = _Bot("adapter", Adapter())
    transport.start_send_worker()
    try:
        ev = Event(user_type="direct", user_id="actor", bot_id="adapter", real_bot_id="adapter",
                   bot_self_id="bot", msg_id="msg")
        await spacing_cases(Bot(transport, ev, is_command=True), MessageSegment)
        await asyncio.wait_for(transport._send_queue.join(), 5)
        assert len(frames) == 2
        Path("frames.json").write_text(json.dumps(frames), encoding="utf8")
    finally:
        transport._send_task.cancel()
        await asyncio.gather(transport._send_task, return_exceptions=True)


async def check_spacing(core, work):
    sys.addaudithook(offline)
    from base64 import b64encode

    sys.path.insert(0, str(ROOT / "worker"))
    import sayu_compat as host
    from target_transport import command_reply

    for name, folder in (("spacing_core", core), ("spacing_loader", ROOT / "packages/sayu_loader")):
        package = sys.modules[name] = ModuleType(name)
        package.__path__ = [str(folder)]
    from spacing_core.core.contracts import results
    from spacing_core.yomihime_game_link_sdk import results as sdk

    sys.modules["spacing_loader"]._api_v2 = sdk
    from spacing_loader.sayu import replies

    host.install("Spacing", "sp", work / "data", runtime_mode="package")
    event = dict(actor_id="actor", adapter_id="adapter", bot_self_id="bot", message_id="msg",
                 conversation_kind="direct")
    view = SimpleNamespace(**event, conversation_id="actor", origin="command")
    with command_reply(event, ordered=True) as route:
        bot = host.Bot(None, host.command_event("read", **event), is_command=True)
        bot._reply_route = route
        bot._dispatched = True
        await spacing_cases(bot, host.MessageSegment)
        reply = results.validate_contract(replies.command_reply(route.frames, view))
    actual = [
        [{"type": p.kind, "data": p.data if p.kind == "text" else "base64://" + b64encode(p.data).decode()}
         for p in frame]
        for frame in reply.frames
    ]
    assert actual == json.loads((work / "frames.json").read_text("utf8")), actual
    full = "x" * 16384
    file = {"file": "附件.txt|eA=="}
    results.validate_contract(replies.command_reply([[{"text": full}, file]], view))
    for invalid in (
        [[{"text": "\n"}]],
        [[{"node": [{"text": "x"}, {"text": " "}]}]],
        [[{"text": full}, file], [{"text": "x"}]],
        [[{"text": "ygls1_"}, {"file": "a" * 64 + "|eA=="}]],
    ):
        with raises(replies.UnsupportedProjection):
            replies.command_reply(invalid, view)


def run_reply_spacing(parser):
    if sys.argv[1:] == ["--native"]:
        asyncio.run(native_spacing())
    else:
        parser.paths("reference", "core")
        args = parser.parse_args()
        with TemporaryDirectory() as tmp:
            work = Path(tmp)
            copy_reference(args.reference.resolve(), work)
            subprocess.run(
                [sys.executable, *current_command(), "--native"],
                cwd=work, check=True, timeout=40,
            )
            asyncio.run(check_spacing(args.core.resolve(), work))
