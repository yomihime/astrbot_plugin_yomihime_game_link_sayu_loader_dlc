"""Bind AI replies, mentions, quotes and stored content to their issuing command."""

from port_errors import Unsupported
from target_transport import current_reply, require_reply


def check_delivery(bot, ev, at_user_id, *, turn=None):
    from gsuid_core.bot import Bot
    from gsuid_core.ai_core.inbox.turn import current_turn
    from gsuid_core.ai_core.planning.runtime import get_plan_context

    route = current_reply()
    if (not isinstance(bot, Bot) or getattr(bot, "_retired", True) or bot._delegates_delivery
            or route is None or bot._reply_route is not route):
        raise Unsupported("AI speech requires the active command's reply bot")
    event = ev or bot.ev
    if get_plan_context() is not None:
        raise Unsupported("scheduled deliveries require host authority")
    if at_user_id and str(at_user_id).strip() != str(event.user_id):
        raise Unsupported("AI mentions must address the current sender")
    for target in (event, bot.ev):
        require_reply(route, target, target.user_type, target.group_id or target.user_id)
    active = current_turn()
    if turn is not None and turn is not active:
        raise Unsupported("inactive inbox turn")
    if active is not None:
        if not active.session_id or active.session_id != event.session_id:
            raise Unsupported("inbox session does not own this command")
        for entry in active.entries:
            participant = entry.event
            require_reply(route, participant, participant.user_type, participant.group_id or participant.user_id)


def check_prefix(event, prefix, reply):
    if reply is not None and reply[1] != event.msg_id:
        raise Unsupported("quoted AI replies require the current message")
    for item in prefix or ():
        if item.type == "at" and str(item.data) == str(event.user_id):
            continue
        if item.type == "reply" and event.msg_id and item.data == event.msg_id:
            continue
        raise Unsupported("AI reply prefix is outside this command")


def check_mentions(event, text):
    from gsuid_core.ai_core.delivery import _parse_at_segments

    for segment in _parse_at_segments(text):
        if segment.type == "at" and str(segment.data) != str(event.user_id):
            raise Unsupported("AI mentions must address the current sender")



def check_reader(ctx):
    from plugin_ai.store import check_tool_context

    check_tool_context(ctx, write=False)
    route = current_reply()
    event = ctx.deps.ev
    if event is None:
        raise Unsupported("reading stored content requires a user event")
    if route is not None:
        require_reply(route, event, event.user_type, event.group_id or event.user_id)
    elif event.group_id:
        raise Unsupported("group content requires a bound conversation")
