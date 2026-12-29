"""Delivery-scoped checks for pinned SQL memory operations."""

from functools import wraps

from plugin_ai.bulk import available, check_mentions, exact, model_allowed, prefixes as prefixes
from plugin_ai.identity import identity_session
from plugin_ai.retrieval import gather as gather
from plugin_ai.store import owner
from port_errors import Unsupported
from target_transport import current_reply


def _account():
    route = current_reply()
    return f"self:{route.receiver}" if route and route.receiver else None


def readable(keys):
    """Validate the whole selection before the first SQL statement."""
    allowed = available()
    account = _account()
    keys = tuple(keys)
    for key in keys:
        if type(key) is not str or not (key in allowed or account and (key == account or key.startswith(account + ":"))):
            raise Unsupported("memory query belongs to another conversation")
    return keys


def visible(model):
    """Keep the current account's self timestamps for the privacy watermark."""
    from sqlmodel import col, func, or_

    key = col(model.scope_key)
    scopes = key.in_(available())
    account = _account()
    if not account:
        return scopes
    return or_(scopes, key == account, func.substr(key, 1, len(account) + 1) == account + ":")


async def check_lookup(session, model, column, value):
    from sqlmodel import select

    ids([value])
    stmt = select(model.id).where(column == value, ~visible(model)).limit(1)
    if (await session.execute(stmt)).first():
        raise Unsupported("session lookup belongs to another conversation")


def memberships(model, user_id):
    from sqlalchemy import true

    available()
    if user_id != owner().actor:
        raise Unsupported("membership discovery requires the current owner")
    route = current_reply()
    # Private group discovery returns only the caller's own membership keys,
    # never the groups' rows. A group delivery may only see its own key.
    return visible(model) if route and route.group else true()


def writer(check_active):
    """One writer gate, owner session and transaction, including any FTS work."""
    def decorate(method):
        @wraps(method)
        async def run(cls, *args, **kwargs):
            check_active()
            model_allowed(cls)
            if method.__qualname__.split(".")[0] != cls.__name__:
                raise Unsupported("memory writer belongs to a different model")
            owner(write=True)
            available()
            async with identity_session(write=True) as session:
                result = await method(cls, session, *args, **kwargs)
                check_active()
                await session.commit()
                return result
        return run
    return decorate


def ids(values):
    if isinstance(values, (str, bytes)):
        raise Unsupported("expected a sequence of memory IDs")
    values = tuple(values)
    if any(type(value) is not str for value in values):
        raise Unsupported("expected string memory IDs")
    return values


async def _scopes(session, model, values, *, required=True):
    from sqlmodel import col, select

    rows = await session.execute(select(model.id, model.scope_key).where(col(model.id).in_(values)))
    scopes = dict(rows.all())
    exact(scopes.values())
    if required and set(values) != scopes.keys():
        raise Unsupported("memory operation requires existing private rows")
    return scopes


async def check_thread(session, scope, thread_id):
    from gsuid_core.ai_core.memory.database import AIMemThread

    if thread_id:
        threads = await _scopes(session, AIMemThread, ids([thread_id]))
        if scope != threads[thread_id]:
            raise Unsupported("episode and thread must share a memory scope")


async def assignable(session, episode_id, thread_id):
    from gsuid_core.ai_core.memory.database import AIMemEpisode

    ids([episode_id, thread_id])
    episodes = await _scopes(session, AIMemEpisode, [episode_id], required=False)
    if not episodes:
        return False
    await check_thread(session, episodes[episode_id], thread_id)
    return True


async def purgeable(session, model, values):
    from gsuid_core.ai_core.memory.database import AIMemEntity
    from sqlmodel import col, select

    values = ids(values)
    scopes = await _scopes(session, model, values)
    if model is AIMemEntity:
        # The native helper receives the result of an orphan scan. Recheck
        # those assumptions under the gate before accepting IDs from a plugin.
        stmt = select(model.id).where(col(model.id).in_(values), col(model.is_speaker).is_(False),
                                      ~model._has_edge_expr())
        if set((await session.execute(stmt)).scalars()) != set(values):
            raise Unsupported("only orphaned, non-speaker entities can be purged")
    await check_mentions(session, keys=set(scopes.values()), ids=values, model=model)
    return values


async def edge_ids(session, values, *, purge):
    from gsuid_core.ai_core.memory.database import AIMemEdge as Edge, AIMemThread
    from sqlmodel import col, select

    values = ids(values)
    if not purge:
        await _scopes(session, Edge, values, required=False)
        return values
    # purge_by_ids receives vector IDs. Unlike row IDs, these need not be
    # unique. Verify every hit and the thread recount before modifying any.
    stmt = select(Edge.qdrant_id, Edge.scope_key, Edge.thread_id).where(col(Edge.qdrant_id).in_(values))
    rows = (await session.execute(stmt)).all()
    exact(scope for _, scope, _ in rows)
    if {key for key, _, _ in rows} != set(values):
        raise Unsupported("unknown private edge vector ID")
    threads = {tid for _, _, tid in rows if tid}
    if threads:
        scopes = await _scopes(session, AIMemThread, threads, required=False)
        stmt = select(Edge.thread_id, Edge.scope_key).where(col(Edge.thread_id).in_(threads)).distinct()
        for tid, scope in await session.execute(stmt):
            if scopes.setdefault(tid, scope) != scope:
                raise Unsupported("milestone recount would cross memory scopes")
    return values


def entity_targets(entities):
    uid = owner(write=True).actor
    if any(entity.user_id and entity.user_id != uid for entity in entities):
        raise Unsupported("cannot update a different speaker's identity")


async def validate_extract(model, session, scope, data, episode_id, speakers, hybrid):
    from gsuid_core.ai_core.memory.database import AIMemEpisode, AIMemEntity
    from plugin_ai.lexical import _check

    # The explicit-session API cannot accept an arbitrary AsyncSession, a
    # different partition, or a caller-supplied object imitating the session.
    _check(session, write=True)
    exact([scope], write=True)
    if model is not AIMemEntity:
        raise Unsupported("expected the active entity model")
    # Preserve the native in-place name normalization, then freeze the
    # authorization inputs across the SQL and optional dense lookups.
    model._normalize_entity_data_names(data)
    data = [dict(row) for row in data]
    speakers = ids(speakers)
    hybrid = None if hybrid is None else dict(hybrid)
    uid = owner().actor
    if any(s and s != uid for s in speakers):
        raise Unsupported("speaker list is outside this delivery")
    for entity in data:
        speaker = entity.get("user_id")
        if speaker and (type(speaker) is not str or speaker.strip() != uid):
            raise Unsupported("entity belongs to a different speaker")
    if episode_id:
        scopes = await _scopes(session, AIMemEpisode, ids([episode_id]))
        if scopes[episode_id] != scope:
            raise Unsupported("mention would cross memory scopes")
        await check_mentions(session, keys=[scope], ids=[episode_id], model=AIMemEpisode)
    if hybrid:
        scopes = await _scopes(session, AIMemEntity, ids(hybrid.values()))
        if any(key != scope for key in scopes.values()):
            raise Unsupported("hybrid candidate belongs to a different memory scope")
    return data, speakers, hybrid
