"""Translate pinned FileOS APIs to private SQL, FTS and cognition storage."""

import ast

from sayu_build.ai.media import _function, _until
from sayu_build.ai.store import _models


def _unsupported(message):
    return ast.parse(f"raise _Unsupported({message!r})").body


def _disabled_vectors(tree):
    # Keep the native no-client / no-embedding returns. Even an injected
    # client must not turn this API into a vector service or background job.
    for name in (
        "_ensure_hybrid_collection", "_search_hybrid_collection", "index_tool_output_chunks",
        "index_artifact", "delete_tool_output_index", "backfill_artifact_vectors_from_sql",
        "backfill_tool_output_vectors_from_sql",
    ):
        fn = _function(tree, name)
        gate = next(n for n in fn.body if isinstance(n, ast.If))
        assert ast.unparse(gate.test).startswith("client is None")
        fn.body = [n for n in fn.body[:fn.body.index(gate)] if not isinstance(n, ast.ImportFrom)
                   or n.module in {"gsuid_core.ai_core.rag.base", "gsuid_core.utils.database.base_models"}]
        fn.body += [gate] + _unsupported("vector operations require an authorized backend")
    _function(tree, "stop_hybrid_collection_tasks").body = _unsupported(
        "shared vector jobs require host lifecycle authority")


def output_store(data, declarations):
    tree = ast.parse(declarations(data, """
import re
from datetime import datetime
from dataclasses import dataclass
from typing import Optional, List, Sequence, Mapping, TypedDict
from sqlmodel import Field, SQLModel, UniqueConstraint, col, select
from sqlalchemy import Column, Text, Index, or_, and_, func
from sqlalchemy.orm import defer
from sqlalchemy.sql import ColumnElement
from sqlalchemy.ext.asyncio import AsyncSession
from gsuid_core.utils.database.base_models import escape_like
from ..rag.qmodels import Distance, Modifier, VectorParams, SparseVectorParams
from plugin_ai import tool_output as _private
from plugin_ai.store import owner as _owner
from plugin_ai.planning import private_session as _session
with_session = _session("ai-output", _check_active, write=True)
with_read_session = _session("ai-output", _check_active, write=False)
_mapped_column = getattr
""", """
_ToolOutputCRUD ToolOutputListItemDict AIToolOutputRecord PersistedHandleCard looks_like_handle_card
_BOILERPLATE_LINE_RE _RESULT_START_RE _DISCLAIMER_MARKERS _BARE_URL_LINE_RE _INLINE_META_LINE_RE
_is_boilerplate_line extract_persist_title extract_info_summary extract_inline_head rrf_fuse
TOOL_OUTPUT_COLLECTION TOOL_OUTPUT_DENSE TOOL_OUTPUT_SPARSE ARTIFACT_COLLECTION ARTIFACT_DENSE ARTIFACT_SPARSE
_dense_vectors_config _sparse_vectors_config tool_output_vectors_config tool_output_sparse_config
artifact_vectors_config artifact_sparse_config _ensure_hybrid_collection _search_hybrid_collection
ensure_tool_output_collection index_tool_output_chunks search_tool_outputs delete_tool_output_index
ensure_artifact_collection index_artifact search_artifacts_hybrid stop_hybrid_collection_tasks
backfill_artifact_vectors_from_sql backfill_tool_output_vectors_from_sql
"""))
    insert = _function(_function(tree, "_ToolOutputCRUD"), "batch_insert_data")
    insert.body[:0] = ast.parse("""
rows = list(rows)
for row in rows:
    if type(row) is not cls or row.owner_user_id != _owner(write=True).actor:
        raise _Unsupported("tool output belongs to another owner")
    if row.payload_path:
        _payload(row.payload_path)
""").body
    model = _function(tree, "AIToolOutputRecord")
    for name in ("get_by_hash", "search", "list_admin", "list_admin_dicts"):
        method = _function(model, name)
        offset = int(ast.get_docstring(method) is not None)
        method.body[offset:offset] = ast.parse("""
if owner_user_id and owner_user_id != _owner().actor:
    raise _Unsupported("tool output query belongs to another owner")
""").body
    for name in ("delete_by_ids", "delete_by_root_task_ids", "delete_expired"):
        method = _function(model, name)
        method.decorator_list[-1] = ast.parse("_private.delete_session(_check_active)", mode="eval").body
        unlink, = (n for n in method.body if isinstance(n, ast.Assign) and isinstance(n.value, ast.Await))
        call = unlink.value.value
        assert ast.unparse(call.func) == "_unlink_rows_payloads"
        call.func = ast.parse("_private.stage_removal", mode="eval").body
        call.args.insert(0, ast.Name("session", ast.Load()))
        unlink.value = call
    for name in ("list_admin", "list_admin_dicts"):
        for call in ast.walk(_function(model, name)):
            # SQLite's authorizer needs a column read. The primary key is never null.
            if isinstance(call, ast.Call) and ast.unparse(call.func) == "func.count":
                call.args = [ast.parse("col(cls.id)", mode="eval").body]
    _models(tree, "ai-output", "SQLModel")
    model.bases.insert(0, ast.Name("_ToolOutputCRUD", ast.Load()))
    _disabled_vectors(tree)
    return tree


