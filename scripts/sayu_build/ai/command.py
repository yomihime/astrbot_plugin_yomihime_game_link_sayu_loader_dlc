"""Build native policy and receipt helpers without process or script execution."""

import ast

from sayu_build.ai.store import _models
from current_reference import COMMIT, REFERENCE
from sayu_build.sign import verified_source


DIGESTS = {
    "command_exec/__init__.py": "f374667c4bc09e307146e47c23f2cf2761ebdb5a73a569ba4b0c1e4d8efe283c",
    "command_exec/models.py": "b2ca2ebf6afe0456ee60958facb399740e0302b4cf1be65b0a08124261ec539f",
    "command_exec/policy.py": "36efb9003c74610d31cbcc39cbe68dde3e60c98c440900651122a7f082c7cded",
    "command_exec/executor.py": "f86e64e66a6012e244a93aa43d6d4d1df79b9ed76cab9cfe0122ad7786b18be8",
    "command_exec/tools.py": "cf55cfa1469b1ee1a31e65e12dbbde4fd028d71604d7f996ea1a9ec9f5e40980",
    "command_aside/__init__.py": "df12967bc6e1a134002e86ff1d211fe7ca5d04c3fc16946efaebfda8cd775396",
    "command_aside/plugin_read.py": "eb10def6afd45e4c811fe678b50df7507ec1f802a8b317574f03583714bd00c5",
    "command_aside/policy.py": "6d493a6a264fc69432d238e7946f701f826c31cf61423daba8030b9721179420",
    "command_aside/recall.py": "e7f08fff92570cafa93f59620863fcd5521f4a49a78d05df6bb3ee2829277f05",
    "command_aside/runner.py": "d6a54438e1049470a6dc8928d53c9dee9d5afb52616a3229785314490fce9806",
    "command_aside/source_lookup.py": "a47a59a550476b49ba0f96c27f864a515d845fe8d05856731b623429280ce2c1",
    "buildin_tools/run_code.py": "7e9841d46fd38f499288fce2a91a3361ba4d87e934ca159a66593d8c24731adf",
    "buildin_tools/self_info.py": "02fbd2dd306267d363dfcb408f134eda217b78d947a677a3833d20df1ba6d5ee",
    "monty_exec.py": "8935c7f5a5a22fab0bedf1d89a5b6e160797334e97286dc81ce6fffde0a910bc",
}


def _source(path):
    return verified_source(REFERENCE, "gsuid_core/ai_core/" + path, DIGESTS[path], commit=COMMIT)


def _get(tree, name):
    return next(item for item in tree.body if getattr(item, "name", "") == name)


def _replace(tree, name, body):
    node = _get(tree, name)
    node.body[int(ast.get_docstring(node) is not None):] = ast.parse(body).body


def _deny(feature):
    return f"raise _Unsupported({feature!r})"


def _optional_sdk(tree):
    for item in list(tree.body):
        if isinstance(item, ast.ImportFrom) and item.module in {"pydantic_ai", "pydantic_ai.tools"}:
            pos = tree.body.index(item)
            tree.body[pos:pos+1] = ast.parse(
                'from importlib.util import find_spec as _spec\n'
                'if _spec("pydantic_ai") is not None:\n    ' + ast.unparse(item)
            ).body


def _models_layer(data):
    tree = ast.parse(data)
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module == "gsuid_core.utils.database.base_models":
            node.names = [item for item in node.names if item.name != "with_session"]
        elif isinstance(node, ast.ImportFrom) and node.module == "gsuid_core.utils.plugins_config.gs_config":
            node.module = "gsuid_core.ai_core"
            node.names = [ast.alias(name="AIConfig", asname="StringConfig")]
    model = _get(tree, "AICommandAudit")
    tree.body[tree.body.index(model):tree.body.index(model)] = ast.parse("""
from plugin_ai.planning import private_session
from plugin_ai.command import require_audit
with_session = private_session("ai-command", _check_active, write=True)
""").body
    # Only a genuine policy rejection can produce a row. Do not retain
    # command arguments, free-form diagnostics or operator identities.
    _get(model, "add").body[:0] = ast.parse("""
require_audit(operator_user_id, bot_id)
if (request_id or action != "exec" or decision != "deny" or status != "denied"
        or returncode is not None or output_excerpt or risk not in ("low", "medium", "high")):
    raise _Unsupported("only local command denials can be audited")
session_id = operator_user_id = bot_id = raw_command = reason = findings = ""
argv_json = "[]"
""").body
    _get(model, "finish").body[:0] = ast.parse("""
if status != "denied" or returncode is not None or output_excerpt:
    raise _Unsupported("command execution is unavailable")
""").body
    _models(tree, "ai-command", "BaseIDModel")
    return tree


