"""Same-input worker and reference runs in fresh, verified, offline processes."""

import argparse
import asyncio
from hashlib import sha256
from importlib.util import find_spec
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

from contracts.support.reference import COMMIT, REFERENCE, copy_reference


def isolated_env(work):
    env = {k: v for k, v in os.environ.items() if k.upper() in {"SYSTEMROOT", "WINDIR", "PATH"}}
    env.update(TEMP=str(work), TMP=str(work), TMPDIR=str(work), HOME=str(work), USERPROFILE=str(work))
    return env


def compare(entry, exercise, description, *, optional=None):
    """When optional dependencies matter, compare both the full and minimal workers."""
    sides = ("native", "loader_sdk", "loader") if optional else ("native", "loader")
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--worker", type=Path, required=True)
    parser.add_argument("--worker-sha256", required=True)
    parser.add_argument("--loader-python", type=Path, default=Path(sys.executable))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--side", choices=sides, help=argparse.SUPPRESS)
    args = parser.parse_args()
    worker = args.worker.resolve()
    if sha256(worker.read_bytes()).hexdigest() != args.worker_sha256:
        parser.error("worker fingerprint mismatch")
    if args.side:
        if args.side == "loader" and optional:
            missing = [key for key, (name, _) in optional.items() if find_spec(name) is None]
            args.output.with_suffix(".missing").write_text(json.dumps(missing), encoding="utf8")
        report = asyncio.run(exercise(args.side, worker))
    else:
        report = {"reference": COMMIT, "worker_sha256": args.worker_sha256}
        timestamp = str(time.time())
        with TemporaryDirectory(prefix="sayu-pair-") as tmp:
            for side in sides:
                work = Path(tmp) / side
                work.mkdir()
                if side == "native":
                    report.update(copy_reference(REFERENCE, work))
                exe = args.loader_python.resolve() if side == "loader" else sys.executable
                output = work / "observed.json"
                env = dict(isolated_env(work), SAYU_FIXTURE_TIMESTAMP=timestamp)
                subprocess.run([exe, "-IB", "-X", "utf8", str(Path(entry).resolve()), "--worker", worker,
                                "--worker-sha256", args.worker_sha256, "--output", output, "--side", side],
                               cwd=work, check=True, env=env, timeout=120)
                report[side] = json.loads(output.read_bytes())
                if side == "loader" and optional:
                    report["missing_dependencies"] = json.loads(output.with_suffix(".missing").read_bytes())
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")
    if args.side:
        return
    for side in sides[1:]:
        expected, actual = report["native"].copy(), report[side]
        if side == "loader" and optional:
            for name in report["missing_dependencies"]:
                expected[name] = optional[name][1]
        assert expected == actual, (side, [
            k for k in sorted(expected.keys() | actual.keys())
            if k not in actual or k not in expected or expected[k] != actual[k]
        ])
