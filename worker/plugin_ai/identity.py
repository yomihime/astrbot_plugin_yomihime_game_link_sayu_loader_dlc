"""Resolve local identity data without deriving authority from tool arguments."""

from plugin_ai.store import check_tool_context, owner, state_session
from port_errors import Unsupported


def group_delivery(ctx, *, write):
    from target_transport import current_reply, require_reply, UnsupportedMessage

    check_tool_context(ctx, write=write)
    event = ctx.deps.ev
    route = current_reply()
    try:
        require_reply(route, event, "group", event.group_id)
    except UnsupportedMessage as exc:
        raise Unsupported("group identity requires the authenticated group command") from exc
    if event.user_pm != {"owner": 2, "admin": 3}.get(route.group_role, 6):
        raise Unsupported("group identity cannot assume a different role")


def private_users(*columns):
    """A private roster can enrich only its owner's own local CoreUser entry."""
    from gsuid_core.utils.database.models import CoreUser
    from sqlmodel import select

    current = owner()
    return select(*columns).where(CoreUser.bot_id == current.adapter, CoreUser.user_id == current.actor)


def identity_session(*, write=False):
    from gsuid_core.ai_core.memory.database.models import AIMemEntity

    return state_session(AIMemEntity, partition="ai-identity", write=write)


def members_cache():
    # The native TTL and eviction logic runs within this delivery. A cache hit
    # must not outlive its authorization, even for a later caller in the same group.
    return vars(owner()).setdefault("_ai_group_members", {})
