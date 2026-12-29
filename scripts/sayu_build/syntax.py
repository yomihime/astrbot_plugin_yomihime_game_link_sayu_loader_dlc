"""Edits shared by the builders that adapt pinned Python declarations."""

import ast


def definition(parent, name, *, recursive=False):
    """Look only in the requested scope unless the caller needs a nested definition."""
    nodes = ast.walk(parent) if recursive else parent.body
    for node in nodes:
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    raise ValueError(f"missing pinned definition: {name}")


def prepend(scope, code):
    """Insert after the docstring and any module-level future imports."""
    start = int(ast.get_docstring(scope) is not None)
    if isinstance(scope, ast.Module):
        while start < len(scope.body):
            node = scope.body[start]
            if not isinstance(node, ast.ImportFrom) or node.module != "__future__":
                break
            start += 1
    scope.body[start:start] = ast.parse(code).body


def replace_body(parent, name, code):
    function = definition(parent, name)
    function.body[int(ast.get_docstring(function) is not None):] = ast.parse(code).body


def unsupported(reason):
    return ast.parse(f"raise _Unsupported({reason!r})").body


def propagate_unsupported(block):
    """Keep a host denial out of the plugin's ordinary error recovery."""
    handler = ast.ExceptHandler(ast.Name("_Unsupported", ast.Load()), None, [ast.Raise()])
    block.handlers.insert(0, handler)
