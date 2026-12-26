"""Adapt the native scheduling and interaction tools to a private worker generation."""

import ast

from current_reference import COMMIT, REFERENCE
from sayu_build.sign import verified_source


DIGESTS = {
    "scheduled_task/__init__.py": "92904bf49c48172be5214286e1a9f6e7f341b5bb4fe95988415bc7485aaa35d4",
    "scheduled_task/startup.py": "c77ec1c9739e565898eb60aba784873cf4caf2fc0ed97c640234545344822c16",
    "scheduled_task/executor.py": "0e6c7644fd04da1811a61523ea0c631df5ac614814df6e0fd3334be8adba3c86",
    "buildin_tools/scheduler.py": "183ee946ab4aaf09280eb707ff6dbd25b737ab4915efb4e9ff65fa1ea53a6a33",
    "buildin_tools/approval_tools.py": "6a7a9fc1925f10d840d0c025f37fe92e3a8f6b4588dc4095e0a9f9418c98c857",
    "buildin_tools/web_fetch.py": "5d481e2db990ed66ae40075d7f4162b23e81c18006f75e2c51b5b401bc55b805",
    "buildin_tools/web_search.py": "d85280f80c198d5f1fb8a9a661e7a71e3d73e97bee73349d9965d44e6ce13f30",
    "web_search/date_utils.py": "7f819fe9b34016d61400f68080e57c44cf4be7c824d9e29e0ced9cdd44addad3",
    "web_search/__init__.py": "5aed1b4623d91fd7b2261576992b08fea8c8c9f7839829b84af6ef0780e80b4a",
}


def _executor(data, declarations):
    # AI-disabled GsCore accepts and stores schedules but returns at the
    # master switch on expiry. It neither runs a model nor marks them done.
    tree = ast.parse(declarations(data, """from __future__ import annotations
import random
from datetime import datetime, timedelta
from typing import Callable
from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.ai_core.time_display import display_tz
from gsuid_core.aps import scheduler as _jobs
from gsuid_core.ai_core import check_active
from plugin_ai.jobs import PrivateJobs
from plugin_ai.store import owner as _owner
from .models import AIScheduledTask
scheduler = PrivateJobs(_jobs, check_active)
""", """
_OVERDUE_BASE_DELAY _OVERDUE_SPACING _OVERDUE_JITTER _OVERDUE_MAX_WINDOW MAX_EXECUTION_LIMIT
_ensure_aware next_weekday_dt advance_interval_run_time scheduled_task_state_key
execute_scheduled_task reload_pending_tasks _schedule_overdue_job register_restored_task
_register_pending_task cleanup_completed_tasks
"""))
    for fn in tree.body:
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        fn.body = [n for n in fn.body if not (
            isinstance(n, ast.ImportFrom) and n.module == "gsuid_core.aps"
        )]
        if fn.name == "execute_scheduled_task":
            gate = next(i for i, n in enumerate(fn.body) if isinstance(n, ast.If)
                        and 'get_config(\'enable\')' in ast.unparse(n.test))
            fn.body[gate + 1:] = ast.parse(
                "raise _Unsupported('running AI schedules requires an authorized host backend')"
            ).body
        elif fn.name in ("reload_pending_tasks", "cleanup_completed_tasks", "register_restored_task"):
            offset = int(ast.get_docstring(fn) is not None)
            rule = "_owner(write=True)"
            if fn.name == "register_restored_task":
                rule = """
account = _owner(write=True)
if task.user_id != account.actor or task.bot_id != account.adapter:
    raise _Unsupported("cannot restore a foreign scheduled task")
"""
            fn.body[offset:offset] = ast.parse(rule).body
    return tree


def _tool_module(data, name):
    tree = ast.parse(data)
    tree.body = [node for node in tree.body if not (
        isinstance(node, ast.ImportFrom) and node.module == "pydantic_ai"
    )]
    first = int(ast.get_docstring(tree) is not None)
    tree.body[first:first] = ast.parse("""
from __future__ import annotations
from plugin_ai.store import check_tool_context as _context
try:
    from pydantic_ai import RunContext
except ModuleNotFoundError as exc:
    if exc.name != "pydantic_ai":
        raise
""").body
    secured = name in ("buildin_tools/scheduler.py", "buildin_tools/approval_tools.py")
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module == "gsuid_core.aps":
            node.module = "gsuid_core.ai_core.scheduled_task.executor"
        if not isinstance(node, ast.AsyncFunctionDef) or not secured:
            continue
        if not node.args.args or node.args.args[0].arg != "ctx":
            continue
        # Validate again after bind_run_context_caller selects the effective event.
        write = node.name not in (
            "list_scheduled_tasks", "query_scheduled_task", "check_approval", "list_pending_approvals",
        )
        start = int(ast.get_docstring(node) is not None)
        if node.name == "schedule_task":
            start = 1 + next(i for i, n in enumerate(node.body)
                             if isinstance(n, ast.Assign) and ast.unparse(n.value) == "bound_ctx")
        node.body[start:start] = ast.parse(
            f"if ctx.deps is not None and ctx.deps.ev is not None: _context(ctx, write={write!r})"
        ).body
    return tree


def add_host_tools(files, declarations, guarded):
    for name, digest in DIGESTS.items():
        data = verified_source(REFERENCE, "gsuid_core/ai_core/" + name, digest, commit=COMMIT)
        if name == "scheduled_task/executor.py":
            tree = _executor(data, declarations)
        elif name.startswith("buildin_tools/"):
            tree = _tool_module(data, name)
        else:
            tree = ast.parse(data)
        for node in ast.walk(tree):
            if isinstance(node, ast.Try) and any(
                getattr(handler.type, "id", None) in ("ValueError", "Exception") for handler in node.handlers
            ):
                node.handlers.insert(0, ast.ExceptHandler(type=ast.Name(id="_Unsupported"), body=[ast.Raise()]))
        code = guarded(ast.unparse(tree), name)
        compile(code, name, "exec")
        notice = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt.\n"
        files["plugin_ai_resources/" + name] = notice.encode() + code
