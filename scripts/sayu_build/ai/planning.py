"""Build pinned private task trees, artifact tools and local execution helpers."""

import ast
from copy import deepcopy

from sayu_build.ai.store import _models
from current_reference import COMMIT, REFERENCE
from sayu_build.sign import verified_source


DIGESTS = {
    "planning/context.py": "205a8dff7e3ec29dd31882e13075871a3f6a1ee08673d9aace8cdbf1bcb70231",
    "planning/pocket_planner.py": "79b1b0fa02161895fc7c1bb6e7dc199a8316851096dc0696048ad49c1d873abb",
    "capability_agents/evaluator.py": "b57d459774686512f65d6a3a8e7098b3e90203db215f60c60eecd18ac5d3a124",
    "agent_run/mixin.py": "d1edf8a1e2127ed110ecf9154fc0b4f150a3931942bcc5529b8194d97993e48e",
    "agent_run/orchestrator.py": "1e6cf0bd080059dad5d902f3a636700ac9daa31fe3648019490fd555759cb4c5",
    "agent_run/prepare.py": "37ed8741713511e307e35185a3cf967c93763c336bc8d95cb79494c18f2a7c7e",
    "agent_run/speech_policy.py": "67077a1e182b1a49e6d3781293a2d32f4518b5c81101fb562f1dd848535cf48a",
    "thinking.py": "66e6e30671bcbe9853c9414d6ba853bca79fa8a53fc1e424b078b67c4c9436dd",
    "control/delegation.py": "003112ad67437f1246ba2d176965a5f2d64e74d9237dcf67c17ec5140ad71b5a",
    "buildin_tools/control_tools.py": "a6aa8c8eb522db77a94473567a351765a19cf0611ff771c59948e349880b108a",
    "agent_run/support.py": "27bffe940ca28882cd883000f65ee5b2608452a9ace92aada04a74760586ce25",
    "planning/kanban_executor.py": "07005fa566a97c92dd8bb178b06c2597f2488af3c525bea0f389c111487bc380",
    "capability_agents/profiles.py": "08bd7c1d4a0f28197408dbf290ef8355dea4801bbabeb17960d820682a5a63da",
    "capability_agents/persistence.py": "6ca1507b035ee742cab450ab3a50bf4acd5d9ed721b5f51d6e3209b31192a3a4",
    "capability_agents/delegation_contracts.py": "672ab38c5697214b2713c7d33b10b6bbb597867593b431c385ae6985eb0f78d2",
    "wall_clock.py": "6b449ce0e0d11e97b4c7518c0d2b84b1ff787c04a000bfd40657c5eb84ae2dd2",
    "planning/models.py": "9ee29cf5ddbc16327e0c3fd64e5ef3a1455292fccfb56481e98635030f1e3154",
    "planning/trigger.py": "590080e0860b8fc90475f3e88fcdeb3290264d133f4ae28d44b6415bc3aa5077",
    "planning/resolver.py": "32257cff2c5699f865849a116e38cd27a644f49dac7fca4c5fd7f6b8f52fed1a",
    "planning/kanban.py": "7fb9ddbd3167d94523184686dfc978e31d5f82828a170fc12f81c7efb9c91d86",
    "planning/kanban_tools.py": "fda8d2217470f5ae5b2f3af128305c5f5df3e19e6e2b18097d3c55d899b3e63d",
    "planning/workspace.py": "1921625d436cd4b9fda0f69b2f51ef870f1c713c83672e16d00a4beab845468c",
    "planning/tool_output_store.py": "13eef9420755b61c810fa3004e58bba96a00713dfd1c1ebdb36cef1eda514e9a",
    "budget/__init__.py": "499c0b2e49728ab1e28f94d1fb44381619e1f7ce64a0168c7ebf82a3ff014e7d",
    "budget/manager.py": "fed7930e52c9a673f702e98a5578f11dce4e3078363615bf84a4ecadb0278af8",
    "budget/config.py": "545cfe98d975a432c57b67dda01d2174b524320e3d280b4e548e870fd2f8ef53",
    "budget/models.py": "5fddf42b34f07ef1baf29bb68820e218af6ef6a6c13f5bba2b58747453722361",
    "agent_run/state.py": "7f5c68ab6eed7e58507c23a2a1b023becfd7fadfd303cd1740db12f1b8ac689c",
    "agent_run/__init__.py": "d80f7cd5c128934446f99dddea2ccdebeee01a2d1ca8e44bd11bbc57dfbbbbd7",
    "agent_run/host.py": "830b038a9735855c10bf662691757c74ed25422dd7520156af67537dda5ac3e6",
    "agent_run/guards.py": "c1a73dd67dc0d50621ad4da41e1a711125ab9ef4a85a31687666dd616fd9b8f1",
}


