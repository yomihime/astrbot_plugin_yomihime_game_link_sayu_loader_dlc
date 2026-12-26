"""Keep GsCore's file format, schemas and catalogue registration behind profile authority."""

import ast

from current_reference import COMMIT, REFERENCE
from sayu_build.sign import verified_source


def _manager(data):
    tree = ast.parse(data)
    manager = next(n for n in tree.body if getattr(n, "name", "") == "MCPConfigManager")
    for fn in manager.body:
        if not isinstance(fn, ast.FunctionDef):
            continue
        if fn.name == "_get_config_path":
            fn.body = ast.parse("return _catalog.path(config_id)").body
        elif not fn.name.startswith("_") or fn.name == "__init__":
            fn.decorator_list.append(ast.parse("_catalog.guard", mode="eval").body)
        for node in ast.walk(fn):
            if isinstance(node, ast.Call) and ast.unparse(node.func) == "open":
                node.func = ast.parse("_catalog.open", mode="eval").body
            if isinstance(node, ast.Call) and ast.unparse(node.func) == "config_path.unlink":
                node.func = ast.parse("_catalog.remove", mode="eval").body
                node.args = [ast.Name(id="config_path")]
            if isinstance(node, ast.Try):
                node.handlers.insert(0, ast.ExceptHandler(type=ast.Name(id="_Unsupported"), body=[ast.Raise()]))
    return ast.unparse(tree).encode()


def _client(data):
    tree = ast.parse(data)
    # A remote endpoint or a preinstalled command has no checkout step.
    # Do not clone repositories or repair another application's entrypoint.
    checkout = next(n for n in tree.body if getattr(n, "name", "") == "ensure_checkout_for_config")
    index = next(i for i, stmt in enumerate(checkout.body) if isinstance(stmt, ast.Assign)
                 and isinstance(stmt.value, ast.Await))
    checkout.body[index:] = ast.parse("raise _Unsupported('MCP checkout needs an authorized installer')").body
    client = next(n for n in tree.body if getattr(n, "name", "") == "MCPClient")
    for fn in client.body:
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if fn.name == "_create_transport":
            # Neither a subprocess nor an unauthenticated connection can be
            # derived from a tool definition. Never initialize FastMCP here.
            fn.body = ast.parse("raise _Unsupported('MCP transport requires an authorized host')").body
        if fn.name in ("list_tools", "call_tool"):
            end = next(i for i, stmt in enumerate(fn.body) if isinstance(stmt, ast.Assign)
                       and ast.unparse(stmt.value) == "self._create_transport()")
            fn.body = fn.body[:end] + ast.parse("self._create_transport()").body
        if fn.name != "_truncate_args":
            fn.body.insert(int(ast.get_docstring(fn) is not None), ast.parse("_check_active()").body[0])
    return ast.unparse(tree).encode()


def _gated(data, names):
    """Preserve signatures and the native first operation on an AI-disabled host."""
    tree = ast.parse("from typing import Any\nfrom gsuid_core.ai_core.gate import require_ai_enabled")
    for fn in ast.parse(data).body:
        if not isinstance(fn, ast.AsyncFunctionDef) or fn.name not in names:
            continue
        offset = int(ast.get_docstring(fn) is not None)
        if not ast.unparse(fn.body[offset]).startswith("require_ai_enabled("):
            raise ValueError(f"{fn.name} no longer enters through the native AI gate")
        fn.body = fn.body[:offset + 1] + ast.parse(
            "raise _Unsupported('AI execution requires an authorized host backend')"
        ).body
        tree.body.append(fn)
    if len(tree.body) != len(names) + 2:
        raise ValueError("unexpected native provider exports")
    return ast.unparse(tree).encode()


