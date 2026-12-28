"""Compare get_res_path from a pinned native module and an exact worker archive.

    python tests/contracts/storage/data_path_contract.py --worker WORKER.pyz --worker-sha256 SHA \
        --python PRIVATE_PYTHON --output RECEIPT.json

The receipt is written before reporting any mismatch, including a baseline failure.
"""

import argparse
from contextlib import chdir
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.native_contract import REFERENCE_COMMIT, ROOT, offline  # noqa: E402


NATIVE_BLOB = "ec7c4d60ca667c346b6a59c58873aedd6b1097c2"
PAYLOAD = b"private resource fixture\n"


def snapshot(get_path, resources, generation, *, loader, first):
    ordinary = {}
    representation = {}
    isolation = {}
    requests = []

    def record_read(*args):
        requests.append(True)
        raise AssertionError("local path lookup requested a published asset")

    if loader:
        import resource_demand

    def lookup(arg):
        if not loader:
            return get_path(arg)
        scope = resource_demand._scope
        token = scope.set(
            SimpleNamespace(
                owner=SimpleNamespace(ensure=record_read, ensure_collection=record_read)
            )
        )
        try:
            return get_path(arg)
        finally:
            scope.reset(token)

    def observe(name, arg):
        try:
            returned = lookup(arg)
        except (ValueError, OSError) as exc:
            ordinary[name] = {"error": type(exc).__name__}
            return
        p = Path(returned)
        ordinary[name] = {
            "target": p.resolve().relative_to(resources).as_posix(),
            "kind": "file" if p.is_file() else "directory" if p.is_dir() else "missing",
        }
        if p.is_file():
            ordinary[name]["contents"] = hashlib.sha256(p.read_bytes()).hexdigest()
        representation[name] = p.is_absolute()
        return p

    nested = resources / "plugin" / "saves"
    nested.mkdir(parents=True, exist_ok=True)
    if first:
        with (nested / "record.json").open("xb") as existing:
            existing.write(PAYLOAD)
    expected_file = nested / "record.json"
    with chdir(nested):
        for name, arg in (
            ("root", None),
            ("empty_string", ""),
            ("empty_list", []),
            ("empty_parts", ["plugin", "", "saves"]),
            ("file_string", "plugin/saves/record.json"),
            ("file_segments", ["plugin", "saves", "record.json"]),
            ("file_absolute", expected_file),
            ("file_relative", Path("record.json")),
            ("directory_string", "plugin/saves"),
            ("directory_absolute", nested),
            ("directory_relative", Path(".")),
            ("new_directory", ["plugin", "pictures"]),
            ("new_directory_dotted", "plugin/cache.json"),
            ("new_relative_directory", Path("backups")),
            ("file_as_parent", ["plugin", "saves", "record.json", "child"]),
        ):
            observe(name, arg)
        held = observe("held_file", Path("record.json"))
    # A relative Path follows a subsequent chdir on native pathlib. The worker
    # binds its returned Path to the original private location for its lifetime.
    with chdir(generation):
        observe(
            "relative_into_profile", Path(os.path.relpath(expected_file, generation))
        )
        representation["held_still_points_to_record"] = (
            held is not None and held.resolve() == expected_file
        )
        # Both destinations here are inside throwaway sandbox directories.
        # Only Loader narrows get_res_path itself to its profile.
        for name, arg in (
            ("generation_relative", Path("local-only")),
            ("another_profile", generation.parent / "sibling" / "private.bin"),
            ("parent_escape", ["..", "outside-resources"]),
        ):
            try:
                r = Path(lookup(arg))
                isolation[name] = (
                    "profile" if r.resolve().is_relative_to(resources) else "outside"
                )
            except (OSError, ValueError):
                isolation[name] = "denied"
    assert expected_file.read_bytes() == PAYLOAD
    assert (generation.parent / "sibling" / "private.bin").read_bytes() == b"sibling"
    return dict(
        ordinary=ordinary,
        representation=representation,
        isolation=isolation,
        demand_reader_calls=len(requests),
    )


