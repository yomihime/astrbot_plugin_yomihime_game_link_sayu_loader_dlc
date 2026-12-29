"""Assemble plugin-facing AI modules for the worker archive."""

import ast

from sayu_build.reference import COMMIT, REFERENCE, verified_source

NOTICE = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt.\n".encode()


def read_ai(digests, path):
    """Only read a file named by the calling feature's pinned inputs."""
    return verified_source(REFERENCE, "gsuid_core/ai_core/" + path, digests[path])


def compile_ai(name, code):
    """Validate a generated module before adding its source attribution."""
    compile(code, name, "exec")
    return NOTICE + (code.encode() if isinstance(code, str) else code)


def declarations(data, prelude, names):
    missing = set(names.split())
    visible = missing.copy()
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
                public = [item for item in ast.literal_eval(node.value) if item in visible]
                parts.append(f"__all__ = {public!r}")
            else:
                parts.append(ast.unparse(node))
    if missing:
        raise ValueError(f"missing AI declarations: {sorted(missing)}")
    return "\n\n".join(parts).encode()
