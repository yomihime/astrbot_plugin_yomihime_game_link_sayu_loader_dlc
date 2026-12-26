"""Keep FileOS records, payloads and index updates on the issuing task."""

from functools import wraps
import re

from plugin_ai.cognition import check_scope
from plugin_ai.planning import checked_payload, workspace
from plugin_ai.store import owner, state_session
from port_errors import Unsupported
from target_transport import current_reply, require_reply, UnsupportedMessage


def check_event(ev):
    current = owner(write=True)
    if ev is None:
        # Plan context and task-row fallbacks are validated after resolution.
        return
    if ev.bot_id != current.adapter or (ev.user_id and ev.user_id != current.actor):
        raise Unsupported("tool output event belongs to another owner")
    route = current_reply()
    if route is not None:
        try:
            require_reply(route, ev, ev.user_type, ev.group_id or ev.user_id)
        except UnsupportedMessage as exc:
            raise Unsupported("tool output belongs to another conversation") from exc
    elif ev.group_id or ev.user_type != "direct":
        raise Unsupported("group output requires a bound conversation")


def check_record(user_id, scope):
    if not scope or scope.startswith("self:") or user_id != owner(write=True).actor:
        raise Unsupported("tool output requires a resolved private owner")
    check_scope(scope, user_id)


def check_index():
    from gsuid_core.ai_core.rag import base

    if base.client is not None and base.embedding_model is not None:
        raise Unsupported("external tool output indexing requires a host grant")


def _output_path(rid):
    if not re.fullmatch(r"to_[0-9a-f]{12}", rid):
        raise Unsupported("invalid managed tool output id")
    return checked_payload(workspace("adhoc", "_tool_outputs") / f"{rid}.md")


async def insert_record(rec, clean):
    """Exclusive creation keeps an id collision from overwriting another payload."""
    from gsuid_core.ai_core.planning.tool_output_store import AIToolOutputRecord

    if type(rec) is not AIToolOutputRecord or rec.owner_user_id != owner(write=True).actor:
        raise Unsupported("invalid tool output owner")
    if rec.payload_inline is not None:
        await AIToolOutputRecord.batch_insert_data([rec])
        return
    path = _output_path(rec.id)
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = path.open("x", encoding="utf-8")
    try:
        with stream:
            stream.write(clean)
        rec.payload_path = str(path)
        await AIToolOutputRecord.batch_insert_data([rec])
    except BaseException:
        owner(write=True)
        checked_payload(path).unlink(missing_ok=True)
        raise


def stage_removal(session, rows):
    """A readable artifact path on a manually inserted row conveys no delete grant."""
    paths = []
    ids = []
    current = owner(write=True)
    for row in rows:
        if row.owner_user_id != current.actor:
            raise Unsupported("cannot remove another owner's output")
        if row.payload_path:
            if checked_payload(row.payload_path) != _output_path(row.id):
                raise Unsupported("cannot unlink a borrowed task artifact")
            paths.append(row.payload_path)
        ids.append(row.id)
    session.info["removed_outputs"] = (paths, ids)
    return paths, ids


def delete_session(check):
    """Validate all paths before deleting rows, then clean up only after SQL commit."""
    def decorate(method):
        @wraps(method)
        async def invoke(cls, *args, **kwargs):
            from gsuid_core.ai_core.planning.outputs_fts import sync_delete_docs

            check()
            async with state_session(cls, partition="ai-output", write=True) as session:
                result = await method(cls, session, *args, **kwargs)
                await session.commit()
                check()
                if "removed_outputs" in session.info:
                    paths, ids = session.info["removed_outputs"]
                    owner(write=True)
                    for path in paths:
                        checked_payload(path).unlink(missing_ok=True)
                    await sync_delete_docs("tool_output", ids)
                return result
        return invoke
    return decorate
