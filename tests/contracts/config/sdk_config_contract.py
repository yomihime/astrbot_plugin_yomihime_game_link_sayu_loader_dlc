"""Shared offline SDK settings probe. Run inside each isolated backend's startup scope."""

import asyncio
import json
import sys
from contextvars import copy_context
from pathlib import Path
from unittest import TestCase

from contracts.support.native_contract import offline

PLUGIN = "SdkConfigProbe"


def probe_fields(ConfigField):
    """Fresh mutable defaults for the unit fixture and paired SDK registry."""
    return {
        "n": ConfigField("数量", "", 1, options=[1, 2]),
        "active": ConfigField("启用", "", True),
        "ratio": ConfigField("比例", "", 1.5),
        "name": ConfigField("名称", "", "", secret=True),
        "items": ConfigField("物品", "", [1]),
        "names": ConfigField("名称列表", "", []),
        "keys": ConfigField("字典", "", {}),
    }


class RegistryChecks(TestCase):
    def __init__(self, root):
        from gscore_sdk import ConfigField, Plugin, TypedConfig
        from gsuid_core.utils.plugins_config import gs_config

        super().__init__()
        self.settings = gs_config
        self.root = root
        self.owner = Plugin("probe")
        self.kind = TypedConfig
        self.path = gs_config.RES / "probe" / "settings.json"
        self.fields = probe_fields(ConfigField)

    def config(self, path=None, name="probe"):
        return self.kind("probe", self.fields, path=path, config_name=name)

    async def registry_projection_and_local_patch(self):
        from service_settings import management_scope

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
        import plugin_sdk_config
        from port_errors import Unsupported
        from service_settings import management_scope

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
        import plugin_sdk_config
        from port_errors import Unsupported
        from service_settings import management_scope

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


async def probe():
    import msgspec
    from gscore_sdk import ConfigField, Plugin, TypedConfig
    from gsuid_core.data_store import get_res_path
    from gsuid_core.utils.plugins_config.gs_config import StringConfig, all_config_list

    plugin = Plugin(PLUGIN)
    path = get_res_path(plugin.name) / "settings.json"
    path.write_text('{"count":{"title":"old","data":"2"},"orphan":23}', encoding="utf8")
    fields = {
        "count": ConfigField("数量", "", 1, options=[1, 2]),
        "enabled": ConfigField("开关", "", True),
        "ratio": ConfigField("比例", "", 0.5),
        "text": ConfigField("文本", "", "a", secret=True, options=["a", "b"]),
        "items": ConfigField("编号", "", [1]),
        "names": ConfigField("名称", "", []),
        "pairs": ConfigField("键值", "", {}),
    }
    cfg = TypedConfig(plugin.name, fields, path=path, config_name="SdkSettings")

    def values():
        return {key: cfg.get(key) for key in fields}

    assert cfg.get("count") == 2
    cfg.apply_patch("count", '"42"')
    cfg.apply_patch("enabled", '"false"')
    cfg.apply_patch("items", '["2", "bad", false, 7.5]')
    cfg.apply_patch("names", "[2, true]")
    cfg.apply_patch("count", "{")
    cfg.apply_patch("missing", "0")
    cfg.set("pairs", {"x": 3})
    assert cfg.get("count") == 42 and cfg.get("enabled") is False
    merged = json.loads(path.read_bytes())
    assert merged["orphan"] == 23 and merged["count"]["title"] == "old"
    assert plugin.attach_config(cfg) is cfg
    proxy = all_config_list[cfg.config_name]
    from gsuid_core.runtime_bridge.web_proxy import RemoteStringConfigProxy

    assert isinstance(proxy, RemoteStringConfigProxy)
    assert isinstance(proxy, StringConfig)
    initial = proxy.get_raw_config()
    attempts = [
        ("missing", 9), ("count", False), ("count", "3"), ("enabled", "on"),
        ("ratio", "1.75"), ("text", None), ("items", ["2", True]), ("items", "7"),
        ("items", [1, "5"]), ("names", 9), ("pairs", "bad"), ("pairs", {"k": 7}),
    ]
    accepted = [proxy.set_config(k, v) for k, v in attempts]
    before = values()
    await asyncio.sleep(0)
    after = values()
    assert before["count"] == 42 and after["count"] == 3
    tagged = json.loads(path.read_bytes())
    cfg.set("count", "6")
    saved = json.loads(path.read_bytes())
    cfg.reload()
    plugin.attach_config(TypedConfig(plugin.name, fields, config_name="GsCoreReserved"))
    assert "GsCoreReserved" not in all_config_list
    groups = plugin.build_catalog().config_groups
    return {
        "merge": merged,
        "initial": initial,
        "keys": list(proxy),
        "unknown": msgspec.to_builtins(proxy.get_config("unknown")),
        "accepted": accepted,
        "before": before,
        "after": after,
        "tagged": tagged,
        "saved": saved,
        "reloaded": values(),
        "groups": {g.config_name: msgspec.to_builtins(g.fields) for g in groups},
    }


async def exercise(side, worker):
    sys.addaudithook(offline)
    root = Path.cwd()
    if side == "native":
        sys.path.insert(0, str(root))
        return await probe()

    sys.path.insert(0, str(worker))
    import sayu_compat
    from plugin_runtime import PluginRuntime
    from service_settings import management_scope

    data = root / "data"
    sayu_compat.install(PLUGIN, "", data, source_root=root, runtime_mode="package")
    runtime = PluginRuntime(data)
    try:
        with management_scope(writable=True):
            runtime.install(root, PLUGIN)
            result = await probe()

            checks = RegistryChecks(data)
        await checks.registry_projection_and_local_patch()
        checks.registration_collision_and_unmount()
        after_stop = await checks.authority_and_retirement()
    finally:
        await runtime.stop()
    after_stop()
    return result