def _executor(data, declarations):
    tree = ast.parse(declarations(data, """from __future__ import annotations
from typing import Dict, List, Tuple, Optional
from dataclasses import dataclass
from pathlib import Path
from gsuid_core.models import Event
from .models import cfg_str
from plugin_ai.command import private_path, forced_workspace
""", """
ExecResult get_sandbox_dir clip resolve_cwd _resolve_workspace_cwd build_safe_env
resolve_argv0 run_argv run_resolved
"""))
    for name in ("build_safe_env", "resolve_argv0", "run_argv", "run_resolved"):
        _replace(tree, name, _deny("host process execution and environment access are unavailable"))
    for node in ast.walk(_get(tree, "get_sandbox_dir")):
        if isinstance(node, ast.Return):
            node.value = ast.Call(func=ast.Name("private_path"), args=[node.value], keywords=[])
    fn = _get(tree, "resolve_cwd")
    forced = next(item for item in fn.body if isinstance(item, ast.If))
    forced.body[:0] = ast.parse("forced = forced_workspace(forced)").body
    resolved = next(item for item in fn.body if isinstance(item, ast.Assign)
                    and ast.unparse(item.targets[0]) == "resolved")
    resolved.value = ast.parse("private_path(candidate)", mode="eval").body
    return tree


def _policy(data, declarations):
    tree = ast.parse(declarations(data, """from __future__ import annotations
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
import platform, re, shlex
from typing import List, Optional, Set
from gsuid_core.models import Event
from .models import cfg_str, cfg_bool, cfg_str_list
from .executor import ExecResult
from plugin_ai.command import path_escapes
""", """
_IS_WINDOWS _META_CHARS _WIN_EXTRA_META _DIRECTION_CONTROLS NETWORK_TOOLS _INSTALL_SUBCMDS
_URL_RE NEVER_AUTO_ALLOW COMMAND_APPROVAL_CATEGORY SimpleCommand CommandPlan _sanitize _build_simple
_win_argv _tokenize _find_unquoted_meta _is_install _classify _looks_like_path _apply_path_guard
_find_escaping_paths analyze Decision _guard_path decide format_command_result submit_approval
register_command_approval_category
"""))
    _replace(tree, "_find_escaping_paths", """
return [arg for arg in argv[1:] if not arg.startswith("-") and _looks_like_path(arg)
        and path_escapes(arg, sandbox)]
""")
    for name in ("submit_approval", "register_command_approval_category"):
        _replace(tree, name, _deny("system command approval requires host authorization"))
    return tree


def _tools(data, declarations):
    tree = ast.parse(declarations(data, """from __future__ import annotations
from typing import Optional, Tuple
from pydantic_ai import RunContext
from gsuid_core.models import Event
from ..models import ToolContext
from ..register import ai_tools
from .models import cfg_bool, audit_log, cfg_str_list
from .policy import Decision, decide, analyze
from plugin_ai.command import require_actor
""", "_is_authorized _cmd_visible_to_master _master_and_enabled run_command check_command_available"))
    # @ai_tools normally supplies these checks. A direct function import
    # bypasses that decorator when the AI switch is off.
    for name in ("run_command", "check_command_available"):
        fn = _get(tree, name)
        first = int(ast.get_docstring(fn) is not None)
        retained = []
        if name == "run_command":
            end = next(i for i, item in enumerate(fn.body)
                       if isinstance(item, ast.If) and ast.unparse(item.test) == "decision is Decision.DENY")
            retained = fn.body[first:end+1]
        fn.body[first:] = ast.parse("""
allowed, reason = _master_and_enabled(ctx.deps.ev)
if not allowed:
    raise _Unsupported(reason)
require_actor(ctx.deps.ev)
""").body + retained + ast.parse(_deny("system commands and host PATH lookup are unavailable")).body
    return tree


def _entry(data):
    tree = ast.parse(data)
    tree.body.remove(_get(tree, "_schedule_audit_ttl_cleanup"))
    fn = _get(tree, "init_command_exec")
    idx = next(i for i, node in enumerate(fn.body) if isinstance(node, ast.Import))
    fn.body[idx:] = ast.parse(_deny("command execution is unavailable")).body
    return tree


def _monty(data, declarations):
    tree = ast.parse(declarations(data, """from __future__ import annotations
from pydantic_ai import RunContext
from .models import ToolContext
""", "_MAX_CODE_CHARS _SLOWEST_CODE_CALLABLE_S _SERIAL_WAVES _WALL_SLACK_S RUN_CODE_WALL_S "
     "_host_allowed execute_script"))
    fn = _get(tree, "execute_script")
    start = next(i for i, node in enumerate(fn.body) if isinstance(node, ast.AnnAssign))
    fn.body[start:] = ast.parse(_deny("script execution is unavailable")).body
    return tree


