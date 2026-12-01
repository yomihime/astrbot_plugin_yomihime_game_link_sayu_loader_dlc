import asyncio
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
from sayu_compat import Bot, Event, Message, MessageSegment, UnsupportedMessage
from target_transport import BoundTarget


class TargetTransportTest(unittest.IsolatedAsyncioTestCase):
    async def test_forward_keeps_its_boundary_and_cannot_be_published_flat(self):
        from images import display_parts

        bot = Bot(ev=Event(user_type="direct", user_id="alice"))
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
        bot = Bot(ev=Event(user_type="group", group_id="room", user_id="alice"))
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
        bot = Bot(target_transport=BoundTarget("direct", "recipient", emit))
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
        bot = Bot(target_transport=BoundTarget("direct", "recipient", emit))
        with self.assertRaises(OSError):
            await bot.target_send("test", "direct", "recipient")
        self.assertEqual(bot.messages, [])

    async def test_interaction_timeout_and_unbound_rejection(self):
        class Interaction:
            prompt = AsyncMock()

            async def receive(self, multi):
                await asyncio.Event().wait()

        interaction = Interaction()
        bot = Bot(interaction=interaction)
        self.assertIsNone(await bot.receive_resp("question", timeout=0.01))
        interaction.prompt.assert_awaited_once_with("question")
        with self.assertRaises(TimeoutError):
            await bot.receive_mutiply_resp(timeout=0.01)
        with self.assertRaises(UnsupportedMessage):
            await Bot().receive_resp("question")