def output_helper(data, declarations):
    tree = ast.parse(declarations(data, """from __future__ import annotations
import re, hashlib, uuid, asyncio
from datetime import datetime, timedelta
from typing import Any, Optional
from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.models import Event
from plugin_ai import tool_output as _private
from ..memory.scope import scope_key_for_conversation
from .models import AIAgentTask
from .tool_output_store import (
    AIToolOutputRecord, PersistedHandleCard, extract_inline_head, looks_like_handle_card,
    extract_info_summary, extract_persist_title,
)
""", """
_SECRET_RES _MIN_PERSIST_CHARS _MIN_SEARCH_PERSIST_CHARS _SEARCH_ERROR_PREFIXES _INLINE_MAX _TTL_DAYS
_FOLD_PRIVATE _FOLD_GROUP _FOLD_CAPABILITY _INLINE_HEAD_MAX _SKIP_PERSIST_TOOLS
sanitize_for_persist content_sha256 _tool_skips_persist fold_threshold should_persist_tool_return
should_fold_for_model _is_valid_scope_key _merge_scope_fallback _scope_from_ev is_searchish_tool
payload_is_long_structured _persona_name_for_session fold_card_for_main_prompt _card_for_record
persist_tool_return persist_subagent_result _REMEMBER_FACT_TRUNC _SKIP_SHORT_FACT_TOOLS
_remember_short_tool_fact persist_and_fold_tool_return _write_record _index_chunks_safe
_distill_to_cognition schedule_persist_tool_return
"""))
    persist = _function(tree, "persist_tool_return")
    persist.body[1:1] = ast.parse("_private.check_event(ev)").body
    short = _function(tree, "_remember_short_tool_fact")
    short.body[-1:-1] = ast.parse("_private.check_event(ev)\n_private.check_record(owner, cog_scope)").body
    write = _function(tree, "_write_record")
    write.body[:0] = ast.parse("_private.check_record(owner_user_id, cog_scope_key)").body
    index = len(_until(write, "from gsuid_core.ai_core.time_display"))
    write.body[index:index] = ast.parse("_private.check_index()").body
    # The worker owns exclusive file creation and rollback. Keep the native
    # UNIQUE-conflict lookup, including its owner, scope and tool predicates.
    write.body = [n for n in write.body if not ast.unparse(n).startswith("if payload_inline is None:")]
    insert = next(n for n in write.body if isinstance(n, ast.Try))
    insert.body = ast.parse("await _private.insert_record(rec, clean)").body
    for block in ast.walk(insert):
        if isinstance(block, (ast.ExceptHandler, ast.If)):
            block.body = [n for n in block.body if not ast.unparse(n).startswith("if payload_path:")]
    # FTS runs inline already. Finish the original cognition updates on this
    # same task while its binding is still valid, including FACT edges.
    job = write.body[-2]
    assert ast.unparse(job.value.func) == "asyncio.create_task"
    job.value = ast.Await(job.value.args[0])
    schedule = _function(tree, "schedule_persist_tool_return")
    schedule.body = _until(schedule, "async def _job") + _unsupported(
        "detached tool persistence requires a host worker")
    subagent = _function(tree, "persist_subagent_result")
    subagent.body = _until(subagent, "root =") + _unsupported(
        "subagent journals require a host execution grant")
    return tree
