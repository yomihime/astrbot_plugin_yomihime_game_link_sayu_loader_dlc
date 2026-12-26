"""Expose native command selection and SDK tools without autonomous host authority."""

import ast


_IMPORTS = """from __future__ import annotations
import re
from pathlib import Path
from collections.abc import Awaitable, Callable, Sequence
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from importlib.util import find_spec as _find_spec
from gsuid_core.models import Event
from ..models import ToolContext
from ..tool_risk import HIGH_RISK_TOOL_NAMES
from .models import CareTargetSnapshot, GroupObservation
if _find_spec("pydantic_ai") is not None:
    from pydantic_ai import RunContext
    from pydantic_ai.tools import Tool
"""


def _before(body, assignment):
    return body[:next(i for i, node in enumerate(body)
                      if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == assignment)]


def autonomy(data, declarations):
    tree = ast.parse(declarations(data, _IMPORTS, """
USER_PM MAX_SPEAK_ATTEMPTS ARTIFACT_LIMIT_BYTES AUTONOMY_CALL_TOOL_GUARD_KEY AUTONOMY_TOOL_ALLOWLIST
_EXECUTABLE _RANK CommandHit CommandChoice GuardState CommandExecutor _GUARD
autonomy_tool_allowed get_active_guard bind_guard reset_guard select_command format_commands
build_command_event run_guarded_command scan_plugin_commands execute_command_hit run_bot_command
write_artifact safe_filename _NOTE_SCOPE_HEADER_RE parse_note_scope_header artifact_put
_resolve_send_target send_message_by_ai build_autonomy_tools _session_of _matches
"""))
    functions = {n.name: n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    build = functions["build_autonomy_tools"]
    build.body[1:1] = ast.parse("""
if "Tool" not in globals():
    raise _Unsupported("autonomy tool assembly requires PydanticAI")
""").body

    # A supplied local callback may observe the ordinary-member event. Neither a
    # caller-provided whitelist nor a GuardState grants another user's identity.
    run = functions["run_guarded_command"]
    run.body = _before(run.body, "runner") + ast.parse("""
if target:
    from plugin_ai.store import owner
    current = owner()
    if current.actor != target or current.adapter != event.bot_id or group_id:
        raise _Unsupported("autonomy command target outside the private owner")
runner = executor if executor is not None else execute_command_hit
return await _resume(runner(choice.hit, event))
""").body
    execute = functions["execute_command_hit"]
    execute.body = execute.body[:1] + ast.parse("""
raise _Unsupported("autonomous command dispatch requires host authorization")
""").body

    # Keep input validation and aliases before any file lookup or indexing.
    write = functions["write_artifact"]
    write.body = _before(write.body, "folder") + ast.parse("""
raise _Unsupported("autonomous note writes require host authorization")
""").body
    put = functions["artifact_put"]
    put.body = _before(put.body, "res") + ast.parse("""
return write_artifact(resolved_title, resolved_body, persona_name=persona_name)
""").body

    # Retain target membership and private opt-out checks. Stop before querying
    # history, reserving a dispatcher slot or creating an outbound event.
    send = functions["send_message_by_ai"]
    group = next(node for node in send.body if isinstance(node, ast.If) and ast.unparse(node.test) == "dest_group_id")
    group.body = _before(group.body, "g_obs")
    private = group.orelse[0]
    private.body = _before(private.body, "has_prior_dm")
    send.body = send.body[:send.body.index(group) + 1] + ast.parse("""
raise _Unsupported("autonomous delivery requires host authorization")
""").body
    return ast.unparse(tree).encode()
