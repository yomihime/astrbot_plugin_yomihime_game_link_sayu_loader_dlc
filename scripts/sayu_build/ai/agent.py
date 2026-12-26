"""Plugin-facing agents when GsCore inference is disabled. No host runners."""

import ast

from sayu_build.ai import self as self_api


DIGESTS = {
    **self_api.DIGESTS,
    "gs_agent.py": "bd47ae311f2b706bca34020b509df519362ff4f1cbfabfd8ae80a5f6aaf41791",
    "agent_run/budget_ctx.py": "301ca9df7e9a84b02ff1718d2f344ae3ffb1ecae61541a5704f5af1c3317e47a",
    "history_compact.py": "916310566b246c5774f093cebe49ed1928770189b7255f49392bc18cb779c776",
    "prefix_probe.py": "766bf9591e439ae09624023d461acf69159f154e84f0763d83569efa4bf23862",
    "inbox/state.py": "d3a5cf6a6499e1188b3d85a07d774c9dfe4cd0b4dcf3ff5dfe44896d6db3df44",
    "handle_ai.py": "aac7e6c9c59fdb99335301d4a7d76c981cc617db2e3b68b02f22a786817d652c",
    "image_understand/understand.py": "b15ef0699a0dad2377132113624498910cbb9fff3e35bcead050954f10f3a165",
    "capability_agents/runner.py": "131019cd8d83e6af7246209f191f57101e4ecdb7e71c6edc92ca81dccda68a63",
}


def limited(data, name, count, reason):
    """Keep native validation and disabled-gate behavior before a backend call."""
    tree = ast.parse(data)
    function = next(node for node in tree.body if getattr(node, "name", "") == name)
    function.body[count:] = ast.parse(f"raise _Unsupported({reason!r})").body
    return ast.unparse(tree).encode()


def model_gates(data, declarations):
    methods = declarations(data, "from ..gate import require_ai_enabled",
                           "_build_model_by_full_name get_model_by_full_name get_model_for_task")
    return limited(methods, "_build_model_by_full_name", 1, "model construction requires a host backend")


def _agent(data, declarations):
    agent = next(node for node in ast.parse(data).body if getattr(node, "name", "") == "GsCoreAIAgent")
    agent.bases = []
    keep = set("""
__init__ is_running last_run_sent_visible_reply last_run_sent_image last_run_tool_outcomes last_run_visible_texts
close_session_logger _emit_trace get_assembled_capability_domains append_proactive_assistant_turn
_ensure_system_prompt_in_history extract_history refresh_model_if_changed bind_budget_scope
_session_affinity_id_for rotate_session_affinity_id run
""".split())
    methods = []
    for fn in agent.body:
        if getattr(fn, "name", None) not in keep or any(getattr(d, "id", "") == "overload" for d in fn.decorator_list):
            continue
        keep.remove(fn.name)
        if fn.name == "run":
            fn.body[2:] = ast.parse("raise _Unsupported('agent execution requires a host backend')").body
        elif fn.name == "refresh_model_if_changed":
            fn.body[2:] = ast.parse("raise _Unsupported('model refresh requires a host backend')").body
        elif fn.name in ("extract_history", "append_proactive_assistant_turn", "_ensure_system_prompt_in_history"):
            fn.body = [stmt for stmt in fn.body if not isinstance(stmt, ast.ImportFrom)]
            fn.body[1:1] = ast.parse("""
try:
    from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, SystemPromptPart
    from .history_compact import compact_session_history, _first_real_user_prompt_part
except ImportError as exc:
    raise _Unsupported("agent message history requires the plugin's PydanticAI dependency") from exc
""").body
        fn.body.insert(0, ast.parse("_check_active()").body[0])
        methods.append(fn)
    if keep:
        raise ValueError(f"unresolved agent methods: {sorted(keep)}")
    agent.body = methods
    public = declarations(data, """from __future__ import annotations
import asyncio, time, uuid
from gsuid_core.logger import logger
from gsuid_core.i18n import t as i18n_t
from .configs.ai_config import ai_config
from .configs.models import get_model_for_task, get_config_name_for_task, get_model_fingerprint_for_task
from .configs.request_headers import new_session_affinity_id
from .configs.task_kinds import capability_agent_task_kind
from .agent_run.budget_ctx import budget_scope_from_event as _budget_scope_from_event
from .agent_run.support import TraceKind, _MAIN_PERSONA_CREATE_BY
from .gate import require_ai_enabled
from plugin_ai import LocalAgentLog as AISessionLogger
""", "_SCOPE_SEG_CODE _HISTORY_TRIM_RATIO _MAIN_SESSION_PREFIX_TTL_S _scope_id_segment create_agent")
    return public + b"\n" + ast.unparse(agent).encode()


