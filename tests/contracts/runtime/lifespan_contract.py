"""Check ASGI startup ordering, cancellation and repeated shutdown signals."""

import argparse
import ast
import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from contextlib import ExitStack, contextmanager
from pathlib import Path
from threading import Timer
from unittest.mock import patch
from zipfile import ZipFile

from build_local import worker_archive
from contracts.cli import current_command
from contracts.support import reference as current_reference
from contracts.support.native_contract import REFERENCE_COMMIT, ROOT, copy_reference, offline

STARTUP = ROOT / "tests/startup_fixture/startup_probe"
SHUTDOWN = ROOT / "tests/shutdown_fixture/shutdown_probe"
EXPECTED = [
    ["before", False],
    ["sync", False],
    ["start", True],
    ["ordinary finished", True],
    ["shutdown", False],
]


MANUAL = [*EXPECTED[:2], ["manually started", True], *EXPECTED[2:]]


@contextmanager
def without_maintenance():
    """Keep the hook runner, lifespan and scheduler. Isolate external startup work."""

    async def idle():
        pass

    with ExitStack() as stack:
        for target in (
            "gsuid_core.utils.playwright_autofix.ensure_chromium",
            "gsuid_core.webconsole.setup_frontend.setup_frontend_b",
            "gsuid_core.utils.download_resource.download_core.check_speed",
        ):
            stack.enter_context(patch(target, idle))
        yield


async def native(probe):
    sys.addaudithook(offline)
    sys.path.insert(0, str(Path.cwd()))
    if probe == SHUTDOWN:
        from gsuid_core.utils.database.base_models import init_database

        await init_database()
        from gsuid_core.app_life import app, lifespan
        from gsuid_core.server import GsServer

        server = GsServer()
        for module in server.load_plugin(Path.cwd() / "gsuid_core/plugins" / probe.name):
            server.cached_import(*module)
        with without_maintenance():
            async with lifespan(app):
                await asyncio.sleep(0)
        return

    from gsuid_core.core import serve

    async def run_app(server):
        # Discovery and the startup clock run before the ASGI lifespan.
        app = server.config.app
        (plugin,) = (mod for name, mod in sys.modules.items() if name.endswith("." + probe.name))
        with without_maintenance():
            async with app.router.lifespan_context(app):
                await asyncio.wait_for(plugin.finished.wait(), 10)

    with patch.object(sys, "argv", [sys.argv[0]]), patch("uvicorn.Server.serve", run_app):
        await serve()


def trace(work, filename):
    (path,) = work.rglob(filename)
    return [json.loads(row) for row in path.read_text("utf8").splitlines()]


def check_ready(frame):
    size = int.from_bytes(frame[:4], "big")
    assert 0 < size == len(frame) - 4
    ready = json.loads(frame[4:])
    assert ready["ready"] and ready["failed_modules"] == 0, ready


def check_shutdown(cmd, work, env, *, packaged):
    previous = []
    runs = []
    for _ in range(2):
        completed = subprocess.run(
            cmd, input=b"", stdout=subprocess.PIPE, cwd=work, env=env, timeout=50, check=True
        )
        if packaged:
            check_ready(completed.stdout)
        events = trace(work, "shutdown-trace.jsonl")
        assert events[: len(previous)] == previous
        current = events[len(previous) :]
        previous = events
        assert current[:2] == [["import", False], ["startup", False]]
        # The waiter can wake before or after scheduler shutdown.
        assert sorted(current[2:]) == sorted(
            [name, True] for name in ("scheduler stopped", "waiter finished", "shutdown", "joined")
        )
        assert current[-1] == ["joined", True]
        runs.append(current)
    return runs


def check_startup(cmd, work, env, *, cancel, expected, worker):
    received = {"worker_sha256": hashlib.sha256(worker.read_bytes()).hexdigest()}
    if cancel:
        proc = subprocess.run(cmd, cwd=work, env=env, input=b"", capture_output=True, timeout=60)
        assert proc.returncode and not proc.stdout and b"CancelledError" in proc.stderr
    else:
        with subprocess.Popen(
            cmd, cwd=work, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE
        ) as proc:
            watchdog = Timer(60, proc.kill)
            watchdog.start()
            try:
                header = proc.stdout.read(4)
                size = int.from_bytes(header, "big")
                assert 0 < size <= 65536
                check_ready(header + proc.stdout.read(size))
                received["at_ready"] = trace(work, "order.jsonl")
                assert received["at_ready"] == expected[:-1]
                proc.communicate(timeout=30)
                assert proc.returncode == 0
            finally:
                watchdog.cancel()
                if proc.poll() is None:
                    proc.kill()
    received["hooks"] = trace(work, "order.jsonl")
    return received


