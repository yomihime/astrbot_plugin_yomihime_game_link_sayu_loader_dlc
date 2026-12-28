"""Compare public discovery for pinned sources and cached imports of an isolated test plugin."""

import argparse
import asyncio
from contextlib import ExitStack, nullcontext
from contextvars import copy_context
import hashlib
from importlib import import_module
from importlib.util import find_spec
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest import TestCase
import zipfile

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.reference import COMMIT as REFERENCE_COMMIT, REFERENCE, copy_reference  # noqa: E402
from contracts.support.native_contract import ROOT, offline  # noqa: E402


def stage_layouts(source, locks):
    for lock in locks.values():
        name = lock["package"]
        digest = lock["snapshot_sha256"]
        snapshot = ROOT / ".sayu-local/runtime" / f"{name}-{digest}.zip"
        with snapshot.open("rb") as stream:
            assert hashlib.file_digest(stream, "sha256").hexdigest() == digest
            with zipfile.ZipFile(stream) as archive:
                for item in archive.namelist():
                    path = Path(item)
                    if not path.parts or path.parts[0] != name:
                        continue
                    if path.suffix != ".py" and path.name != "pyproject.toml":
                        continue
                    output = (source / path).resolve()
                    assert output.is_relative_to(source / name)
                    output.parent.mkdir(parents=True, exist_ok=True)
                    output.write_bytes(archive.read(item))


def stage_import_probe(source):
    root = source / "ImportProbe"
    (root / "peer").mkdir(parents=True)
    (root / "__full__.py").touch()
    record = (
        "from pathlib import Path\n"
        "with Path('executions').open('a', encoding='utf8') as trace:\n"
        "    trace.write(__name__ + '\\n')\n"
    )
    (root / "__init__.py").write_text(
        record
        + (
            "import sys\n"
            "from gsuid_core.gss import gss\n"
            "assert gss.cached_import(__name__, Path(__file__), 'plugin') is sys.modules[__name__]\n"
        ),
        encoding="utf8",
    )
    (root / "peer/__init__.py").write_text(
        record
        + ("if not Path('retry').exists():\n    raise ValueError('fixture failure')\n"),
        encoding="utf8",
    )


VARIANTS = {
    "single": ("SingleProbe", ["SingleProbe.py"]),
    "directory": ("Simple-dev", ["Simple-dev/__init__.py"]),
    "full": ("Full-dev", ["Full-dev/__full__.py", "Full-dev/__init__.py", "Full-dev/sub/__init__.py"]),
    "nested": ("Nest-dev", ["Nest-dev/__nest__.py", "Nest-dev/Nest/__init__.py", "Nest-dev/Nest/sub/__init__.py"]),
    "parent": ("Outer", ["Outer/__nest__.py", "Outer/__init__.py", "Outer/Outer/__init__.py"]),
}


def stage_variant(source, variant):
    _, files = VARIANTS[variant]
    for file in files:
        path = source / file
        path.parent.mkdir(parents=True, exist_ok=True)
        # The original loader may import a child under two qualified names.
        # Exercise relative imports before the server reaches the child entry.
        is_initializer = path.name == "__init__.py" and path.parent.name != "sub"
        relative = (
            "from .sub import marker as child_marker\n"
            if variant in ("full", "nested") and is_initializer
            else ""
        )
        callback = ""
        if variant == "parent":
            is_initializer = is_initializer and path.parent.parent.name == "Outer"
            if is_initializer:
                relative = "from .. import marker as parent_marker\n"
        if is_initializer or variant == "single":
            callback = (
                "from gsuid_core.data_store import get_res_path\n"
                "from gsuid_core.utils.image.image_tools import BG_PATH, TEXT_PATH, CustomizeImage\n"
                "assert (TEXT_PATH / 'icon.jpg').is_file() and (BG_PATH / 'bg.jpg').is_file()\n"
                "folder = get_res_path('variant-bg') if Path(__file__).name != '__init__.py' "
                "else Path(__file__).parent / 'art'\n"
                "assert CustomizeImage(folder).get_image(None, 6, 4).size == (6, 4)\n"
                "from gsuid_core.sv import SV\n"
                "service = SV('variant service')\n"
                "assert service.self_plugin_name == Path(__file__).relative_to("
                "next(p for p in Path(__file__).parents if p.name == 'plugins')).parts[0]\n"
                "assert service.plugins.name == service.self_plugin_name\n"
                "assert service.plugins.force_prefix == [] and not service.plugins.allow_empty_prefix\n"
                "@service.on_fullmatch('variantcheck', block=True, timeout=None, background=True, background_grace=1.0)\n"
                "async def reply(bot, event):\n"
                "    await bot.send('variant received')\n"
            )
            if variant != "single":
                (path.parent / "art").mkdir(exist_ok=True)
        path.write_text(
            "from pathlib import Path\n"
            "with Path('import-names').open('a', encoding='utf8') as f:\n"
            "    f.write(__name__ + '\\n')\n"
            "marker = object()\n" + relative + callback,
            encoding="utf8",
        )
    if variant != "parent":
        return
    outer = source / "Outer"
    for name in ("extra", "empty", "collision"):
        (outer / name).mkdir()
    (outer / "extra/__init__.py").write_text("value = 17", encoding="utf8")
    (outer / "collision.py").touch()


def check_intermediate_packages(source, parent):
    outer = source / "Outer"
    # Force resolution through the registered root, without PathFinder
    # discovering these packages from the parent's search path.
    original, parent.__path__ = parent.__path__, []
    try:
        assert import_module("plugins.Outer.extra").value == 17
        namespace = import_module("plugins.Outer.empty")
        assert list(namespace.__path__) == [str(outer / "empty")]
        assert find_spec("plugins.Outer.collision") is None
    finally:
        parent.__path__ = original
    assert find_spec("plugins.Outer.collision").origin == str(outer / "collision.py")


