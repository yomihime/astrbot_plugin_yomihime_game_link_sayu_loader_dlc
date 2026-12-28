"""Keep native task routing in the plugin's private profile, without mounting routes."""

import ast

TASK_MODEL_DIGESTS = {
    "webconsole/ai_task_models_api.py": "20dddc06229c9fbb06ae2af84c1c4848030afe10497ff583d0971b734cfecbbb",
    "webconsole/provider_config_api.py": "b7ac95af30df798c10e2662d62f6ff60dc75a8b723817f1eee9b04e5ed30dd30",
}


def _local_calls(tree, *, providers=False):
    # Dependencies remain in the signatures, but a Python argument cannot
    # authorize a write. Use the current generation's profile grant instead.
    tree.body = [
        node for node in tree.body
        if not (isinstance(node, ast.ImportFrom) and node.module in {"gsuid_core.webconsole.app_app", "_api_tags"})
    ]
    tree.body.extend(ast.parse("""
from . import _check, _manage_pages as _manage_config
from gsuid_core.ai_core import check_local_tools as _local_tools, resume as _resume
from port_errors import Unsupported as _Unsupported
""").body)
    for fn in tree.body:
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if isinstance(fn, ast.AsyncFunctionDef):
            fn.decorator_list.clear()
        manage = fn.name in {"_sync_saved_graph_for_single_task", "_build_all_configs_summary"} or (
            isinstance(fn, ast.AsyncFunctionDef) and fn.name not in {"get_ai_task_models", "get_provider_presets"}
        )
        guard = "_manage_config()" if manage else "_check()"
        if providers and manage and fn.name != "set_task_config":
            # Even a read may reveal a private configuration. A SessionRecord
            # supplied by a plugin never grants access to a different profile.
            guard += "\n_local_tools()"
        index = int(ast.get_docstring(fn) is not None)
        fn.body[index:index] = ast.parse(guard).body
        if providers:
            for node in ast.walk(fn):
                if isinstance(node, ast.Await):
                    node.value = ast.Call(ast.Name("_resume", ast.Load()), [node.value], [])
                elif isinstance(node, ast.Try):
                    node.handlers.insert(0, ast.ExceptHandler(type=ast.Name("_Unsupported", ast.Load()),
                                                             body=[ast.Raise()]))


def task_graph(tree):
    _local_calls(tree)


def task_slot(tree):
    """Keep provider CRUD in this plugin's configuration root, without HTTP routes."""
    _local_calls(tree, providers=True)
