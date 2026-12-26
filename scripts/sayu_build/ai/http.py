"""Expose the pinned HTTP Agent wire format and isolated response queue."""

import ast

from current_reference import COMMIT, REFERENCE
from sayu_build.sign import verified_source

DIGESTS = {
    "config": "64bdef07bce8fd3dc9d74446b9def77e9c46ca2779dfb0835c3d0074f0a86bc9",
    "protocol": "40b4d20779e49c477fb9f599251f2cc07d9c661e61b4367057fe2df2648b162e",
    "capture_bot": "5d0be3e181570eb36a133b1d884ecdfb20ea460024564e9da2d9a2ba2b6f757c",
    "runtime": "6642f5375d5a13a4ddcef1fd21a89d679efe7d83d4315b26b71a37e25bff630f",
}


def _protocol(data):
    tree = ast.parse(data)
    build = next(n for n in tree.body if getattr(n, "name", "") == "build_http_agent_event")
    # No key has been authenticated. Apply the same input boundary as the
    # native route before registering any inline resource in msg_process.
    build.body[:0] = ast.parse("""
if normalize_client_session(client_session) != client_session or not parse_group_id(group_id).ok or group_id == "":
    raise ValueError("invalid HTTP Agent session or group")
if any(not is_inline_agent_image(image) for image in images):
    raise _Unsupported("HTTP Agent requires inline images")
""").body
    pm, = [n for n in ast.walk(build) if isinstance(n, ast.keyword) and n.arg == "user_pm"]
    pm.value = ast.Constant(6)
    return ast.unparse(tree)


def _capture(data):
    tree = ast.parse(data)
    bot = next(n for n in tree.body if getattr(n, "name", "") == "CaptureBot")
    methods = {n.name: n for n in bot.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    # Never inherit a real connection, waiters or moderation permissions.
    methods["__init__"].body[0] = ast.parse("super().__init__(None, ev)").body[0]
    methods["target_send"].body = ast.parse('raise _Unsupported("HTTP Agent cannot deliver to an adapter")').body
    history = methods["_record_history"]
    add, = [n for n in ast.walk(history) if isinstance(n, ast.If) and isinstance(n.test, ast.BoolOp)
            and ast.unparse(n.test).startswith("content and ")]
    # Synthetic sessions cannot resolve a host persona or private DM lease.
    # Preserve an explicit local speaking context for attribution.
    add.body = [n for n in add.body if getattr(n, "module", None) != "gsuid_core.ai_core.persona.settings"]
    speaker, = [n for n in add.body if isinstance(n, ast.Assign) and ast.unparse(n.targets[0]) == "_speaker"]
    speaker.value = ast.parse("get_speaking_persona() or ''", mode="eval").body
    add.body[:0] = ast.parse("""
if metadata.get("skip_ai_history"):
    return
from plugin_ai.store import owner
caller = owner(write=True)
if (self.ev.WS_BOT_ID != "HTTP_AGENT" or self.ev.bot_id != caller.adapter or self.ev.user_id != caller.actor):
    raise _Unsupported("HTTP Agent history requires the current owner")
""").body
    for method in methods.values():
        method.body.insert(int(ast.get_docstring(method) is not None), ast.parse("_check_active()").body[0])
    return ast.unparse(tree)


def add_http_api(files, declarations, guarded):
    base = "plugin_ai_resources/http_agent/"
    files[base] = b""
    files[base + "__init__.py"] = b'"""Local HTTP Agent protocol without a server or key store."""\n'
    for name, digest in DIGESTS.items():
        data = verified_source(REFERENCE, f"gsuid_core/ai_core/http_agent/{name}.py", digest, commit=COMMIT)
        if name == "protocol":
            source = _protocol(data)
        elif name == "capture_bot":
            source = _capture(data)
        elif name == "config":
            source = declarations(data, """
from dataclasses import dataclass
from typing import List
""", """
DEFAULT_MAX_CONCURRENT DEFAULT_PER_KEY_CONCURRENT DEFAULT_RPM DEFAULT_MAX_BODY_BYTES DEFAULT_MAX_IMAGES
DEFAULT_WALL_CLOCK DEFAULT_HARD_TIMEOUT DEFAULT_HEARTBEAT_SEC DEFAULT_QUEUE_MAX DEFAULT_IDEMPOTENCY_TTL
DEFAULT_IDEMPOTENCY_CAP DEFAULT_AUTH_FAIL_MAX DEFAULT_AUTH_BAN_SEC ATTACHMENT_FRAME_MAX ATTACHMENT_RUN_MAX
HttpAgentSettings _positive_int _nonneg_int _str_list _as_str _entry_data _settings_from_parsed is_http_agent_enabled
""").decode() + """

def load_http_agent_settings() -> HttpAgentSettings:
    return _settings_from_parsed({})
"""
        else:
            tree = ast.parse(declarations(data, """
from __future__ import annotations
import asyncio
from gsuid_core.models import Event
from .capture_bot import CaptureBot, CaptureItem
""", "make_capture_bot run_http_agent_turn register_http_agent_routes"))
            factory, run, register = tree.body[-3:]
            factory.body[0].value.args[0] = ast.Constant(None)
            for fn in (run, register):
                fn.body = ast.parse('raise _Unsupported("HTTP Agent service is unavailable")').body
            source = ast.unparse(tree)
        output = guarded(source, f"http_agent/{name}.py")
        compile(output, name, "exec")
        notice = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt.\n"
        files[base + name + ".py"] = notice.encode() + output
