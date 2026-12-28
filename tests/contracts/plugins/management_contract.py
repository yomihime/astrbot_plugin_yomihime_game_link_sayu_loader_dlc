"""Exercise a sealed worker and compare selected read APIs with the pinned definitions."""

import argparse
import ast
import asyncio
from contextlib import chdir, contextmanager
from hashlib import sha256
import gzip
from io import BytesIO
import json
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.reference import REFERENCE  # noqa: E402
from sayu_build.management import MANAGEMENT_DIGESTS  # noqa: E402
from contracts.support.native_contract import offline  # noqa: E402

NAME = "ManagementFixture"
FIXTURE = Path(__file__).resolve().parents[3] / "tests/management_fixture/catalog.py"


def reference_functions(module, *names, **dependencies):
    """Use only named functions against fixture state, without starting the native server."""
    filename = "webconsole/" + module.__name__.rsplit(".", 1)[-1] + ".py"
    path = REFERENCE / "gsuid_core" / filename
    source = path.read_bytes()
    if sha256(source).hexdigest() != MANAGEMENT_DIGESTS[filename]:
        raise ValueError("unverified management reference")
    selected = [node for node in ast.parse(source).body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name in names]
    assert len(selected) == len(names)
    for node in selected:
        node.decorator_list.clear()
    namespace = {**vars(module), **dependencies}
    exec(compile(ast.Module(selected, []), str(path), "exec"), namespace)
    return namespace


@contextmanager
def denied():
    from port_errors import Unsupported

    try:
        yield
    except Unsupported:
        return
    raise AssertionError("operation escaped plugin management authority")


def stage(work):
    source = work / "source"
    root = source / NAME
    web = root / "web"
    web.mkdir(parents=True)
    (root / "__init__.py").write_bytes(FIXTURE.read_bytes())
    (root / "ICON.png").write_bytes(b"fixture")
    (root / "pyproject.toml").write_text(
        '[project]\nversion = "2.1"\n[tool.gsuid]\nrecommend_plugins = ["extra"]\n', encoding="utf8"
    )
    (web / "index.html").write_bytes(b"<p>Menu</p>")
    (web / "menu.css").write_bytes(b"p{}")
    (web / "menu.css.gz").write_bytes(gzip.compress(b"p{}"))
    (web / "hidden.py").write_bytes(b"private")
    return source


async def pages(plugin):
    from gsuid_core.webconsole import plugin_icon_api, plugin_page_api, static_serve, web_api
    from gsuid_core.webconsole.app_app import app
    from httpx import AsyncClient, ASGITransport

    static = reference_functions(static_serve, "parse_accept_encoding", "static_file_headers", "cache_control_for_relpath")
    assert static_serve.parse_accept_encoding("gzip, br;q=0") == static["parse_accept_encoding"]("gzip, br;q=0")
    assert static_serve.static_file_headers("menu.css", "gzip") == static["static_file_headers"]("menu.css", "gzip")
    assert web_api.session_role({"user": {"role": "admin"}}) == "admin"
    assert not web_api.verify_token("Bearer fixture") and not web_api.livechat_ws_authorized("fixture")
    web = plugin.page.static_dir
    with denied():
        plugin_page_api.resolve_hub_sdk_path(web.parent.parent)
    with denied():
        static_serve.select_encoded_file(web.parent.parent / "other.html", "gzip")
    assert (await plugin_icon_api.get_plugin_icon(None, "Other"))["status"] == -1
    prefix = "/plugin-pages/managementfixture/main/"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost", trust_env=False) as client:
        response = await client.get(prefix)
        assert response.status_code == 200 and response.content == b"<p>Menu</p>"
        css = await client.get(prefix + "menu.css", headers={"Accept-Encoding": "gzip"})
        assert css.status_code == 200 and css.content == b"p{}"
        assert css.headers["Content-Encoding"] == "gzip" and css.headers["Cache-Control"] == "no-cache"
        for relative in ("hidden.py", "missing.js", "%2e%2e/ICON.png"):
            assert (await client.get(prefix + relative)).status_code == 404
        for route in ("/api/plugin-pages", "/api/plugins/list", "/api/plugins/" + NAME):
            response = await client.get(route, headers={"Authorization": "Bearer fixture"})
            assert response.status_code == 401
        assert (await client.post("/api/plugins/refresh")).status_code == 401
        icon = await client.get("/api/plugins/icon/_" + NAME.lower())
        assert icon.status_code == 200 and icon.content == b"fixture"
    return static_serve.static_file_response(web / "index.html", rel_path="index.html", accept_encoding=None)


