"""Exercise the real SDK after installing the worker's private configuration port."""

from contextvars import copy_context
import json
import os
from pathlib import Path
import sys
import tempfile
from types import ModuleType
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))

import plugin_sdk_config
from plugin_data_store import install_data_store
from plugin_settings import install_settings
from port_errors import Unsupported
from service_settings import management_scope


def package(name, directory=None):
    mod = sys.modules[name] = ModuleType(name)
    mod.__path__ = [str(directory)] if directory else []
    parent, _, attr = name.rpartition(".")
    if parent:
        setattr(sys.modules[parent], attr, mod)
    return mod


class SdkConfigTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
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
        self.fields = {
            "n": ConfigField("数量", "", 1, options=[1, 2]),
            "active": ConfigField("启用", "", True),
            "ratio": ConfigField("比例", "", 1.5),
            "name": ConfigField("名称", "", "", secret=True),
            "items": ConfigField("物品", "", [1]),
            "names": ConfigField("名称列表", "", []),
            "keys": ConfigField("字典", "", {}),
        }

    def config(self, path=None, name="probe"):
        return self.kind("probe", self.fields, path=path, config_name=name)

    def test_sdk_merge_reload_and_catalog(self):
        self.path.parent.mkdir()
        self.path.write_text('{"n":{"title":"n","data":"4"},"old":42}', encoding="utf8")
        with management_scope(writable=True):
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
        with management_scope(writable=True):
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
        with self.assertRaises(Unsupported):
            captured.run(cfg.set, "n", 9)
        self.life.retired = True
        with self.assertRaises(Unsupported):
            cfg.get("n")

    def test_private_paths(self):
        other = self.root.parent / "other.json"
        other.write_text("{}", encoding="utf8")
        with management_scope(writable=True):
            for path in [other, Path("../other.json"), self.root, Path("C:relative")]:
                with self.assertRaises(ValueError):
                    self.config(path)
            cfg = self.config(Path("relative.json"))
            cfg.set("n", 7)
            self.assertEqual(self.config(Path("relative.json")).get("n"), 7)
            self.assertTrue(cfg.path.is_relative_to(self.root))

    def test_hard_link_alias(self):
        other = self.root.parent / "other.json"
        other.write_text("{}", encoding="utf8")
        with management_scope(writable=True):
            alias = self.root / "alias.json"
            try:
                os.link(other, alias)
            except PermissionError:
                self.skipTest("cannot create hard link fixture")
            with self.assertRaises(ValueError):
                self.config(alias)
            self.assertEqual(other.read_bytes(), b"{}")


if __name__ == "__main__":
    unittest.main()
