"""A persisted config belongs to one plugin profile, including during upgrades."""

import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import ModuleType
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
from plugin_core_config import install_core_config
from port_errors import Unsupported
from service_settings import management_scope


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
