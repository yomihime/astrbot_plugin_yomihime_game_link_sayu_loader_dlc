"""Extract the pinned native trigger wrapper, bound to one command's identity."""

import ast


def enable_tool_schemas(files):
    """Restore annotation types needed by get_type_hints on enabled tools.

    The shared, AI-disabled modules deliberately defer the PydanticAI import.
    Only restore references in framework assets, never plugin source.
    """
    for path, data in files.items():
        if not path.startswith("plugin_ai_resources/") or b"@ai_tools" not in data:
            continue
        names = [name for name in ("RunContext", "ToolReturn") if name.encode() in data]
        if not names:
            continue
        tree = ast.parse(data)
        # References in registration and visibility docstrings must not pull
        # PydanticAI in before a plugin can declare an SDK tool with AI off.
        if not any(
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and any(getattr(dec.func if isinstance(dec, ast.Call) else dec, "id", None) == "ai_tools"
                    for dec in node.decorator_list)
            for node in tree.body
        ):
            continue
        before = next(
            node.lineno for node in tree.body
            if not (isinstance(node, ast.ImportFrom) and node.module == "__future__")
            and not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant))
        )
        lines = data.splitlines(keepends=True)
        lines.insert(before - 1, f"from pydantic_ai import {', '.join(names)}\n".encode())
        files[path] = b"".join(lines)
        compile(files[path], path, "exec")

    # Import order determines registration order and which tools are present
    # when a plugin asks for the core roster. Use the verified native imports
    # gathered by finalize_tools, including non-public registration imports.
    path = "plugin_ai_resources/buildin_tools/__init__.py"
    tree = ast.parse(files[path])
    mapping, = (
        ast.literal_eval(n.value) for n in tree.body
        if isinstance(n, ast.Assign) and ast.unparse(n.targets[0]) == "_EXPORTS"
    )
    # A stored disabled setting still takes precedence over the build grant.
    lines = ["from ..gate import is_ai_enabled as _enabled", "if _enabled():"]
    for name, (module, attr) in mapping.items():
        lines.append(f"    from {module} import {attr} as {name}")
    files[path] += ("\n".join(lines) + "\n").encode()
    compile(files[path], path, "exec")


def trigger_bridge(data, declarations):
    bridge = declarations(data, """import contextvars
import inspect
import json
import re
from copy import deepcopy
from typing import Any, Dict, List, Literal, Optional, Protocol, Tuple, TypeGuard, Union, runtime_checkable
from gsuid_core.bot import Bot, _Bot
from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.models import Event, Message
from gsuid_core.utils.resource_manager import RM
from gsuid_core.ai_core import authorize_trigger as _authorize_trigger
""", """
_Subscriptable _make_command_literal _clean_target_uid _register_trigger_as_ai_tool
_AI_CALL_CONTEXT _MCP_TRIGGER_REGISTRY ai_return MockBot _is_image_string _message_to_text
_as_str_list _ctx_str_list _is_mcp_extra _remember_mcp_image_ids _append_mcp_av_notes
_assemble_trigger_output run_trigger_via_mockbot
""")
    tree = ast.parse(bridge)
    nodes = {node.name: node for node in tree.body if hasattr(node, "name")}
    _bind_proxy(nodes["MockBot"])
    _bind_registration(nodes["_register_trigger_as_ai_tool"])
    return ast.unparse(tree).encode()


def _bind_proxy(proxy):
    for method in proxy.body:
        if not isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if method.name == "__getattr__":
            # Never fall through to a real delivery method during local replay.
            method.body = ast.parse("""
value = getattr(object.__getattribute__(self, "_real_bot"), name)
if callable(value):
    raise _Unsupported("a local AI replay cannot call the live bot")
return value
""").body
        method.body.insert(int(ast.get_docstring(method) is not None), ast.parse("_check_active()").body[0])


def _bind_registration(register):
    # Resolve the real SDK only on the enabled path. Retain native tool schema,
    # keyword normalization, checks, timeout handling and both registries.
    optional = next(n for n in register.body if isinstance(n, ast.Try))
    idx = register.body.index(optional)
    register.body[idx:idx + 1] = ast.parse("""
_check_active()
from gsuid_core.ai_core.configs.ai_config import ai_config
if not ai_config.get_config("enable").data:
    return
from pydantic_ai import RunContext
from pydantic_ai.tools import Tool
from gsuid_core.ai_core.models import ToolContext
from gsuid_core.ai_core.register import _TOOL_REGISTRY, ToolBase, _get_plugin_name_from_module
""").body
    for node in ast.walk(register):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            node.body.insert(0, ast.parse("_check_active()").body[0])
            if node.name == "_check_sv_access":
                # The original denial messages take precedence. A positive
                # SV result must also satisfy the host's immutable restrictions.
                node.body[-1:-1] = ast.parse("_authorize_trigger(sv, ctx.deps)").body
            if node.name == "_call_with_ctx":
                # Check once more after any await before invoking a handler.
                attempt = next(n for n in node.body if isinstance(n, ast.Try))
                node.body.insert(node.body.index(attempt), ast.parse(
                    "_authorize_trigger(sv, run_ctx.deps, fake_ev)"
                ).body[0])
                attempt.handlers.insert(0, ast.ExceptHandler(
                    type=ast.Name(id="_Unsupported", ctx=ast.Load()), body=[ast.Raise()]
                ))
