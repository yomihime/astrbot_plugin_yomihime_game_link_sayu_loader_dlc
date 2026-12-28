"""Compare SDK command probes in independent native and Loader processes."""

import argparse
import asyncio
import json
import subprocess
import sys
import tempfile
from contextlib import chdir, contextmanager
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from contracts.support.reference import COMMIT, REFERENCE, copy_reference


@contextmanager
def refused():
    from port_errors import Unsupported

    try:
        yield
    except Unsupported:
        return
    raise AssertionError("private operation unexpectedly succeeded")


def compare_archive(entry, observe, description, *, switch="--sdk-tools", build=None):
    """Verify the archive in both children, even when the parent builds it locally."""
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--loader-python", type=Path, default=Path(sys.executable))
    parser.add_argument("--archive", type=Path, required=build is None)
    parser.add_argument("--archive-sha256", required=build is None)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--reference", type=Path, default=REFERENCE)
    parser.add_argument("--child", choices=("native", "loader"), help=argparse.SUPPRESS)
    parser.add_argument(switch, dest="enabled", action="store_true")
    args = parser.parse_args()
    if args.archive:
        archive = args.archive.resolve()
        digest = sha256(archive.read_bytes()).hexdigest()
        if digest != args.archive_sha256:
            parser.error("archive hash mismatch")
    elif args.child or args.archive_sha256:
        parser.error("--archive and --archive-sha256 must be supplied together")

    if args.child:
        report = asyncio.run(observe(args.child, archive, args.enabled))
    else:
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            manifest = copy_reference(args.reference.resolve(), root / "native")
            (root / "loader").mkdir()
            if not args.archive:
                archive = root / "worker.pyz"
                archive.write_bytes(build())
                digest = sha256(archive.read_bytes()).hexdigest()
            report = {"reference": COMMIT, "worker_sha256": digest}
            if build is not None:
                report["manifest"] = manifest
            for kind, exe in (("native", sys.executable), ("loader", args.loader_python.resolve())):
                output = root / (kind + ".json")
                subprocess.run(
                    [
                        exe,
                        "-IB",
                        "-X",
                        "utf8",
                        str(Path(entry).resolve()),
                        "--child",
                        kind,
                        "--archive",
                        archive,
                        "--archive-sha256",
                        digest,
                        "--output",
                        output,
                        *([switch] if args.enabled else []),
                    ],
                    cwd=root / kind,
                    check=True,
                    timeout=120,
                )
                report[kind] = json.loads(output.read_bytes())
    args.output.write_text(json.dumps(report, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    if not args.child and report["native"] != report["loader"]:
        left, right = report["native"], report["loader"]
        changed = [
            k for k in left.keys() | right.keys() if k not in left or k not in right or left[k] != right[k]
        ]
        raise AssertionError(f"native and Loader observations differ in {sorted(changed)}")


def compare_storage(run, description, message):
    """Run a private store in a fresh directory, including its native oracle by default."""
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--worker", type=Path, required=True)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--loader-only", action="store_true")
    args = parser.parse_args()
    archive = args.worker.resolve()
    args.work.mkdir(parents=True, exist_ok=True)
    with (
        tempfile.TemporaryDirectory(dir=args.work.resolve()) as folder,
        chdir(folder),
        patch.object(tempfile, "tempdir", folder),
    ):
        asyncio.run(run(archive, Path(folder), args.loader_only))
    print(message, "(worker only)" if args.loader_only else "(including native comparison)")
