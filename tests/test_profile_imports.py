from importlib import import_module
from pathlib import Path
import sys
import tempfile
from types import ModuleType
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
from plugin_meta import PackageLayout
from plugin_package_finder import ProfileImports
from port_errors import Unsupported


def package(name, directory=None):
    module = ModuleType(name)
    if directory is not None:
        module.__path__ = [str(directory)]
        sys.modules[name] = module
    return module


class ProfileImportTests(unittest.TestCase):
    def test_private_roots_are_atomic_and_retired_with_their_modules(self):
        source = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        layout = PackageLayout(source, "RootProbe")
        nested = layout.root / "extras"
        (nested / "inner").mkdir(parents=True)
        (nested / "name.py").write_text("VALUE = 7", encoding="utf8")
        (nested / "inner/__init__.py").write_text("from ..name import VALUE", encoding="utf8")
        finder = ProfileImports(package, layout)
        try:
            with self.assertRaises(Unsupported):
                finder.install_plugin_package_finder({"probe_extras": nested, "other": source.parent})
            self.assertIsNone(finder.find_spec("probe_extras"))
            with self.assertRaises(Unsupported):
                finder.install_plugin_package_finder({"gsuid_core": nested})
            finder.install_plugin_package_finder({"probe_extras": nested})
            module = import_module("probe_extras.inner")
            self.assertEqual(module.VALUE, 7)
        finally:
            finder.retire()
        self.assertFalse(any(name.startswith("probe_extras") for name in sys.modules))
        with self.assertRaises(Unsupported):
            finder.install_plugin_package_finder({"probe_extras": nested})

    def test_retire_absolute_namespace_imports_without_removing_shared_packages(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        shared = root / "other"
        (shared / "shared_probe").mkdir(parents=True)
        sys.path.append(str(shared))
        self.addCleanup(sys.path.remove, str(shared))
        for name in ("ProfileProbe", "ProfileProbe.helpers", "ProfileProbe.helpers.state", "shared_probe"):
            self.assertNotIn(name, sys.modules)
            self.addCleanup(sys.modules.pop, name, None)
        for generation in (1, 2):
            source = root / str(generation)
            layout = PackageLayout(source, "ProfileProbe")
            helpers = layout.root / "helpers"
            helpers.mkdir(parents=True)
            (helpers / "state.py").write_text(f"version = {generation}", encoding="utf8")
            (layout.root / "shared_probe").mkdir()
            finder = ProfileImports(package, layout)
            try:
                finder.add_path(source)
                finder.add_path(layout.root)
                state = import_module("ProfileProbe.helpers.state")
                self.assertEqual(state.version, generation)
                parent = sys.modules["ProfileProbe.helpers"]
                self.assertFalse(hasattr(parent, "old_state"))
                parent.old_state = state
                namespace = import_module("shared_probe")
            finally:
                finder.retire()
            self.assertNotIn("ProfileProbe", sys.modules)
            self.assertNotIn("ProfileProbe.helpers", sys.modules)
            self.assertNotIn("ProfileProbe.helpers.state", sys.modules)
            self.assertIs(sys.modules["shared_probe"], namespace)
            self.assertEqual(list(namespace.__path__), [str(shared / "shared_probe")])
