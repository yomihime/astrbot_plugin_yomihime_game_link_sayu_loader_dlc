"""Keep native task routing in the plugin's private profile, without mounting routes."""

import ast

TASK_MODEL_DIGESTS = {
    "webconsole/ai_task_models_api.py": "20dddc06229c9fbb06ae2af84c1c4848030afe10497ff583d0971b734cfecbbb",
    "webconsole/provider_config_api.py": "b7ac95af30df798c10e2662d62f6ff60dc75a8b723817f1eee9b04e5ed30dd30",
}


def _local_calls(tree):
    # Dependencies remain in the signatures, but a Python argument cannot
    # authorize a write. Use the current generation's profile grant instead.
    tree.body.extend(ast.parse("from . import _check, _manage_pages as _manage_config").body)
    for fn in tree.body:
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if isinstance(fn, ast.AsyncFunctionDef):
            fn.decorator_list.clear()
        write = fn.name == "_sync_saved_graph_for_single_task" or (
            isinstance(fn, ast.AsyncFunctionDef) and fn.name != "get_ai_task_models"
        )
        index = int(ast.get_docstring(fn) is not None)
        fn.body[index:index] = ast.parse("_manage_config()" if write else "_check()").body


def task_graph(tree):
    tree.body = [
        node for node in tree.body
        if not (isinstance(node, ast.ImportFrom) and node.module in {"gsuid_core.webconsole.app_app", "_api_tags"})
    ]
    _local_calls(tree)


def task_slot(tree):
    # The legacy setter also updates the saved graph. Never import the
    # provider administration endpoints, which expose credentials and I/O.
    setter, = (node for node in tree.body if getattr(node, "name", "") == "set_task_config")
    tree.body = ast.parse("""
from typing import Any, Dict
from fastapi import Depends
from .web_api import require_admin
from gsuid_core.ai_core.configs.ai_config import ai_config
from gsuid_core.ai_core.configs.models import (
    format_provider_config_name, parse_provider_config_name, sync_saved_graph_slot,
)
from gsuid_core.ai_core.configs.provider_config_manager import provider_manager
""").body
    tree.body.append(setter)
    _local_calls(tree)
