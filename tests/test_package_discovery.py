import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
from plugin_meta import PackageLayout  # noqa: E402
from port_errors import Unsupported  # noqa: E402


class PackageDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.source = Path(self.temp.name).resolve()
        self.root = self.source / "Example"
        self.layout = PackageLayout(self.source, "Example")

    def write(self, name, text=""):
        target = self.source / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf8")
        return target

    def test_precedence_and_marker(self):
        single = self.write("Example.py")
        self.assertEqual(self.layout.resolve_plugin_path("Example"), single)
        self.assertEqual(
            self.layout.entrypoints(), [("plugins.Example", single, "single")]
        )
        self.assertFalse(self.layout.should_load_plugin(single, True))
        init = self.write("Example/__init__.py", "raise AssertionError('read only')")
        self.assertEqual(
            self.layout.entrypoints(), [("plugins.Example", init, "plugin")]
        )
        self.assertEqual(self.layout.resolve_plugin_path("Example"), self.root)
        self.assertTrue(self.layout.should_load_plugin(self.root, False))
        self.assertFalse(self.layout.should_load_plugin(self.root, True))
        self.write("Example/__meta_plugin__.py")
        self.assertTrue(self.layout.should_load_plugin(self.root, True))

    def test_nested_and_full_entry_names_without_imports(self):
        self.write(
            "Example/Example/sub/__init__.py", "raise AssertionError('read only')"
        )
        inner = self.write("Example/Example/__init__.py")
        nested = self.layout.entrypoints()
        self.assertEqual(
            nested,
            [
                ("plugins.Example.Example", inner, "plugin"),
                (
                    "plugins.Example.Example.sub",
                    inner.parent / "sub/__init__.py",
                    "module",
                ),
            ],
        )
        self.write("Example/__full__.py")
        full = self.layout.entrypoints()
        self.assertEqual(full, [("plugins.Example.Example", inner, "module")])
        local_paths = list(sys.path)
        self.assertEqual(self.layout.load_dir_plugins(self.root, "plugins"), full)
        self.assertEqual(sys.path, local_paths)

    def test_other_owners_do_not_resolve(self):
        other = self.write("Other/__init__.py").parent
        self.assertIsNone(self.layout.resolve_plugin_path("Other"))
        self.assertIsNone(self.layout.resolve_plugin_path("../Other"))
        with self.assertRaises(Unsupported):
            self.layout.should_load_plugin(other, True)
        with self.assertRaises(Unsupported):
            self.layout.load_dir_plugins(other, "plugins")
        with self.assertRaises(Unsupported):
            self.layout.load_dir_plugins(self.root, "buildin_plugins")
        with self.assertRaises(ValueError):
            PackageLayout(self.source, "../Other")
