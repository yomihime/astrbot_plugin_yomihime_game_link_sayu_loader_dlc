"""Build the plugin-facing AI registry and the native AI-off behavior."""

import ast

from current_reference import COMMIT, REFERENCE
from sign_assets import verified_source

DIGESTS = {
    "control/__init__.py": "3a87cd232f2625dbc338afa73abac2db085e96c4257b3ebf0ca6cd84bfc2ae6d",
    "control/directive.py": "9cf8604ec7c9b043344d2e9dbc98e24dd97c6ade41ea22eec1610d21a7b2af50",
    "multimodal/__init__.py": "34a64429c19febea1027064d52105027f9660e3e9820e17c494e1c4a4efcdfe7",
    "multimodal/gemini_files.py": "2beab76cd8dbbbdac9a3208eb3d77fddf284b316c24d0a67fbfe9de0d46683a9",
    "multimodal/openai_files.py": "89e8eee6f9cf31a1f3eba3a9ba7a09b008b8c7a8a77d7a496bab11024eb0f1b6",
    "time_display.py": "baa22e625d105bb7a130a932b5d95f95b7c81ef57143b70e8f3532adec443525",
    "rag/embedding/static_mmap.py": "f3573b52ae2d67170362fde3e130509ebb43707e993a7b985c003d23628a425d",
    "persona/resource.py": "ccf747cedb0ece235f01c9c872f7a1d14667fa53bf9ef3d0f26cd5e8ae0616fe",
    "control/angle_guard.py": "6fcffb48149f453099d0eb0aebde912ad6715016695fd532d4f1733c4805b93b",
    "reply_plan.py": "24f9ce1e73c0cc1971e208db3ee95e2c875dde67d039cebf6ae7469c46e46b91",
    "thinking.py": "66e6e30671bcbe9853c9414d6ba853bca79fa8a53fc1e424b078b67c4c9436dd",
    "memory/privacy.py": "4bcd63d4d5951d182d964b0d6a718c0e9715b7b1512d60bc15893f13c82941b4",
    "memory/retrieval/types.py": "7831c73ae5e257ddaffc4c523e7ef31aa1964f1dabc8f283e312af08b0a3aadd",
    "capability_agents/registry.py": "96c86e2037bbbadc10f8bf3c12c240aa14df1bb2befdfb0bfdbcdbaa04974e12",
    "capability_agents/persistence.py": "6ca1507b035ee742cab450ab3a50bf4acd5d9ed721b5f51d6e3209b31192a3a4",
    "mcp/__init__.py": "7f525ecd6414eac2d2854a3b7d4a31a97b04615e20dde26a522f8bdb7364d176",
    "mcp/transport.py": "a68c323fe6985c7e2538e0131318339c6ee3b3f39814e739a9cd3b897c29c0ff",
    "mcp/client.py": "494c638bd191e802faf51e26dd2b154109afd1a22f8e9a7db04b71330ee3c903",
    "mcp/mcp_tools_config.py": "cf93d039aa41fca1d20c9bdd8b771fe7cb920d7759bb9149691433004b53bb83",
    "mcp/utils.py": "45262af1bb8dd901d2b41725f7a5f6e2ee47f0c48128f6f4aae6c43a51dbe3bc",
    "mcp/node_profile.py": "6d16b25de9a46043c391aaf28962a5f4b8f25a179552011c72e234ae0a2d2799",
    "memory/observer.py": "e4b5608a3f84147938c8286d5ef3b0cea994cb543062cb6a8eb1960d785835ec",
    "persona/models.py": "3afe9d61425f1ec36646fc6c08ccafb07d9a617c45a2172e3b6bf72b8d9b9b72",
    "text_chunk.py": "5fc63bea815cc6ea2c68747ea499789f2ed5f6291b65b7fad7645451cf72efac",
    "memory/scope.py": "98e940aaf7622c02865dc91030636d2d5cedf6f6f08c52babfd48c44834205c5",
    "mcp/config_manager.py": "5f43fc288c196f3683e1f027c154733a3d0acb3a643d088e61657974587525dd",
    "trigger_bridge.py": "0e0b607064f3457133f73c1d0a4e46ee7ee84a2153ee69d68545d70b12cbf0e2",
    "agent_node/__init__.py": "446b595024d88e0d7ea543fe6dcf98d6348b62c18f07a3f37f11ac2c64d05538",
    "agent_node/models.py": "affbe34c4d100f068eeb5708465e309ed333f4d75ff5113ea0f10b01e13c0f9d",
    "agent_node/registry.py": "41d6ba047e63fbdd1d22962f40867a707a0e69534e12d17a421f2a9650d25584",
    "agent_node/tool_packs.py": "ea5238fd2b4f6b2b5d958c682a35fd3e2c86f22073aa7f0695642f4eee133a3c",
    "agent_node/tool_scope.py": "301c322a30e3c04889c3d3bfa8ab5d883a10068b56901b6ec3674384f3f99a58",
    "agent_node/persona_proj.py": "f25a5b7f0d3ae5197d651613fa6326d5a30293afe5f7455fcb67ff6373d0fd4a",
    "base_prompts.py": "4da6942e2559f92d33609a3969eb728e5302ee66a9f7b56209a96c3697c45919",
    "content_guard.py": "3dfb21d1b9b28bb8eec951c2ec045a0057ae4dd0f88f6735be5360a3a8c2ab98",
    "prompt_group/catalog.py": "a8503cfb761c5a8f17c703abececb79850e5911a6f437cdac9a43fe23af99c09",
    "interaction_scaffold.py": "ce3a2fa2cb91f1bab95fadbad00dc164ce0387226d737d8b7f195619650d1742",
    "protocol_text.py": "bbfc987d39102035367834ab276ae2ecb0fd1ab8964ea8bba5b39b59e682433f",
    "persona/speaking_ctx.py": "2f8b1c6504b47532a1c2c1dcc73fcbd686a14e1068ca9690880319c8f3569a80",
    "command_aside/capture.py": "6bf643d5ea9387bff46a611f3bf54399fe3de03cd9baf3cfa036d9f765856d55",
    "command_aside/runner.py": "3e9d2eb4c99a91d477b3e1421e816361417cf1d47cb1a3eb852c6d53f6c4d939",
    "outbound.py": "b2e491915c5dba08a42b97787640cdbada84b61dc151aeb4370029b0fec7a317",
    "configs/models.py": "b470a20b903d3e1efa83439675f73e5eead0605d1e68cc189c7104969d067e90",
    "configs/provider_config_manager.py": "22a6ac44d3c96a0b07e878dda79cf02429594d7e7a3c509a70d5293330a60fab",
    "configs/task_kinds.py": "9b5981d643588b83e2ab6af46473047e15ec2756fad527cb5cbc424e7084e0d3",
    "history_format.py": "573d2e0203bdb31fafc21c518c27e5b63eef628c31cf4bfdfae12daac94e28b3",
    "agent_run/support.py": "18f06be95fa35a56d1d63e963bf1914cb28deb35a8e48c469871f19ff835e678",
    "resource.py": "5ed4fe542ba21f4cd503f46d0fbbd321bd58fbf7d1e0f5e9b642e5fcc667c853",
    "models.py": "732b69feacd049367ddd8a0e11c728f3694429b39e5f084eeb120dafee024306",
    "register.py": "269565e79bed0a071e50a5069bbb5053d958eb4403146ac9fcc529057d5850b1",
    "tool_health.py": "8dc6201f4313b751c34e1e7066267b19da28ea933aa1c61a799f0da3a174c2ac",
    "entity_index.py": "2ccdd87ac58ae4e315eb8f01ace49a560e6ba1168c03127a17136b0b4c6fe859",
    "control/lines.py": "994149cb7155db3bb802e61a2f79717653d4bb247dee15670a0cf88bf8735319",
    "schema_brief.py": "dcf9d0473b0b4cff0379c29aa4f60ef07ffe6bb05b02b419895163865c6d30a3",
    "hooks/__init__.py": "650dbb1f812b064d65006a24e74d41b7eed9356f0ed289372e5a3fe58db64a75",
    "hooks/dispatch.py": "e5ece0be2ec5c4225c9ef81887479ef4222ae99dc9485d401af0934764c1db5b",
    "hooks/markers.py": "6c972b56e4a55194a0a19e29ca5f5eb898acee0aa162d38a55d85011ff197bf6",
    "hooks/models.py": "b81942576f9085fb98795b9c07d126670f70c1eff6ddfe2f0cb3e98a85d3c23d",
    "hooks/points.py": "769b9c8ab47f12437fd2d878261dc8f5f43b5a70b3323d187bab875513a389fc",
    "hooks/registry.py": "ed7920b0639649f4525d94c626f5264b3abdd5c09655363c548a7749d736914c",
    "kits/__init__.py": "1ec81c162e00e0a768cb76ef9bacbcb1bf7d3e0901f07a4992f31f416c53dcaf",
    "kits/base.py": "b856aa82b3147b61bb80ebe0461b8208d8b2cc54d5722c4c1161dadd567ed58a",
    "kits/compose.py": "0cad6f704a56935eee9e0b0e28508f097d8367197831dab4c4af3a1457fa9e47",
    "kits/registry.py": "3435bf030b9bf834e4caf9f5c024f41dbc7a3ac4b2bdb664c036a8d0940ba814",
    "configs/ai_config.py": "ac44968e5e9ee203f6fa482efacca98110c6eb230a5fe20407e4f7398a15f3f5",
    "memory/config.py": "0a35572bfba7615d0ffb11e7ca227872b9aebdb416a66dba0957546d6b216641",
    "rag/__init__.py": "62f04fef77da52ff6dcbbc06db0443ac1a6851540c9c0cf8da3e607ce05de1ca",
    "rag/shell.py": "fe4c3e128a3ffa5ae1723afec23ed95be7fe885b4465542fa17d6d0a5f0cd644",
    "rag/base.py": "fa10f60d7d737e1e89c8df138ffaa978bc1a93f4a81e7d8400d39f965befcdc0",
    "rag/embedding_registry.py": "df8c86c2be109f28685bf76d67e7b9a2f20d06f86a5405184f9223be27d27fe8",
    "rag/embedding/__init__.py": "5707f3cd0aace3af005d6e3a389b3a96aa788dc68fdd530e646891a922834bb9",
    "rag/embedding/factory.py": "a3bf38559af6f3bb9f1a98cdd6266f74b8a8ff8aa1f068a8e6b9213da75ed812",
    "rag/embedding/local.py": "1858c2296cba248f6580d92765710954df2edc9c532b55b74a81ddea43a25834",
    "rag/embedding/openai.py": "9dba7a35d14028fc90864120da2dcb37ad833db8a6833d69faf4a4ffe1981014",
    "rag/embedding/base.py": "f3b21dd4b516cd003a7a840252bb5e6753919c6649078da90afbfee296808659",
    "rag/embedding/modality.py": "61ca39cbf78374025b1e0b0f84db7845af5bdf3d3c2b63357f9502669ae44311",
}