def worker_fixture(parser, args, root, probe):
    if not args.worker:
        worker = root / "worker.pyz"
        worker.write_bytes(worker_archive({"package": probe.name, "prefix": "probe"}, offline=True))
        return worker, probe.name
    worker = parser.verified_worker(args)
    with ZipFile(worker) as archive:
        assignments = ast.parse(archive.read("game_profile.py")).body
    plugin = next(
        ast.literal_eval(stmt.value)
        for stmt in assignments
        if isinstance(stmt, ast.Assign)
        and isinstance(stmt.targets[0], ast.Name)
        and stmt.targets[0].id == "PACKAGE"
    )
    if not isinstance(plugin, str) or not plugin.isidentifier():
        raise ValueError("invalid worker package")
    return worker, plugin


def compare(parser, args, probe, root):
    worker, package = worker_fixture(parser, args, root, probe)
    reference = current_reference.REFERENCE if args.current else ROOT / ".sayu-local/reference"
    source = (args.reference or reference).resolve()
    result = {"reference": current_reference.COMMIT if args.current else REFERENCE_COMMIT}
    if probe == SHUTDOWN:
        result["worker_sha256"] = hashlib.sha256(worker.read_bytes()).hexdigest()
        cases = ("native", "loader")
    else:
        cases = ("native", probe.name, "cancel_probe", "manual_native", "manual_probe")

    for key in cases:
        work = root / key
        work.mkdir()
        env = {
            k: v
            for k, v in os.environ.items()
            if k.upper() in {"SYSTEMROOT", "WINDIR", "PROCESSOR_ARCHITECTURE", "LANG"}
        }
        env.update(TMP=str(work), TEMP=str(work), TMPDIR=str(work))
        packaged = key not in ("native", "manual_native")
        manual = key in ("manual_probe", "manual_native")
        cancel = key == "cancel_probe"
        if packaged:
            target = work / "plugins" / package
            cmd = [args.python.resolve(), "-IB", "-X", "utf8", worker, target.parent, work / "data"]
        else:
            if args.current:
                sources = current_reference.copy_reference(source, work)
                assert sources["verified_blobs"] == current_reference.MANIFEST_BLOBS
                if probe == STARTUP:
                    result["sources"] = sources
                else:
                    result.update(sources)
            else:
                copy_reference(source, work)
            target = work / "gsuid_core/plugins" / probe.name
            cmd = [sys.executable, *current_command(), "--native"]
        shutil.copytree(probe, target)
        if manual:
            (target / "manual-start").touch()
        if cancel:
            (target / "cancel-on-start").touch()

        if probe == SHUTDOWN:
            result[key] = check_shutdown(cmd, work, env, packaged=packaged)
        elif packaged:
            result[key] = check_startup(
                cmd, work, env, cancel=cancel, expected=MANUAL if manual else EXPECTED, worker=worker
            )
        else:
            subprocess.run(cmd, cwd=work, env=env, check=True, timeout=60)
            result[key] = trace(work, "order.jsonl")

    if probe == STARTUP:
        assert result["native"] == result[probe.name]["hooks"] == EXPECTED
        assert result["manual_native"] == result["manual_probe"]["hooks"] == MANUAL
        assert result["cancel_probe"]["hooks"] == [
            *EXPECTED[:3],
            ["peer cancelled", True],
            EXPECTED[-1],
        ]
    return result


def check_lifespan(parser, probe):
    parser.paths("reference", "output", required=False)
    parser.add_argument("--python", type=Path, default=Path(sys.executable))
    parser.add_argument("--native", action="store_true", help=argparse.SUPPRESS)
    if probe == SHUTDOWN:
        parser.add_argument(
            "--current", action="store_true", help="compare against the current native release"
        )
        parser.set_defaults(worker=None)
    else:
        parser.set_defaults(current=True)
        parser.paths("worker", required=False)
        parser.add_argument("--worker-sha256")
    args = parser.parse_args()
    if args.native:
        asyncio.run(native(probe))
        return
    if not args.output:
        parser.error("--output is required")
    with tempfile.TemporaryDirectory() as folder:
        result = compare(parser, args, probe, Path(folder))
    args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf8")


def run_startup_order(parser):
    check_lifespan(parser, STARTUP)


def run_shutdown_event(parser):
    check_lifespan(parser, SHUTDOWN)