def _source(path):
    return verified_source(REFERENCE, "gsuid_core/ai_core/" + path, DIGESTS[path], commit=COMMIT)


def _get(tree, name):
    return next(n for n in tree.body if getattr(n, "name", "") == name)


def _reject(reason):
    return ast.parse(f"raise _Unsupported({reason!r})").body


def _private_models(data, partition, base):
    tree = ast.parse(data)
    if partition == "ai-planning":
        # Never expose the native payload deletion routines. They unlink
        # arbitrary paths supplied by an ORM row.
        tree.body = [n for n in tree.body if getattr(n, "name", "") != "_purge_artifact_payload"]
        artifacts = _get(tree, "AIAgentArtifact")
        artifacts.body = [n for n in artifacts.body if getattr(n, "name", "") not in {
            "delete_expired", "_delete_expired_tx",
        }]
        create = _get(_get(tree, "AIAgentTask"), "create_task")
        create.body[:0] = ast.parse("""
_check_routing(owner_user_id, scope_key, bot_id, kwargs.get("bot_self_id"), kwargs.get("group_id"))
_check_fields(kwargs)
""").body
        crud = _get(tree, "_PlanCRUD")
        _get(crud, "update_data_by_data").body[:0] = ast.parse("""
if cls is AIAgentTask:
    if {"owner_user_id", "scope_key", "bot_id", "bot_self_id", "group_id"}.intersection(update_data):
        raise _Unsupported("task ownership cannot be transferred")
    _check_fields(update_data)
if cls is AIAgentArtifact and update_data.get("payload_path"):
    _payload(update_data["payload_path"])
""").body
        _get(crud, "batch_insert_data").body[:0] = ast.parse("""
rows = list(rows)
for row in rows:
    if type(row) is not cls:
        raise _Unsupported("unexpected planning row")
    if cls is AIAgentTask:
        _check_routing(row.owner_user_id, row.scope_key, row.bot_id, row.bot_self_id, row.group_id)
        _check_fields(vars(row))
    if cls is AIAgentArtifact and row.payload_path:
        _payload(row.payload_path)
""").body
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module == "gsuid_core.utils.database.base_models":
            node.names = [alias for alias in node.names if alias.name not in {
                "with_session", "with_read_session", "_mapped_column"
            }]
    tree.body[:0] = ast.parse(f"""
from plugin_ai.planning import (
    check_routing as _check_routing, check_task_fields as _check_fields, checked_payload as _payload,
    private_session as _session,
)
from gsuid_core.ai_core import check_active as _active
with_session = _session({partition!r}, _active, write=True)
with_read_session = _session({partition!r}, _active, write=False)
_mapped_column = getattr
""").body
    _models(tree, partition, base)
    if partition == "ai-planning":
        for name in ("AIAgentTask", "AIAgentTaskLog", "AIAgentArtifact"):
            _get(tree, name).bases.insert(0, ast.Name("_PlanCRUD"))
    return ast.unparse(tree).encode()


class _ManualTree(ast.NodeTransformer):
    """Only state transitions are possible. No scheduler jobs or live model
    invocations can have been started on these private rows.
    """

    def visit_ImportFrom(self, node):
        if node.module in {"kanban_executor", "recurring", "gsuid_core.utils.database.base_models"}:
            return None
        return node

    def visit_Expr(self, node):
        if isinstance(node.value, ast.Call) and getattr(node.value.func, "id", "") in {
            "cancel_running_node", "cancel_running_root", "_drop_not_before_job",
            "_drop_subtask_recurring_job", "_rearm_not_before_job", "unschedule_template",
        }:
            return None
        return node

    def visit_If(self, node):
        self.generic_visit(node)
        if not node.body and not node.orelse:
            return None
        return node

    visit_For = visit_If


