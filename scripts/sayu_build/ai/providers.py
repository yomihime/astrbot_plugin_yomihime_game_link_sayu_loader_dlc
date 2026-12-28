"""Translate pinned model configuration, factories and pool lifetimes."""

import ast


def model_settings(data, declarations):
    tree = ast.parse(
        declarations(
            data,
            """from __future__ import annotations
import asyncio, hashlib, json, math, re, threading
from urllib.parse import urlsplit
from collections.abc import Callable
from plugin_ai.providers import require_local_model, offline_transport, vertex_file, probe_client as _SafeProxyAsyncClient
from .. import local_tools as _local_tools
from ..gate import require_ai_enabled
from ..request_effort import capture_model_request_effort
from .request_headers import CLIENT_USER_AGENT

from dataclasses import dataclass, field
from typing import Literal
from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.utils.path_safety import is_safe_filename
from gsuid_core.utils.plugins_config.gs_config import StringConfig
from .ai_config import ai_config
from .task_kinds import TaskLevel, parent_task_kind
from .provider_config_manager import PROVIDER_CONFIG_SEPARATOR, ProviderType, is_provider_type, provider_manager
if _local_tools:
    import httpx2
    from pydantic_ai.settings import ModelSettings
    from pydantic_ai.profiles import merge_profile
    from pydantic_ai.profiles.openai import OpenAIModelProfile
ThinkingLevel = bool | Literal["minimal", "low", "medium", "high", "xhigh", "max"]
""",
            """
SUPPORTED_PROVIDERS RequestMethod _MODEL_CLIENT_GENERATIONS
parse_provider_config_name format_provider_config_name normalize_provider_config_name
THINKING_LEVEL_MAP _OMIT_EFFORT to_thinking_level OpenAIConfiguredEffort to_openai_effort
to_request_method _CUMULATIVE_USAGE_URL_KEYWORDS _resolve_continuous_usage
get_openai_config_by_name get_anthropic_config_by_name get_gemini_config_by_name
GEMINI_OFFICIAL_BASE_URL _GEMINI_BASE_URL_SUFFIXES normalize_gemini_base_url
VertexAuthMode VERTEX_OFFICIAL_BASE_URL _VERTEX_BASE_URL_SUFFIXES VertexConfig
normalize_vertex_base_url _to_vertex_auth_mode get_vertex_config_by_name
get_high_level_config_name get_low_level_config_name
TASK_ROUTE_LEVEL_REFS TaskRouteSource TaskModelOverride TaskModelRoute get_level_primary get_level_secondary
_level_primary _level_secondary provider_config_exists get_task_model_overrides save_task_model_overrides
TaskGraphNodeRole TaskGraphPos TaskGraphHubNode TaskModelGraph _parse_graph_pos _parse_graph_role
get_task_model_graph save_task_model_graph sync_saved_graph_slot list_active_provider_config_refs
resolve_task_route get_config_name_for_task get_2nd_config_name_for_task get_max_concurrency_for_config
_get_provider_string_config get_model_config_by_full_name get_model_config_for_task
get_provider_for_task get_model_fingerprint_for_task

_profile_thinks_by_default _resolve_fast_effort _with_thinking _with_openai_effort
user_thinking_profile openai_user_thinking_profile
_MODEL_HTTP_CLIENTS _MODEL_HTTPX2_CLIENTS _enforce_ai_enabled_on_request
_shared_model_http_client _shared_model_httpx2_client reset_shared_model_http_client
reset_shared_model_http_client_by_full_name
get_openai_model_by_name make_anthropic_model get_anthropic_chat_model_by_name
get_gemini_model_by_name get_vertex_model_by_name
_VERTEX_OAUTH_SCOPES _VERTEX_CREDENTIALS_CACHE _VERTEX_CREDENTIALS_CACHE_MAX
_VERTEX_CREDENTIALS_LOCK _cache_get_vertex_credentials _cache_put_vertex_credentials
_load_vertex_credentials _build_vertex_provider
_VERTEX_MODEL_LIST_MAX_PAGES _ANTHROPIC_VERSION_SUFFIX_RE _validate_probe_base_url
_extract_probed_model_ids list_vertex_models list_provider_models
_MODEL_BUILDERS _build_model_by_full_name get_model_by_full_name get_model_for_task
""",
        )
    )
    limits = declarations(data, "", "MODEL_REQUEST_TIMEOUT_HTTPX2 _MODEL_HTTPX2_LIMITS")
    enabled = next(n for n in tree.body if isinstance(n, ast.If))
    enabled.body.extend(ast.parse(limits).body)
    for fn in tree.body:
        if isinstance(fn, ast.FunctionDef):
            _bind_factory(fn)
        elif getattr(fn, "name", "") in ("list_vertex_models", "list_provider_models"):
            index = int(ast.get_docstring(fn) is not None)
            fn.body[index:index] = ast.parse("require_local_model()").body
    return ast.unparse(tree).encode()


def _bind_factory(fn):
    # Native diagnostics for these factories include URL and credential suffixes.
    fn.body = [
        s
        for s in fn.body
        if not (
            isinstance(s, ast.Expr)
            and isinstance(s.value, ast.Call)
            and ast.unparse(s.value.func) == "logger.info"
        )
    ]
    start = int(ast.get_docstring(fn) is not None)
    if fn.name in ("user_thinking_profile", "openai_user_thinking_profile"):
        overlay = next(n for n in fn.body if isinstance(n, ast.FunctionDef))
        overlay.body[:0] = ast.parse("""
_check_active()
if model_effort is not None:
    from pydantic_ai.profiles import ModelProfile, merge_profile
    from pydantic_ai.profiles.openai import OpenAIModelProfile
""").body
    if fn.name in (
        "_shared_model_http_client",
        "_shared_model_httpx2_client",
        "_load_vertex_credentials",
        "_build_vertex_provider",
    ):
        fn.body[start:start] = ast.parse("_check_active()\nrequire_local_model()").body
    if fn.name == "_build_vertex_provider":
        fn.body[start + 2 : start + 2] = ast.parse("""
if (auth_mode == "api_key" and not api_key) or (auth_mode != "api_key" and credentials is None):
    raise _Unsupported("using ambient cloud credentials is unavailable")
""").body
    for node in ast.walk(fn):
        if not isinstance(node, ast.Call):
            continue
        # Scope this change to object preparation. Requests still hit the
        # host gate, including on clients retained by a previous invocation.
        target = ast.unparse(node.func)
        if target == "require_ai_enabled" and ast.unparse(node) == "require_ai_enabled('llm_model')":
            node.func = ast.Name(id="require_local_model", ctx=ast.Load())
            node.args.clear()
        elif fn.name == "_load_vertex_credentials" and target == "Path":
            node.func = ast.Name(id="vertex_file", ctx=ast.Load())
        elif target in ("httpx.AsyncClient", "_SafeProxyAsyncClient"):
            module = "httpx" if fn.name == "_shared_model_http_client" else "httpx2"
            node.func = ast.parse(f"{module}.AsyncClient", mode="eval").body
            options = ast.parse(
                f"client(trust_env=False, transport=offline_transport({module}))", mode="eval"
            )
            node.keywords.extend(options.body.keywords)
