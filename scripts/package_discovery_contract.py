"""Compare public package discovery for the three locked source trees, without executing them."""

import argparse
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
                subprocess.run(cmd, cwd=work, check=True, timeout=120)
                result[side] = json.loads(output.read_bytes())
        if result["native"] != result["loader"]:
            raise AssertionError("ordered package declarations differ")
    args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf8")


if __name__ == "__main__":
    main()