def _kanban(data):
    tree = ast.parse(data)
    exclude = {
        "arm_template", "arm_recurring_subtask", "disarm_template", "disarm_subtask_template",
        "clone_tree_for_fire", "clone_subtask_for_fire", "list_armed_subtask_templates", "list_armed_templates",
        "_drop_not_before_job", "_drop_subtask_recurring_job", "_rearm_not_before_job", "_unlink_artifact_file",
        "hard_delete_task_tree", "bulk_delete_task_trees", "recover_zombie_subtasks", "request_subtask_approval",
        "approve_subtask",
    }
    tree.body = [n for n in tree.body if getattr(n, "name", "") not in exclude]
    _ManualTree().visit(tree)
    tree.body[:0] = ast.parse("""
from plugin_ai.planning import planning_session as _session, check_task_fields as _check_fields
""").body
    create = _get(tree, "create_kanban_tree")
    index = next(i for i, n in enumerate(create.body) if isinstance(n, ast.Assign) and n.targets[0].id == "routing")
    create.body[index:index] = ast.parse("""
if recurring_trigger:
    raise _Unsupported("recurring templates require a task scheduler")
for item in subtasks:
    _check_fields(item)
""").body
    for fn in tree.body:
        if not isinstance(fn, ast.AsyncFunctionDef):
            continue
        for n in ast.walk(fn):
            if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "async_maker":
                write = fn.name in {"mark_subtask_running", "_pause_tree_nodes_atomic"}
                n.func = ast.Name("_session")
                n.keywords.append(ast.keyword(arg="write", value=ast.Constant(write)))
            if isinstance(n, ast.If):
                test = ast.unparse(n.test)
                if test in {"root.recurring_trigger", "deps_satisfied_for(child, siblings)"}:
                    n.body = _reject("recurring templates require a task scheduler")
                if "task.respawn_count >= respawn_limit" in test:
                    n.body = _reject("retry limit requires a host approval workflow")
    validate = deepcopy(_get(tree, "resume_task_tree"))
    validate.name = "_validate_resume"
    lock = next(n for n in validate.body if isinstance(n, ast.AsyncWith))
    index = next(i for i, n in enumerate(lock.body) if isinstance(n, ast.If) and
                 ast.unparse(n.test) == "root.status != 'paused'")
    lock.body[index + 1:] = _reject("resumption requires a host task runner")
    tree.body.append(validate)
    return ast.unparse(tree).encode()


