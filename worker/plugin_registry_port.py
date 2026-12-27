"""Generation-local paths for the verified plugin registry port."""

from importlib import import_module
import os
from pathlib import Path
import stat
import sys

from port_errors import Unsupported


def install_registry(package, source, owner):
    from gsuid_core import app_life, data_store, server, sv
    from service_settings import _active_profile as profile

    scope = package("gsuid_core._registry_scope")
    root = Path(source).resolve()
    library = Path(__file__).parent / "registry_api"
    cache = data_store.PLUGIN_STORE_INDEX_CACHE_PATH
    resources = Path(data_store.RES).absolute() / owner
    permitted = (root / owner, root / (owner + ".py"))
    scope.CORE_PATH = library
    scope.PLUGINS_PATH = root
    scope.plugin_key = owner.lower()
    scope.retired = False

    def retire():
        if scope.retired:
            return
        if not app_life.retired:
            raise Unsupported("plugin retirement requires a stopped generation")
        scope.retired = True
        # The server and its hook sets belong to this generation. Even a
        # late close must never look them up through the next sys.modules.
        for phase in ("start_before", "start", "shutdown"):
            getattr(server, "core_" + phase + "_def").clear()
        sv._retire_services()

    scope.retire = retire

    def check(*paths):
        if scope.retired or sys.modules.get(scope.__name__) is not scope:
            raise Unsupported("plugin registry generation has stopped")
        for path in paths:
            path = Path(path).absolute()
            if path not in permitted or path.resolve() != path:
                raise Unsupported("plugin registry outside this profile")
            if path == permitted[1] and path.exists() and not path.is_file():
                raise Unsupported("expected a single-file plugin")
            if path.is_dir():
                for child in ("pyproject.toml", "__meta_plugin__.py", "__init__.py", ".git",
                              "__full__.py", "__nest__.py", "ICON.png", owner.removesuffix("-dev")):
                    entry = path / child
                    if entry.resolve() != entry or (entry.is_file() and entry.stat().st_nlink != 1):
                        raise Unsupported("linked plugin metadata")

    def manage():
        check()
        if profile is None:
            raise Unsupported("plugin changes require a managed profile")
        profile._authorize()

    def roots(plugins_path, buildin_path, core_path):
        check()
        if (plugins_path, buildin_path, core_path) != (root, library / "buildin_plugins", library):
            raise Unsupported("plugin search roots outside this generation")

    def entries(base):
        # Never list a shared source directory, even for an exact name lookup.
        check()
        if base != root:
            return ()
        return tuple(path for path in permitted if path.exists())

    def candidate(base, name):
        check()
        if base == root:
            for path in permitted:
                if name.lower() == path.name.lower():
                    check(path)
                    return path
        return None

    def check_seed(entries):
        for item in entries:
            check(item.path)
            if item.scope != "plugin" or item.name != owner or item.key != owner.lower():
                raise Unsupported("plugin snapshot outside this generation")

    def check_cache(path):
        check()
        if (path != cache or path.resolve() != cache or path.is_symlink()
                or (path.is_file() and path.stat().st_nlink != 1)):
            raise Unsupported("plugin store cache outside this generation")

    def archive_path(value):
        check()
        path = Path(value).absolute()
        if (path.drive.startswith("\\\\") or path == resources or not path.is_relative_to(resources)
                or ".." in path.parts or path.resolve() != path):
            raise Unsupported("archive path outside private plugin resources")
        if path.is_file() and path.stat().st_nlink != 1:
            raise Unsupported("linked archive file")
        return path

    def registration_root(path):
        # Read declarations from the sealed package or a private extraction.
        # Never accept the parent containing all installed packages.
        check()
        path = Path(path).absolute()
        if path == root / owner:
            check(path)
        else:
            archive_path(path)

    def walk_registration(path):
        registration_root(path)
        for directory, children, files in os.walk(path):
            check()
            entry = Path(directory) / "__init__.py"
            if entry.name in files:
                info = entry.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or entry.resolve() != entry:
                    raise Unsupported("linked registration source")
            yield directory, children, files
            # The native scanner prunes test directories and applies its
            # depth limit in place before the next walk iteration.
            for child in children:
                folder = Path(directory) / child
                if folder.is_symlink() or folder.is_junction() or folder.resolve() != folder:
                    raise Unsupported("linked registration directory")

    scope.registration_root = registration_root
    scope.walk_registration = walk_registration
    scope.archive_path = archive_path
    scope.check = check
    scope.manage = manage
    scope.check_cache = check_cache
    scope.roots = roots
    scope.entries = entries
    scope.candidate = candidate
    scope.check_seed = check_seed
    for name in tuple(sys.modules):
        if (name in {"gsuid_core.plugin_registry", "gsuid_core.utils.plugins_update", "gsuid_core.utils.zip_safe"}
                or name.startswith(("gsuid_core.plugin_registry.", "gsuid_core.utils.plugins_update."))):
            del sys.modules[name]
    vars(sys.modules["gsuid_core.utils"]).pop("plugins_update", None)
    vars(sys.modules["gsuid_core.utils"]).pop("zip_safe", None)
    sys.modules["gsuid_core"].__path__.append(str(library))
    return import_module("gsuid_core.plugin_registry"), scope
