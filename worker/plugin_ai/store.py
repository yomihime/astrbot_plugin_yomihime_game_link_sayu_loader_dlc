"""Owner checks for the AI data models, independent of any AI executor."""

import asyncio
from contextlib import asynccontextmanager
import sys
from types import SimpleNamespace

from port_errors import Unsupported


_MODELS = {
    "ai-approval": ("approval", {"AIApprovalRequest"}),
    "ai-command": ("command_exec", {"AICommandAudit"}),
    "ai-mcp": ("mcp", {"MCPUserCredential"}),
    "ai-output": ("planning", {"AIToolOutputRecord"}),
    "ai-cognition": ("cognition", {"AICogNode", "AICogEdge", "AICogAttachment"}),
    "ai-identity": ("memory.database", {
        "AIMemEntity", "AIMemThread", "AIMemEpisode", "AIMemEdge", "_EntityMention", "AIMemPreference",
    }),
    "ai-persona": ("meme", {
        "AiMemePack", "AiPersonaMemeBind", "AiMemePackItem", "AiMemePackMigration", "AiMemeKnowledge",
        "AiMemeRecord",
    }),
    "ai-activity": ("database", {"AIAutonomyActivity"}),
    "ai-knowledge": ("database", {"AIKnowledgeChunk"}),
    "ai-outbound": ("database", {"OutboundAudit", "DeliveryLedger"}),
    "ai-relationship": ("database", {"UserFavorability"}),
    "ai-planning": ("planning", {"AIAgentTask", "AIAgentTaskLog", "AIAgentArtifact"}),
    "ai-budget": ("budget", {"AIBudgetRule", "AIBudgetWhitelist", "AIBudgetUsageRecord"}),
    "ai-state": ("state_store", {"AIPersistentState"}),
    "ai-task": ("scheduled_task", {"AIScheduledTask"}),
    "ai-statistics": ("statistics", {
        "AIDailyStatistics", "AIHeartbeatMetrics", "AITokenUsageByType", "AIHourlyPerformance",
        "AIRAGMissStatistics", "AITokenUsageByModel", "AIRAGDocumentStatistics", "AIGroupUserActivityStats",
    }),
}


def register_models(partition, *models):
    """Record declarations on the current generation without opening any store."""
    from gsuid_core import ai_core

    ai_core.check_active()
    package, expected = _MODELS[partition]
    module = {"ai-mcp": "credential_store", "ai-outbound": "outbound",
              "ai-output": "tool_output_store"}.get(partition, "models")
    if {m.__name__ for m in models} != expected:
        raise Unsupported("unexpected AI database model")
    for model in models:
        location = "preference" if model.__name__ == "AIMemPreference" else module
        source = sys.modules[f"gsuid_core.ai_core.{package}.{location}"]
        if model.__module__ != source.__name__ or getattr(source, model.__name__) is not model:
            raise Unsupported("unexpected AI database model")
    registry = vars(ai_core).setdefault("_private_models", {})
    if registry.setdefault(partition, frozenset(models)) != frozenset(models):
        raise Unsupported("duplicate AI model registration")


def partition_for(runtime, model):
    from gsuid_core import ai_core
    import plugin_orm as orm

    ai_core.check_active()
    if runtime is not orm._runtime:
        raise Unsupported("AI models require the active private database")
    for partition, models in vars(ai_core).get("_private_models", {}).items():
        if model in models:
            runtime.partition_models[partition] = models
            return partition
    raise Unsupported("inactive AI database model")


def has_task_owner():
    """A private invocation can own state without having a chat reply route."""
    from plugin_bindings import _current

    current = _current.get()
    return bool(current and current.active and current.task is asyncio.current_task())


def owner(*, write=False, optional=False):
    from plugin_bindings import _current

    current = _current.get()
    if optional and current is None:
        return None
    if (not current or not current.active or not current.task or current.task is not asyncio.current_task()
            or current.subscription_target is not None or not current.actor or not current.adapter
            or not current.uid_read or (write and not can_write(current))):
        raise Unsupported("AI storage requires a private owner on the calling task")
    return current


def binding_tables():
    from gsuid_core.utils.database.models import GsBind
    from plugin_orm import _runtime

    if _runtime is None or not _runtime.live():
        raise Unsupported("binding lookup requires a live plugin database")
    return {GsBind, *_runtime.bindings}


def check_binding_query(user_id, bot_id, model=None):
    current = owner()
    if user_id != current.actor or (bot_id and bot_id != current.adapter):
        raise Unsupported("binding lookup requires the current user and adapter")
    if model is not None and model not in binding_tables():
        raise Unsupported("binding table belongs to another generation or plugin")


def can_write(current):
    # Real private owner commands carry the same local storage grant used
    # for statistics. Never infer it from an event or account identity.
    return current.writable or current.preferences


