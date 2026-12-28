"""Generate the GsCore runtime views without importing a supervisor or starting IPC."""

import ast

from current_reference import COMMIT, REFERENCE
from sayu_build.sign import verified_source
from sayu_build.worker_ports import verified_worker_ports


DIGESTS = {
    "state": "f6682416543c2e7c23516a446637b9c58f74602ae755f3a7d423739f428900b3",
    "isolation_check": "4f1040995eb46cb2205917608539328f539344698068d263b97afe9223ce26a1",
    "web_proxy": "ee58d5c347c4a8618d406a67b59b03ac95818f052cca906cc6819d9f2983b9e5",
}


def _state(tree):
    funcs = {n.name: n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    funcs["is_force_in_process"].body = ast.parse("_views.scope.check()\nreturn True").body
    funcs["set_force_in_process"].body = ast.parse("""
_views.scope.check()
if not enabled:
    raise Unsupported("Loader workers require in_process binding")
""").body
    funcs["read_plugin_runtime_config"].body.insert(0, ast.parse("plugin_name = _views.owner(plugin_name)").body[0])
    # Use only the four runtime fields. The native plugins_sample also contains
    # ACLs and routing defaults which don't belong in a private runtime update.
    write = funcs["write_plugin_runtime_config"]
    fields = [n for n in write.body if isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Subscript)]
    if len(fields) != 4:
        raise ValueError("native runtime options changed")
    write.body = ast.parse("""
plugin_name = _views.owner(plugin_name)
_views.scope.manage()
if runtime_mode != "in_process":
    raise Unsupported("separate GsCore workers are unavailable")
from gsuid_core.config import plugin_config_store
_cur_mode, cur_mem, cur_ar, cur_conc = read_plugin_runtime_config(plugin_name)
cfg = {}
""").body + fields + ast.parse("""
current = plugin_config_store.get(plugin_name)
if current:
    current.update(cfg)
else:
    plugin_config_store.set(plugin_name, {"sv": {}, **cfg})
plugin_config_store.save(plugin_name)
""").body

    # Preserve native supervisor delegation, cache invalidation and single-flight
    # AST scanning. Reports use a module name even for a standalone file.
    # Explicit runtime settings still use the exact requested config key.
    lazy = funcs["aget_plugin_runtime_info_lazy"]
    fallback = lazy.body[-2]
    lazy.body = lazy.body[:-2]
    lazy.body.insert(1, ast.parse("plugin_name = _views.owner(plugin_name)").body[0])
    lazy.body.extend(ast.parse("return _runtime_info(plugin_name, _or_fallback(plugin_name, rep))").body)
    extra = ast.parse("""
def _or_fallback(plugin_name, rep):
    return rep

def _report_key(plugin_name):
    _views.owner(plugin_name)
    return _views.profile.name

def _isolation_report(plugin_name):
    from gsuid_core.runtime_bridge.isolation_check import check_all_plugins_isolation
    key = _report_key(plugin_name)
    reports = check_all_plugins_isolation()
    return _or_fallback(key, _find_report_in_map(reports, key))

def _runtime_info(plugin_name, report):
    from gsuid_core.runtime_bridge.isolation_check import _build_report
    diagnostic = {
        "code": "B_LOADER_IN_PROCESS",
        "level": "FORBIDDEN",
        "reason": "Loader 工作进程内固定使用 in_process，不支持独立 GsCore 子进程",
        "location": _report_key(plugin_name),
    }
    effective = _build_report([*report["diagnostics"], diagnostic])
    return build_runtime_info_from_report(plugin_name, effective)
""")
    extra.body[0].body.insert(0, fallback)
    tree.body.extend(extra.body)


def _checker(source):
    # Keep the upstream AST visitor, imports, dependency graph and diagnostics.
    # Even relative imports referring to a sibling are purely lexical here.
    replacements = {
        "from gsuid_core.plugin_registry import BUILDIN_PLUGINS_PATH, read_meta_plugin_info":
            "from gsuid_core.plugin_registry import BUILDIN_PLUGINS_PATH\nread_meta_plugin_info = _views.meta",
        "from gsuid_core.utils.plugins_update.api import PLUGINS_PATH":
            "from gsuid_core._registry_scope import PLUGINS_PATH",
        'pyproj = plugin_dir / "pyproject.toml"':
            'pyproj = _plain(_views.source(plugin_dir) / "pyproject.toml")',
        "self._plugins_root.resolve()": "self._plugins_root.absolute()",
        "target.resolve()": "target.absolute()",
        "names: Set[str] = set()": "plugin_path = _views.source(plugin_path)\n    names: Set[str] = set()",
        "if nested_root.is_dir()": "if _plain(nested_root).is_dir()",
        "for child in root.iterdir():": "for child in map(_plain, root.iterdir()):",
        "scan = _PluginAstScan(plugin_name=plugin_name)":
            "plugin_path = Path(plugin_path).absolute()\n    read = _views.reader(plugin_path)\n"
            "    scan = _PluginAstScan(plugin_name=plugin_name)",
        "os.walk(plugin_path)": "_views.scope.walk_registration(plugin_path)",
        "py_file.read_bytes()": "read(py_file)",
        "if not plugins_root.is_dir()":
            "plugins_root = _views.root(plugins_root)\n    if not plugins_root.is_dir()",
        "for entry in plugins_root.iterdir()": "for entry in _views.entries(plugins_root)",
        "b_root = buildin_root if buildin_root is not None else BUILDIN_PLUGINS_PATH":
            "b_root = None if buildin_root in (None, BUILDIN_PLUGINS_PATH) else _views.private_path(buildin_root)",
        "if b_root.is_dir()": "if b_root is not None and b_root.is_dir()",
        "for entry in b_root.iterdir()": "for entry in _views.entries(b_root)",
    }
    for old, new in replacements.items():
        if source.count(old) != 1:
            raise ValueError(f"native isolation scanner changed at {old}")
        source = source.replace(old, new)
    return ast.parse(source)