async def catalog(plugin):
    from gsuid_core import data_store
    from gsuid_core.utils.plugins_config.gs_config import all_config_list
    from gsuid_core.utils.plugins_update.install_plan import load_store_map
    from gsuid_core.webconsole import plugin_page_api, plugin_prefs as prefs, plugins_api as api

    compare = reference_functions(
        api, "get_plugins_list", "get_plugin_detail", "_build_config_item", "_group_item_values",
        "_is_secret_gsc", "plugin_store_dependents_api", all_config_list=all_config_list,
    )
    # These are direct calls, so FastAPI has not resolved the session dependency.
    member = {"user": {"role": "member"}}
    admin = {"user": {"role": "admin"}}
    for name, args in (
        ("get_plugins_list", (None, member)),
        ("get_plugins_list", (None, admin)),
        ("get_plugin_detail", (None, NAME.lower(), admin)),
        ("plugin_store_dependents_api", (NAME,)),
    ):
        actual = await getattr(api, name)(*args)
        assert actual["status"] == 0 and actual == await compare[name](*args)
    assert (await plugin_page_api.api_list_plugin_pages(None))["data"][0]["title"]["en-US"] == "Menu"
    assert (await api.refresh_plugins_registry_api())["data"]["total"] == 1
    assert (await api.get_local_plugins_disk_api(False))["data"][0]["load_status"] == "loaded"
    assert set(await load_store_map(allow_network=False)) == {"gsuid_core"}
    installed = await api.get_plugin_store_list(None, tab="installed")
    assert installed["data"]["plugins"][0]["local_plugin_name"] == NAME
    for search, count in (("fixture", 1), ("absent", 0)):
        entries = await api.get_plugin_store_list(
            None, tab="installed", limit=10, offset=0, search=search, sort="listed_desc", order_seed=None
        )
        assert entries["data"]["store_offline"] and entries["data"]["count"] == count
    with denied():
        await api.get_plugin_store_list(None, tab="all")
    deps = (await api.get_installed_plugin_dependencies_api(NAME))["data"]
    assert deps["version"] == "2.1" and deps["recommended"][0]["id"] == "extra"
    assert not (await api.get_installed_plugin_dependencies_api("Missing"))["data"]
    assert (await api.update_plugin_config_item(None, NAME, "Settings", "greeting", "Hi"))["status"] == 0
    assert (await api.update_plugin_config(None, NAME, {"Settings_greeting": "Updated"}))["status"] == 0
    assert plugin.config.get_config("greeting").data == "Updated"
    assert (await api.update_plugin_service_field(None, NAME, "enabled", False))["status"] == 0
    assert not plugin.service.plugins.enabled
    assert (await api.update_plugin_service_config(None, NAME, {"enabled": True}))["status"] == 0
    assert (await api.update_sv_config(None, NAME, "menu", {"priority": "3"}))["status"] == 0
    assert (await api.update_sv_field(None, NAME, "menu", "enabled", False))["status"] == 0
    assert not plugin.service.enabled and plugin.service.priority == 3
    assert (await api.get_plugin_detail(None, NAME)) == await compare["get_plugin_detail"](None, NAME)
    with denied():
        await api.update_sv_field(None, "Other", "menu", "enabled", True)
    with denied():
        await api.update_plugin_service_field(None, NAME, "pm", 1)
    core = all_config_list["GsCore"]
    key = next(iter(core.config_list))
    assert (await api.update_plugin_config_item(None, NAME, "GsCore", key, None))["status"] == 1
    assert (await api.get_recent_plugins_api())["data"]["last_edited_plugin"] == NAME
    recent = await api.record_recent_plugin_api(api.RecentPluginBody(plugin=NAME.lower()))
    assert recent["data"]["recent_plugins"] == [NAME]
    recent["data"]["recent_plugins"].clear()
    assert prefs.get_plugin_prefs_sync()["recent_plugins"] == [NAME]
    assert json.loads(data_store.PLUGIN_PREFS_PATH.read_bytes())["last_edited_plugin"] == NAME
    with patch.object(prefs, "_save_prefs", side_effect=OSError("read only")):
        try:
            await prefs.record_recent_plugin("NotSaved", True)
        except OSError:
            pass
        else:
            raise AssertionError("failed preference write was reported as successful")
    assert prefs.get_plugin_prefs_sync()["recent_plugins"] == [NAME]


async def linked_files(plugin):
    from gsuid_core import data_store
    from gsuid_core.webconsole import plugin_prefs, static_serve

    web = plugin.page.static_dir
    (web / "bad.css").touch()
    (web / "bad.css.gz").hardlink_to(web / "hidden.py")
    with denied():
        static_serve.select_encoded_file(web / "bad.css", "gzip")
    (data_store.RES / "prefs-link.json").hardlink_to(data_store.PLUGIN_PREFS_PATH)
    with denied():
        await plugin_prefs.record_recent_plugin("Linked", True)


