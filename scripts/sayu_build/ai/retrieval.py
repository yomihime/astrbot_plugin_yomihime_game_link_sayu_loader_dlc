"""Pinned vector and retrieval APIs with private, optional in-memory execution."""

import ast

from sayu_build.ai.knowledge import knowledge
from current_reference import COMMIT, REFERENCE
from sayu_build.sign import verified_source


DIGESTS = {
    "memory/retrieval/lexical_pack.py": "0a6c7dc9a59908a0338c9d1cfc6b88f86b0937b27687a04e931d9bda097ee4f3",
    "memory/retrieval/lexical_cover.py": "9bbab7c04257c6f4d2697cd0af0af52f581af1164eca86cfdc78dac162827a21",
    "memory/retrieval/lexical_excerpt.py": "10e22553d57870778ecee697d472544a0c2151b249c164d36248c6b179894700",
    "memory/retrieval/order_reconstruct.py": "0fe83dd4dc71141a3c6661b2322e674f2229368fa8be1742bff5abd126a5dcca",
    "memory/retrieval/thread_recall.py": "ab09fc77b7991a2ad4fea0d8b35d61cf2519c1a096337629da2981ad826b9c7f",
    "memory/database/fts.py": "59003b8c65438aec28e67f67f282d8a010273ce4769cbcf8a464a40acd9dcf3f",
    "memory/vector/__init__.py": "0d74750fee01b730a5d0cb5f9e13bd181aa87d99dae5cf042d3cd1644d0465d8",
    "memory/vector/ops.py": "6c4df3360840323c74bc803a83896477aa863225c0b39d2b7fd0d3035e4027ef",
    "memory/vector/startup.py": "110f3c6b3e6f7f962fd06edf4c1687d631c8829bca31c565711e0a9b5cfee4d0",
    "memory/retrieval/__init__.py": "969c7a424ab03c17e106ea4ff1f9d06e292b8e102457e477875c1ea30d380ce7",
    "memory/retrieval/system1.py": "2d00aa6e56be47d7ea66274f229d22c196cae07bdacee85622848de8f572e845",
    "memory/retrieval/dual_route.py": "41c7006accffdb25ca9398e7df70c96728fefd7ceeebe2a52f4915bf5253bd2b",
    "memory/retrieval/prompt_render.py": "41715a93ce295b1bc99e2a0e0e5333301d4ace51b134ea103f69eddbf93e3d72",
    "memory/retrieval/route_helpers.py": "00d990e7d6e4a92071f87cb2c888896773c377d6b011f086826b526b0d95bd14",
    "rag/qmodels.py": "2e3fd64e613e7e60f7ccbeb3da3e05248ca6c6054c8ec7ac210261294d64a86b",
    "rag/reranker.py": "19d05166a9e7889e6f3d5bd2e62bbb46017b15236b7ae2569b6f33dbb630660c",
    "rag/embedding_migration.py": "246d2dfcfd3fb12be9c62d80289f08e20b53ae99e92bb5872c9fd446380a808a",
    "rag/image_rag.py": "e62410f5248f9352316b23003d378d9bd90feb2dae6e615125cb202e5866aba8",
    "rag/knowledge.py": "a4240f53cf45ce51ae562705ec0077cfc1ec8a41bb857756a34f332a8dab7cea",
    "rag/startup.py": "0d960675a4613d0701606174c821efc3f19a6cb1be9330aafc5a9756eb7384b7",
    "rag/qhttp.py": "19132f01ce09e36d85de31641e435b30a7dd8c98c1823462719aef11daed65d0",
    "rag/qlocal.py": "dfdfdf0966940cea6c4a69ef6f81807a32e114aadfe31ad94df603382b384110",
    "rag/hybrid.py": "dd533a9b79b15abf407997b4d178a2842ddb839152fb4cda11e76aa2ab9699be",
    "rag/collection_migration.py": "3e744452e80e14a454993beccf63050b8370fbf5a8eaadd46db661cc57c2ff66",
}