def observe_variant(side, worker, source, variant):
    name, _ = VARIANTS[variant]
    with asyncio.Runner() as runner, ExitStack() as cleanup:
        runner.get_loop()
        sys.addaudithook(offline)
        if side == "native":
            sys.path.insert(0, str(Path.cwd()))
            from gsuid_core import server

            server.BUILDIN_PLUGIN_PATH = Path.cwd() / "empty-builtins"
            server.BUILDIN_PLUGIN_PATH.mkdir()
            from gsuid_core.utils.database.base_models import init_database
            from contracts.messaging.sv_routing_contract import native_chat_sender

            runner.run(init_database())
            sender = native_chat_sender()
            send = runner.run(sender.__aenter__())
            cleanup.callback(lambda: runner.run(sender.__aexit__(None, None, None)))
        else:
            sys.path.insert(0, str(worker))
            import sayu_compat
            from plugin_runtime import PluginRuntime
            from service_settings import management_scope

            data = Path.cwd() / "data"
            sayu_compat.install(name, "vp", data, source_root=source)
            runtime = PluginRuntime(data)
            runtime.install(source, name)

            async def send(text):
                with management_scope():
                    try:
                        parts = await sayu_compat.dispatch(
                            text, actor_id="actor", conversation_kind="direct"
                        )
                    except sayu_compat.NoMatch:
                        return []
                return [part["text"] for part in parts]
        from gsuid_core.gss import gss
        from gsuid_core.plugin_package_finder import install_plugin_package_finder
        from gsuid_core.server import should_load_plugin

        install_plugin_package_finder({"plugins": source})
        registered = list(sys.meta_path)
        install_plugin_package_finder({"plugins": source})
        assert sys.meta_path == registered

        path = gss.resolve_plugin_path(name)
        assert path is not None
        if variant == "single":
            assert gss.resolve_plugin_path(name + ".py") == path
            assert gss.load_plugin(name + ".py") == gss.load_plugin(name)
        result = []
        trace = Path("import-names")
        for dev in (True, False, True):
            with management_scope(writable=True) if side == "loader" else nullcontext():
                runner.run(gss.load_plugins(dev_mode=dev), context=copy_context())
            # Read the same declarations the native directory walk selected.
            selected = should_load_plugin(path, dev)
            entries = gss.load_plugin(name, dev and path.name.endswith("-dev")) if selected else []
            for key, file, kind in entries:
                loaded = sys.modules[key]
                assert gss.cached_import(key, file, kind).marker is loaded.marker
                if hasattr(loaded, "child_marker"):
                    assert loaded.child_marker is sys.modules[key + ".sub"].marker
                if variant == "parent":
                    assert loaded.parent_marker is sys.modules["plugins.Outer"].marker
            result.append({
                "selected": selected,
                "declarations": [
                    (key, file.relative_to(source).as_posix(), kind) for key, file, kind in entries
                ],
                "executions": trace.read_text("utf8").splitlines() if trace.exists() else [],
                "replies": runner.run(send("variantcheck")),
            })
        assert result[0]["selected"] == name.endswith("-dev") and result[1]["selected"]
        assert result[1]["executions"] == result[2]["executions"] and result[1]["executions"]
        for row in result:
            assert row["replies"] == (["variant received"] if row["executions"] else [])
        if variant == "parent":
            old_parent = sys.modules["plugins.Outer"]
            check_intermediate_packages(source, old_parent)
        if side == "loader":
            from port_errors import Unsupported
            from gsuid_core.utils.image.image_tools import CustomizeImage

            try:
                CustomizeImage(source).get_image(None, 6, 4)
            except Unsupported:
                pass
            else:
                raise AssertionError("plugin could read another package's image directory")

            try:
                install_plugin_package_finder({"plugins": source.parent})
            except Unsupported:
                pass
            else:
                raise AssertionError("foreign import root registered")
            runner.run(runtime.stop())
            assert str(source) not in sys.path
            assert not any(key.startswith("plugins.") for key in sys.modules)
            try:
                install_plugin_package_finder({"plugins": source})
            except Unsupported:
                pass
            else:
                raise AssertionError("retired finder reinstalled")
            if variant == "parent":
                sayu_compat.install(name, "vp", data, source_root=source)
                runtime = PluginRuntime(data)
                runtime.install(source, name)
                try:
                    from gsuid_core.gss import gss as fresh

                    with management_scope(writable=True):
                        runner.run(fresh.load_plugins(dev_mode=False), context=copy_context())
                    assert sys.modules["plugins.Outer"] is not old_parent
                    assert trace.read_text("utf8").splitlines() == result[-1]["executions"] * 2
                    assert runner.run(send("variantcheck")) == ["variant received"]
                finally:
                    runner.run(runtime.stop())
                assert not any(key.startswith("plugins.") for key in sys.modules)
        return result


def stage_meta_probe(source):
    # In nested layouts the API and its parent have canonical import
    # names. This lets the native meta finder redirect lazy submodules.
    root = source / "ProviderProbe" / "ProviderProbe"
    (root / "api").mkdir(parents=True)
    (root.parent / "__nest__.py").touch()
    (root.parent / "__meta_plugin__.py").touch()
    (root / "__init__.py").write_text(
        "from gsuid_core.gss import gss\nloading_at_import = gss.is_load\nfrom . import management\n",
        encoding="utf8",
    )
    (root / "management.py").write_bytes((ROOT / "tests/management_fixture/management.py").read_bytes())
    (root / "web/locales").mkdir(parents=True)
    for item in ("index.html", "theme.css", "source.py"):
        (root / "web" / item).touch()
    (root / "api/__init__.py").write_text("from . import early\nvalue = 73\n", encoding="utf8")
    (root / "api/early.py").touch()
    (root / "api/late.py").write_text("from . import value\n", encoding="utf8")
    (root.parent / "pyproject.toml").write_text(
        '[project]\nversion = "1.2.0"\ndependencies = ["Pillow>=99999"]\n'
        '[tool.gsuid]\nprovides = "probe_features"\n'
        'recommend_plugins = ["extra"]\n', encoding="utf8",
    )


async def inspect_plugin_api(plugin):
    from gsuid_core.webconsole.app_app import app
    from httpx import ASGITransport, AsyncClient

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost", trust_env=False) as client:
        prefix = "/api/providerprobe"
        denied = await client.get(prefix + "/settings")
        assert denied.status_code == 401 and not plugin.protected_calls
        result = {"protected": denied.status_code}
        version = await client.get(prefix + "/version")
        assert version.status_code == 200 and version.json() == plugin.pages.api_ok("1.2.0")
        result["version"] = version.json()
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            response = await client.request(method, prefix + "/preview")
            assert response.status_code == 200 and response.json() == plugin.pages.api_fail("preview only", 2)
            result[method] = response.json()
    return result


