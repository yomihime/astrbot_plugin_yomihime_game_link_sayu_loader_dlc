"""Pinned lexical recall with scoped memory reads and owner-local SQLite FTS5."""

import ast

from sayu_build.ai import compile_ai, declarations, read_ai
from sayu_build.ai.guards import guarded
from sayu_build.ai.retrieval import DIGESTS as RETRIEVAL_DIGESTS
from sayu_build.ai.retrieval import _BoundCalls
from sayu_build.reference import REFERENCE, verified_source
from sayu_build.syntax import definition, prepend


LEXICAL = "memory/retrieval/lexical.py"
DIGEST = "5d09bfd57233a11d6b13fc4c59d15fee66012cc14e9ada20e13daf01176b4090"
FTS = "memory/database/fts.py"


def _fts():
    # Keep native token expansion and parameterized LIKE. DDL runs on the
    # first authorized owner write, never via a global _FTS_READY flag.
    tree = ast.parse(declarations(read_ai(RETRIEVAL_DIGESTS, FTS), """from __future__ import annotations
import re
from sqlalchemy.exc import DatabaseError
from sqlalchemy.ext.asyncio import AsyncSession
_db_type = "sqlite"
""", """
_CJK_RUN_RE _LEX_TOKEN_RE fts_supported _index_text _fts_query _like_episode_ids
ensure_fts_table index_episode index_episodes delete_episode_ids match_episode_ids
"""))
    for name, call in (
        ("ensure_fts_table", "_private.ensure(session)"),
        ("index_episode", "await _private.index_episodes(session, [episode], replace=True)"),
        ("index_episodes", "await _private.index_episodes(session, episodes, replace=False)"),
        ("delete_episode_ids", "await _private.delete_episode_ids(session, episode_ids)"),
    ):
        definition(tree, name).body = ast.parse(call).body
    definition(tree, "match_episode_ids").body = ast.parse("""
scope_keys = tuple(scope_keys)
_private.require_scopes(scope_keys)
if not scope_keys or not tokens or limit <= 0:
    return []
q = _fts_query(tokens)
if not q:
    return []
for start in range(0, len(scope_keys), 400):
    try:
        found = await _private.match(scope_keys[start:start + 400], q, limit)
    except DatabaseError:
        break
    if found:
        return found
return await _like_episode_ids(scope_keys, tokens, limit)
""").body
    prepend(
        definition(tree, "_like_episode_ids"),
        "scope_keys = tuple(scope_keys)\n_private.require_scopes(scope_keys)",
    )
    return tree


def _lexical():
    tree = ast.parse(verified_source(REFERENCE, "gsuid_core/ai_core/" + LEXICAL, DIGEST))
    expand = definition(tree, "expand_lexical_recall")
    # A direct delivery does not confer a group grant. Only the host could
    # authorize the cross-group watermark and speaker-map expansion.
    cross, = [n for n in expand.body if isinstance(n, ast.If) and ast.unparse(n.test) == "group_id is None and user_id"]
    expand.body.remove(cross)
    prepend(expand, """
if dm_group_scopes:
    raise _Unsupported("cross-group recall requires a host grant")
""")
    for fn in tree.body:
        if not isinstance(fn, ast.AsyncFunctionDef):
            continue
        args = {arg.arg for arg in fn.args.args + fn.args.kwonlyargs}
        if "user_id" in args:
            bot = ", bot_id" if "bot_id" in args else ""
            prepend(fn, f"_private.check_query(user_id, memory_scope_key(user_id, group_id){bot})")
        for name in ("hits", "episodes"):
            if name in args:
                prepend(fn, f"_private.check_seeds({name})")
    # A caller can supply a bare session or episode ID without a scope key.
    # Recheck the looked-up scope before using its session or content.
    topic = definition(tree, "expand_topic_session_turns")
    for attempt in (n for n in ast.walk(topic) if isinstance(n, ast.Try)):
        lookup = ast.unparse(attempt.body[0])
        if "AIMemEpisode.get_one(" in lookup:
            attempt.body.extend(ast.parse("if row is not None: _private.require_scope(row.scope_key)").body)
        elif "AIMemEpisode.get_session(" in lookup:
            attempt.body.extend(ast.parse("_private.require_scopes([r.scope_key for r in rows])").body)
    return tree


def add_lexical_api(files):
    from sayu_build.ai import bulk

    for path, tree in ((FTS, _fts()), (LEXICAL, _lexical()), (bulk.PATH, bulk.bulk_tree())):
        tree.body.extend(ast.parse("from plugin_ai import lexical as _private, retrieval as _local").body)
        body = guarded(ast.unparse(_BoundCalls().visit(tree)).encode(), path)
        files["plugin_ai_resources/" + path] = compile_ai(path, body)
