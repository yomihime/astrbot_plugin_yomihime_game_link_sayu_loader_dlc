"""Compare public discovery for pinned sources and cached imports of an isolated test plugin."""

import argparse
import asyncio
from contextlib import ExitStack, nullcontext
from contextvars import copy_context
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from current_reference import COMMIT as REFERENCE_COMMIT, REFERENCE, copy_reference  # noqa: E402
from native_contract import ROOT, offline  # noqa: E402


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
        if is_initializer or variant == "single":
            callback = (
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
        path.write_text(
            "from pathlib import Path\n"
            "with Path('import-names').open('a', encoding='utf8') as f:\n"
            "    f.write(__name__ + '\\n')\n"
            "marker = object()\n" + relative + callback,
            encoding="utf8",
        )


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
            from sv_routing_contract import native_chat_sender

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
        from gsuid_core.server import should_load_plugin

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
            result.append({
                "selected": selected,
                "declarations": [
                    (key, file.relative_to(source).as_posix(), kind) for key, file, kind in entries
                ],
                "executions": trace.read_text("utf8").splitlines() if trace.exists() else [],
                "replies": runner.run(send("variantcheck")),
            })
        assert result[0]["selected"] == (variant != "single") and result[1]["selected"]
        assert result[1]["executions"] == result[2]["executions"] and result[1]["executions"]
        for row in result:
            assert row["replies"] == (["variant received"] if row["executions"] else [])
        return result


def stage_meta_probe(source):
    # In nested layouts the API and its parent have canonical import
    # names. This lets the native meta finder redirect lazy submodules.
    root = source / "ProviderProbe" / "ProviderProbe"
    (root / "api").mkdir(parents=True)
    (root.parent / "__nest__.py").touch()
    (root.parent / "__meta_plugin__.py").touch()
    (root / "__init__.py").write_text(
        "from gsuid_core.gss import gss\nloading_at_import = gss.is_load\n",
        encoding="utf8",
    )
    (root / "api/__init__.py").write_text("from . import early\nvalue = 73\n", encoding="utf8")
    (root / "api/early.py").touch()
    (root / "api/late.py").write_text("from . import value\n", encoding="utf8")
    (root.parent / "pyproject.toml").write_text(
        '[project]\nversion = "1.2.0"\n[tool.gsuid]\nprovides = "probe_features"\n'
        'recommend_plugins = ["extra"]\n', encoding="utf8",
    )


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


def inspect_compat(name, provider, side):
    import warnings
    from types import ModuleType
    from gsuid_core import meta_plugins as meta
    from gsuid_core.utils import _mihoyo_compat as compat
    from gsuid_core.utils.database import models

    assert compat.get_core_mihoyo_api() is None
    compat.reset_mihoyo_compat_warnings()
    with warnings.catch_warnings(record=True) as seen:
        warnings.simplefilter("always", DeprecationWarning)
        previous = models.GsUser
        assert previous is models.GsUser
        notices = [x for x in seen if x.category is DeprecationWarning and "core_mihoyo.api.GsUser" in str(x.message)]
        assert len(notices) == 1
    assert "core_mihoyo" in compat.get_legacy_conflict_provides()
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
        result = compat.resolve_mihoyo_sub_symbol(
            __name__, "public.roles", "key", "core_mihoyo.api.public.roles.key", lambda: None
        )
        assert result is provider.public.roles.key
    finally:
        meta.unregister_meta_plugin(name)
        del provider.GsUser, provider.public
    assert models.GsUser is previous and compat.get_core_mihoyo_api() is None
    if side == "loader":
        assert tuple(sayu_compat.active_account_routes()) == private
    return {"notices": len(notices), "restored": True, "deadline": compat.MIHOYO_DEPRECATION_DEADLINE}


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
        snapshot = inspect_registry(source, name, provider)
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
        snapshot["compat"] = inspect_compat(name, provider, side)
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
        from gsuid_core.server import GsServer
        from gsuid_core.gss import gss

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
        assert gss.cached_import(*primary) is initial
        assert primary[0] not in sys.modules and peer[0] not in sys.modules
        try:
            gss.cached_import(*peer)
        except ValueError as exc:
            assert str(exc) == "fixture failure"
        else:
            raise AssertionError("failed module was cached")
        Path("retry").touch()
        restored = gss.cached_import(*peer)
        assert gss.cached_import(*peer) is restored
        if side == "loader":
            from port_errors import Unsupported

            namespace = sys.modules[f"plugins.{name}"]
            with management_scope(writable=True):
                runtime.load(source, name)
            assert sys.modules[f"plugins.{name}"] is namespace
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
            "class": [GsServer.__module__, GsServer.__qualname__],
        }
    finally:
        loop.close()


def observe(side, worker, locks, source):
    sys.addaudithook(offline)
    if side == "native":
        sys.path.insert(0, str(Path.cwd()))
        from gsuid_core import server

        assert source == server.PLUGIN_PATH
    else:
        sys.path.insert(0, str(worker))
        import sayu_compat
        from plugin_runtime import PluginRuntime, module_entries

    cases = {}
    for key, lock in locks.items():
        name = lock["package"]
        if side == "loader":
            private = Path.cwd() / "data" / key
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
        entries = api.load_dir_plugins(path / name, "plugins", nest=True)
        assert api.load_plugin(name) == api.load_plugin(path) == entries
        assert api.load_plugin(path, dev_mode=True) == api.load_dir_plugins(
            path / name, "plugins", nest=True, dev_mode=True
        )
        assert (
            server.GsServer.load_dir_plugins(api, path / name, "plugins", nest=True)
            == entries
        )
        if side == "loader":
            assert module_entries(source, name) == [(n, p) for n, p, _ in entries]
            assert server.GsServer.resolve_plugin_path(name) == path
        cases[key] = {
            "owner": name,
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
