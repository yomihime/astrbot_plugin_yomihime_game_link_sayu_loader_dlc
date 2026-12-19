"""Translate authenticated adapter calls into the regular profile dispatcher.

The host binds one frame and its reply channel before invoking a public handler.
Neither a plugin's connection view nor a YGL text command supplies that grant.
"""

import asyncio
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar

from msgspec import json

from plugin_inbound import EventResources, msg_process
from plugin_interaction import Conversation
from plugin_messages import Message, MessageReceive, MessageSend
from port_errors import Unsupported
from target_transport import UnsupportedMessage


class _Dialogue(Conversation):
    def __init__(self, target, event, check, http, waiters, key):
        super().__init__(target, adapter=event.real_bot_id, receiver=event.bot_self_id,
                         actor=event.user_id, message_id=event.msg_id, files=True)
        self._check_connection = check
        self.http = http
        self.response = None
        self._sessions, self._key = waiters, key

    @contextmanager
    def waiting(self):
        if self.http or self._key in self._sessions:
            raise UnsupportedMessage("unavailable adapter conversation")
        self._sessions[self._key] = self
        try:
            yield
        finally:
            self._sessions.pop(self._key)

    def check(self):
        super().check()
        self._check_connection()

    async def send(self, event, message):
        if not self.http or event.task_event is None:
            return await super().send(event, message)
        self.check()
        recipient = event.user_id if event.user_type == "direct" else event.group_id
        if (event.user_type, recipient) != (self.target.kind, self.target.recipient):
            raise UnsupportedMessage("HTTP reply escaped its recipient")
        parts = self.target.prepare(message, images=self.target.images)
        delivered = [Message(**item) for item in parts]
        content = list(delivered)
        if event.group_id:
            content.append(Message("group", event.group_id))
        self.response = MessageSend(bot_id=event.real_bot_id, bot_self_id=event.bot_self_id,
                                    msg_id=event.msg_id, target_type=event.user_type,
                                    target_id=recipient, content=content)
        self.sent += 1
        event.task_event.set()
        return delivered


def install_inbound(handler, registry):
    from sayu_compat import dispatch_event, NoMatch

    current = ContextVar("adapter_frame", default=None)
    conversations = {}

    @asynccontextmanager
    async def inbound(ws, msg, target):
        transport = ws.bot
        task = asyncio.current_task()

        def check():
            if (registry.retired or transport is None or task.cancelling()
                    or registry.server.active_bot.get(ws.bot_id) is not ws
                    or registry.server.active_ws.get(ws.bot_id) is not transport):
                raise Unsupported("adapter connection is no longer active")

        check()
        raw = json.encode(msg)
        used = False
        delivery = None

        def claim(connection, message):
            nonlocal used
            check()
            if (used or task is not asyncio.current_task() or connection is not ws
                    or message is not msg or json.encode(message) != raw):
                raise Unsupported("adapter frame is outside its grant")
            used = True
            return start

        async def start(*, meta_only=False, http=False):
            nonlocal delivery
            check()
            if json.encode(msg) != raw:
                raise Unsupported("adapter frame changed while awaiting admission")
            frame = json.decode(raw, type=MessageReceive)
            admitted = asyncio.get_running_loop().create_future()

            async def run():
                try:
                    return await deliver(ws, msg, frame, target, check, admitted, meta_only, http)
                finally:
                    if not admitted.done():
                        admitted.set_result(False)

            # Native WS handlers return after enqueue. The host keeps ownership
            # through completion, so waits and sends do not occupy intake slots.
            delivery = asyncio.create_task(run())
            try:
                queued = await admitted
            except asyncio.CancelledError:
                delivery.cancel()
                await asyncio.gather(delivery, return_exceptions=True)
                delivery = None
                raise
            if not queued:
                result, delivery = delivery, None
                return await result

        token = current.set(claim)
        registry.inflight[claim] = (transport, task)
        try:
            yield
            if delivery is not None:
                await delivery
        finally:
            if delivery is not None:
                if not delivery.done():
                    delivery.cancel()
                await asyncio.gather(delivery, return_exceptions=True)
            registry.inflight.pop(claim, None)
            current.reset(token)

    def take(ws, msg):
        grant = current.get()
        if grant not in registry.inflight:
            raise Unsupported("an authenticated inbound frame is required")
        return grant(ws, msg)

    async def deliver(ws, msg, frame, target, check, admitted, meta_only, http):
        check()
        if not handler.IS_HANDDLE:
            return
        if not http and ws.resolve_recall(frame):
            return
        event = msg_process(frame, EventResources())
        event.WS_BOT_ID = ws.bot_id
        meta = event.meta_event_type is not None
        if meta_only and not meta:
            return
        event.user_pm = await handler.get_user_pml(event)
        if not meta:
            msg.user_pm = event.user_pm
        key = (id(ws.bot), event.real_bot_id, event.bot_self_id, event.user_type,
               event.group_id or "", event.user_id)
        if target.recipient != (event.group_id or event.user_id) or target.kind != event.user_type:
            raise Unsupported("adapter frame target mismatch")
        identity = dict(adapter_id=event.real_bot_id, bot_self_id=event.bot_self_id,
                        actor_id=event.user_id, message_id=event.msg_id,
                        conversation_kind=event.user_type, group_id=event.group_id)
        dialogue = _Dialogue(target, event, check, http and not meta, conversations, key)
        dialogue.connection = ws
        if not dialogue.http:
            dialogue.admitted = admitted
        previous = None if meta else conversations.get(key)
        if previous is not None:
            if http:
                raise Unsupported("conflicting inbound conversation")
            previous._check_connection()
            await dispatch_event(event, mapped=True, reply_to=previous)
            return
        with dialogue.open(identity):
            try:
                await dispatch_event(event, mapped=True)
            except NoMatch:
                return
            dialogue.check()
            return dialogue.response

    async def handle_event(ws, msg, is_http=False):
        start = take(ws, msg)
        return await start(http=is_http)

    async def handle_meta_event(ws, msg):
        start = take(ws, msg)
        await start(meta_only=True)

    async def run_inbound_event(ws, msg, slots):
        from plugin_logger import logger

        start = take(ws, msg)
        # The semaphore belongs to this adapter. Host command scheduling stays
        # at YGL's existing dispatch boundary.
        try:
            async with asyncio.timeout(handler._INBOUND_SLOT_WAIT_S):
                await slots.acquire()
        except TimeoutError:
            logger.error("Adapter inbound slots are busy")
            return
        try:
            async with asyncio.timeout(handler._INBOUND_BUDGET_S):
                await start()
        except (Unsupported, UnsupportedMessage, PermissionError):
            raise
        except TimeoutError:
            logger.error("Adapter inbound event timed out")
        except Exception:
            logger.error("Adapter inbound event failed")
        finally:
            slots.release()

    registry.inbound = inbound
    handler.handle_event = handle_event
    handler.handle_meta_event = handle_meta_event
    handler.run_inbound_event = run_inbound_event
    handler._INBOUND_SLOT_WAIT_S = 1.0
    handler._INBOUND_BUDGET_S = 30.0
    handler._INBOUND_SLOTS = 32
