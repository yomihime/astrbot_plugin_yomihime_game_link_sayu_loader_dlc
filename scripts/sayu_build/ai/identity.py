"""Pinned identity algorithms, with worker-private memory tables and no external indexes."""

import ast

from current_reference import COMMIT, REFERENCE
from sayu_build.sign import verified_source


DIGESTS = {
    "memory/database/models.py": "5e1948c40903e77d91a113391671a5fb7e24279ec8492d61b81f850b7e7d49cd",
    "memory/database/__init__.py": "37a254dd95c35935b5d9e32b3c0933b5ffac61f22dabcd257dffd8e4b386d706",
    "memory/group_profile.py": "2b02c105eb1b432942c2b126a995dd9afd62a101e5bc0dc4e5f4399778a060be",
    "memory/identity.py": "478a8692643866d70bb32f5179a58e9faee35d92830cd2383f65643852357299",
    "mention_resolver.py": "61a7daee3ae396d9b96680c47498dd0a9cc6aaf89249736cffdbef12ff0f26be",
    "buildin_tools/identity_tools.py": "d43fe3678cd81e136ef30fce01059df51613fc53e9a70f5126f76c000cb85c10",
    "buildin_tools/favorability_manager.py": "24b830d882f70746a8dca2d98e8172c9d9dbb4667bd6752c0c39e29057201a3f",
}


def source(name):
    return verified_source(REFERENCE, "gsuid_core/ai_core/" + name, DIGESTS[name], commit=COMMIT)


def _database(tree):
    from sayu_build.ai.memory_writes import episode_thread, prepare
    from sayu_build.ai.timeline import episode_write

    # Keep the native read methods, SQL joins, relationships and JSON codecs.
    # Synchronous owner operations share SQL and FTS. No background jobs.
    for node in tuple(tree.body):
        if isinstance(node, ast.ImportFrom) and node.module.startswith(("gsuid_core.ai_core.memory.",
                                                                        "gsuid_core.utils.database.")):
            tree.body.remove(node)
        elif isinstance(node, ast.ClassDef) and node.name.startswith("AIMem"):
            for method in tuple(node.body):
                if not isinstance(method, ast.AsyncFunctionDef):
                    continue
                if method.name == "_query_group_openers" or prepare(method):
                    continue
                if method.name in ("create_episode", "create_episodes_bulk"):
                    episode_write(method)
                    episode_thread(method)
                    continue
                node.body.remove(method)
    index = next(i for i, node in enumerate(tree.body) if isinstance(node, ast.FunctionDef))
    # The native join table also refers to SQLModel.metadata. Give all six
    # tables one private registry so they cannot leak into plugin migrations.
    tree.body[index:index] = ast.parse("""
from sqlalchemy.orm import registry as _registry
from gsuid_core.utils.database.base_models import with_read_session
from gsuid_core.ai_core import check_active as _check_active
from plugin_ai import memory_writes as _writes
from plugin_ai.identity import identity_session as _session
from plugin_ai.timeline import require_scope as _require_scope
from .session_split import SessionCursor, continue_session
_db_type = "sqlite"
class _MemoryBase(SQLModel, registry=_registry()):
    pass
""").body
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name.startswith("AIMem"):
            node.bases = [ast.Name("_MemoryBase", ast.Load())]
        elif isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "mem_episode_entity_mentions":
            node.value.args[1] = ast.parse("_MemoryBase.metadata", mode="eval").body
    tree.body.extend(ast.parse("""
class _EntityMention:
    __table__ = mem_episode_entity_mentions
    __tablename__ = __table__.name
""").body)


class _PrivateQueries(ast.NodeTransformer):
    """Bind entity SQL and CoreUser SQL to their distinct private databases."""

    def visit_AsyncFunctionDef(self, node):
        # A CoreUser query may construct its statement before entering the
        # session. The four pinned profile queries all use their own maker.
        if node.name not in ("lookup_core_user_profile", "batch_lookup_core_users",
                             "list_group_member_roster", "_get_group_members"):
            for part in ast.walk(node):
                if isinstance(part, ast.AsyncWith) and any(
                    ast.unparse(i.context_expr) == "async_maker()" for i in part.items
                ):
                    call = ast.parse(f"_session(write={len(part.items) == 2})", mode="eval").body
                    part.items = [ast.withitem(call, ast.Name("session", ast.Store()))]
        return self.generic_visit(node)

    def visit_Call(self, node):
        self.generic_visit(node)
        if (getattr(node.func, "id", "") == "select"
                and any(isinstance(n, ast.Name) and n.id == "CoreUser" for n in ast.walk(node))):
            node.func = ast.Name("_users", ast.Load())
        return node

    def visit_Try(self, node):
        self.generic_visit(node)
        if any(getattr(h.type, "id", "") == "Exception" for h in node.handlers):
            node.handlers.insert(0, ast.ExceptHandler(ast.Name("_Unsupported", ast.Load()), None, [ast.Raise()]))
        return node


