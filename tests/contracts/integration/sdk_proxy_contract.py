"""Compare SDK catalog field projection, local patch callbacks and retirement."""

import asyncio
import json
from pathlib import Path
import sys
from unittest import TestCase

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.native_contract import offline  # noqa: E402
from contracts.support.paired_worker import compare  # noqa: E402

PLUGIN = "FieldBook"


def probes(script="tests/contracts/integration/sdk_proxy_contract.py"):
    return (
        ("runtime_bridge.web_proxy", script, (
            "RemoteStringConfigProxy mount_remote_configs unmount_remote_configs mount_remote_pages unmount_remote_pages"
        )),
        ("runtime_bridge.web_proxy.RemoteStringConfigProxy", script, "__init__ get_config write_config set_config"),
        ("gscore_sdk.wire.catalog", script, "PageSpec ConfigFieldSpec ConfigGroupSpec ButtonConfigSpec ButtonStatusRowSpec"),
        ("gscore_sdk.wire.rpc_frames", script, "ConfigPatchPush"),
    )


def group():
    from gscore_sdk.wire.catalog import ButtonConfigSpec, ButtonStatusRowSpec, ConfigFieldSpec, ConfigGroupSpec
    from gsuid_core.data_store import get_res_path

    def field(name, kind, value, **metadata):
        raw = json.dumps(value)
        return ConfigFieldSpec(name, kind, name.title(), "help", raw, raw, **metadata)

    button = ButtonConfigSpec(
        "run", "Run", "", "/api/fieldbook/start", "Start", "danger", "confirm",
        [ButtonStatusRowSpec("size", "bytes")], True, 100,
    )
    template = json.dumps({
        "x": {"field_type": "GsInt", "value_json": "0", "default_json": "1"},
        "nested": {
            "field_type": "GsRepeatGroup", "template_json": json.dumps({
                "active": {"field_type": "GsBool", "value_json": "false", "default_json": "false"},
            }),
        },
    })
    return ConfigGroupSpec("Panel", PLUGIN, str(get_res_path(PLUGIN) / "settings.json"), [
        field("title", "GsDivider", "Header"),
        field("button", "GsButton", None, button=button),
        field("flag", "GsBool", True),
        field("count", "GsInt", 1, options_json="[2,1,false]", max_value=20),
        field("amount", "GsFloat", 2, max_value=12, min_value=1),
        field("name", "GsStr", "abc", secret=True, regex="^[a-z]+$"),
        field("ids", "GsList", [1, False, 2.5]),
        field("names", "GsListStr", ["a", 1], options_json='["a","b"]'),
        field("map", "GsDict", {"key": "item"}),
        field("date", "GsDate", "2020-02-29"),
        field("time", "GsTimeR", [1, 30]),
        field("range", "GsTimeRange", [[8, 0], [9, 0]]),
        field("rows", "GsRepeatGroup", [{"x": 8, "nested": [{"active": 1}]}], template_json=template),
        field("color", "GsColor", "#ff0000"),
        field("icon", "GsImage", "", upload_to="FieldBook/images", filename="../image.png", suffix="png"),
        field("file", "GsFileUpload", "", upload_to="Other/assets", filename="doc.html"),
        field("files", "GsFilesUpload", "", suffix="jpg"),
    ])


def pages(root, *, loader):
    from gscore_sdk.wire.catalog import PageSpec
    from gsuid_core.runtime_bridge import web_proxy as api
    from gsuid_core.webconsole import plugin_page

    base = root / PLUGIN
    content = base / "content"
    locales = content / "locales"
    locales.mkdir(parents=True)
    home = content / "home.html"
    home.write_text("<p>catalog</p>", encoding="utf8")

    def page(page_id, path=content, index="home.html"):
        return PageSpec(
            "untrusted", "foreign", page_id, str(path), index, {"en-US": "Book"}, {}, {}, "book", str(locales),
        )

    api.mount_remote_pages(PLUGIN, [
        page("book"), page("api"), page("parent", base), page("bad", index="../main.html"),
        page("sibling", root / "Other"),
    ])
    public = plugin_page.pages_for_plugin(PLUGIN)
    assert [p["id"] for p in public] == ["book"]
    view = plugin_page.get_plugin_page("fieldbook", "book")
    assert view.locales_dir == locales and view.static_dir == content
    assert plugin_page.resolve_page_file(view, "") == home
    assert plugin_page.resolve_page_file(view, "../outside.html") is None
    if loader:
        from port_errors import Unsupported

        with TestCase().assertRaises(Unsupported):
            api.unmount_remote_pages("Other")
        view.static_dir = base
        assert plugin_page.resolve_page_file(view, "hidden.html") is None
        view.static_dir = content
    api.unmount_remote_pages(PLUGIN)
    assert not plugin_page.pages_for_plugin(PLUGIN)
    if loader:
        assert plugin_page.resolve_page_file(view, "") is None
    return public


