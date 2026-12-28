import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
from plugin_meta import MetaRegistry, PackageLayout  # noqa: E402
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

    def test_lookup_rebind_and_retirement_do_not_import_or_replace_foreign_modules(self):
        self.write("Example/__init__.py", "raise AssertionError('unexpected import')")
        sys.path.insert(0, str(self.source))
        self.addCleanup(sys.path.remove, str(self.source))
        registry = MetaRegistry("Example")
        self.addCleanup(registry.retire)
        self.assertIsNone(registry.import_api("Example"))
        calls = []
        provider = ModuleType("plugins.Example.api")

        def closing(key, name):
            calls.append((key, name))
            with self.assertRaises(Unsupported):
                registry.register_meta_plugin(key, provider, name)

        for _ in range(2):
            registry.add_meta_unregister_hook(closing)
        registry.register_meta_plugin("library", provider, "Example")
        with self.assertRaises(Unsupported):
            registry.register_meta_plugin("library", provider, "Foreign")
        with self.assertRaises(Unsupported):
            registry.register_meta_plugin("library", ModuleType("plugins.Foreign.api"), "Example")
        collision = ModuleType("occupied.api")
        sys.modules["occupied.api"] = collision
        self.addCleanup(sys.modules.pop, "occupied.api")
        with self.assertRaises(Unsupported):
            registry.register_meta_plugin("occupied", provider, "Example")
        self.assertIs(sys.modules["occupied.api"], collision)
        self.assertIs(registry.import_api("library"), provider)
        registry.retire()
        registry.retire()
        self.assertEqual(calls, [("library", "Example")])
        sys.modules["Example.api"] = ModuleType("plugins.Example.api")
        self.addCleanup(sys.modules.pop, "Example.api")
        self.assertIsNone(registry.import_api("Example"))

    def test_precedence_and_marker(self):
        single = self.write("Example.py")
        self.assertEqual(self.layout.resolve_plugin_path("Example"), single)
        self.assertEqual(self.layout.load_plugin("Example.py"), self.layout.load_plugin(single))
        self.assertEqual(
            self.layout.entrypoints(), [("plugins.Example", single, "single")]
        )
        self.assertFalse(self.layout.should_load_plugin(single, True))
        unsuffixed = self.write("Example", "not a Python entry")
        self.assertEqual(self.layout.resolve_plugin_path("Example"), single)
        self.assertEqual(self.layout.load_plugin("Example"), [("plugins.Example", single, "single")])
        self.assertEqual(self.layout.load_plugin("Example.py"), [("plugins.Example", single, "single")])
        unsuffixed.unlink()
        init = self.write("Example/__init__.py", "raise AssertionError('read only')")
        self.assertEqual(
            self.layout.entrypoints(), [("plugins.Example", init, "plugin")]
        )
        self.assertEqual(self.layout.resolve_plugin_path("Example"), self.root)
        self.assertTrue(self.layout.should_load_plugin(self.root, False))
        self.assertFalse(self.layout.should_load_plugin(self.root, True))
        self.write("Example/__meta_plugin__.py")
        self.assertTrue(self.layout.should_load_plugin(self.root, True))

    def test_empty_layout_does_not_shadow_single_file(self):
        self.write("Example/pyproject.toml")
        self.assertEqual(self.layout.resolve_plugin_path("Example"), self.root)
        single = self.write("Example.py")
        self.assertEqual(self.layout.resolve_plugin_path("Example"), single)
        self.write("Example/__nest__.py")
        self.write("Example/__init__.py")
        self.assertEqual(self.layout.resolve_plugin_path("Example"), single)
        self.write("Example/Example/sub/__init__.py")
        self.assertEqual(self.layout.resolve_plugin_path("Example"), self.root)
        self.assertEqual(self.layout.resolve_plugin_path("Example.py"), single)

    def test_source_images_belong_to_the_selected_file_or_development_directory(self):
        from plugin_public_http import PublishedImages

        url = "https://assets.example.invalid/public/single.png"
        other = "https://assets.example.invalid/public/other.png"
        self.write("Single-dev.py", f"IMAGE = {url!r}")
        self.write("Other.py", f"IMAGE = {other!r}")
        self.assertEqual(PublishedImages(self.source, "Single-dev").urls, {url})
        self.write("Single-dev/module.py", f"IMAGE = {other!r}")
        self.assertEqual(PublishedImages(self.source, "Single-dev").urls, {url})
        self.write("Single-dev/__init__.py")
        self.assertEqual(PublishedImages(self.source, "Single-dev").urls, {other})
        for name in ("../Single-dev", "Single-dev-dev", "_Private-dev"):
            with self.assertRaises(ValueError):
                PackageLayout(self.source, name)
            self.assertFalse(PublishedImages(self.source, name).urls)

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
