"""Exercise the worker's real notification channel against a single local peer."""

import asyncio
from contextlib import contextmanager
from dataclasses import asdict, replace
import json
from pathlib import Path
import socket
import sys
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
from plugin_notifications import Destination, Notifications, PreparedNotice
from port_errors import Unsupported
from target_transport import UnsupportedMessage, command_reply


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
        with self.command():
            with self.assertRaises(UnsupportedMessage):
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

    async def test_cancel_queued_command_never_submits(self):
        first = asyncio.create_task(self.send())
        self.assertEqual((await self.request())["seq"], 1)
        cancelled = asyncio.create_task(self.send())
        await asyncio.sleep(0)
        cancelled.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await cancelled
        await self.receipt(1, status="accepted")
        self.assertTrue(await first)
        third = asyncio.create_task(self.send())
        self.assertEqual(await self.request(), dict(seq=2, op="send", ticket=ALICE.ticket, frames=MESSAGE.frames))
        await self.receipt(2, status="accepted")
        self.assertTrue(await third)

    async def test_cancel_submitted_consumes_receipt_before_next_exchange(self):
        first = asyncio.create_task(self.send())
        self.assertEqual((await self.request())["seq"], 1)
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        next_command = asyncio.create_task(self.send())
        await self.receipt(1, status="unknown")
        self.assertEqual((await self.request())["seq"], 2)
        await self.receipt(2, status="accepted")
        self.assertTrue(await next_command)
        self.assertFalse(self.writer.is_closing())

    async def test_rejected_stale_and_partial_never_become_accepted(self):
        for seq, response in enumerate((
            {"status": "rejected"}, {"status": "unknown"}, {"status": "accepted", "partial": True},
        ), 1):
            send = asyncio.create_task(self.send())
            self.assertEqual((await self.request())["seq"], seq)
            await self.receipt(seq, **response)
            with self.assertRaises(UnsupportedMessage):
                await send

    async def test_lost_order_closes_channel_and_does_not_replay(self):
        send = asyncio.create_task(self.send())
        self.assertEqual((await self.request())["seq"], 1)
        await self.receipt(0, status="accepted")
        with self.assertRaisesRegex(UnsupportedMessage, "unknown"):
            await send
        with self.assertRaises(Unsupported):
            await self.send()
        async with asyncio.timeout(2):
            self.assertEqual(await self.reader.read(), b"")

    async def test_child_task_does_not_inherit_grant(self):
        with self.command():
            with self.assertRaises(Unsupported):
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

        for number, (group, expected) in enumerate(((None, [ALICE]), ("room", [ALICE, room])), 1):
            query = asyncio.create_task(lookup(group))
            self.assertEqual(await self.request(), dict(op="routes", seq=number))
            await self.receipt(number, routes=routes)
            self.assertEqual(await query, expected)
        for number, invalid in enumerate((
            asdict(ALICE), dict(asdict(ALICE), actor="other"), dict(asdict(room), ticket=ALICE.ticket),
        ), 3):
            query = asyncio.create_task(lookup(None))
            await self.request()
            await self.receipt(number, routes=[asdict(ALICE), invalid])
            with self.assertRaises(Unsupported):
                await query
