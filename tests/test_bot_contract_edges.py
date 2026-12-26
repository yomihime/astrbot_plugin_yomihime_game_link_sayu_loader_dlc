"""Local adapter bookkeeping cannot grant platform access."""

import asyncio
from copy import deepcopy
from enum import Enum
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
from plugin_gss import _Bot
from plugin_messages import Event
from port_errors import Unsupported
from sayu_api.bot import Bot
from sayu_api.connection import CommandChannel
from sayu_api.services import modify_func
from target_transport import UnsupportedMessage


class LocalAdapterTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.states = Enum("RecallCapabilityState", "PROBING SUPPORTED UNSUPPORTED")
        modules = {
            "gsuid_core.bot": SimpleNamespace(command_semaphore=1),
            "plugin_bot_hooks": SimpleNamespace(RecallCapabilityState=self.states),
        }
        self.enterContext(patch.dict(sys.modules, modules))
        self.low = _Bot("socket")
        self.origin = Event(
            bot_id="adapter", bot_self_id="instance", WS_BOT_ID="socket",
            user_type="group", group_id="room", user_id="actor",
        )

    async def test_capability_does_not_authorize_delivery(self):
        self.assertIs(self.low.recall_capability_state, self.states.PROBING)
        self.low._supports_recall = True
        self.assertIs(self.low.recall_capability_state, self.states.SUPPORTED)
        bot = Bot(self.low, self.origin)
        with self.assertRaises(Unsupported):
            await bot.send("payload")
        with self.assertRaises(UnsupportedMessage):
            await bot.receive_resp("prompt")
        self.low._supports_recall = False
        self.assertIs(self.low.recall_capability_state, self.states.UNSUPPORTED)
        self.low._bind(CommandChannel(None))
        self.low._supports_recall = True
        self.assertIs(self.low.recall_capability_state, self.states.UNSUPPORTED)
        with self.assertRaises(UnsupportedMessage):
            await bot.receive_resp(timeout=0)
        with self.assertRaises(UnsupportedMessage):
            await Bot(self.low, self.origin).receive_resp(timeout=0)

    async def test_replacement_and_identity(self):
        first, second = Bot(self.low, self.origin), Bot(self.low, self.origin)
        old = asyncio.create_task(first.receive_resp(timeout=1))
        await asyncio.sleep(0)
        self.assertIs(Bot.instances[first.session_id], first)
        new = asyncio.create_task(second.receive_resp(timeout=1))
        await asyncio.sleep(0)
        old.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await old
        self.assertIs(Bot.instances[first.session_id], second)
        reply = deepcopy(self.origin)
        reply.user_pm = 0
        second.resp.append(reply)
        second.set_event()
        with self.assertRaises(UnsupportedMessage):
            await new
        self.assertIs(second.ev, self.origin)
        self.assertFalse(Bot.instances)

    async def test_group_owner_survives_other_callback(self):
        @modify_func
        async def receive(bot, event):
            return await bot.receive_mutiply_resp(timeout=1)

        other = deepcopy(self.origin)
        other.user_id = "another"
        first, second = Bot(self.low, self.origin), Bot(self.low, other)
        a = asyncio.create_task(receive(first, self.origin))
        b = asyncio.create_task(receive(second, other))
        await asyncio.sleep(0)
        for bot, task in ((second, b), (first, a)):
            self.assertEqual(Bot.mutiply_map["room"], first.session_id)
            bot.mutiply_resp.append(bot.ev)
            bot.set_mutiply_event()
            self.assertIs(await task, bot.ev)
            self.assertNotIn(bot.session_id, Bot.mutiply_instances)
        self.assertFalse(Bot.mutiply_map)