async def tables():
    from fastapi import UploadFile
    from gsuid_core.webconsole import database_api as db
    from plugin_bindings import binding_scope

    table = "menuitem"
    assert (await db.get_database_plugins(None))["data"][0]["icon"].startswith("data:image/png")
    assert (await db.get_plugin_tables(NAME, None))["status"] == 0
    assert (await db.get_table_metadata(table, None))["data"]["table_name"] == table
    with binding_scope("one", "fixture", True), denied():
        await db.get_table_data_api(table)
    with binding_scope("one", "fixture", True, writable=True):
        missing = await db.create_record_api("missing", {"label": "invalid"})
        assert missing["status"] != 0 and missing["data"] is None
        row = await db.create_record_api(table, {"label": "A"})
        assert row["data"] == {"id": 1, "label": "A"}
        assert (await db.update_record_api(table, "1", {"label": "B"}))["data"]["label"] == "B"
        response = await db.export_table_csv(table)
        assert b"id,label\n1,B\n" in b"".join([part async for part in response.body_iterator])
        file = UploadFile(BytesIO(b"id,label\n1,C\n"))
        assert (await db.import_table_csv_api(table, file, "merge", table))["status"] == 0
        assert (await db.get_table_data_api(table))["data"]["items"] == [{"id": 1, "label": "C"}]
        borrowed = await db.export_table_csv(table)
    with binding_scope("two", "fixture", True, writable=True):
        with denied():
            await borrowed.body_iterator.__anext__()
        assert not (await db.get_table_data_api(table))["data"]["items"]
    with binding_scope("one", "fixture", True, writable=True):
        assert (await db.delete_record_api(table, "1"))["status"] == 0


async def counters(runtime):
    from gsuid_core import global_val
    from gsuid_core.models import Event
    from gsuid_core.webconsole import mount_app, plugin_usage as usage
    from plugin_bindings import binding_scope

    for model in ("CoreTraffic", "CoreDataAnalysis", "CoreDataSummary"):
        assert getattr(mount_app, model + "Admin").model is getattr(global_val, model)
    compare = reference_functions(usage, "compute_plugin_usage", "fold_keywords_to_plugins",
                                  "keyword_plugin_map", "rank_plugins", "merge_plugin_counts")
    for actor, count in (("one", 5), ("two", 2)):
        event = Event(bot_id="fixture", bot_self_id="bot", user_id=actor, user_type="direct", user_pm=6)
        with binding_scope(actor, "fixture", True), runtime.orm.history.delivery(event):
            live = global_val.get_platform_val("fixture", "bot")
            live["user"] = {actor: {"view-menu": count, "other": 8}}
            result = await usage.get_plugin_usage()
            assert result == await compare["compute_plugin_usage"]()
            assert result["plugins"] == [{"name": NAME, "triggers": count}]
            live["user"].clear()
            assert await usage.get_plugin_usage() is result
            with denied():
                await asyncio.create_task(usage.get_plugin_usage())
            usage.reset_plugin_usage_cache()
            assert not (await usage.get_plugin_usage())["plugins"]
    with denied():
        await usage.get_plugin_usage()


async def exercise(worker, work, *, hardlinks=False):
    sys.addaudithook(offline)
    sys.path.insert(0, str(worker))
    import sayu_compat
    from plugin_runtime import PluginRuntime
    from service_settings import management_scope

    source = stage(work)
    data = work / "data"
    sayu_compat.install(NAME, "menu", data, source_root=source, runtime_mode="package")
    runtime = PluginRuntime(data)
    with management_scope(writable=True):
        await runtime.start(source, NAME)
    try:
        assert not runtime.hook_errors and not any(runtime.modules.values())
        plugin = sys.modules[next(iter(runtime.modules))]
        from gsuid_core.webconsole import plugins_api as api, plugin_prefs as prefs

        pending = await pages(plugin)
        with denied():
            await api.update_sv_field(None, NAME, "menu", "enabled", False, {"role": "admin"})
        assert plugin.service.enabled
        with management_scope(writable=True):
            await catalog(plugin)
            await tables()
            if hardlinks:
                await linked_files(plugin)
        with denied():
            await prefs.get_plugin_prefs()
        await counters(runtime)
    finally:
        await runtime.stop()
    with management_scope(writable=True):
        with denied():
            await api.get_plugins_list(None, {"user": {"role": "admin"}})
        with denied():
            prefs.get_plugin_prefs_sync()
        with denied():
            await pending({}, None, None)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--worker", type=Path, required=True)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--hardlinks", action="store_true", help="Require filesystem hardlink support")
    args = parser.parse_args()
    worker = args.worker.resolve()
    args.work.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.work.resolve()) as work, chdir(work):
        asyncio.run(exercise(worker, Path(work), hardlinks=args.hardlinks))
    print(f"Management fixture passed (hardlinks={args.hardlinks})")
