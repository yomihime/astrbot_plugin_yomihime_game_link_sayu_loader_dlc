"""Bind the pinned memory drawer to the worker's private SQL and FTS transactions."""

import ast

from sayu_build.syntax import definition, prepend


def _detail(fn):
    # Reuse the drawer inside edits, before commit. A rejected relationship
    # must roll back the edit instead of failing after a successful commit.
    block, = (n for n in fn.body if isinstance(n, ast.AsyncWith))
    helper = ast.parse("async def _detail(session, entity_id): pass").body[0]
    helper.body = block.body + fn.body[fn.body.index(block) + 1:]
    block.body[0].value = ast.parse("await _private.entity(session, entity_id)", mode="eval").body
    names, = (n for n in block.body if isinstance(n, ast.Assign) and ast.unparse(n.targets[0]) == "names")
    names.value = ast.parse("await _private.names(session, entity.scope_key, other_ids, edge_rows)", mode="eval").body
    fn.body = fn.body[:1] + ast.parse("""
async with _snapshot() as session:
    return await _detail(session, entity_id)
""").body
    return helper


def _edit(fn, *, patch):
    block, = (n for n in fn.body if isinstance(n, ast.AsyncWith))
    block.items = [ast.withitem(ast.parse("_private.writer()", mode="eval").body, ast.Name("session", ast.Store()))]
    profile = "(name is not None or aliases is not None or promote_pending_alias is not None)" if patch else "False"
    block.body[0].value = ast.parse(
        f"await _private.entity(session, entity_id, write=True, edit_profile={profile})", mode="eval"
    ).body
    # Preserve native validation, normalization, alias handling and edge
    # reassignment. The host's post-commit vector/profile work is unavailable.
    fn.body = fn.body[:fn.body.index(block) + 1]
    commit, = (n for n in ast.walk(block) if isinstance(n, ast.Await) and ast.unparse(n.value) == "session.commit()")
    commit.value = ast.parse("session.flush()", mode="eval").body
    block.body.pop()  # No entity needs to escape the transaction for vector sync.
    if patch:
        fn.body[0].value = ast.Constant("Edit a private SQL entity without a vector index or group profile update.")
        prepend(fn, """
_private.ids(value for value in (name, summary, entity_kind, promote_pending_alias, dismiss_pending_alias)
             if value is not None)
if aliases is not None:
    aliases = _private.ids(aliases)
""")
        block.body.extend(ast.parse("""
payload = await _detail(session, entity.id)
await _private.commit(session)
return True, "ok", payload
""").body)
    else:
        prepend(fn, "_private.ids([new_name, summary, entity_kind])\nedge_ids = _private.ids(edge_ids)")
        selection, = (n for n in block.body if isinstance(n, ast.If) and ast.unparse(n.test) == "not edge_rows")
        i = block.body.index(selection) + 1
        block.body[i:i] = ast.parse("""
if len(edge_rows) != len(selected_ids) or any(
    src.id not in (edge.source_entity_id, edge.target_entity_id) for edge in edge_rows
):
    raise Unsupported("split requires edges belonging to the selected private entity")
""").body
        block.body.extend(ast.parse("""
payload = await _detail(session, created.id)
await _private.commit(session)
return True, "ok", {"new_entity": payload, "moved_edges": len(moved_edges)}
""").body)


def _merge(fn):
    # Keep validation on a read snapshot. The entity and cognition stores
    # have different partition keys and cannot share a commit or rollback.
    block, = (n for n in fn.body if isinstance(n, ast.AsyncWith))
    block.items = [ast.withitem(ast.parse("_snapshot()", mode="eval").body, ast.Name("session", ast.Store()))]
    checks = [n for n in block.body if isinstance(n, ast.If)][:3]
    block.body = ast.parse("""
src = await _private.entity(session, source_entity_id, write=True)
tgt = await _private.entity(session, target_entity_id, write=True)
""").body + checks + ast.parse("""
raise Unsupported("merging entities requires atomic retargeting of the separate cognition index")
""").body
    fn.body = ast.parse("_private.ids([source_entity_id, target_entity_id])").body + [fn.body[2], block]


