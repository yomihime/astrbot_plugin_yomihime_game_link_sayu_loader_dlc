"""Select the pinned WebConsole interfaces usable in a private plugin generation."""

import ast

from sayu_build.ai.curation import curation
from sayu_build.ai.task_models import TASK_MODEL_DIGESTS, task_graph, task_slot
from sayu_build.private_settings import SETTINGS, settings_helpers, settings_method
from sayu_build.scheduler_api import scheduler_api

MANAGEMENT_DIGESTS = {
    **TASK_MODEL_DIGESTS,
    "webconsole/ai_memory_curation.py": "31f11a2d9a2669453faed06bf04413002888296e5660ffbac857431095875031",
    "webconsole/backup_api.py": "755bc1c2d1b4e295f86e178c77b30fb712a36abc1b284709f484634d6a173d04",
    "webconsole/chat_with_history_api.py": "5261246b249b2d0eabcc787f5d4e415d02fbaf7a1db0014e6b2b5c65ea9b0f44",
    "webconsole/message_api.py": "6ac7c22df94bd9d0cbb928c38834d468efac1ad0ea51a492426f2041d4bcc31c",
    "webconsole/scheduler_api.py": "6457fe9718fbaa6ffc5796f252291c90b4d02b7cf980ff3e82356f20612c8843",
    "webconsole/_api_tags.py": "b54270f8867c9df1ebb4644a00bf03ba401333cb43bfaf8fcbd3aa97413693fd",
    "webconsole/session_store.py": "5e1c53db851203f99f1267f649c11982a6b2b14bc4eb9d13118b8538dd5f2b38",
    "webconsole/web_api.py": "5cefc2bb77e394b7095d609245568489f878581c7f5577ca2493aa08a494730c",
    "webconsole/static_serve.py": "0cf96b8dd6d3f9bd1ef4dcc98bea4fe37b3bb0e31a770aee615add7f6678b7b2",
    "webconsole/plugin_page_api.py": "aa75104b4f9fdf324facbcd72d8014dd821587e1f90244cdcc75d5f6b727cf4d",
    "webconsole/plugin_prefs.py": "b57753316f21f7ec4424a8155f6b6902007dc41f91af386ec263005d57373a67",
    "webconsole/plugin_usage.py": "675e2bc18c3b2202ced7e73d9549c62f055fb9e497764a67f318f92a97108fde",
    "webconsole/plugins_api.py": "fce1140c7bddb6b38d8b0490e138c03edeea04b6dd6dfbd9abd2d9eb891e5655",
    "webconsole/plugin_icon_api.py": "05a567cb5ace6b50732b079e01e27c9fc94b38a2f550952a30576306aacd9607",
    "webconsole/database_api.py": "3b3a9003854f2810ecf74a55f9e837b60a2d8d124b74f33ac8f434163d310e62",
}


def _guard(node, code):
    offset = int(ast.get_docstring(node) is not None)
    node.body[offset:offset] = ast.parse(code).body


def _chat_history(tree):
    """Keep only local request conversion. No HTTP routes, ingestion or model calls."""
    selected = ast.parse("""
from typing import List, Optional, Union
from pydantic import BaseModel, ConfigDict
from . import _check
""").body
    names = {"ChatHistoryTurn", "ChatWithHistoryRequest", "http_dynamic_tools", "_visible_eval_text",
             "_load_request_history"}
    for node in tree.body:
        if getattr(node, "name", None) not in names:
            continue
        names.remove(node.name)
        if isinstance(node, ast.FunctionDef):
            _guard(node, "_check()")
        selected.append(node)
    if names:
        raise ValueError(f"missing history conversion helpers: {sorted(names)}")
    tree.body = selected


