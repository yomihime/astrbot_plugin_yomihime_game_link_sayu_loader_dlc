"""Verified local cognition reads and actor-partitioned index rows."""

import ast
from hashlib import sha256
from pathlib import Path

from current_reference import COMMIT, REFERENCE
from sayu_build.sign import verified_source

DIGESTS = {
    "cognition/nodes": "75bc9dfefebee81e95997a0dca8a59cc6e2a5b7a6889b3ad1eb68f74756ba233",
    "cognition/types": "fb5ec54c1685ed9e1ed4679366c855bc13876880dce6db0db936965805e3e4b9",
    "cognition/remember": "28acaa38a85dadc694771eae1219640c46dde3a5f7f07068ce856b2b188db636",
    "cognition/render": "4bc900306dd0c219eaca46d8b28b5e1a09c2780fc08dadb9299b069eabd5a3de",
    "cognition/facade": "3b9509e62de6f160eb715e902cdef7d2a5bf336b3dfc1098d17e953b8dbabcd5",
    "cognition/memory_backend": "4660068a93568c824183b29c3d2828ab1ab5bbbde3dd95ba8de42640777c3f18",
    "cognition/extra_backends": "2acd07e5cbe81870d67bfc13002d66031dc8c67f0bff1a8ff0a263daee43fa60",
    "buildin_tools/memory_dossier": "4fb0c63d108653efc3562e03e93fdb7db47d8f87dec85decad039d54c06a596c",
    "buildin_tools/memory_period": "2cc04b60ab4a748faaf6a5507fa7e0f61e39e11b619f24937f83d2c3bb454659",
    "memory/retrieval/thread_recall": "ab09fc77b7991a2ad4fea0d8b35d61cf2519c1a096337629da2981ad826b9c7f",
    "memory/retrieval/prompt_render": "41715a93ce295b1bc99e2a0e0e5333301d4ace51b134ea103f69eddbf93e3d72",
    "buildin_tools/rag_search": "a0b92e9f868aaad5fb87cc854c6cf419fce925823eae2167140d3ae1ff60fc33",
    "planning/tool_output_store": "13eef9420755b61c810fa3004e58bba96a00713dfd1c1ebdb36cef1eda514e9a",
    "turn_pipeline": "261ab3ecab04efaff282a6ee54117f37e981b79cd2695f8bc557539110d20b1a",
    "cognition/hub": "4797dd9565ffacc9435931b91dbffb7b66fcbd0e803f11ab4fa7469e8c30847a",
    "memory/vector/ops": "6c4df3360840323c74bc803a83896477aa863225c0b39d2b7fd0d3035e4027ef",
}


def _source(name):
    path = "gsuid_core/ai_core/" + name + ".py"
    if name == "cognition/memory_backend":
        # The reviewed source exceeds the shared small-source reader's 120 KB cap.
        data = (Path(REFERENCE) / path).read_bytes()
        if sha256(data).hexdigest() != DIGESTS[name]:
            raise ValueError(f"native source checksum mismatch: {path}")
        return data
    return verified_source(REFERENCE, path, DIGESTS[name], commit=COMMIT)


def _find(tree, name):
    return next(n for n in tree.body if getattr(n, "name", None) == name)


def _restore(node):
    """Run the pinned chunk algorithms inside one private writer transaction."""
    method = _find(node, "restore_exported")
    method.body[:1] = ast.parse("""
nodes = _access.snapshot_rows(nodes, CogNodeExportRow)
edges = _access.snapshot_rows(edges, CogEdgeExportRow)
attachments = _access.snapshot_rows(attachments, CogAttExportRow)
""").body
    # Local helpers cannot be called outside the management grant. Flush at
    # native chunk boundaries, committing only when every endpoint is valid.
    for chunk in ("_restore_nodes_chunk", "_restore_edges_chunk", "_restore_attachments_chunk"):
        fn = _find(node, chunk)
        node.body.remove(fn)
        fn.decorator_list.clear()
        del fn.args.args[:2]
        invoke, = [n for n in ast.walk(method) if isinstance(n, ast.Call) and getattr(n.func, "attr", "") == chunk]
        invoke.func = ast.Name(chunk, ast.Load())
        commit, = [n for n in ast.walk(fn) if isinstance(n, ast.Attribute) and n.attr == "commit"]
        commit.attr = "flush"
        loop, = [n for n in fn.body if isinstance(n, ast.For)]
        if chunk == "_restore_nodes_chunk":
            loop.body[2:2] = ast.parse("_access.check_restore(item, existing)").body
        elif chunk == "_restore_edges_chunk":
            resolver = _find(fn, "_resolve")
            resolver.body[-2].body[:0] = ast.parse("_access.check_row(row)").body
        else:
            loop.body[3:3] = ast.parse("""
parent = await session.get(AICogNode, nid)
_access.check_row(parent)
_check_attachment(parent, a["source"], a["writable"], a["ref"], a["handle"])
""").body
        method.body.insert(0, fn)
    method.body[-1:-1] = ast.parse("await session.commit()").body
    block = ast.parse("async with _access.transaction(cls, write=True) as session: pass").body[0]
    block.body, method.body = method.body, [block]