def _workspace(data, declarations):
    tree = ast.parse(declarations(data, """from __future__ import annotations
import os, re
from collections.abc import Sequence
from pathlib import Path
from datetime import datetime, timedelta
from gsuid_core.data_store import core_path
from gsuid_core.i18n import t
from gsuid_core.logger import logger
from .models import AIAgentTask, AIAgentArtifact
from .runtime import PlanRunContext, get_plan_context
from plugin_ai.store import owner as _owner
from plugin_ai.planning import workspace as _workspace, prepare_workspace as _prepare, checked_payload as _payload
""", """
_EXT_TO_MIME INLINE_PAYLOAD_LIMIT DEFAULT_TTL_DAYS task_workspace_root ensure_workspace put_artifact
_remember_and_index_artifact
_BLOCKED_ARTIFACT_EXTS _EXTRA_BLOCKED_SUFFIXES _SAFE_ENV_TEMPLATES _PROTECTED_HOST_FILENAMES
_PROTECTED_HOST_JSON_SUFFIXES _PROTECTED_HOST_DIR_NAMES _SENSITIVE_DATA_SUBDIRS
_PROTECTED_DATA_TOP_DIRS _PROTECTED_AI_SUBDIRS _is_inside _is_blocked_env_name
validate_raw_path_syntax is_protected_host_path
"""))
    _get(tree, "task_workspace_root").body = ast.parse("return _workspace(root_task_id, task_id)").body
    _get(tree, "ensure_workspace").body[:0] = ast.parse("_owner(write=True)").body
    put = _get(tree, "put_artifact")
    # Preserve both file and text registration, with no external path import,
    # no untrusted file copy, and no detached index tasks.
    files = put.body[6]
    suffix = next(i for i, n in enumerate(files.body) if isinstance(n, ast.Assign) and n.targets[0].id == "suffix")
    files.body[:suffix] = ast.parse("""
src = _payload(file_path, workspace)
if not src.is_file():
    return None
""").body
    put.body[4:6] = ast.parse("workspace = await _prepare(plan_ctx)").body
    target = next(n for n in ast.walk(put) if isinstance(n, ast.Expr) and isinstance(n.value, ast.Call)
                  and getattr(n.value.func, "attr", "") == "write_text")
    target.value.func.value = ast.parse("_payload(target, workspace)", mode="eval").body
    # Keep the native cognition write. The worker has no external search server.
    remember = _get(tree, "_remember_and_index_artifact")
    branch = next(n for n in remember.body if isinstance(n, ast.Try))
    index = next(i for i, n in enumerate(branch.body) if isinstance(n, ast.AsyncFunctionDef))
    branch.body[index:] = []
    return ast.unparse(tree).encode()


def _cache(tree):
    # The native maps already separate user IDs. Add the active conversation
    # and adapter, otherwise the same string ID could expose a previous goal.
    names = {"_RECENT_EVALUATIONS_BY_OWNER", "_REGISTER_KANBAN_RECENT", "_REGISTER_KANBAN_REJECT_REASONS"}
    tree.body = [n for n in tree.body if not isinstance(n, ast.AnnAssign)
                 or getattr(n.target, "id", "") not in names]
    tree.body.extend(ast.parse("""
from plugin_ai.planning import partition_key as _partition
_partitions = {}
def _bucket(name):
    return _partitions.setdefault((_partition(), name), {})
""").body)
    class Rebind(ast.NodeTransformer):
        def visit_Name(self, node):
            if node.id in names:
                return ast.parse(f"_bucket({node.id!r})", mode="eval").body
            return node
    return ast.unparse(Rebind().visit(tree)).encode()


def _evaluator(data):
    tree = ast.parse(data)
    tree.body.extend(ast.parse("from plugin_ai.planning import register_profile as register_agent_node").body)
    for name in ("record_evaluation", "list_recent_evaluations_for_owner"):
        fn = _get(tree, name)
        key = "result.owner_user_id" if name == "record_evaluation" else "owner_user_id"
        fn.body[:0] = ast.parse(f"""
if {key} != _partition()[1]:
    raise _Unsupported("evaluation belongs to another owner")
""").body
    for n in ast.walk(_get(tree, "evaluate_capability")):
        if isinstance(n, ast.Try):
            n.handlers.insert(0, ast.ExceptHandler(type=ast.Name("_Unsupported"), body=[ast.Raise()]))
    return _cache(tree)


