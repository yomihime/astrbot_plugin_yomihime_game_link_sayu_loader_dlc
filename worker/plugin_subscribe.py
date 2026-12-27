"""Profile-local subscription management backed by the worker's owner-scoped ORM."""

import asyncio
import random
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
from typing import Awaitable, Callable, Dict, List, TypedDict
from types import SimpleNamespace

from sqlalchemy import delete, update

from port_errors import Unsupported
from sayu_api.callbacks import command_task
from target_transport import BoundTarget, UnsupportedMessage, current_reply
from plugin_orm import subscription_writer, with_session
from plugin_notifications import PreparedNotice, job_delivery, prepare_notice
from plugin_subscription_delivery import (
    broadcast, registered_target, subscriptions, verify_row, with_command_storage,
)


_target = ContextVar("subscription_target", default=None)


@dataclass(frozen=True)
class SubscriptionRoute:
    """Transport supplied by the adapter, pre-bound to a single receiver and target."""

    socket: str
    bot_id: str
    receiver: str
    kind: str
    recipient: str
    emit: Callable[[list | PreparedNotice, dict], Awaitable[None]]
    images: bool = False
    ordered: bool = False


@contextmanager
def target_scope(*routes):
    """Bind live connections for a single recipient to the current owner task."""
    from plugin_bindings import _current
    from plugin_user_language import require_owner

    owner = _current.get()
    if owner is None or _target.get() is not None:
        raise Unsupported("subscription transport requires its owner")
    require_owner(owner.actor, owner.adapter)
    if (any(not isinstance(route, SubscriptionRoute) or not route.socket or not route.bot_id
            or not route.receiver or not route.recipient or not callable(route.emit)
            or route.kind not in {"direct", "group", "channel", "sub_channel"}
            or (route.kind == "direct" and route.recipient != owner.actor) for route in routes)
            or len({route.socket for route in routes}) != len(routes)
            or len({(route.kind, route.recipient) for route in routes}) > 1):
        raise Unsupported("ambiguous subscription route")
    token = _target.set((owner, routes))
    try:
        yield
    finally:
        _target.reset(token)


class _SubscriptionBot:
    def __init__(self, route, bound, manager, row):
        self.route = route
        self.bot_id = route.bot_id
        self.bound = bound
        self.manager = manager
        self.row = row
        self.sent = False

    def check(self):
        if self.bound is not _target.get() or self.manager._owner(event=self.row) is not self.bound[0]:
            raise Unsupported("subscription route expired")

    def authorize(self, adapter, receiver):
        self.check()
        if (adapter, receiver) != (self.bound[0].adapter, self.route.receiver):
            raise Unsupported("subscription connection identity mismatch")

    async def target_send(
        self, message, kind, recipient, adapter, receiver, message_id, at_sender, sender, group,
        task_id, task_event, *, extra_metadata, wait_recall, auto_decorate, quote_msg_id,
    ):
        self.check()
        route = self.route
        if (self.sent or wait_recall or at_sender or auto_decorate or quote_msg_id or task_event is not None
                or adapter != self.bound[0].adapter or sender != self.bound[0].actor
                or receiver != route.receiver or group != (None if kind == "direct" else recipient)):
            raise UnsupportedMessage("subscription metadata outside the authorized session")

        async def deliver(parts):
            self.check()
            await route.emit(parts, dict(adapter=adapter, receiver=receiver, message_id=message_id,
                                         sender=sender, group=group, extra_metadata=extra_metadata))
            self.check()
            self.sent = True

        if route.ordered:
            if (kind, recipient) != (route.kind, route.recipient):
                raise UnsupportedMessage("subscription recipient mismatch")
            await deliver(await prepare_notice(message, adapter, receiver, kind))
        else:
            await BoundTarget(route.kind, route.recipient, deliver, route.images).send(kind, recipient, message)


