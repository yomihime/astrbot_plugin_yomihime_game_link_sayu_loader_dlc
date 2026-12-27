"""Generation-scoped delivery through consenting YGL conversations only."""

import asyncio
import base64
import json
import os
import re
import socket
import sys
from contextvars import Context
from dataclasses import dataclass, field

from port_errors import Unsupported
from target_transport import UnsupportedMessage, current_reply
from sayu_api.callbacks import command_task


@dataclass(frozen=True, slots=True)
class Destination:
    adapter: str
    receiver: str
    kind: str
    recipient: str
    actor: str
    ticket: str = field(repr=False)

    def __post_init__(self):
        if (
            not all(type(value) is str and value for value in (
                self.actor, self.adapter, self.receiver, self.recipient, self.ticket
            ))
            or self.kind not in ("direct", "group")
            or self.kind == "direct" and self.recipient != self.actor
            or not re.fullmatch("[0-9a-f]{48}", self.ticket)
        ):
            raise Unsupported("invalid host notification identity")

    def matches(self, adapter, receiver, kind, recipient):
        return (self.adapter, self.receiver, self.kind, self.recipient) == (
            adapter, receiver, kind, recipient
        )

    def allowed_in(self, command):
        return (
            self.actor == command.actor and self.receiver == command.receiver
            and self.adapter == command.adapter
            and (self.kind == "direct" or self.recipient == command.group)
        )


def receive_socket():
    """Adopt an inherited endpoint before plugins or network guards run."""
    value = os.environ.pop("SAYU_NOTIFICATION_SOCKET", None)
    if value == "share" and os.name == "nt":
        line = sys.stdin.buffer.readline(4096)
        if not line.endswith(b"\n"):
            raise ValueError("missing delivery descriptor")
        return socket.fromshare(base64.b64decode(line[:-1], validate=True))
    if value and os.name != "nt" and value.isdecimal() and int(value) > 2:
        return socket.socket(fileno=int(value))
    raise Unsupported("notification channel was not supplied by the host")


def job_delivery():
    from plugin_restart import _job

    job = _job.get()
    if job is None:
        return None
    scheduler, task = job
    if (task is not asyncio.current_task() or task.cancelling() or not scheduler._active()
            or not scheduler.running):
        raise Unsupported("scheduled notification authority expired")
    return getattr(scheduler, "_notifications", None)


def current_delivery():
    route = current_reply()
    if route is None:
        return job_delivery()
    if (not route.ordered or route.connection is None
            or route.task is not command_task() or route.task.cancelling()):
        return None
    return getattr(route.connection.bot, "notifications", None)


@dataclass(frozen=True, slots=True)
class PreparedNotice:
    messages: list = field(repr=False)
    frames: list = field(repr=False)


async def prepare_notice(message, adapter, receiver, kind):
    """Use the same provider, forward policy and frame limits as a chat reply."""
    from gsuid_core import bot
    from plugin_outbound import forward_frames
    from sayu_api.replies import FrameEncoder, check_frames

    converted = await bot.convert_message(message, adapter, receiver)
    if adapter in bot.enable_markdown_platform:
        converted = await bot.to_markdown(converted, None, adapter)
    selected = forward_frames(converted, bot.enable_forward, direct=kind == "direct")
    encoder = FrameEncoder(ordered=True)
    frames = [encoder.encode(frame) for frame in selected]
    if not frames:
        raise UnsupportedMessage("notification produced no deliverable frames")
    check_frames(frames)
    return PreparedNotice(converted, frames)