def _startup(data, declarations):
    """The startup path reads stored schemas. Never fall back after a denied handshake."""
    tree = ast.parse(declarations(data, """from __future__ import annotations
import inspect
from typing import Any, Dict, Literal, Callable, Optional, TypedDict
from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.models import Event
from gsuid_core.ai_core.models import ToolBase, ToolContext
from gsuid_core.ai_core.gate import require_ai_enabled
from gsuid_core.ai_core.mcp.config_manager import MCPConfig, MCPToolDefinition, mcp_config_manager
from plugin_ai.catalog import register_catalog_node, require_management
""", """
_get_tool_registry _mcp_clients _SHARED_SCOPE _scope_key _user_scope drop_user_client_cache _drop_config_clients
MCP_CATEGORY JsonScalar JsonValue JsonSchemaProperty JsonSchemaObject _as_json_value _json_schema_property
_schema_object _input_schema_from_parameters _make_mcp_client _register_catalog _json_schema_type_to_python
_build_mcp_tool_function _make_mcp_pm_resolver _build_mcp_check_func _register_mcp_tool _note_mcp_service_changed
_forget_mcp_server _sync_tool_index _warm_agent_node_index _cleanup_orphan_mcp_nodes
unregister_mcp_server register_single_mcp_server register_all_mcp_tools shutdown_mcp_clients
"""))
    for fn in tree.body:
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if fn.name == "register_single_mcp_server":
            branch = next(i for i, s in enumerate(fn.body) if isinstance(s, ast.Assign)
                          and ast.unparse(s.targets[0]) == "removed_prev")
            fn.body[branch:branch] = ast.parse("""
if config.register_as_ai_tools:
    raise _Unsupported("live MCP discovery requires an authorized transport")
""").body
            end = next(i for i, s in enumerate(fn.body) if isinstance(s, ast.If)
                       and ast.unparse(s.test) == "not config.register_as_ai_tools")
            fn.body = fn.body[:end + 1]
        elif fn.name == "_build_mcp_tool_function":
            fn.body.insert(1, ast.parse("from pydantic_ai import RunContext").body[0])
            wrapper = next(n for n in fn.body if isinstance(n, ast.AsyncFunctionDef))
            wrapper.body = ast.parse("""
_check_active()
from gsuid_core.ai_core.register import run_tool_check_func
if check_func is not None:
    passed, message = await _resume(run_tool_check_func(check_func, ctx))
    if not passed:
        return message
from gsuid_core.ai_core.tool_health import is_tool_frozen, frozen_tool_reply
if is_tool_frozen(health_name):
    ev = ctx.deps.ev if ctx.deps is not None else None
    need = ev.raw_text or "" if ev is not None else ""
    return await _resume(frozen_tool_reply(health_name, ctx.deps.extra, need))
require_ai_enabled("mcp_tool")
raise _Unsupported("MCP execution requires an authorized host")
""").body
        elif fn.name == "_register_mcp_tool":
            fn.body.insert(1, ast.parse("from pydantic_ai.tools import Tool").body[0])
        elif fn.name == "_register_catalog":
            fn.body.insert(1, ast.parse("""
try:
    from pydantic_ai.tools import Tool
except ImportError as exc:
    raise _Unsupported("registering stored MCP tools requires PydanticAI") from exc
""").body[0])
            for attempt in ast.walk(fn):
                if isinstance(attempt, ast.Try):
                    attempt.handlers.insert(0, ast.ExceptHandler(type=ast.Name(id="_Unsupported"), body=[ast.Raise()]))
        if fn.name == "drop_user_client_cache":
            fn.body[1:1] = ast.parse("""
from plugin_ai.store import owner as _owner
from plugin_ai.credentials import require_identity
if _owner(optional=True) is None:
    require_management()
elif not require_identity(bot_id, user_id, write=True).mcp_credentials:
    raise _Unsupported("MCP client cache requires its private credential grant")
""").body
        if fn.name in ("unregister_mcp_server", "register_single_mcp_server", "register_all_mcp_tools",
                       "shutdown_mcp_clients"):
            fn.body.insert(int(ast.get_docstring(fn) is not None), ast.parse("require_management()").body[0])
        for node in ast.walk(fn):
            if isinstance(node, ast.Call) and ast.unparse(node.func) == "register_agent_node":
                node.func.id = "register_catalog_node"
    return ast.unparse(tree).encode()


def add_service_api(files, declarations, guarded):
    gates = {
        "web_fetch/__init__.py": (
            "7503f0bcd15a6fdafd8dee82b6be595cf2c15720b6555435d7a21ecade07adf2",
            ("fetch_webpage_as_markdown",),
        ),
        "mcp/mcp_tool_caller.py": (
            "459600ba515e26da80caebb4e5f5e12aa067b7623e36793eb4dcdba9aa8cae03",
            ("call_mcp_tool",),
        ),
        "evidence/providers.py": ("2027862bff5ed181c5c76b29c8caac111acd0249fc1468ea1059b1fda4e4d4bb", ()),
        "mcp/startup.py": ("56a9e83093ea598035a5490b8698fa5945d0294de73a2fada7f4f5f9455bd8c7", ()),
    }
    for path, (digest, names) in gates.items():
        raw = verified_source(REFERENCE, "gsuid_core/ai_core/" + path, digest, commit=COMMIT)
        if path == "evidence/providers.py":
            code = raw
        elif path == "mcp/startup.py":
            code = _startup(raw, declarations)
        else:
            code = _gated(raw, names)
            if path == "mcp/mcp_tool_caller.py":
                code = b"from .client import MCPToolResult\n" + code
        code = guarded(code, path)
        compile(code, path, "exec")
        files["plugin_ai_resources/" + path.rpartition("/")[0] + "/"] = b""
        notice = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt.\n"
        files["plugin_ai_resources/" + path] = notice.encode() + code


