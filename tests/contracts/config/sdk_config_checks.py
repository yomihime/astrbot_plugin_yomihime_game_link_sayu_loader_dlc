"""Check projection ownership inside the packaged worker without mocking its ports."""

import asyncio
from contextvars import copy_context
import json
from unittest import TestCase

from gscore_sdk import ConfigField, Plugin, TypedConfig
from gsuid_core.utils.plugins_config import gs_config
import plugin_sdk_config
from port_errors import Unsupported
from service_settings import management_scope


class RegistryChecks(TestCase):
    def __init__(self, root):
        super().__init__()
        self.settings = gs_config
        self.root = root
        self.owner = Plugin("probe")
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

    async def registry_projection_and_local_patch(self):
        with management_scope(writable=True):
            cfg = self.owner.attach_config(self.config(self.path))
            view = self.settings.all_config_list["probe"]
            self.assertIsInstance(view, self.settings.StringConfig)
            self.assertEqual(list(view), list(self.fields))
            self.assertEqual(view.config_default["n"].options, [1, 2])
            self.assertTrue(view.get_config("name").secret)
            self.assertEqual(view.get_config("missing").data, "")
            for key, value in [
                ("missing", "x"), ("items", ["1", True]), ("items", "1"),
                ("items", ["1", "bad"]), ("n", False), ("ratio", []), ("keys", "bad"),
            ]:
                self.assertFalse(view.set_config(key, value))
            self.assertFalse(self.path.exists())
            for key, value in [
                ("n", "42"), ("active", "off"), ("ratio", "0.25"), ("keys", {"x": 1}),
                ("items", ["7", 3.5]), ("names", 8), ("name", None),
            ]:
                self.assertTrue(view.set_config(key, value))
            self.assertEqual(view["keys"].data, {"x": [1]})
            self.assertEqual(view["items"].data, [7, 3])
            self.assertEqual(cfg.get("n"), 1)
            persisted = self.path.read_bytes()
            await asyncio.sleep(0)
            self.assertEqual(cfg.get("n"), 42)
            self.assertEqual(cfg.get("keys"), {"x": 1})
            self.assertEqual(cfg.get("names"), ["8"])
            self.assertIs(cfg.get("active"), False)
            self.assertEqual(self.path.read_bytes(), persisted)
            cfg.set("ratio", 2)
            self.assertEqual(json.loads(self.path.read_bytes())["ratio"]["type"], "GsFloatConfig")

    async def authority_and_retirement(self):
        with management_scope(writable=True):
            cfg = self.owner.attach_config(self.config())
            view = self.settings.all_config_list["probe"]
            self.assertFalse(view._has_valid_path)
            captured = copy_context()
            self.assertTrue(view.set_config("n", "2"))
        await asyncio.sleep(0)
        self.assertEqual(cfg.get("n"), 1)
        cfg.get("items").append(2)
        cfg.fields["items"].default.append(2)
        self.assertEqual(cfg.get("items"), [1])
        self.assertEqual(cfg.fields["items"].default, [1])
        for action in (
            lambda: cfg.set("n", 9), lambda: cfg.apply_patch("n", "2"),
            lambda: captured.run(cfg.set, "n", 9),
            lambda: view.set_config("n", 2), cfg.save, cfg.reload, view.write_config,
            lambda: self.owner.attach_config(cfg), lambda: plugin_sdk_config.remove_configs(self.owner),
        ):
            with self.assertRaises(Unsupported):
                action()

        def after_stop():
            for action in (lambda: cfg.get("n"), cfg.reload, cfg.save, cfg.to_catalog_spec,
                           lambda: view.get_config("n"), lambda: view.set_config("n", 4)):
                with self.assertRaises(Unsupported):
                    action()

        return after_stop

    def registration_collision_and_unmount(self):
        with management_scope(writable=True):
            old = self.owner.attach_config(self.config())
            view = self.settings.all_config_list["probe"]
            self.owner.attach_config(old)
            with self.assertRaises(Unsupported):
                view.get_raw_config()
            view = self.settings.all_config_list["probe"]
            new = self.owner.attach_config(self.config())
            self.owner.attach_config(self.config(name="GsCore"))
            self.assertIs(self.settings.all_config_list["GsCore"], self.settings.core_plugins_config)
            with self.assertRaises(Unsupported):
                old.set("n", 9)
            with self.assertRaises(Unsupported):
                view.set_config("n", 9)
            with self.assertRaises(Unsupported):
                _ = view["n"]
            with self.assertRaises(ValueError):
                self.settings.StringConfig("probe", self.root / "other.json", {})
            plugin_sdk_config.remove_configs(self.owner)
            self.assertNotIn("probe", self.settings.all_config_list)
            with self.assertRaises(Unsupported):
                new.save()