async def observe(source, *, loader):
    import msgspec
    from gscore_sdk.wire.catalog import ConfigGroupSpec
    from gscore_sdk.wire.rpc_frames import ConfigPatchPush
    from gsuid_core.runtime_bridge import web_proxy as api
    from gsuid_core.utils.plugins_config.gs_config import all_config_list

    patches = []

    async def push(patch):
        assert isinstance(patch, ConfigPatchPush)
        patches.append([patch.config_name, patch.key, patch.value_json])

    spec = group()
    other = Path(spec.config_path).parent.parent / "Other" / "ignored.json"
    api.mount_remote_configs(PLUGIN, [
        spec, ConfigGroupSpec("GsCoreHidden", PLUGIN, ""), ConfigGroupSpec("Outside", PLUGIN, str(other)),
    ], push)
    assert "Outside" not in all_config_list and "GsCoreHidden" not in all_config_list
    view = all_config_list["Panel"]
    assert isinstance(view, api.RemoteStringConfigProxy)
    assert view.get_config("button").endpoint == "/api/fieldbook/start"
    assert view.get_config("icon").upload_to == "FieldBook/images" and view["file"].upload_to == ""
    assert view.get_config("absent").data == ""
    initial = view.get_raw_config()
    defaults = msgspec.to_builtins(view.config_default)
    attempts = [
        ("title", "new"), ("absent", 7), ("count", True), ("ids", ["1", False]),
        ("button", "clicked"), ("flag", "OFF"), ("count", "7"), ("amount", "2.5"),
        ("time", [4, "5"]), ("date", "2024-01-02"), ("range", [[2, 1], [5, 4]]),
        ("rows", [{"x": {"title": "row", "data": "9"}, "nested": [{"active": "true"}]}, {}]),
        ("name", "新名字"), ("names", ["A", 2]), ("map", {"k": 7}),
    ]
    accepted = [view.set_config(k, v) for k, v in attempts]
    assert accepted == [False] * 4 + [True] * (len(attempts) - 4)
    assert not patches
    await asyncio.sleep(0)
    assert len(patches) == len(attempts) - 4
    assert view.get_config("rows").data[0]["nested"].data[0]["active"].data is True
    view.write_config()
    saved = json.loads(Path(spec.config_path).read_bytes())
    assert not other.exists()
    api.unmount_remote_configs(PLUGIN)
    assert "Panel" not in all_config_list
    return {"initial": initial, "defaults": defaults, "writes": accepted, "patches": patches,
            "saved": saved, "pages": pages(source, loader=loader)}


async def boundaries():
    from gsuid_core.runtime_bridge import web_proxy as api
    from gsuid_core.utils.plugins_config.gs_config import all_config_list
    from port_errors import Unsupported
    from service_settings import management_scope

    denied = TestCase().assertRaises
    calls = []
    began = asyncio.Event()
    finished = asyncio.Event()

    async def pending(patch):
        calls.append(patch)
        began.set()
        try:
            await asyncio.Event().wait()
        finally:
            finished.set()

    spec = group()
    with denied(Unsupported):
        api.mount_remote_configs(PLUGIN, [spec], pending)
    with denied(Unsupported):
        api.mount_remote_pages(PLUGIN, [])
    with management_scope(writable=True):
        with denied(Unsupported):
            api.mount_remote_configs("Other", [spec], pending)
        api.mount_remote_configs(PLUGIN, [spec], pending)
        first = all_config_list["Panel"]
        first.set_config("count", 9)
        api.mount_remote_configs(PLUGIN, [spec], pending)
        with denied(Unsupported):
            first.set_config("count", 8)
        await asyncio.sleep(0)
        assert not calls
        active = all_config_list["Panel"]
        active.set_config("count", 7)
        await asyncio.wait_for(began.wait(), 1)
    with denied(Unsupported):
        api.unmount_remote_configs(PLUGIN)
    with denied(Unsupported):
        active.set_config("count", 10)

    def stopped():
        assert finished.is_set() and len(calls) == 1 and "Panel" not in all_config_list
        with denied(Unsupported):
            active.get_config("count")
        with management_scope(writable=True), denied(Unsupported):
            api.mount_remote_configs(PLUGIN, [spec], pending)
        with management_scope(writable=True), denied(Unsupported):
            api.mount_remote_pages(PLUGIN, [])

    return stopped


async def exercise(side, worker):
    sys.addaudithook(offline)
    root = Path.cwd()
    source = root / "gsuid_core/plugins"
    source.mkdir(exist_ok=True, parents=True)
    sys.path.insert(0, str(worker if side == "loader" else root))
    if side == "native":
        return await observe(source, loader=False)
    import sayu_compat
    from plugin_runtime import PluginRuntime
    from service_settings import management_scope

    data = root / "data"
    sayu_compat.install(PLUGIN, "", data, source_root=source, runtime_mode="package")
    runtime = PluginRuntime(data)
    try:
        with management_scope(writable=True):
            runtime.install(source, PLUGIN)
            result = await observe(source, loader=True)
        stopped = await boundaries()
    finally:
        await runtime.stop()
    stopped()
    return result


if __name__ == "__main__":
    compare(__file__, exercise, __doc__)