def _session_types(tree):
    # No user file is read and no token is issued. Preserve the public
    # signatures so dependencies can check for a session and fail closed.
    retained = ast.parse("from . import _check\nfrom port_errors import Unsupported").body
    methods = {"__init__", "create", "verify", "revoke", "update_user_fields"}
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module in {"typing", "gsuid_core.config", "gsuid_core.data_store"}:
            retained.append(node)
        elif isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) in {
            "TOKEN_TTL_HOURS", "_MAX_SESSIONS_FLOOR", "_MAX_SESSIONS_CEIL",
        }:
            retained.append(node)
        elif getattr(node, "name", "") in {"SessionUser", "SessionRecord", "max_sessions_per_user"}:
            if node.name == "max_sessions_per_user":
                _guard(node, "_check()")
            retained.append(node)
        elif isinstance(node, ast.ClassDef) and node.name == "SessionStore":
            node.body = [method for method in node.body if getattr(method, "name", "") in methods]
            for method in node.body:
                methods.remove(method.name)
                method.body = ast.parse("_check()").body
                if method.name == "verify":
                    method.body.extend(ast.parse("return None").body)
                elif method.name != "__init__":
                    method.body.extend(ast.parse(
                        'raise Unsupported("WebConsole session changes require host authentication")'
                    ).body)
            retained.append(node)
        elif isinstance(node, ast.AnnAssign) and ast.unparse(node.target) == "session_store":
            retained.append(node)
    if methods:
        raise ValueError("unexpected WebConsole session interface")
    tree.body = retained


def _auth(tree):
    # No authentication database, token lookup or account session is attached.
    for node in tree.body:
        if getattr(node, "name", "") == "verify_token":
            node.body = ast.parse("_check()\nreturn None").body
        elif getattr(node, "name", "") == "require_admin":
            # Retain native 403 for insufficient role. A caller-provided dict
            # is never proof of an authenticated administrator.
            _guard(node, "_check()")
            node.body[-1] = ast.parse("_require_auth()").body[0]
        elif getattr(node, "name", "") == "set_temp_dict":
            _guard(node, "_check()")
    tree.body.extend(ast.parse("from . import _check, _require_auth").body)


def _static(tree):
    # Reuse the native routers only for a directory already registered by
    # the plugin. No host frontend, font directory or listener is attached.
    for node in tree.body:
        if getattr(node, "name", "") == "select_encoded_file":
            _guard(node, "file_path = _static_path(file_path)")
            for call in ast.walk(node):
                if isinstance(call, ast.Call) and getattr(call.func, "attr", "") == "is_file":
                    call.func.value = ast.parse("_static_path(encoded)", mode="eval").body
        elif getattr(node, "name", "") == "static_file_response":
            node.body[-1].value.func = ast.Name("_CheckedResponse", ast.Load())
        elif getattr(node, "name", "") == "default_console_fonts_dir":
            node.body = ast.parse('raise Unsupported("host console fonts are unavailable")').body
        elif getattr(node, "name", "") == "build_console_fonts_router":
            _guard(node, "_manage_pages()")
            serve, = [item for item in node.body if isinstance(item, ast.AsyncFunctionDef)]
            node.body.insert(node.body.index(serve), ast.parse("_page_root(directory, nested=True)").body[0])
            _guard(serve, "_page_root(directory, nested=True)")
            serve.body[-1].value.func = ast.Name("_CheckedResponse", ast.Load())
        elif getattr(node, "name", "") == "build_frontend_router":
            _guard(node, "_manage_pages()\nfrom .plugin_page import ALLOWED_STATIC_SUFFIXES")
            serve, = [item for item in node.body if isinstance(item, ast.AsyncFunctionDef)]
            node.body.insert(node.body.index(serve), ast.parse("_page_root(holder.path)").body[0])
            # FrontendDist is intentionally mutable. Revalidate on every use.
            serve.body[0].value = ast.parse("_page_root(holder.path)", mode="eval").body
            found, = [item for item in serve.body if isinstance(item, ast.If)
                      and ast.unparse(item.test) == "file_path.exists() and file_path.is_file()"]
            found.body[:0] = ast.parse("""
if file_path.suffix.lower() not in ALLOWED_STATIC_SUFFIXES:
    return HTMLResponse("Not Found", status_code=404)
""").body
        else:
            continue
        if node.name in {"build_console_fonts_router", "build_frontend_router"}:
            for call in ast.walk(serve):
                if isinstance(call, ast.Call) and getattr(call.func, "attr", "") in {"exists", "is_file"}:
                    call.func.value = ast.Call(ast.Name("_static_path", ast.Load()), [call.func.value], [])
            # The page can be unregistered between mounting and serving it.
            guarded = ast.parse("""
try:
    pass
except Unsupported:
    return HTMLResponse("Not Found", status_code=404)
""").body[0]
            guarded.body = serve.body
            serve.body = [guarded]
    tree.body.extend(ast.parse("""
from . import _static_path, _page_root, _manage_pages
from port_errors import Unsupported

class _CheckedResponse(FileResponse):
    async def __call__(self, scope, receive, send):
        _static_path(self.path)
        return await super().__call__(scope, receive, send)
""").body)


