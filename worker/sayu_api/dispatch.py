"""Authorize and dispatch inbound events to the current service generation."""

import asyncio
from collections.abc import Callable
import sys
import time
import uuid
from contextlib import nullcontext
from copy import copy, deepcopy
from heapq import heappush
from typing import NamedTuple

import plugin_trigger
from .adapter_tasks import callback_traffic
from .bot import Bot, ReplyUsage, count_adapter_error
from .callbacks import run_callbacks
from .connection import callback_channel
from .subjects import listed, prepare_subjects
from plugin_interaction import current_conversation, current_prompts
from plugin_messages import Event, Message, MessageReceive
from .services import (
    _account_routes,
    _active_services,
    _dispatched_callback,
    active_account_routes,
    current_plugin_settings,
    profile_enabled,
)
from port_errors import IssuerUnavailable, MissingPort, Unsupported
from target_transport import UnsupportedMessage, current_reply

HANDLED_NO_OUTPUT = object()


class NoMatch(LookupError):
    """No available service accepts this command and conversation."""


class _QueuedCallback(NamedTuple):
    route: plugin_trigger.Trigger
    callback: Callable
    event: Event
    command: bool
    created: float

    def __lt__(self, other):
        # _Bot uses a PriorityQueue of TaskContext objects. Equal priorities
        # have no FIFO tie-breaker, even within a single inbound frame.
        return self.event.user_pm < other.event.user_pm


def _allowed(restrictions, event, mapped):
    denied = restrictions["black_list"]
    allowed = restrictions["white_list"]
    bots = restrictions.get("bot_white_list", ())
    excluded = restrictions.get("bot_black_list", ())
    if not mapped:
        # The receiver must be bound to this bot, independently of any
        # user or group membership decision returned by the host.
        route = current_reply()
        if (any(bots) or any(excluded) or any(allowed)) and (
            route is None or route.connection is None or not route.matches(event)
        ):
            return False
    if listed(denied, event, mapped=mapped, denied=True):
        return False
    if (
        allowed
        and tuple(allowed) != ("",)
        and not listed(allowed, event, mapped=mapped, denied=False)
    ):
        return False
    if event.bot_self_id and event.bot_self_id in excluded:
        return False
    return not any(bots) or bool(event.bot_self_id and event.bot_self_id in bots)


def _in_area(area, kind):
    return (
        area == "ALL"
        or (area == "GROUP" and kind == "group")
        or (area == "DIRECT" and kind == "direct")
    )


def _sv_authorized(service, event, user_pm, *, mapped):
    _active_services(service._generation)
    owner = current_plugin_settings()
    registered = getattr(service, "plugins", None)
    if registered is not getattr(service, "_declared_plugins", registered):
        return False
    if owner is None and registered is not None and not profile_enabled():
        return False
    # Plugins(force=True) replaces the active owner. Existing decorators still
    # point to their original declaration, which may impose stricter limits.
    if registered is not None and registered is not owner:
        if not _policy_allows(service, registered, event, user_pm, mapped):
            return False
    return _policy_allows(service, owner, event, user_pm, mapped)


def _policy_allows(service, settings, event, user_pm, mapped):
    if not service.enabled or (settings and not settings.enabled):
        return False
    # A plugin can impose additional restrictions at runtime. Direct edits
    # must not relax the permissions declared at registration.
    for declared in (True, False):
        sv = service._restrictions if declared else vars(service)
        if user_pm > sv["pm"] or not _allowed(sv, event, mapped):
            return False
        area = "SV"
        if settings:
            plugin = settings._restrictions if declared else vars(settings)
            area = plugin["area"]
            if area != "SV" and not _in_area(area, event.user_type):
                return False
            if user_pm > plugin["pm"] or not _allowed(plugin, event, mapped):
                return False
        if area != "ALL" and not _in_area(sv["area"], event.user_type):
            return False
    return True


