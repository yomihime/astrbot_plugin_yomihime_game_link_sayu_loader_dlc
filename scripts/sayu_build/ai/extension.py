"""Keep public extension callbacks local to the creating plugin generation."""

import ast

from sayu_build.syntax import definition


def guard_callbacks(data):
    tree = ast.parse(data)
    for fn in tree.body:
        if isinstance(fn, ast.AsyncFunctionDef) and fn.name == "fire_hooks":
            # Always release the kit identity on denial or cancellation, too.
            index = next(i for i, stmt in enumerate(fn.body) if isinstance(stmt, ast.For))
            fn.body[index:] = [ast.Try(
                body=fn.body[index:], handlers=[], orelse=[],
                finalbody=ast.parse("ctx.current_kit_id = None").body,
            )]
    # Allow the normal hook and resolver fallbacks for plugin errors, but never
    # reinterpret a denied host operation or a retired generation as success.
    for handler in ast.walk(tree):
        if isinstance(handler, ast.ExceptHandler) and getattr(handler.type, "id", None) == "Exception":
            if not handler.name:
                raise ValueError("expected an explicit callback exception")
            handler.body[:0] = ast.parse(f"""
from plugin_logger import _is_denial
if _is_denial({handler.name}) or isinstance({handler.name}, NotImplementedError):
    raise
""").body
    return ast.unparse(tree).encode()


def attribution(data):
    # The two SDK settings classes used to build this result are TypedDicts.
    # Keep the same ordinary dictionaries without importing any model client.
    tree = ast.parse(data)
    tree.body = [n for n in tree.body if not (
        isinstance(n, ast.ImportFrom) and n.module == "pydantic_ai.settings"
    )]
    for branch in ast.walk(tree):
        if isinstance(branch, ast.If):
            branch.body = [n for n in branch.body if not (
                isinstance(n, ast.ImportFrom) and n.module == "pydantic_ai.models.openai"
            )]
        elif isinstance(branch, ast.Call) and getattr(branch.func, "id", None) in {
            "ModelSettings", "OpenAIChatModelSettings",
        }:
            branch.func.id = "dict"
    return guard_callbacks(ast.unparse(tree))


def request_settings(data):
    tree = ast.parse(data)
    fn = definition(tree, "resolve_model_request_settings")
    fn.body[1:1] = ast.parse("""
try:
    from pydantic_ai.settings import ModelSettings, merge_model_settings
except ImportError as exc:
    raise _Unsupported("merging model settings requires the plugin's PydanticAI dependency") from exc
""").body
    return ast.unparse(tree).encode()
