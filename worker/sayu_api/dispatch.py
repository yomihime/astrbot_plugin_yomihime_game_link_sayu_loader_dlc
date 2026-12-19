"""Authorize and dispatch inbound events to the current service generation."""

import asyncio
import re
import sys
import uuid
from contextlib import nullcontext
from copy import deepcopy

import plugin_trigger
from .bot import Bot, count_adapter_error
from plugin_interaction import current_conversation, current_prompts
from plugin_messages import Message, MessageReceive
from .services import (
    _account_routes,
    _dispatched_callback,
    active_account_routes,
    current_plugin_settings,
)
from port_errors import IssuerUnavailable, Unsupported
from target_transport import UnsupportedMessage, current_reply

HANDLED_NO_OUTPUT = object()


class NoMatch(LookupError):
    """No available service accepts this command and conversation."""


def _authorized(subject, event, mapped):
    if not subject.enabled or event.user_pm > subject.pm:
        return False
    restrictions = subject._restrictions
    if subject._acl_blocked and not mapped:
        return False
    actor, room = event.user_id, event.group_id
    denied = restrictions["black_list"]
    allowed = restrictions["white_list"]
    if actor in denied or room in denied:
        return False
    if allowed and allowed != ("",) and actor not in allowed and room not in allowed:
        return False
    bots = {b for b in restrictions.get("bot_white_list", ()) if b}
    excluded = {b for b in restrictions.get("bot_black_list", ()) if b}
    return event.bot_self_id not in excluded and (not bots or event.bot_self_id in bots)


def _match(route, event, mapped):
    kind = event.user_type.upper()
    settings = current_plugin_settings()
    if settings and (
        not _authorized(settings, event, mapped)
        or settings.area not in ("SV", "ALL", kind)
    ):
        return None
    if not _authorized(route.sv, event, mapped):
        return None
    if route.sv.area not in ("ALL", kind) and not (settings and settings.area == "ALL"):
        return None
    if (event.meta_event_type is not None) != (route.type == "meta"):
        return False
    return route.check_command(event)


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
):
    if conversation_kind == "group" and not group_id:
        group_id = conversation_id
    from plugin_inbound import EventResources, msg_process

    message = MessageReceive(
        user_id=actor_id,
        # Native direct replies have no group. The history key distinguishes
        # None from the empty string used on the SDK command wire.
        group_id=None if conversation_kind == "direct" and not group_id else group_id,
        user_type="group" if group_id else conversation_kind,
        msg_id=message_id,
        bot_id=adapter_id,
        bot_self_id=bot_self_id,
        content=[Message("text", text)],
    )
    incoming = msg_process(message, EventResources())
    # An SDK adapter is an opaque owner-binding identity, including any colon.
    # A host command has no native websocket connection.
    incoming.bot_id = adapter_id
    incoming.WS_BOT_ID = ""
    return incoming


async def dispatch(text, **identity):
    return await dispatch_event(command_event(text, **identity), mapped=False)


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
        if mapped and (
            incoming.image_id_list
            or incoming.audio_id_list
            or incoming.video_id_list
            or incoming.node
        ):
            sys.modules["gsuid_core._media_scope"].attach(incoming)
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
                incoming = deepcopy(incoming)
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
        handler.get_platform_val(incoming.real_bot_id, incoming.bot_self_id)[
            "receive"
        ] += 1
        delay = handler.sp_config.get_config("SameUserEventCD").data
        if delay and handler.cooldown_tracker.is_on_cooldown(incoming.user_id, delay):
            raise NoMatch
    if missing_prefix or incoming.group_id in blocked or incoming.user_id in blocked:
        raise NoMatch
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
    else:
        from gsuid_core.trigger_index import get_trigger_index

        routes = dict.fromkeys(get_trigger_index().candidates(incoming))
    matched = []
    for route in routes:
        try:
            if _match(route, incoming, mapped):
                matched.append(route)
        except re.error:
            # A malformed upstream regex must not suppress unrelated callbacks.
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
    for index, route in enumerate(commands):
        if route.block or http:
            commands = commands[: index + 1]
            break
    keys = {}
    if history is not None and not is_meta:
        keys = history.prepare_commands(record, commands)
        for route in commands:
            await handler.count_data(incoming, route)
    parts = []
    bytes_used = text_used = part_count = 0
    first_error = None
    delivery_attempted = False
    if (
        conversation is not None
        and conversation.admitted is not None
        and (listeners or commands)
    ):
        conversation.admitted.set_result(True)
        await asyncio.sleep(0)
        conversation.check()
    for route in (*listeners, *commands):
        event = deepcopy(incoming)
        if route.type == "meta":
            event.command = route.keyword
        else:
            event = await route.get_command(event)
        event.task_id = str(uuid.uuid4())
        if http and route.type != "message":
            event.task_event = asyncio.Event()
        # Meta callbacks use the ordinary Bot channel, without command reply
        # mentions or quotes, even when the event has a group and message ID.
        bot = Bot(
            ev=event,
            is_command=route.type not in ("message", "meta"),
            interaction=conversation,
        )
        bot._prompts = current_prompts()
        bot._dispatched = history is not None
        bot._reply_route = current_reply()
        bot.messages = parts
        bot.part_count = part_count
        bot.text_size, bot.image_size = text_used, bytes_used
        dispatch_token = _dispatched_callback.set(route.func)
        try:
            # Native command_with_aside awaits the callback for its effects.
            # A returned object alone is never an outbound chat message.
            with (
                history.command(record, keys.get(route), bot, incoming)
                if history and not is_meta
                else nullcontext()
            ):
                await route.func(bot, event)
            delivery_attempted |= bot.delivery_attempted
        except (
            UnsupportedMessage,
            Unsupported,
            IssuerUnavailable,
            ImportError,
            NotImplementedError,
        ):
            raise
        except Exception as exc:
            if first_error is None:
                first_error = exc
            count_adapter_error()
        finally:
            bot._reply_route = None
            bot._dispatched = False
            _dispatched_callback.reset(dispatch_token)
        text_used, bytes_used = bot.text_size, bot.image_size
        part_count = bot.part_count
    if not parts:
        if first_error is not None:
            raise first_error
        active = current_conversation() or current_prompts()
        if active is not None and active.sent:
            return HANDLED_NO_OUTPUT
        if not commands:
            raise NoMatch
        if not delivery_attempted:
            return HANDLED_NO_OUTPUT
        raise UnsupportedMessage("handler produced no deliverable content")
    return parts
