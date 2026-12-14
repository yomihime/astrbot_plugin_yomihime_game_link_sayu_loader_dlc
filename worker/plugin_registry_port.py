"""Generation-local paths for the verified plugin registry port."""

from importlib import import_module
import os
from pathlib import Path
import stat
import sys

from port_errors import Unsupported


def install_registry(package, source, owner):
    from gsuid_core import data_store

    scope = package("gsuid_core._registry_scope")
    root = Path(source).resolve()
    library = Path(__file__).parent / "registry_api"
    cache = data_store.PLUGIN_STORE_INDEX_CACHE_PATH
    resources = Path(data_store.RES).absolute() / owner
    permitted = {root / owner, root / (owner + ".py")}
    scope.CORE_PATH = library
    scope.PLUGINS_PATH = root
    scope.retired = False

    def check(*paths):
        if scope.retired:
            raise Unsupported("plugin registry generation has stopped")
        for path in paths:
            if path == library or path == library / "buildin_plugins":
                continue
            resolved = Path(path).resolve()
            if resolved != Path(path).absolute() or (resolved != root and resolved not in permitted):
                raise Unsupported("plugin registry outside this profile")
            if resolved.is_dir():
                for child in ("pyproject.toml", "__meta_plugin__.py", "__init__.py", ".git"):
                    entry = resolved / child
                    if entry.resolve() != entry:
                        raise Unsupported("linked plugin metadata")

    def check_cache(path):
        if scope.retired or path != cache or path.resolve() != cache or path.is_symlink():
            raise Unsupported("plugin store cache outside this generation")

    def archive_path(value):
        if scope.retired:
            raise Unsupported("plugin registry generation has stopped")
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
    scope.check_cache = check_cache
    for name in tuple(sys.modules):
        if (name in {"gsuid_core.plugin_registry", "gsuid_core.utils.plugins_update", "gsuid_core.utils.zip_safe"}
                or name.startswith(("gsuid_core.plugin_registry.", "gsuid_core.utils.plugins_update."))):
            del sys.modules[name]
    vars(sys.modules["gsuid_core.utils"]).pop("plugins_update", None)
    vars(sys.modules["gsuid_core.utils"]).pop("zip_safe", None)
    sys.modules["gsuid_core"].__path__.append(str(library))
    return import_module("gsuid_core.plugin_registry"), scope