def _reconcile(fn):
    # Keep the native primary-key cursor. Only the native client=None result
    # is supported here. A scoped DELETE also removes stale index-only rows.
    fn.body[0].value = ast.Constant("Rebuild this conversation's private FTS5 index when no vectors are attached.")
    loop, = (n for n in ast.walk(fn) if isinstance(n, ast.While))
    index, = (n for n in loop.body if isinstance(n, ast.For))
    i = loop.body.index(index)
    loop.body[i:i + 1] = ast.parse("await index_episodes(session, chunk)\nfts_rows += len(chunk)").body
    fn.body[1:-1] = ast.parse("""
_private.exact([scope_key], write=True)
if vectors_only:
    raise Unsupported("vector reconciliation requires an authorized index")
started = _time.perf_counter()
fts_rows = repaired = 0
batch_size = 256
async with _private.writer() as session:
    await _private.reset_fts(session, scope_key)
    last_ep_id = ""
    await _private.commit(session)
""").body
    fn.body[-2].body.insert(-1, loop)


def curation(tree):
    exports = ast.literal_eval(tree.body[-1].value)
    tree.body = ast.parse("""
from __future__ import annotations
import time as _time
import uuid
from datetime import datetime, timezone
from typing import Optional, Sequence, TypedDict
from sqlmodel import col, or_, desc, func, select
from gsuid_core.ai_core.memory.identity import is_valid_avatar_url, batch_lookup_core_users
from gsuid_core.ai_core.memory.database.fts import index_episodes
from gsuid_core.ai_core.memory.database.models import (
    AIMemEdge, AIMemEntity, AIMemThread, AIMemEpisode, mem_episode_entity_mentions,
)
from plugin_ai import curation as _private
from plugin_ai.bulk import snapshot as _snapshot
from port_errors import Unsupported
from . import _check
""").body + [definition(tree, name) for name in (*exports, "_serialize_edge_for_drawer")] + [tree.body[-1]]
    counts = definition(tree, "batch_entity_edge_counts")
    prepend(counts, "entity_ids = _private.ids(entity_ids)")
    block, = (n for n in counts.body if isinstance(n, ast.AsyncWith))
    block.body[:0] = ast.parse("await _private.check_graph(session, ids)").body
    prepend(definition(tree, "resolve_participants_batch"), "groups = _private.participants(groups)")
    prepend(definition(tree, "resolve_thread_participants_batch"), "threads = tuple(threads)")
    tree.body.append(_detail(definition(tree, "load_entity_detail_payload")))
    _edit(definition(tree, "patch_entity_record"), patch=True)
    _edit(definition(tree, "split_entity_records"), patch=False)
    _merge(definition(tree, "merge_entity_records"))
    _reconcile(definition(tree, "reconcile_scope_index_full"))
    for fn in tree.body:
        if isinstance(fn, ast.AsyncFunctionDef) and fn.name in exports:
            # No process-wide maker. The private session checks for an active
            # database on entry, even after an earlier operation succeeded.
            for node in list(fn.body):
                if isinstance(node, ast.If) and ast.unparse(node.test) == "async_maker is None":
                    fn.body.remove(node)
                elif isinstance(node, ast.If) and ast.unparse(node.test).endswith(" or async_maker is None"):
                    node.test = node.test.values[0]
            for item in ast.walk(fn):
                if isinstance(item, ast.withitem) and ast.unparse(item.context_expr) == "async_maker()":
                    item.context_expr = ast.parse("_snapshot()", mode="eval").body
            guard = "_check()\n_private.available()"
            if fn.name in {"patch_entity_record", "split_entity_records", "merge_entity_records"}:
                guard += "\n_private.owner(write=True)"
            prepend(fn, guard)