def _source(path):
    return verified_source(REFERENCE, "gsuid_core/ai_core/" + path, DIGESTS[path], commit=COMMIT)


def _get(tree, name):
    return next(item for item in tree.body if getattr(item, "name", "") == name)


def _prepend(fn, code):
    start = int(ast.get_docstring(fn) is not None)
    fn.body[start:start] = ast.parse(code).body


class _BoundCalls(ast.NodeTransformer):
    """Consult the active delivery before dereferencing mutable RAG globals."""

    def visit_Attribute(self, node):
        if (node.attr == "client" and isinstance(node.value, ast.Name) and node.value.id == "rag_base"
                and isinstance(node.ctx, ast.Load)):
            return ast.parse("_local.client()", mode="eval").body
        return self.generic_visit(node)

    def visit_ImportFrom(self, node):
        if node.module == "gsuid_core.utils.database.base_models" and node.names[0].name == "async_maker":
            return ast.parse("from plugin_ai.identity import identity_session as async_maker").body
        if node.module != "gsuid_core.ai_core.rag.base":
            return node
        body = []
        for item in list(node.names):
            if item.name in ("client", "embedding_provider", "embedding_model"):
                node.names.remove(item)
                fn = "provider" if item.name == "embedding_provider" else item.name
                body.extend(ast.parse(f"{item.asname or item.name} = _local.{fn}()").body)
        return [node, *body] if node.names else body

    def visit_Await(self, node):
        self.generic_visit(node)
        node.value = ast.Call(func=ast.Name("_resume"), args=[node.value], keywords=[])
        return node

    def visit_Call(self, node):
        self.generic_visit(node)
        if ast.unparse(node.func) == "asyncio.gather":
            node.func = ast.parse("_local.gather", mode="eval").body
        return node

    def visit_Try(self, node):
        self.generic_visit(node)
        if node.handlers:
            node.handlers.insert(0, ast.ExceptHandler(type=ast.Name("_Unsupported"), body=[ast.Raise()]))
        return node


def _operations(data):
    tree = ast.parse(data)
    for fn in tree.body:
        if not isinstance(fn, ast.AsyncFunctionDef) or fn.name.startswith("_"):
            continue
        params = {arg.arg for arg in fn.args.args + fn.args.kwonlyargs}
        if "scope_keys" in params:
            _prepend(fn, "_local.scopes(scope_keys)")
        elif "scope_key" in params:
            _prepend(fn, "_local.scopes([scope_key])")
        elif fn.name.startswith("upsert_") and fn.name.endswith("_batch"):
            arg = fn.args.args[0].arg
            _prepend(fn, f'_local.scopes([row["scope_key"] for row in {arg}] if _local.client() else [])')
        elif fn.name == "build_enriched_edge_payloads_for_rows":
            _prepend(fn, """
from plugin_ai.timeline import require_scopes
require_scopes([row.scope_key for row in edges])
""")
    return tree


def _qlocal(data):
    tree = ast.parse(data)
    sdk = next(n for n in tree.body if isinstance(n, ast.ImportFrom) and n.module == "qdrant_client")
    i = tree.body.index(sdk)
    tree.body[i:i+1] = ast.parse("""
from importlib.util import find_spec
if find_spec("qdrant_client") is not None:
    from qdrant_client import models as qm
""").body
    cls = _get(tree, "LocalQdrant")
    for fn in cls.body:
        if not isinstance(fn, (ast.AsyncFunctionDef, ast.FunctionDef)):
            continue
        if fn.name == "__init__":
            fn.body = ast.parse("""
_check_active()
if find_spec("qdrant_client") is None:
    raise _Unsupported("in-memory retrieval requires the optional qdrant_client dependency")
_local.open_store(self, path)
""").body
        elif fn.name == "close":
            fn.body = ast.parse("_check_active()\nawait _local.close(self)").body
        else:
            write = fn.name in {
                "upsert", "delete", "set_payload", "release_embedded_cache", "create_collection",
                "delete_collection", "update_collection", "recreate_collection", "create_payload_index",
                "delete_payload_index",
            }
            _prepend(fn, f"_check_active()\n_local.checked(self, write={write!r})")
    return tree