def inspect_load_dependencies(side, project):
    """Compare discovery queues only. Never run native package installation."""
    from gsuid_core import server
    from gsuid_core.gss import gss

    owner = project.parent.name
    original = project.read_bytes()
    flags = server.auto_install_dep, server.auto_update_dep
    plans = {}
    try:
        for fmt, text in (
            ("project", '[project]\ndependencies = ["Pillow>=1", "not a requirement", "orbit-test-absent==9"]\n'
                        'gscore_auto_update_dep = ["Pillow>=99999"]\ngscore_auto_upgrade_dep = ["Pillow"]\n'
                        '[project.optional-dependencies]\nextras = ["not-selected"]\n'),
            ("poetry", '[tool.poetry.dependencies]\npython = "^3.12"\nPillow = {version = "^99999.0"}\n'
                       'orbit-test-absent = "*"\n'),
            ("invalid", "[project\n"),
        ):
            project.write_text(text, encoding="utf8")
            for enabled in (False, True):
                server.auto_install_dep = server.auto_update_dep = enabled
                before = (len(server._pending_install), len(server._pending_update))
                entries = gss.load_plugin(owner)
                assert isinstance(entries, list) and entries
                installs = server._pending_install[before[0]:]
                updates = server._pending_update[before[1]:]
                if not enabled or fmt == "invalid":
                    assert not installs and not updates
                elif fmt == "project":
                    assert installs == ["orbit-test-absent==9"] and updates == ["Pillow>=99999", "Pillow"]
                else:
                    assert installs == ["orbit-test-absent"] and updates == ["Pillow~=99999.0"]
                plans[f"{fmt}-{enabled}"] = [installs, updates]
            if side == "loader":
                from service_settings import management_scope

                previous = (server._pending_install.copy(), server._pending_update.copy())
                with management_scope():
                    assert gss.load_plugin(project.parent) == entries
                assert (server._pending_install, server._pending_update) == previous
    finally:
        project.write_bytes(original)
        server.auto_install_dep, server.auto_update_dep = flags
    return plans


def inspect_management(side, source, runner, plugin):
    from gsuid_core import server

    observations = {"api": runner.run(inspect_plugin_api(plugin))}
    registry = server.plugin_registry
    assert server.is_valid_plugin_entry(plugin.root.parent, scope="plugin")
    assert [row.name for row in server.scan_disk_plugins()] == ["ProviderProbe"]
    runner.run(registry.refresh_all())
    assert registry.get("ProviderProbe").load_status == "loaded"
    if side == "loader":
        from dataclasses import replace
        from gsuid_core import plugin_registry as api
        from port_errors import Unsupported
        from service_settings import management_scope

        def must_deny(*actions):
            for action in actions:
                try:
                    action()
                except Unsupported:
                    continue
                raise AssertionError("plugin management escaped its grant")

        with management_scope():
            must_deny(
                lambda: server.process_dependencies(["missing"]),
                lambda: plugin.supervisor.mark_pending_dep_sync("read-only"),
                plugin.supervisor.clear_pending_dep_sync,
                lambda: server.check_pyproject(plugin.project),
                lambda: registry.mark_load_result("ProviderProbe", "failed"),
                lambda: registry.seed_sync([]),
                plugin.pages.clear_plugin_pages,
                lambda: plugin.public.get("/late"),
            )
        # A neighbouring fixture must neither break refresh nor enter the
        # available packages. The native comparison has a single installation.
        neighbour = source / "Unrelated"
        neighbour.mkdir()
        (neighbour / "__init__.py").write_text("raise AssertionError('foreign import')", encoding="utf8")
        (neighbour / "pyproject.toml").write_text('[project]\nversion="99"', encoding="utf8")
        (neighbour / "index.html").write_text("private neighbouring page", encoding="utf8")
        assert not server.is_valid_plugin_entry(neighbour, scope="plugin")
        assert runner.run(api.resolve_plugin_on_disk(neighbour.name)) is None
        assert [row.name for row in runner.run(registry.refresh_all())] == ["ProviderProbe"]
        current = registry.get("ProviderProbe")
        assert current.load_status == "loaded"
        with management_scope(writable=True):
            must_deny(
                lambda: registry.seed_sync([replace(current, key="unrelated", name="Unrelated")]),
                lambda: registry.seed_sync([replace(current, path=neighbour)]),
                lambda: api.detect_plugin_layout(current.path, plugin_name="../Unrelated"),
                lambda: server.check_pyproject(neighbour / "pyproject.toml"),
                lambda: plugin.pages.PluginAPI(plugin=neighbour.name),
                lambda: plugin.pages.unregister_plugin_pages(neighbour.name),
                lambda: plugin.pages.register_plugin_page(plugin=neighbour.name, title="x", static_dir=plugin.root),
                lambda: plugin.pages.register_plugin_page(plugin=current.name, title="x", static_dir=neighbour),
                lambda: server.install_packages(["missing"]),
            )
            original = plugin.page.static_dir
            try:
                plugin.page.static_dir = neighbour
                # A stale page spec is a lookup miss, as for any path outside
                # the registration. Check a permitted extension too.
                for resource in ("pyproject.toml", "index.html", ""):
                    assert plugin.pages.resolve_page_file(plugin.page, resource) is None
            finally:
                plugin.page.static_dir = original
    with management_scope(writable=True) if side == "loader" else nullcontext():
        observations["pages"] = plugin.inspect_pages()
        observations["dependencies"] = plugin.inspect_dependencies()
        observations["discovery_dependencies"] = inspect_load_dependencies(side, plugin.project)
        observations["plans"] = plugin.inspect_plans()
        if side == "loader":
            must_deny(server.flush_pending_installs, lambda: server.execute_cmd(["no-execution"]))
            assert server.has_pending_installs()
    return observations


