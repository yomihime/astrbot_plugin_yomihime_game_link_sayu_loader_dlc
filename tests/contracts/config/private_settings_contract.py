"""Compare local rendering settings and the effective plugin and service switches."""

from inspect import signature
from pathlib import Path
import sys
from unittest import TestCase
from unittest.mock import patch

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.native_contract import offline  # noqa: E402
from contracts.support.paired_worker import compare  # noqa: E402

OWNER = "SdkProbe"
GROUPS = ("发送图片", "图片生成", "按钮和MD配置")


def probes(script="tests/contracts/config/private_settings_contract.py"):
    return (("webconsole.plugins_api", script, (
        "get_framework_config_list get_framework_config_detail update_framework_config "
        "update_framework_config_item update_plugin_config update_plugin_config_item "
        "update_plugin_service_config update_plugin_service_field update_sv_config update_sv_field"
    )),)


async def observe(api):
    from gsuid_core.config import PluginConfigStore, plugin_config_store
    from gsuid_core.sv import SV
    from gsuid_core.utils.plugins_config import gs_config as settings
    from gsuid_core.webconsole.plugin_prefs import get_plugin_prefs

    for name in probes()[0][2].split():
        dependency = signature(getattr(api, name)).parameters["_user"].default.dependency
        expected = {"get_framework_config_list": api.require_auth,
                    "get_framework_config_detail": api.require_admin_header}.get(name, api.require_admin)
        assert dependency is expected
    listings = [await api.get_framework_config_list(None, prefix) for prefix in
                ("GsCore发送", "GsCore图片生", "GsCore按钮", "Absent")]
    assert [len(row["data"]) for row in listings] == [1, 1, 1, 0]
    before = [await api.get_framework_config_detail(None, key) for key in GROUPS]
    assert all(row["status"] == 0 for row in before)
    edits = [
        await api.update_framework_config_item(None, "GsCore图片生成", "PicQuality", 78),
        await api.update_framework_config(None, "发送图片", {"onebot": "link_local", "unknown": "skip"}),
        await api.update_framework_config(None, "GsCore按钮和MD配置", {
            "ButtonRow": 4, "SendMDPlatform": ["telegram", "discord"], "ForceSendMD": True,
        }),
    ]
    assert all(row["status"] == 0 for row in edits)
    errors = [
        await api.get_framework_config_detail(None, "NotRegistered"),
        await api.update_framework_config(None, "NotRegistered", {}),
        await api.update_framework_config(None, "图片生成", {"missing": 0}),
        await api.update_framework_config_item(None, "图片生成", "missing", 75),
        await api.update_framework_config_item(None, "图片生成", "PicQuality", "invalid"),
    ]
    assert all(row["status"] == 1 for row in errors)
    for obj in (settings.pic_gen_config, settings.send_pic_config, settings.bm_config):
        obj.update_config()
    after = [await api.get_framework_config_detail(None, "GsCore" + key) for key in GROUPS]
    assert after[0]["data"]["config"]["onebot"]["value"] == "link_local"
    assert after[1]["data"]["config"]["PicQuality"]["value"] == 78
    assert after[2]["data"]["config"]["ButtonRow"]["value"] == 4

    service = SV("menu", plugin_name=OWNER, pm=2, white_list=["room"])
    plugin = service.plugins
    local = settings.StringConfig("Owned", settings.RES / "owned.json", {
        "PicQuality": settings.GsIntConfig("Sample", "", 40),
    })
    edits.append(await api.update_plugin_config_item(None, OWNER, "Owned", "PicQuality", 41))
    assert edits[-1]["status"] == 0 and local.get_config("PicQuality").data == 41
    edits.append(await api.update_plugin_config(None, OWNER, {"config_groups": [
        {"config_name": "Owned", "config": {"PicQuality": 43}},
    ]}))
    local.update_config()
    assert edits[-1]["status"] == 0 and local.get_config("PicQuality").data == 43
    assert settings.pic_gen_config.get_config("PicQuality").data == 78
    results = [await api.update_plugin_service_field(None, OWNER, "enabled", False)]
    assert not plugin.enabled and not plugin_config_store.get(OWNER)["enabled"]
    results.append(await api.update_sv_config(None, OWNER, "menu", {"enabled": False, "priority": "4"}))
    assert not service.enabled and service.priority == 4 and not plugin.enabled
    disabled = PluginConfigStore().get(OWNER)
    assert not disabled["enabled"] and not disabled["sv"]["menu"]["enabled"]
    results.append(await api.update_plugin_service_config(None, OWNER, {"enabled": True}))
    assert plugin.enabled and not service.enabled
    results.append(await api.update_sv_field(None, OWNER, "menu", "enabled", True))
    assert plugin_config_store.get(OWNER)["sv"]["menu"]["enabled"] and service.enabled
    restored = PluginConfigStore().get(OWNER)
    assert restored["enabled"] and restored["sv"]["menu"]["enabled"] and restored["sv"]["menu"]["priority"] == 4
    assert service.pm == 2 and service.white_list == ["room"]
    assert all(row["status"] == 0 for row in results)
    prefs = await get_plugin_prefs()
    assert prefs["last_edited_plugin"] == OWNER
    return dict(listings=listings, before=before, edits=edits, after=after, errors=errors, results=results, prefs=prefs)


