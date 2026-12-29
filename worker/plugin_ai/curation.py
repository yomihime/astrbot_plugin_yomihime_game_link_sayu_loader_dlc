"""Private conversation checks for the WebConsole memory helpers."""

from plugin_ai.bulk import available, check_mentions, exact
from plugin_ai.identity import identity_session
from plugin_ai.memory_writes import _scopes, entity_targets, ids
from plugin_ai.store import owner
from port_errors import Unsupported


def participants(groups):
    # The original helper traverses groups twice, across two SQL reads.
    groups = tuple((scope, ids(users)) for scope, users in groups)
    exact(scope for scope, _ in groups if type(scope) is not str or scope)
    return groups


async def check_graph(session, keys):
    """Even an aggregate must not count a legacy edge pointing to another scope."""
    from gsuid_core.ai_core.memory.database import AIMemEdge as Edge, AIMemEntity as Entity
    from sqlalchemy.orm import aliased
    from sqlmodel import col, or_, select

    await _scopes(session, Entity, keys, required=False)
    source, target = aliased(Entity), aliased(Entity)
    invalid = (select(Edge.id).select_from(Edge)
               .outerjoin(source, source.id == Edge.source_entity_id)
               .outerjoin(target, target.id == Edge.target_entity_id)
               .where(or_(col(Edge.source_entity_id).in_(keys), col(Edge.target_entity_id).in_(keys)),
                      or_(col(Edge.scope_key).notin_(available()), source.scope_key != Edge.scope_key,
                          target.scope_key != Edge.scope_key)).limit(1))
    if (await session.execute(invalid)).first():
        raise Unsupported("cross-scope memory edge")


async def entity(session, key, *, write=False, edit_profile=False):
    from gsuid_core.ai_core.memory.database import AIMemEntity

    keys = ids([key])
    await check_graph(session, keys)
    row = await session.get(AIMemEntity, key)
    if row is not None:
        exact([row.scope_key], write=write)
        if write:
            entity_targets([row])
            if edit_profile and row.user_id and row.scope_key.startswith("group:"):
                raise Unsupported("group alias edits require a coordinated profile update")
        await check_mentions(session, keys=[row.scope_key], ids=keys, model=AIMemEntity)
    return row


async def names(session, scope, keys, edges):
    """Keep related IDs and names on the same snapshot as the selected edges."""
    from gsuid_core.ai_core.memory.database import AIMemEdge, AIMemEntity, AIMemThread
    from sqlmodel import col, select

    for model, refs in (
        (AIMemThread, {e.thread_id for e in edges}),
        (AIMemEdge, {key for e in edges for key in (e.superseded_by_id, e.contradicts_edge_id)}),
    ):
        refs.discard(None)
        if refs:
            found = await _scopes(session, model, refs, required=False)
            if any(value != scope for value in found.values()):
                raise Unsupported("cross-scope memory reference")
    stmt = select(AIMemEntity.id, AIMemEntity.name).where(
        col(AIMemEntity.id).in_(keys), AIMemEntity.scope_key == scope)
    return dict((await session.execute(stmt)).all())


def sql_only():
    from gsuid_core import ai_core
    from gsuid_core.ai_core.rag import base

    current = owner(write=True)
    available()
    # Identity SQL is shared by this owner's deliveries. A detached vector
    # collection may still be live for a different receiver of the same owner.
    stores = vars(ai_core).get("_local_vectors", {})
    if base.client is not None or any(key[:2] == (current.adapter, current.actor) for key, _, _ in stores.values()):
        raise Unsupported("memory curation with a vector index requires coordinated vector updates")


def writer():
    sql_only()
    return identity_session(write=True)


async def commit(session):
    sql_only()
    await session.commit()


async def reset_fts(session, scope):
    from plugin_ai import lexical

    if not lexical.ensure(session):
        raise Unsupported("private SQLite FTS5 is unavailable")
    await lexical._check(session, write=True).execute("remove_scope", (scope,))
