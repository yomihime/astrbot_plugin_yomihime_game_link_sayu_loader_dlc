"""Targeted frames and ordering, including spacing between replies."""

import asyncio
import sys
import unittest
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
import sayu_compat as host
from sayu_compat import Bot, Event, Message, MessageSegment, UnsupportedMessage
from target_transport import BoundTarget, command_reply


class TargetTransportTest(unittest.IsolatedAsyncioTestCase):
    async def test_only_confirmed_followup_can_change_the_owner_message_id(self):
        from copy import deepcopy

        from target_transport import (
            confirm_followup,
            current_reply,
            private_command_reply,
            require_private_reply,
        )

        identity = dict(actor_id="owner", adapter_id="adapter", bot_self_id="bot",
                        conversation_kind="direct", message_id="initial")
        reply = Event(user_type="direct", user_id="owner", bot_id="adapter",
                      bot_self_id="bot", msg_id="next")
        with private_command_reply(identity):
            route = current_reply()
            with self.assertRaises(UnsupportedMessage):
                require_private_reply(route, reply, "direct", "owner")
            confirm_followup(reply)
            require_private_reply(route, reply, "direct", "owner")
            with self.assertRaises(UnsupportedMessage):
                require_private_reply(route, deepcopy(reply), "direct", "owner")
            with self.assertRaises(UnsupportedMessage):
                require_private_reply(route, reply, "direct", "other")
            reply.msg_id = "changed"
            with self.assertRaises(UnsupportedMessage):
                require_private_reply(route, reply, "direct", "owner")
        with private_command_reply(identity):
            reply.msg_id = "next"
            with self.assertRaises(UnsupportedMessage):
                require_private_reply(current_reply(), reply, "direct", "owner")

    async def test_followup_may_only_quote_the_original_group_command(self):
        from copy import copy

        from sayu_api.replies import FrameEncoder
        from target_transport import command_reply, confirm_followup

        identity = dict(actor_id="owner", adapter_id="adapter", bot_self_id="bot",
                        conversation_kind="group", group_id="room", message_id="initial")
        event = Event(user_type="group", group_id="room", user_id="owner", bot_id="adapter",
                      bot_self_id="bot", msg_id="next")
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
        import base64

        from sayu_api.replies import FrameEncoder
        from target_transport import command_reply

        identity = dict(actor_id="owner", adapter_id="adapter", bot_self_id="bot",
                        conversation_kind="direct", message_id="initial")
        event = Event(user_type="direct", user_id="owner", bot_id="adapter",
                      bot_self_id="bot", msg_id="initial")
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
        self.assertEqual(bot.messages, [{"node": [{"text": "one"}, {"text": "two"}]}])
        self.assertEqual(
            display_parts(bot.messages, account=False),
            [{"text": "one"}, {"text": "two"}],
        )
        with self.assertRaises(UnsupportedMessage):
            display_parts(bot.messages, account=True)
        with self.assertRaises(UnsupportedMessage):
            display_parts([*bot.messages, {"text": "after"}], account=False)
        seen = bot.messages.copy()
        with self.assertRaises(UnsupportedMessage):
            await bot.send(MessageSegment.node(["secret"] * 32))
        self.assertEqual(bot.messages, seen)
        self.assertEqual(bot.part_count, 3)

    async def test_unrepresentable_send_options_leave_prior_calls_intact(self):
        bot = Bot(None, Event(user_type="group", group_id="room", user_id="alice"))
        await bot.send("before")
        for options in (
            {"wait_recall": True},
            {"extra_metadata": {"ref": "x"}},
            {"at_sender": True},
        ):
            with self.assertRaises(UnsupportedMessage):
                await bot.send("after", **options)
        with self.assertRaises(UnsupportedMessage):
            await bot.send(["no partial", Message("at", "alice")])
        with self.assertRaises(UnsupportedMessage):
            await bot.send("file://private/fixture.png")
        self.assertEqual(
            (bot.messages, bot.text_size, bot.part_count), ([{"text": "before"}], 6, 1)
        )

    async def test_attachment_failure_has_no_partial_reply_or_target_send(self):
        emit = AsyncMock()
        bot = Bot._bound(target_transport=BoundTarget("direct", "recipient", emit))
        await bot.send("before")
        with self.assertRaises(UnsupportedMessage):
            await bot.send(["partial reply", MessageSegment.file(b"x", "x.bin")])
        self.assertEqual(bot.messages, [{"text": "before"}])
        self.assertEqual(bot.text_size, len("before"))
        for message in (
            Message("file", "bad|link://example"),
            Message("file", "../escape|YQ=="),
            Message("file", "short|abc"),
            Message("at", "forged"),
        ):
            with self.assertRaises(UnsupportedMessage):
                await bot.target_send(["partial", message], "direct", "recipient")
        with self.assertRaises(UnsupportedMessage):
            await bot.target_send("test", "direct", "other")
        emit.assert_not_awaited()
        with self.assertRaises(UnsupportedMessage):
            MessageSegment.file(Path("local.txt"), "fixture.bin")
        link = MessageSegment.file("https://example.invalid/resource", "fixture.bin")
        self.assertEqual(
            link.data, "fixture.bin|link://https://example.invalid/resource"
        )
        with self.assertRaises(UnsupportedMessage):
            await bot.target_send(link, "direct", "recipient")
        emit.assert_not_awaited()

    async def test_transport_failures_propagate(self):
        emit = AsyncMock(side_effect=OSError("offline"))
        bot = Bot._bound(target_transport=BoundTarget("direct", "recipient", emit))
        with self.assertRaises(OSError):
            await bot.target_send("test", "direct", "recipient")
        self.assertEqual(bot.messages, [])

    async def test_interaction_timeout_and_unbound_rejection(self):
        class Interaction:
            prompt = AsyncMock()

            async def receive(self, multi):
                await asyncio.Event().wait()

        interaction = Interaction()
        bot = Bot._bound(interaction=interaction)
        self.assertIsNone(await bot.receive_resp("question", timeout=0.01))
        interaction.prompt.assert_awaited_once_with("question")
        with self.assertRaises(TimeoutError):
            await bot.receive_mutiply_resp(timeout=0.01)
        with self.assertRaises(UnsupportedMessage):
            await Bot(None, Event()).receive_resp("question")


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
