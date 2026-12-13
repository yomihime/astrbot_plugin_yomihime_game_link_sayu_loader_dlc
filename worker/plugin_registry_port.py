"""Generation-local paths for the verified plugin registry port."""

from importlib import import_module
from pathlib import Path
import sys

from port_errors import Unsupported


def install_registry(package, source, owner):
    from gsuid_core import data_store

    scope = package("gsuid_core._registry_scope")
    root = Path(source).resolve()
    library = Path(__file__).parent / "registry_api"
    cache = data_store.PLUGIN_STORE_INDEX_CACHE_PATH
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

    scope.check = check
    scope.check_cache = check_cache
    for name in tuple(sys.modules):
        if name == "gsuid_core.plugin_registry" or name.startswith("gsuid_core.plugin_registry."):
            del sys.modules[name]
    sys.modules["gsuid_core"].__path__.append(str(library))
    return import_module("gsuid_core.plugin_registry"), scope