def _scoped_nodes(node):
    _restore(node)
    for name in ("count_by_scope_keys", "export_by_scope_keys", "purge_scope_keys"):
        method = _find(node, name)
        purge = name == "purge_scope_keys"
        method.decorator_list[-1] = ast.Name("_maintenance" if purge else "_snapshot", ast.Load())
        pos = int(ast.get_docstring(method) is not None)
        method.body[pos:pos] = ast.parse(
            f"scope_keys = await _access.scopes(session, scope_keys, purge={purge})"
        ).body
    purge = _find(node, "purge_scope_keys")
    cascade, = [n for n in purge.body if isinstance(n, ast.For)]
    cascade.body[1:1] = ast.parse("await _access.check_cascade(session, chunk)").body
    export = _find(node, "export_by_scope_keys")
    extras, = [n for n in ast.walk(export) if isinstance(n, ast.For) and ast.unparse(n.target) == "extra"]
    extras.body[:0] = ast.parse("_access.check_row(extra)").body
    listing = _find(node, "list_scope_keys_by_prefixes")
    listing.decorator_list[-1] = ast.Name("_snapshot", ast.Load())
    listing.body[-1:-1] = ast.parse("await _access.scopes(session, found)").body
    delete = _find(node, "delete_by_ref")
    delete.decorator_list[-1] = ast.Name("_maintenance", ast.Load())
    delete.body[:0] = ast.parse("await _access.check_delete(session, kind, ref)").body


def _nodes(data):
    from sayu_build.ai.ingestion import hub_models
    from sayu_build.ai.store import _models

    tree = ast.parse(data)
    node = _find(tree, "AICogNode")
    edge = _find(tree, "AICogEdge")
    attachment = _find(tree, "AICogAttachment")
    schemas = [_find(tree, name) for name in ("CogNodeExportRow", "CogEdgeExportRow", "CogAttExportRow")]
    tree.body = [n for n in tree.body[:tree.body.index(node) + 1] if not (
        isinstance(n, ast.ImportFrom) and n.module.startswith("gsuid_core.utils.database")
    )]
    tree.body[:0] = ast.parse("""
from plugin_ai.cognition import check_node, check_scope, node_session
from plugin_ai import node_access as _access
from gsuid_core.utils.database.base_models import escape_like
from target_transport import current_reply
with_session = node_session(write=True)
with_read_session = node_session(write=False)
_maintenance = _access.with_session(write=True)
_snapshot = _access.with_session(write=False)
""").body
    upsert = _find(node, "upsert")
    upsert.body.insert(1, ast.parse("check_scope(scope_key, owner_user_id)").body[0])
    pos = next(i for i, stmt in enumerate(upsert.body) if ast.unparse(stmt).startswith("existing ="))
    upsert.body.insert(pos + 1, ast.parse("check_node(existing)").body[0])
    search = _find(node, "search")
    search.body[1:1] = ast.parse("""
check_scope(owner_user_id=owner_user_id)
for key in scope_keys:
    route = current_reply()
    if (key.startswith("group:") and private_strict_owner_for_groups and owner_user_id
            and not (route and route.group)):
        # Native search additionally requires exact SQL owner equality here.
        continue
    check_scope(key)
""").body
    # Mirror cleanup uses an internal mount grant. Direct maintenance uses
    # the current private owner plus an independent management grant.
    delete = _find(node, "delete_by_ref")
    node.body.remove(delete)
    titles = [_find(attachment, name) for name in ("find_writable_by_title", "find_by_node_and_title")]
    hub_models(tree, node, attachment, edge)
    node.body.append(delete)
    _scoped_nodes(node)
    for method in titles:
        method.decorator_list[-1] = ast.Name("_snapshot", ast.Load())
        method.body[:0] = ast.parse("""
if type(node_id) is not int:
    raise _Unsupported("expected a literal cognition node ID")
parent = await session.get(AICogNode, node_id)
if parent is None:
    return None
_access.check_row(parent)
""").body
        attachment.body.append(method)
    _find(edge, "link").body[1:1] = ast.parse("""
for node_id in (src_id, dst_id):
    if not check_node(await session.get(AICogNode, node_id)):
        return False
""").body
    adjacent = _find(edge, "neighbors")
    adjacent.body[1:1] = ast.parse("""
if not check_node(await session.get(AICogNode, node_id)):
    return []
""").body
    adjacent.body[-1:] = ast.parse("""
return [(uid, kind) for uid, kind in pairs[:limit] if check_node(await session.get(AICogNode, uid))]
""").body
    tree.body.append(edge)
    tree.body.extend(schemas)
    _models(tree, "ai-cognition", "SQLModel")
    return ast.unparse(tree).encode()


