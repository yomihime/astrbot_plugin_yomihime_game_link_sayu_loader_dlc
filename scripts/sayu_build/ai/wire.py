"""Package wire decisions and SDK request preparation without granting inference."""

import ast

from current_reference import COMMIT, REFERENCE
from sayu_build.sign import verified_source


DIGESTS = {
    "request_effort.py": "219d04ff509f213503c77fa536ac423fc8af4238101f993dbc63ba8fa1ae02a9",
    "configs/openai_wire.py": "92342d6a22ba872d510d081bfa597da606965384d4fabbd82aa536f5e4f6ba09",
    "configs/anthropic_wire.py": "f9c359d4fa9ca54703776f4170dce75e81c6a70d6823e9bfd4550a5560fa76fd",
}

_PRELUDE = """from __future__ import annotations
from collections.abc import Callable
from dataclasses import dataclass
from gsuid_core.i18n import t
from gsuid_core.logger import logger
"""

_OPENAI = """
_EFFORT_KEYS _UNKNOWN_HINTS _STRICT_TOOL_HINTS _STRICT_WORD_RE _STRICT_TOOL_REJECT_HINTS
OpenAIWireFacts _FACTS clear_openai_wire_facts openai_wire_key get_openai_wire_facts
openai_profile_for_model _error_text _collect_text _mentions_effort _looks_unsupported_field
_mentions_strict_tools _strip_effort_settings _strip_max_tokens_settings revise_openai_attempt
_apply_wire_facts CUMULATIVE_USAGE_URL_KEYWORDS DETECTED_CUMULATIVE_URLS
"""

_ANTHROPIC = """
_ENABLED_REJECTED _ADAPTIVE_HINT _STALE_BLOCK _DROP_BLOCK _SAMPLING_NAMES
AnthropicWireFacts _FACTS anthropic_wire_key anthropic_profile_for_model revise_anthropic_attempt
_replay_drops_thinking _added_reasons _rejects_sampling _error_text _collect_text
"""


def _sdk_types(source, provider):
    tree = ast.parse(f"""
from importlib.util import find_spec as _find_spec
from gsuid_core.ai_core import local_tools as _local_tools
from plugin_ai.providers import require_local_model as _require_local_model
if _local_tools and _find_spec({provider!r}) is not None:
    pass
""")
    names = {
        "openai": {
            "_provider_base_url_of", "RecoveringOpenAIChatModel", "RecoveringOpenAIResponsesModel",
            "_AutoUsageStreamedResponse", "AutoUsageOpenAIChatModel",
        },
        "anthropic": {"_forget_thinking_signatures", "RecoveringAnthropicModel"},
    }[provider]
    definitions = []
    for node in ast.parse(source).body:
        if isinstance(node, ast.ImportFrom) and node.module != "__future__":
            definitions.append(node)
        if getattr(node, "name", None) not in names:
            continue
        names.remove(node.name)
        definitions.append(node)
        for method in node.body:
            if not isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            start = int(ast.get_docstring(method) is not None)
            guards = ["_check_active()"]
            if method.name in ("request", "request_stream"):
                # A caller may provide a local SDK transport. The offline
                # worker denies sockets and the host pools reject all sends.
                guards.append("_require_local_model()")
            method.body[start:start] = ast.parse("\n".join(guards)).body
    if names:
        raise ValueError(f"missing SDK types: {sorted(names)}")
    tree.body[-1].body = definitions
    return tree.body


def _wire(data, declarations, provider):
    sdk_types = _sdk_types(data, provider)
    if provider == "openai":
        data = declarations(data, _PRELUDE + "import re\nfrom dataclasses import replace", _OPENAI)
        # OpenAIChatModelSettings is a TypedDict. Its runtime constructor
        # copies the mapping without validating or filtering extra keys.
        data = data.replace(b"OpenAIChatModelSettings(**settings)", b"dict(**settings)")
        profile = "OpenAIModelProfile"
    else:
        data = declarations(data, _PRELUDE, _ANTHROPIC)
        profile = "AnthropicModelProfile"

    tree = ast.parse(data)
    overlay = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_overlay")
    # Empty overlays work even in a worker without the optional PydanticAI package.
    overlay.body.insert(0, ast.parse("_check_active()").body[0])
    index = next(i for i, stmt in enumerate(overlay.body) if isinstance(stmt, ast.AnnAssign))
    overlay.body[index:index] = ast.parse(f"""
try:
    from pydantic_ai.profiles import merge_profile
    from pydantic_ai.profiles.{provider} import {profile}
except ImportError as exc:
    raise _Unsupported("model profile overlays require the plugin's PydanticAI dependency") from exc
""").body
    tree.body.extend(sdk_types)
    return ast.unparse(tree).encode()


def add_wire_api(files, declarations, guarded):
    notice = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt.\n"
    for path, digest in DIGESTS.items():
        data = verified_source(REFERENCE, "gsuid_core/ai_core/" + path, digest, commit=COMMIT)
        if path.startswith("configs/"):
            data = _wire(data, declarations, path.removeprefix("configs/").removesuffix("_wire.py"))
        result = guarded(data, path)
        compile(result, path, "exec")
        files["plugin_ai_resources/" + path] = notice.encode() + result + b"\n"