def _startup(data, declarations):
    tree = ast.parse(declarations(data, """from __future__ import annotations
from sqlmodel import select, func
from .ops import MEMORY_COLLECTIONS, MEMORY_EPISODES_COLLECTION, MEMORY_ENTITIES_COLLECTION, MEMORY_EDGES_COLLECTION
from plugin_ai.identity import identity_session
""", "_vector_names_for_collection _extra_keyword_indexes _count_sql_memory_rows ensure_memory_collections"))
    count = _get(tree, "_count_sql_memory_rows")
    block = next(item for item in count.body if isinstance(item, ast.Try))
    count.body = [n for n in count.body if isinstance(n, ast.ImportFrom) and n.module.endswith("database.models")]
    session = next(n for n in block.body if isinstance(n, ast.AsyncWith))
    session.items[0].context_expr = ast.parse("identity_session()", mode="eval").body
    # SQLite can omit a source database when authorizing COUNT(*). Bind the
    # count to the table's non-null ID without broadening the private grant.
    for call in ast.walk(session):
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr == "select_from":
            call.func.value.args[0].args.append(ast.Attribute(call.args[0], "id"))
    count.body.append(session)
    # An in-memory store has no disk optimisation, migration stamps, or
    # autonomous indexing worker. Never destroy a mismatched collection.
    fn = _get(tree, "ensure_memory_collections")
    fn.body = ast.parse("""
from ...rag.base import get_strict_dimension
from ...rag.qmodels import Distance, Modifier, VectorParams, SparseVectorParams
from ...rag.collection_migration import get_vector_size
client = _local.client()
if client is None:
    return []
dimension = get_strict_dimension()
vector_config = VectorParams(size=dimension, distance=Distance.COSINE, on_disk=False)
sparse_config = SparseVectorParams(modifier=Modifier.IDF)
pending = []
for name in MEMORY_COLLECTIONS:
    names = _vector_names_for_collection(name)
    if not await client.collection_exists(collection_name=name):
        await client.create_collection(
            collection_name=name, vectors_config={n: vector_config for n in names},
            sparse_vectors_config={"sparse": sparse_config}, on_disk_payload=False,
        )
    info = await client.get_collection(collection_name=name)
    if any(get_vector_size(info.config.params.vectors, n) != dimension for n in names):
        raise _Unsupported("in-memory collection vector size does not match the current provider")
    count = (await client.count(collection_name=name)).count
    rows = await _count_sql_memory_rows(name)
    if (not count and rows) or (rows >= 20 and count < rows * 0.5):
        pending.append(name)
if pending and spawn_background:
    raise _Unsupported("background vector backfill requires an authorized worker")
return pending
""").body
    return tree


def _reranker():
    """Keep scoring, document selection and disabled-provider semantics independent of model access."""
    tree = ast.parse(_source("rag/reranker.py"))
    tree.body = [
        n for n in tree.body
        if not (isinstance(n, ast.Import) and n.names[0].name == "httpx2")
    ]
    local = _get(tree, "LocalRerankerProvider")
    _get(local, "__init__").body = ast.parse("""
_check_active()
raise _Unsupported("loading a local reranker requires an authorized model store")
""").body
    remote = _get(tree, "RemoteRerankerProvider")
    _prepend(_get(remote, "__init__"), "_check_active()")
    # Construction and URL normalization are local. Do not import an HTTP client,
    # or allow the native exception handlers to hide an authorization failure.
    for provider in (local, remote):
        fn = _get(provider, "rerank")
        if not ast.unparse(fn.body[0]).startswith("require_ai_enabled("):
            raise ValueError("reranker no longer checks the AI gate")
        fn.body = fn.body[:1] + ast.parse("raise _Unsupported('reranking requires model access')").body
    return tree