class Notifications:
    """Exactly one request in flight. A missing receipt is never replayed."""

    def __init__(self, reader, writer):
        self._reader = reader
        self._writer = writer
        self._lock = asyncio.Lock()
        self._sequence = 0
        self._pending = None

    async def close(self):
        self._writer.close()
        if self._pending is not None:
            self._pending.cancel()
            await asyncio.gather(self._pending, return_exceptions=True)
        try:
            await self._writer.wait_closed()
        except OSError:
            pass

    def check(self):
        if current_delivery() is not self or self._writer.is_closing():
            raise Unsupported("no active command or scheduled notification grant")

    async def _receive(self, sequence):
        """Finish consuming the receipt even if the submitting job was cancelled."""
        try:
            async with asyncio.timeout(35):
                await self._writer.drain()
                size = int.from_bytes(await self._reader.readexactly(4), "big")
                if not 0 < size <= 4 * 1024 * 1024:
                    raise ValueError("invalid notification receipt")
                result = json.loads(await self._reader.readexactly(size))
                if (type(result) is not dict or type(result.get("seq")) is not int
                        or result.pop("seq") != sequence):
                    raise ValueError("out of sequence notification receipt")
                return result
        except (OSError, EOFError, ValueError, RecursionError):
            self._writer.close()
            return None

    async def _exchange(self, **request):
        self.check()
        async with self._lock:
            if self._pending is not None:
                await asyncio.shield(self._pending)
                self._pending = None
            self.check()
            sequence = self._sequence + 1
            payload = json.dumps(
                {"seq": sequence, **request}, ensure_ascii=False, allow_nan=False
            ).encode("utf-8")
            if len(payload) > 6 * 1024 * 1024:
                raise UnsupportedMessage("notification exceeds the IPC limit")
            self._sequence = sequence
            try:
                self._writer.write(len(payload).to_bytes(4, "big") + payload)
            except OSError:
                self._writer.close()
                raise UnsupportedMessage("notification result unknown") from None
            self._pending = asyncio.create_task(self._receive(sequence), context=Context())
            result = await asyncio.shield(self._pending)
            self._pending = None
            if result is None:
                raise UnsupportedMessage("notification result unknown")
            self.check()
            return result

    async def destinations(self):
        response = await self._exchange(op="routes")
        entries = response.get("routes")
        if response.keys() != {"routes"} or not isinstance(entries, list) or len(entries) > 1024:
            raise Unsupported("invalid host notification directory")
        result = []
        identities = set()
        tickets = set()
        command = current_reply()
        for entry in entries:
            try:
                target = Destination(**entry)
            except TypeError:
                raise Unsupported("invalid host notification entry") from None
            key = target.adapter, target.receiver, target.kind, target.recipient
            if key in identities or target.ticket in tickets:
                raise Unsupported("ambiguous host notification identity")
            identities.add(key)
            tickets.add(target.ticket)
            if command is not None and not target.allowed_in(command):
                continue
            result.append(target)
        if command is not None:
            command.destinations = frozenset(result)
        return result

    async def resolve(self, adapter, receiver, kind, recipient):
        targets = await self.destinations()
        for target in targets:
            if target.matches(adapter, receiver, kind, recipient):
                return target
        raise UnsupportedMessage("no grant for this receiver and destination")

    async def emit(self, target, notice):
        self.check()
        command = current_reply()
        if command is not None:
            if (type(target) is not Destination or not target.allowed_in(command)
                    or target not in command.destinations):
                raise UnsupportedMessage("destination outside the current command")
            if command.unconfirmed_reply:
                raise UnsupportedMessage("previous command reply unconfirmed")
            if command.frames:
                from plugin_interaction import current_prompts

                dialogue = current_prompts()
                if dialogue is None:
                    raise UnsupportedMessage("intermediate command reply unavailable")
                await dialogue.flush(command)
        # The host chooses the destination. Never pass a user, group or bot
        # identifier as an address in a send request.
        result = await self._exchange(op="send", ticket=target.ticket, frames=notice.frames)
        if result == {"status": "rejected"}:
            raise UnsupportedMessage("notification rejected")
        if result != {"status": "accepted"}:
            raise UnsupportedMessage("notification result unknown")
        if (route := current_reply()) is not None:
            route.notification_accepted = True

    async def send(self, message, adapter, receiver, kind, recipient):
        target = await self.resolve(adapter, receiver, kind, recipient)
        notice = await prepare_notice(message, adapter, receiver, kind)
        await self.emit(target, notice)