def _rag_base(data):
    # Only keep local metadata, hashing, and pre-initialization dimension checks.
    # Never start an embedding client or initiate a model download.
    prelude = """from __future__ import annotations
import hashlib, json, uuid
from typing import Final
from gsuid_core.data_store import AI_CORE_PATH
from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.ai_core.configs.ai_config import ai_config, local_embedding_config, rerank_model_config
from port_errors import Unsupported
LOCAL_QDRANT_DB_PATH = AI_CORE_PATH / "local_qdrant_db"
"""
    names = set("""DEFAULT_DIMENSION EMBEDDING_MODEL_NAME MODELS_CACHE DB_PATH RERANK_MODELS_CACHE
RERANKER_MODEL_NAME TOOLS_COLLECTION_NAME KNOWLEDGE_COLLECTION_NAME IMAGE_COLLECTION_NAME
RAG_BATCH_SIZE RAG_LOCAL_EMBED_BATCH_SIZE RAG_REMOTE_EMBED_BATCH_SIZE RAG_UPSERT_BATCH_SIZE
is_enable_ai is_enable_rerank get_dimension get_strict_dimension ensure_embedding_dimension
get_rag_embed_batch_size get_rag_upsert_batch_size
_DENSE_CALIBRATION_PIVOT get_dense_score_scale scale_dense_threshold calibrate_dense_score
get_point_id calculate_hash embedding_model embedding_provider client init_embedding_model""".split())
    parts = [prelude]
    for node in ast.parse(data).body:
        if isinstance(node, ast.AnnAssign):
            key = node.target.id
        elif isinstance(node, ast.Assign):
            key = getattr(node.targets[0], "id", None)
        else:
            key = getattr(node, "name", None)
        if key not in names:
            continue
        if key == "init_embedding_model":
            node.body = node.body[:3] + ast.parse(
                "raise Unsupported('embedding initialization requires a host backend')"
            ).body
        names.remove(key)
        parts.append(ast.unparse(node))
    if names:
        raise ValueError(f"missing RAG declarations: {sorted(names)}")
    return "\n\n".join(parts).encode()