def _pages(tree):
    tree.body.extend(ast.parse("from . import _static_path, _manage_pages").body)
    for node in tree.body:
        if getattr(node, "name", "") == "api_list_plugin_pages":
            _guard(node, "_manage_pages()")
        elif getattr(node, "name", "") in {"_dist_version", "resolve_hub_sdk_path"}:
            for call in ast.walk(node):
                if isinstance(call, ast.Call) and getattr(call.func, "attr", "") == "is_file":
                    call.func.value = ast.Call(ast.Name("_static_path", ast.Load()), [call.func.value], [])


def _icons(tree):
    # Retain the native route and negative response. Never fall back to probing
    # sibling directories or trusting a caller-supplied snapshot's icon path.
    route, = (node for node in tree.body if isinstance(node, ast.AsyncFunctionDef))
    tree.body = ast.parse("""
from fastapi import Request
from gsuid_core.plugin_registry import plugin_registry
from . import _plugin_icon
from .app_app import app
from .static_serve import _CheckedResponse
from ._api_tags import PLUGIN_ICON
""").body + [route]
    route.body = ast.parse("""
cached = plugin_registry.get(plugin_name) or plugin_registry.get(plugin_name.strip("_"))
if cached is not None:
    icon = _plugin_icon(cached.name)
    if icon is not None and icon.is_file():
        return _CheckedResponse(path=str(icon), media_type="image/png", filename=f"{cached.name}_ICON.png")
""").body + [route.body[-1]]


def _database(tree):
    tree.body = [node for node in tree.body if getattr(node, "module", "") != "gsuid_core.utils.plugins_update._plugins"]
    tree.body.extend(ast.parse("""
from . import _manage_pages, _plugin_icon
from plugin_admin_data import _authority
from port_errors import Unsupported

async def _stream(access, rows):
    _manage_pages()
    access.check()
    async for chunk in rows:
        _manage_pages()
        access.check()
        yield chunk
""").body)
    for node in tree.body:
        if not isinstance(node, ast.AsyncFunctionDef) or node.name.startswith("_"):
            continue
        guard = "_manage_pages()"
        if node.name not in {"get_database_plugins", "get_plugin_tables", "get_table_metadata"}:
            guard += "\naccess = _authority()"
        _guard(node, guard)
        for child in ast.walk(node):
            if isinstance(child, ast.ExceptHandler) and getattr(child.type, "id", "") == "Exception":
                child.body[:0] = ast.parse("if isinstance(e, Unsupported): raise").body
        if node.name == "get_database_plugins":
            loop, = (n for n in node.body[-1].body if isinstance(n, ast.For))
            loop.body = ast.parse("""
icon = _plugin_icon(plugin.plugin_id)
plugin.icon = None
if icon is not None and icon.is_file():
    data = await asyncio.to_thread(icon.read_bytes)
    _manage_pages()
    plugin.icon = "data:image/png;base64," + base64.b64encode(data).decode()
""").body
        elif node.name == "export_table_csv":
            response = node.body[-1].value
            response.args[0] = ast.Call(ast.Name("_stream", ast.Load()), [ast.Name("access", ast.Load()), response.args[0]], [])
        elif node.name == "import_table_csv_api":
            node.body[-1].body[1:1] = ast.parse("_manage_pages()\naccess.check()").body
        elif node.name == "create_record_api":
            # The ORM reports rolled-back constraint failures as a missing row.
            node.body[-1].body[1:1] = ast.parse("""
if record is None:
    return {"status": 1, "msg": "创建失败", "data": None}
""").body


