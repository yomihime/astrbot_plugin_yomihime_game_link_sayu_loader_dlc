"""Invocation-local Bot waiters for an adapter that owns both ends of a dialogue.

State transitions follow gsuid_core.bot and handler at 88a124ae (GPL-3.0).
No command payload can install this transport or supply the next event.
"""

import asyncio
import json
import re
import sys
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field

from plugin_messages import Event, Message
from reply_stream import read_reply
from sayu_api.callbacks import command_task
from target_transport import BoundTarget, UnsupportedMessage, confirm_followup, current_reply


@dataclass
class Waiters:
    instances: dict = field(default_factory=dict)
    mutiply_instances: dict = field(default_factory=dict)
    mutiply_map: dict = field(default_factory=dict)

    def clear(self):
        for bot in (*self.instances.values(), *self.mutiply_instances.values()):
            bot.resp.clear()
            bot.mutiply_resp.clear()
            bot.receive_tag = bot.mutiply_tag = False
        self.instances.clear()
        self.mutiply_instances.clear()
        self.mutiply_map.clear()


_active = ContextVar("sayu_conversation", default=None)
_prompts = ContextVar("sayu_command_prompts", default=None)


_local = ContextVar("sayu_local_waiters", default=None)


class _Registry:
    def __set_name__(self, cls, name):
        self.name = name

    def __get__(self, instance, cls):
        active = _active.get() or _prompts.get()
        if active is None:
            local = _local.get() if instance is None else instance._local_waiters
            return getattr(local, self.name) if local is not None and current_reply() is None else {}
        active.check()
        return getattr(active.waiters, self.name)


class Conversation:
    """A single adapter request. A caller must supply a pre-bound recipient."""

    record_on_admission = False

    def __init__(self, target: BoundTarget, *, adapter, receiver, actor, message_id, files=False):
        if not (adapter and receiver and actor and message_id and target.recipient):
            raise UnsupportedMessage("incomplete conversation identity")
        if target.kind not in ("direct", "group") or (target.kind == "direct" and target.recipient != actor):
            raise UnsupportedMessage("conversation recipient mismatch")
        self.target = target
        self.identity = (adapter, receiver, actor, message_id)
        self.files = files and target.kind == "direct"
        self.waiters = Waiters()
        self.task = None
        self.closed = False
        self.seen = {message_id}
        self.sent = 0
        self.http = False
        self.admitted = None

    def waiting(self):
        # An invocation-local transport pushes directly to accept().
        return nullcontext()

    def release_if_idle(self):
        """Adapter conversations may also hold a route for future replies."""

    @contextmanager
    def open(self, event):
        identity = tuple(event.get(key) for key in ("adapter_id", "bot_self_id", "actor_id", "message_id"))
        if (
            self.closed or self.task is not None or _active.get() is not None
            or self.identity != identity or event.get("conversation_kind") != self.target.kind
            or (event.get("group_id") or event["actor_id"]) != self.target.recipient
            or bool(event.get("group_id")) != (self.target.kind == "group")
            or event.get("conversation_id", self.target.recipient) != self.target.recipient
        ):
            raise UnsupportedMessage("invalid or expired conversation")
        self.task = asyncio.current_task()
        token = _active.set(self)
        try:
            yield
        finally:
            self.closed = True
            self.task = None
            self.waiters.clear()
            self.release_if_idle()
            _active.reset(token)

    def check(self):
        if (self.closed or self.task is None or self.task is not command_task()
                or self.task.cancelling() or _active.get() is not self):
            raise UnsupportedMessage("conversation is outside its invocation")

    def accept(self, raw):
        """Called by the bound adapter, never by dispatching another command."""
        from plugin_inbound import EventResources, decode_inbound_frame, msg_process

        if self.closed or self.task is None or self.task.cancelling():
            raise UnsupportedMessage("conversation is closed")
        if type(raw) is not bytes or len(raw) > 65536 or len(self.seen) > 64:
            raise UnsupportedMessage("conversation input limit exceeded")
        message = decode_inbound_frame(raw, "")
        if (message is None or not message.msg_id or message.msg_id in self.seen
                or not message.content
                or any(p.type != "text" or type(p.data) is not str for p in message.content)):
            raise UnsupportedMessage("expected a text reply frame")
        reply = msg_process(message, EventResources())
        if not reply.text:
            raise UnsupportedMessage("empty conversation reply")
        reply.bot_id = message.bot_id
        reply.WS_BOT_ID = ""
        self.accept_event(reply)

    def accept_event(self, reply):
        """Route a decoded event from the owner of this adapter conversation."""
        if self.closed or self.task is None or self.task.cancelling():
            raise UnsupportedMessage("conversation is closed")
        _deliver(self.waiters, self.seen, reply)

    async def send_frames(self, event, frames):
        """Check the entire split reply before sending its first frame."""
        self.check()
        if len(frames) > 1:
            if self.sent + len(frames) > 64:
                raise UnsupportedMessage("conversation output limit exceeded")
            parts = [part for frame in frames for part in frame]
            if not self.files and any(isinstance(p, Message) and p.type == "file" for p in parts):
                raise UnsupportedMessage("attachment delivery is unavailable")
            self.target.prepare(parts, images=self.target.images)
        for frame in frames:
            await self.send(event, frame)

    async def send(self, event, message):
        self.check()
        parts = message if isinstance(message, (list, tuple)) else [message]
        if not self.files and any(isinstance(p, Message) and p.type == "file" for p in parts):
            raise UnsupportedMessage("attachment delivery is unavailable")
        recipient = event.user_id if event.user_type == "direct" else event.group_id
        if self.sent >= 64:
            raise UnsupportedMessage("conversation output limit exceeded")
        try:
            delivered = await self.target.send(event.user_type, recipient, list(parts))
        except UnsupportedMessage:
            raise
        except Exception as exc:
            raise UnsupportedMessage("conversation delivery failed") from exc
        self.check()
        self.sent += 1
        return delivered