def _subscriber_key(kind, event):
    if kind == "session" and event.user_type == "group":
        return {"group_id": event.group_id}
    return {"user_id": event.user_id}


def install_owner_guard(model):
    from plugin_user_language import require_owner

    # Check both entry points. An event's claimed permission level is never
    # evidence of a host-issued administrative grant.
    def guard(method):
        @wraps(method)
        async def protected(cls, event):
            require_owner(event.user_id, event.bot_id, writable=True)
            return await method(cls, event)

        return classmethod(protected)

    if model.__dict__.get("_owner_guard_installed"):
        return
    update_fields = model.update_data_by_data.__func__

    @wraps(update_fields)
    async def protected_update(cls, select_data, update_data):
        from plugin_bindings import _current

        owner = _current.get()
        if owner is None or owner.writable:
            return await update_fields(cls, select_data, update_data)
        require_owner(owner.actor, owner.adapter)
        if (
            not owner.subscription_event
            or type(select_data) is not dict or set(select_data) != {"task_name", "uid"}
            or type(update_data) is not dict
            or set(update_data) != {"user_id", "bot_id", "bot_self_id", "user_type", "group_id", "WS_BOT_ID"}
            or any(type(v) is not str and not (k == "group_id" and v is None)
                   for k, v in update_data.items())
        ):
            raise Unsupported("subscription reassignment requires the current private receiver")
        event = SimpleNamespace(**update_data, msg_id=owner.subscription_event[1])
        return await _private_change(cls, "refresh", event, select_data["task_name"],
                                     select_data["uid"], None, None, None)

    model.update_data_by_data = classmethod(protected_update)
    model.ensure_owner = guard(model.ensure_owner.__func__)
    model._ensure_owner_row = guard(model._ensure_owner_row.__func__)
    model._owner_guard_installed = True


@with_session
async def _private_change(cls, session, action, event, task_name, uid, ws, message, data):
    from plugin_user_language import require_owner

    owner = require_owner(event.user_id, event.bot_id)
    receiver = (event.bot_self_id, event.msg_id)
    command = current_reply()
    socket = command.adapter if command and command.connection else ""
    group = command.group if command else ""
    group_id = group or (None if command else "")
    if (
        event.bot_id != owner.adapter or owner.subscription_event != receiver
        or event.user_type != ("group" if group else "direct") or event.group_id != group_id
        or event.WS_BOT_ID != socket or ws and ws != socket
        or command and (
            command.task is not command_task(subscription_writer(session, owner)) or command.task.cancelling()
            or (command.actor, command.adapter) != (owner.actor, owner.adapter)
            or (command.receiver, command.message) != receiver
        )
        or group and owner.subscription_target is None
        or not task_name or task_name == "主人用户"
        or any(type(value) is not str for value in (task_name, *receiver))
        or any(value is not None and type(value) not in (str, int) for value in (uid, message, data))
    ):
        raise Unsupported("subscription change outside the current private command")

    # Match the actual registered connection. Empty IDs from an unconnected
    # fixture cannot reassign an existing live adapter's subscriptions.
    where = dict(
        user_id=owner.actor, bot_id=owner.adapter, bot_self_id=receiver[0],
        user_type=event.user_type, group_id=group_id, WS_BOT_ID=socket, task_name=task_name,
    )
    if action in ("add", "refresh") or uid:
        where["uid"] = uid
    if action == "refresh":
        # Only reassert this direct receiver. A matching task on a different
        # connection must not be transferred by changing the routing fields.
        result = await session.execute(
            update(cls).filter_by(**where).values(bot_self_id=receiver[0])
        )
        if not result.rowcount:
            raise Unsupported("subscription receiver is not bound to this command")
        return 0
    if action == "delete":
        await session.execute(delete(cls).filter_by(**where))
        return
    if action == "add":
        changes = dict(msg_id=receiver[1], extra_message=message, extra_data=data)
    elif action == "message":
        changes = dict(extra_message=message)
    elif action == "data":
        changes = dict(extra_data=data)
    else:
        raise Unsupported("unknown subscription change")
    result = await session.execute(update(cls).filter_by(**where).values(**changes))
    if action == "add" and not result.rowcount:
        session.add(cls(**where, **changes))


