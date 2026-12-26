"""Build the local registry and manifest API from verified GsCore 0.12.6 sources."""

import ast
from hashlib import sha256
from pathlib import Path
from urllib.request import urlopen

from current_reference import COMMIT, REFERENCE
from sayu_build.management import MANAGEMENT_DIGESTS, management_module

DIGESTS = {
    **MANAGEMENT_DIGESTS,
    "plugin_registry/__init__.py": "41187fbf7cef0c860229e4c5d7f2150741f837ca72f33dcf6f6d1ca895bb5ef5",
    "plugin_registry/manifest.py": "bd0dbe57f8c832f960a4c3e1053afdd7249279fdacc0663c55509f8379219923",
    "plugin_registry/models.py": "2a014db68302f16974e11af25735befe7691ffc17328f3a20ebc071e55a387b3",
    "plugin_registry/registry.py": "548feccdbd9e85d97abb8a08ec445d03a0d49f4fbcbd9eb483f11f6a51301a6d",
    "plugin_registry/source.py": "124abfa857814a8fd52375106482afdb52563f638df5a5608a1b6f1188b01f95",
    "utils/path_safety.py": "7d8c6ed26db7c54cfe6f979970667ac1f9c77e43fa2a2e29d06464c274d5b93a",
    "utils/zip_safe.py": "7e05d3842aaf5b7b715a61d6fe13e0679a92b38752e9dba789de4a888fa98708",
    "utils/colortext/color.py": "5de9a14402151da085899a373d296b714185294bed13a99f71074cd9125b9433",
    "utils/colortext/ColorText.py": "9c561827995b3686ed1a8c6229fe0c57618403ebc89c44892b5fb33aa21437e2",
    "utils/plugins_update/git_mirror.py": "3c5658a53f26549ba0d040db320cd6a0a8078b6d5f10cf2c3c19f4235d8e86a4",
    "utils/plugins_update/git_async.py": "763bd4c43add51a1fd009a481e4daed305f2b5fba28e1a8e6c97159e09f1fd02",
    "utils/plugins_update/api.py": "77db815c5465d97a393b5e31ddb1658c52b8c1e63f7067344d89870fa35eee2a",
    "utils/plugins_update/install_plan.py": "73fccb389df79c8639b1ed1992411d16b198c181505bf0ace5922dabc2134f4e",
    "utils/plugins_update/_plugins.py": "65ac57b9d963418d6e6fb6488887dca5c6e181ba497bad9ad3dc566142992b82",
    "utils/plugins_update/git_update.py": "5f2803c827a073b819b4bc34e8df8a387b7cda97e13f575bbafa83d95244743b",
    "utils/plugins_update/reload_plugin.py": "c2f4fc08eee3b101a0287a9aa0564a610672461176cdee840016aa917089c512",
    "utils/plugins_update/utils.py": "bd76c343814efc42d345fd2ffd81682ee9150dc7c7b3a469a00044717520f5da",
    "webconsole/mount_app.py": "0cee05f3483a83624806eeec5cf819da711f5492727c42d4eb1c8816c282ecde",
    "webconsole/app_app.py": "b1062855829a27d3c65cd113ce9c8cdb6838d6e52d2a11cfd2ef3ecc3e219919",
    "webconsole/plugin_page.py": "f105476d72e8cd3d4fd2dc07c70966435d929114fc0c129efe32a74d122625c0",
}

# Keep the upstream local disk and in-memory behavior. Remote catalog queries,
# DNS, mirror probes and Git subprocesses require separate host authority.
REMOTE = {"probe_target_url", "_get_probe_client", "validate_mirror_prefix_async"}
PATHS = {
    "read_plugin_manifest": "plugin", "read_meta_plugin_info": "plugin",
    "detect_plugin_layout": "entry",
    "is_loadable_plugin_dir": "entry", "_build_meta_from_disk": "entry_path",
    "probe_plugin_disk": "path",
}


