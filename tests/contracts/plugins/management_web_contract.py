"""Load one page plugin against pinned WebConsole declarations and a packaged worker."""

import argparse
import asyncio
from contextlib import chdir
from hashlib import sha256
import gzip
from io import BytesIO
from pathlib import Path
import sys
import tempfile
from types import ModuleType
from unittest.mock import patch

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.plugins.management_contract import NAME, REFERENCE, denied  # noqa: E402
from contracts.support.native_contract import offline  # noqa: E402
from sayu_build.registry import DIGESTS  # noqa: E402


def stage(work):
    path = work / "gsuid_core/plugins" / NAME / "__init__.py"
    web = path.parent / "web"
    (web / "fonts").mkdir(parents=True)
    (web / "index.html").write_bytes(b"<p>test</p>")
    (web / "menu.css").write_bytes(b"p{}")
    (web / "menu.css.gz").write_bytes(gzip.compress(b"p{}"))
    (web / "fonts/MiSansVF.ttf").write_bytes(b"fixture")
    (web / "hidden.py").write_bytes(b"private")
    path.write_bytes((Path(__file__).resolve().parents[3] / "tests/management_fixture/web_routes.py").read_bytes())
    return path


async def observe(plugin, api):
    from fastapi import HTTPException
    from httpx import ASGITransport, AsyncClient

    roles = [api.session_role(v) for v in (None, {}, {"user": None}, {"user": {"role": 1}},
                                          {"user": {"role": "member"}}, {"user": {"role": "admin"}})]
    assert roles == ["", "", "", "", "member", "admin"]
    try:
        api.require_admin({"user": {"role": "member"}})
    except HTTPException as exc:
        assert exc.status_code == 403
    else:
        raise AssertionError("non-admin was accepted")
    assert plugin.site.plugins_page[NAME] == [plugin.Menu]
    assert plugin.public.prefix == "/api/" + NAME.lower()
    responses = {}
    async with AsyncClient(transport=ASGITransport(app=plugin.app), base_url="http://localhost",
                           trust_env=False) as client:
        for method in ("GET", "POST", "PUT", "PATCH", "DELETE"):
            result = await client.request(method, plugin.public.prefix + "/preview")
            assert result.json()["data"] == ["main"]
            responses[method] = result.json()
        for route in (plugin.private.prefix + "/private", "/api/example/admin", "/api/example/header",
                      "/api/example/admin-header"):
            result = await client.get(route)
            assert result.status_code == 401
            responses[route] = result.json()
        for route in ("/api/example/public", "/embedded/", "/embedded/nested/route", "/embedded/menu.css",
                      "/embedded/missing.js", "/utils/fonts/MiSansVF.ttf", "/utils/fonts/unknown.ttf"):
            result = await client.get(route, headers={"Accept-Encoding": "gzip"})
            responses[route] = (result.status_code, result.content, result.headers.get("cache-control"),
                                result.headers.get("content-encoding"))
    assert not plugin.protected
    assert responses["/embedded/"][:2] == responses["/embedded/nested/route"][:2] == (200, b"<p>test</p>")
    assert responses["/embedded/missing.js"][0] == 404 and responses["/embedded/menu.css"][3] == "gzip"
    assert responses["/utils/fonts/MiSansVF.ttf"][:2] == (200, b"fixture")
    assert responses["/utils/fonts/unknown.ttf"][0] == 404
    evictions = [api.set_temp_dict(str(i), {}) for i in (*range(64), 0, 64, 65)]
    assert evictions[-2:] == [["1"], ["2"]]
    return plugin.list_plugin_pages(), responses


async def buttons(client):
    from gsuid_core.utils.plugins_config import button_action
    from service_settings import management_scope

    async def handler(report):
        raise AssertionError("button ran without an administrator")

    path = "/api/example/config_button"
    with management_scope(writable=True):
        button_action.register_config_button(path, handler)
        button_action.register_config_button(path, handler)
    for method in ("GET", "POST"):
        response = await client.request(method, path)
        assert response.status_code == 401
    with management_scope(writable=True):
        assert button_action.running_task(path) is None


async def images(client):
    from PIL import Image
    from gsuid_core import data_store, segment
    from gsuid_core.webconsole import message_api
    from service_settings import management_scope

    parts = message_api._html_to_push_messages(
        '<p>a<br>b<!--skip--><img src="data:image/png;base64,YWJj" width="5" height="3"></p>'
    )
    assert [(v.type, v.data) for v in parts] == [
        ("text", "a\nb\n"), ("image", "base64://YWJj"), ("image_size", (5, 3))
    ]
    for fmt, ext, mime in (("PNG", ".jpg", "image/jpeg"), ("GIF", ".gif", "image/gif")):
        stream = BytesIO()
        Image.new("RGB", (5, 3), "blue").save(stream, format=fmt)
        content = stream.getvalue()
        name, size = segment._save_local_image_sync(content)
        target = data_store.image_res / name
        assert size == (5, 3) and name.endswith(ext) and target.read_bytes() == content
        route = "/api/image/" + name
        with denied():
            await client.get(route)
        with management_scope(writable=True):
            assert (await client.head(route)).status_code == 200
            response = await client.get(route)
            assert response.status_code == 200 and response.headers["content-type"] == mime
            if fmt == "GIF":
                assert response.content == content
            else:
                with Image.open(BytesIO(response.content)) as result:
                    assert (result.format, result.size) == ("JPEG", size)
                assert (await client.get(route[:-4])).content == response.content
            assert (await client.get("/api/image/missing")).status_code == 404
    return segment._save_local_image_sync, content