class SubscriptionManager:
    def __init__(self, model, orm):
        self.model = model
        self.orm = orm

    def _owner(self, *, event=None, user_id=None, bot_id=None, write=False):
        access = self.orm.access(read_only=not write)
        access.check()
        if access.startup or (write and not access.writable):
            raise Unsupported("subscription operation requires a private owner grant")
        if event is not None:
            user_id, bot_id = event.user_id, event.bot_id
        if (user_id is not None and access.origin.actor != user_id) or (
            bot_id is not None and access.origin.adapter != bot_id
        ):
            raise Unsupported(
                "subscription owner does not match the current invocation"
            )
        return access.origin

    def _private(self, event):
        return not self._owner(event=event).writable

    @with_command_storage
    async def add_subscribe(
        self, subscribe_type, task_name, event, extra_message=None, uid=None, extra_data=None,
    ):
        if self._private(event):
            return await _private_change(
                self.model, "add", event, task_name, uid, None, extra_message, extra_data
            )
        return await self._add(subscribe_type, task_name, event, extra_message, uid, extra_data)

    @with_session
    async def _add(
        self,
        session,
        subscribe_type,
        task_name,
        event,
        extra_message=None,
        uid=None,
        extra_data=None,
    ):
        self._owner(event=event, write=True)
        identity = _subscriber_key(subscribe_type, event)
        if "group_id" in identity:
            identity["user_type"] = event.user_type
        identity.update(
            bot_id=event.bot_id, WS_BOT_ID=event.WS_BOT_ID, task_name=task_name, uid=uid
        )
        values = {
            name: getattr(event, name)
            for name in (
                "user_id",
                "bot_id",
                "group_id",
                "bot_self_id",
                "user_type",
                "WS_BOT_ID",
                "msg_id",
            )
        }
        values.update(
            task_name=task_name,
            uid=uid,
            extra_message=extra_message,
            extra_data=extra_data,
        )
        # Acquire SQLite's writer reservation before deciding between insert and
        # update. Concurrent checkouts for the same owner cannot both insert.
        result = await session.execute(
            update(self.model).filter_by(**identity).values(**values)
        )
        if not result.rowcount:
            session.add(self.model(**values))

    async def get_subscribe(
        self,
        task_name,
        user_id=None,
        bot_id=None,
        user_type=None,
        uid=None,
        WS_BOT_ID=None,
    ):
        where = {"task_name": task_name}
        if user_id and bot_id and user_type:
            where.update(user_id=user_id, bot_id=bot_id, user_type=user_type)
        if uid:
            where["uid"] = uid
        if WS_BOT_ID:
            where["WS_BOT_ID"] = WS_BOT_ID
        return await subscriptions(self, where, user_id, bot_id)

    @with_command_storage
    async def delete_subscribe(
        self, subscribe_type, task_name, event, uid=None, WS_BOT_ID=None
    ):
        if self._private(event):
            return await _private_change(
                self.model, "delete", event, task_name, uid, WS_BOT_ID, None, None
            )
        where = _subscriber_key(subscribe_type, event)
        if uid:
            where["uid"] = uid
        if WS_BOT_ID:
            where["WS_BOT_ID"] = WS_BOT_ID
        await self.model.delete_row(task_name=task_name, **where)

    @with_command_storage
    async def _update(self, subscribe_type, task_name, event, uid, values):
        if self._private(event):
            return await _private_change(
                self.model, "message" if "extra_message" in values else "data",
                event, task_name, uid, None, values.get("extra_message"), values.get("extra_data"),
            )
        where = _subscriber_key(subscribe_type, event)
        for key in ("bot_id", "bot_self_id", "user_type", "WS_BOT_ID"):
            where[key] = getattr(event, key)
        if uid:
            where["uid"] = uid
        where["task_name"] = task_name
        await self.model.update_data_by_data(where, values)

    async def update_subscribe_message(
        self, subscribe_type, task_name, event, extra_message, uid=None
    ):
        await self._update(
            subscribe_type, task_name, event, uid, {"extra_message": extra_message}
        )

    async def update_subscribe_data(
        self, subscribe_type, task_name, event, extra_data, uid=None
    ):
        await self._update(
            subscribe_type, task_name, event, uid, {"extra_data": extra_data}
        )

    async def _to_dict(self, data):
        result = {}
        for item in data:
            result.setdefault(str(item.uid), []).append(item)
        return result

    async def muti_task(self, datas, func, attr="uid"):
        from sayu_compat import Message

        private, groups = {}, {}
        delivery = job_delivery()
        for row in datas:
            if delivery is None:
                owner = self._owner(event=row)
            else:
                target = await verify_row(self, row, delivery)
            value = getattr(row, attr)
            if not value:
                continue
            message = await func(value)
            # A callback may suspend past cancellation, change its input row or
            # outlive the delivery that authorized this batch.
            if asyncio.current_task().cancelling():
                raise asyncio.CancelledError
            if delivery is not None:
                if await verify_row(self, row, delivery) != target:
                    raise Unsupported("subscription callback outlived its grant")
            elif self._owner(event=row) is not owner:
                raise Unsupported("subscription callback outlived its owner")
            if row.user_type == "group":
                key = f"{row.WS_BOT_ID}_{row.group_id}"
                item = groups.setdefault(
                    key, {"success": 0, "fail": 0, "event": row, "push_message": []}
                )
                if "失败" in message:
                    item["fail"] += 1
                    item["push_message"].extend(
                        [
                            Message("text", "\n"),
                            Message("at", row.user_id),
                            Message("text", "\n"),
                            Message("text", message),
                        ]
                    )
                else:
                    item["success"] += 1
            else:
                key = f"{row.WS_BOT_ID}_{row.user_id}"
                private.setdefault(key, {"im": [], "event": row, "push_message": []})[
                    "im"
                ].append(message)
        return private, groups


