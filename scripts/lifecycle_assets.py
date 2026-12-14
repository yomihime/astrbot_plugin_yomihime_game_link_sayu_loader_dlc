"""Verified, process-independent portions of the native supervisor and ASGI API."""

import ast

from current_reference import COMMIT, REFERENCE
from sign_assets import verified_source

LICENSE = b"# Genshin-bots/gsuid_core c6d31c1b, GPL-3.0, see licenses/gsuid_core-COPYING.txt\n"


def verified_bot_hooks():
    """Keep only the base Bot stream policy and public state enums, never the WS client."""
    source = verified_source(
        REFERENCE, "gsuid_core/bot.py",
        "0c30e423bf45136105102820f0d5e44b6e34b5f1285f6c501132d429285f3311", commit=COMMIT,
    )
    classes = {node.name: node for node in ast.parse(source).body if isinstance(node, ast.ClassDef)}
    names = {"reset_text_stream", "enqueue_text_delta", "flush_text_delta",
             "take_unsent_suffix", "discard_streamed_preview", "commit_streamed_history"}
    bot = classes["Bot"]
    bot.body = [method for method in bot.body if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef))
                and method.name in names]
    if {method.name for method in bot.body} != names:
        raise ValueError("missing Bot text stream policy")
    parts = ["from enum import StrEnum", "from typing import Mapping, Optional",
             ast.unparse(classes["BotConnectionState"]), ast.unparse(classes["RecallCapabilityState"]),
             ast.unparse(bot)]
    hooks = "\n\n".join(parts) + "\n"
    compile(hooks, "plugin_bot_hooks.py", "exec")
    return LICENSE + hooks.encode()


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
    startup = verified_source(
        REFERENCE, "gsuid_core/startup_info.py",
        "f257bdcc7faf1edad534c61b9889a374cba5b58371dd66b2657ab5a992ae07d0", commit=COMMIT,
    )
    supervisor = verified_source(
        REFERENCE, "gsuid_core/supervisor.py",
        "77145a9b80b99082b74b280745ee7ee0f4f98d8a7037a3740df36541caa47e0a", commit=COMMIT,
    )
    # Expose policy predicates. The host exclusively owns process creation.
    policy = "\n".join(ast.unparse(node) for node in ast.parse(supervisor).body
                       if (isinstance(node, ast.FunctionDef) and node.name in {"normalize_exit_code", "should_respawn"})
                       or (isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "RESTART_EXIT_CODE"))
    return {"plugin_bot_hooks.py": verified_bot_hooks(),
            "plugin_restart_guard.py": LICENSE + guard.encode(),
            "lifecycle_ports/startup_info.py": LICENSE + startup,
            "lifecycle_ports/supervisor.py": LICENSE + policy.encode(),
            "lifecycle_ports/web_cors_middleware.py": LICENSE + cors}
