"""Compare one unmodified GsCore plugin on a native socket and sealed YGL commands."""

import argparse
import asyncio
from base64 import b64decode, b64encode
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from build_local import ROOT  # noqa: E402
from contracts.messaging.command_fixture import mounted, packaged_fixture  # noqa: E402
from contracts.support.reference import REFERENCE, copy_reference  # noqa: E402
from contracts.support.native_contract import offline  # noqa: E402
from contracts.integration.paired_dispatch_contract import loopback  # noqa: E402

SOURCE = ROOT / "tests/parcel_fixture.py"
INPUT = b64encode(bytes(range(256)) * 130).decode()
IMAGE = (
    "base64://iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC"
    "0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)
CASES = ("parcel", "inspect", "question", "upload", "channel", "motion", "inline", "attribution", "user-list")


def cases(kind):
    return (*CASES, "identity", "followup", "group-list") if kind == "group" else CASES


def component(kind, value):
    if kind == "node":
        return [kind, [component(entry["type"], entry["data"]) for entry in value]]
    if kind == "file":
        name, payload = value.split("|", 1)
        return [kind, name, sha256(b64decode(payload.removeprefix("base64://"), validate=True)).hexdigest()]
    if kind in ("image", "record", "video"):
        assert value.startswith("base64://")
        return [kind, sha256(b64decode(value[9:], validate=True)).hexdigest()]
    assert kind in ("text", "reply", "at")
    return [kind, value]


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
    process = asyncio.create_task(transport._process())
    try:
        async with asyncio.timeout(30):
            for kind in ("direct", "group"):
                for request in cases(kind):
                    frames = observed[f"{kind}/{request}"] = []
                    await deliver(request)
                    await transport.queue.join()
                    await transport._send_queue.join()
                frames = []
                await deliver("channel", "blocked-bot")
                await deliver("user-list", actor="bob")
                if kind == "group":
                    await deliver("group-list", actor="bob")
                await transport.queue.join()
                await transport._send_queue.join()
                assert not frames, frames
        return observed
    finally:
        process.cancel()
        transport._send_task.cancel()
        await asyncio.gather(process, transport._send_task, return_exceptions=True)


def reference(exe):
    with TemporaryDirectory() as temp:
        root = Path(temp)
        copy_reference(REFERENCE, root)
        target = root / "gsuid_core/plugins/ParcelFixture.py"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(SOURCE.read_bytes())
        subprocess.run(
            [exe, "-IB", "-X", "utf8", Path(__file__).resolve(), "--native-child"],
            cwd=root, check=True, timeout=90,
        )
        return json.loads((root / "results.json").read_bytes())


class Image:
    path = ""
    file = IMAGE


class Video:
    path = ""
    file = "base64://" + INPUT


class File:
    name = "sample.bin"
    file_ = "base64://" + INPUT

    @property
    def file(self):
        raise AssertionError("file getter may initiate a download")


class Group:
    group_id = "room"
    group_owner = "other"
    group_admins = ["alice"]


class At:
    def __init__(self, actor):
        self.qq = actor


class Reply:
    id = "older"


class Plain:
    def __init__(self, text):
        self.text = text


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
        "image_factory": lambda data: ("image", "base64://" + b64encode(data).decode()),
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


if __name__ == "__main__":
    if sys.argv[1:] == ["--native-child"]:
        Path("results.json").write_text(json.dumps(asyncio.run(native())), encoding="utf8")
        raise SystemExit
    parser = argparse.ArgumentParser()
    parser.add_argument("--core", required=True, type=Path)
    parser.add_argument("--native", required=True, type=Path)
    parser.add_argument("--local", required=True, type=Path)
    args = parser.parse_args()
    sys.addaudithook(loopback)
    expected = reference(args.native.resolve())
    for target in ("direct", "group"):
        assert len(expected[target + "/parcel"]) == (3 if target == "direct" else 4), expected
        assert expected[target + "/user-list"] == [[["text", "matched user-list"]]]
        assert len(expected[target + "/inspect"]) == 2, expected
        assert len(expected[target + "/question"]) == 3, expected
        assert len(expected[target + "/upload"]) == 3, expected
        assert len(expected[target + "/attribution"]) == 4, expected[target + "/attribution"]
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