def install_handler_checks(handler, generation):
    """Expose classification helpers without granting delivery or elevated roles."""

    def authorized(_sv, event, user_pm):
        _active_services(generation)
        route = current_reply()
        return _sv_authorized(_sv, event, user_pm, mapped=not (route and route.matches(event)))

    def extract_meta_segment(msg):
        _active_services(generation)
        for segment in msg.content:
            if segment.type and segment.type.startswith("meta-"):
                return segment
        return None

    async def check_command(trigger, priority, message, valid_event):
        _active_services(generation)
        if trigger.check_command(message):
            valid_event[trigger] = priority

    handler._sv_authorized = authorized
    handler._extract_meta_segment = extract_meta_segment
    handler._check_command = check_command


def command_event(
    text,
    *,
    actor_id="",
    group_id="",
    message_id="",
    adapter_id="astrbot",
    bot_self_id="",
    conversation_id="",
    conversation_kind="",
    attachments=(),
    sender_name=None,
    group_role=None,
    text_offset=0,
):
    if conversation_kind == "group" and not group_id:
        group_id = conversation_id
    from plugin_inbound import EventResources, command_attachments, msg_process

    sender = {}
    if sender_name is not None:
        if type(sender_name) is not str or not sender_name.isprintable() or not 0 < len(sender_name) <= 256:
            raise UnsupportedMessage("invalid sender name")
        sender["nickname"] = sender_name
    if group_role is not None:
        if not group_id or conversation_kind != "group" or group_role not in ("member", "owner", "admin"):
            raise UnsupportedMessage("invalid group role")
        sender["role"] = group_role
    content = command_attachments(attachments, bot_self_id)
    if type(text_offset) is not int or not 0 <= text_offset <= len(content):
        raise UnsupportedMessage("invalid message text position")
    content.insert(text_offset, Message("text", text))
    message = MessageReceive(
        user_id=actor_id,
        sender=sender,
        user_pm={"owner": 2, "admin": 3}.get(group_role, 6),
        # Native direct replies have no group. The history key distinguishes
        # None from the empty string used on the SDK command wire.
        group_id=None if conversation_kind == "direct" and not group_id else group_id,
        user_type="group" if group_id else conversation_kind,
        msg_id=message_id,
        bot_id=adapter_id,
        bot_self_id=bot_self_id,
        content=content,
    )
    incoming = msg_process(message, EventResources())
    # An SDK adapter is an opaque owner-binding identity, including any colon.
    incoming.bot_id = adapter_id
    route = current_reply()
    incoming.WS_BOT_ID = adapter_id if route and route.connection else ""
    if incoming.file:
        # A bare base64 payload can coincidentally start with "http". The
        # command bridge admits no URL, regardless of the adapter heuristic.
        incoming.file_type = "base64"
    return incoming


async def dispatch(text, **identity):
    event = command_event(text, **identity)
    if not event.sender.get("nickname") or not sys.modules["gsuid_core.handler"].IS_HANDDLE:
        return await dispatch_event(event, mapped=False)
    from .delivery import take_sender

    snapshot = take_sender(event)
    try:
        return await dispatch_event(event, mapped=False)
    finally:
        if snapshot is not None:
            from plugin_core_user import flush_sender

            await flush_sender(*snapshot)


async def dispatch_event(incoming, *, mapped, reply_to=None):
    """Dispatch a decoded adapter event. Only trusted adapter inputs can supply roles."""
    from gsuid_core import handler

    if not handler.IS_HANDDLE:
        raise NoMatch
    history = getattr(sys.modules.get("gsuid_core"), "_history", None)
    if history is None:
        return await _dispatch_event(
            incoming, mapped=mapped, history=None, reply_to=reply_to
        )
    with history.delivery(incoming):
        if (
            incoming.image_id_list
            or incoming.audio_id_list
            or incoming.video_id_list
            or incoming.node
        ):
            sys.modules["gsuid_core._media_scope"].attach(
                incoming, inline_only=not mapped
            )
        return await _dispatch_event(
            incoming, mapped=mapped, history=history, reply_to=reply_to
        )


