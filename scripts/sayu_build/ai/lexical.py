"""Pinned lexical recall with scoped memory reads and owner-local SQLite FTS5."""

import ast

from current_reference import COMMIT, REFERENCE
from sayu_build.ai.retrieval import _BoundCalls, _get, _prepend, _source
from sayu_build.sign import verified_source


LEXICAL = "memory/retrieval/lexical.py"
DIGEST = "5d09bfd57233a11d6b13fc4c59d15fee66012cc14e9ada20e13daf01176b4090"
FTS = "memory/database/fts.py"


def _fts(declarations):
    # Keep native token expansion and parameterized LIKE. DDL runs on the
    # first authorized owner write, never via a global _FTS_READY flag.
    tree = ast.parse(declarations(_source(FTS), """from __future__ import annotations
import re
from sqlalchemy.exc import DatabaseError
from sqlalchemy.ext.asyncio import AsyncSession
_db_type = "sqlite"
""", """
_CJK_RUN_RE _LEX_TOKEN_RE fts_supported _index_text _fts_query _like_episode_ids
ensure_fts_table index_episode index_episodes delete_episode_ids match_episode_ids
"""))
    _get(tree, "ensure_fts_table").body = ast.parse("_private.ensure(session)").body
    _get(tree, "index_episode").body = ast.parse("await _private.index_episodes(session, [episode], replace=True)").body
    _get(tree, "index_episodes").body = ast.parse("await _private.index_episodes(session, episodes, replace=False)").body
    _get(tree, "delete_episode_ids").body = ast.parse("await _private.delete_episode_ids(session, episode_ids)").body
    _get(tree, "match_episode_ids").body = ast.parse("""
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
    _prepend(_get(tree, "_like_episode_ids"), "scope_keys = tuple(scope_keys)\n_private.require_scopes(scope_keys)")
    return tree


def _lexical():
    tree = ast.parse(verified_source(REFERENCE, "gsuid_core/ai_core/" + LEXICAL, DIGEST, commit=COMMIT))
    expand = _get(tree, "expand_lexical_recall")
    # A direct delivery does not confer a group grant. Only the host could
    # authorize the cross-group watermark and speaker-map expansion.
    cross, = [n for n in expand.body if isinstance(n, ast.If) and ast.unparse(n.test) == "group_id is None and user_id"]
    expand.body.remove(cross)
    _prepend(expand, """
if dm_group_scopes:
    raise _Unsupported("cross-group recall requires a host grant")
""")
    for fn in tree.body:
        if not isinstance(fn, ast.AsyncFunctionDef):
            continue
        args = {arg.arg for arg in fn.args.args + fn.args.kwonlyargs}
        if "user_id" in args:
            bot = ", bot_id" if "bot_id" in args else ""
            _prepend(fn, f"_private.check_query(user_id, memory_scope_key(user_id, group_id){bot})")
        for name in ("hits", "episodes"):
            if name in args:
                _prepend(fn, f"_private.check_seeds({name})")
    # A caller can supply a bare session or episode ID without a scope key.
    # Recheck the looked-up scope before using its session or content.
    topic = _get(tree, "expand_topic_session_turns")
    for attempt in (n for n in ast.walk(topic) if isinstance(n, ast.Try)):
        lookup = ast.unparse(attempt.body[0])
        if "AIMemEpisode.get_one(" in lookup:
            attempt.body.extend(ast.parse("if row is not None: _private.require_scope(row.scope_key)").body)
        elif "AIMemEpisode.get_session(" in lookup:
            attempt.body.extend(ast.parse("_private.require_scopes([r.scope_key for r in rows])").body)
    return tree


def add_lexical_api(files, declarations, guarded):
    from sayu_build.ai import bulk

    for path, tree in ((FTS, _fts(declarations)), (LEXICAL, _lexical()), (bulk.PATH, bulk.bulk_tree())):
        tree.body.extend(ast.parse("from plugin_ai import lexical as _private, retrieval as _local").body)
        body = guarded(ast.unparse(_BoundCalls().visit(tree)).encode(), path)
        compile(body, path, "exec")
        notice = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt.\n"
        files["plugin_ai_resources/" + path] = notice.encode() + body
