"""Compare public discovery for pinned sources and cached imports of an isolated test plugin."""

import argparse
import asyncio
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from native_contract import REFERENCE_COMMIT, ROOT, copy_reference, offline  # noqa: E402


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


def observe_imports(side, worker, source):
    loop = asyncio.new_event_loop() if side == "loader" else None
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
        from gsuid_core.server import GsServer
        from gsuid_core.gss import gss

        assert type(gss) is GsServer and GsServer() is gss
        assert GsServer.bot_connect_def is gss.bot_connect_def
        assert (
            gss.load_plugin("MissingFixturePackage")
            == "❌ 插件MissingFixturePackage不存在!"
        )
        declarations = gss.load_plugin(name)
        assert declarations == gss.load_plugin(source / name)
        primary, peer = declarations
        if side == "native":
            gss._import_module_list(declarations)
        else:
            with management_scope(writable=True):
                runtime.load(source, name)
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
        if loop is not None:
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
    parser.add_argument(
        "--reference", type=Path, default=ROOT / ".sayu-local/reference"
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--worker", type=Path)
    parser.add_argument("--worker-sha256")
    parser.add_argument("--game", choices=("starrail", "genshin", "waves"))
    parser.add_argument(
        "--imports",
        action="store_true",
        help="exercise public imports and the generation cache with a local plugin",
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
        result = (
            observe_imports(args.side, worker, args.source)
            if args.imports
            else observe(args.side, worker, locks, args.source)
        )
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
                    if args.imports:
                        stage_import_probe(source)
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
                if args.imports:
                    cmd.append("--imports")
                subprocess.run(cmd, cwd=work, check=True, timeout=120)
                result[side] = json.loads(output.read_bytes())
        if result["native"] != result["loader"]:
            raise AssertionError("ordered package declarations differ")
    args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf8")


if __name__ == "__main__":
    main()
