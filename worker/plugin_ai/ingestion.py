"""Private delivery boundaries for local observation windows and plugin knowledge."""

from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar

from plugin_ai.store import owner
from plugin_ai.timeline import require_scope
from port_errors import Unsupported
from target_transport import current_reply


def check_records(scope_key, records, *, write):
    current = owner(write=write)
    require_scope(scope_key)
    route = current_reply()
    group = route.group if route else ""
    for record in records:
        if (record.scope_key != scope_key or record.bot_id and record.bot_id != current.adapter
                or (record.group_id or "") != (group or "")):
            raise Unsupported("observation is outside this conversation")
        if not group and not record.is_assistant_context and record.speaker_id != current.actor:
            raise Unsupported("another user's private observation")


_mount = ContextVar("private_plugin_mount", default=None)
_web = ContextVar("private_web_record", default=None)


@asynccontextmanager
async def web_record(record_id):
    """Link only an existing output in this actor's private conversation graph."""
    from gsuid_core.ai_core.planning.tool_output_store import AIToolOutputRecord

    grant = owner(write=True)
    row = await AIToolOutputRecord.get_by_id(record_id)
    if (row is None or row.owner_user_id != grant.actor or "web_search" not in row.tool_name
            or not record_id):
        raise Unsupported("web attachments require this conversation's search output")
    token = _web.set((grant, record_id))
    try:
        yield
    finally:
        _web.reset(token)


def check_attachment(parent, source, writable, ref, handle):
    if (not parent or parent.kind != "entity" or parent.scope_key or parent.owner_user_id
            or not parent.ref.startswith("world:")):
        raise Unsupported("attachment requires a local world node")
    if source == "web":
        active = _web.get()
        if (not active or active[0] is not owner(write=True) or active[1] != ref or handle != ref
                or not writable or parent.source not in {"web", "plugin"}):
            raise Unsupported("web attachment outside the active record")
    else:
        require_mount()
        if (source != "plugin" or parent.source != "plugin" or writable
                or (handle and not handle.startswith("kb_plugin:"))):
            raise Unsupported("only registered plugin references are available")


@contextmanager
def private_mount():
    # Never transfer the command's grant to a background mount.
    token = _mount.set(owner(write=True))
    try:
        yield
    finally:
        _mount.reset(token)


def require_mount():
    if _mount.get() is not owner(write=True):
        raise Unsupported("plugin index changes require a private mount")


async def reset_plugin_index():
    """Validate the complete deletion set under the private writer gate."""
    from gsuid_core.ai_core.cognition.nodes import AICogAttachment, AICogEdge, AICogNode, CogEdgeKind
    from sqlalchemy import delete, or_, select
    from plugin_ai.cognition import check_node
    from plugin_ai.store import state_session

    require_mount()
    async with state_session(AICogNode, partition="ai-cognition", write=True) as session:
        mirrors = select(AICogNode).where(or_(AICogNode.ref.startswith("world:"), AICogNode.ref.startswith("ent:")))
        world, env = set(), set()
        for node in (await session.execute(mirrors)).scalars():
            check_node(node)
            public = node.ref.startswith("world:")
            if (node.kind != "entity" or node.owner_user_id or node.source != ("plugin" if public else "memory")
                    or public and node.scope_key):
                raise Unsupported("rebuilding other knowledge requires the host")
            (world if public else env).add(node.id)
        attachments = select(AICogAttachment.id).where(or_(
            AICogAttachment.source != "plugin", AICogAttachment.writable.is_(True),
            AICogAttachment.node_id.not_in(world),
        ))
        if (await session.execute(attachments.limit(1))).first():
            raise Unsupported("rebuilding runtime articles requires the host")
        ids = world | env
        touching = or_(AICogEdge.src_id.in_(ids), AICogEdge.dst_id.in_(ids))
        other = select(AICogEdge.id).where(touching, or_(
            AICogEdge.edge_kind != CogEdgeKind.RELATED.value,
            AICogEdge.src_id.not_in(env), AICogEdge.dst_id.not_in(world),
        ))
        if ids and (await session.execute(other.limit(1))).first():
            raise Unsupported("rebuilding unrelated cognition edges requires the host")
        await session.execute(delete(AICogAttachment))
        if ids:
            await session.execute(delete(AICogEdge).where(touching))
            await session.execute(delete(AICogNode).where(AICogNode.id.in_(ids)))
        await session.commit()