def _guard(data):
    from sayu_build.ai.package import _guarded

    tree = ast.parse(data)
    for n in ast.walk(tree):
        if isinstance(n, ast.Try) and any(isinstance(t, ast.Name) and t.id in {"ValueError", "Exception"}
                                          for h in n.handlers if h.type for t in ast.walk(h.type)):
            n.handlers.insert(0, ast.ExceptHandler(type=ast.Name(id="_Unsupported"), body=[ast.Raise()]))
        if isinstance(n, ast.Await):
            n.value = ast.Call(func=ast.Name(id="_resume"), args=[n.value], keywords=[])
    return _guarded(ast.unparse(tree).encode(), "cognition.py")


def _emit(files, name, data):
    target = "plugin_ai_resources/" + name + ".py"
    files[target.rpartition("/")[0] + "/"] = b""
    code = _guard(data)
    compile(code, name, "exec")
    notice = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt.\n"
    files[target] = notice.encode() + code


def add_cognition_api(files):
    from sayu_build.ai.package import _declarations

    for name in ("cognition/types", "cognition/render", "cognition/remember"):
        _emit(files, name, _source(name))
    data = _source("cognition/nodes")
    _emit(files, "cognition/models", _nodes(data))
    _emit(files, "cognition/nodes", _declarations(data, """
from typing import List, Optional, TypedDict, Tuple
from gsuid_core.i18n import t as i18n_t
from gsuid_core.logger import logger
from gsuid_core.ai_core.persona_reset.guard import is_scope_frozen
from .models import AICogNode, AICogEdge, AICogAttachment, CogKind, CogEdgeKind, OWNER_REQUIRED_KINDS
from .models import CogNodeExportRow, CogEdgeExportRow, CogAttExportRow
""", "sync_node link_nodes CogNodeDict node_visible_to node_to_dict CogAttachmentDict attachment_to_dict"))
    _emit(files, "cognition/__init__", """
from .types import (ALL_KINDS, KIND_LABEL, WORK_KINDS, MEDIA_KINDS, MEMORY_KINDS, KNOWLEDGE_KINDS,
                    DEFAULT_RECALL_KINDS, SPEAKER_RECALL_KINDS, CogKind, CogScope, CognitiveHit)
from .remember import MemoryWrite, remember
from .render import kinds_from_names, render_cognition_block
from .facade import search_cognition, probe_handle_alive, resolve_recall_kinds, query_mentions_speaker, strip_speaker_from_query
""")
    _add_dossier(files, _declarations)
    _emit(files, "cognition/memory_backend", _memory(_declarations))
    _emit(files, "cognition/extra_backends", _extra())
    _emit(files, "cognition/facade", _facade())
    from sayu_build.ai.ingestion import add_hub_api
    add_hub_api(files, _source("cognition/hub"))
    _rag(files, _declarations)



def _imports(tree, code):
    index = int(ast.get_docstring(tree) is not None)
    if isinstance(tree.body[index], ast.ImportFrom) and tree.body[index].module == "__future__":
        index += 1
    tree.body[index:index] = ast.parse(code).body


