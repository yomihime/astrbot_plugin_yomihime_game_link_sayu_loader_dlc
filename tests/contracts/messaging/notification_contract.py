"""Compare one GsCore plugin with a sealed offline worker and real YGL consent."""

import argparse
import asyncio
from base64 import b64encode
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
from contracts.messaging.command_reply_contract import component  # noqa: E402
from contracts.support.reference import REFERENCE, copy_reference  # noqa: E402
from contracts.support.native_contract import offline  # noqa: E402
from contracts.integration.paired_dispatch_contract import loopback  # noqa: E402

SOURCE = ROOT / "tests/notification_fixture.py"
ENTRY = "NotificationFixture.py"
PLATFORM = "test-platform-1"
BOT = "fixture-bot"


def normalize(kind, value):
    return value if kind == "text" else ":".join(component(kind, value))


async def exercise(command):
    transcript = []

    async def expect(text, result, kind="direct"):
        messages = await command(text, kind)
        assert messages == [(kind, result)], (text, messages)
        transcript.extend(messages)

    async def notify(kind, mode, message):
        output = await command("later " + kind + " " + mode, "direct")
        async with asyncio.timeout(10):
            while True:
                await asyncio.sleep(0.1)
                poll = await command("poll", "direct")
                if ("direct", "waiting") not in poll:
                    output.extend(poll)
                    break
                poll.remove(("direct", "waiting"))
                output.extend(poll)
        assert output[0] == ("direct", "scheduled") and output[-1] == ("direct", mode + "=1"), (mode, output)
        if mode == "media":
            assert all(target == kind for target, _ in output[1:-1])
            assert [part.split(":")[0] for _, part in output[1:-1]] == [
                "first", "image", "second", "image", "file", "record"
            ], output
        else:
            assert output[1:-1] == [(kind, message)], (mode, output)
        transcript.extend(output)

    for kind in ("direct", "group"):
        await expect("remember", "registered", kind)
        await expect("inspect", "records=saved", kind)
        parts = await command("sequence", kind)
        assert parts == [(kind, "before"), ("direct", "middle"), (kind, "after")], parts
        transcript.extend(parts)
        await notify(kind, "send", "notice-saved")
        await notify(kind, "adapter", "adapter")
        await notify(kind, "media", None)
    await notify("direct", "broadcast", "broadcast")
    messages = await command("whisper", "group")
    assert messages == [("direct", "private")], messages
    transcript.extend(messages)
    await expect("forget", "removed", "group")
    await expect("inspect", "records=", "group")
    return transcript


async def native():
    sys.addaudithook(offline)
    sys.path.insert(0, str(Path.cwd()))
    from gsuid_core.utils.database import base_models

    await base_models.init_database()
    from gsuid_core.utils.database import startup

    await startup.create_core_tables()
    from gsuid_core.aps import start_scheduler, shutdown_scheduler
    from gsuid_core.bot import _Bot
    from gsuid_core.gss import gss
    from gsuid_core.handler import handle_event
    from gsuid_core.models import Message, MessageReceive
    from starlette.websockets import WebSocketState

    entry, = gss.load_plugin(Path.cwd() / "gsuid_core/plugins" / ENTRY)
    assert gss.cached_import(*entry) is not None
    output = []
    errors = []
    serial = 0

    class Socket:
        application_state = WebSocketState.CONNECTED

        async def send_bytes(self, data):
            # The native asynchronous sender catches transport exceptions. Carry
            # unexpected fields back to the test instead of losing them there.
            try:
                packet = json.loads(data)
                kind = packet["target_type"]
                assert packet["target_id"] == ("alice" if kind == "direct" else "room")
                frame = []
                for item in packet["content"]:
                    if item["type"] == "group":
                        assert kind == "group" and item["data"] == packet["target_id"]
                    else:
                        frame.append((kind, normalize(item["type"], item["data"])))
                assert frame
                output.extend(frame)
            except Exception as exc:
                errors.append(exc)

    client = _Bot(PLATFORM, Socket())
    gss.active_bot[PLATFORM] = client
    client.start_send_worker()
    processing = asyncio.create_task(client._process())
    await start_scheduler()

    async def command(text, kind):
        nonlocal serial
        serial += 1
        group = kind == "group"
        await handle_event(client, MessageReceive(
            user_id="alice", user_type=kind, bot_id=PLATFORM, bot_self_id=BOT,
            msg_id=str(serial), group_id="room" if group else None, user_pm=3 if group else 6,
            content=[Message("text", text)],
        ))
        await client.queue.join()
        await client._send_queue.join()
        if errors:
            raise errors[0]
        result = output[:]
        output.clear()
        return result

    try:
        async with asyncio.timeout(45):
            return await exercise(command)
    finally:
        await shutdown_scheduler()
        processing.cancel()
        client._send_task.cancel()
        await asyncio.gather(processing, client._send_task, return_exceptions=True)
        await base_models.engine.dispose()


