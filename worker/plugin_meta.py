"""Infrastructure plugin facades in one YGL module generation."""

from dataclasses import dataclass
import importlib
import importlib.abc
from types import ModuleType
from pathlib import Path
import sys
import tomllib
from typing import Literal

from port_errors import Unsupported


@dataclass(frozen=True)
class PluginKindMeta:
    kind: Literal["meta"]
    provides: str
    plugin_name: str


def read_meta_plugin_info(plugin):
    plugin = Path(plugin)
    if not plugin.is_dir():
        return None
    marked = (plugin / "__meta_plugin__.py").is_file()
    provides = plugin.stem
    file = plugin / "pyproject.toml"
    if file.is_file():
        try:
            with file.open("rb") as stream:
                config = tomllib.load(stream)
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
            from gsuid_core.logger import logger

            logger.error("Invalid plugin metadata")
        else:
            tool = config.get("tool")
            options = tool.get("gsuid") if isinstance(tool, dict) else None
            if isinstance(options, dict):
                marked |= options.get("kind") == "meta"
                value = options.get("provides")
                if isinstance(value, str) and value.strip():
                    provides = value.strip()
    if marked:
        return PluginKindMeta("meta", provides, plugin.stem)
    return None


class PackageLayout:
    """Read package declarations only within the generation's pinned source."""

    def __init__(self, source, owner):
        self.base_name = owner.removesuffix("-dev")
        if not self.base_name.isidentifier() or self.base_name.startswith("_"):
            raise ValueError("invalid package name")
        self.owner = owner
        self.root = Path(source).resolve() / owner

    def _checked(self, path):
        # Snapshots are plain files. Reject a redirected directory or entry
        # before opening it, including a junction inside the package.
        if path.resolve() != path:
            raise Unsupported("redirected plugin source")
        return path

    def resolve_plugin_path(self, plugin_name):
        single = self.root.with_suffix(".py")
        if self.owner.lower() == "core_command":
            return None
        if plugin_name == single.name:
            return single if self._checked(single).is_file() else None
        if plugin_name != self.owner:
            return None
        directory = self._checked(self.root).is_dir()
        if not self._checked(single).is_file():
            return self.root if directory else None
        # GsServer prefers a loadable directory, then the single file.
        # Registry lookup alone would also prefer an empty directory.
        if directory and self._loadable_directory():
            return self.root
        return single

    def _loadable_directory(self):
        directory = self.root
        if not self._checked(directory / "__full__.py").is_file():
            inner = self._checked(directory / self.base_name)
            if not self._checked(directory / "__nest__.py").is_file() and not inner.is_dir():
                return self._checked(directory / "__init__.py").is_file()
            if not inner.is_dir():
                return False
            directory = inner
        return bool(self.load_dir_plugins(directory, "plugins"))

    def should_load_plugin(self, plugin, dev_mode):
        path = Path(plugin).absolute()
        if path not in (self.root, self.root.with_suffix(".py")):
            raise Unsupported("plugin metadata outside this profile")
        self._checked(path)
        if not dev_mode or path.name.endswith("-dev"):
            return True
        if path.is_dir():
            self._checked(path / "__meta_plugin__.py")
            self._checked(path / "pyproject.toml")
        return read_meta_plugin_info(path) is not None

    def load_dir_plugins(self, plugin, plugin_parent, nest=False, dev_mode=False):
        directory = Path(plugin).absolute()
        if plugin_parent != "plugins" or directory not in (
            self.root,
            self.root / self.owner,
            self.root / self.base_name,
        ):
            raise Unsupported("package discovery outside this profile")
        self._checked(directory)
        name = directory.name
        parent = f"plugins.{name}-dev" if dev_mode else f"plugins.{name}"
        primary = f"{parent}.{name}"
        init = self._checked(directory / "__init__.py")
        entries = [(primary, init, "plugin")] if init.is_file() else []
        prefix = primary if nest else parent
        for child in directory.iterdir():
            if self._checked(child).is_dir():
                init = self._checked(child / "__init__.py")
                if init.is_file():
                    entries.append((f"{prefix}.{child.name}", init, "module"))
        return entries

    def load_plugin(self, plugin, dev_mode=False):
        if isinstance(plugin, str):
            path = self.resolve_plugin_path(plugin)
            if path is None:
                return f"❌ 插件{plugin}不存在!"
        else:
            path = Path(plugin).absolute()
            if path not in (self.root, self.root.with_suffix(".py")):
                raise Unsupported("package discovery outside this profile")
            self._checked(path)
            if not path.exists():
                return f"❌ 插件{path.name}不存在!"
        namespace = f"plugins.{self.owner}"
        if path.is_file():
            return [(namespace, path, "single")] if path.suffix == ".py" else []
        if self._checked(path / "__full__.py").is_file():
            return self.load_dir_plugins(path, "plugins", dev_mode=dev_mode)
        marked_nested = self._checked(path / "__nest__.py").is_file()
        if marked_nested or self._checked(path / self.owner).is_dir():
            nested = self._checked(path / self.base_name)
            if nested.is_dir():
                return self.load_dir_plugins(nested, "plugins", nest=True, dev_mode=dev_mode)
            return []
        init = self._checked(path / "__init__.py")
        return [(namespace, init, "plugin")] if init.is_file() else []

    def entrypoints(self):
        entries = self.load_plugin(self.owner)
        if not isinstance(entries, list) or not entries:
            raise ImportError(f"missing package initializer for {self.owner}")
        return entries


