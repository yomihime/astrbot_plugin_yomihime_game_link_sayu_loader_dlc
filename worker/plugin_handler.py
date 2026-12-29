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
from plugin_messages import Message, MessageReceive
from port_errors import Unsupported
from target_transport import UnsupportedMessage


_HTTP_TIMEOUT = 20


class _Dialogue(Conversation):
    record_on_admission = True

    def __init__(self, target, event, check, http, waiters, key, admitted):
        super().__init__(target, adapter=event.real_bot_id, receiver=event.bot_self_id,
                         actor=event.user_id, message_id=event.msg_id, files=True)
        self._check_connection = check
        self.http = http
        self.admitted = admitted
        self._sessions, self._key = waiters, key
        self._waiting = False

    @contextmanager
    def waiting(self):
        if self.http or self._waiting or self._sessions.get(self._key, self) is not self:
            raise UnsupportedMessage("unavailable adapter conversation")
        self._waiting = True
        self._sessions[self._key] = self
        try:
            yield
        finally:
            self._waiting = False
            self.release_if_idle()

    def release_if_idle(self):
        # Native multi waits keep collecting frames between calls, including
        # after a caught timeout. Only the owning callback can release them.
        if not self._waiting and not self.waiters.mutiply_instances:
            if self._sessions.get(self._key) is self:
                del self._sessions[self._key]

    def check(self):
        super().check()
        self._check_connection()

    def bind_http(self, event):
        """Only a command has a task result. Passive listeners still use WS."""
        self.check()
        self._http_task = event.task_id, event.task_event
        self._ready = asyncio.get_running_loop().create_future()

    async def response(self, delivery):
        # A callback that exits without sending still has no result. Propagate
        # actual dispatch failures immediately instead of hiding them as timeouts.
        async with asyncio.timeout(_HTTP_TIMEOUT):
            await asyncio.wait((self._ready, delivery), return_when=asyncio.FIRST_COMPLETED)
            if delivery.done():
                delivery.result()
            await self._ready
        self._check_connection()
        return self._response

    def project(self, event, frames, at_sender, automatic):
        from plugin_task_projection import project_http

        self.check()
        if (self.identity != (event.real_bot_id, event.bot_self_id, event.user_id, event.msg_id)
                or self._http_task != (event.task_id, event.task_event)
                or event.user_type != self.target.kind
                or (event.group_id or event.user_id) != self.target.recipient
                or bool(event.group_id) != (self.target.kind == "group")):
            raise UnsupportedMessage("HTTP reply escaped its task")
        if self.sent + len(frames) > 64:
            raise UnsupportedMessage("conversation output limit exceeded")
        if len(frames) > 1:
            parts = [part for frame in frames for part in frame]
            if not self.files and any(isinstance(p, Message) and p.type == "file" for p in parts):
                raise UnsupportedMessage("attachment delivery is unavailable")
            self.target.prepare(parts, images=self.target.images)
        checked = [
            [Message(**part) for part in self.target.prepare(frame, images=self.target.images)]
            for frame in frames
        ]
        return project_http(checked, event, at_sender, automatic)

    def publish(self, results):
        # Like _Bot.send_dict, later frames replace earlier ones until the
        # waiter resumes. Never expose a shared, caller-writable result key.
        self._response = results[-1]
        self.sent += len(results)
        self._http_task[1].set()
        if not self._ready.done():
            self._ready.set_result(None)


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
        http_command = False

        def claim(connection, message):
            nonlocal used
            check()
            if (used or task is not asyncio.current_task() or connection is not ws
                    or message is not msg or json.encode(message) != raw):
                raise Unsupported("adapter frame is outside its grant")
            used = True
            return start

        async def start(*, meta_only=False, http=False):
            nonlocal delivery, http_command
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
                if isinstance(queued, _Dialogue):
                    http_command = True
                    return await queued.response(delivery)
            except (asyncio.CancelledError, TimeoutError):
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
            # HTTP may have returned while the callback was still running.
            # Once its inbound grant exits, join it without allowing more work.
            if delivery is not None and not http_command:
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
        dialogue = _Dialogue(target, event, check, http and not meta, conversations, key, admitted)
        dialogue.connection = ws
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