class Group:
    group_id = "room"
    group_owner = "owner"
    group_admins = ["alice"]


async def paired(root, checkout, local):
    def setup():
        return packaged_fixture(
            root, local, "notification", SOURCE, ENTRY, public=True, account=True, notifications=True
        )

    modules = {"astrbot.core.platform.astrbot_message": SimpleNamespace(Group=Group)}
    components = {
        "image_factory": lambda data: ("image", "base64://" + b64encode(data).decode()),
        "file_factory": lambda name, path: ("file", name + "|" + b64encode(Path(path).read_bytes()).decode()),
        "audio_factory": lambda data: ("record", "base64://" + data),
    }
    with patch.dict(sys.modules, modules):
        async with mounted(root, checkout, "notification", setup, components=components) as fixture:
            ctx = fixture.context
            platform = SimpleNamespace(self_id=BOT, meta=lambda: SimpleNamespace(
                id=PLATFORM, name="aiocqhttp", support_proactive_message=True
            ))
            ctx.get_platform_inst = lambda key: platform if key == PLATFORM else None
            serial = 0

            async def invoke(text, kind="direct", actor="alice", *, thread=None):
                nonlocal serial
                serial += 1
                group = kind == "group"
                e = fixture.event("GroupMessage" if group else "FriendMessage", context=ctx, message=text)
                e.sender, e.conversation = actor, "room" if group else thread or actor
                e.get_self_id = lambda: BOT
                e.get_platform_name = lambda: "aiocqhttp"
                e.message_obj = SimpleNamespace(
                    message_id=str(serial), sender=SimpleNamespace(user_id=actor),
                    group=Group() if group else None,
                )
                e.should_call_llm = lambda flag: setattr(e, "call_llm", flag)
                return await fixture.adapter.handle_event(e)

            def drain():
                result = []
                for session, chain in ctx.calls:
                    assert session.startswith(PLATFORM + ":")
                    _, kind, target = session.split(":")
                    if kind == "FriendMessage":
                        assert target in ("alice", "bob", "second-thread")
                        kind = "direct"
                    else:
                        assert kind == "GroupMessage" and target == "room"
                        kind = "group"
                    result.extend(
                        (kind, p.text if hasattr(p, "text") else normalize(*p)) for p in chain.chain
                    )
                ctx.calls.clear()
                return result

            async def approve(kind, answer="允许", *, demote=False):
                op = "notify_group" if kind == "group" else "notify"
                work = asyncio.create_task(invoke("/ygl notification " + op + " on", kind))
                try:
                    async with asyncio.timeout(15):
                        while len(ctx.calls) < (2 if kind == "group" else 1) and not work.done():
                            await asyncio.sleep(0.02)
                    prompt = " ".join(line for _, line in drain())
                    codes = re.findall(r"/ygl ![0-9a-f]{16}", prompt)
                    assert len(codes) == 2, re.sub(r"![0-9a-f]+", "!", prompt)
                    assert await invoke(codes[1] + " 允许", kind, "bob")
                    if demote:
                        with patch.object(Group, "group_admins", []):
                            await invoke(codes[1] + " " + answer, kind)
                        await work
                        assert all("已授权" not in item for _, item in drain())
                        return
                    assert await invoke(codes[1] + " " + answer, kind) is None
                    status = await work
                    assert status is None, status
                    message, = drain()
                    assert ("已授权" if answer == "允许" else "未取得") in message[1], message
                    return codes[0]
                finally:
                    if not work.done():
                        work.cancel()
                        await asyncio.gather(work, return_exceptions=True)

            async def command(text, kind="direct", actor="alice"):
                op = "query" if kind == "group" else "account"
                await invoke("/ygl notification " + op + " " + text, kind, actor)
                return drain()

            async def scheduled(mode, expected):
                assert await command("later direct " + mode) == [("direct", "scheduled")]
                async with asyncio.timeout(6):
                    while (result := await command("poll")) == [("direct", "waiting")]:
                        await asyncio.sleep(0.05)
                assert result == [("direct", mode + expected)], result

            grants = fixture.core.notifications._grants
            await approve("direct", "拒绝")
            assert not grants
            await invoke("/ygl notification notify_group on", "group", "bob")
            assert not grants and not fixture.core.command_dialogues.pending
            assert all("已授权" not in item for _, item in drain())
            await approve("group", demote=True)
            assert not grants
            code = await approve("direct")
            await approve("group")
            assert len(grants) == 2
            result = await exercise(command)
            assert await command("inspect", actor="bob") == [("direct", "records=")]
            assert ("direct", "private") not in await command("whisper", "group", "bob")
            await scheduled("reassign", ":UnsupportedMessage")
            await scheduled("child", ":Unsupported")
            await scheduled("remember", "=1")
            assert await command("forget") == [("direct", "removed")]
            await scheduled("replay", ":Unsupported")
            assert await command("remember") == [("direct", "registered")]
            await invoke(code + " 取消", actor="bob")
            assert len(grants) == 2
            await invoke(code + " 取消")
            assert len(grants) == 1 and not drain()
            await scheduled("send", "=0")
            await approve("direct")
            await fixture.enable(False)
            assert not grants
            await fixture.enable(True)
            assert await command("inspect") == [("direct", "records=saved")]
            await scheduled("send", "=0")
            await approve("direct")
            await invoke("/ygl notification notify status")
            assert "已授权" in drain()[0][1]
            for action in ("status", "off"):
                await invoke("/ygl notification notify " + action, thread="second-thread")
                assert "未授权" in drain()[0][1] and len(grants) == 1
            await invoke("/ygl notification notify off")
            assert "已关闭" in drain()[0][1] and not grants
            await fixture.enable(False)
            return result


def main():
    if sys.argv[1:] == ["--native-child"]:
        result = asyncio.run(native())
        Path("output.json").write_text(json.dumps(result), encoding="utf8")
        return
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", type=Path, required=True)
    parser.add_argument("--local", type=Path, required=True)
    parser.add_argument("--native", type=Path, required=True)
    args = parser.parse_args()
    sys.addaudithook(loopback)
    with TemporaryDirectory() as temp:
        root = Path(temp)
        output = asyncio.run(paired(root, args.core.resolve(), args.local.resolve()))
    with TemporaryDirectory() as temp:
        root = Path(temp)
        copy_reference(REFERENCE, root)
        target = root / "gsuid_core/plugins" / ENTRY
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(SOURCE.read_bytes())
        subprocess.run(
            [args.native.resolve(), "-IB", "-X", "utf8", Path(__file__).resolve(), "--native-child"],
            cwd=root, check=True, timeout=100,
        )
        assert json.loads((root / "output.json").read_bytes()) == [list(item) for item in output]
        print(f"{len(output)} matching messages and consent, isolation and reload checks passed")


if __name__ == "__main__":
    main()