def _prefs(tree):
    tree.body = [node for node in tree.body if getattr(node, "module", "") not in {
        "boltons.fileutils", "gsuid_core.pool", "gsuid_core.data_store",
    }]
    tree.body.extend(ast.parse("from . import _prefs_path, _save_prefs").body)
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef):
            continue
        if node.name == "_load_locked":
            _guard(node, "PLUGIN_PREFS_PATH = _prefs_path()")
        elif node.name == "_save_locked":
            node.body = node.body[:1] + ast.parse("_save_prefs(doc)\nreturn True").body
        elif node.name == "record_recent_plugin_sync":
            # Publish the new cached snapshot only after the atomic save succeeds.
            _guard(node, "global _cache")
            locked = node.body[-1].body
            locked[0:1] = ast.parse("state = _PluginPrefsState(**_snapshot(_load_locked()))").body
            locked.insert(-1, ast.parse("_cache = state").body[0])
        elif node.name in {"record_recent_plugin", "get_plugin_prefs"}:
            # Native pool threads lose the calling task's management grant.
            # Complete this small local operation before the grant expires.
            node.decorator_list.clear()
            replacement = ast.AsyncFunctionDef(**vars(node))
            tree.body[tree.body.index(node)] = replacement


def _usage(tree):
    # Retain native TTL, single-flight and reset semantics per statistics
    # partition. Even a cache hit must revalidate the current ORM access.
    private = []
    for node in list(tree.body):
        name = getattr(node, "name", "")
        if isinstance(node, ast.Assign):
            name = node.targets[0].id
        elif isinstance(node, ast.AnnAssign):
            name = node.target.id
        if name in {"_cache_lock", "_cache_mono", "_cache_payload", "get_plugin_usage", "reset_plugin_usage_cache"}:
            tree.body.remove(node)
            private.append(node)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                node.body[0] = ast.Nonlocal(names=node.body[0].names)
        elif name in {"keyword_plugin_map", "live_today_keyword_counts", "compute_plugin_usage"}:
            _guard(node, "_check()")
    helpers = ast.parse("""
from . import _check
from gsuid_core.global_val import _history

def _new_cache():
    return get_plugin_usage, reset_plugin_usage_cache

def _cache():
    _check()
    _history.orm.access(True, model=CoreDataAnalysis).check()
    stats = _history.statistics()
    if not hasattr(stats, "_plugin_usage"):
        stats._plugin_usage = _new_cache()
    return stats._plugin_usage

async def get_plugin_usage():
    read, _ = _cache()
    return await read()

def reset_plugin_usage_cache():
    _, reset = _cache()
    reset()
""").body
    factory, = (node for node in helpers if getattr(node, "name", "") == "_new_cache")
    factory.body[:0] = private
    tree.body.extend(helpers)