def _web_proxy(source):
    # The same field decoder handles SDK TypedConfig and arbitrary catalog
    # groups. Exclude the HTTP client, IPC, server routes and auth headers.
    names = {
        "_MAX_TEMPLATE_DEPTH", "_RESERVED_HOST_ROUTE_PREFIXES", "_PROTECTED_DATA_SUBDIRS",
        "_PROTECTED_ROOT_CONFIG_FILENAMES", "_allowed_plugin_api_prefixes", "_is_valid_plugin_route_path",
        "_validate_plugin_config_path", "_parse_date_val", "_parse_time_range", "_parse_dict_of_lists",
        "_rebuild_repeat_group_row", "_decode_template_specs", "_assign_gsc_value", "_safe_json_loads",
        "_field_spec_to_gsc", "ConfigPushFn",
        "mount_remote_pages", "unmount_remote_pages",
    }
    tree = ast.parse("""
from __future__ import annotations

from copy import deepcopy
import datetime
import json
from pathlib import Path
from typing import Awaitable, Callable, Dict, List, Literal, Optional, Sequence, Tuple

from gscore_sdk.wire.catalog import ConfigFieldSpec, ConfigGroupSpec, PageSpec
from gscore_sdk.wire.rpc_frames import ConfigPatchPush
from gsuid_core.data_store import gs_data_path
from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.runtime_bridge.state import (
    parse_time_pair as _parse_time_pair, coerce_bool_value as _coerce_bool_value,
    normalize_plugin_key as _norm_plugin_dir_key,
)
from gsuid_core.utils.path_safety import is_under_root
from gsuid_core.utils.plugins_config.gs_config import StringConfig, all_config_list, _sdk_projection
from gsuid_core.webconsole import _catalog_directory as _is_within_plugin_dir, _registered
from gsuid_core.webconsole.plugin_page import (
    _PAGES, _BY_PLUGIN, _SLUG_RE, _RESERVED_PLUGIN_IDS, PluginPageSpec,
    slugify_plugin_id, unregister_plugin_pages,
)
from plugin_sdk_proxy import private_upload_dir as _validate_plugin_upload_dir
""")
    for node in ast.parse(source).body:
        if isinstance(node, ast.ImportFrom) and node.module == "gsuid_core.utils.plugins_config.models":
            tree.body.append(node)
            continue
        if isinstance(node, ast.Assign):
            key = getattr(node.targets[0], "id", None)
        elif isinstance(node, ast.AnnAssign):
            key = getattr(node.target, "id", None)
        else:
            key = getattr(node, "name", None)
        if key in names:
            names.remove(key)
            if key == "mount_remote_pages":
                # Record the same immutable directory and index as a page
                # declared via register_plugin_page. This is still local ASGI.
                declaration, = (
                    n for n in ast.walk(node) if isinstance(n, ast.Assign) and isinstance(n.value, ast.Call)
                    and getattr(n.value.func, "id", None) == "PluginPageSpec"
                )
                declaration.value = ast.Call(ast.Name("_registered", ast.Load()), [declaration.value], [])
            tree.body.append(node)
    if names:
        raise ValueError("missing catalog converters")
    tree.body.extend(ast.parse("""
RemoteStringConfigProxy, mount_remote_configs, unmount_remote_configs = _sdk_projection(
    _validate_plugin_config_path, _field_spec_to_gsc, _assign_gsc_value
)
""").body)
    return tree


def verified_runtime_views() -> dict[str, bytes]:
    files = verified_worker_ports()
    for name, digest in DIGESTS.items():
        path = f"gsuid_core/runtime_bridge/{name}.py"
        source = verified_source(REFERENCE, path, digest, commit=COMMIT).decode("utf-8")
        if name == "web_proxy":
            tree = _web_proxy(source)
        else:
            if name == "state":
                tree = ast.parse(source)
                _state(tree)
            else:
                tree = _checker(source)
            tree.body[2:2] = ast.parse(
                "from plugin_runtime_views import RuntimeViews, _plain\n"
                "from port_errors import Unsupported\n_views = RuntimeViews()"
            ).body
        notice = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt\n"
        rendered = notice + ast.unparse(tree) + "\n"
        compile(rendered, path, "exec")
        files[f"runtime_views/{name}.py"] = rendered.encode()
    return files