def _chat(data, declarations):
    chat = declarations(data, """from __future__ import annotations
import asyncio
from dataclasses import dataclass
from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.bot import Bot
from .configs.ai_config import ai_config
from .inbox.turn import InboxTurn, bind_turn, reset_turn
from .inbox.scheduler import TurnOutcome
""", """MAX_CONCURRENT_AI_CALLS _ai_semaphore interactive_llm_in_use InteractiveTurnResult
PassiveChatResult run_passive_interactive_chat handle_inbox_turn""")
    tree = ast.parse(limited(chat, "run_passive_interactive_chat", 2, "interactive chat requires a host backend"))
    turn = next(n for n in tree.body if getattr(n, "name", "") == "handle_inbox_turn")
    # No receipt tools can run when AI is off. Bind and release the inbox turn
    # normally, retaining the original primary event and answered identifiers.
    turn.body[-1:] = ast.parse("""
async with _ai_semaphore:
    token = bind_turn(turn)
    try:
        if any(e.receipt is not None for e in turn.entries):
            raise _Unsupported("receipt processing requires a host inbox")
        result = await run_passive_interactive_chat(bot, primary.event, soft_triggered=not has_hard, inbox_turn=turn)
        return TurnOutcome(reached_model=turn.reached_model, error=bool(result.turn and result.turn.is_error),
                           answered=frozenset(turn.answered))
    finally:
        reset_turn(token)
""").body
    return ast.unparse(tree).encode()


def _message_helpers(data):
    """Keep text-only utilities available without loading an inference client."""
    tree = ast.parse(data)
    sdk, = (n for n in tree.body if isinstance(n, ast.ImportFrom) and n.module == "pydantic_ai.messages")
    names = {a.asname or a.name for a in sdk.names}
    location = tree.body.index(sdk)
    branch = ast.parse("""
from importlib.util import find_spec as _find_spec
_has_messages = _find_spec("pydantic_ai") is not None
if _has_messages:
    pass
""").body
    branch[-1].body = [sdk]
    tree.body[location:location + 1] = branch
    for fn in ast.walk(tree):
        if not isinstance(fn, ast.FunctionDef):
            continue
        if any(isinstance(n, ast.Name) and n.id in names for stmt in fn.body for n in ast.walk(stmt)):
            i = int(ast.get_docstring(fn) is not None)
            fn.body[i:i] = ast.parse("""
if not _has_messages:
    raise _Unsupported("message history processing requires the plugin's PydanticAI dependency")
""").body
    return ast.unparse(tree).encode()


def build(name, data, declarations):
    if name in ("history_compact.py", "prefix_probe.py"):
        return _message_helpers(data)
    if name in self_api.DIGESTS:
        return self_api.build(name, data, declarations)
    if name == "gs_agent.py":
        return _agent(data, declarations)
    if name == "handle_ai.py":
        return _chat(data, declarations)
    if name == "image_understand/understand.py":
        entry = declarations(data, "from __future__ import annotations\nfrom ..gate import require_ai_enabled",
                             "understand_image")
        return limited(entry, "understand_image", 2, "image understanding requires an authorized backend")
    if name == "capability_agents/runner.py":
        source = declarations(data, """from __future__ import annotations
from typing import Optional, List
from gsuid_core.i18n import t as i18n_t
from gsuid_core.logger import logger
from gsuid_core.models import Event
from ..agent_node import AgentNode, get_node, compose_task_prompt, resolve_pack_tool_names
from ..gate import require_ai_enabled
from ..rag.tools import ToolList
""", """
run_capability_agent _run_capability_agent_detached CAPABILITY_AGENT_ERROR_PREFIX
is_capability_error_text normalize_capability_error _NON_RENDER_CAP_DENY_TOOLS
_resolve_tools _strip_non_render_cap_deny capability_tools format_delegator_persona_ref
delegator_persona_ref delegator_persona_name task_system_prompt
""")
        tree = ast.parse(source)
        self_api.bind_parent_session(tree, "delegator_persona_name")
        detached = next(n for n in tree.body if getattr(n, "name", "") == "_run_capability_agent_detached")
        # Preserve missing-node results. A known node would next create an
        # agent. Check that same gate before any search or workspace activity.
        detached.body[3:] = ast.parse("""
require_ai_enabled("llm_model")
raise _Unsupported("capability execution requires a host backend")
""").body
        return ast.unparse(tree).encode()
    return data