def _deliver(waiters, seen, reply):
    if not reply.msg_id or reply.msg_id in seen or len(seen) > 64:
        raise UnsupportedMessage("invalid conversation message id")

    def admit(bot):
        bot._validate_reply(reply)
        # Reserve the ID before recording. A failed history write must not
        # wake the waiter or allow a retry to duplicate a partial write.
        seen.add(reply.msg_id)
        if bot._record_admission is not None:
            bot._record_admission(reply)

    who = reply.user_id if reply.user_type == "direct" else reply.group_id
    key = f"{reply.bot_id}%%%{who}%%%{reply.user_id}"
    single = waiters.instances.get(key)
    if single and single.receive_tag:
        admit(single)
        single.resp.append(reply)
        single.set_event()
        return
    multi = waiters.mutiply_instances.get(waiters.mutiply_map.get(who))
    if multi and multi.mutiply_tag:
        admit(multi)
        multi.mutiply_resp.append(reply)
        multi.set_mutiply_event()
        return
    raise UnsupportedMessage("no matching conversation waiter")


class CommandDialogue:
    """One worker command owns the pipe until its final result is returned."""

    def __init__(self, nonce, write, event, io_lock):
        if (
            type(nonce) is not str or not re.fullmatch("[0-9a-f]{32}", nonce)
            or not callable(write) or not event.get("bot_self_id")
            or not event.get("message_id")
            or event.get("conversation_kind") not in ("direct", "group")
            or bool(event.get("group_id")) != (event["conversation_kind"] == "group")
            or not event.get("actor_id") or not event.get("adapter_id")
        ):
            raise UnsupportedMessage("invalid dialogue authority")
        self.nonce, self.write, self.io_lock = nonce, write, io_lock
        self.event = event.copy()
        self.waiters = Waiters()
        self.single_released = asyncio.Event()
        self.seen = {event["message_id"]}
        self.sequence = self.sent = 0
        self.task = None

    @contextmanager
    def open(self):
        if self.task is not None or _prompts.get() is not None or _active.get() is not None:
            raise UnsupportedMessage("overlapping dialogues")
        self.task = asyncio.current_task()
        token = _prompts.set(self)
        try:
            yield self
        finally:
            self.task = None
            self.waiters.clear()
            _prompts.reset(token)

    def check(self):
        if (self.task is None or self.task is not command_task()
                or self.task.cancelling() or _prompts.get() is not self):
            raise UnsupportedMessage("expired dialogue")

    def accept_event(self, reply):
        self.check()
        _deliver(self.waiters, self.seen, reply)

    async def flush(self, route):
        """Confirm ordinary replies before sending on a different channel."""
        from sayu_api.replies import ordered_frames
        from target_transport import current_reply

        self.check()
        if route is not current_reply() or route.pending_parts is None:
            raise UnsupportedMessage("missing ordered command reply")
        frames = ordered_frames(route, route.pending_parts)
        if not frames:
            raise UnsupportedMessage("empty intermediate command reply")
        route.unconfirmed_reply = True
        # Once submitted a batch never re-enters the final reply, even on
        # cancellation, a partial adapter send or an invalid receipt.
        route.pending_parts.clear()
        route.frames = []
        async with self.io_lock:
            answer = await self._exchange_locked({"send_reply": frames})
        if answer.keys() != {"invocation", "seq", "status"} or answer["status"] != "accepted":
            raise UnsupportedMessage("intermediate command reply unconfirmed")
        self.sent += 1
        route.unconfirmed_reply = False

    async def receive(self, bot, multi, timeout):
        self.check()
        bot._validate_reply(bot.ev)
        if (
            bot.ev.msg_id not in self.seen
            or bot.ev.user_type != self.event["conversation_kind"]
            or (bot.ev.group_id or "") != (self.event.get("group_id") or "")
            or bot.ev.bot_id != self.event["adapter_id"]
            or bot.ev.bot_self_id != self.event["bot_self_id"]
            or bot.ev.user_id != self.event["actor_id"]
            or type(timeout) not in (int, float) or not 0 <= timeout <= 300
        ):
            raise UnsupportedMessage("unexpected command prompt")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        registry = self.waiters.mutiply_instances if multi else self.waiters.instances
        replies = bot.mutiply_resp if multi else bot.resp

        def remaining():
            return max(0, deadline - loop.time())

        # Siblings can each send a prompt before the first follow-up. There is
        # one host turn per inbound message, independent of how many handlers
        # are listening. A replaced waiter still observes its own timeout.
        await asyncio.sleep(0)
        while not replies and registry.get(bot.session_id) is bot:
            if multi and bot.session_id in self.waiters.instances:
                await asyncio.wait_for(self.single_released.wait(), remaining())
                continue
            async with self.io_lock:
                self.check()
                # While queued on the pipe, another handler may have polled
                # the host and routed its response to this waiter.
                if (replies or registry.get(bot.session_id) is not bot
                        or multi and bot.session_id in self.waiters.instances):
                    continue
                prompt = self._collect_prompt(bot)
                answer = await self._exchange_locked({"ask": prompt, "timeout": remaining()})
                received = await self._accept_answer(answer)
            if not received:
                if multi:
                    raise TimeoutError
                return None
        if multi:
            return await bot._wait_multiple(remaining())
        reply = await bot.wait_for_key(remaining())
        if reply is not None:
            # Only the callback that actually consumed the new message can
            # use it as the target of a following private reply.
            confirm_followup(reply)
        return reply

    @staticmethod
    def _collect_prompt(bot):
        from sayu_api.replies import ordered_frames

        route = bot._reply_route
        prompt = ordered_frames(route, bot.messages)
        if prompt is None:
            if any(part.keys() != {"text"} for part in bot.messages):
                raise UnsupportedMessage("unsupported prompt")
            prompt = "\n".join(part["text"] for part in bot.messages)
            if len(prompt) > 2048:
                raise UnsupportedMessage("oversized command prompt")
        bot.messages.clear()
        if route is not None:
            route.frames = []
        return prompt

    async def _exchange_locked(self, payload):
        self.check()
        self.sequence += 1
        self.write({**payload, "invocation": self.nonce, "seq": self.sequence})
        raw = await read_reply(sys.stdin.buffer, 6 * 1024 * 1024)
        self.check()
        try:
            answer = json.loads(raw)
        except ValueError:
            raise UnsupportedMessage("malformed dialogue result") from None
        if (
            not raw.endswith(b"\n") or type(answer) is not dict
            or answer.get("invocation") != self.nonce
            or type(answer.get("seq")) is not int or answer["seq"] != self.sequence
        ):
            raise UnsupportedMessage("unconfirmed dialogue result")
        return answer

    async def _accept_answer(self, answer):
        from sayu_compat import command_event, dispatch_event

        if answer.keys() == {"invocation", "seq", "timeout"} and answer["timeout"] is True:
            self.sent += 1
            return False
        attachments = answer.pop("attachments", ())
        sender = answer.pop("sender", {})
        if (
            answer.keys() != {"invocation", "seq", "message_id", "text"}
            or type(sender) is not dict or sender.keys() - {"sender_name", "group_role", "text_offset"}
            or type(answer["message_id"]) is not str
            or not re.fullmatch("[0-9a-f]{24}", answer["message_id"])
            or type(answer["text"]) is not str or not (answer["text"].strip() or attachments)
            or len(answer["text"]) > 16384
        ):
            raise UnsupportedMessage("invalid dialogue message")
        original = {k: v for k, v in self.event.items() if k not in ("group_role", "sender_name", "text_offset")}
        event = command_event(
            answer["text"], attachments=attachments,
            **{**original, **sender, "message_id": answer["message_id"]},
        )
        await dispatch_event(event, mapped=False, reply_to=self)
        self.sent += 1
        return True


