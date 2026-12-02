"""Interaction state stays local to the bound Bot and cannot supply host authority."""

import asyncio
from copy import deepcopy
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
import sayu_compat as host
from plugin_messages import Event
from target_transport import UnsupportedMessage


class Conversation:
    def __init__(self):
        self.prompt = AsyncMock()
        self.queue = asyncio.Queue()
        self.entered = asyncio.Event()

    async def receive(self, multi):
        self.entered.set()
        return await self.queue.get()


class BotInteractionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.origin = Event(
            user_type="group",
            group_id="room",
            user_id="actor",
            bot_id="adapter",
            bot_self_id="instance",
            real_bot_id="platform",
            WS_BOT_ID="connection",
            user_pm=6,
            sender={"role": "member"},
            task_id="invocation",
        )
        self.port = Conversation()
        self.bot = host.Bot(ev=self.origin, interaction=self.port)

    async def test_other_user_instance_permission_or_task_has_no_reply(self):
        for key, value in (
            ("user_id", "unrelated"),
            ("group_id", "elsewhere"),
            ("user_type", "direct"),
            ("bot_id", "other-adapter"),
            ("bot_self_id", "other-instance"),
            ("WS_BOT_ID", "other-connection"),
            ("real_bot_id", "other-platform"),
            ("user_pm", 0),
            ("sender", {"role": "admin"}),
            ("task_id", "other-task"),
            ("task_event", asyncio.Event()),
        ):
            for method in (self.bot.receive_resp, self.bot.receive_mutiply_resp):
                with self.subTest(field=key, method=method.__name__):
                    event = deepcopy(self.origin)
                    setattr(event, key, value)
                    self.port.queue.put_nowait(event)
                    with self.assertRaises(UnsupportedMessage):
                        await method(timeout=1)
                    self.assertIs(self.bot.ev, self.origin)

    async def test_one_waiter_per_instance_and_cleanup_after_cancellation(self):
        other = host.Bot(ev=deepcopy(self.origin), interaction=Conversation())
        waiting = asyncio.create_task(self.bot.receive_resp(timeout=2))
        await self.port.entered.wait()
        self.assertEqual(self.bot.receive_mode.value, "single")
        self.assertEqual(other.receive_mode.value, "idle")
        with self.assertRaises(UnsupportedMessage):
            await self.bot.receive_mutiply_resp("overlap")
        self.port.prompt.assert_not_awaited()
        waiting.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiting
        self.assertEqual(self.bot.receive_mode.value, "idle")
        reply = deepcopy(self.origin)
        reply.text = "reply"
        self.port.queue.put_nowait(reply)
        self.assertIs(await self.bot.receive_resp(), reply)
        self.assertIs(self.bot.ev, reply)
        self.assertEqual(other.ev.text, "")

    async def test_actual_dispatch_has_mode_but_no_host_receive_port(self):
        with TemporaryDirectory() as root:
            host.install("ReceiveFixture", "rc", Path(root), runtime_mode="package")
            from gsuid_core.bot import BotReceiveMode

            observed = []
            service = host.SV("receive-observer")

            @service.on_fullmatch(("single", "multi"))
            async def wait(bot, ev):
                observed.append((bot.receive_mode, bot.ev is ev, bot.messages))
                method = (
                    bot.receive_mutiply_resp
                    if ev.command == "multi"
                    else bot.receive_resp
                )
                await method("private question")

            for name in ("single", "multi"):
                with self.assertRaises(UnsupportedMessage):
                    await host.dispatch(
                        "rc" + name,
                        actor_id="owner",
                        adapter_id="local",
                        conversation_kind="direct",
                    )
            self.assertEqual(observed, [(BotReceiveMode.IDLE, True, [])] * 2)
