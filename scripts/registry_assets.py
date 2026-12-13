"""Build the local registry and manifest API from verified GsCore 0.12.5 sources."""

import ast
from hashlib import sha256
from pathlib import Path
from urllib.request import urlopen

from current_reference import COMMIT, REFERENCE

DIGESTS = {
    "plugin_registry/__init__.py": "41187fbf7cef0c860229e4c5d7f2150741f837ca72f33dcf6f6d1ca895bb5ef5",
    "plugin_registry/manifest.py": "bd0dbe57f8c832f960a4c3e1053afdd7249279fdacc0663c55509f8379219923",
    "plugin_registry/models.py": "2a014db68302f16974e11af25735befe7691ffc17328f3a20ebc071e55a387b3",
    "plugin_registry/registry.py": "548feccdbd9e85d97abb8a08ec445d03a0d49f4fbcbd9eb483f11f6a51301a6d",
    "plugin_registry/source.py": "124abfa857814a8fd52375106482afdb52563f638df5a5608a1b6f1188b01f95",
    "utils/path_safety.py": "7d8c6ed26db7c54cfe6f979970667ac1f9c77e43fa2a2e29d06464c274d5b93a",
}

# Keep the upstream local disk and in-memory behavior. Remote catalog queries,
# DNS, mirror probes and Git subprocesses require separate host authority.
REMOTE = {"probe_target_url", "_get_probe_client", "validate_mirror_prefix_async"}
PATHS = {
    "read_plugin_manifest": "plugin", "read_meta_plugin_info": "plugin",
    "detect_plugin_layout": "entry",
    "is_loadable_plugin_dir": "entry", "_build_meta_from_disk": "entry_path",
    "probe_plugin_disk": "path",
    "scan_disk_plugins": "plugins_path, buildin_path, core_path",
    "resolve_plugin_path_sync": "plugins_path, buildin_path, core_path",
}


def _adapt(source, name):
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module in (
            "gsuid_core.utils.plugins_update.git_async", "gsuid_core.utils.plugins_update.api",
        ):
            node.module = "gsuid_core._registry_scope"
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name == "_enrich_single_commit":
                node.body = ast.parse(
                    "if not meta.is_git or meta.git is None: return meta\n"
                    "raise Unsupported('Git enrichment requires a host transport')"
                ).body
            elif node.name in REMOTE or node.name in ("_fetch_store", "_resolve_git_dirs"):
                node.body = ast.parse("raise Unsupported('registry operation requires a host transport')").body
            elif node.name in PATHS:
                node.body.insert(0, ast.parse(f"_scope.check({PATHS[node.name]})").body[0])
            elif node.name in ("load_cached_store_links", "save_cached_store_links"):
                node.body.insert(0, ast.parse("_scope.check_cache(cache_path)").body[0])
            elif node.name == "_read_git_local_state":
                node.body = ast.parse(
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


def verified_registry(reference=REFERENCE):
    members = {}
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
        if name == "utils/path_safety.py":
            target = "plugin_utils/path_safety.py"
        elif name.endswith(("/registry.py", "/manifest.py", "/source.py")):
            data = _adapt(data, name)
        notice = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt.\n"
        members[target] = notice.encode() + data
    return members
