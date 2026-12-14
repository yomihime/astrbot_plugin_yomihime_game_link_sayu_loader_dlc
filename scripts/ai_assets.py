"""Build the plugin-facing AI registry and the native AI-off behavior."""

import ast

from current_reference import COMMIT, REFERENCE
from sign_assets import verified_source

DIGESTS = {
    "protocol_text.py": "bbfc987d39102035367834ab276ae2ecb0fd1ab8964ea8bba5b39b59e682433f",
    "persona/speaking_ctx.py": "2f8b1c6504b47532a1c2c1dcc73fcbd686a14e1068ca9690880319c8f3569a80",
    "command_aside/capture.py": "6bf643d5ea9387bff46a611f3bf54399fe3de03cd9baf3cfa036d9f765856d55",
    "command_aside/runner.py": "3e9d2eb4c99a91d477b3e1421e816361417cf1d47cb1a3eb852c6d53f6c4d939",
    "outbound.py": "b2e491915c5dba08a42b97787640cdbada84b61dc151aeb4370029b0fec7a317",
    "configs/models.py": "0533fce3980e36755139c8f77dd3b0ed7cd8c8c43c423e88b26b0af46a99cd7a",
    "configs/provider_config_manager.py": "b0e882d0c8b5b8c173bc1df738f97bd9da567b870cf96abe246898baeb898f2b",
    "configs/task_kinds.py": "9b5981d643588b83e2ab6af46473047e15ec2756fad527cb5cbc424e7084e0d3",
    "history_format.py": "2006b8c482f586cdead55731773a5c08ab085c7257ba90ecb7f5c4a39d99e366",
    "agent_run/support.py": "18f06be95fa35a56d1d63e963bf1914cb28deb35a8e48c469871f19ff835e678",
    "resource.py": "5ed4fe542ba21f4cd503f46d0fbbd321bd58fbf7d1e0f5e9b642e5fcc667c853",
    "models.py": "732b69feacd049367ddd8a0e11c728f3694429b39e5f084eeb120dafee024306",
    "register.py": "269565e79bed0a071e50a5069bbb5053d958eb4403146ac9fcc529057d5850b1",
    "tool_health.py": "8dc6201f4313b751c34e1e7066267b19da28ea933aa1c61a799f0da3a174c2ac",
    "entity_index.py": "2ccdd87ac58ae4e315eb8f01ace49a560e6ba1168c03127a17136b0b4c6fe859",
    "control/lines.py": "3373f7cedd4c4f39c16ad14bfb3405becb6a25e0f7d021271964487994ddd8f0",
    "schema_brief.py": "dcf9d0473b0b4cff0379c29aa4f60ef07ffe6bb05b02b419895163865c6d30a3",
    "hooks/__init__.py": "650dbb1f812b064d65006a24e74d41b7eed9356f0ed289372e5a3fe58db64a75",
    "hooks/dispatch.py": "e5ece0be2ec5c4225c9ef81887479ef4222ae99dc9485d401af0934764c1db5b",
    "hooks/markers.py": "6c972b56e4a55194a0a19e29ca5f5eb898acee0aa162d38a55d85011ff197bf6",
    "hooks/models.py": "a1a03b470853b82987725134d85d6b20e72f56b1f31a0254341e6be69d068baa",
    "hooks/points.py": "769b9c8ab47f12437fd2d878261dc8f5f43b5a70b3323d187bab875513a389fc",
    "hooks/registry.py": "ed7920b0639649f4525d94c626f5264b3abdd5c09655363c548a7749d736914c",
    "kits/__init__.py": "1ec81c162e00e0a768cb76ef9bacbcb1bf7d3e0901f07a4992f31f416c53dcaf",
    "kits/base.py": "b856aa82b3147b61bb80ebe0461b8208d8b2cc54d5722c4c1161dadd567ed58a",
    "kits/compose.py": "0cad6f704a56935eee9e0b0e28508f097d8367197831dab4c4af3a1457fa9e47",
    "kits/registry.py": "3435bf030b9bf834e4caf9f5c024f41dbc7a3ac4b2bdb664c036a8d0940ba814",
    "configs/ai_config.py": "c41d15ac6be074b78f6880e7f41db58ce540f5c9f28c370a15a0414bb4f754d8",
    "memory/config.py": "0a35572bfba7615d0ffb11e7ca227872b9aebdb416a66dba0957546d6b216641",
    "rag/__init__.py": "62f04fef77da52ff6dcbbc06db0443ac1a6851540c9c0cf8da3e607ce05de1ca",
    "rag/shell.py": "fe4c3e128a3ffa5ae1723afec23ed95be7fe885b4465542fa17d6d0a5f0cd644",
    "rag/base.py": "672ef9137fcdd8d2e42a15b0b9949deb86598787bd5c6c175230d80ca85c9543",
    "rag/embedding_registry.py": "df8c86c2be109f28685bf76d67e7b9a2f20d06f86a5405184f9223be27d27fe8",
    "rag/embedding/__init__.py": "5707f3cd0aace3af005d6e3a389b3a96aa788dc68fdd530e646891a922834bb9",
    "rag/embedding/factory.py": "a3bf38559af6f3bb9f1a98cdd6266f74b8a8ff8aa1f068a8e6b9213da75ed812",
    "rag/embedding/local.py": "145287941c7968b0cee60fdecaa0bfa34b07829b4b70ee0c7012a9358185a1ba",
    "rag/embedding/openai.py": "9dba7a35d14028fc90864120da2dcb37ad833db8a6833d69faf4a4ffe1981014",
    "rag/embedding/base.py": "76c5ed4c3fc2685bf376df9634c0e0e35a22b2feaf7fc30d93978f72641b4dc6",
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
        # Expose the original constructor and methods without importing the
        # filesystem-backed mmap loader into a plugin worker.
        tree.body = [node for node in tree.body if (
            isinstance(node, ast.ImportFrom) and node.module == "gsuid_core.ai_core.rag.embedding.base"
        ) or (isinstance(node, ast.ClassDef) and node.name == "LocalEmbeddingProvider")]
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
GEMINI_OFFICIAL_BASE_URL normalize_gemini_base_url get_high_level_config_name get_low_level_config_name
TASK_ROUTE_LEVEL_REFS TaskRouteSource TaskModelOverride TaskModelRoute get_level_primary get_level_secondary
_level_primary _level_secondary provider_config_exists get_task_model_overrides save_task_model_overrides
TaskGraphNodeRole TaskGraphPos TaskGraphHubNode TaskModelGraph _parse_graph_pos _parse_graph_role
get_task_model_graph save_task_model_graph sync_saved_graph_slot list_active_provider_config_refs
resolve_task_route get_config_name_for_task get_2nd_config_name_for_task get_max_concurrency_for_config
_get_provider_string_config get_model_config_by_full_name get_model_config_for_task
get_provider_for_task get_model_fingerprint_for_task
""")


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
              or node.name == "decorator" or (name == "kits/base.py" and node.name == "unregister")):
            offset = int(ast.get_docstring(node) is not None)
            node.body.insert(offset, ast.parse("_check_active()").body[0])
    return ast.unparse(tree).encode()


def verified_ai():
    files = {}
    for name, digest in DIGESTS.items():
        data = verified_source(REFERENCE, "gsuid_core/ai_core/" + name, digest, commit=COMMIT)
        if name == "configs/models.py":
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
        elif name in ("rag/embedding/local.py", "rag/embedding/openai.py"):
            data = _provider(data, name.endswith("/local.py"))
        elif name == "configs/ai_config.py":
            data = data.replace(
                b"from gsuid_core.utils.plugins_config.gs_config import GsDivider, StringConfig",
                b"from gsuid_core.utils.plugins_config.gs_config import GsDivider\n"
                b"from gsuid_core.ai_core import AIConfig as StringConfig",
            )
        elif name in ("register.py", "tool_health.py", "entity_index.py", "history_format.py",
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