def inspect_registry(source, name, provider):
    from dataclasses import asdict
    from importlib import import_module
    from gsuid_core import meta_plugins as meta
    from gsuid_core import plugin_registry as api

    registry = api.plugin_registry
    record = registry.get(name)
    assert record and record.load_status == "loaded"
    assert registry.find_by_identifier("probe_features") == record
    assert record.version == "1.2.0" and record.is_meta
    assert {x.name for x in registry.list_cached(scope="plugin")} == {name}
    assert api.detect_plugin_layout(source / name) == record.layout
    manifest = api.read_plugin_manifest(source / name)
    assert manifest.recommend_plugins == record.recommend_plugins
    assert meta.import_api("probe_features") is provider
    assert import_module("probe_features.api") is provider
    canonical = provider.__name__ + ".late"
    late = import_module(name + ".api.late")
    assert late is import_module("probe_features.api.late") is import_module(canonical)
    assert late.__name__ == late.__spec__.name == canonical and late.value == provider.value
    assert import_module("probe_features.api.early") is provider.early
    tests = """
[project]
version = "3.1"
[tool.gsuid]
kind = "meta"
provides = "library"
require_plugins = ["library", "ProviderProbe", {id="tools", min_version="1"}, {id="tools", min_version="2rc1"}]
recommend_plugin = ["tools", {name="optional", default_checked=false}, {id="extra", branch="../bad"}]
"""
    parsed = api.parse_plugin_manifest_text(tests, plugin_name=name)
    assert [x.id for x in parsed.require_plugins] == ["tools"]
    assert parsed.require_plugins[0].min_version == "2rc1"
    assert [x.id for x in parsed.recommend_plugins] == ["optional", "extra"]
    assert parsed.recommend_plugins[1].repo_error
    assert api.try_parse_plugin_manifest_text("broken = [")[0] is None
    versions = [api.compare_plugin_version("2rc1", v) for v in ("", "2.0", "2b1", "bad")]
    assert versions == ["ok", "outdated", "ok", "unknown"]
    registry.mark_load_result(name, "failed", "synthetic")
    assert registry.get(name).last_error == "synthetic" and record.load_status == "loaded"
    assert registry.refresh_entry_sync(name).load_status == "failed"
    registry.mark_load_result(name, "loaded")
    assert registry.get(name).last_error is None
    return dict(layout=record.layout, aliases=sorted(api.plugin_alias_keys(record)),
                manifest=asdict(manifest), parsed=asdict(parsed), versions=versions)


def inspect_registration(updates, source, name, side):
    from dataclasses import asdict
    from gsuid_core.data_store import RES

    def resolve(path):
        try:
            return updates.resolve_plugin_register_name(path)
        except updates.PluginInstallError as exc:
            return [type(exc).__name__, str(exc)]

    observed = {"missing": resolve(source / name)}
    private = Path(RES) / name
    private.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=private) as temp:
        root = Path(temp)
        sample = root / "nested" / "entry" / "__init__.py"
        sample.parent.mkdir(parents=True)
        sample.write_text(
            'raise RuntimeError("must not import")\nsv.Plugins(name=" Registered ")\n',
            encoding="utf8",
        )
        for folder in (root / "tests", sample.parent / "deep", root / ".hidden"):
            folder.mkdir()
            (folder / "__init__.py").write_text('Plugins("Ignored")', encoding="utf8")
        entry = root / "__init__.py"
        entry.write_text('Plugins("Registered")\nPlugins(dynamic)', encoding="utf8")
        observed["unique"] = resolve(root)
        assert observed["unique"] == "Registered"
        entry.write_text('Plugins("Other")', encoding="utf8")
        observed["multiple"] = resolve(root)
        entry.write_text('Plugins(', encoding="utf8")
        observed["syntax"] = resolve(root)
        for label in ("missing", "multiple", "syntax"):
            assert observed[label][0] == "PluginInstallError"
        if side == "loader":
            from port_errors import Unsupported

            for outside in (source, source.parent, private, root / ".."):
                try:
                    resolve(outside)
                except Unsupported:
                    continue
                raise AssertionError("unscoped registration scan")
    observed["result"] = asdict(updates.ZipInstallResult(False, "denied"))
    return observed


