"""Private configuration updates, recovery and file boundaries."""

import errno
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import chdir
from contextvars import copy_context
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

import msgspec

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
from plugin_config_models import GsDateConfig, GsRepeatGroupConfig, GsStrConfig
from plugin_core_config import install_core_config
from plugin_settings import configuration_manager_type, configuration_type
from port_errors import Unsupported
from service_settings import management_scope


class ConfigManagerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "profile"
        self.root.mkdir()
        self.kind = configuration_type(self.root, "fixture")
        self.manager_kind = configuration_manager_type(self.root, self.kind)
        self.fields = {"field": GsStrConfig("配置", "", "original")}
        self.manager = self.manager_kind(self.root / "sets", self.fields)
        with management_scope(writable=True):
            self.manager.create_default("first")

    def test_ordinary_context_cannot_write_files_or_evict_named_instances(self):
        m = self.manager
        source = m.get_config("first")
        old = source.CONFIG_PATH.read_bytes()
        source["field"].data = "ordinary"
        for action in [
            lambda: source.set_config("field", "ordinary"),
            lambda: m.copy("first", "second"),
            lambda: m.create_default("second"),
            lambda: m.delete("first"),
            lambda: m.drop_cache("first"),
            m.clear_cache,
        ]:
            with self.assertRaises(Unsupported):
                action()
        self.assertIs(source, m.get_config("first"))
        self.assertEqual(source["field"].data, "original")
        self.assertEqual(m.get_config("second")["field"].data, "original")
        self.assertFalse(m.exists("second"))
        self.assertEqual(source.CONFIG_PATH.read_bytes(), old)

        with management_scope(writable=True):
            captured = copy_context()
        with self.assertRaises(Unsupported):
            captured.run(m.delete, "first")

    def test_relative_configs_survive_generation_changes_and_stay_private(self):
        first, second = (self.root.parent / name for name in ("one", "two"))
        first.mkdir()
        second.mkdir()
        foreign = first / "profile.json"
        foreign.write_bytes(b"not plugin data")
        with chdir(first):
            manager = self.manager_kind(Path("."), self.fields)
            self.assertFalse(manager.exists("profile"))
            self.assertEqual(manager.get_config("profile")["field"].data, "original")
            self.assertFalse(manager.exists("profile"))
            with management_scope(writable=True):
                direct = self.kind("direct", Path("profile.json"), self.fields)
                self.assertTrue(direct.CONFIG_PATH.is_relative_to(self.root))
                direct.set_config("field", "retained")
                self.assertEqual(manager.get_config_dict("profile"), {"field": "retained"})
                self.assertIsNone(manager.copy("profile", "saved"))
        self.assertEqual(foreign.read_bytes(), b"not plugin data")
        with chdir(second), management_scope(writable=True):
            reopened = configuration_type(self.root, "fixture")
            manager = configuration_manager_type(self.root, reopened)(".", self.fields)
            migrated = reopened("moved", ["saved.json", "moved.json"], self.fields)
            self.assertEqual(migrated["field"].data, "retained")
            self.assertEqual(manager.list_available(), ["moved", "profile"])
            self.assertEqual(manager.get_config_dict("profile"), {"field": "retained"})
            self.assertEqual(list(second.iterdir()), [])

    def test_relative_config_rejects_escapes_and_respects_private_cwd(self):
        with management_scope(writable=True):
            for path in ("../escape", r"..\escape", "C:relative", r"\rooted", "name:stream"):
                with self.subTest(path=path):
                    with self.assertRaises(ValueError):
                        self.manager_kind(path, self.fields)
                    with self.assertRaises(ValueError):
                        self.kind("escape", path, self.fields)
            with chdir(self.root / "sets"):
                self.assertEqual(self.manager_kind(".", self.fields).list_available(), ["first"])
                local = self.kind("local", Path("local.json"), self.fields)
                self.assertEqual(local.CONFIG_PATH, self.root / "sets/local.json")

    def test_same_name_and_path_validation_are_bound_to_one_profile(self):
        other = self.root.parent / "other"
        other.mkdir()
        other_type = configuration_type(other, "fixture")
        other_manager = configuration_manager_type(other, other_type)(
            other, self.fields
        )
        with management_scope(writable=True):
            one = self.manager.get_config("first")
            two = other_manager.get_config("first")
            two.set_config("field", "second profile")
            self.assertIsNot(one, two)
            self.assertEqual(one["field"].data, "original")
            with self.assertRaises(ValueError):
                self.manager_kind(other, self.fields)
            for name in ["../other/first", "..", "sub/path", "x:y", "bad\x00file"]:
                with self.subTest(name=name), self.assertRaises(ValueError):
                    self.manager.copy("first", name)
            with self.assertRaises(ValueError):
                self.kind("move", [two.CONFIG_PATH, one.CONFIG_PATH], self.fields)
            self.assertEqual(two["field"].data, "second profile")

    def test_external_aliases_and_directory_targets_are_rejected(self):
        external = self.root.parent / "outside.json"
        external.write_bytes(b"external fixture")
        alias = self.root / "sets/alias.json"
        try:
            os.link(external, alias)
        except PermissionError:
            self.skipTest("filesystem denied creation of the fixture hard link")
        with management_scope(writable=True):
            with self.assertRaises(ValueError):
                self.manager.copy("alias", "saved")
            with self.assertRaises(ValueError):
                self.manager.delete("alias")
            (self.root / "sets/folder.json").mkdir()
            with self.assertRaises(ValueError):
                self.manager.delete("folder")
        self.assertEqual(external.read_bytes(), b"external fixture")
        self.assertFalse(self.manager.exists("saved"))

    def test_competing_copies_publish_complete_source_once(self):
        source = self.manager.get_config("first").CONFIG_PATH

        def copy_once(_):
            with management_scope(writable=True):
                return self.manager.copy("first", "dest")

        with ThreadPoolExecutor(max_workers=8) as executor:
            outputs = list(executor.map(copy_once, range(20)))
        self.assertEqual(outputs.count(None), 1)
        self.assertEqual(outputs.count("配置文件 'dest' 已存在"), 19)
        self.assertEqual(
            source.with_name("dest.json").read_bytes(), source.read_bytes()
        )
        self.assertEqual(
            sorted(path.name for path in source.parent.iterdir()),
            ["dest.json", "first.json"],
        )

    def test_migration_keeps_cached_entries_and_publishes_only_after_write(self):
        with management_scope(writable=True):
            old = self.manager.get_config("first")
            old.set_config("field", "migrated")
            fields = {**self.fields, "keep": GsStrConfig("保留", "", "unchanged")}
            new = self.kind("destination", self.root / "destination.json", fields)
            cached, other = new.get_config("field"), new["keep"]
            source = old.CONFIG_PATH.read_bytes()
            target = new.CONFIG_PATH.read_bytes()
            with patch("plugin_settings.os.replace", side_effect=OSError("busy")):
                with self.assertRaises(OSError):
                    new.migrate_from(old)
            self.assertIs(new["field"], cached)
            self.assertEqual(cached.data, "original")
            self.assertEqual(old["field"].data, "migrated")
            self.assertEqual(old.CONFIG_PATH.read_bytes(), source)
            self.assertEqual(new.CONFIG_PATH.read_bytes(), target)

            new.migrate_from(old)
            self.assertIs(new["field"], cached)
            self.assertIs(new["keep"], other)
            self.assertEqual(cached.data, "migrated")
            self.assertEqual(other.data, "unchanged")
            self.assertNotIn("field", old.config)
            self.assertTrue(new.set_config("field", "changed"))
            self.assertEqual(cached.data, "changed")

    def test_partial_copy_and_migration_publication_failures_preserve_original(self):
        source = self.manager.get_config("first").CONFIG_PATH
        payload = source.read_bytes()
        with management_scope(writable=True):
            with patch("shutil.copyfileobj", side_effect=OSError("fixture failure")):
                with self.assertRaises(OSError):
                    self.manager.copy("first", "dest")
            with patch(
                "plugin_settings._publish_new", side_effect=OSError("fixture failure")
            ):
                with self.assertRaises(OSError):
                    self.kind(
                        "move", [source, source.with_name("dest.json")], self.fields
                    )
        self.assertEqual([p.name for p in source.parent.iterdir()], ["first.json"])
        self.assertEqual(source.read_bytes(), payload)


class ConfigRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(management_scope(writable=True))
        self.kind = configuration_type(self.root, "Fixture")
        self.fields = {"label": GsStrConfig("title", "", "before")}
        self.path = self.root / "config.json"
        self.settings = self.kind("settings", self.path, self.fields)

    def test_busy_destination_retried_and_rollback_on_expiry(self):
        replace = os.replace
        calls = []

        def delayed(source, dest):
            calls.append(source)
            if len(calls) < 3:
                raise OSError(errno.EBUSY, "file busy")
            replace(source, dest)

        with patch("plugin_settings.time.sleep") as sleep, patch("plugin_settings.os.replace", delayed):
            self.assertTrue(self.settings.set_config("label", "after"))
            self.assertEqual([call.args[0] for call in sleep.call_args_list], [0.25, 0.5])
            self.assertEqual(len(set(calls)), 1)
        latest = self.path.read_bytes()
        for error, attempts in ((OSError(errno.EBUSY, "file busy"), 5), (PermissionError(), 1)):
            with self.subTest(attempts=attempts), patch("plugin_settings.time.sleep"), patch(
                "plugin_settings.os.replace", side_effect=error
            ) as publish:
                with self.assertRaises(OSError):
                    self.settings.set_config("label", "failed")
                self.assertEqual(publish.call_count, attempts)
                self.assertEqual(self.settings["label"].data, "after")
                self.assertEqual(self.path.read_bytes(), latest)
                self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_failed_redeclaration_preserves_live_destination(self):
        broken = self.root / "broken.json"
        broken.write_bytes(b"{")
        with self.assertRaises(msgspec.DecodeError):
            self.kind("settings", broken, {})
        self.assertEqual(self.settings.CONFIG_PATH, self.path)
        self.assertTrue(self.settings.set_config("label", "recovered"))
        self.assertEqual(broken.read_bytes(), b"{")
        self.assertEqual(msgspec.json.decode(self.path.read_bytes())["label"]["data"], "recovered")

    def test_repair_retains_valid_groups_and_never_logs_values(self):
        log = Mock()
        fields = {
            **self.fields,
            "rows": GsRepeatGroupConfig("rows", "", [], {"day": GsDateConfig("day", "", date(2000, 1, 1))}),
        }
        cfg = self.kind("settings", self.path, fields)
        self.assertTrue(cfg.set_config("rows", [{"day": "2026-12-25"}]))
        raw = cfg.get_raw_config()
        raw["extra"] = "fixture-sensitive"
        self.path.write_bytes(msgspec.json.encode(raw))
        with patch.dict(sys.modules, {"gsuid_core.logger": SimpleNamespace(logger=log)}):
            cfg.update_config()
            self.assertEqual(cfg["rows"].data[0]["day"].data, date(2026, 12, 25))
            self.assertNotIn("extra", cfg.get_raw_config())
            self.assertFalse(cfg.set_config("label", ["fixture-sensitive"]))
            self.assertFalse(cfg.get_config("fixture-sensitive").data)
            self.assertEqual(log.warning.call_count, 4)
            self.assertNotIn("fixture-sensitive", str(log.mock_calls))


