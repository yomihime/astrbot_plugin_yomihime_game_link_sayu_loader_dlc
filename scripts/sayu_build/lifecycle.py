"""Verified, process-independent portions of the native supervisor and ASGI API."""

import ast

from sayu_build.bot_capture import capture_source
from current_reference import COMMIT, REFERENCE
from sayu_build.sign import verified_source

LICENSE = f"# Genshin-bots/gsuid_core {COMMIT[:8]}, GPL-3.0, see licenses/gsuid_core-COPYING.txt\n".encode()


def _planning_api(source, names, imports, filename):
    """Extract declarations only. The Host exclusively owns process creation."""
    declarations = {}
    for node in ast.parse(source).body:
        if isinstance(node, ast.FunctionDef):
            name = node.name
        elif isinstance(node, ast.Assign) and len(node.targets) == 1:
            name = getattr(node.targets[0], "id", None)
        else:
            continue
        if name in names:
            declarations[name] = ast.unparse(node)
    if declarations.keys() != names:
        raise ValueError(f"incomplete planning API in {filename}")
    code = imports + "\n\n" + "\n\n".join(declarations.values()) + "\n"
    compile(code, filename, "exec")
    return LICENSE + code.encode()


def _supervisor_policy(source):
    """Translate state and command planning. The host owns real child processes."""
    policy = _planning_api(
        source,
        {
            "normalize_exit_code", "should_respawn", "RESTART_EXIT_CODE",
            "SUPERVISED_ENV_KEY", "DEP_SYNC_TRIED_ENV_KEY", "RESPAWN_DELAY_SECONDS",
            "PENDING_DEP_SYNC_FILE", "worker_command", "dependency_sync_command", "SignalHandler",
        },
        "import os, shutil, signal, sys\nfrom collections.abc import Mapping, Sequence\n"
        "from types import FrameType\nfrom typing import Callable\nfrom port_errors import Unsupported",
        "lifecycle_ports/supervisor.py",
    )
    tree = ast.parse(source)
    supervisor, = [node for node in tree.body if getattr(node, "name", "") == "Supervisor"]
    entry, = [node for node in tree.body if getattr(node, "name", "") == "run_supervisor"]
    methods = {node.name: node for node in supervisor.body if isinstance(node, ast.FunctionDef)}
    supervisor.body = [methods[name] for name in ("__init__", "handle_signal", "run", "_resolve_sync_command")]
    methods["handle_signal"].body[:0] = ast.parse(
        "if self.child is not None: raise Unsupported('worker signals belong to the host')"
    ).body
    for method in (methods["run"], entry):
        method.body = ast.parse("raise Unsupported('the host owns worker supervision')").body
    return policy + ("\n" + ast.unparse(supervisor) + "\n\n" + ast.unparse(entry) + "\n").encode()


def verified_bot_hooks():
    """Keep only the base Bot stream policy and public state enums, never the WS client."""
    source = verified_source(
        REFERENCE, "gsuid_core/bot.py",
        "4b40ca5c4ea27bfde0a775ca9acff18aada6827596203fc0a17f41a353c95f84", commit=COMMIT,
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
    return {
        "plugin_bot_hooks.py": LICENSE + hooks.encode(),
        "plugin_task_projection.py": LICENSE + capture_source(source),
    }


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
    server = verified_source(
        REFERENCE, "gsuid_core/server.py",
        "1466c2f4faa39d761b6505b4eb36c0bbd0dfbad33da21981a7f1d50a8b496c1b", commit=COMMIT,
    )
    policy = _supervisor_policy(supervisor)
    dependency_plan = _planning_api(
        server, {"package_index_url", "build_dep_install_cmd"},
        "import os, shutil, sys", "plugin_dependency_plan.py",
    )
    return {**verified_bot_hooks(),
            "plugin_restart_guard.py": LICENSE + guard.encode(),
            "lifecycle_ports/startup_info.py": LICENSE + startup,
            "lifecycle_ports/supervisor.py": policy,
            "plugin_dependency_plan.py": dependency_plan,
            "lifecycle_ports/web_cors_middleware.py": LICENSE + cors}