def _runner(data):
    tree = ast.parse(data)
    tree.body = [n for n in tree.body if not (
        isinstance(n, ast.ImportFrom) and n.module in {
            "gsuid_core.ai_core.startup", "gsuid_core.ai_core.gs_agent", "gsuid_core.ai_core.ai_router",
            "gsuid_core.ai_core.statistics", "gsuid_core.buildin_plugins.core_command.core_ai_control.state",
            "gsuid_core.trigger",
        }
    )]
    # Capturing the reply, restoring context and propagating callback errors
    # are local. Stop precisely where a live AI session would be required.
    fn = _get(tree, "_settle")
    end = next(i for i, node in enumerate(fn.body) if isinstance(node, ast.If)
               and "ai_config.get_config" in ast.unparse(node.test))
    fn.body[end+1:] = ast.parse(_deny("AI command commentary requires a host session")).body
    _replace(tree, "_note_session", """
if session is not None:
    raise _Unsupported("AI command commentary requires a host session")
""")
    fn = _get(tree, "apply_aside")
    submit = next(node for node in ast.walk(fn) if isinstance(node, ast.If)
                  and ast.unparse(node.test) == "receipt_seq >= 0 and bot is not None")
    submit.body = ast.parse(_deny("AI command commentary requires an authorized turn runner")).body
    return tree


def _reader(data):
    tree = ast.parse(data)
    tree.body.extend(ast.parse("""
from plugin_ai.command import source_root, source_anchor, source_paths, source_file
""").body)
    _replace(tree, "_iter_plugin_paths", "return source_paths(root, suffixes, max_files, max_bytes)")
    _replace(tree, "resolve_plugin_file", "return source_file(root, relative_path)")
    fn = _get(tree, "plugin_anchor")
    start = next(i for i, node in enumerate(fn.body) if isinstance(node, ast.Try))
    fn.body[start+1:] = ast.parse("return source_anchor(found)").body
    fn = _get(tree, "make_plugin_source_tool")
    idx = next(i for i, node in enumerate(fn.body) if isinstance(node, ast.AsyncFunctionDef))
    # The tool can outlive its generation. Check before scheduling a file
    # read as well as after the thread returns.
    callback = fn.body[idx]
    callback.body.insert(int(ast.get_docstring(callback) is not None), ast.parse("_check_active()").body[0])
    fn.body[idx:idx] = ast.parse("""
if _spec("pydantic_ai") is None:
    raise _Unsupported("source tools require the plugin's PydanticAI dependency")
root_list = [source_root(root) for root in root_list]
""").body
    _get(tree, "iter_plugin_text_files").body[:0] = ast.parse("""
if max_bytes is None:
    raise _Unsupported("plugin source reads require a finite byte limit")
""").body
    return tree


def _excerpts(data):
    tree = ast.parse(data)
    fn = _get(tree, "find_receipt_excerpts")
    first = int(ast.get_docstring(fn) is not None)
    fn.body[first:first] = ast.parse("""
from plugin_ai.command import source_root, source_file
root = source_root(root)
if entry_rel:
    entry = source_file(root, entry_rel)
    entry_rel = entry.relative_to(root).as_posix() if entry is not None else ""
""").body
    return tree


def _recall(data):
    tree = ast.parse(data)
    tree.body.extend(ast.parse("from plugin_ai.command import recall_path, save_recall").body)
    _replace(tree, "_path", "return recall_path()")
    save = _get(tree, "_save")
    save.body[-1:] = ast.parse("save_recall(json.dumps(data, ensure_ascii=False, indent=2))").body
    return tree


def add_command_api(files, declarations, guarded):
    prefix = "plugin_ai_resources/"
    notice = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt.\n".encode()
    for path, build in (
        ("command_exec/__init__.py", _entry),
        ("command_exec/models.py", _models_layer),
        ("command_exec/policy.py", _policy),
        ("command_exec/executor.py", _executor),
        ("command_exec/tools.py", _tools),
        ("command_aside/__init__.py", ast.parse),
        ("command_aside/plugin_read.py", _reader),
        ("command_aside/policy.py", ast.parse),
        ("command_aside/recall.py", _recall),
        ("command_aside/runner.py", _runner),
        ("command_aside/source_lookup.py", _excerpts),
        ("monty_exec.py", _monty),
        ("buildin_tools/run_code.py", ast.parse),
    ):
        data = _source(path)
        tree = build(data, declarations) if build in (_policy, _executor, _tools, _monty) else build(data)
        if path == "buildin_tools/run_code.py":
            tree.body.insert(1, ast.parse("from __future__ import annotations").body[0])
        if path == "command_aside/__init__.py":
            _get(tree, "__getattr__").body[:0] = ast.parse("_check_active()").body
        _optional_sdk(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Await):
                node.value = ast.Call(func=ast.Name(id="_resume"), args=[node.value], keywords=[])
        data = guarded(ast.unparse(tree).encode(), path)
        compile(data, path, "exec")
        files[prefix + path] = notice + data + b"\n"
    # Package and function share a name. Bind the function before a direct
    # submodule import can shadow the native re-export.
    files[prefix + "buildin_tools/__init__.py"] += b"\nfrom .run_code import run_code\n"
    path = "buildin_tools/self_info.py"
    runtime = declarations(_source(path), "import sys, platform, time", """
_PROCESS_START_TS _format_uptime _format_plugins_section _format_skills_section _format_subsystems_section
get_core_runtime_info
""")
    files[prefix + path] += b"\n" + guarded(runtime, path) + b"\n"