def current_prompts():
    active = _prompts.get()
    if active is not None:
        active.check()
    return active


def current_conversation():
    active = _active.get()
    if active is not None:
        active.check()
    return active


class ReplyState:
    instances = _Registry()
    mutiply_instances = _Registry()
    mutiply_map = _Registry()

    @classmethod
    def get_instances(cls):
        return cls.instances

    @classmethod
    def get_mutiply_instances(cls):
        return cls.mutiply_instances

    @classmethod
    def get_mutiply_map(cls):
        return cls.mutiply_map

    def _init_replies(self):
        self._local_waiters = getattr(self.bot, "_local_waiters", None)
        if isinstance(self._local_waiters, Waiters):
            # Class-level lookups in sibling tasks inherit the constructing
            # context. Instance operations always use their own adapter.
            _local.set(self._local_waiters)
        else:
            self._local_waiters = None
        self._record_admission = self._record_followup = None
        self.resp = []
        self.mutiply_resp = []
        self.event = asyncio.Event()
        self.mutiply_event = asyncio.Event()
        self._reply_identity = self._interaction_identity(self.ev)
        self._reply_task_id = self.ev.task_id

    def _validate_reply(self, event):
        # SDK commands have no group in direct sessions. A follow-up frame
        # may encode the same absence as either null or the empty string.
        if (isinstance(event, Event) and event.user_type == self.ev.user_type == "direct"
                and event.group_id in (None, "") and self.ev.group_id in (None, "")):
            event.group_id = self.ev.group_id
        if (
            not isinstance(event, Event)
            or not event.user_id or not event.bot_id
            or not (event.bot_self_id or event.WS_BOT_ID)
            or type(event.user_pm) is not int or not isinstance(event.sender, dict)
            or (event.user_type != "direct" and not event.group_id)
            or self._interaction_identity(event) != self._reply_identity
            or event.task_event is not None
            or (event.task_id and event.task_id != self._reply_task_id)
        ):
            raise UnsupportedMessage("interactive reply outside the bound conversation")

    def _can_wait_locally(self):
        return (
            self._local_waiters is not None
            and self._local_waiters is self.bot._local_waiters
            and not self.bot.stopping and self.bot.bot is None
            and not self._retired and not self._dispatched
            and self.ev.task_event is None
            and self._reply_route is None and current_reply() is None
            and _active.get() is None and _prompts.get() is None
        )

    def set_event(self):
        self.event.set()

    def set_mutiply_event(self):
        self.mutiply_event.set()

    def _cleanup_waiters(self):
        # A cancelled handler must be able to unregister itself while its
        # parent still owns the transport. Child tasks inherit the context
        # but never the right to retire the parent's conversation.
        active = _active.get() or _prompts.get()
        if active is None:
            return self._local_waiters
        if active.task is None or active.task is not command_task(cleanup=True):
            raise UnsupportedMessage("waiter cleanup outside its invocation")
        return active.waiters

    def release_single_waiter(self):
        waiters = self._cleanup_waiters()
        self.receive_tag = False
        if waiters is not None and waiters.instances.get(self.session_id) is self:
            del waiters.instances[self.session_id]
            if self._prompts is not None:
                self._prompts.single_released.set()
                self._prompts.single_released = asyncio.Event()

    def release_mutiply_waiter(self):
        waiters = self._cleanup_waiters()
        self.mutiply_tag = False
        self.mutiply_resp.clear()
        if waiters is not None and waiters.mutiply_instances.get(self.session_id) is self:
            del waiters.mutiply_instances[self.session_id]
            if waiters.mutiply_map.get(self.temp_gid) == self.session_id:
                del waiters.mutiply_map[self.temp_gid]
            if isinstance(self._interaction, Conversation):
                self._interaction.release_if_idle()

    def release_waiters(self):
        self.release_single_waiter()
        self.release_mutiply_waiter()

    async def wait_for_key(self, timeout):
        try:
            if not self.resp:
                await asyncio.wait_for(self.event.wait(), timeout)
        except TimeoutError:
            return None
        self.receive_tag = False
        if self.resp:
            reply = self.resp[-1]
            self.resp.clear()
            self.event = asyncio.Event()
            self._validate_reply(reply)
            if self._record_followup is not None:
                self._record_followup(reply)
            self.ev = reply
            return reply

    async def _wait_multiple(self, timeout):
        while not self.mutiply_resp:
            await asyncio.wait_for(self.mutiply_event.wait(), timeout)
            self.mutiply_event.clear()
        self.mutiply_event = asyncio.Event()
        reply = self.mutiply_resp.pop(0)
        self._validate_reply(reply)
        if self._record_followup is not None:
            self._record_followup(reply)
        return reply

    @contextmanager
    def _register_wait(self, multi):
        if self._waiting:
            raise UnsupportedMessage("another interactive wait is active")
        registry = self.mutiply_instances if multi else self.instances
        # Native single waits replace the previous registration. A multi
        # wait keeps the first owner until the handler releases the session.
        if multi:
            self.mutiply_tag = True
            if self.session_id not in registry:
                registry[self.session_id] = self
                self.mutiply_map.setdefault(self.temp_gid, self.session_id)
        else:
            self.receive_tag = True
            self.event = asyncio.Event()
            registry[self.session_id] = self
        self._waiting = True
        try:
            with self._interaction.waiting() if isinstance(self._interaction, Conversation) else nullcontext():
                yield
        finally:
            self._waiting = False
            if not multi:
                self.release_single_waiter()
                self.resp.clear()