def _provider(data, local):
    tree = ast.parse(data)
    if local:
        # The built-in model catalogue is pure metadata. Stop before the
        # optional SDK lookup and never import the filesystem-backed loader.
        tree = ast.parse(_declarations(data, """from dataclasses import dataclass
from .base import EmbeddingProvider
from .static_mmap import find_known_static_model
from port_errors import Unsupported
""", "FastEmbedModelSpec resolve_fastembed_model_spec LocalEmbeddingProvider"))
        resolver = next(n for n in tree.body if isinstance(n, ast.FunctionDef))
        cutoff = next(i for i, n in enumerate(resolver.body) if isinstance(n, ast.ImportFrom)
                      and n.module == "gsuid_core.ai_core.rag.base")
        resolver.body[cutoff:] = ast.parse(
            "raise Unsupported('external embedding catalogues require a host backend')"
        ).body
        blocked = {"__init__"}
        reason = "local embeddings require a host model directory"
    else:
        blocked = {"_call_api", "_call_image_api", "embed", "embed_image"}
        reason = "remote embedding requests require an authorized host transport"
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in blocked:
            node.body = ast.parse(f"from port_errors import Unsupported\nraise Unsupported({reason!r})").body
            blocked.remove(node.name)
    if blocked:
        raise ValueError(f"missing embedding methods: {sorted(blocked)}")
    return ast.unparse(tree).encode()