def _fingerprints(declarations):
    """A disposable vector store owns its migration state for exactly its lifetime."""
    tree = ast.parse(declarations(_source("rag/embedding_migration.py"), """
from __future__ import annotations
from copy import deepcopy
from threading import RLock
from typing import TypedDict
_STATE_LOCK = RLock()
""", """
EmbeddingStateData _empty_state build_embedding_fingerprint current_embedding_fingerprint
_read_state_unlocked _write_state_unlocked load_embedding_state is_collection_embedding_stale
mark_collection_embedding_synced clear_collection_pending_backfill is_collection_pending_backfill
record_active_embedding_fingerprint
"""))
    _get(tree, "current_embedding_fingerprint").body = ast.parse("""
provider = _local.provider()
return "" if provider is None else build_embedding_fingerprint(provider)
""").body
    _get(tree, "_read_state_unlocked").body = ast.parse("""
client = _local.client()
if client is None:
    return _empty_state()
return deepcopy(vars(client).get("_embedding_state", _empty_state()))
""").body
    _get(tree, "_write_state_unlocked").body = ast.parse("""
client = _local.client()
if client is None:
    raise _Unsupported("embedding state requires an active local store")
_local.checked(client, write=True)
client._embedding_state = deepcopy(state)
""").body
    return tree


def bind_tool_index(data):
    """Use the same authorized client for sync, retrieval and collection maintenance."""
    tree = ast.parse(data)
    tree.body.extend(ast.parse("""
from plugin_ai import retrieval as _local
from .shell import ai_enabled, shell_attr, warn_rag_shell
_registered_main_tools = get_main_agent_tools
""").body)
    guarded = _BoundCalls().visit(tree)
    return ast.unparse(guarded)


def _migration(declarations):
    tree = ast.parse(declarations(_source("rag/collection_migration.py"), """
import sqlite3, inspect, json
from pathlib import Path
from datetime import datetime, timezone
from collections.abc import Sequence
from typing import Any, Mapping, Optional, Protocol, runtime_checkable
from gsuid_core.i18n import t
from gsuid_core.logger import logger
from .qmodels import VectorParams, VectorParamsDiff, PayloadSchemaType
""", """
_LOCAL_CLOSE_ERRORS _ClosableCollection _LocalCollectionMapClient close_local_collection_handle
_VECTOR_STRUCTURE_ERROR_SIGNATURES is_vector_structure_error get_vector_params get_vector_size
force_recreate_collection ensure_vector_on_disk collection_vector_mismatched
count_collection_points scroll_all_payloads _json_default save_payload_backup remove_payload_backup
find_latest_payload_backup load_payload_backup ensure_payload_indexes
"""))
    _prepend(_get(tree, "find_latest_payload_backup"), """
_folder = _local.backups(collection_name)
MIGRATION_BACKUP_DIR = _folder.path
""")
    lookup = _get(tree, "find_latest_payload_backup")
    for node in ast.walk(lookup):
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "MIGRATION_BACKUP_DIR.glob":
            node.func = ast.Name("_candidates")
    _prepend(lookup, """
def _candidates(pattern):
    for path in _folder.path.glob(pattern):
        yield _local.backup_file(path, collection_name)
""")
    save = _get(tree, "save_payload_backup")
    _prepend(save, "MIGRATION_BACKUP_DIR = _local.backups(collection_name, write=True).path")
    target, = (n for n in save.body if isinstance(n, ast.Assign) and ast.unparse(n.targets[0]) == "backup_path")
    target.value = ast.parse(
        "_local.backup_file(" + ast.unparse(target.value) + ", collection_name, write=True)", mode="eval"
    ).body
    _prepend(_get(tree, "remove_payload_backup"), """
if backup_path is not None:
    backup_path = _local.backup_file(backup_path, collection_name, write=True)
""")
    _prepend(_get(tree, "load_payload_backup"), "backup_path = _local.backup_file(backup_path, collection_name)")
    return tree


