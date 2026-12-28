"""Compare SDK command probes in independent native and Loader processes."""

import argparse
import asyncio
from contextlib import contextmanager
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
import tempfile

from contracts.support.reference import COMMIT, REFERENCE, copy_reference


@contextmanager
def refused():
    from port_errors import Unsupported

    try:
        yield
    except Unsupported:
        return
    raise AssertionError("private operation unexpectedly succeeded")


def compare_archive(entry, observe, description):
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--loader-python", type=Path, default=Path(sys.executable))
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--archive-sha256", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--reference", type=Path, default=REFERENCE)
    parser.add_argument("--child", choices=("native", "loader"))
    parser.add_argument("--sdk-tools", action="store_true")
    args = parser.parse_args()
    archive = args.archive.resolve()
    digest = sha256(archive.read_bytes()).hexdigest()
    if digest != args.archive_sha256:
        parser.error("archive hash mismatch")
    if args.child:
        report = asyncio.run(observe(args.child, archive, args.sdk_tools))
    else:
        report = {"reference": COMMIT, "worker_sha256": digest}
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            copy_reference(args.reference.resolve(), root / "native")
            (root / "loader").mkdir()
            for kind, exe in (
                ("native", sys.executable),
                ("loader", args.loader_python.resolve()),
            ):
                output = root / (kind + ".json")
                subprocess.run(
                    [
                        str(exe),
                        "-IB",
                        "-X",
                        "utf8",
                        entry,
                        "--child",
                        kind,
                        "--archive",
                        str(archive),
                        "--archive-sha256",
                        digest,
                        "--output",
                        str(output),
                        *(["--sdk-tools"] if args.sdk_tools else []),
                    ],
                    cwd=root / kind,
                    check=True,
                    timeout=120,
                )
                report[kind] = json.loads(output.read_bytes())
        for section, value in report["native"].items():
            assert value == report["loader"][section], section
    args.output.write_text(
        json.dumps(report, ensure_ascii=False, sort_keys=True), encoding="utf-8"
    )