def _declarations(data, prelude, names):
    missing = set(names.split())
    parts = [prelude]
    for node in ast.parse(data).body:
        if isinstance(node, ast.Assign):
            key = getattr(node.targets[0], "id", None)
        elif isinstance(node, ast.AnnAssign):
            key = getattr(node.target, "id", None)
        else:
            key = getattr(node, "name", None)
        if key in missing:
            missing.remove(key)
            if key == "__all__":
                public = [item for item in ast.literal_eval(node.value) if item in names.split()]
                parts.append(f"__all__ = {public!r}")
            else:
                parts.append(ast.unparse(node))
    if missing:
        raise ValueError(f"missing AI declarations: {sorted(missing)}")
    return "\n\n".join(parts).encode()


def _model_settings(data):
    # Config resolution is independent of model SDKs and network transports.
    return _declarations(data, """from __future__ import annotations
import hashlib, json, math
from dataclasses import dataclass, field
from typing import Literal
from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.utils.path_safety import is_safe_filename
from gsuid_core.utils.plugins_config.gs_config import StringConfig
from .ai_config import ai_config
from .task_kinds import TaskLevel, parent_task_kind
from .provider_config_manager import provider_manager
ThinkingLevel = bool | Literal["minimal", "low", "medium", "high", "xhigh", "max"]
""", """
PROVIDER_CONFIG_SEPARATOR SUPPORTED_PROVIDERS RequestMethod _MODEL_CLIENT_GENERATIONS
parse_provider_config_name format_provider_config_name normalize_provider_config_name
THINKING_LEVEL_MAP _OMIT_EFFORT to_thinking_level OpenAIConfiguredEffort to_openai_effort
to_request_method _CUMULATIVE_USAGE_URL_KEYWORDS _resolve_continuous_usage
get_openai_config_by_name get_anthropic_config_by_name get_gemini_config_by_name
GEMINI_OFFICIAL_BASE_URL _GEMINI_BASE_URL_SUFFIXES normalize_gemini_base_url
get_high_level_config_name get_low_level_config_name
TASK_ROUTE_LEVEL_REFS TaskRouteSource TaskModelOverride TaskModelRoute get_level_primary get_level_secondary
_level_primary _level_secondary provider_config_exists get_task_model_overrides save_task_model_overrides
TaskGraphNodeRole TaskGraphPos TaskGraphHubNode TaskModelGraph _parse_graph_pos _parse_graph_role
get_task_model_graph save_task_model_graph sync_saved_graph_slot list_active_provider_config_refs
resolve_task_route get_config_name_for_task get_2nd_config_name_for_task get_max_concurrency_for_config
_get_provider_string_config get_model_config_by_full_name get_model_config_for_task
get_provider_for_task get_model_fingerprint_for_task
""")


