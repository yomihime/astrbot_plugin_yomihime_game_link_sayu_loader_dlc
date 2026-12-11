"""Infrastructure plugin facades in one YGL module generation."""

from dataclasses import dataclass
import importlib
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
        if plugin_name == single.name:
            return single if self._checked(single).is_file() else None
        if plugin_name != self.owner:
            return None
        if self._checked(self.root).exists():
            return self.root
        return single if self._checked(single).is_file() else None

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


class MetaRegistry:
    def __init__(self, owner):
        self.owner = owner
        self.sources = {}
        self.providers = {}
        self.aliases = {}

    def check_owner(self, name):
        if name != self.owner:
            raise Unsupported(
                "cannot manage infrastructure providers in another profile"
            )

    def register_meta_plugin(self, provides, module, plugin_name):
        self.check_owner(plugin_name)
        self.sources[provides] = module
        self.providers[plugin_name] = provides
        self.aliases[plugin_name + ".api"] = module
        parent = sys.modules.get(module.__name__.rpartition(".")[0])
        if parent is not None:
            self.aliases[plugin_name] = parent
        sys.modules.update(self.aliases)

    def unregister_meta_plugin(self, plugin_name):
        self.check_owner(plugin_name)
        for name, module in self.aliases.items():
            if sys.modules.get(name) is module:
                del sys.modules[name]
        self.aliases.clear()
        self.sources.pop(self.providers.pop(plugin_name, None), None)

    def require(self, provides):
        if provides not in self.sources:
            raise MetaPluginNotFoundError(provides)
        return self.sources[provides]

    def import_api(self, package):
        if package != self.owner:
            return None
        try:
            return importlib.import_module(package + ".api")
        except ImportError:
            return None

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
        "register_meta_plugin",
        "unregister_meta_plugin",
        "require",
        "import_api",
        "provides_of",
        "list_meta_plugins",
        "bind_meta_plugin_facade",
    ):
        setattr(module, name, getattr(registry, name))
    module.MetaPluginNotFoundError = MetaPluginNotFoundError
    server.PluginKindMeta = PluginKindMeta
    server.read_meta_plugin_info = read_meta_plugin_info
    return registry