def _profile_search(node):
    # Keep native ordering, single-file precedence, case matching and -dev
    # fallback. Only the source of possible paths changes.
    for call in ast.walk(node):
        if not isinstance(call, ast.Call):
            continue
        if isinstance(call.func, ast.Attribute) and call.func.attr == "iterdir":
            call.args = [call.func.value]
            call.func = ast.parse("_scope.entries", mode="eval").body
        elif isinstance(call.func, ast.Name) and call.func.id == "safe_join":
            call.func = ast.parse("_scope.candidate", mode="eval").body
    offset = int(ast.get_docstring(node) is not None)
    node.body[offset:offset] = ast.parse(
        "_scope.roots(plugins_path, buildin_path, core_path)\n"
        "include_core = include_buildin = False"
    ).body


def _adapt(source, name):
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module in (
            "gsuid_core.utils.plugins_update.git_async", "gsuid_core.utils.plugins_update.api",
        ):
            node.module = "gsuid_core._registry_scope"
        elif isinstance(node, ast.ClassDef) and node.name == "LocalPluginRegistry":
            for method in node.body:
                if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)) and not method.name.startswith("_"):
                    offset = int(ast.get_docstring(method) is not None)
                    guard = "_scope.check()"
                    if method.name == "seed_sync":
                        guard = "_scope.manage()\nentries = tuple(entries)\n_scope.check_seed(entries)"
                    elif method.name == "mark_load_result":
                        guard = "_scope.manage()"
                    elif method.name == "record_probe_result":
                        guard = ("_scope.manage()\n"
                                 "if scope not in (None, 'plugin') or _normalize_plugin_key(plugin_key) != _scope.plugin_key:\n"
                                 "    raise Unsupported('mirror records belong to the current plugin')")
                    elif method.name == "probe_target":
                        guard += "\n_scope.check_seed((entry,))"
                    elif method.name == "reclassify_with_store":
                        guard += "\nif persist:\n    _scope.manage()\n    _scope.check_cache(self.store_cache_path)"
                        # A worker's management grant expires when the callback
                        # returns. Use the native inline save before that point.
                        persistence = method.body[-1]
                        persistence.body = ast.parse("save_cached_store_links(links, self.store_cache_path)").body
                    elif method.name == "schedule_store_catalog_bootstrap":
                        # Retain the native eligibility check. Do not enqueue an
                        # unobserved network failure for an unresolved mirror.
                        method.body = method.body[:offset + 1] + ast.parse("""
links = load_cached_store_links(self.store_cache_path)
if not links:
    raise Unsupported("loading the remote plugin store requires host authority")
self.reclassify_with_store(links, persist=False)
""").body
                    elif method.name in ("schedule_commit_enrichment", "ensure_commits_loaded"):
                        # Native background enrichment handles transient Git errors.
                        # Missing host authority must be visible to the caller.
                        guard += ("\nif self._has_missing_commit_info():"
                                  " raise Unsupported('uncached Git metadata requires a host repository')")
                    method.body[offset:offset] = ast.parse(guard).body
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name == "_enrich_single_commit":
                node.body = ast.parse(
                    "if not meta.is_git or meta.git is None: return meta\n"
                    "raise Unsupported('Git enrichment requires a host transport')"
                ).body
            elif node.name in REMOTE or node.name in ("_fetch_store", "_resolve_git_dirs"):
                node.body = ast.parse("raise Unsupported('registry operation requires a host transport')").body
            elif node.name in PATHS:
                guard = f"_scope.check({PATHS[node.name]})"
                if node.name in ("detect_plugin_layout", "is_loadable_plugin_dir"):
                    guard += ("\nif plugin_name is not None and not is_safe_filename(plugin_name):"
                              " raise Unsupported('invalid plugin directory name')")
                elif node.name in ("_build_meta_from_disk", "probe_plugin_disk"):
                    guard += "\nif scope != 'plugin': raise Unsupported('only plugin snapshots are available')"
                offset = int(ast.get_docstring(node) is not None)
                node.body[offset:offset] = ast.parse(guard).body
            elif node.name in ("scan_disk_plugins", "resolve_plugin_path_sync"):
                _profile_search(node)
            elif node.name == "is_valid_plugin_entry":
                node.body[1:1] = ast.parse(
                    "if scope != 'plugin' or _scope.candidate(entry.parent, entry.name) is None: return False"
                ).body
            elif node.name in ("load_cached_store_links", "save_cached_store_links"):
                node.body.insert(0, ast.parse("_scope.check_cache(cache_path)").body[0])
                if node.name == "save_cached_store_links":
                    node.body.insert(0, ast.parse("_scope.manage()").body[0])
            elif node.name == "_read_git_local_state":
                node.body = ast.parse(
                    "_scope.check(repo_dir)\n"
                    "if (repo_dir / '.git').exists():\n"
                    "    raise Unsupported('Git worktrees are not sealed plugin snapshots')\n"
                    "return _RawGitLocalState(is_git=False)"
                ).body
    tree.body = [
        node for node in tree.body
        if not (isinstance(node, ast.ImportFrom) and node.module == "gsuid_core._registry_scope")
    ]
    prefix = ast.parse(
        "from port_errors import Unsupported\n"
        "from gsuid_core import _registry_scope as _scope\n"
        "from gsuid_core._registry_scope import CORE_PATH, PLUGINS_PATH"
    )
    index = next(i for i, node in enumerate(tree.body)
                 if isinstance(node, ast.ImportFrom) and node.module == "__future__")
    tree.body[index + 1:index + 1] = prefix.body
    rendered = ast.unparse(tree)
    compile(rendered, name, "exec")
    return rendered.encode("utf8")


