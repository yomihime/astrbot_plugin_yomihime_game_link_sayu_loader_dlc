"""Bind WebConsole's local job views to the plugin generation's APScheduler."""

import ast


def scheduler_api(tree):
    # Keep the authentication dependencies in the Python signatures without
    # mounting administrative routes or importing a worker supervisor.
    tree.body = [
        node for node in tree.body
        if getattr(node, "module", "") not in {"gsuid_core.webconsole.app_app", "_api_tags"}
    ]
    functions = {
        node.name: node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    for node in functions.values():
        node.decorator_list.clear()
    tree.body.extend(ast.parse("""
from typing import get_args as _get_args
from fastapi.params import Query as _Query
from port_errors import Unsupported
from . import _check, _manage_pages

def _check_scheduler():
    _check()
    scheduler._check_active()
""").body)

    for name in ("get_job_description", "collect_scheduler_jobs"):
        node = functions[name]
        node.body.insert(int(ast.get_docstring(node) is not None), ast.parse("_check_scheduler()").body[0])

    # Keep the native threaded snapshot, paging, filtering and full counts.
    # A generation may retire while the local snapshot is being collected.
    listing = functions["get_scheduler_jobs"]
    keyword = next(i for i, n in enumerate(listing.body)
                   if isinstance(n, ast.Assign) and ast.unparse(n.targets[0]) == "keyword")
    listing.body[2:keyword] = ast.parse("""
_check_scheduler()
search, limit, offset = (
    value.default if isinstance(value, _Query) else value
    for value in (search, limit, offset)
)
""").body
    listing.body.insert(1, ast.parse("_check_scheduler()").body[0])

    # Native code assumes a validated Literal and otherwise falls through to
    # delete. Validate direct Python calls before touching the job store.
    functions["apply_scheduler_action"].body[:0] = ast.parse("""
_check_scheduler()
_manage_pages()
if action not in _get_args(SchedulerAction):
    raise Unsupported("unknown scheduler action")
if job_id.startswith("worker:"):
    return "missing"
""").body
    # Mutate the private memory store within the current management grant.
    # Even 'run' only updates next_run_time, leaving execution to APScheduler.
    functions["_apply_action_local_or_remote"].body = ast.parse(
        "return apply_scheduler_action(job_id, action)"
    ).body
