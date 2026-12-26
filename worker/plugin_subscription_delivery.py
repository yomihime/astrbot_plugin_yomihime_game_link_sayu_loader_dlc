"""Join stored subscriptions to live channels. A stored address is never a grant."""

import asyncio
import random
from contextlib import asynccontextmanager, contextmanager
from functools import wraps
from types import SimpleNamespace

from plugin_bindings import _current, binding_scope
from plugin_notifications import current_delivery, job_delivery, prepare_notice
from port_errors import Unsupported
from target_transport import UnsupportedMessage, current_reply


def _storage(target, message=None):
    return binding_scope(
        target.actor, target.adapter, True, uid_read=False,
        subscription_target=target,
        subscription_event=(target.receiver, message) if message else None,
    )


def _belongs(row, target):
    return (
        row.user_id == target.actor and row.bot_id == target.adapter
        and row.WS_BOT_ID == target.adapter and row.bot_self_id == target.receiver
        and row.user_type == target.kind
        and row.group_id == (target.recipient if target.kind == "group" else None)
    )


@asynccontextmanager
async def command_storage(event=None):
    command, owner = current_reply(), _current.get()
    if command is None or owner is None or owner.writable or owner.subscription_event:
        yield
        return
    delivery = current_delivery()
    if delivery is None or not command.group and not owner.active:
        yield
        return
    if (command.group and command.group_role not in ("admin", "owner")
            or not command.group and not owner.preferences
            or (owner.actor, owner.adapter) != (command.actor, command.adapter)
            or event is not None and (
                not command.matches(event) or event.msg_id != command.message
                or event.WS_BOT_ID != command.adapter
            )):
        raise Unsupported("subscription preferences require the consenting command sender")
    target = await delivery.resolve(
        command.adapter, command.receiver, command.kind, command.group or command.actor
    )
    with _storage(target, command.message):
        yield


def with_command_storage(function):
    @wraps(function)
    async def select(self, subscribe_type, task_name, event, *args, **kwargs):
        async with command_storage(event):
            return await function(self, subscribe_type, task_name, event, *args, **kwargs)

    return select


async def subscriptions(manager, where, user_id, bot_id):
    """Use one owner partition at a time. Never expose a session or cookie to a job."""
    delivery = job_delivery()
    if delivery is None:
        async with command_storage():
            owner = manager._owner(user_id=user_id, bot_id=bot_id)
            rows = await manager.model.select_rows(distinct=False, **where)
            for row in rows:
                if (row.user_id, row.bot_id) != (owner.actor, owner.adapter):
                    raise Unsupported("foreign subscription row in private storage")
            if owner.subscription_target is not None:
                return [row for row in rows if _belongs(row, owner.subscription_target)]
            command = current_reply()
            if command is not None and command.connection is not None:
                return [row for row in rows if (
                    row.bot_self_id == command.receiver and row.WS_BOT_ID == command.adapter
                    and row.user_type == command.kind and row.group_id == (command.group or None)
                )]
            return rows

    result = []
    for target in await delivery.destinations():
        if (user_id and user_id != target.actor) or (bot_id and bot_id != target.adapter):
            continue
        with _storage(target):
            rows = await manager.model.select_rows(distinct=False, **where)
            result.extend(row for row in rows if _belongs(row, target))
    delivery.check()
    return result


async def verify_row(manager, row, delivery):
    """Validate a detached row again immediately before running an action."""
    if type(row) is not manager.model or row.user_type not in ("direct", "group") or not row.id:
        raise Unsupported("expected a stored subscription")
    source = await delivery.resolve(
        row.bot_id, row.bot_self_id, row.user_type, row.group_id or row.user_id
    )
    if not _belongs(row, source):
        raise Unsupported("subscription does not belong to this grant")
    with _storage(source):
        current = await manager.model.select_rows(distinct=False, id=row.id)
        if (len(current) != 1 or not _belongs(current[0], source)
                or current[0].model_dump() != row.model_dump()):
            raise Unsupported("subscription changed or expired")
    delivery.check()
    return source


@contextmanager
def _history(manager, target):
    with _storage(target):
        event = SimpleNamespace(
            bot_id=target.adapter, bot_self_id=target.receiver, user_type=target.kind,
            user_id=target.actor, user_pm=6,
            group_id=target.recipient if target.kind == "group" else None,
        )
        with manager.orm.history.delivery(event):
            yield


@asynccontextmanager
async def registered_target(manager, row, force_direct):
    from gsuid_core.message_history.outbound import record_reply
    from plugin_subscribe import SubscriptionRoute, target_scope

    delivery = current_delivery()
    if delivery is None:
        raise Unsupported("subscription delivery requires a bound target")
    source = await verify_row(manager, row, delivery)
    target = source
    if force_direct and source.kind != "direct":
        target = await delivery.resolve(source.adapter, source.receiver, "direct", source.actor)

    async def emit(notice, metadata):
        if await verify_row(manager, row, delivery) != source:
            raise Unsupported("subscription consent changed")
        await delivery.emit(target, notice)
        record_reply(
            target.adapter, notice.messages, target.kind, target.recipient, target.adapter,
            target.receiver, target.actor, notice.messages, metadata["extra_metadata"],
        )

    route = SubscriptionRoute(
        target.adapter, target.adapter, target.receiver, target.kind,
        target.recipient, emit, ordered=True,
    )
    with _history(manager, target), target_scope(route):
        yield


async def broadcast(private, groups):
    delivery = current_delivery()
    if delivery is None:
        raise Unsupported("broadcast requires pre-bound adapter targets")
    routes = await delivery.destinations()
    batch = []
    for kind, entries in (("direct", private), ("group", groups)):
        for recipient, entry in entries.items():
            frames = []
            for item in entry if kind == "direct" else [entry]:
                targets = [
                    t for t in routes if t.kind == kind and t.recipient == recipient
                    and t.adapter == item["bot_id"]
                ]
                if len(targets) != 1:
                    raise UnsupportedMessage("ambiguous or unapproved broadcast destination")
                target, = targets
                notice = await prepare_notice(item["messages"], target.adapter, target.receiver, kind)
                frames.append((target, notice))
            batch.append((kind, frames))
    # Preflight the full batch before submitting any frames. Each individual
    # send also rechecks consent at the host just before adapter dispatch.
    for kind, frames in batch:
        for target, notice in frames:
            await delivery.emit(target, notice)
        await asyncio.sleep(0.5 if kind == "direct" else 0.5 + random.randint(1, 3))
        delivery.check()