_HOST_OPERATIONS = {
    "uninstall_plugin", "run_install", "update_all_plugins", "set_proxy_all_plugins",
    "load_installed_plugin", "clone_plugin_only", "upgrade_plugin_for_min_version",
    "install_plugins", "install_plugin_bundle", "install_plugin", "install_plugin_from_url",
    "set_proxy", "update_from_git_async", "update_plugins", "install_plugin_from_zip",
    "checkout_commit", "force_update", "update", "reload_plugin", "reload_plugin_async",
}


def _local_updates(tree):
    """Keep local discovery, hot-reload checks and result models without installation drivers."""
    selected = {
        "InstallResult", "CloneResult", "UpgradeResult", "BundleInstallItem", "BundleInstallResult",
        "BundleInstallItemDict", "BundleInstallResultDict", "bundle_result_to_dict",
        "extract_update_failure", "check_plugin_exist", "check_retcode", "is_locked_install_failure",
        "refresh_list", "get_plugins_list", "get_local_plugins_list", "get_plugins_url",
        "resolve_store_plugin_id", "_spec_targets_unloaded_conflict", "has_hot_reload_conflict",
        "extract_last_url", "check_plugins", "get_plugin_commit", "resolve_plugin_name",
        "PluginInstallError", "ZipInstallResult", "resolve_plugin_register_name",
        "_plugins_name_from_source", "_candidate_init_files",
        "handle_install_result", "async_check_plugins", "check_status", "check_can_update",
        "_is_mirror_not_synced_error", "_parse_git_error", "_normalize_repo_approval_key",
        "_is_third_party_repo_approved",
    }
    constants = {"AUTO_RELOAD_FAIL_PREFIX", "_LOCKED_KEYWORDS", "BundleItemRole", "BundleItemAction",
                 "BundleInstallMode", "_NAME_ENTRY_DEPTH", "_SKIP_SCAN_DIRS",
                 "is_reload", "is_install_dep"}
    kept = ast.parse("""
import ast
from dataclasses import dataclass
from collections.abc import Sequence
from typing import List, Dict, Literal, Optional, TypedDict, Union
from pathlib import Path
from gsuid_core.plugin_registry import (plugin_registry, read_plugin_manifest, resolve_plugin_on_disk,
                                        parse_repo_identity, strip_url_credentials)
from gsuid_core._registry_scope import PLUGINS_PATH
from gsuid_core.utils.plugins_config.gs_config import core_plugins_config
from gsuid_core.utils.zip_safe import AsyncChunkReader, MAX_UPLOAD_BYTES
from .install_plan import (InstallPlanDep, InstallPlanDepDict, dep_to_dict, StoreMap, ManifestFetcher,
                           load_store_map, build_install_plan, find_plugin_dependents,
                           build_plan_from_local_dir, has_post_clone_manifest_delta)
from .git_async import git_is_valid_repo
from .utils import check_start_tool
from .reload_plugin import reload_plugin_async
""").body
    for node in tree.body:
        if isinstance(node, ast.Assign) and node.targets[0].id in constants:
            kept.append(node)
        elif isinstance(node, ast.AnnAssign) and node.target.id in constants | {"plugins_list"}:
            kept.append(node)
        elif getattr(node, "name", "") in selected:
            kept.append(node)
            selected.remove(node.name)
        elif getattr(node, "name", "") in _HOST_OPERATIONS:
            kept.append(node)
    if selected:
        raise ValueError("incomplete pinned plugin update declarations")
    tree.body = kept