def finalize_tools(files):
    """Derive native re-exports from declarations actually present in this archive."""
    source = verified_source(
        REFERENCE, "gsuid_core/ai_core/buildin_tools/__init__.py",
        "211a7237f920942d63983f06f1325da2dc8bd0b26973b411b319289294b1277e", commit=COMMIT,
    )
    exports = {}
    for entry in ast.parse(source).body:
        if isinstance(entry, ast.Assign) and ast.unparse(entry.targets[0]) == "__all__":
            public = ast.literal_eval(entry.value)
        if not isinstance(entry, ast.ImportFrom) or not entry.module.startswith("gsuid_core.ai_core."):
            continue
        path = "plugin_ai_resources/" + entry.module.removeprefix("gsuid_core.ai_core.").replace(".", "/")
        data = files.get(path + ".py") or files.get(path + "/__init__.py")
        if not data:
            continue
        names = set()
        for member in ast.parse(data).body:
            if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)):
                names.add(member.name)
            if isinstance(member, ast.ImportFrom):
                names.update(alias.asname or alias.name for alias in member.names)
            if isinstance(member, ast.Assign) and ast.unparse(member.targets[0]) == "_sources":
                names.update(ast.literal_eval(member.value))
        for alias in entry.names:
            if alias.name in names:
                exports[alias.asname or alias.name] = (entry.module, alias.name)
    header = f"\n_EXPORTS = {exports!r}\n__all__ = {[k for k in public if k in exports]!r}\n"
    # Leave the common imports eager, in particular call_tool which has a
    # submodule and a function with the same name. Optional SDKs remain lazy.
    files["plugin_ai_resources/buildin_tools/__init__.py"] += header.encode() + b"""
from importlib import import_module as _import_module
from gsuid_core.ai_core import check_active as _check_active

def __getattr__(name):
    _check_active()
    if name not in _EXPORTS:
        raise AttributeError(name)
    module, attr = _EXPORTS[name]
    value = getattr(_import_module(module), attr)
    globals()[name] = value
    return value
"""


