"""Native SQL preference rules and local timeline tools, without external indexes."""

import ast

from current_reference import COMMIT, REFERENCE
from sayu_build.sign import verified_source


DIGESTS = {
    "memory/__init__.py": "eb26c33ace786def111f95bb8cec2b5da35178c18bede3094c1eb7dd2798b8e0",
    "memory/database/preference.py": "3b936837867b5d75cb62c16edd8ef27676cdd2167c583307f16252f95fbcc511",
    "memory/database/session_split.py": "ac9b84a817807694d0a91a29a98c59af89ca035a7aa030349fab4db09ecedd90",
    "memory/database/clear_ops.py": "670b897ecdebbf378196956bb241698c5219c997ab29c803d7d2f0644a056b9c",
    "buildin_tools/memory_timeline.py": "f7fd8a545b61c2a6509d5900bb6f291e47b2d344ba7c515702448763df1a670c",
    "buildin_tools/life_journal.py": "3d34557b329ef77ed93bbebe71732d5473f3e10db2428b83370ef31da0bb6f21",
    "turn_pipeline.py": "261ab3ecab04efaff282a6ee54117f37e981b79cd2695f8bc557539110d20b1a",
}


def source(name):
    return verified_source(REFERENCE, "gsuid_core/ai_core/" + name, DIGESTS[name], commit=COMMIT)


def _method(tree, name):
    return next(node for node in ast.walk(tree) if getattr(node, "name", "") == name)


def episode_write(method):
    # Keep the native cursor lookup, timestamp ordering and session split
    # and FTS updates in one private transaction. No external vector writes.
    block, = [n for n in method.body if isinstance(n, ast.AsyncWith)]
    block.items = ast.parse("async with _session(write=True) as session: pass").body[0].items
    block.body[:0] = ast.parse("from .fts import index_episode, index_episodes").body
    tail = method.body.index(block) + 1
    if method.name == "create_episode":
        method.body[tail:] = [method.body[-1]]
    else:
        # Preserve chunk accounting, including range() errors after commit.
        vector_import, initial, chunks, result = method.body[tail:]
        assert vector_import.module == "gsuid_core.ai_core.memory.vector.ops"
        assert "upsert_episode_vectors_batch" in ast.unparse(chunks.body[-2])
        chunks.body = [chunks.body[0], chunks.body[-1]]
        method.body[tail:] = [initial, chunks, result]
    method.body[:0] = ast.parse("_check_active()\n_require_scope(scope_key)").body


def _preferences(tree):
    tree.body = [n for n in tree.body if getattr(n, "module", "") != "gsuid_core.utils.database.write_gate"]
    tree.body[:0] = ast.parse("""
from .models import _MemoryBase
from plugin_ai.timeline import require_scope as _scope, require_scopes as _scopes
""").body
    model = _method(tree, "AIMemPreference")
    model.bases = [ast.Name("_MemoryBase", ast.Load())]
    for node in model.body:
        if not isinstance(node, ast.AsyncFunctionDef):
            continue
        # The existing session decorator holds the write gate.
        for item in tuple(node.body):
            if isinstance(item, ast.AsyncWith) and ast.unparse(item.items[0].context_expr) == "sqlite_write_gate":
                index = node.body.index(item)
                node.body[index:index + 1] = item.body
        if node.name == "cleanup_polluted_scopes_in_session":
            node.body = ast.parse("raise _Unsupported('cross-database maintenance requires the host')").body
        if node.name == "_upsert_db":
            node.body[:0] = ast.parse("_scope(scope_key, user_id)").body
        if node.name in ("delete_by_scope_keys", "get_active", "count_active"):
            node.body[:0] = ast.parse("_scopes(scope_keys)").body
        node.body[:0] = ast.parse("_check_active()").body