def _private_queries(tree, name):
    if name == "memory/identity.py":
        for node in tree.body:
            if not isinstance(node, ast.AsyncFunctionDef):
                continue
            if node.name == "ensure_speaker_entity":
                node.body[1:1] = ast.parse("""
if sync_vector:
    raise _Unsupported("entity vector synchronization requires an authorized index")
""").body
                node.body = [n for n in node.body if not (
                    isinstance(n, ast.If) and ast.unparse(n.test).startswith("sync_vector and")
                )]
            if node.name == "record_entity_alias":
                node.body[1:1] = ast.parse("""
if caller_pm == 0:
    raise _Unsupported("an identity record cannot confer master privileges")
""").body
                promoted, = [n for n in node.body if isinstance(n, ast.If)
                             and ast.unparse(n.test) == "outcome == 'promoted'"]
                # The disabled vector index receives no data. Preserve the
                # independent profile write following the SQL commit.
                promoted.body = [n for n in promoted.body if isinstance(n, ast.If)]
            if node.name == "remove_entity_alias":
                node.body = [n for n in node.body if not (
                    isinstance(n, ast.If) and getattr(n.test, "id", "") == "vector_updates"
                )]
    elif name == "mention_resolver.py":
        tree.body = [node for node in tree.body if not (
            isinstance(node, ast.AnnAssign) and getattr(node.target, "id", "") == "_GROUP_MEMBERS_CACHE"
        )]
        for node in tree.body:
            if getattr(node, "name", "") in ("invalidate_group_members_cache", "_get_group_members"):
                node.body[1:1] = ast.parse("_GROUP_MEMBERS_CACHE = _members_cache()").body
    _PrivateQueries().visit(tree)
    tree.body.extend(ast.parse("""
from plugin_ai.identity import identity_session as _session, private_users as _users, members_cache as _members_cache
""").body)


def _tools(tree, name):
    tree.body = [n for n in tree.body if getattr(n, "module", "") != "pydantic_ai"]
    tree.body[1:1] = ast.parse("""
from __future__ import annotations
from plugin_ai.identity import group_delivery as _group_delivery
try:
    from pydantic_ai import RunContext
except ModuleNotFoundError as exc:
    if exc.name != "pydantic_ai":
        raise
""").body
    for node in tree.body:
        if not isinstance(node, ast.AsyncFunctionDef):
            continue
        if name.endswith("favorability_manager.py"):
            # The native dispatcher checks this predicate. A direct Python
            # call cannot skip it or invoke the host relationship engine.
            end = next(i for i, n in enumerate(node.body) if isinstance(n, ast.Assign)
                       and getattr(n.targets[0], "id", "") == "bot_id")
            node.body[end:] = ast.parse("""
allowed, reason = _set_favor_master_only(ev)
if not allowed:
    return reason
raise _Unsupported("favorability administration requires a host master grant")
""").body
            continue
        if node.name == "remember_user_alias":
            start = next(i for i, n in enumerate(node.body) if isinstance(n, ast.If)
                         and ast.unparse(n.test).startswith("caller_pm >"))
            # Run the native compensating deletes/restores first. Never turn a
            # rejected entity write into a normal tool reply or leave a partial alias.
            attempt, = [n for n in node.body if isinstance(n, ast.Try)]
            attempt.handlers[0].body[-2:-2] = ast.parse("if isinstance(e, _Unsupported): raise").body
        else:
            start = next(i for i, n in enumerate(node.body) if isinstance(n, ast.Assign)
                         and isinstance(n.value, ast.Await))
        node.body[start:start] = ast.parse(f"_group_delivery(ctx, write={node.name != 'list_group_members'})").body


def add_identity_api(files, guarded):
    for name in DIGESTS:
        tree = ast.parse(source(name))
        if name == "memory/database/models.py":
            _database(tree)
        elif name == "memory/database/__init__.py":
            tree.body.extend(ast.parse("""
from .models import _EntityMention
from plugin_ai.store import register_models as _register
_register("ai-identity", AIMemEntity, AIMemThread, AIMemEpisode, AIMemEdge, _EntityMention, AIMemPreference)
""").body)
        elif name.startswith("buildin_tools/"):
            _tools(tree, name)
        else:
            _private_queries(tree, name)
        code = ast.unparse(tree).encode()
        if not name.startswith("memory/database/"):
            code = guarded(code, name)
        compile(code, name, "exec")
        target = "plugin_ai_resources/" + name
        files[target.rpartition("/")[0] + "/"] = b""
        notice = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt.\n"
        files[target] = notice.encode() + code