def install_broadcast(package, manager):
    """Project GsCore's boardcast API onto adapter-owned delivery grants."""
    from gsuid_core.models import Message

    package("gsuid_core.utils.boardcast")
    models = package("gsuid_core.utils.boardcast.models")
    sender = package("gsuid_core.utils.boardcast.send_msg")
    models.BoardCastMsg = TypedDict("BoardCastMsg", {"bot_id": str, "messages": List[Message]})
    models.BoardCastMsgDict = TypedDict("BoardCastMsgDict", {
        "private_msg_dict": Dict[str, List[models.BoardCastMsg]],
        "group_msg_dict": Dict[str, models.BoardCastMsg],
    })
    for model in (models.BoardCastMsg, models.BoardCastMsgDict):
        model.__module__ = models.__name__

    async def send_board_cast_msg(msgs):
        private, groups = msgs["private_msg_dict"], msgs["group_msg_dict"]
        if not private and not groups:
            return
        bound = _target.get()
        if bound is None:
            return await broadcast(private, groups)
        if not bound[1]:
            raise Unsupported("broadcast requires pre-bound adapter targets")
        owner, routes = bound

        def check():
            if (bound is not _target.get() or manager._owner() is not owner
                    or asyncio.current_task().cancelling()):
                raise Unsupported("broadcast delivery grant expired")

        check()
        # All transports in one target_scope have the same destination. Never
        # send a prefix of a batch that also requests an unauthorized target.
        route = routes[0]
        frames = []
        for kind, entries in (("direct", private), ("group", groups)):
            for recipient, entry in entries.items():
                if (kind, recipient) != (route.kind, route.recipient):
                    raise UnsupportedMessage("broadcast destination is not authorized")
                for item in entry if kind == "direct" else [entry]:
                    if item["bot_id"] != owner.adapter:
                        raise UnsupportedMessage("broadcast adapter is not authorized")
                    frames.append(BoundTarget.prepare(item["messages"]))
        for connection in routes:
            for parts in frames:
                check()
                await connection.emit(
                    [part.copy() for part in parts],
                    dict(adapter=owner.adapter, receiver="", message_id="", sender="", group=None,
                         extra_metadata=None),
                )
                check()
        await asyncio.sleep(0.5 if private else 0.5 + random.randint(1, 3))
        check()

    sender.BoardCastMsgDict = models.BoardCastMsgDict
    sender.send_board_cast_msg = send_board_cast_msg


