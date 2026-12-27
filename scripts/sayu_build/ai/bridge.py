"""Worker-local AI catalog, wire conversions and context data. No host RPC."""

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

# These objects carry data only. Neither a DTO nor a plugin-assigned context
# variable is a YGL permission, a writable path or an active adapter.
_CONTEXT = """from __future__ import annotations
import contextvars
import json
from dataclasses import dataclass as dc_dataclass, field as dc_field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from gscore_sdk.wire.messages import Event
from gscore_sdk.wire.rpc_frames import ToolContextDTO
from port_errors import MissingPort

def _require_bot_channel(*args, **kwargs):
    raise MissingPort("an outbound worker context requires an authorized bot channel")
"""

_CONTEXT_TYPES = """
WorkerPlanContext WorkerToolContext WorkerRunContext WorkerScoredPoint WorkerArtifactRef
set_worker_invoke_ctx reset_worker_invoke_ctx get_current_trace_id
bind_worker_plan_ctx reset_worker_plan_ctx get_worker_plan_ctx build_worker_run_context
""".split()
_MOCK = ("bind_ai_mock_ctx", "reset_ai_mock_ctx")
_HEADER = "# Genshin-bots/gsuid_core {commit}, GPL-3.0, see licenses/gsuid_core-COPYING.txt.\n"


def add_bridge_api(files, declarations, guarded):
    def emit(name, digest, prelude, selected, *, source=None, exports=()):
        path = f"runtime_bridge/{name}.py"
        raw = verified_source(REFERENCE, "gsuid_core/" + path, digest, commit=COMMIT)
        if source:
            prelude += f"\nfrom {source} import {', '.join(exports)}\n"
        data = declarations(raw, prelude, selected, reexports=exports)
        if name == "worker_proxies":
            # Keep the original wire decoder and its condition for constructing
            # a bot. In-process plugins must use the Bot from their command.
            if data.count(b"WorkerBotProxy(") != 1:
                raise ValueError("unexpected worker context constructor")
            data = data.replace(b"WorkerBotProxy(", b"_require_bot_channel(")
        data = guarded(data, path)
        compile(data, path, "exec")
        files[f"runtime_views/{name}.py"] = _HEADER.format(commit=COMMIT).encode() + data + b"\n"

    emit("ai_bridge", "7e200cd467833b7f166b5eab787d210e10cdb646c9381c598a83eb710d36dae3", _PRELUDE, _LOCAL)
    emit(
        "worker_proxies", "71f635b1edd933fb7c4dba089e7ed84768f293cb6ad74c7f9d287663c469914d",
        _CONTEXT, "_CURRENT_INVOKE_ID _CURRENT_TRACE_ID _CURRENT_WORKER_PLAN __all__ " + " ".join(_CONTEXT_TYPES),
        source="gscore_sdk.runtime.ipc_worker", exports=(*_MOCK, "current_ai_mock_ctx"),
    )
    emit(
        "worker_shim", "771f0342e2149357777f5be1a1cfdc26c95e988b171ea346e7008eb1a1566751",
        "from __future__ import annotations\nimport contextvars\n",
        "_SUPPRESS_CATALOG_CAPTURE set_suppress_catalog_capture reset_suppress_catalog_capture "
        "is_catalog_capture_suppressed __all__",
        source=".worker_proxies", exports=(*_CONTEXT_TYPES, *_MOCK),
    )