def partition_owner(runtime, partition, read_only):
    from gsuid_core import ai_core
    import plugin_orm as orm

    ai_core.check_active()
    current = owner(write=not read_only)
    if partition == "ai-persona" and not read_only:
        from plugin_settings import _check_write

        _check_write()
    if partition == "ai-mcp" and not current.mcp_credentials:
        raise Unsupported("MCP bindings require the private account operation")
    models = vars(ai_core).get("_private_models", {}).get(partition)
    if (runtime is not orm._runtime or not runtime.live() or not models
            or runtime.partition_models.get(partition) is not models or not runtime.root.is_dir()):
        raise Unsupported("AI storage requires an initialized private database")
    # A late plugin import can come after lifecycle migrations. Like the
    # startup path, create only an empty template, never another owner's data.
    templates = vars(runtime).setdefault("_ai_templates", set())
    if partition not in templates or not runtime.path(f"{partition}-empty.sqlite3").exists():
        runtime.publish_partition_schema(partition)
        templates.add(partition)
    if partition in ("ai-planning", "ai-output", "ai-knowledge", "ai-cognition"):
        from plugin_ai.planning import partition_key

        return partition_key(), current
    if partition == "ai-mcp" and not read_only:
        from plugin_ai.credentials import require_mutation

        require_mutation(current)
    return (current.adapter, current.actor), current


def upgrade_private_tables(access):
    """At the first authorized write, add missing tables to this owner only.

    Run inside the worker's existing writer gate. No arbitrary migrations,
    DDL on a live session, copies of user rows or scans of other owners.
    """
    from contextlib import closing
    import sqlite3

    access.check()
    runtime, partition = access.root, access.partition
    if not access.writable or runtime.writer_task is not asyncio.current_task() or partition not in _MODELS:
        raise Unsupported("private schema upgrade requires its active writer")
    prepared = vars(runtime).setdefault("_ai_prepared", set())
    if access.path in prepared:
        return
    key, grant = partition_owner(runtime, partition, False)
    path = runtime.partition_path(partition, key)
    if path != access.path or access.origin is not grant:
        raise Unsupported("private schema belongs to another owner")
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=0)) as db, db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN IMMEDIATE")
        existing = {name for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        runtime.create_partition_tables(db, partition, existing)
        if partition == "ai-identity":
            from plugin_ai.lexical import prepare_index

            prepare_index(db, access)
    prepared.add(path)


@asynccontextmanager
async def state_session(model, *, partition="ai-state", write=False, expire=False):
    """Use the existing worker write gate and authorizer exactly once."""
    from sqlalchemy.ext.asyncio import AsyncSession
    import plugin_orm as orm

    current = owner(write=write)
    runtime = orm._runtime
    if runtime is None or orm._bound.get() is not None:
        raise Unsupported("state storage requires its own private transaction")
    access = runtime.access(not (write or (expire and can_write(current))), model)
    if partition not in _MODELS or access.partition != partition:
        raise Unsupported("expected a matching private AI table")
    async with runtime.connection_engine(access) as db, AsyncSession(
        db, expire_on_commit=False, close_resets_only=False,
    ) as session:
        if partition == "ai-identity":
            from plugin_ai.lexical import bind_index

            with bind_index(session, access):
                yield session
        else:
            yield session
        access.check()


def check_tool_context(ctx, *, write):
    current = owner(write=write)
    event = ctx.deps.ev
    if event is not None and (
        event.user_id != current.actor or event.bot_id != current.adapter
    ):
        raise Unsupported("state tool event belongs to another user or adapter")


def scoped_statistics(cls):
    """Keep singleton API identity while resolving the counter set at call time."""
    from gsuid_core import ai_core

    check_active = ai_core.check_active
    counters = {}
    initialize = cls.__init__

    def retire():
        if not ai_core.retired:
            raise Unsupported("only a retired generation can release statistics")
        counters.clear()

    # The generation shutdown hook can clear retained aliases without
    # exposing other owners' live counters as a module-level dictionary.
    sys.modules[cls.__module__]._private_counters = SimpleNamespace(clear=retire)

    def current():
        check_active()
        caller = owner(optional=True)
        # Non-persistent counters (e.g. memory observation before login)
        # must never be merged into a later owner's persistent aggregates.
        key = None if caller is None else (caller.adapter, caller.actor, can_write(caller))
        if key not in counters:
            state = SimpleNamespace(_initialized=False)
            initialize(state)
            counters[key] = state
        return counters[key]

    def field(name):
        return property(lambda self: getattr(current(), name), lambda self, v: setattr(current(), name, v))

    def init(self):
        check_active()
        self._initialized = True

    cls.__init__ = init
    for name in ("_bot_state", "_today", "_rag", "_loaded", "_persist_lock",
                 "_persist_lock_loop", "_hourly_perf"):
        setattr(cls, name, field(name))
    return cls