def _tools(data, declarations):
    tree = ast.parse(declarations(data, """from __future__ import annotations
import re, json, time
from typing import Any, Dict, List, Optional
from pydantic import Field, BaseModel
try:
    from pydantic_ai import RunContext
except ModuleNotFoundError:
    pass
from gsuid_core.i18n import t as i18n_t
from gsuid_core.logger import logger
from gsuid_core.ai_core.models import ToolContext
from gsuid_core.ai_core.register import ai_tools
from plugin_ai.cognition import check_context as _check_context
from ..capability_agents.evaluator import _FUZZY_MIN_OVERLAP
from . import kanban
from .models import AIAgentTask, AIAgentArtifact, RecurringStatus
from .runtime import PlanRunContext, get_plan_context
from .trigger import TriggerMeta, normalize_trigger_source
from .resolver import resolve_task_ref
from .workspace import put_artifact
""", """
_CAP _RES_ID_RE visible_to_capability_only KanbanSubtaskSpec evaluate_agent_mesh_capability register_kanban_task
_REGISTER_KANBAN_WINDOW_SEC _REGISTER_KANBAN_LIMIT_IN_WINDOW _REGISTER_KANBAN_SAME_EVAL_EXEMPT
_REGISTER_KANBAN_SAME_EVAL_LIMIT _REGISTER_KANBAN_REASON_KEEP _record_register_reject _diagnose_register_loop
_resolve_subtask respawn_subtask fail_task_tree artifact_put artifact_get artifact_list artifact_get_recent
extract_res_ids _artifact_access_allowed _resolve_root_task_id _format_artifact list_my_kanban_tasks
pause_my_kanban_tree resume_my_kanban_tree _resolve_root_from_subtask __all__
"""))
    for fn in tree.body:
        if not isinstance(fn, ast.AsyncFunctionDef) or fn.name.startswith("_"):
            continue
        # Keep no-event, malformed spec and unknown-task responses. Block
        # BEFORE changing state when success promises a new execution.
        stop = {"register_kanban_task": 18, "respawn_subtask": 9, "resume_my_kanban_tree": 9}.get(fn.name)
        if fn.name == "resume_my_kanban_tree":
            fn.body[7].value.value.func.attr = "_validate_resume"
        if stop:
            fn.body[stop:] = _reject("task evaluation or dispatch requires a host agent runner")
        i = int(ast.get_docstring(fn) is not None)
        fn.body[i:i] = ast.parse("if ctx.deps.ev is not None: _check_context(ctx)").body
    return _cache(tree)


def _output(data, declarations):
    tree = ast.parse(declarations(data, """from __future__ import annotations
from pathlib import Path
from plugin_ai.planning import checked_payload as _payload
""", "is_raster_image_mime format_paginated_body format_payload_paginated load_payload_text"))
    for n in ast.walk(tree):
        if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "Path":
            n.func.id = "_payload"
    return ast.unparse(tree).encode()


def _profiles(data, declarations):
    tree = ast.parse(declarations(data, """from __future__ import annotations
import json
from typing import Any, Dict, List, Literal, Optional, TypedDict
from pathlib import Path
from gsuid_core.ai_core import check_active
from gsuid_core.ai_core.agent_node import (
    AgentNode, TASK_BASICS_PACK, get_node, unregister_agent_node,
)
from plugin_ai.planning import register_profile as register_agent_node
from gsuid_core.data_store import AI_CORE_PATH
from gsuid_core.i18n import t
from gsuid_core.logger import logger
from plugin_ai.catalog import CatalogFiles
_PERSIST_DIR = AI_CORE_PATH / "capability_agents"
_profiles = CatalogFiles(_PERSIST_DIR, check_active)
_profile_path = _profiles.path
_overlay = CatalogFiles(_PERSIST_DIR / "mcp", check_active)
_mcp_overlay_path = _overlay.path
""", """
ProfileSource ProfileSourceWithMissing MCPNodeOverlay AgentNodeDTO _node_to_dto _dto_to_node load_mcp_overlay
save_mcp_overlay delete_mcp_overlay
is_user_profile get_profile_source export_all_profiles_as_dto get_profile_as_dto
save_user_profile delete_user_profile load_user_profiles
"""))
    _get(tree, "save_mcp_overlay").body[1:] = ast.parse(
        "return _overlay.save_overlay(node_id, overlay)"
    ).body
    _get(tree, "delete_mcp_overlay").body[1:] = ast.parse(
        "return _overlay.delete_overlay(node_id)"
    ).body
    save = _get(tree, "save_user_profile")
    save.body[5:-2] = ast.parse("""
with _profiles.open(path, "w", encoding="utf-8") as stream:
    json.dump(payload, stream, ensure_ascii=False, indent=2)
""").body
    save.body[1:1] = ast.parse("_profiles._write(_profile_path(node.node_id))").body
    delete = _get(tree, "delete_user_profile")
    delete.body[1:1] = ast.parse("_profiles._write(_profile_path(node_id))").body
    load = _get(tree, "load_user_profiles")
    load.body[1:1] = ast.parse("_profiles._write(_profile_path('profile'))").body
    loop = next(n for n in load.body if isinstance(n, ast.For))
    loop.body[:0] = ast.parse("path = _profile_path(path.stem)").body
    return ast.unparse(tree).encode()


