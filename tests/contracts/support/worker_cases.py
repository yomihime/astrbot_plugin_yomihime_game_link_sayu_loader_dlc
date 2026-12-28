"""Shared execution for isolated worker fixtures and two-sided observations."""

import argparse
import asyncio
from contextlib import chdir, contextmanager
from hashlib import sha256
import json
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

from contracts.cli import observe_child
from contracts.support.reference import COMMIT, REFERENCE, copy_reference


@contextmanager
def workspace(parser):
    """Resolve the archive before switching to a disposable fixture directory."""
    parser.paths("worker", "work")
    args = parser.parse_args()
    args.worker = args.worker.resolve()
    args.work.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.work.resolve()) as folder, chdir(folder):
        yield args, Path(folder)


def local_case(parser, exercise, *, hardlinks=False):
    if hardlinks:
        parser.add_argument("--hardlinks", action="store_true", help="Require filesystem hardlink support")
    with workspace(parser) as (args, folder):
        options = {"hardlinks": args.hardlinks} if hardlinks else {}
        asyncio.run(exercise(args.worker, folder, **options))
    return args


@contextmanager
def refused():
    from port_errors import Unsupported

    try:
        yield
    except Unsupported:
        return
    raise AssertionError("private operation unexpectedly succeeded")


def compare_storage(parser, run, message):
    """Run a private store in a fresh directory, including its native oracle by default."""
    parser.add_argument("--loader-only", action="store_true")
    with workspace(parser) as (args, folder), patch.object(tempfile, "tempdir", str(folder)):
        asyncio.run(run(args.worker, folder, args.loader_only))
    print(message, "(worker only)" if args.loader_only else "(including native comparison)")


def observe_sides(args, root, selector, options, *, environment=None, timeout=120):
    """Run in different directories and return the verified source and both observations."""
    manifest = copy_reference(args.reference.resolve(), root / "native")
    (root / "loader").mkdir()
    observed = {}
    loader = getattr(args, "loader_python", Path(sys.executable))
    for side, exe in (("native", sys.executable), ("loader", loader.resolve())):
        work = root / side
        observed[side] = observe_child(
            exe, selector, side, *options,
            output=root / (side + ".json"), cwd=work, timeout=timeout,
            env=environment(work) if environment else None,
        )
    return manifest, observed


def compare_worker(parser, exercise, *, links=False, environment=None, separate_python=True):
    """Compare the same operation with a native checkout and a verified archive."""
    parser.add_argument("--reference", type=Path, default=REFERENCE)
    parser.worker()
    if separate_python:
        parser.loader_python()
    if links:
        parser.add_argument("--links", action="store_true")
    parser.paths("output")
    parser.add_argument("--side", choices=("native", "loader"), help=argparse.SUPPRESS)
    args = parser.parse_args()
    worker = parser.verified_worker(args)
    options = {"links": args.links} if links else {}
    if args.side:
        report = asyncio.run(exercise(worker if args.side == "loader" else None, **options))
    else:
        flags = ["--worker", worker, "--worker-sha256", args.worker_sha256]
        if options.get("links"):
            flags.append("--links")
        with tempfile.TemporaryDirectory() as parent:
            manifest, sides = observe_sides(args, Path(parent), "--side", flags, environment=environment)
        assert_equal(sides["native"], sides["loader"])
        report = dict(reference=COMMIT, worker_sha256=args.worker_sha256, **options, **manifest, **sides)
    args.output.write_text(json.dumps(report, indent=2), encoding="utf8")


def assert_equal(expected, actual, path=()):
    """Identify the first differing field without printing private values."""
    if isinstance(expected, dict) and isinstance(actual, dict):
        for key in sorted(expected.keys() | actual.keys()):
            field = (*path, key)
            if key not in expected or key not in actual:
                raise AssertionError(f"unmatched field {'.'.join(field)}")
            assert_equal(expected[key], actual[key], field)
    elif expected != actual:
        raise AssertionError(f"different observation at {'.'.join(path)}")


def compare_archive(parser, observe, *, switch="--sdk-tools", build=None):
    """Verify the archive in both children, even when the parent builds it locally."""
    parser.loader_python()
    parser.add_argument("--archive", type=Path, required=build is None)
    parser.add_argument("--archive-sha256", required=build is None)
    parser.paths("output")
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
        with tempfile.TemporaryDirectory() as parent:
            root = Path(parent)
            if not args.archive:
                archive = root / "worker.pyz"
                archive.write_bytes(build())
                digest = sha256(archive.read_bytes()).hexdigest()
            flags = ["--archive", archive, "--archive-sha256", digest]
            if args.enabled:
                flags.append(switch)
            manifest, sides = observe_sides(args, root, "--child", flags)
            report = {"reference": COMMIT, "worker_sha256": digest, **sides}
            if build is not None:
                report["manifest"] = manifest
    args.output.write_text(json.dumps(report, ensure_ascii=False, sort_keys=True), encoding="utf8")
    if not args.child:
        assert_equal(report["native"], report["loader"])