def _images():
    tree = ast.parse(_source("rag/image_rag.py"))
    load = _get(tree, "load_image_from_path")
    _prepend(load, "path = str(_local.image_file(path))")
    return tree


def _vectors(emit, declarations):
    startup = ast.parse(declarations(_source("rag/startup.py"), """
from gsuid_core.logger import logger
from gsuid_core.i18n import t
from ..configs.ai_config import ai_config
""", "init_all"))
    init = _get(startup, "init_all")
    boot = next(i for i, n in enumerate(init.body) if ast.unparse(n) == "await pre_download_models()")
    init.body[boot:] = ast.parse(
        "raise _Unsupported('automatic RAG startup requires a managed model store')"
    ).body
    emit("rag/startup.py", startup)
    emit("rag/qmodels.py", ast.parse(_source("rag/qmodels.py")), bound=False)
    emit("rag/reranker.py", _reranker())
    emit("rag/embedding_migration.py", _fingerprints(declarations))
    emit("rag/qhttp.py", ast.parse(declarations(
        _source("rag/qhttp.py"), "", "QdrantTransportError UnexpectedResponse ResponseHandlingException"
    )), bound=False)
    emit("rag/collection_migration.py", _migration(declarations))
    emit("rag/image_rag.py", _images())
    emit("rag/knowledge.py", knowledge(_source("rag/knowledge.py"), declarations))
    emit("rag/qlocal.py", _qlocal(_source("rag/qlocal.py")))
    emit("rag/hybrid.py", ast.parse(_source("rag/hybrid.py")))
    emit("memory/vector/__init__.py", ast.parse(_source("memory/vector/__init__.py")), bound=False)
    emit("memory/vector/ops.py", _operations(_source("memory/vector/ops.py")))
    emit("memory/vector/startup.py", _startup(_source("memory/vector/startup.py"), declarations))
    emit("memory/retrieval/system1.py", ast.parse(_source("memory/retrieval/system1.py")))
    emit("memory/retrieval/__init__.py", ast.parse(_source("memory/retrieval/__init__.py")), bound=False)


def _pending(data, declarations):
    tree = ast.parse(declarations(data, """from __future__ import annotations
from ..scope import ScopeType, make_scope_key, self_scope_key
from .prompt_render import MemoryContext
from .lexical_query import query_tokens, token_in_text
from .route_helpers import _merge_episodes
from plugin_ai.store import owner
""", "dual_route_retrieve"))
    # Only the native pending-record stream exists without ingestion. Never
    # substitute it for cross-group lookup, a text index or vector recall.
    fn = tree.body[-1]
    fn.body = ast.parse("""
from ..observer import pending_episodes_for_scopes
actor = owner(optional=True)
if actor and (actor.actor != user_id or (bot_id and actor.adapter != bot_id)):
    raise _Unsupported("memory is private to the current user and adapter")
if group_id or enable_system2 or (include_episodes and memory_intent != "none" and query_tokens(query)):
    raise _Unsupported("indexed retrieval requires an initialized memory store")
scope_keys = [make_scope_key(ScopeType.USER_GLOBAL, user_id)] if user_id else []
if include_self and bot_self_id.strip():
    scope_keys.append(self_scope_key(bot_self_id.strip(), persona_name))
episodes = []
""").body
    native = next(n for n in ast.parse(data).body if getattr(n, "name", "") == "_gather_candidate_episodes")
    block = next(n for n in native.body if isinstance(n, ast.Try))
    index = next(i for i, node in enumerate(block.body) if isinstance(node, ast.Assign)
                 and getattr(node.targets[0], "id", None) == "pending")
    fn.body.append(ast.If(test=ast.parse("include_episodes and memory_intent != 'none'", mode="eval").body,
                          body=block.body[index:index + 2], orelse=[]))
    fn.body.extend(ast.parse("""
return MemoryContext(episodes=episodes, is_private=True, memory_intent=memory_intent,
                     pool_ids=[ep["id"] for ep in episodes],
                     retrieval_meta=dict(scope_keys=scope_keys, s1_episodes=0, s2_episodes=0))
""").body)
    fn.name = "_pending"
    fn.body.insert(0, ast.parse("_check_active()").body[0])
    return fn


