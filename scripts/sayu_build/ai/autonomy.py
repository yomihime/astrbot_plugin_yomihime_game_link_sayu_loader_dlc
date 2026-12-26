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


def observer(data, declarations):
    """Project current binding tables and local history into the native observer."""
    tree = ast.parse(declarations(data, """from __future__ import annotations
import time
from sqlalchemy.exc import SQLAlchemyError
from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.utils.database.base_models import Bind
from gsuid_core.utils.plugins_config.gs_config import StringConfig
from ..memory.scope import ScopeType, make_scope_key
from ..persona.config_rules import persona_covers_session
from .models import SpokenLine, GroupObservation, ObservationDigest
from .select import GROUP_CAP, GROUP_LINE_CAP, GROUP_LINE_CHARS, GROUP_TOPIC_COOLDOWN_SECONDS, is_noise_group_line
from plugin_ai.store import binding_tables as _tables, check_binding_query as _check_query
""", """
_groups _group_summary _allowed_groups _allowed_private_users _bot_for _identity _empty
_uid_fields iter_bind_tables collect_bound_uids _uids_of _first_uid
"""))
    functions = {node.name: node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    # SQLModel retains references to stopped generations. Preserve native
    # traversal order but expose only the tables in this plugin's live schema.
    lookup = functions["iter_bind_tables"]
    lookup.body[-1:] = ast.parse("""
active = _tables()
return [model for model in found if model in active]
""").body
    collect = functions["collect_bound_uids"]
    collect.body[1:1] = ast.parse("_check_query(user_id, bot_id)").body
    read = functions["_uids_of"]
    read.body[:0] = ast.parse("_check_active()\n_check_query(user_id, bot_id, cls)").body
    for statement in ast.walk(read):
        if isinstance(statement, ast.Try):
            # Unsupported is a ValueError. Preserve authority failures instead
            # of treating them like the native per-table data-format errors.
            statement.handlers.insert(0, ast.ExceptHandler(type=ast.Name(id="_Unsupported"), body=[ast.Raise()]))
    return ast.unparse(tree).encode()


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
