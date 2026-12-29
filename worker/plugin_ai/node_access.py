"""Validate private cognition snapshots and natural keys on the active SQL session."""

from contextlib import asynccontextmanager
from functools import wraps

from plugin_ai.bulk import available
from plugin_ai.cognition import check_scope
from plugin_ai.ingestion import check_attachment, require_mount
from plugin_ai.store import state_session
from plugin_settings import _check_write
from port_errors import Unsupported
from target_transport import current_reply


@asynccontextmanager
async def transaction(model, *, write):
    from sqlalchemy import text

    available()  # Check the actor, adapter and command task together.
    if write:
        _check_write()
    async with state_session(model, partition="ai-cognition", write=write) as session:
        if not write:
            # SQLite read connections otherwise run in autocommit mode.
            await session.execute(text("BEGIN"))
        yield session


def with_session(*, write):
    def decorate(method):
        @wraps(method)
        async def call(cls, *args, **kwargs):
            async with transaction(cls, write=write) as session:
                return await method(cls, session, *args, **kwargs)

        return call
    return decorate


def _scope(key, uid=""):
    if type(key) is not str or type(uid) is not str:
        raise Unsupported("expected literal cognition scope and owner")
    if key.startswith("self:"):
        route = current_reply()
        if not route or not route.receiver:
            raise Unsupported("persona maintenance requires a known receiver")
    check_scope(key, uid)


def check_row(row):
    from gsuid_core.ai_core.cognition.nodes import OWNER_REQUIRED_KINDS

    if row is None or row.kind is None or (row.kind in OWNER_REQUIRED_KINDS and not row.owner_user_id):
        raise Unsupported("missing cognition endpoint or private owner")
    _scope(row.scope_key, row.owner_user_id)


async def scopes(session, keys, *, purge=False):
    from gsuid_core.ai_core.cognition.nodes import AICogNode as Node
    from sqlalchemy import select

    keys = tuple(keys)
    for key in keys:
        _scope(key)
        if purge and not key:
            raise Unsupported("global cognition cleanup requires a private rebuild")
    # Native counts have no owner predicate. Check even a legacy mixed-owner
    # scope on the same snapshot before counting, exporting or deleting it.
    for start in range(0, len(keys), 200):
        stmt = select(Node.scope_key, Node.owner_user_id, Node.kind).where(
            Node.scope_key.in_(keys[start:start + 200])
        )
        for row in (await session.execute(stmt.distinct())):
            check_row(row)
    return keys


async def check_cascade(session, ids):
    from gsuid_core.ai_core.cognition.nodes import AICogAttachment as Att, AICogEdge as Edge, AICogNode as Node
    from sqlalchemy import select

    # The opposite endpoint can be a public hub outside the selected scopes.
    for local, other in ((Edge.src_id, Edge.dst_id), (Edge.dst_id, Edge.src_id)):
        stmt = (select(Node.scope_key, Node.owner_user_id, Node.kind).select_from(Edge)
                .outerjoin(Node, Node.id == other).where(local.in_(ids)).distinct())
        for row in await session.execute(stmt):
            check_row(row)
    stmt = select(Att, Node).join(Node, Node.id == Att.node_id).where(Att.node_id.in_(ids))
    for item, parent in await session.execute(stmt):
        check_attachment(parent, item.source, item.writable, item.ref, item.handle)


async def check_delete(session, kind, ref):
    from gsuid_core.ai_core.cognition.nodes import AICogAttachment as Att, AICogEdge as Edge, AICogNode as Node, CogKind
    from sqlalchemy import or_, select

    if type(kind) is not CogKind or type(ref) is not str:
        raise Unsupported("expected a literal cognition key")
    row = await session.scalar(select(Node).where(Node.kind == kind.value, Node.ref == ref))
    if row is None:
        return
    check_row(row)
    if not row.scope_key:
        require_mount()
    # Single-row deletion leaves references behind. SQLite may reuse the ID.
    attached = select(Att.id).where(Att.node_id == row.id).limit(1)
    linked = select(Edge.id).where(or_(Edge.src_id == row.id, Edge.dst_id == row.id)).limit(1)
    if await session.scalar(attached) is not None or await session.scalar(linked) is not None:
        raise Unsupported("linked nodes require scoped cleanup")


def snapshot_rows(rows, schema):
    """Detach caller-owned dictionaries before the first lookup or flush."""
    copied = []
    for raw in rows:
        row = dict(raw)
        for key, expected in schema.__annotations__.items():
            if type(row[key]) is not expected and not (expected is float and type(row[key]) is int):
                raise Unsupported("invalid cognition backup field")
        copied.append(row)
    return copied


def check_restore(item, existing):
    from gsuid_core.ai_core.cognition.nodes import CogKind, OWNER_REQUIRED_KINDS

    scope, uid, kind = item["scope_key"], item["owner_user_id"], item["kind"]
    _scope(scope, uid)
    if not item["ref"] or kind not in {k.value for k in CogKind} or (kind in OWNER_REQUIRED_KINDS and not uid):
        raise Unsupported("invalid cognition backup identity")
    if not scope:
        require_mount()
        if uid or kind != CogKind.ENTITY.value or not item["ref"].startswith("world:") or item["source"] != "plugin":
            raise Unsupported("only plugin hubs can be restored by a private mount")
    if existing is not None:
        check_row(existing)
        if (existing.scope_key, existing.owner_user_id) != (scope, uid) or (not scope and existing.source != "plugin"):
            raise Unsupported("restoring a node cannot change its scope or owner")
