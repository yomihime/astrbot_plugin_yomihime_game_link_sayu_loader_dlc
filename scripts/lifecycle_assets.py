"""Verified, process-independent portions of the native supervisor and ASGI API."""

import ast

from current_reference import COMMIT, REFERENCE
from sign_assets import verified_source

LICENSE = b"# Genshin-bots/gsuid_core 66095097, GPL-3.0, see licenses/gsuid_core-COPYING.txt\n"


def verified_lifecycle():
    source = verified_source(
        REFERENCE, "gsuid_core/buildin_plugins/core_command/core_restart/restart.py",
        "bee0bbf41967c196ce48664bbb1210b7bcfa038957e7118f5e034d9195bd6dd0", commit=COMMIT,
    )
    names = {"parse_restart_timestamps", "filter_restart_timestamps", "restart_guard_path",
             "record_restart_and_allow", "RESTART_GUARD_WINDOW_SECONDS", "RESTART_GUARD_MAX_IN_WINDOW"}
    parts = ["import json", "from pathlib import Path", "from typing import Sequence",
             "from gsuid_core.data_store import get_res_path"]
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign):
            name = getattr(node.targets[0], "id", None)
        elif isinstance(node, ast.FunctionDef):
            name = node.name
        else:
            continue
        if name in names:
            names.remove(name)
            parts.append(ast.unparse(node))
    if names:
        raise ValueError("missing native restart limiter")
    guard = "\n\n".join(parts) + "\n"
    compile(guard, "plugin_restart_guard.py", "exec")
    cors = verified_source(
        REFERENCE, "gsuid_core/web_cors_middleware.py",
        "ebe0d03eb18cbb4cb400a68eaedcb726f60d5cb7b86236e385f4729870625803", commit=COMMIT,
    )
    return {"plugin_restart_guard.py": LICENSE + guard.encode(),
            "lifecycle_ports/web_cors_middleware.py": LICENSE + cors}