def _trigger_bridge(data):
    # Keep the native context, callback and RM collector. Tool registration needs
    # PydanticAI and is skipped by the native SV decorator when AI is disabled.
    bridge = _declarations(data, """import contextvars
from typing import Any, Dict, List, Optional, TypeGuard, Union
from gsuid_core.bot import Bot
from gsuid_core.models import Event, Message
from gsuid_core.utils.resource_manager import RM
""", """
_AI_CALL_CONTEXT _MCP_TRIGGER_REGISTRY ai_return MockBot _is_image_string _message_to_text
_as_str_list _ctx_str_list _is_mcp_extra _remember_mcp_image_ids _append_mcp_av_notes
_assemble_trigger_output run_trigger_via_mockbot
""")
    tree = ast.parse(bridge)
    proxy = next(node for node in tree.body if isinstance(node, ast.ClassDef))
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
    replay = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef))
    replay.body.insert(-1, ast.parse("_check_active()").body[0])
    return ast.unparse(tree).encode()


def _node_layer(data, name):
    """Only the current plugin's in-memory nodes and default prompt templates."""
    tree = ast.parse(data)
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef):
            continue
        if node.name == "_fill_plugin_if_empty":
            node.body = ast.parse("from gsuid_core.ai_core import claim_node\nclaim_node(node)").body
        elif node.name == "_project":
            node.body = ast.parse("""
if (_persona_root() / persona_name / 'persona.md').exists():
    raise _Unsupported("persona projection requires host configuration")
return None
""").body
        elif node.name in ("persona_capability_spec", "get_tool_scope"):
            # Preserve the default scope. A requested host persona must not fall
            # through native's optional-import fallback to a fully open scope.
            first = int(ast.get_docstring(node) is not None)
            node.body = node.body[:first + 1] + ast.parse(
                "raise _Unsupported('named personas require host configuration')"
            ).body
        elif node.name == "format_capability_roster":
            node.body[-2:] = ast.parse("""
from gsuid_core.ai_core.prompt_group.catalog import _ROSTER_WRAP
return _ROSTER_WRAP.replace('{{lines}}', '\\n'.join(lines))
""").body
    return _guarded(ast.unparse(tree).encode(), name)


def _guarded(data, name):
    """Bind registry calls and delayed decorators to the originating worker."""
    tree = ast.parse(data)
    start = int(ast.get_docstring(tree) is not None)
    while isinstance(tree.body[start], ast.ImportFrom) and tree.body[start].module == "__future__":
        start += 1
    tree.body[start:start] = ast.parse(
        "from gsuid_core.ai_core import check_active as _check_active\n"
        "from port_errors import Unsupported as _Unsupported"
    ).body
    for node in ast.walk(tree):
        if isinstance(node, ast.Try) and (name == "configs/models.py" or (
                name == "register.py" and isinstance(node.body[0], ast.ImportFrom)
                and node.body[0].module == "gsuid_core.ai_core.configs.ai_config")):
            # Native optional imports catch Exception. A denied host capability
            # must not turn into permission to proceed with registration.
            node.handlers.insert(0, ast.ExceptHandler(
                type=ast.Name(id="_Unsupported"), body=[ast.Raise()]
            ))
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if node.name == "_import_builtin_kits":
            node.body = ast.parse("raise _Unsupported('built-in kits require a host AI backend')").body
        elif node.name in ("execute_guarded_tool", "user_has_active_schedules"):
            node.body = ast.parse("raise _Unsupported('AI execution requires an authorized host backend')").body
        elif ((node in tree.body and not node.name.startswith("_"))
              or (name in ("mcp/__init__.py", "multimodal/__init__.py") and node.name == "__getattr__")
              or node.name == "decorator" or (name == "kits/base.py" and node.name == "unregister")
              or (name == "agent_node/tool_scope.py" and node.name == "tool_enabled")):
            offset = int(ast.get_docstring(node) is not None)
            node.body.insert(offset, ast.parse("_check_active()").body[0])
    return ast.unparse(tree).encode()


def _lazy_exports(data, name, public):
    """Keep native lazy imports for reviewed exports bound to this generation."""
    export_map = next(n for n in ast.parse(data).body if isinstance(n, ast.AnnAssign)
                      and n.target.id == "_EXPORTS")
    exports = ast.literal_eval(export_map.value)
    subset = {key: exports[key] for key in public.split()}
    return _guarded(_declarations(data, f"""import importlib
_EXPORTS = {subset!r}
__all__ = list(_EXPORTS)
""", "__getattr__"), name)