def _updates(source, name):
    """Keep classification and local snapshot logic. Never execute Git in the worker."""
    tree = ast.parse(source)
    if name.endswith("/_plugins.py"):
        _local_updates(tree)
    elif name.endswith("/reload_plugin.py"):
        # The native module mutates live modules, tasks and trigger indexes.
        # Retain only the two public signatures, with no import-time setup.
        tree.body = [n for n in tree.body if getattr(n, "name", "") in _HOST_OPERATIONS]
    elif name.endswith("/utils.py"):
        tree.body = [n for n in tree.body if not isinstance(n, ast.Import)]
    elif name.endswith("/git_update.py"):
        tree.body = [n for n in tree.body if getattr(n, "module", "") != "gsuid_core.supervisor"
                     and getattr(n, "name", "") not in {"_mark_core_dep_sync_sync", "_maybe_mark_core_dep_sync"}]
    if name.endswith("/api.py"):
        tree.body = [n for n in tree.body if isinstance(n, ast.Assign) and n.targets[0].id == "plugins_lib"]
        tree.body.extend(ast.parse("from gsuid_core._registry_scope import CORE_PATH, PLUGINS_PATH").body)
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module == "api":
            node.level, node.module = 0, "gsuid_core._registry_scope"
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if node.name in _HOST_OPERATIONS:
            node.body = ast.parse("raise Unsupported('plugin changes and reloads require host authority')").body
        elif node.name in ("run_git", "check_can_update"):
            node.body = ast.parse("raise Unsupported('Git commands require an authorized host repository')").body
        elif node.name == "get_command_chain":
            node.body = ast.parse("raise Unsupported('host process arguments are private')").body
        elif node.name == "check_start_tool":
            # Explicit StartVENV values are just string formatting. Auto mode
            # would inspect parent process arguments, which can contain secrets.
            node.body[0] = ast.parse("command_chain = get_command_chain() if start_venv == 'auto' else []").body[0]
        elif node.name == "handle_install_result":
            node.body = ast.parse("""
if is_locked_install_failure(result) and check_start_tool() == "uv":
    raise Unsupported("scheduling dependency installation requires host authority")
return check_retcode(result.retcode)
""").body
        elif node.name == "async_check_plugins":
            # Preserve native status 3 for an absent path. An existing path
            # requires a fetch, not a silent conversion of denied access to 0.
            node.body = ast.parse("""
if not (PLUGINS_PATH / plugin_name).exists():
    return 3
raise Unsupported("plugin update status requires Git fetch")
""").body
        if node.name in {"refresh_list", "_download_toml_text"}:
            node.body = ast.parse("raise Unsupported('remote plugin metadata requires host authority')").body
        if node.name == "fetch_remote_manifest":
            # Preserve branch normalization, local cache queries and store fallback.
            # Refuse before creating a client or reading its environment settings.
            remote, = (n for n in node.body if isinstance(n, ast.If) and ast.unparse(n.test) == "urls")
            remote.body = ast.parse("raise Unsupported('remote plugin metadata requires host authority')").body
        if node.name == "load_store_map":
            # The upstream recovery path catches all network errors. A missing
            # host grant is not an unsuccessful request to the store.
            for handler in (n for n in ast.walk(node) if isinstance(n, ast.ExceptHandler)):
                handler.body[:0] = ast.parse(f"if isinstance({handler.name}, Unsupported): raise").body
            # Even a short timeout on ensure_store_catalog_loaded can enqueue
            # a fetch. Explicit offline requests use only the local index.
            fetch, = (n for n in node.body if isinstance(n, ast.Expr) and isinstance(n.value, ast.Await))
            node.body[node.body.index(fetch)] = ast.If(
                test=ast.Name("allow_network", ast.Load()), body=[fetch],
                orelse=ast.parse("""
if not plugin_registry.has_store_catalog:
    from gsuid_core.plugin_registry.registry import load_cached_store_links
    links = await asyncio.to_thread(load_cached_store_links, plugin_registry.store_cache_path)
    if links:
        plugin_registry.reclassify_with_store(links, persist=False)
""").body,
            )
        names = {arg.arg for arg in node.args.args}
        path = next((arg for arg in ("plugin_path", "repo_path", "target_path") if arg in names), "")
        guards = [f"_scope.check({path})"]
        if node.name in ("check_plugins", "async_check_plugins"):
            guards.append("_scope.check(PLUGINS_PATH / plugin_name)")
        if node.name in {"resolve_plugin_register_name", "_candidate_init_files"}:
            guards.append("_scope.registration_root(root)")
        if node.name == "_candidate_init_files":
            walk, = (call for call in ast.walk(node) if isinstance(call, ast.Call)
                     and isinstance(call.func, ast.Attribute) and call.func.attr == "walk")
            walk.func = ast.parse("_scope.walk_registration", mode="eval").body
        if node.name == "has_hot_reload_conflict":
            guards.append("_scope.check(*paths)")
        if node.name == "build_plan_from_local_dir":
            guards.append("_scope.check(plugin_dir)")
        if node.name == "get_all_plugins_git_info":
            guards.append("if probe: raise Unsupported('mirror probes require a host transport')")
        if node.name == "set_plugin_mirror_detail":
            guards.append("if preloaded_entry is not None: _scope.check(preloaded_entry.path)")
        if node.name == "git_is_valid_repo":
            guards.append("if not (repo_path / '.git').exists(): return False")
        offset = int(ast.get_docstring(node) is not None)
        node.body[offset:offset] = ast.parse("\n".join(guards)).body
    index = next((i + 1 for i, node in enumerate(tree.body)
                  if isinstance(node, ast.ImportFrom) and node.module == "__future__"), 0)
    tree.body[index:index] = ast.parse(
        "from port_errors import Unsupported\nfrom gsuid_core import _registry_scope as _scope"
    ).body
    result = ast.unparse(tree)
    compile(result, name, "exec")
    return result.encode("utf8")


