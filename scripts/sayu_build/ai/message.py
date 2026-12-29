"""Compile local turn, error and tool hooks from the verified AI sources."""

import ast

from sayu_build.ai import declarations


def agent_errors(data):
    return declarations(data, """import re
from .const import ERROR_QUOTA_EXHAUSTED
""", """
ERROR_RESULT_PREFIX ERROR_CONTENT_REJECTED ERROR_TIMEOUT_TEXT NO_RESULT_TEXT
_CONTROL_BLOCK_RE _THINK_BLOCK_RE _MAX_ITER_LEAK_RE _INTERNAL_CHANNEL_RE
_ERROR_TYPE_LABEL_NO_RESULT _ERROR_TYPE_LABEL_CONTENT _ERROR_TYPE_LABEL_TIMEOUT
_ERROR_TYPE_LABEL_QUOTA _ERROR_TYPE_LABEL_OTHER _ERROR_TYPE_LABEL_UNKNOWN
is_agent_error_text strip_framework_user_leaks sanitize_error_for_user classify_error_type
""")


def catalog(data):
    from sayu_build.ai.journal_prompts import catalog as prompt_catalog

    return prompt_catalog(data)


def _lazy_sdk(tree, consumers):
    # Keep text parsing and error formatting usable without an SDK. Defer the
    # original imports to the functions that consume real PydanticAI objects.
    imports = [n for n in tree.body if isinstance(n, ast.ImportFrom) and (n.module or "").startswith("pydantic_ai")]
    for node in imports:
        tree.body.remove(node)
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef) or node.name not in consumers:
            continue
        offset = int(ast.get_docstring(node) is not None)
        need = consumers[node.name].split()
        body = [
            ast.ImportFrom(module=imp.module, names=names, level=0)
            for imp in imports if (names := [alias for alias in imp.names if alias.name in need])
        ]
        if {alias.name for imp in body for alias in imp.names} != set(need):
            raise ValueError("missing SDK imports for " + node.name)
        block = ast.parse("""
try:
    pass
except ImportError as exc:
    raise _Unsupported("this operation requires the plugin's PydanticAI dependency") from exc
""").body[0]
        block.body = body
        node.body.insert(offset, block)


def scaffold(data):
    tree = ast.parse(data)
    _lazy_sdk(tree, {
        "recent_history_texts": "ModelRequest ModelResponse UserPromptPart TextPart",
        "has_recent_tool_call": "ModelResponse ToolCallPart",
    })
    for fn in tree.body:
        if not isinstance(fn, ast.FunctionDef):
            continue
        if fn.name == "build_turn_graph":
            branch = next(n for n in fn.body if isinstance(n, ast.If) and ast.unparse(n.test) == "persona_name")
            branch.body[:0] = ast.parse("""
from gsuid_core.ai_core import require_default_persona
require_default_persona(persona_name)
""").body
    return ast.unparse(tree).encode()


def tool_safety(data):
    tree = ast.parse(data)
    _lazy_sdk(tree, {"build_tool_safety_capability": "Hooks"})
    for fn in tree.body:
        if not isinstance(fn, ast.AsyncFunctionDef):
            continue
        if fn.name == "_on_tool_execute_error":
            fn.body[:0] = ast.parse("""
from plugin_logger import _is_denial
if not isinstance(error, Exception) or _is_denial(error) or isinstance(error, NotImplementedError):
    raise error
""").body
    return ast.unparse(tree).encode()