def _plugins(tree):
    public = {
        *SETTINGS,
        "_read_plugin_icon", "_is_secret_gsc", "_write_config_item", "_group_item_values", "_build_config_item",
        "get_plugins_list", "_PluginDependenciesResp", "get_installed_plugin_dependencies_api",
        "_LocalPluginsDiskResp", "_RefreshPluginsData", "_RefreshPluginsResp", "get_local_plugins_disk_api",
        "refresh_plugins_registry_api", "get_plugin_usage_rank", "RecentPluginBody", "PluginPrefsApiResponse",
        "get_recent_plugins_api", "record_recent_plugin_api", "_PluginDependentsResp", "plugin_store_dependents_api",
        "_plugin_store_order_key", "_plugin_store_listed_order_key", "_parse_listed_at",
        "_build_local_only_store_entry", "get_plugin_store_list",
    }
    kept = ast.parse("""
import base64
import hashlib
from datetime import datetime
from port_errors import Unsupported
from typing import Any, Dict, Optional, TypedDict
from pathlib import Path
from fastapi import Body, Query, Depends, Request
from fastapi.params import Query as _Query
from pydantic import BaseModel
from gsuid_core.sv import SL
from gsuid_core.meta_plugins import provides_of
from gsuid_core.plugin_registry import LocalPluginDiskViewDict, LocalPluginMeta, plugin_registry, meta_to_disk_view
from gsuid_core.utils.secret_mask import unmask_against, is_secret_key_name
from gsuid_core.utils.plugins_update._plugins import get_plugin_commit, get_local_plugins_list
from gsuid_core.utils.plugins_update.install_plan import (
    PluginDependentsDict, PluginDependenciesSnapshotDict, dependents_to_dict, count_plugin_dep_gaps,
    find_plugin_dependents, dependencies_snapshot_to_dict, build_installed_plugin_dependencies, load_store_map,
)
from . import _manage_pages, _page_owner, _config_image, _plugin_icon, _configs
from ._api_tags import PLUGINS
""").body
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and (
            node.module.startswith("gsuid_core.webconsole.") or node.module == "gsuid_core.utils.plugins_config.models"
        ):
            kept.append(node)
        if getattr(node, "name", "") not in public:
            continue
        public.remove(node.name)
        if node.name in SETTINGS:
            settings_method(node)
        elif node.name == "_read_plugin_icon":
            node.body = ast.parse("""
icon = _plugin_icon(plugin_name)
if icon is not None and icon.is_file():
    return "data:image/png;base64," + base64.b64encode(icon.read_bytes()).decode()
return None
""").body
        elif node.name == "_build_config_item":
            image, = (item for item in ast.walk(node) if isinstance(item, ast.If)
                      and "image_path.exists()" in ast.unparse(item.test))
            image.test = ast.parse("not _config_image(image_path)", mode="eval").body
        elif node.name == "get_plugin_store_list":
            _installed_store(node)
        elif isinstance(node, ast.AsyncFunctionDef):
            guard = "_manage_pages()"
            if node.name == "get_local_plugins_disk_api":
                guard += "\nif isinstance(fresh, _Query): fresh = fresh.default"
            if node.name == "get_installed_plugin_dependencies_api":
                call, = (n for n in ast.walk(node) if isinstance(n, ast.Call)
                         and getattr(n.func, "id", "") == "build_installed_plugin_dependencies")
                call.keywords.append(ast.keyword("store_map", ast.parse(
                    "await load_store_map(allow_network=False)", mode="eval"
                ).body))
            _guard(node, guard)
        kept.append(node)
    if public:
        raise ValueError(f"missing native plugin management definitions: {sorted(public)}")
    tree.body = kept + settings_helpers()


def _installed_store(node):
    # Reuse only the local branch of the native offline fallback, including
    # search, ordering, counts and pagination. No catalog or GitHub client.
    local = node.body[-1].body
    start = next(i for i, n in enumerate(local) if isinstance(n, ast.AnnAssign) and n.target.id == "local_only_plugins")
    local = local[start:]
    sort, = (n for n in local if isinstance(n, ast.If) and "stars_desc" in ast.unparse(n.test))
    local[local.index(sort)] = sort.orelse[0]
    node.body = ast.parse("""
_manage_pages()
search, limit, offset, order_seed, sort = (
    value.default if isinstance(value, _Query) else value
    for value in (search, limit, offset, order_seed, sort)
)
if tab != "installed" or sort in ("stars_desc", "stars_asc"):
    raise Unsupported("remote plugin catalog requires host authority")
installed_plugins = await get_local_plugins_list()
_manage_pages()
store_offline = True
plugin_data = {}
formatted_plugins = []
matched_local_keys = set()
""").body + local