async def restrictions(api):
    from gsuid_core.sv import SL, SV
    from gsuid_core.utils.plugins_config import gs_config as settings
    from port_errors import Unsupported
    from service_settings import management_scope

    denied = TestCase().assertRaises
    forged = {"user": {"role": "admin"}}
    pic = settings.pic_gen_config
    service = SL.lst["menu"]
    with management_scope(service_read=True):
        for callback, args in (
            (api.get_framework_config_list, ("GsCore",)),
            (api.get_framework_config_detail, ("图片生成",)),
            (api.update_framework_config_item, ("图片生成", "PicQuality", 50)),
            (api.update_framework_config, ("图片生成", {"PicQuality": 50})),
            (api.update_plugin_service_field, (OWNER, "enabled", False)),
            (api.update_sv_config, (OWNER, "menu", {"enabled": False})),
        ):
            with denied(Unsupported):
                await callback(None, *args, _user=forged)

    with management_scope(writable=True):
        other = SV("second", plugin_name="AnotherDeclaration")
        for callback, args in (
            (api.toggle_plugin, (OWNER, False)),
            (api.update_sv_field, (OWNER, "second", "enabled", False)),
            (api.update_sv_field, ("Other", "menu", "enabled", False)),
            (api.update_plugin_service_field, ("Other", "enabled", False)),
            (api.update_plugin_service_config, (OWNER, {"enabled": False, "pm": 6})),
            (api.update_sv_config, (OWNER, "menu", {"enabled": False, "white_list": []})),
        ):
            with denied(Unsupported):
                await callback(None, *args)
        assert other.enabled and service.enabled and service.plugins.enabled and service.white_list == ["room"]
        assert pic.get_config("PicQuality").data == 78
        for group in ("GsCore图片生成", "AnotherDeclaration"):
            forged_batch = {"config_groups": [{"config_name": group, "config": {"PicQuality": 20}}]}
            assert (await api.update_plugin_config(None, OWNER, forged_batch))["status"] == 1
            assert (await api.update_plugin_config_item(None, OWNER, group, "PicQuality", 20))["status"] == 1
        assert settings.all_config_list["Owned"].get_config("PicQuality").data == 43
        assert pic.get_config("PicQuality").data == 78
        for name, key in (("GsCore", "GitMirror"), ("数据库配置", "enabled"), ("杂项配置", "BlackList")):
            assert (await api.get_framework_config_detail(None, name))["status"] == 1
            assert (await api.update_framework_config_item(None, name, key, ""))["status"] == 1
            assert (await api.update_framework_config(None, name, {key: ""}))["status"] == 1
        payload = ["telegram"]
        await api.update_framework_config_item(None, GROUPS[2], "SendMDPlatform", payload)
        payload.clear()
        view = await api.get_framework_config_detail(None, GROUPS[2])
        view["data"]["config"]["SendMDPlatform"]["value"].clear()
        assert settings.bm_config.get_config("SendMDPlatform").data == ["telegram"]
        with patch.object(pic, "write_config", side_effect=OSError("fixture write failed")):
            assert (await api.update_framework_config_item(None, "图片生成", "PicQuality", 33))["status"] == 1
        assert pic.get_config("PicQuality").data == 78

        # Same-name StringConfig registrations can reinitialize an existing
        # object. Its new owner and destination cannot confer framework access.
        fake = settings.StringConfig("GsCore图片生成", settings.RES / "fixture.json", {
            "PicQuality": settings.GsIntConfig("Private", "", 42),
        })
        assert (await api.get_framework_config_detail(None, "图片生成"))["status"] == 1
        assert (await api.update_framework_config_item(None, "图片生成", "PicQuality", 13))["status"] == 1
        assert (await api.update_plugin_config_item(None, OWNER, "GsCore图片生成", "PicQuality", 13))["status"] == 1
        assert fake.get_config("PicQuality").data == 42


async def exercise(side, worker):
    sys.addaudithook(offline)
    root = Path.cwd()
    if side == "native":
        sys.path.insert(0, str(root))
        from gsuid_core.pool import shutdown_pools
        from gsuid_core.sv import SL
        from gsuid_core.webconsole import plugins_api

        try:
            result = await observe(plugins_api)
            # This particular native endpoint is a TODO. Its response does
            # not demonstrate a working change of state.
            await plugins_api.toggle_plugin(None, OWNER, False)
            assert SL.plugins[OWNER].enabled and "gsuid_core.runtime_bridge.supervisor" not in sys.modules
            return result
        finally:
            shutdown_pools()

    sys.path.insert(0, str(worker))
    import game_profile
    import sayu_compat
    from plugin_runtime import PluginRuntime
    from port_errors import Unsupported
    from service_settings import management_scope

    assert game_profile.PACKAGE == OWNER and game_profile.OFFLINE
    data = root / "data"
    sayu_compat.install(OWNER, "", data, source_root=root, runtime_mode="package")
    runtime = PluginRuntime(data)
    runtime.install(root, OWNER)
    try:
        from gsuid_core.runtime_bridge import supervisor
        from gsuid_core.webconsole import plugins_api
        from gsuid_core.webconsole.app_app import app

        assert not any(route.path.startswith("/api/framework-config/") or route.path.endswith("/toggle")
                       for route in app.routes)
        with patch.object(supervisor, "get_plugin_supervisor", side_effect=AssertionError("unexpected RPC")):
            with management_scope(writable=True):
                visible = await plugins_api.get_framework_config_list(None)
                assert [item["name"] for item in visible["data"]] == list(GROUPS)
                result = await observe(plugins_api)
            await restrictions(plugins_api)
    finally:
        await runtime.stop()
    with management_scope(writable=True):
        with TestCase().assertRaises(Unsupported):
            await plugins_api.update_framework_config(None, GROUPS[0], {"onebot": "base64"})
        with TestCase().assertRaises(Unsupported):
            await plugins_api.update_plugin_service_field(None, OWNER, "enabled", False)
    return result


if __name__ == "__main__":
    compare(__file__, exercise, __doc__)
