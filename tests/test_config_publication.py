"""Private SDK settings and the isolated guards for configuration publication."""

import ctypes
import errno
import json
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from contextvars import copy_context
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock, patch


WORKER = Path(__file__).resolve().parents[1] / "worker"


def exercise_guard(directory, case):
    sys.path.insert(0, str(WORKER))
    import worker_storage as storage

    generation, profile = directory / "generation", directory / "profile"
    generation.mkdir()
    profile.mkdir()
    worker = generation / "worker.pyz"
    worker.write_bytes(b"read only")
    outside = directory / "outside"
    outside.write_bytes(b"private")
    storage.install_write_guard(generation, profile)
    if case == "storage":
        exercise_storage(directory, generation, profile, worker, outside)
    else:
        exercise_publication(directory, generation, profile, worker, outside, storage)


def exercise_publication(directory, generation, profile, worker, outside, storage):
    def rejected(action, error=PermissionError):
        try:
            action()
        except error:
            return
        raise AssertionError("write guard accepted an unauthorized operation")

    source = profile / "source"
    source.write_bytes(b"unchanged")
    rejected(lambda: os.link(source, profile / "alias"))
    rejected(lambda: os.link(outside, profile / "foreign-alias"))
    rejected(lambda: storage.publish_new_config(outside, directory / "new"))
    rejected(lambda: storage.publish_new_config(worker, generation / "mutated"))
    rejected(lambda: storage.publish_new_config(source, directory / "escaped"), ValueError)
    destination = profile / "competing.json"
    files = [profile / str(n) for n in range(24)]
    for n, path in enumerate(files):
        path.write_bytes(bytes([n]) * 32768)
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(
            pool.map(lambda p: storage.publish_new_config(p, destination), files)
        )
    assert results.count(True) == 1 and results.count(False) == 23
    winner = results.index(True)
    assert destination.read_bytes() == bytes([winner]) * 32768
    assert not files[winner].exists()
    assert all(p.exists() == (i != winner) for i, p in enumerate(files))
    assert source.read_bytes() == b"unchanged" and outside.read_bytes() == b"private"

    from plugin_config_models import GsStrConfig
    from plugin_settings import configuration_manager_type, configuration_type
    from service_settings import management_scope

    settings = configuration_type(profile, "probe")
    manager = configuration_manager_type(profile, settings)
    defaults = {"field": GsStrConfig("field", "", "original")}
    configs = manager(profile / "sets", defaults)
    with management_scope(writable=True):
        assert configs.create_default("first")
        assert configs.copy("first", "copy") is None
        duplicate = configs.get_config("copy")
        duplicate.set_config("field", "kept")
        assert configs.copy("first", "copy") == "配置文件 'copy' 已存在"
        old = duplicate.CONFIG_PATH
        new = profile / "new.json"
        moved = settings("migration", [old, new], defaults)
        assert moved["field"].data == "kept" and not old.exists()

    # Exercise the actual POSIX dispatch code on any interpreter. Replace only the
    # libc entry point, leaving sys.audit and the installed storage guard active.
    for platform, symbol, args in [
        (
            "linux",
            "renameat2",
            (-100, os.fsencode(source), -100, os.fsencode(destination), 1),
        ),
        ("darwin", "renamex_np", (os.fsencode(source), os.fsencode(destination), 4)),
    ]:
        library = Mock(spec=[symbol])
        exclusive = getattr(library, symbol)
        exclusive.return_value = -1
        with (
            patch.object(sys, "platform", platform),
            patch.object(ctypes, "CDLL", return_value=library),
        ):
            with patch.object(ctypes, "get_errno", return_value=errno.EEXIST):
                assert not storage._publish_posix(source, destination)
            exclusive.assert_called_once_with(*args)
            assert len(exclusive.argtypes) == len(args)
            rejected(lambda: storage._publish_posix(outside, directory / "new"))
            exclusive.assert_called_once()
            with patch.object(ctypes, "get_errno", return_value=errno.ENOTSUP):
                try:
                    storage._publish_posix(source, destination)
                except OSError as exc:
                    assert exc.errno == errno.ENOTSUP
                else:
                    raise AssertionError("unsupported filesystem silently overwritten")
        with (
            patch.object(sys, "platform", platform),
            patch.object(ctypes, "CDLL", return_value=object()),
        ):
            try:
                storage._publish_posix(source, destination)
            except OSError as exc:
                assert exc.errno == errno.ENOSYS
            else:
                raise AssertionError("missing native symbol silently accepted")
    assert destination.read_bytes() == bytes([winner]) * 32768
    print(
        json.dumps(
            {
                "native_platform": sys.platform,
                "python": sys.version.split()[0],
                "winners": 1,
                "collisions": 23,
                "guard": "active",
                "public_config_copy_and_migration": True,
                "simulated_abi": ["linux", "darwin"],
            }
        )
    )


def exercise_storage(root, generation, profile, installed, external):
    import sqlite3

    for action in (
        lambda: external.write_bytes(b"new"),
        lambda: installed.write_bytes(b"new"),
        lambda: sqlite3.connect((root / "shared.db").as_uri(), uri=True),
    ):
        try:
            action()
        except PermissionError:
            continue
        raise AssertionError("mutation outside private storage succeeded")
    assert external.read_bytes() == b"private" and installed.read_bytes() == b"read only"
    assert not (root / "shared.db").exists()
    db = profile / "private.db"
    with closing(sqlite3.connect(db.as_uri(), uri=True)) as connection, connection:
        connection.execute("CREATE TABLE observations (value TEXT)")
        connection.execute("INSERT INTO observations VALUES ('persisted')")
    with closing(sqlite3.connect(db)) as connection:
        assert connection.execute("SELECT value FROM observations").fetchone() == ("persisted",)
    scratch = generation / "copy"
    scratch.mkdir()
    scratch.rmdir()


