"""Consent commands and delivery for one process. No raw chat address crosses IPC."""

import asyncio
import json
import os
from contextvars import Context
from dataclasses import dataclass

from .. import _api_v2 as ygl
from .replies import ordered_reply


@dataclass(slots=True, repr=False)
class _Destination:
    route: dict
    channel: object
    conversation: str


@dataclass(slots=True, eq=False, repr=False)
class _Request:
    conversation: str


class NotificationSession:
    """Hold host-issued channels only until this generation or consent ends."""

    def __init__(self, reader, writer, current):
        self.reader, self.writer, self.current = reader, writer, current
        self._channels = {}
        self._pending = {}
        self._task = asyncio.create_task(self._run(), context=Context())

    def _drop(self, key):
        item = self._channels.pop(key, None)
        if item is not None:
            item.channel.close()

    def _clear(self):
        self._pending.clear()
        for key in tuple(self._channels):
            self._drop(key)
        self.writer.close()

    async def close(self):
        self._clear()
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)
        try:
            await self.writer.wait_closed()
        except OSError:
            pass

    @property
    def disconnected(self):
        return self.writer.is_closing() or self._task.done()

    def _check(self):
        if not self.current() or self.disconnected:
            raise ygl.ServiceUnavailable()

    def _prune(self):
        self._check()
        for key, item in tuple(self._channels.items()):
            if not item.channel.active:
                self._drop(key)

    async def _answer(self, request):
        if request.keys() == {"seq", "op"} and request["op"] == "routes":
            # A scheduled job can run during startup, before worker adoption.
            if self._channels:
                self._prune()
            return {"routes": [item.route for item in self._channels.values()]}
        if request.keys() != {"seq", "op", "ticket", "frames"} or request["op"] != "send":
            raise ValueError("invalid notification operation")
        self._prune()
        for item in self._channels.values():
            if request["ticket"] != item.route["ticket"]:
                continue
            try:
                reply = ordered_reply(request["frames"])
            except ValueError:
                return {"status": "rejected"}
            try:
                result = await item.channel.send(reply)
            except ygl.AccessDenied:
                return {"status": "rejected"}
            except Exception:
                return {"status": "unknown"}
            if type(result) is ygl.NotificationStatus:
                return {"status": result.value}
            return {"status": "unknown"}
        return {"status": "rejected"}

    async def _run(self):
        sequence = 0
        try:
            while True:
                size = int.from_bytes(await self.reader.readexactly(4), "big")
                if not 0 < size <= 6 * 1024 * 1024:
                    raise ValueError("invalid notification size")
                request = json.loads(await self.reader.readexactly(size))
                sequence += 1
                if (type(request) is not dict or type(request.get("seq")) is not int
                        or request["seq"] != sequence):
                    raise ValueError("out of sequence notification")
                response = await self._answer(request)
                payload = json.dumps({"seq": sequence, **response}).encode("ascii")
                self.writer.write(len(payload).to_bytes(4, "big") + payload)
                await self.writer.drain()
        except (EOFError, OSError, ValueError, RecursionError, ygl.ServiceUnavailable):
            pass
        finally:
            self._clear()

    async def change(self, action, event, conversation, request):
        self._prune()
        if not conversation:
            raise ygl.AccessDenied()
        group = event["group_id"]
        key = (event["adapter_id"], event["bot_self_id"], event["conversation_kind"],
               group or event["actor_id"])
        # GsCore addresses a private recipient, while an adapter can have
        # several private threads for the same person. Keep the raw thread
        # only here. Only the consented thread may inspect or cancel it.
        active = self._channels.get(key)
        here = active is not None and active.conversation == conversation
        pending = self._pending.get(key)
        if action == "off":
            if pending is not None and pending.conversation == conversation:
                self._pending.pop(key)
            if here:
                self._drop(key)
            else:
                return "本会话未授权通知。"
            return "已关闭本会话的通知授权。"
        if action == "status":
            if here:
                return "本会话已授权通知。"
            return "本会话未授权通知。"
        if pending is not None:
            return "已有待确认的通知授权。"
        change = self._pending[key] = _Request(conversation)
        channel = None
        try:
            channel = await request()
            self._check()
            if channel is None or not channel.active or self._pending.get(key) is not change:
                return "未取得新的通知授权。"
            route = dict(zip(("adapter", "receiver", "kind", "recipient"), key, strict=True))
            route.update(actor=event["actor_id"], ticket=os.urandom(24).hex())
            self._drop(key)
            self._channels[key] = _Destination(route, channel, conversation)
            channel = None
            return "已授权本会话接收通知，最长 24 小时，插件重载后自动失效。"
        finally:
            if channel is not None:
                channel.close()
            if self._pending.get(key) is change:
                self._pending.pop(key)


class NotificationCommand:
    def __init__(self, module, capability_id, private):
        self.module = module
        self.capability_id = capability_id
        self.private = private

    async def invoke(self, context, parameters):
        module = self.module
        if module.generation is None:
            raise ygl.ServiceUnavailable()
        task = asyncio.current_task()
        module.tasks.add(task)
        try:
            message = await self._change(context, parameters["text"].strip().lower())
            return ygl.CapabilityResult(
                "sayu-notify", ygl.ResultStatus.SUCCESS,
                command_reply=ordered_reply([[{"text": message}]]),
                privacy=ygl.Privacy.PRIVATE if self.private else ygl.Privacy.PUBLIC,
            )
        finally:
            module.tasks.discard(task)

    async def _change(self, context, action):
        module = self.module
        revision = module.revision
        if (
            context.origin != "command" or context.parent_id is not None
            or context.grant_id is not None or context.capability_id != self.capability_id
            or context.conversation_kind != ("direct" if self.private else "group")
            or not context.actor_id or not context.bot_self_id
            or not context.conversation_id or not context.adapter_id
        ):
            raise ygl.AccessDenied()
        scope = await module.services.scopes.bind(context)
        if scope.invocation is not context:
            raise ygl.AccessDenied()
        if not self.private:
            facts = await scope.message.command_input()
            if facts.group_role not in ("admin", "owner"):
                raise ygl.AccessDenied()
        if action not in ("on", "off", "status"):
            return "请使用 on、off 或 status 管理本会话的通知授权。"
        ask = getattr(scope.message, "request_notifications", None)
        if not callable(ask) or not hasattr(ygl, "NotificationStatus"):
            raise ygl.ServiceUnavailable()
        if action == "on":
            result = await module.exchange(
                {"op": "notify_connect", "adapter": context.adapter_id}, revision=revision
            )
            if result != {"connected": True}:
                raise ygl.ServiceUnavailable()
        session = getattr(module.process, "notifications", None)
        if revision != module.revision or module.generation is None or session is None:
            raise ygl.ServiceUnavailable()
        return await session.change(action, module.event(context), context.conversation_id, ask)