def _admin(source):
    """Bind native admin declarations to the generation's scoped ORM models."""
    tree = ast.parse(source)
    retained = ast.parse("from gsuid_core.webconsole import _check, _page_owner, get_caller_plugin_name").body
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            if node.name == "Site":
                for method in node.body:
                    if isinstance(method, ast.FunctionDef):
                        method.body.insert(0, ast.parse("_check()").body[0])
                        if method.name == "unregister_plugin_admins":
                            method.body.insert(1, ast.parse("if self is site: _page_owner(plugin_name)").body[0])
        if isinstance(node, ast.FunctionDef):
            if node.name == "get_caller_plugin_name":
                continue
            node.body.insert(int(ast.get_docstring(node) is not None), ast.parse("_check()").body[0])
        retained.append(node)
    tree.body = retained
    result = ast.unparse(tree)
    compile(result, "mount_app.py", "exec")
    return result.encode("utf8")


def _plugin_pages(source):
    """Keep page and route declarations on the generation's private ASGI app."""
    tree = ast.parse(source)
    guards = {
        "_resolve_plugin_name": "_page_owner(raw)",
        "register_plugin_page": "_manage_pages()\nfrom . import plugin_page_api",
        "unregister_plugin_pages": "_manage_pages()\n_page_owner(plugin_name)",
        "clear_plugin_pages": "_manage_pages()",
        "list_plugin_pages": "_check()",
        "get_plugin_page": "_check()",
        "pages_for_plugin": "_check()",
        "resolve_page_file": (
            "_check()\n"
            "if not _current_page(spec): return None\n"
            "_page_path(spec.static_dir)"
        ),
        "_route": "_manage_pages()\n_page_owner(self.plugin)",
        "wrap": "_manage_pages()",
    }
    tree.body.extend(ast.parse(
        "from gsuid_core.webconsole import _check, _manage_pages, _page_owner, _page_path, "
        "_registered, _current_page, _release_pages"
    ).body)
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef):
            if node.name in guards:
                offset = int(ast.get_docstring(node) is not None)
                node.body[offset:offset] = ast.parse(guards.pop(node.name)).body
            if node.name == "register_plugin_page":
                node.body[-1].value = ast.parse("_registered(spec)", mode="eval").body
            if node.name in {"unregister_plugin_pages", "clear_plugin_pages"}:
                offset = len(node.body) - int(isinstance(node.body[-1], ast.Return))
                node.body.insert(offset, ast.parse("_release_pages()").body[0])
            if node.name in {"register_plugin_page", "_resolve_static_dir", "resolve_page_file"}:
                for call in ast.walk(node):
                    if (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                            and call.func.attr in {"is_file", "is_dir", "resolve"}):
                        call.func.value = ast.Call(ast.Name("_page_path", ast.Load()), [call.func.value], [])
    if guards:
        raise ValueError("incomplete pinned plugin page interface")
    result = ast.unparse(tree)
    compile(result, "plugin_page.py", "exec")
    return result.encode("utf8")