def _route(data, declarations):
    tree = ast.parse(declarations(data, """from __future__ import annotations
from datetime import datetime, timezone
from typing import Optional, Sequence
from gsuid_core.i18n import t as i18n_t
from gsuid_core.logger import logger
from plugin_ai.store import owner
from plugin_ai.timeline import require_scopes
from ..scope import ScopeType, make_scope_key, self_scope_key
from ..config import memory_config
from ...rag.reranker import get_reranker
from .types import Episode, Entity
from .prompt_render import MemoryContext, PreferencePrompt, coalesce_ts, compute_edge_confidence
from .prompt_render import _sensitive_fact_hit, _get_sensitive_extra_terms, _fact_mentions_speaker
from .lexical_query import query_tokens, token_in_text
from .system1 import System1Result, system1_search
from .route_helpers import _merge_episodes, _fts_episodes, _rrf_fuse_episodes, _apply_intent_edges, _cap_self_scope_edges
""", """_fetch_user_preferences _annotate_retracted_episodes schedule_touch_edges_accessed dual_route_retrieve"""))
    exports = next(n for n in ast.parse(data).body if isinstance(n, ast.Assign) and
                   ast.unparse(n.targets[0]) == "__all__")
    tree.body.append(exports)
    # Keep the same API's pending-only startup mode for callers without
    # delivery authority. The native implementation discards enable_system2.
    tree.body.append(_pending(data, declarations))
    schedule = _get(tree, "schedule_touch_edges_accessed")
    first = next(i for i, n in enumerate(schedule.body) if isinstance(n, ast.ImportFrom))
    schedule.body[first:] = ast.parse('raise _Unsupported("background writes cannot inherit a memory grant")').body
    prefs = _get(tree, "_fetch_user_preferences")
    block = next(n for n in ast.walk(prefs) if isinstance(n, ast.If) and ast.unparse(n.test) == "pref_rows")
    block.body[-2:] = ast.parse("await _touch_prefs()").body
    gather = _get(ast.parse(data), "_gather_candidate_episodes")
    branch = next(n for n in gather.body if isinstance(n, ast.Try))
    i = next(i for i, n in enumerate(branch.body) if isinstance(n, ast.Assign)
             and ast.unparse(n.targets[0]) == "pending")
    fn = _get(tree, "dual_route_retrieve")
    fn.body[int(ast.get_docstring(fn) is not None):] = ast.parse("""
del enable_system2
actor = owner(optional=True)
if actor is None:
    return await _pending(query, user_id, enable_system2=False, group_id=group_id, top_k=top_k,
                          bot_id=bot_id, bot_self_id=bot_self_id, include_self=include_self,
                          persona_name=persona_name, memory_intent=memory_intent, clock_at=clock_at,
                          include_episodes=include_episodes, include_entities=include_entities)
if actor.actor != user_id or (bot_id and actor.adapter != bot_id):
    raise _Unsupported("memory belongs to a different caller")
if memory_intent not in ("none", "point_latest"):
    raise _Unsupported("historical retrieval requires a thread index")
scope_keys = [make_scope_key(ScopeType.GROUP, group_id) if group_id else make_scope_key(ScopeType.USER_GLOBAL, user_id)]
if include_self and bot_self_id.strip():
    scope_keys.append(self_scope_key(bot_self_id.strip(), persona_name))
require_scopes(scope_keys)
if group_id:
    from ..group_profile import get_term_mappings, expand_query_with_aliases
    query = expand_query_with_aliases(query, await get_term_mappings(scope_keys[0]))
from ..observer import pending_episodes_for_scopes
from ..database.models import AIMemEntity
from .event_time import query_explicit_time_range, has_relative_time_span
preferences = await _fetch_user_preferences(scope_keys, inject_preferences=inject_preferences,
                                             preference_contexts=preference_contexts, watermark_ts=0.0)
if memory_intent == "none":
    names = await AIMemEntity.get_frequent_names(scope_keys[0], limit=8)
    entities = [dict(id="", name=name, summary="高频群成员/实体", entity_type="familiar", layer=0,
                     score=0.0, scope_key=scope_keys[0]) for name in names]
    return MemoryContext(preferences=preferences, entities=entities, memory_intent="none", is_private=not group_id,
                         asker_id=user_id if group_id else "",
                         retrieval_meta=dict(scope_keys=scope_keys, s1_episodes=0, s2_episodes=0))
if include_episodes and (query_explicit_time_range(query) or (clock_at and has_relative_time_span(query))):
    raise _Unsupported("time range retrieval requires a temporal index")
from .lexical_query import looks_like_sum_query, looks_like_count_query, wants_parallel_document_coverage
parallel_q = wants_parallel_document_coverage(query, memory_intent=memory_intent)
counting_q = looks_like_count_query(query) or looks_like_sum_query(query, memory_intent=memory_intent)
cand_k = max(top_k * 6, 128) if parallel_q or counting_q else max(top_k * 2, 64)
s1 = await system1_search(query, scope_keys, top_k=cand_k, dm_user_id="" if group_id else user_id,
                          include_episodes=include_episodes, include_entities=include_entities, entity_kinds=entity_kinds)
episodes = []
if include_episodes:
    matches = await _fts_episodes(query, scope_keys, limit=cand_k)
    episodes = _rrf_fuse_episodes(s1.episodes, matches, False)
""").body
    fn.body[-1].body.extend(branch.body[i:i+2])
    fn.body.extend(ast.parse("""
entities = s1.entities[:top_k * 2]
edges = await _apply_intent_edges(memory_intent, s1.edges[:top_k * 2], scope_keys, clock_at=clock_at)
edges = _cap_self_scope_edges(edges, scope_keys)
from ..privacy import filter_dm_episodes_for_user, filter_dm_edges_for_user, filter_dm_entities_for_user
if not group_id:
    episodes = filter_dm_episodes_for_user(episodes, user_id=user_id, watermark_ts=0.0, speaker_map={})
    edges = filter_dm_edges_for_user(edges, user_id=user_id, user_entity_ids=frozenset(), watermark_ts=0.0)
    linked = frozenset(eid for edge in edges for eid in (edge["source_id"],edge["target_id"]) if eid)
    entities = filter_dm_entities_for_user(entities, user_id=user_id, user_entity_ids=frozenset(),
                                            linked_entity_ids=linked, watermark_ts=0.0, created_ts_map=None)
mem = MemoryContext(episodes=episodes, entities=entities, edges=edges, preferences=preferences,
                    retrieval_meta=dict(scope_keys=scope_keys, s1_episodes=len(s1.episodes), s2_episodes=0),
                    is_private=not group_id, asker_id=user_id if group_id else "", memory_intent=memory_intent)
""").body)
    native = _get(ast.parse(data), "_finalize_memory_context")
    tail = next(i for i,n in enumerate(native.body) if isinstance(n,ast.Expr) and
                "_annotate_retracted_episodes" in ast.unparse(n))
    fn.body.extend(native.body[tail:])
    return tree


