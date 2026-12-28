"""Discovery, module resolution and comparison of expanded package routes."""

import json
import sys
import tempfile
import unittest
from importlib import import_module
from pathlib import Path
from types import ModuleType, SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "worker")]
from contracts.inventory.audit_package_init import (
    active_registrations,
    registration_audit,
    route_manifest,
)
from contracts.plugins.native_package_contract import (
    MANIFEST_BLOBS,
    REFERENCE_COMMIT,
    compare_receipts,
)
from plugin_meta import MetaRegistry, PackageLayout
from plugin_package_finder import ProfileImports
from port_errors import Unsupported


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


def handler():
    raise AssertionError("a route comparison must not run the handler")


class PackageRouteComparisonTests(unittest.TestCase):
    def setUp(self):
        game = SimpleNamespace(name="sample", pm=6, area="ALL", priority=1)
        account = SimpleNamespace(name="private", pm=1, area="DIRECT", priority=2)

        def route(service, prefix):
            return SimpleNamespace(
                sv=service, func=handler, type="fullmatch", keyword="read",
                prefix=prefix, block=True, to_me=False, aside=True,
            )

        routes = [route(game, "a"), route(game, "b")]
        self.compat = SimpleNamespace(_routes=routes, _account_routes=[route(account, "")])
        common = dict(snapshot_sha256="snapshot", requirements_sha256="requirements", machine="AMD64")
        self.native = dict(
            reference=REFERENCE_COMMIT,
            source_verification=dict(verified_blobs=MANIFEST_BLOBS, manifest_blobs=MANIFEST_BLOBS),
            **common, process_result=0, stages=[], entries=[dict(name="game", imported=True)],
            native_registered=dict(services_with_routes=1, handlers=1, expanded_triggers=2),
            package_manifest=route_manifest((game, r) for r in reversed(routes)),
        )
        self.loader = dict(
            **common, worker_sha256="worker", status="imported", modules={"game": None},
            registered=dict(services=2, handlers=1, triggers=3),
            **registration_audit(self.compat),
        )

    def test_active_routes_are_snapshotted_before_shutdown(self):
        self.compat.registration_counts = lambda: dict(self.loader["registered"])
        hooks = [handler]
        runtime = SimpleNamespace(
            before_hooks=[], start_hooks=hooks, shutdown_hooks=[],
            scheduler=SimpleNamespace(get_jobs=lambda: hooks),
        )
        observed = active_registrations(self.compat, runtime)
        hooks.clear()
        self.compat._routes.clear()
        self.compat._account_routes.clear()
        self.assertEqual(observed["package_manifest"], self.native["package_manifest"])
        self.assertEqual(observed["package_routes"]["triggers"], 2)
        self.assertEqual(observed["account_routes"]["triggers"], 1)
        self.assertEqual(observed["lifecycle_registrations"]["jobs"], 1)
        self.assertEqual(observed["lifecycle_registrations"]["start"], 1)

    def compare(self):
        with tempfile.TemporaryDirectory() as tmp:
            left, right = Path(tmp) / "first", Path(tmp) / "second"
            left.write_text(json.dumps({"plugin": self.native}), encoding="utf8")
            right.write_text(json.dumps({"plugin": self.loader}), encoding="utf8")
            return compare_receipts(left, right)["plugin"]

    def test_prefixes_and_private_services_are_counted_separately(self):
        result = self.compare()
        self.assertEqual(result["native_routes"], result["loader_routes"])
        self.assertEqual(result["loader_account_routes"]["triggers"], 1)
        self.assertTrue(result["same_package_manifest"])

    def test_same_totals_do_not_hide_a_changed_permission_or_duplicate(self):
        rows = self.loader["package_manifest"]
        rows[0]["permission"] = 1
        self.assertFalse(self.compare()["same_package_manifest"])
        rows[0] = rows[1].copy()
        self.assertFalse(self.compare()["same_package_manifest"])

    def test_inconsistent_total_rejected(self):
        self.loader["registered"]["triggers"] -= 1
        with self.assertRaisesRegex(ValueError, "inconsistent trigger counts"):
            self.compare()

    def test_same_import_failure_is_not_a_successful_import(self):
        error = dict(name="game", type="ImportError", detail="missing export")
        self.native["entries"][0].update(imported=False, errors=[error])
        self.loader.update(modules={"game": "failed"}, import_errors=[error])
        report = self.compare()
        self.assertTrue(report["same_import_outcomes"])
        self.assertFalse(report["all_modules_imported"])

    def test_platform_specific_resource_roots_require_matching_architecture(self):
        for native, loader in (("", ""), ("AMD64", "ARM64"), ("AMD64", None)):
            with self.subTest(native=native, loader=loader):
                self.native["machine"] = native
                self.loader["machine"] = loader
                with self.assertRaisesRegex(ValueError, "architecture"):
                    self.compare()

    def test_stale_or_partial_native_comparison_rejected(self):
        self.native["reference"] = "older"
        with self.assertRaisesRegex(ValueError, "native revision"):
            self.compare()
        self.native["reference"] = REFERENCE_COMMIT
        self.native["source_verification"]["verified_blobs"] -= 1
        with self.assertRaisesRegex(ValueError, "verification"):
            self.compare()

    def test_no_manifest_cannot_establish_parity(self):
        del self.native["package_manifest"]
        with self.assertRaisesRegex(ValueError, "re-record"):
            self.compare()