def _archives(source):
    tree = ast.parse(source)
    arguments = {"stream_to_file": ("dest",), "extract_zip_safe": ("zip_path", "dest"),
                 "single_root": ("extracted",), "remove_tree": ("path",)}
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or node.name not in arguments:
            continue
        calls = [f"{arg} = _scope.archive_path({arg})" for arg in arguments.pop(node.name)]
        index = int(ast.get_docstring(node) is not None)
        node.body[index:index] = ast.parse("\n".join(calls)).body
    if arguments:
        raise ValueError("archive entry points changed")
    tree.body.append(ast.parse("from gsuid_core import _registry_scope as _scope").body[0])
    return ast.unparse(tree).encode("utf8")


def verified_registry(reference=REFERENCE):
    members = {"plugin_utils/plugins_update/": b"", "plugin_utils/colortext/": b""}
    for name, digest in DIGESTS.items():
        path = "gsuid_core/" + name
        if Path(reference).is_dir():
            data = (Path(reference) / path).read_bytes()
        else:
            url = f"https://raw.githubusercontent.com/Genshin-bots/gsuid_core/{COMMIT}/{path}"
            with urlopen(url, timeout=30) as stream:
                data = stream.read(256 * 1024)
        if sha256(data).hexdigest() != digest:
            raise ValueError(f"registry source checksum mismatch: {name}")
        target = "registry_api/" + name
        if name == "utils/zip_safe.py":
            target = "plugin_utils/zip_safe.py"
            data = _archives(data)
        elif name == "utils/path_safety.py" or name.startswith("utils/colortext/"):
            target = "plugin_" + name
        elif name.startswith("webconsole/"):
            target = "webconsole_api/" + name.removeprefix("webconsole/")
            if name in MANAGEMENT_DIGESTS:
                data = management_module(name, data)
            elif name.endswith("/mount_app.py"):
                data = _admin(data)
            elif name.endswith("/plugin_page.py"):
                data = _plugin_pages(data)
        elif name.startswith("utils/plugins_update/"):
            target = "plugin_utils/" + name.removeprefix("utils/")
            data = _updates(data, name)
        elif name.endswith(("/registry.py", "/manifest.py", "/source.py")):
            data = _adapt(data, name)
        notice = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt.\n"
        members[target] = notice.encode() + data
    return members