def install_subscribe(package, orm):
    """Bind stored preferences separately from the host's live transport grants."""
    from gsuid_core.utils.database.models import Subscribe
    from plugin_history import install_history
    from plugin_subscription_send import send as send_subscription

    install_history(orm)

    class GsCoreSubscribe(SubscriptionManager):
        def __init__(self):
            super().__init__(Subscribe, orm)

    manager = GsCoreSubscribe()
    orm.subscription_write = _private_change.__wrapped__

    async def send(
        self,
        reply=None,
        option_list=None,
        unsuported_platform=False,
        sep="\n",
        command_tips="请输入以下命令之一:",
        command_start_text="",
        force_direct=False,
        extra_metadata=None,
    ):
        args = (self, reply, option_list, unsuported_platform, sep, command_tips, command_start_text,
                force_direct, extra_metadata)
        if _target.get() is None:
            async with registered_target(manager, self, force_direct):
                return await send_bound(*args)
        return await send_bound(*args)

    async def send_bound(row, reply, option_list, unsuported_platform, sep, command_tips,
                         command_start_text, force_direct, extra_metadata):
        bound = _target.get()
        if bound is None or manager._owner(event=row) is not bound[0]:
            raise Unsupported("subscription delivery requires a bound target")
        kind = "direct" if force_direct else row.user_type
        if kind not in ("direct", "channel", "sub_channel"):
            kind = "group"
        recipient = row.user_id if kind == "direct" else row.group_id
        # Reject before the native stale-connection writeback. Historical
        # metadata may rank existing grants but cannot create a new grant.
        candidates = {}
        for route in bound[1]:
            if (route.kind, route.recipient) != (kind, recipient):
                raise UnsupportedMessage("subscription destination is not authorized")
            if row.bot_self_id and row.bot_self_id != "0" and row.bot_self_id != route.receiver:
                continue
            candidates[route.socket] = _SubscriptionBot(route, bound, manager, row)
        if bound[1] and not candidates:
            raise Unsupported("subscription receiver is not authorized")
        result = await send_subscription(
            row, reply, option_list, unsuported_platform, sep, command_tips, command_start_text,
            force_direct, extra_metadata, active_bots=candidates,
        )
        if result == 0 and sum(bot.sent for bot in candidates.values()) != 1:
            raise UnsupportedMessage("subscription did not produce a delivery")
        return result

    Subscribe.send = send
    module = package("gsuid_core.subscribe")
    from gsuid_core.models import Message

    module.GroupTask = TypedDict("GroupTask", {
        "success": int, "fail": int, "event": Subscribe, "push_message": List[Message],
    })
    module.PrivTask = TypedDict("PrivTask", {
        "im": List[str], "event": Subscribe, "push_message": List[Message],
    })
    for model in (module.GroupTask, module.PrivTask, GsCoreSubscribe):
        model.__module__, model.__qualname__ = module.__name__, model.__name__
    module.Subscribe = Subscribe
    module.GsCoreSubscribe = GsCoreSubscribe
    module.gs_subscribe = manager
    install_broadcast(package, manager)
    return manager