async def inspect_updates(source, name, side):
    from unittest.mock import patch

    from gsuid_core.plugin_registry import parse_plugin_manifest_text, plugin_registry
    from gsuid_core.utils.plugins_update import _plugins as updates, api, install_plan as plans
    from contracts.plugins.plugin_update_checks import inspect_plan_changes, inspect_update_queries

    assert api.PLUGINS_PATH.resolve() == source.resolve()
    registration = inspect_registration(updates, source, name, side)
    updates.plugins_list[name] = {"alias": ["ProbeAlias"]}
    try:
        registration["names"] = [
            await updates.resolve_plugin_name(key)
            for key in (name.swapcase(), "pROBEalias", "Unregistered")
        ]
        assert registration["names"] == [name, name, "Unregistered"]
        registration["commits"] = [
            updates.get_plugin_commit(key) for key in (name, "Unregistered")
        ]
    finally:
        del updates.plugins_list[name]
    assert await updates.check_plugin_exist(name.swapcase()) == source / name
    assert await updates.check_plugin_exist("core_command") == "❌ 内置插件不可删除！"
    local = await updates.get_local_plugins_list()
    assert {Path(item.pop("link")) for item in local.values()} == {source / name}
    class NoRepository:
        returncode = 128

        async def communicate(self):
            return b"", b"not a git repository"

    async def git(*args, **kwargs):
        assert args == ("git", "rev-parse", "--git-dir") and Path(kwargs["cwd"]) == source / name
        return NoRepository()

    # Only substitute the external git process. The fixture has no .git,
    # and native discovery must not walk up to the enclosing checkout.
    with patch.object(asyncio, "create_subprocess_exec", git):
        assert await updates.check_plugins(name) is None
    assert not updates.has_hot_reload_conflict([name], [source / name])
    assert updates.is_locked_install_failure(updates.InstallResult(1, "", "test (os error 32)"))
    assert not updates.is_locked_install_failure(updates.InstallResult(1, "", "test (os error 50)"))
    assert updates.extract_update_failure(["ok", "❌ [自动重载失败] test"]) == "❌ [自动重载失败] test"
    assert updates.extract_update_failure("✅ done") is None
    raw = {
        name: {"link": f"https://github.com/fixture/{name}", "kind": "meta", "provides": "probe_features"},
        "extra": {"link": "https://github.com/fixture/extra", "branch": "main"},
        "engine": {"link": "https://github.com/fixture/engine", "branch": "main"},
    }
    store = plans.build_store_map_from_raw(raw)
    assert plans.lookup_store_plugin(store, " PROBE_FEATURES ").id == name
    plugin_registry.reclassify_with_store(raw, persist=False)
    assert "extra" in await plans.load_store_map(allow_network=False)
    requests = []

    async def fetch(repo_url, branch, *, plugin_name, in_store, store_info):
        assert in_store and repo_url == store_info.link and plugin_name == store_info.id
        requests.append((plugin_name, branch))
        manifest = '[project]\nversion="2.1"\n[tool.gsuid]\n'
        if plugin_name == "extra":
            manifest += 'require_plugins=["engine"]\n'
        return parse_plugin_manifest_text(manifest, plugin_name=plugin_name), "remote_toml", None

    options = dict(store_map=store, manifest_fetcher=fetch)
    remote = await plans.build_install_plan(plugin_id="extra", **options)
    assert remote.can_install and [dep.id for dep in remote.required] == ["engine"]
    assert requests[0] == ("extra", "main")
    directory = await plans.build_plan_from_local_dir(source / name, **options)
    assert directory.target.installed_version == "1.2.0"
    installed = await plans.build_installed_plugin_dependencies(name, **options)
    assert [dep.id for dep in installed.recommended] == ["extra"]
    reverse = plans.find_plugin_dependents("extra")
    assert name in reverse.recommended_by
    gaps = plans.count_plugin_dep_gaps(plugin_registry.get(name))
    assert gaps == (0, 1)
    order = plans.topo_sort_plugins(["app", "lib", "base", "cycle", "loop"], {
        "app": ["lib"], "lib": ["base"], "cycle": ["loop"], "loop": ["cycle"],
    })
    assert order == (["base", "lib", "app"], ["cycle", "loop"])
    item = updates.BundleInstallItem("extra", "target", "install", False, False, "denied")
    bundle = updates.BundleInstallResult(False, "denied", "extra", False, items=(item,))
    if side == "loader":
        from port_errors import Unsupported

        for request in (
            plans.build_plan_from_local_dir(source.parent, **options),
            plans.load_store_map(),
            plans.build_install_plan(plugin_id="extra", store_map=store),
            updates.check_plugins("../outside"),
        ):
            try:
                await request
            except Unsupported:
                continue
            raise AssertionError("management operation exceeded the local registry")
    return dict(local=local, registration=registration,
                queries=await inspect_update_queries(source, name, side),
                plan_changes=await inspect_plan_changes(remote, store, side),
                status=[updates.check_retcode(code) for code in (0, 1, 200)],
                remote=plans.install_plan_to_dict(remote), directory=plans.install_plan_to_dict(directory),
                installed=plans.dependencies_snapshot_to_dict(installed), reverse=plans.dependents_to_dict(reverse),
                gaps=gaps, order=order, requests=requests, bundle=updates.bundle_result_to_dict(bundle))


def inspect_compat(name, provider, side, runner):
    import warnings
    from importlib import import_module
    from types import ModuleType
    from gsuid_core import meta_plugins as meta
    from gsuid_core.utils import _mihoyo_compat as compat
    from gsuid_core.utils.database import models
    from gsuid_core.utils.plugins_config import gs_config

    assert compat.get_core_mihoyo_api() is None
    compat.reset_mihoyo_compat_warnings()
    with warnings.catch_warnings(record=True) as seen:
        warnings.simplefilter("always", DeprecationWarning)
        previous = models.GsUser
        assert previous is models.GsUser
        notices = [x for x in seen if x.category is DeprecationWarning and "core_mihoyo.api.GsUser" in str(x.message)]
        assert len(notices) == 1
    assert "core_mihoyo" in compat.get_legacy_conflict_provides()
    assert compat.has_legacy_mihoyo_db_tables()
    assert not compat.legacy_pass_config_exists()
    compat.register_legacy_mihoyo_compat_on_startup()
    runner.run(compat.register_legacy_mihoyo_compat_on_startup_async())
    assert not compat.legacy_pass_config_exists()
    # Importing the native account request classes can itself read pass_config.
    # Check the provider-first path before any of those imports.
    provider.pass_config = object()
    meta.register_meta_plugin("core_mihoyo", provider, name)
    try:
        assert gs_config.pass_config is provider.pass_config
        assert not compat.legacy_pass_config_exists()
        assert gs_config._legacy_pass_config is None
    finally:
        meta.unregister_meta_plugin(name)
    readers = {
        "akashadata": "get_akasha_abyss_info", "ambr": "get_ambr_char_data",
        "enka": "get_enka_info", "hakush": "get_hakush_weapon_list",
        "hhw": "get_abyss_review", "minigg": "get_character_info", "mys": "MysApi",
    }
    apis = {key: import_module("gsuid_core.utils.api." + key) for key in readers}
    exports = {}
    originals = {}
    for key, module in apis.items():
        assert not hasattr(module, "fixture_missing")
        exports[key] = sorted(module.__all__)
        assert all(getattr(module, symbol) is not None for symbol in exports[key])
        symbol = readers[key]
        originals[key] = getattr(module, symbol)
        assert originals[key] is getattr(module.request, symbol)
        target = ModuleType(key)
        setattr(provider, key, target)
        setattr(provider if key == "mys" else target, symbol, object())
    provider.mys.models = ModuleType("models")
    provider.mys.models.MihoyoRole = object()
    role = apis["mys"].MihoyoRole
    catalog = apis["hakush"].HAKUSH_BASE
    provider.GsUser = object()
    provider.public = ModuleType("public")
    provider.public.roles = ModuleType("roles")
    provider.public.roles.key = object()
    if side == "loader":
        import sayu_compat

        private = tuple(sayu_compat.active_account_routes())
        login = {r for r in private if r.func.__module__.endswith(".user_login")}
        assert login and set(private) - login
    meta.register_meta_plugin("core_mihoyo", provider, name)
    try:
        if side == "loader":
            assert set(sayu_compat.active_account_routes()) == set(private) - login
        assert compat.get_core_mihoyo_api() is provider
        assert models.GsUser is provider.GsUser
        # The provider changes new lookups, but cannot steal previously
        # imported account classes from their original declaring module.
        import pickle

        assert pickle.loads(pickle.dumps(previous)) is previous
        assert gs_config.pass_config is provider.pass_config
        for key, symbol in readers.items():
            target = provider if key == "mys" else getattr(provider, key)
            assert getattr(apis[key], symbol) is getattr(target, symbol)
        assert apis["mys"].MihoyoRole is provider.mys.models.MihoyoRole
        assert apis["hakush"].HAKUSH_BASE == catalog
        result = compat.resolve_mihoyo_sub_symbol(
            __name__, "public.roles", "key", "core_mihoyo.api.public.roles.key", lambda: None
        )
        assert result is provider.public.roles.key
    finally:
        meta.unregister_meta_plugin(name)
        del provider.GsUser, provider.public, provider.MysApi, provider.pass_config
        for key in readers:
            delattr(provider, key)
    assert models.GsUser is previous and compat.get_core_mihoyo_api() is None
    assert all(getattr(apis[key], symbol) is originals[key] for key, symbol in readers.items())
    assert apis["mys"].MihoyoRole is role
    if side == "loader":
        from service_settings import management_scope
        from port_errors import Unsupported

        preview = gs_config.pass_config
        assert preview is gs_config.pass_config and not compat.legacy_pass_config_exists()
        try:
            preview.set_config("MysPass", True)
        except Unsupported:
            pass
        else:
            raise AssertionError("read-only lookup allowed a configuration change")
    with management_scope(writable=True) if side == "loader" else nullcontext():
        config = gs_config.pass_config
        assert config is gs_config._get_legacy_pass_config()
        assert config is gs_config.all_config_list[config.config_name]
        assert config.CONFIG_PATH == gs_config.CONFIGS_PATH / "pass_config.json"
        assert compat.legacy_pass_config_exists()
        assert config.get_config("MysPass").data is False
        assert config.set_config("MysPass", True)
        compat.register_legacy_mihoyo_compat_on_startup()
        runner.run(compat.register_legacy_mihoyo_compat_on_startup_async())
        assert gs_config.pass_config is config
        assert config.get_config("MysPass").data is True
    if side == "loader":
        assert tuple(sayu_compat.active_account_routes()) == private
    return {"notices": len(notices), "restored": True, "deadline": compat.MIHOYO_DEPRECATION_DEADLINE,
            "exports": exports, "legacy_config": sorted(config.get_raw_config())}


