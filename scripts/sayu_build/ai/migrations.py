"""Build the pinned memory migrations against the current delivery's private stores."""

import ast

from current_reference import COMMIT, REFERENCE
from sayu_build.ai.retrieval import _get
from sayu_build.sign import verified_source


ALIAS = "migrations/memory_alias_cleanup_v1.py"
GROUND = "migrations/memory_entity_grounding_v1.py"
REPAIR = "migrations/memory_nondestructive_v2_1.py"
SLEEP = "memory/lifecycle/sleep_extract.py"
DIGESTS = {
    ALIAS: "cc78d6bf4f82f210a684baf157f4a6cc0cbb7fac5b4212b5b40324a3cab3778f",
    GROUND: "fbc9c5a035e82432bc2180af0551f28f77b5c3ca9a3c51bb8d4bce2be6df358e",
    REPAIR: "12150219691a658a411aad856dc4a47fbb6bf1ca45538cd9bceda3fffcba90c7",
    SLEEP: "dbe26aeb5e503ba66b9b085bb6ba2c1eba10ce93305134179b356408c7af029d",
}


def _source(name):
    return verified_source(REFERENCE, "gsuid_core/ai_core/" + name, DIGESTS[name], commit=COMMIT)


def _assignment(nodes, name):
    item, = [n for n in nodes if isinstance(n, ast.Assign) and ast.unparse(n.targets[0]) == name]
    return nodes.index(item)


class _Scoped(ast.NodeTransformer):
    def visit_Name(self, node):
        if node.id == "_MARKER_SCOPE" and isinstance(node.ctx, ast.Load):
            return ast.parse("_local.marker_scope(_MARKER_SCOPE)", mode="eval").body
        return node

    def visit_Call(self, node):
        self.generic_visit(node)
        if getattr(node.func, "id", "") not in ("select", "sa_select"):
            return node
        # Only direct, single-model projections remain after separating CoreUser.
        model, = {n.id for n in ast.walk(node) if isinstance(n, ast.Name) and n.id.startswith("AIMem")}
        return ast.Call(ast.Attribute(node, "where", ast.Load()), [
            ast.parse(f"col({model}.scope_key).in_(_local.available())", mode="eval").body,
        ], [])


def _alias():
    tree = ast.parse(_source(ALIAS))
    fn = _get(tree, "migrate_memory_alias_cleanup_v1")
    fn.body = [n for n in fn.body if getattr(n, "module", "") not in (
        "gsuid_core.utils.database.write_gate", "gsuid_core.utils.database.models",
    )]
    block, = [n for n in fn.body if isinstance(n, ast.AsyncWith)]
    block.items = ast.parse("async with _local.identity_session(write=True) as session: pass").body[0].items
    assert _assignment(block.body, "cu_rows") == 0
    block.body.pop(0)
    i = fn.body.index(block)
    fn.body[i:i] = ast.parse("cu_rows = await _local.roster()").body
    i = _assignment(block.body, "entities")
    block.body[i+1:i+1] = ast.parse("_local.entity_targets(entities)").body
    keys = fn.body[_assignment(fn.body, "profile_keys")]
    keys.value = ast.parse("[k for k in await state_list_keys(_PROFILE_SCOPE) if k in _local.available()]",
                           mode="eval").body
    return tree


def _repair(declarations):
    thresholds = declarations(_source(SLEEP), "", "THREAD_DORMANT_HOURS THREAD_ARCHIVE_DAYS")
    tree = ast.parse(declarations(_source(REPAIR), """from __future__ import annotations
import re, time, uuid, json
from datetime import datetime, timezone, timedelta
from typing import Optional, TypedDict
from pathlib import Path
from sqlmodel import col, func, select
from sqlalchemy import select as sa_select
from gsuid_core.i18n import t
from gsuid_core.logger import logger
from ..memory.database.models import AIMemEpisode, AIMemEdge, AIMemEntity, AIMemThread, _dump_str_list_json
from ..memory.identity import is_human_speaker_id, is_valid_avatar_url
""" + thresholds.decode(), """
_MARKER_SCOPE _MARKER_KEY _DELETE_CHUNK _SCAN_BATCH _NON_HUMAN_ENTITY_KINDS _NON_HUMAN_TAGS
_SPEAKER_HINT_RE MigrationV21Report _parse_report get_migration_v2_1_report _write_audit_jsonl
_aware_utc _extract_speaker_hints _clean_human_tags _has_non_human_tag migrate_memory_nondestructive_v2_1 __all__
"""))
    audit = _get(tree, "_write_audit_jsonl")
    audit.decorator_list.clear()
    audit.body[:0] = ast.parse("path = _local.audit_path(path)").body
    fn = _get(tree, "migrate_memory_nondestructive_v2_1")
    exists, = [n for n in fn.body if isinstance(n, ast.If) and ast.unparse(n.test) == "existing_report is not None"]
    exists.body[0].body = ast.parse("raise _Unsupported('vector backfill requires a host task')").body
    start = _assignment(fn.body, "backup_str")
    fn.body[start:_assignment(fn.body, "audit_path")+1] = ast.parse("""
audit_path = _local.audit_path(audit_log_path)
backup_path = _local.backup_path(backup_db_path)
await _local.preflight(spawn_vector_backfill)
cu_rows = await _local.roster(include_profile=True)
""").body
    block, = [n for n in fn.body if isinstance(n, ast.AsyncWith)]
    block.items = ast.parse("async with _local.identity_session(write=True) as session: pass").body[0].items
    body = block.body
    # No schema inspection, malformed self scopes, or cross-mount DELETEs.
    # Only the five registered memory tables and their mention links can be backed up.
    body[:_assignment(body, "table_names")+1] = ast.parse("""
backup_str = await _local.backup(session, backup_path, spawn_vector_backfill)
table_names = _local.table_names()
""").body
    users, = [n for n in body if isinstance(n, ast.If) and ast.unparse(n.test) == "'coreuser' in table_names"]
    assert _assignment(users.body, "cu_rows") == 0
    i = body.index(users)
    body[i:i+1] = users.body[1:]
    start = body.index(_get(block, "_lookup_cu")) + 1
    end = next(i for i, n in enumerate(body) if getattr(getattr(n, "target", None), "id", "") == "live_episode_ids")
    del body[start:end]
    cog, = [n for n in body if isinstance(n, ast.If) and ast.unparse(n.test) == "'aicognode' in table_names"]
    i = body.index(cog)
    body[i:i+1] = ast.parse("""
if spawn_vector_backfill and (pending_vector_ids or pending_patch_entity_ids):
    raise _Unsupported("vector backfill requires a host task")
""").body
    count, = [n for n in ast.walk(block) if isinstance(n, ast.Call) and ast.unparse(n.func) == "func.count"]
    count.args = [ast.parse("col(AIMemEdge.id)", mode="eval").body]
    assert ast.unparse(fn.body[-2].test) == "spawn_vector_backfill and has_bg_work"
    fn.body.pop(-2)
    fn.body[_assignment(fn.body, "audit_log_str")].value = ast.parse(
        "_write_audit_jsonl(audit_path, audit_entries)", mode="eval",
    ).body
    return tree


