"""Build local, permission-aware tool discovery from the pinned GsCore registry."""

import ast

from current_reference import COMMIT, REFERENCE
from sayu_build.sign import verified_source


DIGESTS = {
    "rag/tools.py": "949192cfd40d0d41c1ca6a17b6c3d8af0aa4a9f72fd36ed87c662df75d3d7fdc",
    "buildin_tools/dynamic_tool_discovery.py": "a8088d7b3628c1cff5a65b5e84b5010f913324414726af7f7c9fb37fb3630279",
    "buildin_tools/find_tools_rank.py": "15dc665e0cba709da99f80f42313dec158205415981bf7fd33605b98a5b68a50",
    "agent_run/tools.py": "b99ac27c5eb86da3733a8e76d15bde5b5e2f5e00d8b47a059e61b803ffdbe02e",
    "mcp/node_profile.py": "6d16b25de9a46043c391aaf28962a5f4b8f25a179552011c72e234ae0a2d2799",
}


def _source(path):
    return verified_source(REFERENCE, "gsuid_core/ai_core/" + path, DIGESTS[path], commit=COMMIT)


def _guard_calls(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Await):
            node.value = ast.Call(func=ast.Name(id="_resume"), args=[node.value], keywords=[])
        if isinstance(node, ast.Try) and any(getattr(h.type, "id", "") == "Exception" for h in node.handlers):
            node.handlers.insert(0, ast.ExceptHandler(type=ast.Name(id="_Unsupported"), body=[ast.Raise()]))
    return ast.unparse(tree).encode()


def _local_tools(data):
    from sayu_build.ai.retrieval import bind_tool_index

    # The disabled native API exposes asynchronous shell calls. Synchronous
    # permission predicates must remain real functions even in that mode.
    local = bind_tool_index(data)
    gated = (
        "init_tools_collection", "sync_tools", "search_tools", "search_tools_with_entity_routing",
        "search_tools_by_domain", "get_scope_context_tags", "get_main_agent_tools",
    )
    shell = ["if not ai_enabled():", "    warn_rag_shell()"]
    shell.extend(f"    {name} = shell_attr({name!r})" for name in gated)
    return (local + "\n" + "\n".join(shell)).encode()


def _turns(data, declarations):
    return _guard_calls(ast.parse(declarations(data, """from __future__ import annotations
from dataclasses import dataclass
from typing import Protocol, Sequence
from .. import interaction_scaffold
from ..configs.ai_config import ai_config
from ..register import find_tool_base, get_tools_by_capability_domain
from ..rag.tools import (
    ToolList, _registered_main_tools as get_main_agent_tools, pin_trigger_keyword_hits, align_seeds_to_context_plugin,
    search_tools_with_entity_routing,
)
from ..tool_health import STATE_DRIVEN_FAMILY_DOMAINS
from .support import _capability_exclusive_tool_names
""", """
_PROGRESS_TOOL _PINNED_SESSION_TOOLS _SESSION_TOOL_CEILING _FROZEN_CORE_RETIRED
should_skip_tool_search is_group_send_extra _TURN_SEED_CAP _NamedTool _PRIORITY_SEED_CAP
pick_turn_seed_names _NO_RERANK_RECALL_FLOOR effective_tool_recall_threshold TurnSeedRecall
recall_turn_seeds select_turn_hint_names _KERNEL_NO_FAMILY_CLOSE_DOMAINS complete_kernel_family_names
stabilize_session_tool_names _without_progress_tool tools_by_names build_core_tools
_OFF_ROSTER_HINT_CAP _collect_off_roster_agent_hints
TurnAssemblyPreview preview_main_turn_assembly
""")))


def _discovery(data):
    tree = ast.parse(data)
    tree.body = [item for item in tree.body if not (
        isinstance(item, ast.ImportFrom) and item.module in ("pydantic_ai", "pydantic_ai.tools")
    )]
    tree.body[1:1] = ast.parse("""
from __future__ import annotations
from importlib.util import find_spec as _find_spec
if _find_spec("pydantic_ai") is not None:
    from pydantic_ai import RunContext
    from pydantic_ai.tools import Tool
""").body
    # Misses can contain user text. Tie them to the same lifetime as local
    # history, including authorized conversation tasks without a live delivery.
    tree.body.extend(ast.parse("""
def _gap_counts():
    from plugin_ai.conversation import _background, table
    from plugin_orm import _runtime
    if _background.get() is None and _runtime.history.partition(allow_unbound=True) is None:
        return _unbound_gaps
    return table(__name__, "gaps", {})
""").body)
    for item in tree.body:
        if getattr(item, "name", "") in ("_record_capability_gap", "get_capability_gaps"):
            offset = int(ast.get_docstring(item) is not None)
            item.body[offset:offset] = ast.parse("_CAPABILITY_GAP_COUNTS = _gap_counts()").body
        elif isinstance(item, ast.AnnAssign) and getattr(item.target, "id", "") == "_CAPABILITY_GAP_COUNTS":
            tree.body[tree.body.index(item)] = ast.parse("_unbound_gaps = {}").body[0]
    for node in ast.walk(tree):
        if isinstance(node, ast.keyword) and node.arg == "p0" and ast.unparse(node.value) == "need[:40]":
            node.value = ast.Constant("[private]")
    return _guard_calls(tree)


def add_discovery_api(files, declarations, guarded):
    prefix = "plugin_ai_resources/"
    notice = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt.\n".encode()

    def emit(path, data):
        result = guarded(data, path)
        compile(result, path, "exec")
        files[prefix + path] = notice + result + b"\n"

    # In the native AI-off import hook all of rag.tools becomes async.
    # Synchronous permission predicates must stay synchronous: a coroutine
    # is truthy even for a caller who cannot use the tool.
    shell = prefix + "rag/shell.py"
    tree = ast.parse(files[shell])
    finder = next(item for item in ast.walk(tree) if isinstance(item, ast.FunctionDef) and item.name == "find_spec")
    finder.body[:0] = ast.parse('if fullname == "gsuid_core.ai_core.rag.tools": return None').body
    files[shell] = notice + ast.unparse(tree).encode() + b"\n"
    emit("rag/tools.py", _local_tools(_source("rag/tools.py")))
    emit("agent_run/tools.py", _turns(_source("agent_run/tools.py"), declarations))
    emit("buildin_tools/find_tools_rank.py", _source("buildin_tools/find_tools_rank.py"))
    path = "buildin_tools/dynamic_tool_discovery.py"
    emit(path, _discovery(_source(path)))
    path = "mcp/node_profile.py"
    gate = declarations(_source(path), "", "mcp_hint_allowed_for_turn mcp_desc_origin")
    files[prefix + path] += b"\n" + guarded(_guard_calls(ast.parse(gate)), path) + b"\n"