def _delegation(data, declarations):
    tree = ast.parse(declarations(data, """from __future__ import annotations
from gsuid_core.ai_core.models import ToolContext
from gsuid_core.ai_core.register import ai_tools
from gsuid_core.ai_core.control.delegation import await_delegation, format_delegation
from plugin_ai.cognition import check_context as _check_context
try:
    from pydantic_ai import RunContext
except ModuleNotFoundError:
    pass
""", "_MAX_WAIT_SEC check_delegation"))
    fn = _get(tree, "check_delegation")
    fn.body[1:1] = ast.parse("_check_context(ctx)").body
    # This package has no dispatch worker. Keep the exact receipt for a
    # finished row without a tracked delivery, never claim it was sent.
    terminal = next(n for n in fn.body if isinstance(n, ast.If) and ast.unparse(n.test) == "deleg.is_terminal")
    done = next(n for n in terminal.body if isinstance(n, ast.If))
    terminal.body = [done]
    done.body = done.body[-2:]
    done.orelse = []
    return ast.unparse(tree).encode()


def _run_types(data):
    # Only annotation imports depend on the inference SDK.
    tree = ast.parse(data)
    for n in tree.body[:]:
        if isinstance(n, ast.ImportFrom) and n.module.startswith(("pydantic_ai", "gsuid_core")):
            tree.body.remove(n)
    return ast.unparse(tree).encode()


def _budget(data):
    tree = ast.parse(data)
    tree.body = [n for n in tree.body if getattr(n, "name", "") != "_budget_prune_job"
                 and getattr(n, "module", "") != "gsuid_core.aps"]
    tree.body[:0] = ast.parse("""
from gsuid_core.ai_core import check_active as _active
from plugin_ai.planning import budget_fields as _fields, budget_owner as _owner
from plugin_ai.store import owner as _writer
_ledgers = {}
""").body
    cls = _get(tree, "BudgetManager")
    for name in ("evaluate", "record_usage_scope"):
        fn = _get(cls, name)
        i = int(ast.get_docstring(fn) is not None)
        fn.body[i:i] = ast.parse(f"_owner(user_id, group_id, bot_id, write={name != 'evaluate'})").body
    reset = _get(cls, "reset_scope")
    reset.body[1:1] = ast.parse("_writer(write=True)").body
    tree.body[tree.body.index(cls) + 1:tree.body.index(cls) + 1] = ast.parse(
        "_fields(BudgetManager, _ledgers, _active)"
    ).body
    return ast.unparse(tree).encode()