def _clear(tree):
    tree.body[0] = ast.Expr(ast.Constant("Exact-scope deletion in the private SQL store. No external indexes."))
    tree.body = [n for n in tree.body if getattr(n, "name", "") != "_delete_qdrant_by_scope_keys"
                 and getattr(n, "module", "") != "gsuid_core.utils.database"]
    tree.body.extend(ast.parse("""
from plugin_ai.identity import identity_session as _session
from plugin_ai.timeline import require_scope as _scope, require_scopes as _scopes, group_keys as _group_keys
""").body)
    for fn in (n for n in tree.body if getattr(n, "name", "").startswith("clear_")):
        attempt, = [n for n in fn.body if isinstance(n, ast.Try)]
        attempt.handlers.insert(0, ast.ExceptHandler(ast.Name("_Unsupported", ast.Load()), None, [ast.Raise()]))
        if fn.name == "clear_user_global_memories":
            continue
        attempt.body = [n for n in attempt.body if not (isinstance(n, ast.Expr)
                        and "_delete_qdrant_by_scope_keys" in ast.unparse(n))]
        block, = [n for n in attempt.body if isinstance(n, ast.AsyncWith)]
        block.items[0].context_expr = ast.parse("_session(write=not dry_run)", mode="eval").body
        if fn.name == "clear_group_memories":
            check = "all_scope_keys = _group_keys(group_id, all_scope_keys)"
            index = next(i for i, n in enumerate(block.body) if isinstance(n, ast.If)
                         and ast.unparse(n.test) == "not all_scope_keys")
        else:
            fn.body.insert(fn.body.index(attempt), ast.parse("""
if scope_pattern and not scope_key and not dry_run:
    raise _Unsupported("deletion requires an exact memory scope")
""").body[0])
            check = "_scopes(scope_keys)"
            index = 1
        block.body[index:index] = ast.parse(check).body


def _tools(tree):
    tree.body = [n for n in tree.body if getattr(n, "module", "") != "pydantic_ai"]
    index = next(i for i, n in enumerate(tree.body) if getattr(n, "module", "") == "__future__") + 1
    tree.body[index:index] = ast.parse("""
from plugin_ai.cognition import check_context as _check_context
try:
    from pydantic_ai import RunContext
except ModuleNotFoundError as exc:
    if exc.name != "pydantic_ai":
        raise
""").body
    for n in tree.body:
        if not isinstance(n, ast.AsyncFunctionDef):
            continue
        n.body[1:1] = ast.parse("_check_context(ctx)").body
        for item in n.body:
            if isinstance(item, ast.ImportFrom) and item.module == "gsuid_core.pool":
                item.module = "gsuid_core.ai_core.journal.storage"
        for item in ast.walk(n):
            if isinstance(item, ast.ImportFrom) and item.module == "gsuid_core.ai_core.memory.privacy":
                if any(x.name == "resolve_user_group_scopes" for x in item.names):
                    item.names = [x for x in item.names if x.name != "resolve_user_group_scopes"]
                    n.body.insert(2, ast.parse("from plugin_ai.cognition import resolve_user_group_scopes").body[0])


def add_timeline_api(files, declarations, guarded):
    for name in DIGESTS:
        tree = ast.parse(source(name))
        if name == "memory/database/preference.py":
            _preferences(tree)
        elif name == "memory/database/clear_ops.py":
            _clear(tree)
        elif name == "turn_pipeline.py":
            tree = ast.parse(declarations(source(name), """from __future__ import annotations
import re
from datetime import datetime, timezone
from typing import Mapping
""", "_CLOCK_AT_RE parse_clock_at turn_clock_naive_utc"))
        elif name.startswith("buildin_tools/"):
            _tools(tree)
        elif name == "memory/__init__.py":
            target = "plugin_ai_resources/memory/__init__.py"
            public = next(n for n in tree.body if isinstance(n, ast.Assign) and ast.unparse(n.targets[0]) == "__all__")
            files[target] += ast.unparse(public).encode() + b"""
from .. import check_active as _check_timeline
def __getattr__(name):
    if name not in ("clear_memories_for_scope_async", "clear_group_memories", "clear_user_global_memories"):
        raise AttributeError(name)
    _check_timeline()
    from .database import clear_ops
    return getattr(clear_ops, name)
"""
            continue
        code = guarded(ast.unparse(tree), name)
        compile(code, name, "exec")
        notice = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt.\n"
        files["plugin_ai_resources/" + name] = notice.encode() + code
