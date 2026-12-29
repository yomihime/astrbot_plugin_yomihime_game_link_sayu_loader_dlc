"""Targeted frames and ordering, including spacing between replies."""

import asyncio
import base64
import json
import socket
import sys
import unittest
from contextlib import contextmanager
from copy import copy, deepcopy
from dataclasses import asdict, replace
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
import sayu_compat as host
from sayu_compat import Bot, Event, Message, MessageSegment, UnsupportedMessage
from plugin_notifications import Destination, Notifications, PreparedNotice
from port_errors import Unsupported
from sayu_api.replies import FrameEncoder
from target_transport import (
    BoundTarget, command_reply, confirm_followup, current_reply, private_command_reply, require_private_reply,
)


class TargetTransportTest(unittest.IsolatedAsyncioTestCase):
    def command(self, *, group=None, message="next"):
        kind = "group" if group else "direct"
        fields = {"group_id": group} if group else {}
        identity = dict(actor_id="owner", adapter_id="adapter", bot_self_id="bot",
                        conversation_kind=kind, message_id="initial", **fields)
        event = Event(user_type=kind, user_id="owner", bot_id="adapter", bot_self_id="bot", msg_id=message, **fields)
        return identity, event

    async def test_only_confirmed_followup_can_change_the_owner_message_id(self):
        identity, reply = self.command()
        with private_command_reply(identity):
            route = current_reply()
            with self.assertRaises(UnsupportedMessage):
                require_private_reply(route, reply, "direct", "owner")
            confirm_followup(reply)
            require_private_reply(route, reply, "direct", "owner")
            for event, recipient in ((deepcopy(reply), "owner"), (reply, "other")):
                with self.subTest(recipient=recipient), self.assertRaises(UnsupportedMessage):
                    require_private_reply(route, event, "direct", recipient)
            reply.msg_id = "changed"
            with self.assertRaises(UnsupportedMessage):
                require_private_reply(route, reply, "direct", "owner")
        with private_command_reply(identity):
            reply.msg_id = "next"
            with self.assertRaises(UnsupportedMessage):
                require_private_reply(current_reply(), reply, "direct", "owner")

    async def test_followup_may_only_quote_the_original_group_command(self):
        identity, event = self.command(group="room")
        quote = Message("reply", "initial")
        with command_reply(identity, ordered=True) as route:
            encoder = FrameEncoder(True, route, event)
            with self.assertRaises(UnsupportedMessage):
                encoder.encode(quote)
            confirm_followup(event)
            self.assertEqual(encoder.encode(quote), [{"quote_command": True}])
            for target in ("next", "unrelated"):
                with self.assertRaises(UnsupportedMessage):
                    encoder.encode(Message("reply", target))
            with self.assertRaises(UnsupportedMessage):
                FrameEncoder(True, route, copy(event)).encode(quote)

            async def detached():
                encoder.encode(quote)

            with self.assertRaises(UnsupportedMessage):
                await asyncio.create_task(detached())
        with self.assertRaises(UnsupportedMessage):
            encoder.encode(quote)

    async def test_file_prefix_does_not_bypass_command_attachment_checks(self):
        identity, event = self.command(message="initial")
        with command_reply(identity, ordered=True) as route:
            def encode(value):
                return FrameEncoder(True, route, event).encode(Message("file", value))

            self.assertEqual(encode("a.txt|base64://YQ=="), [{"file": "a.txt|YQ=="}])
            ref = base64.b64encode(b"ygls1_" + b"a" * 64).decode()
            for bad in (
                "../a.txt|base64://YQ==", "a.txt|link://https://example.invalid",
                "a.txt|base64://YX==", "a.txt|file://a", "a.txt|base64://base64://YQ==",
                "a.txt|base64://" + ref, "a.txt|base64://" + "A" * 1400000,
            ):
                with self.assertRaises(UnsupportedMessage):
                    encode(bad)

    async def test_inline_images_require_explicit_support_and_validate_the_entire_frame(self):
        from PIL import Image

        stream = BytesIO()
        Image.new("RGB", (6, 5), "blue").save(stream, format="PNG")
        raw = stream.getvalue()
        encoded = MessageSegment.image(raw)
        emit = AsyncMock()
        plain = BoundTarget("direct", "actor", emit)
        allowed = BoundTarget("direct", "actor", emit, images=True)
        with self.assertRaises(UnsupportedMessage):
            await plain.send("direct", "actor", encoded)
        for bad in (raw[:15], Message("image", "base64://broken"), Message("image", "link://external"),
                    Message("image", "file://local"), Message("image", Path("file"))):
            with self.assertRaises(UnsupportedMessage):
                await allowed.send("direct", "actor", ["first", encoded, bad])
        emit.assert_not_awaited()
        await allowed.send("direct", "actor", ["before", raw, "after"])
        emit.assert_awaited_once_with([
            {"type": "text", "data": "before"}, {"type": "image", "data": encoded.data},
            {"type": "text", "data": "after"},
        ])

    async def test_target_send_preserves_adapter_result_and_metadata(self):
        ev = Event(real_bot_id="adapter", bot_self_id="self", msg_id="original")
        bridge = AsyncMock()
        bridge.target_send.return_value = "receipt"
        result = await Bot(bot=bridge, ev=ev).target_send(
            "content", "channel", "room", True, "actor", "source", True
        )
        self.assertEqual(result, "receipt")
        bridge.target_send.assert_awaited_once_with(
            "content", "channel", "room", "adapter", "self", "original",
            True, "actor", "source", wait_recall=True,
        )

    async def test_target_send_requires_current_conversation_and_exact_recipient(self):
        from plugin_interaction import Conversation

        emit = AsyncMock()
        convo = Conversation(BoundTarget("direct", "actor", emit), adapter="adapter",
                             receiver="self", actor="actor", message_id="original")
        ev = Event(user_type="direct", user_id="actor", bot_id="adapter", bot_self_id="self", msg_id="original")
        bot = Bot._bound(ev=ev, interaction=convo)
        with convo.open(dict(adapter_id="adapter", bot_self_id="self", actor_id="actor",
                             message_id="original", conversation_kind="direct")):
            await bot.target_send("ok", "direct", "actor")
            with self.assertRaises(UnsupportedMessage):
                await bot.target_send("other", "direct", "elsewhere")
            with self.assertRaises(UnsupportedMessage):
                await bot.target_send("recall", "direct", "actor", wait_recall=True)
        with self.assertRaises(UnsupportedMessage):
            await bot.target_send("expired", "direct", "actor")
        self.assertEqual(convo.sent, 1)
        emit.assert_awaited_once_with([{"type": "text", "data": "ok"}])

    async def test_command_metadata_only_decorates_command_replies(self):
        ev = Event(user_type="group", group_id="room", user_id="sender", msg_id="original")
        for command, metadata, decorate in (
            (False, None, False), (True, None, True), (True, {"proactive": True}, False),
            (True, {"speech_channel": "command"}, True),
            (True, {"speech_channel": "ambient"}, False),
        ):
            bridge = AsyncMock()
            bot = Bot(bot=bridge, ev=ev, is_command=command)
            await bot.send("body", extra_metadata=metadata)
            sent = bridge.target_send.await_args
            self.assertEqual(sent.args[:3], ("body", "group", "room"))
            self.assertIs(sent.kwargs["auto_decorate"], decorate)
            self.assertEqual(sent.kwargs["quote_msg_id"], "original" if decorate else "")
            self.assertEqual(sent.kwargs["extra_metadata"], metadata)

    async def test_forward_keeps_its_boundary_and_cannot_be_published_flat(self):
        from images import display_parts

        bot = Bot(None, Event(user_type="direct", user_id="alice"))
        await bot.send(["one", "two"])
        parts = [{"text": "one"}, {"text": "two"}]
        self.assertEqual(bot.messages, [{"node": parts}])
        self.assertEqual(display_parts(bot.messages, account=False), parts)
        for account, messages in ((True, bot.messages), (False, [*bot.messages, {"text": "after"}])):
            with self.subTest(account=account), self.assertRaises(UnsupportedMessage):
                display_parts(messages, account=account)
        seen = bot.messages.copy()
        with self.assertRaises(UnsupportedMessage):
            await bot.send(MessageSegment.node(["secret"] * 32))
        self.assertEqual(bot.messages, seen)
        self.assertEqual(bot.part_count, 3)

    async def test_unrepresentable_send_options_leave_prior_calls_intact(self):
        bot = Bot(None, Event(user_type="group", group_id="room", user_id="alice"))
        await bot.send("before")
        for index, (message, options) in enumerate((
            ("after", {"wait_recall": True}), ("after", {"extra_metadata": {"ref": "x"}}),
            ("after", {"at_sender": True}), (["no partial", Message("at", "alice")], {}),
            ("file://private/fixture.png", {}),
        )):
            with self.subTest(case=index), self.assertRaises(UnsupportedMessage):
                await bot.send(message, **options)
        self.assertEqual((bot.messages, bot.text_size, bot.part_count), ([{"text": "before"}], 6, 1))

    async def test_attachment_failure_has_no_partial_reply_or_target_send(self):
        emit = AsyncMock()
        bot = Bot._bound(target_transport=BoundTarget("direct", "recipient", emit))
        await bot.send("before")
        with self.assertRaises(UnsupportedMessage):
            await bot.send(["partial reply", MessageSegment.file(b"x", "x.bin")])
        self.assertEqual(bot.messages, [{"text": "before"}])
        self.assertEqual(bot.text_size, len("before"))
        with self.assertRaises(UnsupportedMessage):
            MessageSegment.file(Path("local.txt"), "fixture.bin")
        link = MessageSegment.file("https://example.invalid/resource", "fixture.bin")
        self.assertEqual(link.data, "fixture.bin|link://https://example.invalid/resource")
        for message, recipient in (
            (["partial", Message("file", "bad|link://example")], "recipient"),
            (["partial", Message("file", "../escape|YQ==")], "recipient"),
            (["partial", Message("file", "short|abc")], "recipient"),
            (["partial", Message("at", "forged")], "recipient"),
            ("test", "other"), (link, "recipient"),
        ):
            with self.subTest(message=message), self.assertRaises(UnsupportedMessage):
                await bot.target_send(message, "direct", recipient)
        emit.assert_not_awaited()

    async def test_transport_failures_propagate(self):
        emit = AsyncMock(side_effect=OSError("offline"))
        bot = Bot._bound(target_transport=BoundTarget("direct", "recipient", emit))
        with self.assertRaises(OSError):
            await bot.target_send("test", "direct", "recipient")
        self.assertEqual(bot.messages, [])


class ReplySpacingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        host.install("Spacing", "sp", folder, runtime_mode="package")

    def bind(self):
        event = dict(actor_id="actor", adapter_id="adapter", conversation_kind="direct", message_id="msg")
        self.route = self.enterContext(command_reply(event, ordered=True))
        self.bot = host.Bot(None, host.command_event("read", **event))
        self.bot._dispatched = True
        self.bot._reply_route = self.route

    async def test_separators_are_real_parts_and_count_toward_both_limits(self):
        self.bind()
        parts = ["title", "\r\n", "  ", "body", "\t"]
        await self.bot.send([host.MessageSegment.text(s) for s in parts])
        expected = [[{"text": value} for value in parts]]
        self.assertEqual(self.route.frames, expected)
        for invalid in ([" " * (16384 - len("".join(parts)))], ["\n"] * (32 - len(parts))):
            with self.assertRaises(host.UnsupportedMessage):
                await self.bot.send([host.MessageSegment.text("x"), *invalid])
        self.assertEqual(self.route.frames, expected)
        await self.bot.send("next")
        self.assertEqual(self.route.frames[-1], [{"text": "next"}])

    async def test_check_each_frame_after_forward_policy(self):
        from gsuid_core import bot

        self.bind()
        for mode in ("允许", "全部拆成单独消息"):
            bot.enable_forward = mode
            with self.assertRaises(host.UnsupportedMessage):
                await self.bot.send(["one", "\t", "two"])
        with self.assertRaises(host.UnsupportedMessage):
            await self.bot.send(" \n")
        self.assertEqual(self.route.frames, [])
        bot.enable_forward = "合并为一条消息"
        await self.bot.send(["one", "\t", "two"])
        self.assertEqual(self.route.frames, [[{"text": s} for s in ("one", "\n", "\t", "\n", "two")]])

    async def test_split_limit_precedes_direct_cleanup_and_size_filtering(self):
        from gsuid_core import bot
        from plugin_notifications import prepare_notice

        self.bind()
        m = host.MessageSegment
        node = m.node([m.at("actor"), m.text("one"), m.image_size((2, 3)), m.text("two")])
        for mode, items in (("1", []), ("2", ["one"]), ("3", ["one"]), ("全部拆成单独消息", ["one", "two"])):
            with self.subTest(mode=mode):
                bot.enable_forward = mode
                before = len(self.route.frames)
                await self.bot.send(node)
                expected = [[{"text": value}] for value in items]
                self.assertEqual(self.route.frames[before:], expected)
                if items:
                    notice = await prepare_notice(node, "adapter", "receiver", "direct")
                    self.assertEqual(notice.frames, expected)
                else:
                    with self.assertRaises(host.UnsupportedMessage):
                        await prepare_notice(node, "adapter", "receiver", "direct")
        self.assertEqual([item.type for item in node.data], ["at", "text", "image_size", "text"])


