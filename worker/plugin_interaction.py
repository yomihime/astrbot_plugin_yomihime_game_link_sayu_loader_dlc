"""Invocation-local Bot waiters for an adapter that owns both ends of a dialogue.

State transitions follow gsuid_core.bot and handler at 96cd7353 (GPL-3.0).
No command payload can install this transport or supply the next event.
"""

import asyncio
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field

from plugin_messages import Event, Message
from target_transport import BoundTarget, UnsupportedMessage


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


class _Registry:
    def __set_name__(self, cls, name):
        self.name = name

    def __get__(self, instance, cls):
        active = _active.get()
        if active is None:
            # No ambient registry shared between unrelated platform commands.
            return {}
        active.check()
        return getattr(active.waiters, self.name)


class Conversation:
    """A single adapter request. A caller must supply a pre-bound recipient."""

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
            _active.reset(token)

    def check(self):
        if (self.closed or self.task is None or self.task is not asyncio.current_task()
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
        if not reply.msg_id or reply.msg_id in self.seen or len(self.seen) > 64:
            raise UnsupportedMessage("invalid conversation message id")
        who = reply.user_id if reply.user_type == "direct" else reply.group_id
        key = f"{reply.bot_id}%%%{who}%%%{reply.user_id}"
        single = self.waiters.instances.get(key)
        if single and single.receive_tag:
            single.validate_reply(reply)
            self.seen.add(reply.msg_id)
            single.resp.append(reply)
            single.set_event()
            return
        multi = self.waiters.mutiply_instances.get(self.waiters.mutiply_map.get(who))
        if multi and multi.mutiply_tag:
            multi.validate_reply(reply)
            self.seen.add(reply.msg_id)
            multi.mutiply_resp.append(reply)
            multi.set_mutiply_event()
            return
        raise UnsupportedMessage("no matching conversation waiter")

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

    def init_replies(self):
        self._record_followup = None
        self.resp = []
        self.mutiply_resp = []
        self.event = asyncio.Event()
        self.mutiply_event = asyncio.Event()
        self._reply_identity = self._interaction_identity(self.ev)
        self._reply_task_id = self.ev.task_id

    def validate_reply(self, event):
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

    def set_event(self):
        self.event.set()

    def set_mutiply_event(self):
        self.mutiply_event.set()

    async def wait_for_key(self, timeout):
        try:
            await asyncio.wait_for(self.event.wait(), timeout)
        except TimeoutError:
            return None
        self.receive_tag = False
        if self.resp:
            reply = self.resp[-1]
            self.resp.clear()
            self.event = asyncio.Event()
            self.validate_reply(reply)
            if self._record_followup is not None:
                self._record_followup(reply)
            self.ev = reply
            return reply

    async def wait_multiple(self, timeout):
        while not self.mutiply_resp:
            await asyncio.wait_for(self.mutiply_event.wait(), timeout)
            self.mutiply_event.clear()
        self.mutiply_event = asyncio.Event()
        reply = self.mutiply_resp.pop(0)
        self.validate_reply(reply)
        if self._record_followup is not None:
            self._record_followup(reply)
        return reply

    @contextmanager
    def register_wait(self, multi):
        if self._waiting:
            raise UnsupportedMessage("another interactive wait is active")
        registry = self.mutiply_instances if multi else self.instances
        if self.session_id in registry and registry[self.session_id] is not self:
            raise UnsupportedMessage("conversation waiter already registered")
        if multi:
            self.mutiply_tag = True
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
            self.receive_tag = False
            self._waiting = False
            if not multi:
                registry.pop(self.session_id, None)
                self.resp.clear()