def _thread_recall(data):
    tree = ast.parse(data)
    candidates = _get(tree, "recall_thread_candidates")
    span = _get(tree, "recall_span_threads")
    # Search can return no points when vectors are disabled. Validate the
    # complete scope selection before either search or SQL expansion.
    validate = """
from plugin_ai.bulk import exact
scope_keys = list(exact(scope_keys))
"""
    check_viewer = """
from plugin_ai.lexical import check_query
from .lexical import memory_scope_key
if user_id:
    fallback_scope = memory_scope_key(user_id, group_id)
    check_query(user_id, fallback_scope)
"""
    for fn, code in ((candidates, validate), (span, validate + check_viewer)):
        pos = next(i for i, stmt in enumerate(fn.body) if isinstance(stmt, ast.If)) + 1
        fn.body[pos:pos] = ast.parse(code).body
    # The model can see several keys on one delivery. Bare session IDs
    # and legacy milestone links must stay within this query's selection.
    rows, = [stmt for stmt in candidates.body if isinstance(stmt, ast.For) and ast.unparse(stmt.iter) == "rows"]
    rows.body[:0] = ast.parse("if row.scope_key not in scope_keys: continue").body
    link, = [stmt for stmt in ast.walk(span) if isinstance(stmt, ast.If) and ast.unparse(stmt.test) == "row is not None"]
    link.test = ast.parse("row is not None and row.scope_key == th.scope_key", mode="eval").body
    fallback, = [stmt for stmt in span.body if isinstance(stmt, ast.If)
                 and ast.unparse(stmt.test) == "not episodes and user_id"]
    fallback.test = ast.parse("not episodes and user_id and fallback_scope in scope_keys", mode="eval").body
    return tree