def run_child(args):
    generation = Path.cwd()
    profile = generation.parent / "profile"
    sys.addaudithook(offline)
    loader = args.worker is not None
    if loader:
        sys.path.insert(0, str(args.worker))
        import game_profile
        from worker_storage import install_write_guard
        from sayu_compat import install

        install_write_guard(generation, profile)
        install(
            game_profile.PACKAGE, game_profile.PREFIX, profile, source_root=generation
        )
        from gsuid_core.data_store import get_res_path
    else:
        source = generation.parent / "gsuid_core" / "data_store.py"
        spec = importlib.util.spec_from_file_location("gsuid_core.data_store", source)
        core_store = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(core_store)
        get_res_path = core_store.get_res_path
    resources = Path(get_res_path()).resolve()
    rows = snapshot(
        get_res_path, resources, generation, loader=loader, first=args.phase == 1
    )
    (generation / f"phase-{args.phase}.json").write_text(
        json.dumps(rows), encoding="utf8"
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--reference", type=Path, default=ROOT / ".sayu-local/reference"
    )
    parser.add_argument("--worker", type=Path)
    parser.add_argument("--worker-sha256")
    parser.add_argument("--python", type=Path, help="worker interpreter")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--phase", type=int, choices=(1, 2), help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.phase:
        run_child(args)
        return
    if not all((args.worker, args.worker_sha256, args.python, args.output)):
        parser.error("worker archive, SHA256, Python and output are required")
    archive = args.worker.resolve()
    actual_sha = hashlib.sha256(archive.read_bytes()).hexdigest()
    if actual_sha != args.worker_sha256:
        raise ValueError("worker hash mismatch")
    native_source = (args.reference / "gsuid_core/data_store.py").read_bytes()
    if (
        hashlib.sha1(
            f"blob {len(native_source)}\0".encode() + native_source
        ).hexdigest()
        != NATIVE_BLOB
    ):
        raise ValueError("reference blob mismatch")
    report = dict(
        reference=REFERENCE_COMMIT, native_blob=NATIVE_BLOB, worker_sha256=actual_sha
    )
    with tempfile.TemporaryDirectory(prefix="private-paths-") as directory:
        for mode in ("native", "loader"):
            sandbox = Path(directory) / mode
            generation = sandbox / "generation"
            generation.mkdir(parents=True)
            (sandbox / "sibling").mkdir()
            (sandbox / "sibling/private.bin").write_bytes(b"sibling")
            command = [sys.executable, "-IB", str(Path(__file__).resolve())]
            if mode == "native":
                code_dir = sandbox / "gsuid_core"
                code_dir.mkdir()
                (code_dir / "data_store.py").write_bytes(native_source)
            else:
                command[0] = str(args.python.resolve())
                command.extend(["--worker", str(archive)])
            rows = []
            for phase in (1, 2):
                subprocess.run(
                    [*command, "--phase", str(phase)], cwd=generation, check=True
                )
                rows.append(
                    json.loads((generation / f"phase-{phase}.json").read_bytes())
                )
            report[mode] = rows
    differences = []
    for phase, (native, loader) in enumerate(
        zip(report["native"], report["loader"]), 1
    ):
        for case, expected in native["ordinary"].items():
            if expected != loader["ordinary"][case]:
                differences.append([phase, case])
        if set(loader["isolation"].values()) != {"denied"}:
            differences.append([phase, "profile_isolation"])
        if not all(loader["representation"].values()):
            differences.append([phase, "stable_absolute_location"])
        if loader["demand_reader_calls"] != 0:
            differences.append([phase, "unexpected_published_asset_lookup"])
    report["differences"] = differences
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")
    if differences:
        raise SystemExit(f"path differences: {differences}")


if __name__ == "__main__":
    main()