async def native(path):
    # Only the app alias, declarations and local router constructors are
    # loaded. Login and session persistence are not imported from the oracle.
    from fastapi import FastAPI

    life = sys.modules["gsuid_core.app_life"]
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    modules = {"app_app": None, "mount_app": None, "web_api": None, "plugin_page": None, "static_serve": None}
    plugin = ModuleType("plugins." + NAME)
    with patch.object(life, "app", app), patch.dict(sys.modules, {plugin.__name__: plugin}):
        for name in modules:
            file = f"webconsole/{name}.py"
            src = REFERENCE / "gsuid_core" / file
            data = src.read_bytes()
            if sha256(data).hexdigest() != DIGESTS[file]:
                raise ValueError(f"unverified WebConsole source: {file}")
            module = ModuleType("gsuid_core.webconsole." + name)
            module.__file__ = str(src)
            sys.modules[module.__name__] = modules[name] = module
            exec(compile(data, str(src), "exec"), vars(module))
        plugin.__file__ = str(path)
        exec(compile(path.read_bytes(), str(path), "exec"), vars(plugin))
        return await observe(plugin, modules["web_api"])


async def run(worker, work):
    sys.addaudithook(offline)
    sys.path.insert(0, str(worker))
    import sayu_compat
    from fastapi import HTTPException
    from httpx import ASGITransport, AsyncClient
    from plugin_runtime import PluginRuntime
    from service_settings import management_scope

    data = work / "data"
    path = stage(work)
    source = path.parent.parent
    sayu_compat.install(NAME, "menu", data, source_root=source, runtime_mode="package")
    runtime = PluginRuntime(data)
    try:
        with management_scope(writable=True):
            await runtime.start(source, NAME)
        plugin = sys.modules[next(iter(runtime.modules))]
        from gsuid_core import app_life, data_store
        from gsuid_core.webconsole import plugin_page, session_store, setup_frontend, static_serve, web_api

        assert plugin.app is app_life.app
        assert setup_frontend.DIST_PATH == data_store.DIST_PATH
        assert setup_frontend.DIST_EX_PATH == data_store.DIST_EX_PATH
        assert await observe(plugin, web_api) == await native(path)
        assert web_api.session_store is session_store.session_store
        assert session_store.TOKEN_TTL_HOURS == 48
        assert web_api.verify_token() is None
        for sessions in (session_store.session_store, session_store.SessionStore()):
            assert sessions.verify("") is None
            for action in (lambda: sessions.create({}), lambda: sessions.revoke(""),
                           lambda: sessions.update_user_fields("", name="unavailable")):
                with denied():
                    action()
        assert not data_store.WEB_SESSIONS_PATH.exists()
        with denied():
            session_store.max_sessions_per_user()
        try:
            web_api.require_admin({"user": {"role": "admin"}})
        except HTTPException as exc:
            assert exc.status_code == 401
        else:
            raise AssertionError("an unverified dict was accepted as a session")
        with management_scope(writable=True):
            with denied():
                await setup_frontend.setup_frontend_b()
            with denied():
                static_serve.build_console_fonts_router()
            with denied():
                static_serve.build_frontend_router(path.parent)
            with denied():
                plugin.site.unregister_plugin_admins("other", lambda cls: True)
        with denied():
            static_serve.build_frontend_router(plugin.page.static_dir)
        async with AsyncClient(transport=ASGITransport(app=plugin.app), base_url="http://localhost",
                               trust_env=False) as client:
            save_image, sample = await images(client)
            await buttons(client)
            assert (await client.get("/embedded/hidden.py")).status_code == 404
            original = plugin.page.static_dir
            plugin.page.static_dir = plugin.holder.path = path.parent
            assert plugin_page.resolve_page_file(plugin.page, "__init__.py") is None
            assert (await client.get("/embedded/")).status_code == 404
            plugin.page.static_dir = plugin.holder.path = original
            assert (await client.get("/embedded/")).status_code == 200
            with management_scope(writable=True):
                assert plugin_page.unregister_plugin_pages(NAME) == 1
            assert (await client.get("/embedded/")).status_code == 404
            assert (await client.get("/utils/fonts/MiSansVF.ttf")).status_code == 404
    finally:
        await runtime.stop()
    with denied():
        web_api.session_store.verify("")
    with denied():
        plugin.site.register_admin(plugin.Menu)
    with denied():
        save_image(sample)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", required=True, type=Path)
    parser.add_argument("--work", required=True, type=Path)
    args = parser.parse_args()
    worker = args.worker.resolve()
    args.work.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.work.resolve()) as folder, chdir(folder):
        asyncio.run(run(worker, Path(folder)))
    print("Matched shared WebConsole routes, pages, roles, local assets and authentication denials")
