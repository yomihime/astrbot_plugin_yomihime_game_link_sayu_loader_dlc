"""Adapt pinned bulk memory cursors and deletion to owner-bound partitions."""

import ast

from current_reference import COMMIT, REFERENCE
from sayu_build.ai.retrieval import _get, _prepend
from sayu_build.sign import verified_source


PATH = "memory/database/bulk_ops.py"
DIGEST = "b4d8bceab97a3fb16a6c8b36c72e282a6aa2a87206eaf771605a044fd0b67660"


def _delete(tree):
    # Move the pinned ID selection into its corresponding writer transaction.
    # No ID selected outside the writer gate can be reused for a later delete.
    lookup = _get(tree, "_next_ids")
    tree.body.remove(lookup)
    deletion = _get(tree, "_delete_id_chunk")
    fn = ast.parse("""
async def _delete_chunk(model, scope_chunk, grant):
    _check_active()
    _bulk.model_allowed(model)
    scope_chunk = _bulk.exact(scope_chunk, write=True, grant=grant)
    async with _bulk.identity_session(write=True) as session:
        if model is AIMemPreference:
            await _bulk.check_preferences(session, scope_chunk)
""").body[0]
    body = fn.body[-1].body
    query, result = lookup.body[0].body
    body.extend([query, ast.copy_location(ast.Assign([ast.Name("ids", ast.Store())], result.value), result)])
    body.extend(ast.parse("""
if not ids:
    return 0
if model is AIMemEpisode or model is AIMemEntity:
    await _bulk.check_mentions(session, keys=scope_chunk, ids=ids, model=model)
""").body)
    body.extend(deletion.body[0].body)
    body.extend(ast.parse("return len(ids)").body)
    tree.body[tree.body.index(deletion)] = fn
    delete = _get(tree, "delete_by_scope_keys")
    delete.body[0] = ast.Expr(ast.Constant("Delete private SQL, mentions and FTS rows in committed chunks."))
    _prepend(delete, """
grant = _bulk.delivery(write=True)
scope_keys = _bulk.exact(scope_keys, write=True)
if not callable(on_progress):
    raise TypeError("on_progress")
await _bulk.preflight(scope_keys, include_preferences)
""")
    chunks, = [n for n in delete.body if isinstance(n, ast.For)]
    chunks.body = ast.parse("""
for model in order:
    while True:
        count = await _delete_chunk(model, chunk, grant)
        if not count:
            break
        counts[_count_key(model)] += count
        on_progress(count)
""").body


def bulk_tree():
    tree = ast.parse(verified_source(REFERENCE, "gsuid_core/ai_core/" + PATH, DIGEST, commit=COMMIT))
    tree.body = [n for n in tree.body if getattr(n, "module", "") not in {
        "gsuid_core.utils.database", "gsuid_core.utils.database.write_gate", "gsuid_core.ai_core.cognition.nodes",
        "gsuid_core.ai_core.memory.vector.ops",
    }]
    tree.body.extend(ast.parse("""
from plugin_ai import bulk as _bulk
from gsuid_core.ai_core.memory.vector.ops import build_enriched_edge_payloads_for_rows
""").body)
    for name in ("count_shared_preferences", "delete_shared_preferences", "insert_rows", "insert_mentions",
                 "delete_vectors_by_scope_keys", "iter_shared_preferences"):
        fn = _get(tree, name)
        fn.body = ast.parse("raise _Unsupported('global reset, import and vector maintenance require the host')").body
        if name == "iter_shared_preferences":
            fn.body.extend(ast.parse("yield []").body)  # Keep the async-generator interface.
    _get(tree, "list_scope_keys").body = ast.parse("""
keys = _bulk.prefixes(prefixes)
found = set(await _bulk.cognition(keys))
async with _bulk.snapshot() as session:
    if include_preferences:
        await _bulk.check_preferences(session, keys)
    for model in MEMORY_MODELS if include_preferences else GRAPH_MODELS:
        stmt = select(col(model.scope_key)).where(col(model.scope_key).in_(keys)).distinct()
        found.update((await session.execute(stmt)).scalars())
return sorted(found)
""").body
    counts = _get(tree, "count_by_scope_keys")
    _prepend(counts, "scope_keys = _bulk.exact(scope_keys)")
    loop = next(n for n in ast.walk(counts) if isinstance(n, ast.For) and ast.unparse(n.target) == "chunk")
    loop.body[:0] = ast.parse("if include_preferences: await _bulk.check_preferences(session, chunk)").body
    counts.body[-2:-1] = ast.parse("""
for chunk in _chunks(scope_keys, _SCOPE_CHUNK):
    counts["cog_nodes"] += sum((await _bulk.cognition(chunk)).values())
""").body
    _delete(tree)
    cursor = _get(tree, "iter_rows")
    _prepend(cursor, """
grant = _bulk.delivery()
_bulk.model_allowed(model)
scope_keys = _bulk.exact(scope_keys)
if type(batch) is not int:
    raise TypeError("batch")
""")
    page, = [n for n in ast.walk(cursor) if isinstance(n, ast.AsyncWith)]
    page.body[:0] = ast.parse("if model is AIMemPreference: await _bulk.check_preferences(session, chunk)").body
    page.body.extend(ast.parse("if model is AIMemEdge: await _bulk.check_edges(session, rows, chunk)").body)
    loop, = [n for n in ast.walk(cursor) if isinstance(n, ast.While)]
    loop.body[:0] = ast.parse("_check_active()\n_bulk.exact(chunk, grant=grant)").body
    mentions = _get(tree, "list_mentions")
    _prepend(mentions, "episode_ids = tuple(episode_ids)")
    loop, = [n for n in ast.walk(mentions) if isinstance(n, ast.For) and ast.unparse(n.target) == "chunk"]
    loop.body[:0] = ast.parse("await _bulk.check_mentions(session, ids=chunk)").body
    vector = _get(tree, "vector_batch")
    _prepend(vector, """
scope_chunk = _bulk.exact(scope_chunk)
if type(kind) is not str or kind not in VECTOR_KINDS or type(after_id) is not str or type(limit) is not int:
    raise _Unsupported("invalid private vector cursor")
""")
    edge, = [n for n in ast.walk(vector) if isinstance(n, ast.If) and ast.unparse(n.test) == "kind == 'edge'"]
    edge.body[:0] = ast.parse("await _bulk.check_edges(session, rows, scope_chunk)").body
    for item in ast.walk(tree):
        if isinstance(item, ast.withitem) and ast.unparse(item.context_expr) == "base_models.async_maker()":
            item.context_expr = ast.parse("_bulk.snapshot()", mode="eval").body
    return tree