def _add_dossier(files, declarations):
    _emit(files, "memory/retrieval/thread_recall", declarations(_source("memory/retrieval/thread_recall"), """
from __future__ import annotations
from datetime import datetime
from typing import Sequence, TypeVar
from gsuid_core.ai_core.time_display import to_display
""", """
_SampleT sample_equidistant format_utc_local_day filter_dm_thread_edges edge_state_tag compose_thread_summary
"""))
    _emit(files, "cognition/_sensitive", declarations(_source("memory/retrieval/prompt_render"), """
import re
from typing import Sequence
""", """
_SENSITIVE_FACT_RE _get_sensitive_extra_terms _sensitive_fact_hit
_EPISODE_STOP_WORDS _DIALOGUE_EP_CAP _DIALOGUE_FALLBACK_LINES _DIALOGUE_FALLBACK_CHARS
_join_lines_budget _take_lines _excerpt_dialogue_window
"""))
    for name, tool in (("memory_dossier", "lookup_person_memory"), ("memory_period", "get_period_overview")):
        source = _source("buildin_tools/" + name)
        tree = ast.parse(source)
        for n in list(tree.body):
            if not isinstance(n, ast.ImportFrom):
                continue
            if n.module in {"pydantic_ai", "gsuid_core.utils.database.base_models", "gsuid_core.pool"}:
                tree.body.remove(n)
            if n.module.endswith(".memory.privacy"):
                n.names = [item for item in n.names if item.name == "prefix_group_tag"]
            if n.module.endswith(".memory.retrieval.prompt_render"):
                n.module = "gsuid_core.ai_core.cognition._sensitive"
        _imports(tree, """
from plugin_ai.cognition import check_context as _check_context, identity_session as async_maker, resolve_user_group_scopes
try:
    from pydantic_ai import RunContext
except ModuleNotFoundError as exc:
    if exc.name != "pydantic_ai":
        raise
""")
        fn = _find(tree, tool)
        gate = next(i for i, stmt in enumerate(fn.body) if isinstance(stmt, ast.If))
        fn.body.insert(gate + 1, ast.parse("_check_context(ctx)").body[0])
        if name == "memory_period":
            scan = _find(tree, "_scan_journal_archives_sync")
            # A session without a persona never touches the archive backend.
            guard = next(n for n in scan.body if isinstance(n, ast.If))
            scan.body = [guard, *ast.parse('raise _Unsupported("period journals require a host archive")').body]
            scan.decorator_list = []
            tree.body[tree.body.index(scan)] = ast.parse("async " + ast.unparse(scan)).body[0]
            tree.body.append(ast.parse("resolve_user_entity_ids = AIMemEntity.get_ids_for_user_in_scopes").body[0])
        _emit(files, "buildin_tools/" + name, ast.unparse(tree))


def privacy(data):
    """Expose the original filters and joins, using only the caller's private rows."""
    tree = ast.parse(data)
    resolve = _find(tree, "resolve_user_group_scopes")
    resolve.body[1:] = ast.parse("""
from plugin_ai.cognition import resolve_user_group_scopes as resolve
return await resolve(user_id, bot_id=bot_id, cap=cap)
""").body
    _find(tree, "resolve_user_entity_ids").body[1:1] = ast.parse("""
if user_id.strip() and group_scopes:
    from plugin_ai.cognition import check_scope
    for key in group_scopes:
        check_scope(key, user_id)
""").body
    _find(tree, "enforce_memory_privacy").body[1:1] = ast.parse("""
from plugin_ai.cognition import check_scope
if user_id or group_id:
    check_scope(f"group:{group_id}" if group_id else f"user_global:{user_id}", user_id)
""").body
    return _guard(ast.unparse(tree))


def _memory(declarations):
    tree = ast.parse(_source("cognition/memory_backend"))
    # Local SQL and lexical recall operate on the same actor's database.
    # A scoped session replaces the native process-wide session factory.
    _imports(tree, "from plugin_ai.cognition import identity_session as async_maker, check_federated")
    tree.body.extend(ast.parse(declarations(_source("memory/vector/ops"), "", "rich_entity_tags")).body)
    for fn in tree.body:
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for stmt in list(fn.body):
            if isinstance(stmt, ast.ImportFrom) and any(
                alias.name in {"async_maker", "rich_entity_tags"} for alias in stmt.names
            ):
                fn.body.remove(stmt)
    # Retrieval also imports the facade. Defer the dependency until the
    # first actual episode expansion, as with the native vector backends.
    lexical = next(n for n in tree.body if isinstance(n, ast.ImportFrom) and n.module.endswith(".lexical"))
    tree.body.remove(lexical)
    _find(tree, "_expand_episode_recall").body.insert(1, lexical)
    _find(tree, "_search_memory").body.insert(1, ast.parse("check_federated(scope)").body[0])
    return ast.unparse(tree)


def _extra():
    tree = ast.parse(_source("cognition/extra_backends"))
    _imports(tree, "from plugin_ai.cognition import check_federated")
    for n in tree.body:
        if isinstance(n, ast.AsyncFunctionDef):
            n.body.insert(0, ast.parse("check_federated(scope)").body[0])
            # Keep an unavailable source distinct from an empty search.
            for block in ast.walk(n):
                if isinstance(block, ast.ExceptHandler):
                    block.body = [ast.Raise()]
    return ast.unparse(tree)