def _grounding(declarations):
    tree = ast.parse(declarations(_source(GROUND), """from __future__ import annotations
import asyncio
from typing import Mapping, Protocol, TypedDict
from datetime import datetime, timezone
from pathlib import Path
from sqlmodel import col, func, select
from ..memory.database.models import AIMemEdge, AIMemEntity
from ..memory.vector.ops import rich_entity_tags
""", """
_MARKER_SCOPE _MARKER_KEY _LLM_BATCH_SLEEP_S _VECTOR_BATCH_SLEEP_S _BLOAT_THRESHOLD _MAX_LLM_RETRIES
_SCAN_ENTITY_PAGE _backfill_task _LlmCaller GroundingMigrationState _default_state _dict_str _dict_int _parse_fail_counts
_parse_state get_grounding_migration_state _save_state _entity_tags_list _load_migration_candidates
_run_grounding_migration stop_grounding_migration migrate_memory_entity_grounding_v1 __all__
"""))
    # Foreground completion is valid only when the native candidate scan finds
    # no work. Even an injected LLM cannot authorize a vector write or deletion.
    scan = _get(tree, "_load_migration_candidates")
    end = next(i for i, n in enumerate(scan.body) if isinstance(n, ast.If))
    assert ast.unparse(scan.body[end].test) == "not enrich_pool or int(live_edge_cnt_raw or 0) == 0"
    scan.body[end+1:] = ast.parse("raise _Unsupported('entity enrichment requires vector migration')").body
    for block in ast.walk(scan):
        if isinstance(block, ast.AsyncWith):
            block.items[0].context_expr = ast.parse("_local.identity_session()", mode="eval").body
    count, = [n for n in ast.walk(scan) if isinstance(n, ast.Call) and ast.unparse(n.func) == "func.count"]
    count.args = [ast.parse("col(AIMemEdge.id)", mode="eval").body]
    run = _get(tree, "_run_grounding_migration")
    done, = [n for n in run.body if isinstance(n, ast.If) and ast.unparse(n.test).startswith("not to_enrich")]
    run.body = [run.body[0], run.body[_assignment(run.body, "enriched_skip")],
                run.body[run.body.index(done)-1], done, *ast.parse(
                    "raise _Unsupported('grounding requires an authorized vector migration')"
                ).body]
    fn = _get(tree, "migrate_memory_entity_grounding_v1")
    fn.body = [n for n in fn.body if not isinstance(n, ast.Global)]
    spawn, = [n for n in fn.body if isinstance(n, ast.If) and ast.unparse(n.test).startswith("spawn_background")]
    spawn.body = ast.parse("raise _Unsupported('background grounding requires a host task')").body
    fn.body[-1:-1] = ast.parse("_local.owner(write=True)\n_local.backup_path(backup_db_path)").body
    stop = _get(tree, "stop_grounding_migration")
    # Only the native idle branch is reachable. An unexpected live handle
    # is never sufficient authority to cancel a task owned by someone else.
    idle, = [n for n in stop.body if isinstance(n, ast.If)]
    stop.body = [stop.body[0], *ast.parse("_local.owner(write=True)").body,
                 stop.body[_assignment(stop.body, "task")], idle,
                 *ast.parse("raise _Unsupported('cannot cancel a host grounding task')").body]
    return tree


def add_migrations_api(files, declarations, guarded):
    for name, tree in ((ALIAS, _alias()), (GROUND, _grounding(declarations)), (REPAIR, _repair(declarations))):
        tree.body.extend(ast.parse("from plugin_ai import migrations as _local").body)
        code = guarded(ast.unparse(_Scoped().visit(tree)), name)
        compile(code, name, "exec")
        notice = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt.\n"
        files["plugin_ai_resources/" + name] = notice.encode() + code