async def _dispatch_event(incoming, *, mapped, history, reply_to=None):
    from gsuid_core import handler

    original = incoming
    blocked = handler.sp_config.get_config("BlackList").data
    is_meta = incoming.meta_event_type is not None
    missing_prefix = False
    if not is_meta and incoming.raw_text and handler._command_start:
        for prefix in handler._command_start:
            if incoming.raw_text.strip().startswith(prefix):
                incoming = copy(incoming)
                incoming.raw_text = incoming.raw_text.replace(prefix, "", 1)
                break
        else:
            missing_prefix = True
    private = [route for route in _account_routes if route.check_command(incoming)]
    if (
        incoming is not original
        and not private
        and any(route.check_command(original) for route in _account_routes)
    ):
        raise Unsupported("command prefix conflicts with a reserved account input")
    if reply_to is not None:
        # Native follow-ups reach waiters before prefix and cooldown checks.
        # Keep private account inputs out of ordinary dialogue history.
        if private or is_meta:
            raise Unsupported("reserved input cannot satisfy a conversation waiter")
        reply_to.accept_event(original)
        return HANDLED_NO_OUTPUT
    record = None
    if not is_meta and history is not None:
        if not private:
            record = history.record_inbound(original)
            if incoming is not original:
                # History resolves quoted images and can replace temporary node
                # IDs. Dispatch that resolved event with only its prefix removed.
                text = incoming.raw_text
                incoming = copy(original)
                incoming.raw_text = text
        handler.get_platform_val(incoming.real_bot_id, incoming.bot_self_id)[
            "receive"
        ] += 1
        delay = handler.sp_config.get_config("SameUserEventCD").data
        if delay and handler.cooldown_tracker.is_on_cooldown(incoming.user_id, delay):
            raise NoMatch
    if missing_prefix:
        raise NoMatch
    if not mapped:
        await prepare_subjects(incoming, blocked, current_plugin_settings(), handler.SL.lst.values())
    if listed(blocked, incoming, mapped=mapped, denied=True):
        raise NoMatch
    index = None
    if private:
        # Never send a reserved account input to a plugin's generic message listeners.
        from plugin_account_intake import require_account_owner

        if incoming.user_type != "direct" or incoming.group_id:
            raise Unsupported("account intake requires a private conversation")
        require_account_owner(incoming.bot_id, incoming.user_id)
        active = active_account_routes()
        routes = [route for route in private if route in active]
        if not routes:
            # A provider must use the sealed private delivery path. Never relay
            # a deactivated login command to ordinary event listeners.
            raise Unsupported("account provider requires a private host route")
    elif is_meta:
        from gsuid_core.trigger_index import _registered_routes

        routes = _registered_routes(meta_only=True)
    else:
        from gsuid_core.trigger_index import get_trigger_index

        index = get_trigger_index()
        routes = dict.fromkeys(index.candidates(incoming))
    matched = []
    authorized = {}
    for route in routes:
        if is_meta != (route.type == "meta"):
            continue
        # A trigger's public sv attribute is mutable. Reassigning it must
        # never transfer a cached callback to a less restricted service.
        if index is not None:
            if index.owner_of(route) is not route.sv:
                continue
            if not route.sv._registry.accepts(route.sv, route.type, route.head, route):
                continue
        if route.sv not in authorized:
            # Text candidates may still contain entries from an older cache.
            # Only attached package services belong to this public registry.
            if (
                hasattr(route.sv, "plugins")
                and handler.SL.lst.get(route.sv.name) is not route.sv
            ):
                continue
            authorized[route.sv] = _sv_authorized(
                route.sv, incoming, incoming.user_pm, mapped=mapped
            )
        if not authorized[route.sv]:
            continue
        try:
            if route.check_command(incoming):
                matched.append(route)
        except (Unsupported, UnsupportedMessage, PermissionError):
            raise
        except Exception:
            # A failed match must not suppress unrelated callbacks.
            count_adapter_error()
    listeners = [route for route in matched if route.type == "message"]
    commands = sorted(
        (route for route in matched if route.type != "message"),
        key=lambda r: plugin_trigger.dispatch_sort_key(r, r.sv.priority),
    )
    if record is not None:
        history.mark_commands(incoming, commands)
    if (
        not is_meta
        and incoming.at
        and any(
            incoming.at.startswith(prefix)
            for prefix in handler.sp_config.get_config("ShieldQQBot").data
        )
    ):
        commands = []
    # Native queues callbacks only through the first blocking trigger. All
    # command keys and counts are visible by the time a listener runs.
    conversation = current_conversation()
    http = conversation is not None and conversation.http
    for position, route in enumerate(commands):
        if route.block or http:
            commands = commands[: position + 1]
            break
    # GsCore constructs the queue before callbacks run. Freeze each selected
    # callback and its parsed arguments so a listener's registration changes
    # take effect on the next frame.
    queued = []
    for route in (*listeners, *commands):
        event = deepcopy(incoming)
        if route.type == "meta":
            event.command = route.keyword
        else:
            event = await route.get_command(event)
        event.task_id = str(uuid.uuid4())
        command = route.type not in ("message", "meta")
        if http and command:
            event.task_event = asyncio.Event()
            conversation.bind_http(event)
        heappush(queued, _QueuedCallback(route, route.func, event, command, time.perf_counter()))
    keys = {}
    if history is not None and not is_meta:
        keys = history.prepare_commands(record, commands)
        for route in commands:
            await handler.count_data(incoming, route)
    parts = []
    usage = ReplyUsage()
    first_error = None
    delivery_attempted = False
    if (
        conversation is not None
        and conversation.admitted is not None
        and (listeners or commands)
    ):
        conversation.admitted.set_result(conversation if http and commands else True)
        await asyncio.sleep(0)
        conversation.check()

    async def invoke(item):
        nonlocal delivery_attempted, first_error
        route, callback, event, command, created = item
        # Meta callbacks use the ordinary Bot channel, without command reply
        # mentions or quotes, even when the event has a group and message ID.
        reply_route = current_reply()
        connection = reply_route.connection if reply_route else getattr(conversation, "connection", None)
        bot = Bot._bound(
            bot=connection,
            ev=event,
            is_command=command,
            interaction=conversation,
        )
        bot._prompts = current_prompts()
        bot._dispatched = history is not None
        bot._reply_route = reply_route
        bot.messages = parts
        bot._usage = usage
        dispatch_token = _dispatched_callback.set(callback)
        try:
            # The AI-disabled path still binds a key for command replies.
            # Listeners and meta handlers run without a command key.
            with callback_channel(bot), (history.delivery(original) if history else nullcontext()), (
                history.command(record, bot, incoming)
                if history and not is_meta
                else nullcontext()
            ):
                # Resolve the current partition while its delivery is still
                # live. Cancellation must decrement this same request counter.
                traffic = history.statistics().bot_traffic if history else None
                coro = callback(bot, event)
                if route in keys:
                    from gsuid_core.ai_core.command_aside.capture import run_with_command_key

                    coro = run_with_command_key(coro, keys[route])
                name = getattr(coro, "__qualname__", type(coro).__qualname__)
                with callback_traffic(traffic, created, name) if traffic is not None else nullcontext():
                    await coro
            delivery_attempted |= bot.delivery_attempted
        except (
            UnsupportedMessage,
            Unsupported,
            IssuerUnavailable,
            MissingPort,
        ):
            raise
        except Exception as exc:
            if first_error is None:
                first_error = exc
            count_adapter_error()
        finally:
            bot._retired = True
            bot._reply_route = None
            bot._dispatched = False
            _dispatched_callback.reset(dispatch_token)

    await run_callbacks(queued, invoke, sys.modules["gsuid_core.bot"].command_semaphore)
    if not parts:
        if first_error is not None:
            raise first_error
        active = current_conversation() or current_prompts()
        if active is not None and active.sent:
            return HANDLED_NO_OUTPUT
        if (route := current_reply()) is not None and route.notification_accepted:
            return HANDLED_NO_OUTPUT
        if not commands:
            raise NoMatch
        if not delivery_attempted:
            return HANDLED_NO_OUTPUT
        raise UnsupportedMessage("handler produced no deliverable content")
    return parts