class WriteGuardTests(unittest.TestCase):
    def test_private_storage_guards_in_fresh_interpreter(self):
        for case in ("publication", "storage"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory:
                subprocess.run(
                    [sys.executable, "-IB", __file__, case, directory], check=True, cwd=directory
                )


def package(name, directory=None):
    mod = sys.modules[name] = ModuleType(name)
    mod.__path__ = [str(directory)] if directory else []
    parent, _, attr = name.rpartition(".")
    if parent:
        setattr(sys.modules[parent], attr, mod)
    return mod


class SdkConfigTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.object(sys, "path", [str(WORKER), *sys.path]))
        import plugin_sdk_config
        from plugin_data_store import install_data_store
        from plugin_settings import install_settings
        from port_errors import Unsupported
        from service_settings import management_scope

        self.scope = management_scope
        self.unsupported = Unsupported
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / "data"
        self.enterContext(patch.dict(sys.modules))
        for name in list(sys.modules):
            if name.split(".")[0] in {"gsuid_core", "gscore_sdk"}:
                del sys.modules[name]
        package("gsuid_core")
        package("gsuid_core.utils")
        self.life = package("gsuid_core.app_life")
        self.life.retired = False
        package("gsuid_core.i18n").t = str
        package("gsuid_core.logger").logger = None
        install_data_store(package("gsuid_core.data_store"), self.root)
        install_settings(package, self.root, "probe")
        self.addAsyncCleanup(plugin_sdk_config.install(self.root, "probe"))

        from gsuid_core.utils.plugins_config import gs_config
        from gscore_sdk import ConfigField, TypedConfig, config, plugin

        self.assertIs(TypedConfig, config.TypedConfig)
        self.assertIs(TypedConfig, plugin.TypedConfig)
        self.settings = gs_config
        self.kind = TypedConfig
        self.path = gs_config.RES / "probe" / "settings.json"
        with patch.object(sys, "path", [str(WORKER.parent / "tests"), *sys.path]):
            from contracts.config.sdk_config_contract import probe_fields

        self.fields = probe_fields(ConfigField)

    def config(self, path=None, name="probe"):
        return self.kind("probe", self.fields, path=path, config_name=name)

    def test_sdk_merge_reload_and_catalog(self):
        self.path.parent.mkdir()
        self.path.write_text('{"n":{"title":"n","data":"4"},"old":42}', encoding="utf8")
        with self.scope(writable=True):
            cfg = self.config(self.path)
            self.assertEqual(cfg.get("n"), 4)
            cfg.apply_patch("n", '"42"')
            cfg.apply_patch("active", '"false"')
            cfg.apply_patch("unknown", "2")
            cfg.apply_patch("n", "{")
            cfg.set("items", ["7", False, "bad", 3.5], persist=False)
            self.assertEqual(json.loads(self.path.read_bytes())["n"]["data"], "4")
            cfg.set("names", [True, 2])
            data = json.loads(self.path.read_bytes())
            self.assertEqual(data["n"], {"title": "n", "data": 42})
            self.assertEqual(data["old"], 42)
            self.assertIs(data["active"], False)
            self.assertEqual(data["items"], [7, 3])
            self.assertEqual(data["names"], ["True", "2"])
            cfg.set("n", True, persist=False)
            self.assertEqual(cfg.get("n"), 1)
            cfg.reload()
            self.assertEqual(cfg.get("n"), 42)
            with self.assertRaises(KeyError):
                cfg.set("invalid", 1)
            spec = cfg.to_catalog_spec()
            self.assertEqual(spec.fields[4].field_type, "GsList")
            self.assertTrue(spec.fields[3].secret)
            self.assertNotIn("gsuid_core.runtime_bridge.web_proxy", sys.modules)

    def test_fields_do_not_escape_writable_scope(self):
        with self.scope(writable=True):
            cfg = self.config()
            captured = copy_context()
            values = cfg.get("items")
            fields = cfg.fields
            values.append(3)
            fields["items"].default.append(4)
        values.append(5)
        fields["items"].default.clear()
        cfg.get("items").append(2)
        cfg.fields["items"].default.append(2)
        self.assertEqual(cfg.get("items"), [1, 3])
        self.assertEqual(cfg.fields["items"].default, [1, 4])
        with self.assertRaises(self.unsupported):
            captured.run(cfg.set, "n", 9)
        self.life.retired = True
        with self.assertRaises(self.unsupported):
            cfg.get("n")

    def outside_config(self):
        other = self.root.parent / "other.json"
        other.write_text("{}", encoding="utf8")
        self.enterContext(self.scope(writable=True))
        return other

    def test_private_paths(self):
        other = self.outside_config()
        for path in [other, Path("../other.json"), self.root, Path("C:relative")]:
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.config(path)
        cfg = self.config(Path("relative.json"))
        cfg.set("n", 7)
        self.assertEqual(self.config(Path("relative.json")).get("n"), 7)
        self.assertTrue(cfg.path.is_relative_to(self.root))

    def test_hard_link_alias(self):
        other = self.outside_config()
        alias = self.root / "alias.json"
        try:
            os.link(other, alias)
        except PermissionError:
            self.skipTest("cannot create hard link fixture")
        with self.assertRaises(ValueError):
            self.config(alias)
        self.assertEqual(other.read_bytes(), b"{}")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] in ("publication", "storage"):
        exercise_guard(Path(sys.argv[2]), sys.argv[1])
    else:
        unittest.main()
