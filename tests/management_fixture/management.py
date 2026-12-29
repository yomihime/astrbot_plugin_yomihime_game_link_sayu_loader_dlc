"""An installed plugin using its own page, routes and Python dependency plan."""

import json
from pathlib import Path
import sys
from unittest.mock import patch

from gsuid_core import data_store, server, supervisor
from gsuid_core.utils.plugins_update import git_update, reload_plugin, utils as start_tools
from gsuid_core.webconsole import plugin_page as pages


root = Path(__file__).resolve().parent
project = root.parent / "pyproject.toml"
page = pages.register_plugin_page(
    title="管理", static_dir="web", title_i18n={"en_us": "Settings"}, icon=" gear ",
)
private = pages.PluginAPI()
public = pages.PluginAPI(auth=False)
protected_calls = []
assert callable(reload_plugin.reload_plugin_async)
assert callable(git_update.get_all_plugins_status)
assert callable(start_tools.check_start_tool)


@private.get("/settings")
async def settings():
    protected_calls.append(True)
    return pages.api_ok("protected")


@public.get("version")
async def version():
    return pages.api_ok(server.read_plugin_manifest(root.parent).version)


@public.post("/preview")
@public.put("/preview")
@public.patch("/preview")
@public.delete("/preview")
async def preview():
    return pages.api_fail("preview only", status=2)


def inspect_pages():
    assert pages.get_plugin_page("PROVIDERPROBE", "Main") is page
    assert page.static_dir == root / "web" and page.locales_dir == root / "web/locales"
    assert pages.resolve_page_file(page, "") == page.static_dir / "index.html"
    assert pages.resolve_page_file(page, "theme.css") == page.static_dir / "theme.css"
    assert pages.resolve_page_file(page, "source.py") is None
    assert pages.resolve_page_file(page, "../management.py") is None
    first = pages.list_plugin_pages()
    first[0]["title"]["zh-CN"] = "temporary"
    assert page.title["zh-CN"] == "管理"
    for title in ("First", "Replacement"):
        pages.register_plugin_page(title=title, static_dir="web", page_id="About")
    listed = pages.pages_for_plugin("_providerprobe")
    assert listed == pages.list_plugin_pages()
    assert [item["id"] for item in listed] == ["about", "main"]
    assert listed[0]["title"]["en-US"] == "Replacement"
    assert listed[1]["title"]["en-US"] == "Settings"
    assert pages.unregister_plugin_pages("_pROVIDERprobe") == 2
    assert pages.unregister_plugin_pages("ProviderProbe") == 0
    pages.register_plugin_page(title="Final", static_dir="web")
    pages.clear_plugin_pages()
    assert pages.list_plugin_pages() == []
    return listed


def inspect_dependencies():
    assert project == server.PLUGIN_PATH / "ProviderProbe/pyproject.toml"
    assert "pillow" in server.installed_dependencies
    versions = server.refresh_installed_dependencies()
    assert versions is server.installed_dependencies and versions["pillow"]
    assert not server.has_pending_installs()
    server.flush_pending_installs()
    server.process_dependencies(["python", "Pillow>=1", "not a requirement"], update=True)
    assert not server.has_pending_installs()
    previous = server.auto_update_dep
    try:
        server.auto_update_dep = True
        server.check_pyproject(project)
    finally:
        server.auto_update_dep = previous
    assert server.has_pending_installs()
    server.process_dependencies(["Pillow", "fixture.missing-lib"], always_upgrade=True)
    assert server._pending_install == ["fixture.missing-lib"]
    assert server._pending_update == ["Pillow>=99999", "Pillow"]
    return [server._pending_install.copy(), server._pending_update.copy()]


def inspect_plans():
    """Check the same planning inputs without starting a package manager."""
    index = "https://fixture.invalid/simple"
    with patch.dict("os.environ", UV_DEFAULT_INDEX=" " + index + " "):
        assert server.package_index_url() == index
    with patch.dict("os.environ", UV_DEFAULT_INDEX="  "):
        assert server.package_index_url() is None
    for binary in ("local-uv", None):
        with patch("shutil.which", return_value=binary):
            cmd, pip = server.build_dep_install_cmd(["example==1.0"], True, index)
            assert pip is (binary is None)
            args = (
                [sys.executable, "-m", "pip", "install", "--index-url"] if pip else
                [binary, "pip", "install", "--python", sys.executable, "--default-index"]
            )
            assert cmd == [*args, index, "--upgrade", "example==1.0"]
            assert supervisor.dependency_sync_command({}) is None
            sync = supervisor.dependency_sync_command({}, force=True)
            assert sync == ([binary, "sync", "--inexact", "--no-install-project"] if binary else None)
    assert supervisor.worker_command(["--flag"]) == [sys.executable, "-m", "gsuid_core.core", "--flag"]
    marker = supervisor.pending_dep_sync_path()
    assert marker == data_store.gs_data_path / "pending_dep_sync.json"
    assert not supervisor.has_pending_dep_sync()
    for reason in ("initial", "updated"):
        supervisor.mark_pending_dep_sync(reason)
        assert supervisor.has_pending_dep_sync()
        saved = json.loads(marker.read_bytes())
        assert saved["reason"] == reason and saved["at"] > 0
    supervisor.clear_pending_dep_sync()
    supervisor.clear_pending_dep_sync()
    assert not supervisor.has_pending_dep_sync()
    return saved["reason"]
