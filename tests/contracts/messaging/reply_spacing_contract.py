"""Compare native adapter frames to ordered SDK replies, including Core validation."""

import argparse
import asyncio
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import ModuleType, SimpleNamespace

ROOT = Path(__file__).resolve().parents[3]
if not __package__:
    sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "scripts")]

from contracts.support.reference import copy_reference  # noqa: E402
from contracts.support.native_contract import offline  # noqa: E402

IMAGE = (
    "base64://iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC"
    "0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


async def send(bot, segment):
    await bot.send([segment.text("title"), segment.text("\n"), segment.text("body")])
    await bot.send([segment.text(" \t"), segment.image(IMAGE), segment.text("\r\n")])


async def native():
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
        await send(Bot(transport, ev, is_command=True), MessageSegment)
        await asyncio.wait_for(transport._send_queue.join(), 5)
        assert len(frames) == 2
        Path("frames.json").write_text(json.dumps(frames), encoding="utf8")
    finally:
        transport._send_task.cancel()
        await asyncio.gather(transport._send_task, return_exceptions=True)


async def compare(core, work):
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
        await send(bot, host.MessageSegment)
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
        try:
            replies.command_reply(invalid, view)
        except replies.UnsupportedProjection:
            continue
        raise AssertionError("blank frame or forward entry accepted")


if __name__ == "__main__":
    if sys.argv[1:] == ["--native"]:
        asyncio.run(native())
    else:
        parser = argparse.ArgumentParser()
        parser.add_argument("--reference", type=Path, required=True)
        parser.add_argument("--core", type=Path, required=True)
        args = parser.parse_args()
        with TemporaryDirectory() as tmp:
            work = Path(tmp)
            copy_reference(args.reference.resolve(), work)
            subprocess.run(
                [sys.executable, "-IB", "-X", "utf8", Path(__file__).resolve(), "--native"],
                cwd=work, check=True, timeout=40,
            )
            asyncio.run(compare(args.core.resolve(), work))
