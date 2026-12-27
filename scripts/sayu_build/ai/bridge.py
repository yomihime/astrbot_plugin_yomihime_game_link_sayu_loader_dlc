"""Expose the worker-local AI catalog and wire conversions without host RPC."""

from current_reference import COMMIT, REFERENCE
from sayu_build.sign import verified_source


_PRELUDE = """from __future__ import annotations
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Protocol, Tuple, TypeVar, Union, runtime_checkable

from pydantic_core import SchemaValidator, core_schema
from gscore_sdk.wire.catalog import (
    AgentNodeSpec, AliasSpec, EntitySpec, ImageEntitySpec, PluginCatalog,
    SkillMetaSpec, ToolSpec, TriggerSpec,
)
from gscore_sdk.wire.codec import event_to_wire
from gscore_sdk.wire.rpc_frames import RpcFrame, ToolContextDTO
from gsuid_core.ai_core.gate import is_module_loaded
"""

# The pending store is only a buffer in this worker generation. Nothing drains
# it into a host registry, calls a remote tool or grants a filesystem root.
_LOCAL = """
_T _K _FORWARDED_EXTRA_KEYS ALLOWED_EXTRA_PATCH_KEYS _SET_EXTRA_KEYS
RemoteRpcCaller _HasDepsProtocol _PendingPluginAiState _merge_by_key
PendingAiCatalogStore pending_ai_catalog_store
_schema_prop_to_core_schema build_validator_from_json_schema
map_positional_args_to_kwargs serialize_tool_context merge_extra_patch __all__
"""


def add_bridge_api(files, declarations, guarded):
    path = "runtime_bridge/ai_bridge.py"
    source = verified_source(
        REFERENCE, "gsuid_core/" + path,
        "7e200cd467833b7f166b5eab787d210e10cdb646c9381c598a83eb710d36dae3", commit=COMMIT,
    )
    data = guarded(declarations(source, _PRELUDE, _LOCAL), path)
    compile(data, path, "exec")
    notice = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt.\n"
    files["runtime_views/ai_bridge.py"] = notice.encode() + data + b"\n"
