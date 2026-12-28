"""Shared offline SDK settings probe. Run inside each isolated backend's startup scope."""

import asyncio
import json
from pathlib import Path
import sys

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.native_contract import offline  # noqa: E402
from contracts.support.paired_worker import compare  # noqa: E402

PLUGIN = "SdkConfigProbe"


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
            from contracts.config.sdk_config_checks import RegistryChecks

            checks = RegistryChecks(data)
        await checks.registry_projection_and_local_patch()
        checks.registration_collision_and_unmount()
        after_stop = await checks.authority_and_retirement()
    finally:
        await runtime.stop()
    after_stop()
    return result


if __name__ == "__main__":
    compare(__file__, exercise, __doc__)