def _guards(data, declarations):
    tree = ast.parse(declarations(data, """from __future__ import annotations
from dataclasses import dataclass
from gsuid_core.i18n import t as i18n_t
from gsuid_core.logger import logger
from .. import output_gate
from ..control import angle_guard as angle_bracket_guard
from ..control.lines import (
    THRASH_FUSE_NUDGE as _THRASH_FUSE_NUDGE, TOOL_FAIL_FUSE_NUDGE, BACKGROUND_TOOL_PENDING_PREFIX,
    ASYNC_DISPATCH_ACK_NUDGE, ASYNC_DISPATCH_SILENCE_NUDGE,
)
from ..protocol_text import is_silence_marker, remainder_after_protocol_tags
from ..capability_agents.delegation_contracts import (
    DELEGATION_INFLIGHT_KEY as _DELEGATION_INFLIGHT_KEY,
    tool_return_is_delegation_refusal as _tool_return_is_delegation_refusal,
    receipt_has_rendered_image as _receipt_has_rendered_image,
    POST_TOOL_FAIL_CONTRACT as _POST_TOOL_FAIL_CONTRACT,
    POST_TOOL_OUTPUT_CONTRACT as _POST_TOOL_OUTPUT_CONTRACT,
    POST_TOOL_FAIL_CONTRACT_CAPABILITY as _POST_TOOL_FAIL_CONTRACT_CAPABILITY,
    POST_TOOL_OUTPUT_CONTRACT_CAPABILITY as _POST_TOOL_OUTPUT_CONTRACT_CAPABILITY,
    POST_TOOL_FAIL_CONTRACT_RENDER as _POST_TOOL_FAIL_CONTRACT_RENDER,
    POST_TOOL_OUTPUT_CONTRACT_RENDER as _POST_TOOL_OUTPUT_CONTRACT_RENDER,
    POST_TOOL_OUTPUT_CONTRACT_RENDER_NO_EMBED as _POST_TOOL_OUTPUT_CONTRACT_RENDER_NO_EMBED,
    post_tool_contracts_for as _post_tool_contracts_for,
    web_search_delegate_line as _web_search_delegate_line,
)
from .state import RunOnceState, _require_context
from .support import (
    _update_thrash_streak_for_response, thrash_limit_for, _CIRCUIT_BREAKER_CREATE_BY,
    _tool_return_is_async_pending, _tool_return_looks_failed, canonical_tool_call, record_output_block,
    _HARD_BLOCK_FAIL_CREATE_BY, _INTERACTIVE_CREATE_BY,
)
from .speech_policy import content_is_render_candidate, turn_needs_async_ack
""", """
_MAX_TOOL_CALLS_PER_RESPONSE _BACKGROUND_INFLIGHT_KEY DeliveryGuard ToolCircuitBreaker ToolReturnSummary
_CAPABILITY_DELIVERY_TOOLS _is_background_tool_pending
"""))
    for cls in (_get(tree, "DeliveryGuard"), _get(tree, "ToolCircuitBreaker")):
        cls.body = [n for n in cls.body if getattr(n, "name", "") not in {
            "process_tool_returns", "process_gated_text_part",
        }]
        for method in cls.body:
            if not isinstance(method, ast.FunctionDef):
                continue
            i = int(ast.get_docstring(method) is not None)
            method.body[i:i] = ast.parse("_check_active()").body
            if method.name in ("inject_request_contracts", "maybe_inject_thrash_fuse", "inject_post_return_nudges"):
                method.body[i+1:i+1] = ast.parse("from pydantic_ai.messages import UserPromptPart, ToolReturnPart").body
            if method.name == "sanitize_and_cap_response":
                method.body[i+1:i+1] = ast.parse("""
from pydantic_ai.messages import ToolCallPart
from ..thinking import _split_embedded_thinking
from ..history_compact import (
    normalize_escaped_control_tags_in_parts, _sanitize_tool_call_artifacts_in_parts,
    _canonicalize_tool_call_args_in_parts,
)
""").body
    return ast.unparse(tree).encode()


def _mixin():
    def method(path, name):
        return next(n for n in ast.walk(ast.parse(_source("agent_run/" + path))) if getattr(n, "name", "") == name)

    run = method("orchestrator.py", "_execute_run_once")
    run.body[3:] = _reject("model execution requires a host runner")
    budget = method("prepare.py", "_run_once_budget_gate")
    # A refused owner check must not be treated as a transient DB failure.
    for n in ast.walk(budget):
        if isinstance(n, ast.Try):
            n.handlers.insert(0, ast.ExceptHandler(type=ast.Name("_Unsupported"), body=[ast.Raise()]))
        if isinstance(n, ast.If) and "st.bot is not None" in ast.unparse(n.test):
            n.body = _reject("budget notification requires a host route")
    for fn in (run, budget):
        fn.body[1:1] = ast.parse("_check_active()").body
    tree = ast.parse("""from __future__ import annotations
from sqlalchemy.exc import SQLAlchemyError
from gsuid_core.i18n import t as i18n_t
from gsuid_core.logger import logger
from ..gate import require_ai_enabled
from .state import BUDGET_GATE_PASS
""")
    cls = method("mixin.py", "RunOnceMixin")
    cls.bases = []
    cls.body.extend((run, budget))
    tree.body.append(cls)
    return ast.unparse(tree).encode()


