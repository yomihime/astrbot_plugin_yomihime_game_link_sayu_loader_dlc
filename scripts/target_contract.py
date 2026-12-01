"""Compare target, attachment and interaction behavior with a pinned native Bot."""

import argparse
import asyncio
import hashlib
import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from native_contract import REFERENCE_COMMIT, copy_reference, offline  # noqa: E402

RECIPIENT = "fixture-room"


async def targeted_cases(bot, segment):
    await bot.target_send("first", "group", RECIPIENT)
    await bot.target_send(
        [segment.text("second"), segment.file(b"\x00fixture\xff", "sample.bin")],
        "group",
        RECIPIENT,
    )


async def interaction_cases(bot, deliver):
    responses = []
    for multi in (False, True):
        method = bot.receive_mutiply_resp if multi else bot.receive_resp
        waiting = asyncio.create_task(method(timeout=2))
        await asyncio.sleep(0)
        user = "second-user" if multi else "origin-user"
        deliver(multi, user)
        event = await waiting
        responses.append([event.user_id, event.text])
    return responses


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
    ev = Event(
        bot_id="astrbot",
        real_bot_id="astrbot",
        bot_self_id="fixture",
        user_type="group",
        group_id="inbound-room",
        user_id="origin-user",
    )
    bot = Bot(transport, ev)
    transport.start_send_worker()
    try:
        await targeted_cases(bot, MessageSegment)
        await asyncio.wait_for(transport._send_queue.join(), 5)

        def deliver(multi, user):
            response = Event(user_id=user, group_id=ev.group_id, text="answer")
            if multi:
                assert bot.get_mutiply_instances()[bot.session_id] is bot
                bot.mutiply_resp.append(response)
                bot.set_mutiply_event()
            else:
                assert bot.get_instances()[bot.session_id] is bot
                bot.resp.append(response)
                bot.set_event()

        responses = await interaction_cases(bot, deliver)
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
    finally:
        transport._send_task.cancel()
        await asyncio.gather(transport._send_task, return_exceptions=True)
    return {
        "frames": saved_frames,
        "interactive": responses,
        "direct": direct_messages,
        "summaries": summaries(message_list_to_str, Message),
    }


async def loader(worker):
    sys.path.insert(0, str(worker or ROOT / "worker"))
    from sayu_compat import (
        Bot,
        Event,
        Message,
        MessageSegment,
        UnsupportedMessage,
        message_list_to_str,
    )
    from target_transport import BoundTarget

    frames = []

    async def emit(parts):
        frames.append(
            {"target_type": "group", "target_id": RECIPIENT, "content": parts}
        )

    class Interaction:
        def __init__(self):
            self.events = {False: asyncio.Queue(), True: asyncio.Queue()}

        def deliver(self, multi, user):
            self.events[multi].put_nowait(Event(user_id=user, text="answer"))

        async def receive(self, multi):
            return await self.events[multi].get()

    conversation = Interaction()
    bound = Bot(
        target_transport=BoundTarget("group", RECIPIENT, emit), interaction=conversation
    )
    await targeted_cases(bound, MessageSegment)
    responses = await interaction_cases(bound, conversation.deliver)
    production = Bot()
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
    assert not production.messages and not bound.messages and len(frames) == 2
    direct = Bot(ev=Event(user_type="direct", user_id="origin-user"))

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
    return {
        "frames": frames,
        "interactive": responses,
        "direct": direct_messages,
        "summaries": summaries(message_list_to_str, Message),
        "explicitly_unsupported": refused,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--reference", type=Path, default=ROOT / ".sayu-local/reference"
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
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            sources = copy_reference(args.reference, work)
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
        if (
            observed["frames"] != projected["frames"]
            or observed["interactive"] != projected["interactive"]
            or observed["direct"] != projected["direct"]
            or observed["summaries"] != projected["summaries"]
        ):
            raise AssertionError("native and Loader transport observations differ")
        receipt = {
            "reference": REFERENCE_COMMIT,
            "sources": sources,
            "worker_sha256": hashlib.sha256(args.worker.read_bytes()).hexdigest()
            if args.worker
            else None,
            "native": observed,
            "loader": projected,
        }
    args.output.write_text(
        json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8"
    )


if __name__ == "__main__":
    main()
