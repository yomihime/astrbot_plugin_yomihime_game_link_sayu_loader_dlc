"""Retain the native HTTP Agent registry and persona routing inside local history."""

import ast

from sayu_build.ai.conversation import _private_tables


def runtime(data, declarations):
    tree = ast.parse(declarations(data, """
from __future__ import annotations
import asyncio
from dataclasses import dataclass
from typing import Dict, List, Optional, Protocol
from gsuid_core.models import Event
from .capture_bot import CaptureBot, CaptureItem
from .config import load_http_agent_settings
from .protocol import HttpAgentKeyRecord
from plugin_ai import http_runs as _local
""", """
CancelableAgent ActiveRun _runs _by_session register_run bind_agent get_run discard_run runs_for_session
cancel_run cancel_session_runs _HTTP_PERSONA_OVERRIDES set_http_persona_override get_http_persona_override
clear_http_persona_override PersonaResolveError peek_bound_persona _persona_exists resolve_http_persona
attach_inbound_tracks make_capture_bot run_http_agent_turn register_http_agent_routes
"""))
    checks = {
        "register_run": "_local.register(run, _runs)",
        "bind_agent": "_local.lookup(run_id, _runs)",
        "get_run": "_local.lookup(run_id, _runs)",
        "discard_run": "_local.lookup(run_id, _runs, discard=True)",
        "runs_for_session": "_local.session(agent_session_id)",
        "cancel_run": 'if get_run(run.run_id) is not run: raise _Unsupported("unregistered HTTP Agent run")',
        "set_http_persona_override": "_local.session(session_id)",
        "get_http_persona_override": "_local.session(session_id)",
        "clear_http_persona_override": "_local.session(session_id)",
        "peek_bound_persona": "_local.session(session_id)",
        "resolve_http_persona": "_local.check_key(session_id, key)",
        "attach_inbound_tracks": "_local.check_event(bot, event)",
    }
    for fn in tree.body:
        name = getattr(fn, "name", "")
        if name in checks:
            start = int(ast.get_docstring(fn) is not None)
            fn.body[start:start] = ast.parse(checks[name]).body
        if name == "make_capture_bot":
            fn.body[0].value.args[0] = ast.Constant(None)
        elif name == "attach_inbound_tracks":
            # CaptureBot has no adapter. Retire H00 with its history partition.
            schedule = fn.body[-1].body[-1].value
            schedule.func = ast.parse("_local.current().start", mode="eval").body
            schedule.args = schedule.args[0].args
        elif name == "_persona_exists":
            attempt = next(n for n in fn.body if isinstance(n, ast.Try))
            attempt.handlers.insert(0, ast.ExceptHandler(ast.Name("_Unsupported"), body=[ast.Raise()]))
        elif name in ("run_http_agent_turn", "register_http_agent_routes"):
            fn.body = ast.parse('raise _Unsupported("HTTP Agent service is unavailable")').body
    return _private_tables(ast.unparse(tree), {"_runs", "_by_session", "_HTTP_PERSONA_OVERRIDES"})
