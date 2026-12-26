"""Preserve separators within an ordered frame without admitting blank replies."""

import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
import sayu_compat as host
from target_transport import command_reply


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
