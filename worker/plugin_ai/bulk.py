"""Scope and relationship checks for private memory exports and chunked deletion."""

from contextlib import asynccontextmanager

from plugin_ai.identity import identity_session
from plugin_ai.store import owner, state_session
from port_errors import Unsupported
from sayu_api.callbacks import command_task
from target_transport import current_reply


def available():
    current = owner()
    route = current_reply()
    if route and (
        route.actor != current.actor or route.adapter != current.adapter
        or route.task is not command_task(current.task)
    ):
        raise Unsupported("bulk route does not match the private delivery")
    if route and route.group:
        return (f"group:{route.group}", f"user_in_group:{current.actor}@{route.group}")
    return (f"user_global:{current.actor}",)


def delivery(*, write=False):
    return owner(write=write), current_reply()


def exact(keys, *, write=False, grant=None):
    current = owner(write=write)
    if grant is not None and (current is not grant[0] or current_reply() is not grant[1]):
        raise Unsupported("bulk cursor belongs to a different delivery")
    keys = tuple(keys)
    allowed = available()
    if any(type(key) is not str or key not in allowed for key in keys):
        raise Unsupported("bulk memory requires exact scopes in this conversation")
    return keys


def prefixes(values):
    # Expand a prefix against the authorized keys, never against every row
    # in the owner's file. In particular 'group:1' cannot also grant 'group:10'.
    allowed = available()
    found = set()
    for value in values:
        if type(value) is not str or not value or not any(k.startswith(value) for k in allowed):
            raise Unsupported("prefix is outside the current conversation")
        found.update(k for k in allowed if k.startswith(value))
    return sorted(found)


def model_allowed(model):
    from gsuid_core.ai_core.memory.database import AIMemEpisode, AIMemThread, AIMemEntity, AIMemEdge, AIMemPreference

    if not any(model is m for m in (AIMemEpisode, AIMemThread, AIMemEntity, AIMemEdge, AIMemPreference)):
        raise Unsupported("expected an active private memory model")


@asynccontextmanager
async def snapshot():
    from sqlalchemy import text

    # Read connections otherwise run in autocommit mode. Validate the two
    # endpoints and fetch the links (or enriched edge) on the same snapshot.
    async with identity_session() as session:
        await session.execute(text("BEGIN"))
        yield session


async def cognition(keys):
    from gsuid_core.ai_core.cognition.nodes import AICogNode as Node
    from sqlmodel import col, func, select

    keys = exact(keys)
    counts = {}
    if keys:
        async with state_session(Node, partition="ai-cognition") as session:
            stmt = (select(Node.scope_key, Node.owner_user_id, func.count(col(Node.id)))
                    .where(col(Node.scope_key).in_(keys)).group_by(Node.scope_key, Node.owner_user_id))
            for key, uid, count in await session.execute(stmt):
                if uid and uid != owner().actor:
                    raise Unsupported("foreign cognition node")
                counts[key] = counts.get(key, 0) + count
    return counts


async def check_preferences(session, keys):
    from gsuid_core.ai_core.memory.database import AIMemPreference as Rule
    from sqlmodel import col, select

    stmt = select(Rule.user_id).where(col(Rule.scope_key).in_(keys)).distinct()
    if any(uid and uid != owner().actor for uid in (await session.execute(stmt)).scalars()):
        raise Unsupported("foreign preference in memory scope")


async def check_mentions(session, *, keys=None, ids=None, model=None):
    from gsuid_core.ai_core.memory.database import AIMemEntity as Entity, AIMemEpisode as Episode
    from gsuid_core.ai_core.memory.database import mem_episode_entity_mentions as link
    from sqlmodel import col, or_, select

    # The link table carries no scope. Both endpoints have to belong to
    # the requested set, even when this is a legacy, inconsistent backup.
    stmt = (select(Episode.scope_key, Entity.scope_key).select_from(link)
            .outerjoin(Episode, link.c.episode_id == Episode.id)
            .outerjoin(Entity, link.c.entity_id == Entity.id))
    if model is not None:
        endpoint = link.c.episode_id if model is Episode else link.c.entity_id
        stmt = stmt.where(endpoint.in_(ids))
    elif ids is not None:
        if any(type(eid) is not str for eid in ids):
            raise Unsupported("expected episode IDs")
        scopes = select(Episode.scope_key).where(col(Episode.id).in_(ids)).distinct()
        exact((await session.execute(scopes)).scalars())
        stmt = stmt.where(link.c.episode_id.in_(ids))
        keys = available()
    else:
        keys = exact(keys, write=True)
        stmt = stmt.where(or_(col(Episode.scope_key).in_(keys), col(Entity.scope_key).in_(keys)))
    if any(a not in keys or b not in keys for a, b in await session.execute(stmt.distinct())):
        raise Unsupported("cross-scope episode mention")


async def check_edges(session, edges, keys):
    from gsuid_core.ai_core.memory.database import AIMemEntity
    from sqlmodel import col, select

    ids = {eid for row in edges for eid in (row.source_entity_id, row.target_entity_id) if eid}
    if ids:
        stmt = select(AIMemEntity.scope_key).where(col(AIMemEntity.id).in_(ids)).distinct()
        if any(key not in keys for key in (await session.execute(stmt)).scalars()):
            raise Unsupported("cross-scope edge enrichment")


async def preflight(keys, preferences):
    # Purging cognition also deletes attachments and edges. Normal delivery
    # grants cannot authorize that separate mount operation.
    keys = exact(keys, write=True)
    if not keys:
        return
    if await cognition(keys):
        raise Unsupported("deleting cognition indexes requires a separate host grant")
    async with snapshot() as session:
        if preferences:
            await check_preferences(session, keys)
        await check_mentions(session, keys=keys)
