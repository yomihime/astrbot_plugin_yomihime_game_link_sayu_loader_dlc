"""Private storage and workspace guards for synchronous Kanban operations."""

from contextvars import ContextVar
from functools import wraps
import hashlib
import json
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace

from plugin_ai.cognition import check_scope
from plugin_ai.store import owner, state_session
from port_errors import Unsupported
from target_transport import current_reply

_profile = ContextVar("private_agent_profile", default=None)


def register_profile(node):
    from gsuid_core.ai_core.agent_node import register_agent_node
    from plugin_ai.catalog import require_management

    require_management()
    token = _profile.set(node)
    try:
        return register_agent_node(node)
    finally:
        _profile.reset(token)


def is_profile(node, plugin):
    return (node is _profile.get() and node.source in ("user", "builtin")
            and (not node.plugin or node.plugin == plugin))


def partition_key():
    current = owner()
    route = current_reply()
    return (current.adapter, current.actor, route.receiver if route else "", route.group if route else "")


def _component(raw):
    if (not isinstance(raw, str) or not raw.strip() or raw in {".", ".."} or raw.endswith((" ", "."))
            or any(c in raw for c in '/\\:\0*?<>|"') or PureWindowsPath(raw).is_reserved()):
        raise Unsupported("invalid private workspace path")
    return raw


def partition_name():
    return hashlib.sha256(json.dumps(partition_key(), separators=(",", ":")).encode()).hexdigest()


def _root():
    from gsuid_core.data_store import AI_CORE_PATH

    directory = AI_CORE_PATH / "artifacts" / partition_name()
    if directory.resolve() != directory.absolute():
        raise Unsupported("linked artifact directory")
    return directory


def workspace(root_id, task_id):
    directory = _root() / _component(root_id) / _component(task_id) / "workspace"
    if directory.resolve() != directory.absolute():
        raise Unsupported("linked task workspace")
    return directory


def checked_payload(path, directory=None):
    """Accept plain files under this partition's task workspaces only."""
    path = Path(path)
    if directory is not None and not path.is_absolute():
        path = directory / path
    base = _root()
    if not path.is_relative_to(base) or (directory is not None and not path.is_relative_to(directory)):
        raise Unsupported("artifact outside the owner's workspace")
    parts = path.relative_to(base).parts
    if len(parts) < 4 or parts[2] != "workspace":
        raise Unsupported("expected a task artifact")
    for part in parts:
        _component(part)
    if path.resolve() != path or (path.exists() and (not path.is_file() or path.stat().st_nlink != 1)):
        raise Unsupported("artifact must be a private regular file")
    return path


async def prepare_workspace(plan):
    from gsuid_core.ai_core.planning.models import AIAgentTask

    current = owner(write=True)
    check_scope(plan.scope_key, plan.owner_user_id)
    from gscore_sdk.runtime.spool import sanitize_plugin_slug
    from gsuid_core.ai_core import skill_files

    # Native worker RPC namespaces ad-hoc IDs by plugin. Both forms are
    # still rooted in the active delivery's private artifact directory.
    direct = "adhoc_" + sanitize_plugin_slug(skill_files.plugin)
    if plan.root_task_id != "adhoc" and not (plan.root_task_id == plan.task_id == direct):
        task = await AIAgentTask.get_by_id(plan.task_id)
        if (not task or task.root_task_id != plan.root_task_id or task.owner_user_id != current.actor
                or task.bot_id != current.adapter):
            raise Unsupported("artifact requires the current task and owner")
    folder = workspace(plan.root_task_id, plan.task_id)
    if plan.artifact_workspace is not None and Path(plan.artifact_workspace) != folder:
        raise Unsupported("external workspaces cannot receive private artifacts")
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def check_routing(owner_user_id, scope_key, bot_id, bot_self_id="", group_id=None):
    current = owner(write=True)
    if current.actor != owner_user_id or current.adapter != bot_id:
        raise Unsupported("task belongs to a different delivery")
    check_scope(scope_key, owner_user_id)
    route = current_reply()
    if (group_id or "") != ((route.group if route else "") or ""):
        raise Unsupported("task belongs to another conversation")
    if route and route.receiver and bot_self_id and route.receiver != bot_self_id:
        raise Unsupported("task belongs to another account")


def check_filters(owner_user_id, scope_key, bot_id, group_id):
    check_scope(scope_key, owner_user_id)
    adapter, _, _, group = partition_key()
    if (bot_id and bot_id != adapter) or (group_id and group_id != group):
        raise Unsupported("task filter is outside this conversation")


async def stored_task(task, *, approval=False):
    """Never apply another partition's detached task to this owner's rows."""
    from gsuid_core.ai_core.planning.models import AIAgentTask
    from plugin_ai.catalog import require_management

    if type(task) is not AIAgentTask:
        raise Unsupported("expected a private task")
    check_routing(task.owner_user_id, task.scope_key, task.bot_id, task.bot_self_id, task.group_id)
    current = await AIAgentTask.get_by_id(task.id)
    if current is None or current.root_task_id != task.root_task_id or current.node_kind != task.node_kind:
        raise Unsupported("task is not in the current conversation")
    if approval and task.status == "waiting_approval":
        require_management()
        if current.status != task.status:
            raise Unsupported("obsolete task approval")
    return current


def check_task_fields(fields, *, snapshot=False):
    if fields.get("not_before"):
        raise Unsupported("scheduled task execution requires a host runner")
    if fields.get("recurring_trigger") or fields.get("recurring_status") == "armed":
        # A managed import can preserve a template's recorded status. It
        # cannot create a schedule, nor may ordinary writes claim to arm it.
        if not snapshot:
            raise Unsupported("recurring task execution requires a host scheduler")
        from plugin_ai.catalog import require_management

        require_management()
    if fields.get("workspace_policy", "artifact_only") != "artifact_only":
        raise Unsupported("unrestricted workspaces are unavailable")


def private_session(partition, check, *, write):
    """Translate native classmethod session injection into owner-bound SQLite."""
    read_only = not write

    def decorate(fn):
        @wraps(fn)
        async def invoke(cls, *args, **kwargs):
            check()
            async with state_session(cls, partition=partition, write=not read_only) as db:
                result = await fn(cls, db, *args, **kwargs)
                if not read_only:
                    await db.commit()
                check()
                return result
        return invoke
    return decorate


def planning_session(*, write=False):
    from gsuid_core.ai_core.planning.models import AIAgentTask

    return state_session(AIAgentTask, partition="ai-planning", write=write)


def budget_fields(cls, counters, check):
    """Keep the manager singleton, but never share live usage, rules or locks."""
    initialize = cls._init

    def current():
        check()
        caller = owner(optional=True)
        key = (caller.adapter, caller.actor) if caller else None
        if key not in counters:
            state = SimpleNamespace()
            initialize(state)
            counters[key] = state
        return counters[key]

    def field(name):
        return property(lambda self: getattr(current(), name), lambda self, v: setattr(current(), name, v))

    for name in ("_rules_cache", "_whitelist_cache", "_cache_ts", "_notify_ts", "_usage", "_loaded", "_persist_lock"):
        setattr(cls, name, field(name))
    cls._init = lambda self: current()
    return cls


def budget_owner(user_id, group_id, bot_id, *, write=False):
    current = owner(write=write)
    route = current_reply()
    if (user_id != current.actor or bot_id != current.adapter
            or (group_id or "") != ((route.group if route else "") or "")):
        raise Unsupported("budget scope does not match the private delivery")