def catalog_layer(data, name, _declarations, _guarded, _lazy_exports):
    """Load only the private catalogue, local tools and native disabled-state API."""
    if name == "mcp/__init__.py":
        # Preserve lazy imports. Reading a tool definition must not create settings.
        return _lazy_exports(data, name, """
MCPClient MCPConfigManager mcp_config_manager call_mcp_tool_checked
get_mcp_server get_mcp_server_status register_all_mcp_tools register_single_mcp_server unregister_mcp_server
MCPToolInfo MCPToolResult MCPConfig MCPToolDefinition MCP_PRESETS McpServerStatus parse_mcp_tool_id
format_mcp_tool_id MCP_TRANSPORT_STDIO MCP_TRANSPORT_SSE MCP_TRANSPORT_STREAMABLE_HTTP
MCP_HTTP_TRANSPORTS normalize_mcp_transport detect_mcp_transport resolve_mcp_transport
is_http_mcp_transport MCP_PROVIDER get_mcp_tool_id get_mcp_tool_id_optional
get_mcp_tool_details build_mcp_arguments is_mcp_provider
save_binary_to_tempfile cleanup_tempfile parse_binary_result save_data_uri_to_tempfile prepare_source_for_mcp
register_mcp_token_verifier unregister_mcp_token_verifier clear_mcp_token_verifiers
register_mcp_event_enricher unregister_mcp_event_enricher register_mcp_export_filter
unregister_mcp_export_filter get_mcp_trigger_count get_mcp_exported_tool_count
""")
    if name == "mcp/server.py":
        # Report the inactive server and verifier registry without starting a listener.
        return _guarded(_declarations(data, """from __future__ import annotations
import inspect
from typing import Awaitable, Callable, Dict, List, Mapping, Optional
from .transport import McpServerStatus, McpAuthMode, normalize_mcp_path as _normalize_mcp_path
from gsuid_core.models import Event
from gsuid_core.ai_core.models import ToolBase
from gsuid_core.i18n import t
from gsuid_core.logger import logger
""", """
_resolve_auth_mode _resolve_core_port _normalize_transport get_mcp_server_status get_mcp_server
_running_config _http_mounted _server_task _mcp_server _mcp_mount_path
McpTokenVerifier McpEventEnricher McpExportFilter _mcp_token_verifiers _mcp_event_enrichers
_mcp_export_filters _callable_label _should_export_tool _iter_registry_tools _exported_tool_count
register_mcp_token_verifier unregister_mcp_token_verifier clear_mcp_token_verifiers
register_mcp_event_enricher unregister_mcp_event_enricher register_mcp_export_filter
unregister_mcp_export_filter get_mcp_trigger_count get_mcp_exported_tool_count
"""), name)
    if name == "mcp/config_manager.py":
        return _guarded(_manager(_declarations(data, """import re, json
from pathlib import Path
from gsuid_core.logger import logger
from gsuid_core.ai_core.resource import MCP_CONFIGS_PATH
from gsuid_core.ai_core import check_active
from plugin_ai.catalog import CatalogFiles
_catalog = CatalogFiles(MCP_CONFIGS_PATH, check_active)
from typing import Any, Literal, Optional, TypedDict
from dataclasses import field, dataclass
from gsuid_core.i18n import t as i18n_t
from .transport import MCP_TRANSPORT_STDIO, is_http_mcp_transport, resolve_mcp_transport
""", """
MCP_TOOL_ID_SEPARATOR MCP_CONFIG_SCHEMA_VERSION MarketMeta GeneratedProfile MCPServerDraft
parse_market_meta parse_generated_profile parse_mcp_json_server MCPToolDefinition
input_schema_to_parameters MCPConfig parse_mcp_tool_id format_mcp_tool_id
_SECRET_NAME_RE _SHARED_HINT_RE suggest_shared_env_keys MCPConfigManager mcp_config_manager
""")), name)
    if name == "mcp/credential_store.py":
        from sayu_build.ai.credential import credential_store
        return _guarded(credential_store(data), name)
    if name == "mcp/bind_command.py":
        return _guarded(data, name)
    if name == "mcp/mcp_presets.py":
        return _declarations(data, "from typing import Any", "MCP_PRESETS")
    if name == "mcp/client.py":
        return _guarded(_client(_declarations(data, """from __future__ import annotations
import re
from dataclasses import dataclass, field
from typing import Any
from .transport import MCP_TRANSPORT_STDIO, resolve_mcp_transport
from gsuid_core.ai_core.gate import require_ai_enabled
""", "MCPToolInfo MCPToolResult MCPClient ensure_checkout_for_config")), name)
    if name == "mcp/utils.py":
        return _guarded(_declarations(data, """import re
from typing import Any, Optional
from gsuid_core.i18n import t
from gsuid_core.utils.plugins_config.models import GsStrConfig
from .mcp_tools_config import mcp_tools_config
from .client import MCPToolResult
from .mcp_tool_caller import call_mcp_tool
""", """
MCP_PROVIDER get_mcp_tool_id get_mcp_tool_id_optional _PARAMS_PREFIX get_mcp_tool_details
build_mcp_arguments call_mcp_tool_checked is_mcp_provider _INSTRUCTION_WRAPPER_RE sanitize_mcp_text
"""), name)
    if name == "mcp/mcp_tools_config.py":
        return data.replace(b"from gsuid_core.utils.plugins_config.gs_config import StringConfig",
                            b"from gsuid_core.ai_core import AIConfig as StringConfig")
    if name == "mcp/node_profile.py":
        return _declarations(data, """import re, hashlib
from typing import Any, List, Literal, Optional
from ..agent_node import TASK_BASICS_PACK, AgentNode
from ..capability_agents.persistence import MCPNodeOverlay, load_mcp_overlay
from .config_manager import MCPConfig, mcp_config_manager
""", """
MCP_NODE_PREFIX _MCP_NODE_PROMPT _GENERIC_VERBS mcp_node_id _safe_ident_part
mcp_registered_tool_name mcp_plugin_name has_cjk first_line first_sentence _description_rest
effective_description tools_hash split_ident _market_chinese_name gen_when_to_use
gen_brand_keywords gen_match_keywords mcp_tool_covers build_mcp_node_base apply_mcp_overlay
_overlay_str_field _overlay_list_field _overlay_bool_field compute_mcp_overlay build_mcp_node
""")
    if name == "mcp/profile_generator.py":
        tree = ast.parse(_declarations(data, """from __future__ import annotations
import json, re
from typing import Any, List, Literal, Optional
from pydantic import BaseModel, ValidationError
from .node_profile import has_cjk, first_line, tools_hash, mcp_node_id, mcp_plugin_name, load_mcp_overlay
from .config_manager import MCPConfig, mcp_config_manager
""", """
ProfileStatus _PENDING _FAILED _ProfilePayload get_profile_status _llm_enabled _registered_names
_needs_generation schedule_profile_generation _clean_description _clean_keywords _parse_payload
"""))
        schedule = next(n for n in tree.body if getattr(n, "name", "") == "schedule_profile_generation")
        stop = next(i for i, n in enumerate(schedule.body) if ast.unparse(n).startswith("_FAILED.discard"))
        schedule.body[stop:] = ast.parse(
            'raise _Unsupported("profile generation requires an authorized model provider")'
        ).body
        return _guarded(ast.unparse(tree), name)
    if name == "mcp/pii.py":
        return _guarded(data, name)
    if name == "mcp/transport.py":
        return data
    raise ValueError(f"unreviewed MCP module: {name}")
