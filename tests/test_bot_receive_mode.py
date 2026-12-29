"""Bound bot interactions, message bookkeeping and platform boundaries."""

import asyncio
import json
import sys
import unittest
from copy import deepcopy
from enum import Enum
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
import sayu_compat as host
from plugin_gss import _Bot
from plugin_interaction import Conversation as BoundConversation
from plugin_messages import Event
from port_errors import Unsupported
from sayu_api.bot import Bot
from sayu_api.connection import CommandChannel
from sayu_api.services import modify_func
from target_transport import BoundTarget, UnsupportedMessage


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
        self.bot = host.Bot._bound(ev=self.origin, interaction=self.port)

    async def test_interaction_timeout_and_unbound_rejection(self):
        self.assertIsNone(await self.bot.receive_resp("question", timeout=0.01))
        self.port.prompt.assert_awaited_once_with("question")
        with self.assertRaises(TimeoutError):
            await self.bot.receive_mutiply_resp(timeout=0.01)
        with self.assertRaises(UnsupportedMessage):
            await Bot(None, Event()).receive_resp("question")

    async def test_private_reference_cannot_be_exported_in_a_forward_node(self):
        marker = "ygls1_" + "a" * 64
        with self.assertRaises(UnsupportedMessage):
            await self.bot.send(["https://example.test/?key=" + marker])
        self.assertFalse(self.bot.messages)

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
        other = host.Bot._bound(ev=deepcopy(self.origin), interaction=Conversation())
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
                        name,
                        actor_id="owner",
                        adapter_id="local",
                        conversation_kind="direct",
                    )
            self.assertEqual(observed, [(BotReceiveMode.IDLE, True, [])] * 2)


class BoundConversationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.scope = dict(
            actor_id="actor", adapter_id="adapter", bot_self_id="instance",
            conversation_kind="direct", group_id="", message_id="start",
        )
        self.frames = []

    async def emit(self, parts):
        self.frames.append(parts)

    async def test_callback_cancellation_releases_only_the_bound_waiter(self):
        port, bot = self.pair()
        with port.open(self.scope):
            single, multi, groups = bot.get_instances(), bot.get_mutiply_instances(), bot.get_mutiply_map()
            other = object()
            single["other"] = other

            @host.modify_func
            async def interrupted(bot, event):
                bot.mutiply_tag = True
                single[bot.session_id] = multi[bot.session_id] = bot
                groups[bot.temp_gid] = bot.session_id
                raise asyncio.CancelledError

            with self.assertRaises(asyncio.CancelledError):
                await interrupted(bot, bot.ev)
            self.assertEqual(single.pop("other"), other)
            self.assertEqual((single, multi, groups), ({}, {}, {}))
            self.assertFalse(bot.mutiply_tag)

    async def test_real_task_cancellation_can_retire_both_waiters(self):
        entered = asyncio.Event()
        port, bot = self.pair()

        @host.modify_func
        async def blocked(bot, event):
            bot.receive_tag = bot.mutiply_tag = True
            bot.instances[bot.session_id] = bot.mutiply_instances[bot.session_id] = bot
            bot.mutiply_map[bot.temp_gid] = bot.session_id
            bot.mutiply_resp.append(event)
            entered.set()
            await asyncio.Event().wait()

        async def run():
            with port.open(self.scope):
                try:
                    await blocked(bot, bot.ev)
                finally:
                    self.assertFalse(port.waiters.instances or port.waiters.mutiply_instances)
                    self.assertFalse(port.waiters.mutiply_map or bot.mutiply_resp)
                    self.assertFalse(bot.receive_tag or bot.mutiply_tag)

        task = asyncio.create_task(run())
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

    async def test_inherited_task_cannot_release_its_parents_waiters(self):
        port, bot = self.pair()

        async def retire():
            bot.release_waiters()

        with port.open(self.scope):
            with bot._register_wait(True):
                with self.assertRaises(UnsupportedMessage):
                    await asyncio.create_task(retire())
                self.assertTrue(bot.mutiply_tag)
                self.assertIs(bot.mutiply_instances[bot.session_id], bot)
            bot.release_waiters()
            self.assertFalse(bot.mutiply_tag or bot.mutiply_map)

    async def test_chat_delivery_cannot_grant_moderation_or_recall(self):
        port, bot = self.pair()
        with port.open(self.scope):
            with self.assertRaises(UnsupportedMessage):
                await bot.ban("actor", "room", 30)
            with self.assertRaises(UnsupportedMessage):
                await bot.unsend("msg")
            await bot.unsend(None)
            self.assertEqual(self.frames, [])

    def pair(self, receiver="instance", **kwargs):
        port = BoundConversation(
            BoundTarget("direct", "actor", self.emit),
            adapter="adapter", receiver=receiver, actor="actor", message_id="start", **kwargs,
        )
        event = Event(
            user_type="direct", user_id="actor", bot_id="adapter", bot_self_id=receiver,
            real_bot_id="adapter", WS_BOT_ID="", user_pm=6, group_id="", msg_id="start",
        )
        return port, host.Bot._bound(ev=event, interaction=port)

    def frame(self, text="response", **kwargs):
        return json.dumps({
            "bot_id": "adapter", "bot_self_id": "instance", "user_type": "direct",
            "user_id": "actor", "group_id": "", "msg_id": text, "user_pm": 6,
            "content": [{"type": "text", "data": text}], **kwargs,
        }).encode()

    async def test_identity_replay_and_cancellation(self):
        port, bot = self.pair()
        ready = asyncio.Event()

        async def run():
            with port.open(self.scope):
                ready.set()
                await bot.receive_resp("select", ["left", "right"], True, sep="/")

        waiting = asyncio.create_task(run())
        await ready.wait()
        self.assertEqual(len(self.frames), 1)
        self.assertIn("left/right", self.frames[0][-1]["data"])
        for fields in (
            dict(user_id="other"), dict(bot_self_id="other"), dict(bot_id="other"),
            dict(user_pm=0), dict(sender={"role": "admin"}), dict(user_type="group"),
            dict(group_id="room"), dict(msg_id="start"), dict(msg_id=""),
            dict(content=[dict(type="file", data="name|")]),
        ):
            with self.subTest(fields=fields), self.assertRaises(UnsupportedMessage):
                port.accept(self.frame(**fields))
        self.assertFalse(bot.resp)
        port.accept(self.frame())
        with self.assertRaises(UnsupportedMessage):
            port.accept(self.frame())
        waiting.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiting
        self.assertFalse(port.waiters.instances)
        self.assertFalse(bot.resp)
        self.assertEqual(bot.receive_mode.value, "idle")
        with self.assertRaises(UnsupportedMessage):
            port.accept(self.frame("late"))
        with self.assertRaises(UnsupportedMessage), port.open(self.scope):
            self.fail("reused a closed conversation")

    async def test_timeout_then_fifo_and_two_receivers(self):
        async def run(receiver):
            port, bot = self.pair(receiver)
            with port.open(dict(self.scope, bot_self_id=receiver)):
                self.assertIsNone(await bot.receive_resp(timeout=0.01))
                self.assertFalse(bot.get_instances())
                with self.assertRaises(TimeoutError):
                    await bot.receive_mutiply_resp(timeout=0.01)
                for text in ("first", "second"):
                    port.accept(self.frame(text, bot_self_id=receiver))
                self.assertIs(bot.get_mutiply_instances()[bot.session_id], bot)
                self.assertEqual(
                    [(await bot.receive_mutiply_resp()).text for _ in range(2)],
                    ["first", "second"],
                )
                self.assertEqual(bot.ev.msg_id, "start")
                self.assertEqual(bot.receive_mode.value, "multi")
            self.assertFalse(port.waiters.mutiply_map)
            self.assertFalse(port.waiters.mutiply_instances)
            self.assertFalse(bot.mutiply_tag)

        await asyncio.gather(run("first-instance"), run("second-instance"))

    async def test_failed_send_no_receipt_or_leaked_waiter(self):
        port, bot = self.pair()
        with port.open(self.scope):
            for item in (
                host.MessageSegment.file(b"test", "fixture.bin"),
                [host.Message("text", "ygls1_"), host.Message("text", "a" * 64)],
                [],
            ):
                with self.assertRaises(UnsupportedMessage):
                    await bot.send(item)
            with self.assertRaises(UnsupportedMessage):
                await asyncio.create_task(bot.send("unbound task"))
        self.assertFalse(self.frames)
        self.assertEqual(port.sent, 0)

        self.emit = AsyncMock(side_effect=OSError)
        port, bot = self.pair()
        with port.open(self.scope):
            with self.assertRaises(UnsupportedMessage):
                await bot.receive_resp("question")
            self.assertFalse(bot.get_instances())
            self.assertEqual(port.sent, 0)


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