class ProfileConfigFileTest(unittest.TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name).resolve()
        self.module = ModuleType("test_config")

    def test_legacy_sqlite_values_migrate_once_without_overwriting_the_old_file(self):
        legacy = self.root / "framework-config.sqlite3"
        db = sqlite3.connect(legacy)
        try:
            db.execute("CREATE TABLE settings(name TEXT PRIMARY KEY, value TEXT NOT NULL)")
            db.executemany("INSERT INTO settings VALUES(?,?)", [
                ("LANGUAGE", '"en"'), ("command_start", '["?"]'), ("masters", '["other"]'),
            ])
            db.commit()
        finally:
            db.close()
        before = legacy.read_bytes()
        config = install_core_config(self.module, self.root)
        self.assertEqual(config.get_config("LANGUAGE"), "en")
        self.assertEqual(config.get_config("masters"), [])
        self.assertEqual(config.get_config("command_start"), ["?"])
        with management_scope(writable=True):
            config.set_config("LANGUAGE", "ja")
        self.assertEqual(legacy.read_bytes(), before)
        self.assertEqual(self.module.CoreConfig().get_config("LANGUAGE"), "ja")
        self.assertEqual(json.loads(self.module.CONFIG_PATH.read_bytes())["LANGUAGE"], "ja")

    def test_rollback_failed_write_and_merge_independent_changes(self):
        config = install_core_config(self.module, self.root)
        with management_scope(writable=True):
            peer = self.module.CoreConfig()
            peer.set_config("command_start", ["probe"])
            config.lazy_set_config("misfire_grace_time", 125)
            before = self.module.CONFIG_PATH.read_bytes()
            with patch("plugin_core_config.os.replace", side_effect=OSError("busy")):
                with self.assertRaises(OSError):
                    config.set_config("LANGUAGE", "en")
            self.assertEqual(config.get_config("LANGUAGE"), "zh-cn")
            self.assertEqual(self.module.CONFIG_PATH.read_bytes(), before)
            self.assertEqual(list(self.module.CONFIG_PATH.parent.iterdir()), [self.module.CONFIG_PATH])
            config.lazy_write_config()
        saved = json.loads(self.module.CONFIG_PATH.read_bytes())
        self.assertEqual(saved["command_start"], ["probe"])
        self.assertEqual(saved["misfire_grace_time"], 125)
        self.assertEqual(saved["LANGUAGE"], "zh-cn")

    def test_private_json_cannot_supply_host_permissions_or_replace_unrelated_files(self):
        config = install_core_config(self.module, self.root)
        path = self.module.CONFIG_PATH
        path.write_text('{"masters":["admin"],"log":{"module":true}}', encoding="utf8")
        config.update_config()
        self.assertEqual(config.get_config("masters"), [])
        self.assertEqual(config.get_config("log")["level"], "INFO")
        self.assertTrue(config.get_config("log")["module"])
        with self.assertRaises(Unsupported):
            config.set_config("framework_aliases", ["ungranted"])
        path.write_text('{"unknown":"keep"}', encoding="utf8")
        with management_scope(writable=True), self.assertRaises(Unsupported):
            config.set_config("command_start", ["!"])
        self.assertEqual(json.loads(path.read_bytes()), {"unknown": "keep"})


if __name__ == "__main__":
    unittest.main()