def _messages(tree):
    """Keep message parsing and private resource reads. No public server is mounted."""
    selected = ast.parse("""
import asyncio
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from fastapi import BackgroundTasks, Response
from fastapi.responses import StreamingResponse
from gsuid_core.data_store import image_res
from gsuid_core.segment import Message, MessageSegment
from gsuid_core.utils.path_safety import PathEscapeError, safe_join
from gsuid_core.utils.plugins_config.gs_config import pic_upload_config
from . import _images, _manage_pages
from .app_app import app
from ._api_tags import MESSAGE
""").body
    for node in tree.body:
        if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) in {
            "_TargetToken", "is_clean_pic", "pic_expire_time",
        }:
            selected.append(node)
        elif getattr(node, "name", "") in {
            "_parse_push_bot_list", "_parse_push_bot_self_ids", "_append_send_target",
            "_append_push_visible_text", "_html_to_push_messages", "_parse_target_token",
        }:
            _guard(node, "_images._current()")
            selected.append(node)
        elif getattr(node, "name", "") == "_load_resource_image_sync":
            node.body = ast.parse("""
result = _images.read(primary, fallback)
return None if result is None else result[0]
""").body
            selected.append(node)
        elif getattr(node, "name", "") == "delete_image":
            node.body = ast.parse("await _images.delete(image_path, int(pic_expire_time))").body
            selected.append(node)
        elif getattr(node, "name", "") == "get_resource_image":
            _guard(node, "_manage_pages()")
            # Preserve the native path and response shape. Bind deferred
            # cleanup to the file that was actually encoded and this worker.
            load = next(i for i, n in enumerate(node.body)
                        if isinstance(n, ast.Assign) and ast.unparse(n.targets[0]) == "loaded")
            node.body[load:] = ast.parse("""
loaded = await asyncio.to_thread(_images.read, path, fallback_path)
_manage_pages()
if loaded is None:
    return Response(status_code=404)
(resolved_path, image_bytes, media_type), version = loaded
if is_clean_pic:
    _images.schedule(resolved_path, version, int(pic_expire_time))
return StreamingResponse(iter([image_bytes]), media_type=media_type)
""").body
            selected.append(node)
    tree.body = selected


