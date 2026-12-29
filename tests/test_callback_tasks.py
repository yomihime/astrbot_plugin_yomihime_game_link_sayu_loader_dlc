"""One native-style callback queue must remain inside one host invocation."""

import asyncio
import json
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "packages/sayu_loader/sayu"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
import plugin_bindings
import sayu_compat as host
from plugin_service_reads import read_service
from port_errors import Unsupported
from sayu_api.callbacks import run_callbacks
from sayu_api.delivery import delivery_scope
from target_transport import current_reply

sys.path.remove(str(Path(__file__).resolve().parents[1] / "packages/sayu_loader/sayu"))

EVENT = dict(actor_id="owner", adapter_id="adapter", bot_self_id="bot",
             conversation_kind="direct", message_id="message")
PROFILE = SimpleNamespace(OWNER_WRITES=("direct",))


class CallbackTaskTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.install()

    def install(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        host.install("Probe", "", Path(directory), runtime_mode="package")

    def delivery(self, *, write=None, ordered=True, dialogue=None):
        request = dict(event=EVENT, ordered_reply=ordered, private_image=True,
                       owner_action=True, capability_id="direct")
        if write is not None:
            request["service_invocation"] = "1" * 32
        if dialogue is not None:
            request["dialogue_invocation"] = "2" * 32
        return delivery_scope(PROFILE, request, player_write=dialogue or write)

    async def test_concurrent_callbacks_share_output_but_not_child_authority(self):
        release = asyncio.Event()
        scopes = []
        rejected = []

        @host.SV("listener").on_message("listen")
        async def listener(bot, ev):
            scopes.append(plugin_bindings._current.get())
            await release.wait()
            await bot.send("last")

        @host.SV("command").on_command("run", prefix=False)
        async def run(bot, ev):
            scopes.append(plugin_bindings._current.get())
            try:
                await asyncio.create_task(bot.send("unowned"))
            except host.UnsupportedMessage:
                rejected.append("child")
            await bot.send("first")
            release.set()

        with self.delivery():
            parent = plugin_bindings._current.get()
            async with asyncio.timeout(2):
                parts = await host.dispatch("run", **EVENT)
            self.assertEqual(parts, [{"text": "first"}, {"text": "last"}])
            self.assertEqual(current_reply().frames, [[parts[0]], [parts[1]]])
            self.assertEqual(rejected, ["child"])
            self.assertIs(plugin_bindings._current.get(), parent)
            self.assertTrue(parent.active)
            self.assertEqual(len({o.task for o in scopes}), 2)
            self.assertTrue(all(not o.active and o.task.done() and o.actor == parent.actor for o in scopes))

    async def test_inventory_callbacks_have_independent_revocable_snapshots(self):
        from plugin_enumeration import EnumerationUnavailable, install_enumeration, owner_inventory

        models = SimpleNamespace(GsUser=type("Row", (), {}), GsBind=type("Binding", (), {}))
        reads = []

        def read_rows(table):
            reads.append(table)
            return [{"user_id": "owner", "bot_id": "adapter", "revision": len(reads)}]

        authority = install_enumeration(models, admins={("owner", "adapter")}, read_rows=read_rows)
        self.addCleanup(authority.retire)
        owners = []
        both = asyncio.Barrier(2)

        def admin():
            return plugin_bindings.binding_scope("owner", "adapter", True, writable=True, account_records=True)

        async def get_rows():
            return await models.GsUser.get_all_data()

        async def refuse(_):
            with self.assertRaises(EnumerationUnavailable):
                await get_rows()

        async def inspect(_):
            owners.append(authority.require_delivery())
            with owner_inventory("adapter"):
                first, = await get_rows()
                await both.wait()
                with self.assertRaises(EnumerationUnavailable):
                    await asyncio.create_task(get_rows())
                with admin(), self.assertRaises(EnumerationUnavailable):
                    await get_rows()
                await run_callbacks([1], refuse, 1)
                second, = await get_rows()
                self.assertEqual(first.revision, second.revision)

        with admin():
            await run_callbacks([1], refuse, 1)
            with authority.delivery():
                root = authority.require_delivery()
                async with asyncio.timeout(3):
                    await run_callbacks([1, 2], inspect, 2)
                self.assertIs(root, authority.require_delivery())
                self.assertIsNone(root.snapshot)
                self.assertTrue(root.live())
            self.assertFalse(root.live())
        self.assertEqual(reads, ["bindings", "users"] * 2)
        self.assertEqual(len(owners), 2)
        self.assertIsNot(owners[0], owners[1])
        self.assertTrue(all(not lease.active and not lease.owner.active for lease in owners))

    async def test_sibling_messages_share_limits_on_legacy_transport(self):
        @host.SV("listener").on_message("listen")
        @host.SV("other").on_command("run", prefix=False)
        async def both(bot, ev):
            await bot.send("x" * 2100)

        with self.delivery(ordered=False), self.assertRaises(host.UnsupportedMessage):
            await host.dispatch("run", **EVENT)

    async def test_bounded_admission_and_cancellation_join_siblings(self):
        started = asyncio.Event()
        active = []
        ended = []

        async def wait(index):
            active.append(index)
            if len(active) == 2:
                started.set()
            try:
                await asyncio.Event().wait()
            finally:
                ended.append(index)

        queue = list(range(7))
        task = asyncio.create_task(run_callbacks(queue, wait, 2))
        try:
            async with asyncio.timeout(2):
                await started.wait()
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(active, [0, 1])
        self.assertCountEqual(ended, active)
        self.assertEqual(len(queue), 5)

    async def test_failed_callback_does_not_cancel_the_next_delivery(self):
        command = asyncio.current_task()
        released = asyncio.Event()
        failure = Unsupported("provider unavailable")

        async def invoke(index):
            if index == 0:
                await asyncio.sleep(0)
                raise failure
            try:
                await asyncio.Event().wait()
            finally:
                released.set()

        for count in (1, 2, 3):
            released.clear()
            queue = list(range(count))
            with self.assertRaises(Unsupported) as raised:
                await run_callbacks(queue, invoke, 2)
            self.assertIs(raised.exception, failure)
            self.assertEqual(command.cancelling(), 0)
            self.assertEqual(released.is_set(), count > 1)
            self.assertEqual(queue, [2] if count > 2 else [])

        @host.SV("next").on_command("next", prefix=False)
        async def reply(bot, ev):
            await bot.send("ready")

        with self.delivery():
            self.assertEqual(await host.dispatch("next", **EVENT), [{"text": "ready"}])

    async def test_plugin_method_errors_do_not_cancel_independent_listeners(self):
        from port_errors import MissingPort

        active = asyncio.Event()
        outputs = []

        @host.SV("listener").on_message("listen")
        async def observe(bot, ev):
            active.set()
            await asyncio.sleep(0.01)
            outputs.append(ev.raw_text)
            await bot.send("listener delivered")

        @host.SV("command").on_fullmatch(["plugin", "host"], prefix=False)
        async def run(bot, ev):
            await active.wait()
            if ev.command == "host":
                raise MissingPort("service unavailable")
            raise NotImplementedError("plugin feature unavailable")

        with self.delivery():
            async with asyncio.timeout(3):
                self.assertEqual(await host.dispatch("plugin", **EVENT), [{"text": "listener delivered"}])
        active.clear()
        with self.delivery(), self.assertRaises(MissingPort):
            async with asyncio.timeout(3):
                await host.dispatch("host", **EVENT)
        self.assertEqual(outputs, ["plugin"])

    async def test_only_one_pending_read_on_the_worker_pipe(self):
        pending = []
        observed = []
        acknowledgements = []
        allow_first = threading.Event()
        started = asyncio.Event()
        loop = asyncio.get_running_loop()

        def write(envelope):
            if "meta_cancelled" in envelope:
                acknowledgements.append((envelope["seq"], envelope["meta_cancelled"]))
                return
            observed.append((envelope["seq"], len(pending)))
            pending.append(envelope)

        class Stream:
            def readline(self, size):
                if len(observed) == 1:
                    loop.call_soon_threadsafe(started.set)
                    if not allow_first.wait(3):
                        raise AssertionError("missing first response")
                frame = pending.pop(0)
                response = dict(invocation=frame["invocation"], seq=frame["seq"], result=frame["payload"])
                return (json.dumps(response).encode() + b"\n")[:size]

        async def read(index):
            with self.assertRaises(Unsupported):
                await asyncio.create_task(read_service("Provider", "echo", {}))
            if index:
                await started.wait()
                allow_first.set()
            result = await read_service("Provider", "echo", {"index": index})
            self.assertEqual(result, {"index": index})

        with self.delivery(write=write), patch.object(sys, "stdin", SimpleNamespace(buffer=Stream())):
            async with asyncio.timeout(5):
                await run_callbacks([0, 1], read, 2)
        self.assertEqual(observed, [(1, 0), (2, 0)])
        self.assertEqual(acknowledgements, [(1, False), (2, False)])
        self.assertFalse(pending)

    async def test_callback_cancellation_does_not_cancel_the_command(self):
        active = asyncio.current_task()

        @host.SV("cancel").on_command("solo", prefix=False)
        @host.SV("also-cancel").on_command("both", prefix=False)
        async def cancel(bot, ev):
            asyncio.current_task().cancel()
            await asyncio.sleep(0)

        @host.SV("send").on_command("both", prefix=False)
        async def send(bot, ev):
            await asyncio.sleep(0)
            await bot.send("sibling")

        with self.delivery():
            self.assertIs(await host.dispatch("solo", **EVENT), host.HANDLED_NO_OUTPUT)
        with self.delivery():
            self.assertEqual(await host.dispatch("both", **EVENT), [{"text": "sibling"}])
        self.assertFalse(active.cancelling())

    async def test_callback_timeout_releases_waiter_without_overriding_cancellation(self):
        from plugin_interaction import current_prompts

        @host.SV("cancel").on_command("cancel", prefix=False)
        async def cancel(bot, ev):
            with asyncio.timeout(0):
                with bot._register_wait(False):
                    await asyncio.Event().wait()

        @host.SV("monitor").on_message("cancel")
        async def monitor(bot, ev):
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            await bot.send("alive")

        with self.delivery(dialogue=self.fail):
            self.assertEqual(await host.dispatch("cancel", **EVENT), [{"text": "alive"}])
            self.assertEqual(current_prompts().waiters.instances, {})

    async def exercise_waiters(self, *, first_multi, second_multi, answers):
        from plugin_interaction import current_prompts

        frames = []
        captured = []
        answers = iter(answers)

        class Stream:
            def readline(self, size):
                frame = frames[-1]
                sequence = frame["seq"]
                response = dict(invocation=frame["invocation"], seq=sequence,
                                message_id=f"{sequence:024x}", text=next(answers, "unexpected"))
                return (json.dumps(response).encode() + b"\n")[:size]

        async def prompt(bot, label, multi):
            try:
                answer = await bot.receive_resp(label, is_mutiply=multi, timeout=0.25)
            except TimeoutError:
                captured.append((label, "timeout"))
            else:
                captured.append((label, answer.text if answer is not None else None))

        @host.SV("observer").on_message("watch")
        async def observer(bot, ev):
            await prompt(bot, "A", first_multi)

        @host.SV("command").on_command("listen", prefix=False)
        async def command(bot, ev):
            await prompt(bot, "B", second_multi)

        with self.delivery(dialogue=frames.append), patch.object(sys, "stdin", SimpleNamespace(buffer=Stream())):
            async with asyncio.timeout(4):
                self.assertIs(await host.dispatch("listen", **EVENT), host.HANDLED_NO_OUTPUT)
            waiters = current_prompts().waiters
            self.assertFalse(waiters.instances or waiters.mutiply_instances or waiters.mutiply_map)
        self.assertEqual(frames[0]["ask"], [[{"text": "A"}], [{"text": "B"}]])
        return captured, [f["seq"] for f in frames]

    async def test_waiter_priority_and_reply_order(self):
        for index, (first, second, answers, expected) in enumerate((
            (False, False, ["first"], [("B", "first"), ("A", None)]),
            (True, True, ["first"], [("A", "first"), ("B", "timeout")]),
            (True, False, ["one", "two"], [("B", "one"), ("A", "two")]),
        )):
            with self.subTest(first_multi=first, second_multi=second):
                if index:
                    self.install()
                result, polls = await self.exercise_waiters(first_multi=first, second_multi=second, answers=answers)
                compare = self.assertEqual if len(answers) > 1 else self.assertCountEqual
                compare(result, expected)
                self.assertEqual(polls, list(range(1, len(answers) + 1)))
