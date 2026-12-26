"""Bind cognition queries to the existing private owner and command task."""

from functools import wraps

from plugin_ai.store import owner, state_session
from port_errors import Unsupported
from target_transport import UnsupportedMessage, current_reply, require_reply


async def search_sources(calls):
    """Preserve backend order without passing an owner's grant to another task."""
    results = []
    try:
        for call in calls:
            try:
                results.append(await call)
            except (Unsupported, UnsupportedMessage, ImportError, AttributeError, TypeError, NotImplementedError):
                # A missing implementation or grant cannot look like a
                # successful search with no results.
                raise
            except Exception as exc:
                # The native facade consumes exceptions as backend results.
                results.append(exc)
        return results
    finally:
        for call in calls:
            call.close()


def check_context(ctx):
    current = owner()
    ev = ctx.deps.ev
    if not ev or ev.user_id != current.actor or ev.bot_id != current.adapter:
        raise Unsupported("memory queries require the current owner and adapter")
    route = current_reply()
    if route:
        try:
            require_reply(route, ev, ev.user_type, ev.group_id or ev.user_id)
        except UnsupportedMessage as exc:
            raise Unsupported("memory event does not match this conversation") from exc
    elif ev.group_id or ev.user_type != "direct":
        raise Unsupported("group memory requires its current conversation")
    bot = ctx.deps.bot
    if bot and (bot.bot_id != ev.bot_id or str(getattr(bot, "bot_self_id", "") or "") != str(ev.bot_self_id or "")):
        raise Unsupported("memory context belongs to another bot")
    return current


def check_scope(scope_key="", owner_user_id=""):
    current = owner()
    route = current_reply()
    if owner_user_id and owner_user_id != current.actor:
        raise Unsupported("cognition owner mismatch")
    if not scope_key:
        return
    if scope_key.startswith("self:"):
        if route and route.receiver and scope_key.split(":", 2)[1] != route.receiver:
            raise Unsupported("cognition belongs to another bot account")
        return
    if route and route.group:
        if scope_key in (f"group:{route.group}", f"user_in_group:{current.actor}@{route.group}"):
            return
    elif scope_key == f"user_global:{current.actor}":
        return
    raise Unsupported("memory scope is outside this conversation")


def check_node(node):
    if node is not None:
        check_scope(node.scope_key, node.owner_user_id)
    return node


def node_session(*, write):
    """Keep the pinned class methods on the same authorized asyncio task."""
    def decorate(method):
        @wraps(method)
        async def call(cls, *args, **kwargs):
            async with state_session(cls, partition="ai-cognition", write=write) as session:
                result = await method(cls, session, *args, **kwargs)
                if isinstance(result, cls):
                    check_node(result)
                return result

        return call

    return decorate



def identity_session():
    from gsuid_core.ai_core.memory.database.models import AIMemEntity

    return state_session(AIMemEntity, partition="ai-identity")


async def resolve_user_group_scopes(user_id, *, bot_id="", cap=25):
    """Only group memberships attested by the private identity or history store."""
    from gsuid_core.ai_core.memory.database.models import AIMemEntity
    from gsuid_core.message_history import get_history_manager

    current = owner()
    if user_id != current.actor or bot_id and bot_id != current.adapter:
        raise Unsupported("private group discovery requires the current user")
    found = {}
    history = get_history_manager()
    for event in history.list_sessions():
        if event.group_id and event.bot_id == current.adapter:
            if any(str(row.user_id) == current.actor for row in history.get_history(event)):
                found[f"group:{event.group_id}"] = None
    for key in await AIMemEntity.get_group_scopes_for_user(user_id, cap=cap):
        if key.startswith("group:"):
            found[key] = None
    if len(found) < cap:
        from gsuid_core.utils.database.models import CoreUser

        for gid in await CoreUser.get_group_ids_for_user(user_id, bot_id=bot_id, cap=cap):
            if gid.strip():
                found[f"group:{gid.strip()}"] = None
    return tuple(found)[:cap]


def check_search(ctx, scope, generation, keys):
    current = check_context(ctx)
    extra = ctx.deps.extra
    # RunContext may be reused by a caller with a new event. Never replay
    # another actor's cached page or dedup notice after a context switch.
    identity = (generation, current.actor, current.adapter, ctx.deps.ev.session_id, ctx.deps.ev.msg_id,
                scope.bot_self_id, scope.persona_name, str(scope.clock_at))
    if extra.get("_sayu_cognition_owner") != identity:
        for key in keys:
            extra.pop(key, None)
        extra["_sayu_cognition_owner"] = identity


def check_federated(scope):
    current = owner()
    if current.actor != scope.user_id or scope.bot_id and scope.bot_id != current.adapter:
        raise Unsupported("cognition query belongs to another user")
    route = current_reply()
    if (scope.group_id or "") != (route.group if route else ""):
        raise Unsupported("cognition group differs from the active command")
    if scope.bot_self_id:
        check_scope(f"self:{scope.bot_self_id}")