class MetaPluginNotFoundError(RuntimeError):
    def __init__(self, provides):
        self.provides = provides
        super().__init__(f"基础设施插件 {provides!r} 未加载。")


class _AliasLoader(importlib.abc.Loader):
    def __init__(self, registry, canonical):
        self.registry = registry
        self.canonical = canonical

    def create_module(self, spec):
        module = importlib.import_module(self.canonical)
        self.saved = {k: vars(module)[k] for k in (
            "__name__", "__spec__", "__loader__", "__package__", "__file__", "__path__"
        ) if k in vars(module)}
        self.registry.aliases[spec.name] = module
        return module

    def exec_module(self, module):
        # importlib has set the alias spec. Relative imports must continue to
        # use the canonical package, including on a delayed first import.
        vars(module).update(self.saved)


class MetaRegistry(importlib.abc.MetaPathFinder):
    def __init__(self, owner):
        self.owner = owner
        self.sources = {}
        self.providers = {}
        self.aliases = {}
        self.parents = {}
        self.register_hooks = []
        self.unregister_hooks = []
        self.retired = False

    def check_owner(self, name):
        if self.retired or name != self.owner:
            raise Unsupported("infrastructure provider outside the active profile")

    def find_spec(self, fullname, path=None, target=None):
        root, dot, tail = fullname.partition(".")
        if not dot or root not in self.parents:
            return None
        canonical = self.parents[root] + "." + tail
        if canonical in sys.modules:
            is_package = hasattr(sys.modules[canonical], "__path__")
        else:
            spec = importlib.util.find_spec(canonical)
            if spec is None:
                return None
            is_package = spec.submodule_search_locations is not None
        return importlib.machinery.ModuleSpec(
            fullname, _AliasLoader(self, canonical), is_package=is_package
        )

    def _clear_aliases(self):
        if self in sys.meta_path:
            sys.meta_path.remove(self)
        self.parents.clear()
        for name, module in self.aliases.items():
            if sys.modules.get(name) is module:
                del sys.modules[name]
        self.aliases.clear()

    def add_meta_register_hook(self, hook):
        self.check_owner(self.owner)
        if hook not in self.register_hooks:
            self.register_hooks.append(hook)

    def remove_meta_register_hook(self, hook):
        if hook in self.register_hooks:
            self.register_hooks.remove(hook)

    def add_meta_unregister_hook(self, hook):
        self.check_owner(self.owner)
        if hook not in self.unregister_hooks:
            self.unregister_hooks.append(hook)

    def remove_meta_unregister_hook(self, hook):
        if hook in self.unregister_hooks:
            self.unregister_hooks.remove(hook)

    def register_meta_plugin(self, provides, module, plugin_name):
        self.check_owner(plugin_name)
        if not isinstance(module, ModuleType) or not module.__name__.startswith(f"plugins.{self.owner}."):
            raise Unsupported("infrastructure module belongs to another profile")
        roots = [plugin_name]
        if provides != plugin_name and provides.isidentifier() and (provides not in sys.modules or provides in self.aliases):
            roots.append(provides)
        parent_name = module.__name__.rpartition(".")[0]
        parent = sys.modules.get(parent_name)
        aliases = {}
        for root in roots:
            aliases[root + ".api"] = module
            if parent is not None:
                aliases[root] = parent
                for name, item in tuple(sys.modules.items()):
                    if name.startswith(parent_name + "."):
                        aliases.setdefault(root + name[len(parent_name):], item)
        if any(name in sys.modules and sys.modules[name] is not item
               and sys.modules[name] is not self.aliases.get(name)
               for name, item in aliases.items()):
            raise Unsupported("infrastructure alias conflicts with a loaded module")
        self._clear_aliases()
        previous = self.providers.get(plugin_name)
        if previous is not None:
            self.sources.pop(previous, None)
        if parent is not None:
            self.parents.update(dict.fromkeys(roots, parent_name))
            sys.meta_path.insert(0, self)
        self.aliases.update(aliases)
        sys.modules.update(aliases)
        self.sources[provides] = module
        self.providers[plugin_name] = provides
        for hook in self.register_hooks.copy():
            hook(provides, plugin_name)

    def unregister_meta_plugin(self, plugin_name):
        self.check_owner(plugin_name)
        self._unregister(plugin_name)

    def _unregister(self, plugin_name):
        self._clear_aliases()
        key = self.providers.pop(plugin_name, None)
        if key is not None:
            self.sources.pop(key, None)
            for hook in self.unregister_hooks.copy():
                hook(key, plugin_name)

    def retire(self):
        if self.retired:
            return
        self.retired = True
        try:
            self._unregister(self.owner)
        finally:
            self._clear_aliases()
            self.sources.clear()
            self.providers.clear()
            self.register_hooks.clear()
            self.unregister_hooks.clear()

    def require(self, provides):
        if provides not in self.sources:
            raise MetaPluginNotFoundError(provides)
        return self.sources[provides]

    def import_api(self, package):
        # Looking up an optional provider must not execute an unregistered
        # package's initializer or trigger a disk import.
        if self.retired:
            return None
        module = sys.modules.get(package + ".api")
        if isinstance(module, ModuleType):
            return module
        return self.sources.get(package) or self.sources.get(self.providers.get(package))

    def provides_of(self, plugin_name):
        return self.providers.get(plugin_name)

    def list_meta_plugins(self):
        return self.providers.copy()

    def bind_meta_plugin_facade(self, provides, plugin_name, module_names):
        self.check_owner(plugin_name)
        candidates = [name for name in module_names if name.endswith(".api")]
        candidates.extend(
            (f"plugins.{plugin_name}.{plugin_name}.api", f"plugins.{plugin_name}.api")
        )
        for name in candidates:
            if name in sys.modules:
                self.register_meta_plugin(provides, sys.modules[name], plugin_name)
                return True
        return False


def install_meta(module, server, owner):
    registry = MetaRegistry(owner)
    for name in (
        "add_meta_register_hook",
        "remove_meta_register_hook",
        "add_meta_unregister_hook",
        "remove_meta_unregister_hook",
        "register_meta_plugin",
        "unregister_meta_plugin",
        "require",
        "import_api",
        "provides_of",
        "list_meta_plugins",
        "bind_meta_plugin_facade",
    ):
        setattr(module, name, getattr(registry, name))
    from typing import Callable

    module.MetaRegisterHook = Callable[[str, str], None]
    module.MetaPluginNotFoundError = MetaPluginNotFoundError
    server.PluginKindMeta = PluginKindMeta
    server.read_meta_plugin_info = read_meta_plugin_info
    return registry
