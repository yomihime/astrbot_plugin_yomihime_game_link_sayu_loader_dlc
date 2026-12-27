"""Authorize meme metadata only. A stored path or URL conveys no file or transport grant."""

from contextlib import asynccontextmanager
from functools import wraps
from inspect import signature

from plugin_ai.cognition import check_scope
from plugin_ai.store import owner, state_session
from plugin_settings import _check_write
from port_errors import Unsupported


def installed():
    from gsuid_core import utils

    return hasattr(getattr(utils, "database", None), "base_models")


@asynccontextmanager
async def transaction(model, *, write):
    from gsuid_core.ai_core import check_active

    # The partition authorizes entry. Recheck before committing changes
    # made across awaits, even when the owner task has not yet exited.
    async with state_session(model, partition="ai-persona", write=write) as session:
        async with session.begin():
            yield session
            check_active()
            if write:
                _check_write()


def private_session(check, model, *, read_only):
    """Resolve the registered table after class creation, including PackStore's anchor."""
    def decorate(fn):
        spec = signature(fn)

        @wraps(fn)
        async def invoke(cls, *args, **kwargs):
            spec.bind(cls, None, *args, **kwargs)
            check()
            async with transaction(model(), write=not read_only) as session:
                return await fn(cls, session, *args, **kwargs)

        return invoke
    return decorate


def check_knowledge(bot_id, scope_key):
    if (type(bot_id) is not str or bot_id != owner().adapter
            or not isinstance(scope_key, str) or scope_key.startswith("self:")):
        raise Unsupported("meme dictionary belongs to another adapter or scope")
    check_scope(scope_key)


def checked_fields(values):
    from gsuid_core.ai_core.meme.models import AiMemeRecord

    values = dict(values)
    if values.keys() - AiMemeRecord.model_fields.keys():
        raise Unsupported("expected meme record fields")
    actor = values.get("source_user")
    if actor is not None and (type(actor) is not str or actor not in ("", owner().actor)):
        raise Unsupported("meme record belongs to another user")
    return values


def check_record(record):
    from sqlalchemy import inspect
    from gsuid_core.ai_core.meme.models import AiMemeRecord

    if type(record) is not AiMemeRecord or not inspect(record).transient:
        raise Unsupported("expected a new private meme record")
    checked_fields({"source_user": record.source_user})