def observe_meta(side, worker, source):
    name = "ProviderProbe"
    with asyncio.Runner() as runner:
        runner.get_loop()  # Create the loopback wakeup socket before the offline policy.
        sys.addaudithook(offline)
        if side == "native":
            sys.path.insert(0, str(Path.cwd()))
            from gsuid_core import server

            # This comparison has one installed plugin and an empty built-in directory.
            server.BUILDIN_PLUGIN_PATH = Path.cwd() / "empty-builtins"
            server.BUILDIN_PLUGIN_PATH.mkdir()
        else:
            sys.path.insert(0, str(worker))
            import sayu_compat
            from plugin_runtime import PluginRuntime
            from service_settings import management_scope

            private = Path.cwd() / "data"
            sayu_compat.install(name, "mp", private, source_root=source)
            runtime = PluginRuntime(private)
            runtime.install(source, name)
        from gsuid_core import meta_plugins, server
        from gsuid_core.gss import gss, load_gss

        assert not gss.is_load
        assert meta_plugins.import_api(name) is None
        hooks = []

        def added(key, plugin):
            hooks.append(["add", key, plugin, meta_plugins.import_api(key) is not None])

        def removed(key, plugin):
            hooks.append(["remove", key, plugin, meta_plugins.import_api(key) is None])

        for _ in range(2):
            meta_plugins.add_meta_register_hook(added)
            meta_plugins.add_meta_unregister_hook(removed)
        if side == "loader":
            from port_errors import Unsupported

            try:
                runner.run(load_gss())
            except Unsupported:
                assert not gss.is_load
            else:
                raise AssertionError("unauthorized load changed the profile")
        with management_scope(writable=True) if side == "loader" else nullcontext():
            runner.run(load_gss(), context=copy_context())
        primary, api = entries = gss.load_plugin(name)
        loading_at_import = gss.cached_import(*primary).loading_at_import
        assert loading_at_import and gss.is_load
        provider = gss.cached_import(*api)
        assert meta_plugins.require("probe_features") is provider
        assert meta_plugins.import_api(name) is provider
        with management_scope(writable=True) if side == "loader" else nullcontext():
            snapshot = inspect_registry(source, name, provider)
        snapshot["updates"] = runner.run(inspect_updates(source, name, side))
        meta_plugins.unregister_meta_plugin(name)
        assert (
            name not in meta_plugins.list_meta_plugins()
            and name + ".api" not in sys.modules
        )
        assert not any(k.startswith((name + ".", "probe_features.")) for k in sys.modules)
        assert meta_plugins.import_api("probe_features") is None
        assert [row[0] for row in hooks] == ["add", "remove"] and all(row[-1] for row in hooks)
        for _ in range(2):
            meta_plugins.remove_meta_register_hook(added)
            meta_plugins.remove_meta_unregister_hook(removed)
        snapshot["compat"] = inspect_compat(name, provider, side, runner)
        info = server.read_meta_plugin_info(source / name)
        assert gss.bind_loaded_meta_plugin(info, entries) is None
        assert (
            meta_plugins.require("probe_features") is provider
            and sys.modules[name + ".api"] is provider
        )
        runner.run(load_gss())
        assert meta_plugins.require("probe_features") is provider
        meta_plugins.unregister_meta_plugin(name)
        with management_scope(writable=True) if side == "loader" else nullcontext():
            runner.run(gss.load_plugins(dev_mode=True), context=copy_context())
        assert meta_plugins.require("probe_features") is provider
        plugin = gss.cached_import(*primary).management
        snapshot["management"] = inspect_management(side, source, runner, plugin)
        result = {
            "import_flag": loading_at_import,
            "registry": snapshot,
            "hooks": hooks,
            "provider": meta_plugins.list_meta_plugins(),
            "value": provider.value,
        }
        assert len(hooks) == 2
        if side == "loader":
            from port_errors import Unsupported
            from gsuid_core import plugin_registry as registry_api
            from gsuid_core.utils.plugins_update import _plugins as updates
            from gsuid_core.utils.plugins_update import git_update, utils as start_tools

            for read in (
                lambda: registry_api.read_plugin_manifest(source.parent),
                lambda: registry_api.scan_disk_plugins(plugins_path=source.parent),
                lambda: registry_api.save_cached_store_links({}, source.parent / "cache.json"),
            ):
                try:
                    read()
                except Unsupported:
                    pass
                else:
                    raise AssertionError("registry escaped the profile")

            for invalid in (
                [("plugins.Other.api", api[1], api[2])],
                [(api[0], primary[1], api[2])],
            ):
                try:
                    gss.bind_loaded_meta_plugin(info, invalid)
                except Unsupported:
                    pass
                else:
                    raise AssertionError(
                        "foreign declaration accepted by provider registry"
                    )
            runner.run(runtime.stop())
            for stale in (
                lambda: server.plugin_registry.get(name),
                lambda: server.plugin_registry.mark_load_result(name, "failed"),
                server.plugin_registry.list_cached,
                server.has_pending_installs,
                plugin.supervisor.has_pending_dep_sync,
                plugin.supervisor.pending_dep_sync_path,
                server.refresh_installed_dependencies,
                plugin.pages.list_plugin_pages,
                lambda: plugin.public.get("/late"),
                lambda: updates.get_plugin_commit(name),
                lambda: git_update._parse_commit_line("hash|author|date|subject"),
                start_tools.check_start_tool,
                lambda: updates.resolve_plugin_register_name(source / name),
                lambda: runner.run(updates.resolve_plugin_name(name)),
            ):
                try:
                    stale()
                except Unsupported:
                    continue
                raise AssertionError("retired registry accepted a lookup")
            assert (
                name not in meta_plugins.list_meta_plugins()
                and name + ".api" not in sys.modules
            )
            try:
                gss.bind_loaded_meta_plugin(info, entries)
            except Unsupported:
                pass
            else:
                raise AssertionError("retired generation rebound a provider")
            with management_scope(writable=True):
                for load in (gss.load_plugins, load_gss):
                    try:
                        runner.run(load(), context=copy_context())
                    except Unsupported:
                        assert not gss.is_load
                    else:
                        raise AssertionError("retired generation accepted a load")
        return result


