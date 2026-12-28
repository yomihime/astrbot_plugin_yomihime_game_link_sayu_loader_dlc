"""Compare plugin retirement in the reference ASGI lifespan and packaged worker."""

import argparse
import asyncio
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from unittest.mock import patch

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from build_local import ROOT, worker_archive
from contracts.support import reference as current_reference
from contracts.support.native_contract import REFERENCE_COMMIT, copy_reference, offline

PROBE = "shutdown_probe"


async def native():
    sys.addaudithook(offline)
    sys.path.insert(0, str(Path.cwd()))
    from gsuid_core.utils.database.base_models import init_database

    await init_database()
    from gsuid_core.app_life import app, lifespan
    from gsuid_core.server import GsServer

    server = GsServer()
    for module in server.load_plugin(Path.cwd() / "gsuid_core/plugins" / PROBE):
        server.cached_import(*module)

    async def idle():
        pass

    with ExitStack() as stack:
        # Disable unrelated host maintenance; keep real application teardown,
        # scheduler, hook runner and shutdown signal throughout the comparison.
        for target in (
            "gsuid_core.utils.playwright_autofix.ensure_chromium",
            "gsuid_core.webconsole.setup_frontend.setup_frontend_b",
            "gsuid_core.utils.download_resource.download_core.check_speed",
        ):
            stack.enter_context(patch(target, idle))
        async with lifespan(app):
            await asyncio.sleep(0)


def compare(reference, python, output, *, current=False):
    source = ROOT / "tests/shutdown_fixture" / PROBE
    archive = worker_archive({"package": PROBE, "prefix": "probe"}, offline=True)
    result = {
        "worker_sha256": hashlib.sha256(archive).hexdigest(),
        "reference": current_reference.COMMIT if current else REFERENCE_COMMIT,
    }
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        pyz = root / "worker.pyz"
        pyz.write_bytes(archive)
        for mode in ("native", "loader"):
            work = root / mode
            work.mkdir()
            if mode == "native":
                if current:
                    result.update(current_reference.copy_reference(reference, work))
                else:
                    copy_reference(reference, work)
                shutil.copytree(source, work / "gsuid_core/plugins" / PROBE)
                cmd = [sys.executable, "-IB", "-X", "utf8", __file__, "--native"]
            else:
                shutil.copytree(source, work / "plugins" / PROBE)
                cmd = [
                    str(python),
                    "-IB",
                    "-X",
                    "utf8",
                    str(pyz),
                    str(work / "plugins"),
                    str(work / "data"),
                ]
            previous = []
            result[mode] = []
            for _ in range(2):
                env = {
                    k: v
                    for k, v in os.environ.items()
                    if k.upper()
                    in {"SYSTEMROOT", "WINDIR", "PROCESSOR_ARCHITECTURE", "LANG"}
                }
                env.update(TMP=str(work), TEMP=str(work), TMPDIR=str(work))
                completed = subprocess.run(
                    cmd,
                    input=b"",
                    stdout=subprocess.PIPE,
                    cwd=work,
                    env=env,
                    timeout=50,
                    check=True,
                )
                if mode == "loader":
                    frame = completed.stdout
                    assert int.from_bytes(frame[:4], "big") == len(frame) - 4
                    ready = json.loads(frame[4:])
                    assert ready.get("ready") and ready["failed_modules"] == 0, ready
                (trace,) = work.rglob("shutdown-trace.jsonl")
                events = [
                    json.loads(row) for row in trace.read_text("utf8").splitlines()
                ]
                assert events[: len(previous)] == previous
                current = events[len(previous) :]
                previous = events
                assert current[:2] == [["import", False], ["startup", False]]
                assert sorted(current[2:]) == sorted(
                    [
                        [name, True]
                        for name in (
                            "scheduler stopped",
                            "waiter finished",
                            "shutdown",
                            "joined",
                        )
                    ]
                )
                assert current[-1] == ["joined", True]
                result[mode].append(current)
    # The event loop may wake the waiter before or after scheduler shutdown.
    output.write_text(json.dumps(result, indent=2), encoding="utf8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--native", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--reference", type=Path)
    parser.add_argument("--current", action="store_true", help="compare against the current native release")
    parser.add_argument("--python", type=Path, default=Path(sys.executable))
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.native:
        asyncio.run(native())
    elif args.output:
        default = current_reference.REFERENCE if args.current else ROOT / ".sayu-local/reference"
        compare((args.reference or default).resolve(), args.python.resolve(), args.output, current=args.current)
    else:
        parser.error("--output is required")