def _mcp_layer(data, name):
    """Keep declarations and argument mapping independent of MCP clients and servers."""
    if name == "mcp/__init__.py":
        # Preserve lazy imports. Reading a tool definition must not create settings.
        return _lazy_exports(data, name, """
MCPToolInfo MCPToolResult MCPConfig MCPToolDefinition parse_mcp_tool_id
format_mcp_tool_id MCP_TRANSPORT_STDIO MCP_TRANSPORT_SSE MCP_TRANSPORT_STREAMABLE_HTTP
MCP_HTTP_TRANSPORTS normalize_mcp_transport detect_mcp_transport resolve_mcp_transport
is_http_mcp_transport MCP_PROVIDER get_mcp_tool_id get_mcp_tool_id_optional
get_mcp_tool_details build_mcp_arguments is_mcp_provider
""")
    if name == "mcp/config_manager.py":
        return _declarations(data, """from typing import Any, Literal, Optional, TypedDict
from dataclasses import field, dataclass
from gsuid_core.i18n import t as i18n_t
from .transport import MCP_TRANSPORT_STDIO, is_http_mcp_transport, resolve_mcp_transport
""", """
MCP_TOOL_ID_SEPARATOR MCP_CONFIG_SCHEMA_VERSION MarketMeta GeneratedProfile MCPServerDraft
parse_market_meta parse_generated_profile parse_mcp_json_server MCPToolDefinition
input_schema_to_parameters MCPConfig parse_mcp_tool_id format_mcp_tool_id
""")
    if name == "mcp/client.py":
        return _declarations(data, "from dataclasses import dataclass\nfrom typing import Any",
                             "MCPToolInfo MCPToolResult")
    if name == "mcp/utils.py":
        return _guarded(_declarations(data, """import re
from typing import Any, Optional
from gsuid_core.i18n import t
from gsuid_core.utils.plugins_config.models import GsStrConfig
from .mcp_tools_config import mcp_tools_config
""", """
MCP_PROVIDER get_mcp_tool_id get_mcp_tool_id_optional _PARAMS_PREFIX get_mcp_tool_details
build_mcp_arguments is_mcp_provider _INSTRUCTION_WRAPPER_RE sanitize_mcp_text
"""), name)
    if name == "mcp/mcp_tools_config.py":
        return data.replace(b"from gsuid_core.utils.plugins_config.gs_config import StringConfig",
                            b"from gsuid_core.ai_core import AIConfig as StringConfig")
    if name == "mcp/node_profile.py":
        return _declarations(data, """import re, hashlib
from typing import Any, List, Literal, Optional
from ..agent_node import TASK_BASICS_PACK, AgentNode
from ..capability_agents.persistence import MCPNodeOverlay
from .config_manager import MCPConfig
""", """
MCP_NODE_PREFIX _MCP_NODE_PROMPT _GENERIC_VERBS mcp_node_id _safe_ident_part
mcp_registered_tool_name mcp_plugin_name has_cjk first_line first_sentence _description_rest
effective_description tools_hash split_ident _market_chinese_name gen_when_to_use
gen_brand_keywords gen_match_keywords mcp_tool_covers build_mcp_node_base apply_mcp_overlay
_overlay_str_field _overlay_list_field _overlay_bool_field compute_mcp_overlay
""")
    if name == "mcp/transport.py":
        return data
    raise ValueError(f"unreviewed MCP module: {name}")