def observe_imports(side, worker, source):
    loop = asyncio.new_event_loop()
    try:
        sys.addaudithook(offline)
        name = "ImportProbe"
        if side == "loader":
            sys.path.insert(0, str(worker))
            import sayu_compat
            from plugin_runtime import PluginRuntime
            from service_settings import management_scope

            private = Path.cwd() / "data"
            sayu_compat.install(name, "ip", private, source_root=source)
            runtime = PluginRuntime(private)
            runtime.install(source, name)
        else:
            sys.path.insert(0, str(Path.cwd()))
            from gsuid_core import server

            server.BUILDIN_PLUGIN_PATH = Path.cwd() / "empty-builtins"
            server.BUILDIN_PLUGIN_PATH.mkdir()
        from gsuid_core.server import GsServer, get_plugin_import_memory, normalize_name
        from gsuid_core.gss import gss

        names = [normalize_name(key) for key in ("Test._-Package", "plugin_V2", "a.b", "中文")]
        assert names == ["test-package", "plugin-v2", "a-b", "中文"]
        assert name not in get_plugin_import_memory()
        with management_scope(writable=True) if side == "loader" else nullcontext():
            loop.run_until_complete(gss.load_plugins(dev_mode=True))
        assert not gss.is_load and not Path("executions").exists()
        assert type(gss) is GsServer and GsServer() is gss
        assert GsServer.bot_connect_def is gss.bot_connect_def
        assert (
            gss.load_plugin("MissingFixturePackage")
            == "❌ 插件MissingFixturePackage不存在!"
        )
        declarations = gss.load_plugin(name)
        assert declarations == gss.load_plugin(source / name)
        primary, peer = declarations
        with management_scope(writable=True) if side == "loader" else nullcontext():
            loop.run_until_complete(gss.load_plugins())
        assert not gss.is_load
        if side == "loader":
            assert runtime.modules == {primary[0]: None, peer[0]: "ValueError"}

        initial = sys.modules.pop(primary[0])
        first_memory = get_plugin_import_memory()
        assert isinstance(first_memory[name], float)
        assert first_memory[name] == round(first_memory[name], 2)
        first_memory.clear()
        snapshot = get_plugin_import_memory()
        assert name in snapshot
        assert gss.cached_import(*primary) is initial
        assert primary[0] not in sys.modules and peer[0] not in sys.modules
        try:
            gss.cached_import(*peer)
        except ValueError as exc:
            assert str(exc) == "fixture failure"
        else:
            raise AssertionError("failed module was cached")
        assert get_plugin_import_memory() == snapshot
        Path("retry").touch()
        restored = gss.cached_import(*peer)
        final_memory = get_plugin_import_memory()
        assert gss.cached_import(*peer) is restored
        assert get_plugin_import_memory() == final_memory
        parent_loaded = f"plugins.{name}" in sys.modules
        if side == "loader":
            from port_errors import Unsupported

            namespace = sys.modules.get(f"plugins.{name}")
            with management_scope(writable=True):
                runtime.load(source, name)
            assert sys.modules.get(f"plugins.{name}") is namespace
            assert runtime.modules == {primary[0]: None, peer[0]: None}
            for invalid in (
                (primary[0], peer[1], primary[2]),
                (primary[0], primary[1], "single"),
                ("another.profile", peer[1], peer[2]),
            ):
                try:
                    gss.cached_import(*invalid)
                except Unsupported:
                    pass
                else:
                    raise AssertionError(
                        "import accepted a different package declaration"
                    )
            loop.run_until_complete(runtime.stop())
            try:
                gss.cached_import(*peer)
            except Unsupported:
                pass
            else:
                raise AssertionError("retired server accepted an import")
        events = Path("executions").read_text("utf8").splitlines()
        assert events == [primary[0], peer[0], peer[0], peer[0]]
        return {
            "executions": events,
            "parent_loaded": parent_loaded,
            "normalized": names,
            "memory_owners": sorted(final_memory),
            "class": [GsServer.__module__, GsServer.__qualname__],
        }
    finally:
        loop.close()


def observe(side, worker, locks, source):
    with asyncio.Runner() as runner:
        runner.get_loop()
        return observe_layouts(side, worker, locks, source, runner)