ALICE = Destination("adapter", "bot", "direct", "alice", "alice", "a" * 48)
MESSAGE = PreparedNotice([], [[{"text": "delivered once"}]])


class NotificationTransportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        local, remote = socket.socketpair()
        self.addCleanup(remote.close)
        self.addCleanup(local.close)
        self.channel = Notifications(*await asyncio.open_connection(sock=local))
        self.addAsyncCleanup(self.channel.close)
        self.reader, self.writer = await asyncio.open_connection(sock=remote)
        self.addAsyncCleanup(self.writer.wait_closed)
        self.addCleanup(self.writer.close)

    @contextmanager
    def command(self, group=None, *, actor=ALICE.actor):
        event = dict(
            actor_id=actor, adapter_id=ALICE.adapter, bot_self_id=ALICE.receiver,
            message_id="id", conversation_kind="group" if group else "direct", group_id=group,
        )
        with command_reply(event, ordered=True) as route:
            route.connection = SimpleNamespace(bot=SimpleNamespace(notifications=self.channel))
            yield route

    async def request(self):
        async with asyncio.timeout(2):
            size = int.from_bytes(await self.reader.readexactly(4), "big")
            return json.loads(await self.reader.readexactly(size))

    async def receipt(self, seq, **fields):
        payload = json.dumps({"seq": seq, **fields}).encode()
        self.writer.write(len(payload).to_bytes(4, "big") + payload)
        await self.writer.drain()

    async def send(self):
        with self.command() as route:
            # The transport cancellation cases start after target resolution.
            route.destinations = frozenset({ALICE})
            await self.channel.emit(ALICE, MESSAGE)
            return route.notification_accepted

    async def test_retained_and_relabelled_targets_cannot_cross_invocations(self):
        async def resolve():
            with self.command():
                return await self.channel.resolve("adapter", "bot", "direct", "alice")

        lookup = asyncio.create_task(resolve())
        self.assertEqual(await self.request(), {"op": "routes", "seq": 1})
        await self.receipt(1, routes=[asdict(ALICE)])
        borrowed = await lookup
        with self.command(actor="bob") as route:
            for target in (borrowed, replace(borrowed, actor="bob", recipient="bob")):
                with self.assertRaises(UnsupportedMessage):
                    await self.channel.emit(target, MESSAGE)
            self.assertFalse(route.notification_accepted)
        with self.command(), self.assertRaises(UnsupportedMessage):
            await self.channel.emit(borrowed, MESSAGE)
        self.assertEqual(self.channel._sequence, 1)

    async def test_missing_flush_cannot_overtake_a_pending_reply(self):
        with self.command() as route:
            route.destinations = frozenset({ALICE})
            route.frames = [[{"text": "first"}]]
            with self.assertRaises(UnsupportedMessage):
                await self.channel.emit(ALICE, MESSAGE)
            self.assertFalse(route.notification_accepted)
        self.assertEqual(self.channel._sequence, 0)

    async def submit(self, seq):
        command = asyncio.create_task(self.send())
        self.assertEqual(await self.request(), dict(seq=seq, op="send", ticket=ALICE.ticket, frames=MESSAGE.frames))
        return command

    async def test_cancellation_preserves_receipt_order(self):
        for seq, stage in ((1, "queued"), (3, "submitted")):
            with self.subTest(stage=stage):
                first = await self.submit(seq)
                if stage == "queued":
                    cancelled = asyncio.create_task(self.send())
                    await asyncio.sleep(0)
                else:
                    cancelled = first
                cancelled.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await cancelled
                if stage == "queued":
                    await self.receipt(seq, status="accepted")
                    self.assertTrue(await first)
                    following = await self.submit(seq + 1)
                else:
                    following = asyncio.create_task(self.send())
                    await self.receipt(seq, status="unknown")
                    self.assertEqual((await self.request())["seq"], seq + 1)
                await self.receipt(seq + 1, status="accepted")
                self.assertTrue(await following)
                self.assertFalse(self.writer.is_closing())

    async def test_rejected_stale_and_partial_never_become_accepted(self):
        for seq, response in enumerate((
            {"status": "rejected"}, {"status": "unknown"}, {"status": "accepted", "partial": True},
        ), 1):
            send = await self.submit(seq)
            await self.receipt(seq, **response)
            with self.assertRaises(UnsupportedMessage):
                await send

    async def test_lost_order_closes_channel_and_does_not_replay(self):
        send = await self.submit(1)
        await self.receipt(0, status="accepted")
        with self.assertRaisesRegex(UnsupportedMessage, "unknown"):
            await send
        with self.assertRaises(Unsupported):
            await self.send()
        async with asyncio.timeout(2):
            self.assertEqual(await self.reader.read(), b"")

    async def test_child_task_does_not_inherit_grant(self):
        with self.command(), self.assertRaises(Unsupported):
            await asyncio.create_task(self.channel.destinations())
        with self.assertRaises(Unsupported):
            await self.channel.destinations()
        self.assertEqual(self.channel._sequence, 0)

    async def test_directory_filters_by_command_and_rejects_ambiguous_entries(self):
        room = replace(ALICE, kind="group", recipient="room", ticket="b" * 48)
        routes = [asdict(x) for x in [
            ALICE, room, replace(room, recipient="other", ticket="c" * 48),
            replace(ALICE, actor="bob", recipient="bob", ticket="d" * 48),
            replace(ALICE, receiver="other", ticket="e" * 48),
        ]]

        async def lookup(group):
            with self.command(group):
                return await self.channel.destinations()

        cases = [(None, routes, [ALICE]), ("room", routes, [ALICE, room])]
        cases.extend((None, [asdict(ALICE), invalid], None) for invalid in (
            asdict(ALICE), dict(asdict(ALICE), actor="other"), dict(asdict(room), ticket=ALICE.ticket),
        ))
        for number, (group, entries, expected) in enumerate(cases, 1):
            with self.subTest(group=group, seq=number):
                query = asyncio.create_task(lookup(group))
                self.assertEqual(await self.request(), dict(op="routes", seq=number))
                await self.receipt(number, routes=entries)
                if expected is None:
                    with self.assertRaises(Unsupported):
                        await query
                else:
                    self.assertEqual(await query, expected)
