"""Private configuration file replacement, reload and tagged type recovery."""

from datetime import date
import errno
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import msgspec

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
from plugin_config_models import GsDateConfig, GsRepeatGroupConfig, GsStrConfig  # noqa: E402
from plugin_settings import configuration_type  # noqa: E402
from service_settings import management_scope  # noqa: E402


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