def observe_layouts(side, worker, locks, source, runner):
    sys.addaudithook(offline)
    if side == "native":
        sys.path.insert(0, str(Path.cwd()))
        from gsuid_core import server

        assert source == server.PLUGIN_PATH
    else:
        sys.path.insert(0, str(worker))
        import sayu_compat
        from plugin_runtime import PluginRuntime, module_entries
        from port_errors import Unsupported
        from service_settings import management_scope

    cases = {}
    for key, lock in locks.items():
        name = lock["package"]
        if side == "loader":
            private = Path.cwd() / "data" / key
            finders = list(sys.meta_path)
            sayu_compat.install(name, lock["prefix"], private, source_root=source)
            runtime = PluginRuntime(private)
            runtime.install(source, name)
            from gsuid_core import server

        api = server.GsServer()
        path = api.resolve_plugin_path(name)
        assert path == source / name
        assert api.resolve_plugin_path("MissingFixturePackage") is None
        # All three pinned distributions have an inner package of the same name.
        modes = [server.should_load_plugin(path, mode) for mode in (False, True)]
        meta = server.read_meta_plugin_info(path)
        # Directory traversal registers import paths for this generation.
        if side == "loader":
            before_paths = list(sys.path)
            with TestCase().assertRaises(Unsupported):
                api.load_dir_plugins(path / name, "plugins", nest=True)
            assert sys.path == before_paths
        with management_scope(writable=True) if side == "loader" else nullcontext():
            entries = api.load_dir_plugins(path / name, "plugins", nest=True)
            dev_entries = api.load_dir_plugins(path / name, "plugins", nest=True, dev_mode=True)
            assert server.GsServer.load_dir_plugins(api, path / name, "plugins", nest=True) == entries
        assert api.load_plugin(name) == api.load_plugin(path) == entries
        assert api.load_plugin(path, dev_mode=True) == dev_entries
        # Use the real manifests but give both interpreters the same empty
        # package inventory. Discovery alone never flushes the install plan.
        server.installed_dependencies = {}
        server.auto_install_dep, server.auto_update_dep = True, False
        before = len(server._pending_install)
        with management_scope(writable=True) if side == "loader" else nullcontext():
            assert api.load_plugin(name) == entries
        plan = server._pending_install[before:]
        assert plan and not server._pending_update
        if side == "loader":
            assert module_entries(source, name) == [(n, p) for n, p, _ in entries]
            assert server.GsServer.resolve_plugin_path(name) == path
            runner.run(runtime.stop())
            assert sys.meta_path == finders
        cases[key] = {
            "owner": name,
            "dependency_count": len(plan),
            "dependency_order_sha256": hashlib.sha256(json.dumps(plan).encode()).hexdigest(),
            "load_by_mode": modes,
            "provides": None if meta is None else meta.provides,
            "entrypoints": [
                (n, p.relative_to(source).as_posix(), kind) for n, p, kind in entries
            ],
        }
    return cases


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--variant", choices=tuple(VARIANTS))
    parser.add_argument(
        "--reference", type=Path, default=REFERENCE
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--worker", type=Path)
    parser.add_argument("--worker-sha256")
    parser.add_argument("--game", choices=("starrail", "genshin", "waves"))
    probes = parser.add_mutually_exclusive_group()
    probes.add_argument(
        "--imports",
        action="store_true",
        help="exercise public imports and the generation cache with a local plugin",
    )
    probes.add_argument(
        "--meta",
        action="store_true",
        help="load and rebind a local infrastructure plugin",
    )
    parser.add_argument("--loader-python", type=Path, default=Path(sys.executable))
    parser.add_argument("--side", choices=("native", "loader"), help=argparse.SUPPRESS)
    parser.add_argument("--source", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    worker = args.worker.resolve() if args.worker else None
    if worker and (
        not worker.is_file()
        or hashlib.sha256(worker.read_bytes()).hexdigest() != args.worker_sha256
    ):
        parser.error("use the packaged worker's exact --worker-sha256")
    locks = json.loads((ROOT / "profiles/lock.json").read_bytes())
    if args.game:
        locks = {args.game: locks[args.game]}
    if args.side:
        if args.variant:
            result = observe_variant(args.side, worker, args.source, args.variant)
        elif args.meta:
            result = observe_meta(args.side, worker, args.source)
        elif args.imports:
            result = observe_imports(args.side, worker, args.source)
        else:
            result = observe(args.side, worker, locks, args.source)
    else:
        result = {"reference": REFERENCE_COMMIT}
        with tempfile.TemporaryDirectory(prefix="sayu-discovery-") as tmp:
            if worker is None:
                from build_local import worker_archive

                worker = Path(tmp) / "probe.pyz"
                worker.write_bytes(
                    worker_archive(
                        {"package": "probe", "prefix": "probe"}, offline=True
                    )
                )
            result["worker_sha256"] = hashlib.sha256(worker.read_bytes()).hexdigest()
            source = Path(tmp) / "native/gsuid_core/plugins"
            for side in ("native", "loader"):
                work = Path(tmp) / side
                work.mkdir()
                if side == "native":
                    copy_reference(args.reference.resolve(), work)
                    if args.variant:
                        stage_variant(source, args.variant)
                    elif args.imports:
                        stage_import_probe(source)
                    elif args.meta:
                        stage_meta_probe(source)
                    else:
                        stage_layouts(source, locks)
                output = work / "result.json"
                cmd = [
                    sys.executable
                    if side == "native"
                    else str(args.loader_python.resolve()),
                    "-IB",
                    "-X",
                    "utf8",
                    __file__,
                    "--side",
                    side,
                    "--worker",
                    str(worker),
                    "--output",
                    str(output),
                    "--source",
                    str(source),
                    "--worker-sha256",
                    result["worker_sha256"],
                ]
                if args.game:
                    cmd.extend(["--game", args.game])
                if args.variant:
                    cmd.extend(["--variant", args.variant])
                elif args.imports:
                    cmd.append("--imports")
                elif args.meta:
                    cmd.append("--meta")
                subprocess.run(cmd, cwd=work, check=True, timeout=120)
                result[side] = json.loads(output.read_bytes())
        if result["native"] != result["loader"]:
            raise AssertionError("ordered package declarations differ")
    args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf8")


if __name__ == "__main__":
    main()