def _backup(tree):
    """Expose only the native tree and hint readers, with private path selection."""
    selected = ast.parse("""
import asyncio
import os
from pathlib import Path
from typing import List, Literal, TypedDict
from fastapi import Depends
from gsuid_core.utils.path_safety import PathEscapeError, is_safe_relpath
from gsuid_core.utils.backup import _archives, _check_stats, _visible
from gsuid_core.utils.backup.dir_stats import dir_stats, _skip_name
from gsuid_core.utils.backup.hints import (
    NO_HINT_PRIORITY, HINT_KIND_PRIORITY, DIR_WITH_HINTS_PRIORITY, BackupHintKind,
    hint_for, hints_under, get_backup_hints,
)
from gsuid_core.utils.backup.backup_core import backup_config, backup_dir_covers_path
from gsuid_core.utils.plugins_config.models import GsListStrConfig
from . import _manage_pages
from .app_app import app
from .web_api import require_admin
from .session_store import SessionRecord
from ._api_tags import BACKUP

gs_data_path = _archives.root.parent

def _selected_paths():
    _manage_pages()
    cfg = backup_config.get_config("backup_dir")
    if not isinstance(cfg, GsListStrConfig):
        return []
    return [str(p) for p in cfg.data if _visible(gs_data_path / str(p))]

def _own_hint(hint):
    return hint.plugin == _archives.root.name and _visible(gs_data_path / hint.rel)
""").body
    names = {
        "BackupTreeHint", "BackupTreeNode", "BackupTreeListing", "BackupHintEntry",
        "_rel_posix", "_hint_info", "_entry_node", "_hint_node_rank", "list_backup_dir",
        "get_backup_file_tree", "_hint_entries", "get_backup_hint_entries",
    }
    for node in tree.body:
        if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "FILE_TREE_PAGE":
            selected.append(node)
        if getattr(node, "name", "") not in names:
            continue
        names.remove(node.name)
        if node.name == "list_backup_dir":
            start = next(i for i, n in enumerate(node.body) if isinstance(n, ast.If))
            node.body[1:start + 1] = ast.parse("""
_manage_pages()
base = gs_data_path if root is None else Path(root).absolute()
if base != gs_data_path:
    _check_stats(base)
rel_path = (rel_path or "").strip().replace("\\\\", "/")
if rel_path in {"", "."}:
    rel_path = _archives.root.name if base == gs_data_path else ""
elif not is_safe_relpath(rel_path):
    raise PathEscapeError("invalid private backup path")
target = _check_stats(base / rel_path)
""").body
        elif node.name == "_entry_node":
            _guard(node, "_manage_pages()\nif not _visible(Path(entry.path)): return None")
            count, = (n for n in ast.walk(node) if isinstance(n, ast.Call)
                      and getattr(n.func, "id", "") == "len")
            count.args = [ast.parse("[h for h in hints_under(rel) if _own_hint(h)]", mode="eval").body]
        elif node.name == "_hint_info":
            _guard(node, "_manage_pages()")
            node.body[2].test = ast.parse("hint is None or not _own_hint(hint)", mode="eval").body
        elif node.name == "_hint_entries":
            _guard(node, "_manage_pages()\npaths = _selected_paths()")
            loop, = (n for n in node.body if isinstance(n, ast.For))
            loop.body[1:1] = ast.parse(
                "if not _own_hint(hint): continue"
            ).body
            covers, = (n for n in ast.walk(loop) if isinstance(n, ast.Call)
                       and getattr(n.func, "id", "") == "backup_dir_covers_path")
            covers.args.append(ast.Name("paths", ast.Load()))
        elif node.name == "get_backup_hint_entries":
            # Reading suggestions never applies defaults to the plugin's selection.
            node.body[1:2] = ast.parse("_manage_pages()").body
        elif node.name == "get_backup_file_tree":
            _guard(node, "_manage_pages()")
        if node.name in {"list_backup_dir", "_hint_entries", "get_backup_file_tree", "get_backup_hint_entries"}:
            node.body[-1:-1] = ast.parse("_manage_pages()").body
        selected.append(node)
    if names:
        raise ValueError(f"missing native backup tree definitions: {sorted(names)}")
    tree.body = selected


def management_module(name, source):
    transform = {
        "webconsole/ai_memory_curation.py": curation,
        "webconsole/ai_task_models_api.py": task_graph,
        "webconsole/provider_config_api.py": task_slot,
        "webconsole/chat_with_history_api.py": _chat_history,
        "webconsole/session_store.py": _session_types,
        "webconsole/web_api.py": _auth,
        "webconsole/static_serve.py": _static,
        "webconsole/plugin_page_api.py": _pages,
        "webconsole/plugin_prefs.py": _prefs,
        "webconsole/plugin_usage.py": _usage,
        "webconsole/plugins_api.py": _plugins,
        "webconsole/plugin_icon_api.py": _icons,
        "webconsole/database_api.py": _database,
        "webconsole/message_api.py": _messages,
        "webconsole/scheduler_api.py": scheduler_api,
        "webconsole/backup_api.py": _backup,
    }.get(name)
    tree = ast.parse(source)
    if transform:
        transform(tree)
    rendered = ast.unparse(tree)
    compile(rendered, name, "exec")
    return rendered.encode()