def verified_ai():
    # The normal package initializers also install workers and transports.
    # Keep the public imports for the local configuration and name helpers.
    files = {
        "plugin_ai_resources/memory/__init__.py": (
            b"from .config import memory_config\nfrom .scope import ScopeType, make_scope_key\n"
            b"from .observer import ObservationRecord, parse_iso_or_unix_timestamp\n"
        ),
        "plugin_ai_resources/capability_agents/__init__.py": (
            b"from .registry import CapabilityAgentProfile, register_capability_agent\n"
            b"from .persistence import (AgentNodeDTO, is_user_profile, get_profile_as_dto, "
            b"get_profile_source, export_all_profiles_as_dto)\n"
        ),
        "plugin_ai_resources/persona/__init__.py": (
            b"from .models import PersonaMetadata\n"
            b"from .resource import extract_tone_markers, reply_ends_with_tone_marker\n"
        ),
    }
    for name, digest in DIGESTS.items():
        data = verified_source(REFERENCE, "gsuid_core/ai_core/" + name, digest, commit=COMMIT)
        if name == "memory/scope.py":
            data = _declarations(data, "from enum import Enum",
                                 "ScopeType make_scope_key self_scope_key scope_key_for_conversation")
        elif name == "memory/observer.py":
            data = _declarations(data, """import re
from datetime import datetime, timezone
from dataclasses import dataclass
from typing import Optional
""", """
_TIMESTAMP_STRPTIME_FORMATS _PAREN_WEEKDAY_RE parse_iso_or_unix_timestamp
ObservationRecord format_pending_line
""")
        elif name == "memory/privacy.py":
            # These filters consume only their arguments. Leave out database joins,
            # scope discovery and enforcement on a host's live memory context.
            data = _declarations(data, """from __future__ import annotations
import re
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Sequence
if TYPE_CHECKING:
    from gsuid_core.message_history import MessageRecord
    from .retrieval.types import Edge, Entity, Episode
""", """
_PERSON_ENTITY_TYPE_MARKERS _LINE_SPEAKER_RE _INLINE_SPEAKER_RE utc_timestamp
_contains_exact_uid parse_group_from_scope parse_iso_ts _is_self_or_empty
_is_assistant_line is_assistant_episode _is_assistant_episode episode_belongs_to_user
_line_speaker_uid _is_assistant_uid _speaker_uids excise_group_episode_content_for_user
_entity_ts _group_watermark_ok filter_group_entities_by_watermark filter_group_episodes_by_watermark
_episode_speakers _is_pure_user_turn collect_dm_user_turns filter_dm_episodes_for_user
filter_dm_edges_for_user filter_dm_entities_for_user prefix_group_tag
_record_relates_with_index filter_records_for_user
""")
        elif name.startswith("mcp/"):
            data = _mcp_layer(data, name)
        elif name == "control/directive.py":
            data = _declarations(data, """from __future__ import annotations
from typing import Literal, Mapping, Sequence
from dataclasses import field, dataclass
""", """
DirectiveKind ObligationKind CONTROL_ENVELOPE_TAG Evidence Obligation Directive
obligation_satisfied render_control_envelope
""")
        elif name == "multimodal/__init__.py":
            # Reuse the worker's image limits and private path checks. SDK message
            # types, media upload and process-backed decoders are not available.
            data = _lazy_exports(data, name, """
is_gemini_file_uri video_delivery_mode sniff_image_mime guess_image_mime_from_name
unwrap_image_url encode_pil_image decode_data_or_base64_uri bytes_from_inline_image_ref
decode_local_or_inline_image_bytes normalize_inline_image bytes_to_data_uri
""")
        elif name == "multimodal/gemini_files.py":
            data = _declarations(data, "", "GEMINI_FILE_URI_PREFIX is_gemini_file_uri __all__")
        elif name == "multimodal/openai_files.py":
            data = _guarded(_declarations(data, """from __future__ import annotations
from typing import Literal, TypedDict
from pydantic import JsonValue, TypeAdapter
from gsuid_core.i18n import t
from gsuid_core.logger import logger
""", """
_VIDEO_EXT VideoDeliveryMode OpenAIVideoInputFormat OpenAIChatVideoUrlPart
_EXTRA_ADAPTER parse_video_part_extra openai_chat_video_url_part video_delivery_mode video_filename __all__
"""), name)
        elif name == "capability_agents/registry.py":
            data = _guarded(data, name)
        elif name == "capability_agents/persistence.py":
            data = _guarded(_declarations(data, """from typing import List, Literal, Optional, TypedDict
from ..agent_node import AgentNode, get_node
""", """
ProfileSource ProfileSourceWithMissing MCPNodeOverlay AgentNodeDTO _node_to_dto
is_user_profile get_profile_source export_all_profiles_as_dto get_profile_as_dto
"""), name)
        elif name == "persona/models.py":
            data = _declarations(data, "from dataclasses import dataclass", """
SUPPORTED_AUDIO_FORMATS SUPPORTED_IMAGE_FORMATS IMAGE_MIME_TYPES MAX_FILE_SIZE
validate_image_type validate_audio_type _builtin_persona_name PersonaMetadata
""")
        elif name == "persona/resource.py":
            data = _declarations(data, "import re\nfrom typing import Tuple", """
_STYLE_BLOCK_RE _STYLE_INLINE_RE _TONE_BLOCK_RE _TONE_INLINE_RE _IDENTITY_RE
_TONE_SKIP_LINE_PREFIXES _TONE_SKIP_TOKENS _TONE_SPLIT_RE _TONE_PUNCT_ONLY_RE
_TONE_TRAIL_PUNCT _NAME_RE _INTEREST_RE _PRESENCE_TOPIC_RE _PRESENCE_EXAMPLE_RE
_META_LINE_PREFIXES _pick_concrete_line extract_tone_markers reply_ends_with_tone_marker
extract_compact_persona allocate_copy_name
""")
        elif name == "thinking.py":
            data = _declarations(data, "", "_normalize_thinking_tags ThinkTagSplitter _partial_token_suffix")
        elif name == "trigger_bridge.py":
            data = _guarded(_trigger_bridge(data), name)
        elif name.startswith("agent_node/") and not name.endswith("__init__.py"):
            data = _node_layer(data, name)
        elif name == "base_prompts.py":
            data = _guarded(_declarations(data, """
def framework_constraints(persona_name):
    if persona_name:
        raise _Unsupported("named prompt groups require host configuration")
    return FRAMEWORK_CORE_CONSTRAINTS.strip()
""", "FRAMEWORK_CORE_CONSTRAINTS join_framework_constraints"), name)
        elif name == "prompt_group/catalog.py":
            data = _declarations(data, "", "_ROSTER_WRAP BUILTIN_PERSONA_NAME")
        elif name == "interaction_scaffold.py":
            data = _declarations(data, "", "MAIN_AGENT_CORE_TOOLS")
        elif name == "configs/models.py":
            data = _guarded(_model_settings(data), name)
        elif name == "command_aside/runner.py":
            data = _guarded(_declarations(data, """from __future__ import annotations
import inspect
from types import FunctionType, MethodType
from gsuid_core.trigger import Trigger
""", "trigger_command_key"), name)
        elif name == "outbound.py":
            data = _guarded(_declarations(data, """from __future__ import annotations
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from gsuid_core.models import Event
""", """
_RunImageDeliveryState _outbound_image_label _run_image_state ledger_group_key
format_meme_placeholder format_outbound_image_placeholder set_outbound_image_label
get_outbound_image_label reset_outbound_image_label note_run_image_delivered
has_run_delivered_image take_run_image_delivered reset_run_image_delivered
"""), name)
        elif name == "agent_run/support.py":
            data = _guarded(_declarations(data, "from typing import Dict, Optional\nfrom gsuid_core.models import Event",
                                          "turn_reply_metadata"), name)
        elif name == "rag/base.py":
            data = _rag_base(data)
        elif name == "rag/embedding/static_mmap.py":
            data = _declarations(data, "from dataclasses import dataclass",
                                 "STATIC_MAX_LENGTH KnownStaticModel KNOWN_STATIC_MODELS find_known_static_model")
        elif name in ("rag/embedding/local.py", "rag/embedding/openai.py"):
            data = _provider(data, name.endswith("/local.py"))
        elif name == "configs/ai_config.py":
            data = data.replace(
                b"from gsuid_core.utils.plugins_config.gs_config import GsDivider, StringConfig",
                b"from gsuid_core.utils.plugins_config.gs_config import GsDivider\n"
                b"from gsuid_core.ai_core import AIConfig as StringConfig",
            )
        elif name in ("register.py", "tool_health.py", "entity_index.py", "history_format.py", "time_display.py",
                      "configs/provider_config_manager.py", "configs/task_kinds.py", "persona/speaking_ctx.py",
                      "command_aside/capture.py",
                      "rag/embedding_registry.py", "rag/embedding/factory.py",
                      "hooks/registry.py", "hooks/dispatch.py", "kits/base.py",
                      "kits/__init__.py", "kits/compose.py", "kits/registry.py"):
            data = _guarded(data, name)
        compile(data, name, "exec")
        target = "plugin_ai_resources/" + name
        if "/" in name and not name.startswith("rag/"):
            files[target.rpartition("/")[0] + "/"] = b""
        notice = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt.\n"
        files[target] = notice.encode() + data
    return files
