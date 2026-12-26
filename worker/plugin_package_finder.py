"""Resolve intermediate plugin packages and retire the generation's imports.

Package precedence follows gsuid_core.plugin_package_finder at c6d31c1b
(GPL-3.0, see licenses/gsuid_core-COPYING.txt).
"""

from importlib.machinery import ModuleSpec, NamespaceLoader, PathFinder
from importlib.util import spec_from_file_location
from pathlib import Path
import sys
from types import MappingProxyType, ModuleType

from port_errors import Unsupported


class ProfileImports:
    def __init__(self, package, layout):
        self.layout = layout
        self.source = layout.root.parent
        self.retired = False
        self.paths = []
        self._roots = {}
        self.previous = sys.modules.get("plugins")
        self.existing = set(sys.modules)
        self.namespace = package("plugins", self.source)
        self.namespace.__spec__ = ModuleSpec("plugins", None, is_package=True)
        self.namespace.__spec__.submodule_search_locations = self.namespace.__path__
        module = package("gsuid_core.plugin_package_finder")
        module._ROOTS = MappingProxyType(self._roots)
        module.install_plugin_package_finder = self.install_plugin_package_finder
        self.install_plugin_package_finder({"plugins": self.source})

    def install_plugin_package_finder(self, roots):
        if self.retired:
            raise Unsupported("package roots must belong to the active plugin profile")
        checked = {}
        for name, directory in roots.items():
            path = self.layout._checked(Path(directory).absolute())
            # The default root resolves only this profile's top-level package.
            # Additional namespaces must be inside its own source tree.
            if not (
                name == "plugins" and path == self.source
                or name.isidentifier() and not name.startswith("_")
                and name not in sys.stdlib_module_names and name != "gsuid_core"
                and path.is_relative_to(self.layout.root)
            ):
                raise Unsupported("package roots must belong to the active plugin profile")
            checked[name] = path
        self._roots.update(checked)
        if self not in sys.meta_path:
            sys.meta_path.insert(0, self)

    def add_path(self, path):
        value = str(path)
        if value not in sys.path:
            self.paths.append(value)
            sys.path.append(value)

    def find_spec(self, fullname, path=None, target=None):
        if self.retired:
            return None
        head, *parts = fullname.split(".")
        root = self._roots.get(head)
        if root is None or any(not s or "/" in s or "\\" in s or ":" in s for s in parts):
            return None
        if head == "plugins" and parts and parts[0] == self.layout.owner:
            root = self.source
        elif root == self.source and parts:
            return None
        if PathFinder.find_spec(fullname, path) is not None:
            return None
        directory = self.layout._checked(root.joinpath(*parts))
        if not directory.is_dir():
            return None
        init = self.layout._checked(directory / "__init__.py")
        if init.is_file():
            return spec_from_file_location(fullname, init, submodule_search_locations=[str(directory)])
        if self.layout._checked(directory.with_suffix(".py")).is_file():
            return None
        spec = ModuleSpec(fullname, None, is_package=True)
        spec.submodule_search_locations = [str(directory)]
        return spec

    def retire(self):
        if self.retired:
            return
        self.retired = True
        self._roots.clear()
        if self in sys.meta_path:
            sys.meta_path.remove(self)
        # A worker can also be reinstalled in-process. Only release modules
        # introduced by this generation and backed by this package's files.
        # Inspect namespace paths before removing parents or search paths:
        # Python computes them dynamically, including for absolute imports.
        root = self.layout.root
        remove = {}
        for name in set(sys.modules) - self.existing:
            module = sys.modules.get(name)
            if not isinstance(module, ModuleType):
                continue
            location = vars(module).get("__file__")
            if isinstance(location, str):
                file = Path(location).absolute()
                owned = file.is_relative_to(root) or file == root.with_suffix(".py")
            elif isinstance(vars(module).get("__loader__"), NamespaceLoader):
                try:
                    paths = tuple(vars(module)["__path__"])
                except KeyError:
                    # A plugin may have already detached the parent package.
                    continue
                owned = bool(paths) and all(Path(path).absolute().is_relative_to(root) for path in paths)
            else:
                owned = (name == "plugins." + self.layout.owner or
                         name.startswith("plugins." + self.layout.owner + "."))
            if owned:
                remove[name] = module
        for name, module in remove.items():
            if sys.modules.get(name) is module:
                del sys.modules[name]
        for added in self.paths:
            sys.path[:] = [entry for entry in sys.path if entry is not added]
        if sys.modules.get("plugins") is self.namespace:
            if self.previous is None:
                del sys.modules["plugins"]
            else:
                sys.modules["plugins"] = self.previous