def _run_helpers(files, emit, declarations):
    prefix = "plugin_ai_resources/"
    files[prefix + "agent_run/support.py"] += b"\n" + declarations(
        _source("agent_run/support.py"), "import json", """
_THRASH_SAME_TOOL_LIMIT _INTERACTIVE_CREATE_BY _CIRCUIT_BREAKER_CREATE_BY _canonical_tool_args _HARD_BLOCK_FAIL_CREATE_BY
canonical_tool_call thrash_limit_for _update_thrash_streak_for_response record_output_block
_tool_return_is_async_pending _tool_return_looks_failed
""")
    files[prefix + "thinking.py"] = b"from __future__ import annotations\n" + files[prefix + "thinking.py"]
    files[prefix + "thinking.py"] += b"\n" + declarations(
        _source("thinking.py"), "from typing import List, Set, Sequence",
        "_dedupe_thinking_parts _split_embedded_thinking"
    )
    emit("agent_run/speech_policy.py", _source("agent_run/speech_policy.py"))
    emit("agent_run/guards.py", _guards(_source("agent_run/guards.py"), declarations))
    emit("agent_run/mixin.py", _mixin())
    emit("agent_run/__init__.py", _source("agent_run/__init__.py"))


def add_planning_api(files, declarations, guarded):
    def emit(path, data):
        key = "plugin_ai_resources/" + path
        files[key.rpartition("/")[0] + "/"] = b""
        body = guarded(data, path)
        compile(body, path, "exec")
        files[key] = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt.\n".encode() + body

    profiles = ast.parse(_source("capability_agents/profiles.py"))
    for stmt in profiles.body:
        if isinstance(stmt, ast.ImportFrom) and stmt.module == "gsuid_core.ai_core.agent_node":
            stmt.names = [a for a in stmt.names if a.name != "register_agent_node"]
    profiles.body.extend(ast.parse("from plugin_ai.planning import register_profile as register_agent_node").body)
    emit("capability_agents/profiles.py", ast.unparse(profiles).encode())
    emit("capability_agents/evaluator.py", _evaluator(_source("capability_agents/evaluator.py")))
    for path in ("wall_clock.py", "capability_agents/delegation_contracts.py",
                 "planning/context.py", "planning/pocket_planner.py",
                 "planning/resolver.py", "planning/trigger.py", "control/delegation.py"):
        emit(path, _source(path))
    for path in ("agent_run/state.py", "agent_run/host.py"):
        emit(path, _run_types(_source(path)))
    _run_helpers(files, emit, declarations)
    emit("budget/models.py", _private_models(_source("budget/models.py"), "ai-budget", "BaseIDModel"))
    emit("budget/manager.py", _budget(_source("budget/manager.py")))
    emit("budget/config.py", _source("budget/config.py"))
    emit("budget/__init__.py", _source("budget/__init__.py"))
    emit("capability_agents/persistence.py", _profiles(_source("capability_agents/persistence.py"), declarations))
    files["plugin_ai_resources/capability_agents/__init__.py"] += (
        b"from .persistence import save_user_profile, load_user_profiles, delete_user_profile\n"
        b"from .profiles import register_builtin_profiles\n"
    )
    emit("planning/models.py", _private_models(_source("planning/models.py"), "ai-planning", "SQLModel"))
    emit("planning/kanban.py", _kanban(_source("planning/kanban.py")))
    emit("planning/workspace.py", _workspace(_source("planning/workspace.py"), declarations))
    emit("planning/kanban_tools.py", _tools(_source("planning/kanban_tools.py"), declarations))
    emit("planning/tool_output_store.py", _output(_source("planning/tool_output_store.py"), declarations))
    emit("planning/kanban_executor.py", declarations(
        _source("planning/kanban_executor.py"), "from __future__ import annotations", "select_delivery_artifacts"
    ))
    emit("planning/delegation_tools.py", _delegation(_source("buildin_tools/control_tools.py"), declarations))
    control = "plugin_ai_resources/buildin_tools/control_tools.py"
    files[control] = files.get(control, b"") + b"\nfrom ..planning.delegation_tools import check_delegation\n"
