"""Expose the worker's host connection without granting a platform send handle."""

import asyncio
from contextlib import contextmanager
from contextvars import Context, ContextVar

from msgspec import json
from starlette.websockets import WebSocketState

from plugin_adapter_log import _FrameKinds
from port_errors import Unsupported
from target_transport import UnsupportedMessage, current_reply, require_reply


_callback = ContextVar("command_adapter_callback", default=None)


@contextmanager
def callback_channel(bot):
    token = _callback.set(bot)
    try:
        yield
    finally:
        _callback.reset(token)


class CommandChannel:
    """One adapter per worker generation, with a new authorization on each command."""

    def __init__(self, logs, notifications=None):
        self.logs = logs
        self.notifications = notifications
        self.application_state = WebSocketState.CONNECTING

    async def accept(self):
        if self.application_state != WebSocketState.CONNECTING:
            raise Unsupported("command adapter cannot reconnect")
        self.application_state = WebSocketState.CONNECTED

    async def close(self, code=1001):
        self.application_state = WebSocketState.DISCONNECTED

    async def send_bytes(self, payload):
        if self.application_state != WebSocketState.CONNECTED:
            raise Unsupported("command adapter has stopped")
        frame = json.decode(payload, type=_FrameKinds)
        if len(frame.content) != 1 or frame.content[0].type not in self.logs.levels:
            raise Unsupported("raw adapter frames are not authorized")
        await self.logs.send_bytes(payload)

    async def send_text(self, message):
        raise Unsupported("raw adapter messages are not authorized")

    async def send_bound(
        self, connection, message, target_type, target_id, bot_id, bot_self_id,
        msg_id, at_sender, sender_id, group_id, task_id, task_event, extra_metadata,
        wait_recall, quote_msg_id, auto_decorate,
    ):
        """Require the live callback or an explicitly authorized scheduled target."""
        bot = _callback.get()
        route = current_reply()
        if self.notifications is not None and route is None and bot is None:
            from plugin_notifications import job_delivery

            if (job_delivery() is not self.notifications or connection.bot is not self
                    or connection.bot_id != bot_id or self.application_state != WebSocketState.CONNECTED
                    or msg_id or sender_id or at_sender or task_id or task_event is not None
                    or extra_metadata or wait_recall or quote_msg_id or auto_decorate
                    or group_id and (target_type != "group" or group_id != target_id)):
                raise UnsupportedMessage("unbound scheduled delivery")
            return await self.notifications.send(message, bot_id, bot_self_id, target_type, target_id)
        if (
            bot is None or bot._retired or route is None or not route.ordered
            or route is not bot._reply_route or route.connection is not connection
            or connection.bot is not self or bot.bot is not connection
            or self.application_state != WebSocketState.CONNECTED
            or bot_id != route.adapter or bot_self_id != route.receiver
            or (group_id and group_id != route.group)
            or (sender_id and sender_id != route.actor)
            or (msg_id and msg_id != bot.ev.msg_id)
            or (task_id and task_id != bot.ev.task_id) or task_event is not None
            or auto_decorate or quote_msg_id
        ):
            raise UnsupportedMessage("unbound adapter delivery")
        if target_type == "direct" and route.group:
            if extra_metadata:
                raise UnsupportedMessage("unsupported direct metadata")
            return await bot.target_send(
                message, target_type, target_id, at_sender, sender_id, group_id, wait_recall
            )
        require_reply(route, bot.ev, target_type, target_id)
        return await bot._send(
            message, bool(at_sender and sender_id), extra_metadata, wait_recall, target_sender=sender_id or ""
        )


async def bind_adapter(registry, route, notifications=None):
    """Connect once, outside the message's account, I/O and reply contexts."""
    if registry.retired or route.task is not asyncio.current_task() or current_reply() is not route:
        raise Unsupported("command adapter outside its generation")
    route.connection = await connect_adapter(registry, route.adapter, notifications)


async def connect_adapter(registry, adapter, notifications):
    from .bot import adapter_log

    connection = registry.server.active_bot.get(adapter)
    if connection is None:
        task = asyncio.create_task(
            registry.attach(adapter, CommandChannel(adapter_log(), notifications)), context=Context()
        )
        connection = await task
    if (
        registry.retired
        or registry.server.active_bot.get(adapter) is not connection
        or type(connection.bot) is not CommandChannel
        or connection.bot.notifications is not notifications
        or connection.bot.application_state != WebSocketState.CONNECTED
    ):
        raise Unsupported("adapter identity is already in use or retired")
    return connection