def _render(emit, declarations):
    for module in ("lexical_excerpt", "lexical_cover", "lexical_pack", "order_reconstruct", "prompt_render"):
        path = "memory/retrieval/" + module + ".py"
        tree = ast.parse(_source(path))
        if module == "prompt_render":
            context = _get(tree, "MemoryContext")
            _prepend(_get(context, "to_prompt_text"), "_check_active()")
            # Ingestion imports the observer, which itself imports retrieval.
            algebra = next(item for item in tree.body if isinstance(item, ast.ImportFrom)
                           and item.module.endswith("ingestion.algebra"))
            tree.body.remove(algebra)
            _prepend(_get(context, "_render_edges_block"), ast.unparse(algebra))
        emit(path, tree)
    path = "memory/retrieval/thread_recall.py"
    emit(path, _thread_recall(_source(path)))
    route = ast.parse(declarations(_source("memory/retrieval/route_helpers.py"), """from __future__ import annotations
from typing import Sequence
from datetime import datetime
from .types import Episode, Edge
from .prompt_render import coalesce_ts
""", """
_merge_episodes _merge_edges _rrf_fuse_episodes _fts_episodes _edge_to_typed _refresh_edges_from_db
_apply_intent_edges _cap_self_scope_edges rerank_window
"""))
    # Recheck scope while loading the rows, even if IDs were previously indexed.
    lookup, = [n for n in ast.walk(_get(route, "_fts_episodes")) if isinstance(n, ast.Call)
               and getattr(n.func, "attr", "") == "where"]
    lookup.args.append(ast.parse("col(AIMemEpisode.scope_key).in_(scope_keys)", mode="eval").body)
    emit("memory/retrieval/route_helpers.py", route)
    path = "memory/retrieval/dual_route.py"
    emit(path, _route(_source(path), declarations))


def add_retrieval_api(files, declarations, guarded):
    prefix = "plugin_ai_resources/"
    notice = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt.\n".encode()

    def emit(path, tree, *, bound=True):
        if bound:
            tree.body.extend(ast.parse("from plugin_ai import retrieval as _local").body)
            tree = _BoundCalls().visit(tree)
        data = ast.unparse(tree).encode()
        if bound:
            data = guarded(data, path)
        compile(data, path, "exec")
        files[prefix + path] = notice + data + b"\n"

    files[prefix + "memory/vector/"] = b""
    _vectors(emit, declarations)
    _render(emit, declarations)