def _facade():
    from sayu_build.ai.journal import _Journal

    tree = ast.parse(_source("cognition/facade"))
    _imports(tree, "from plugin_ai.cognition import check_federated, search_sources")
    # Keep the original source selection, filters and RRF fusion. The host
    # binds authority to the delivery task, so await the same coroutines in
    # submission order instead of granting the sibling tasks owner access.
    fn = _find(tree, "search_cognition")
    queue = next(n for n in fn.body if isinstance(n, ast.AnnAssign) and n.target.id == "tasks")
    fn.body.insert(fn.body.index(queue), ast.parse("check_federated(scope)").body[0])
    queue.annotation = ast.parse("List[Coroutine[object, object, _BackendResult]]", mode="eval").body
    enqueue = _find(fn, "_spawn")
    enqueue.body[0] = ast.parse("tasks.append(coro)").body[0]
    collect = next(n for n in fn.body if isinstance(n, ast.Assign) and ast.unparse(n.targets[0]) == "results")
    collect.value = ast.parse("await search_sources(tasks)", mode="eval").body
    # Preserve the journal's shard filters. The exported wrapper keeps
    # archive reads and their ownership checks on the same task.
    journal = _find(tree, "_collect_journal_hits_sync")
    _Journal().visit(journal)
    journal.body[:0] = ast.parse("from gsuid_core.ai_core.journal.storage import _scope").body
    backend = _find(tree, "_search_journal_backend")
    pool = next(n for n in backend.body if isinstance(n, ast.ImportFrom) and n.module == "gsuid_core.pool")
    pool.module = "gsuid_core.ai_core.journal.storage"
    # Only the selected bot's own scope is authorized. Do not resolve
    # aliases that might include a legacy persona from another identity.
    nodes = _find(tree, "_search_nodes")
    scopes = next(n for n in nodes.body if isinstance(n, ast.ImportFrom) and n.module.endswith(".scope"))
    scopes.names = [ast.alias(name="self_scope_key")]
    return ast.unparse(tree).replace(
        "self_scope_read_keys(scope.bot_self_id, scope.persona_name)",
        "[self_scope_key(scope.bot_self_id, scope.persona_name)]",
    )


def _rag(files, declarations):
    tree = ast.parse(_source("buildin_tools/rag_search"))
    # Keep the reviewed image implementation already emitted by ai_media_assets.
    tree.body = [n for n in tree.body if not (
        isinstance(n, ast.ImportFrom) and (n.module == "pydantic_ai" or n.module.endswith("rag.qmodels"))
        or getattr(n, "name", "") == "search_image"
    )]
    _imports(tree, """
from __future__ import annotations
from datetime import datetime, timezone
from time import monotonic_ns as _now
from plugin_ai.cognition import check_context, check_search
_generation = _now()
try:
    from pydantic_ai import RunContext
except ModuleNotFoundError as exc:
    if exc.name != "pydantic_ai":
        raise
""")
    tree.body.extend(ast.parse(declarations(_source("turn_pipeline"), "", "_CLOCK_AT_RE parse_clock_at")).body)
    scope = _find(tree, "_scope_from_ctx")
    scope.body = [n for n in scope.body if not (isinstance(n, ast.ImportFrom) and n.module.endswith("turn_pipeline"))]
    catalog = _find(tree, "_render_catalog")
    catalog.body = ast.parse("""
if any(row.handle.startswith("kb_kbdoc:") and row.chunk_index > 0 for row in rows):
    raise _Unsupported("document offsets require a mounted knowledge base")
return format_knowledge_catalog(rows, {})
""").body
    fn = _find(tree, "search_cognition")
    pos = next(i for i, n in enumerate(fn.body) if ast.unparse(n).startswith("scope = _scope_from_ctx"))
    fn.body[pos:pos] = ast.parse("if ctx.deps.ev and ctx.deps.ev.user_id: check_context(ctx)").body
    seen = next(i for i, n in enumerate(fn.body) if ast.unparse(n).startswith("seen ="))
    fn.body[seen:seen] = ast.parse(
        "check_search(ctx, scope, _generation, (_SEEN_QUERIES_KEY, _POOL_KEY, _LAST_POOL_KEY))"
    ).body
    name = "buildin_tools/rag_search"
    prior = ast.parse(files["plugin_ai_resources/" + name + ".py"])
    result = _guard(ast.unparse(tree)).decode() + "\n" + ast.unparse(_find(prior, "search_image"))
    compile(result, name, "exec")
    notice = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt.\n"
    files["plugin_ai_resources/" + name + ".py"] = (notice + result).encode()
