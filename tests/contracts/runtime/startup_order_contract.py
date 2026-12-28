"""Observe the scheduler from plugin hooks in the native ASGI lifespan and worker."""

import argparse
import ast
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
from threading import Timer
from unittest.mock import patch
from zipfile import ZipFile

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from build_local import worker_archive  # noqa: E402
from contracts.support.reference import COMMIT as REFERENCE_COMMIT, MANIFEST_BLOBS, REFERENCE, copy_reference  # noqa: E402
from contracts.support.native_contract import ROOT, offline  # noqa: E402

PROBE = ROOT / "tests/startup_fixture/startup_probe"
EXPECTED = [
    ["before", False],
    ["sync", False],
    ["start", True],
    ["ordinary finished", True],
    ["shutdown", False],
]
MANUAL = [*EXPECTED[:2], ["manually started", True], *EXPECTED[2:]]


async def native():
    sys.addaudithook(offline)
    sys.path.insert(0, str(Path.cwd()))
    from gsuid_core.core import serve

    async def idle():
        pass

    async def run_app(server):
        # Replace only the network listener and external setup work. Native
        # discovery and the startup clock run before the ASGI lifespan.
        app = server.config.app
        probe, = (mod for name, mod in sys.modules.items() if name.endswith("." + PROBE.name))
        with ExitStack() as stack:
            for target in (
                "gsuid_core.utils.playwright_autofix.ensure_chromium",
                "gsuid_core.webconsole.setup_frontend.setup_frontend_b",
                "gsuid_core.utils.download_resource.download_core.check_speed",
            ):
                stack.enter_context(patch(target, idle))
            async with app.router.lifespan_context(app):
                await asyncio.wait_for(probe.finished.wait(), 10)

    with patch.object(sys, "argv", [sys.argv[0]]), patch("uvicorn.Server.serve", run_app):
        await serve()


def trace(work):
    (filename,) = work.rglob("order.jsonl")
    return [json.loads(line) for line in filename.read_text("utf8").splitlines()]


def loader(work, plugin, exe, env, *, cancel, worker, manual=False):
    source = work / "plugins"
    shutil.copytree(PROBE, source / plugin)
    if cancel:
        (source / plugin / "cancel-on-start").touch()
    if manual:
        (source / plugin / "manual-start").touch()
    cmd = [str(exe), "-IB", "-X", "utf8", str(worker), str(source), str(work / "data")]
    received = {"worker_sha256": hashlib.sha256(worker.read_bytes()).hexdigest()}
    if cancel:
        proc = subprocess.run(
            cmd, cwd=work, env=env, input=b"", capture_output=True, timeout=60
        )
        assert proc.returncode and not proc.stdout and b"CancelledError" in proc.stderr
    else:
        with subprocess.Popen(
            cmd, cwd=work, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE
        ) as proc:
            watchdog = Timer(60, proc.kill)
            watchdog.start()
            try:
                size = int.from_bytes(proc.stdout.read(4), "big")
                assert 0 < size <= 65536
                frame = json.loads(proc.stdout.read(size))
                assert frame["ready"] and frame["failed_modules"] == 0
                received["at_ready"] = trace(work)
                assert received["at_ready"] == (MANUAL if manual else EXPECTED)[:-1]
                proc.communicate(timeout=30)
                assert proc.returncode == 0
            finally:
                watchdog.cancel()
                if proc.poll() is None:
                    proc.kill()
    received["hooks"] = trace(work)
    return received


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--reference", type=Path, default=REFERENCE
    )
    parser.add_argument("--python", type=Path, default=Path(sys.executable))
    parser.add_argument("--worker", type=Path)
    parser.add_argument("--worker-sha256")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--native", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.native:
        asyncio.run(native())
        return
    if not args.output:
        parser.error("--output required")
    result = {"reference": REFERENCE_COMMIT}
    with tempfile.TemporaryDirectory(prefix="sayu-start-order-") as tmp:
        plugin = PROBE.name
        if args.worker is None:
            worker = Path(tmp) / "worker.pyz"
            worker.write_bytes(
                worker_archive({"package": plugin, "prefix": "probe"}, offline=True)
            )
        else:
            worker = args.worker.resolve()
            if hashlib.sha256(worker.read_bytes()).hexdigest() != args.worker_sha256:
                parser.error("use the packaged worker's exact --worker-sha256")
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
        for key in ("native", PROBE.name, "cancel_probe", "manual_native", "manual_probe"):
            work = Path(tmp) / key
            work.mkdir()
            env = {
                k: v
                for k, v in os.environ.items()
                if k.upper()
                in {"SYSTEMROOT", "WINDIR", "PROCESSOR_ARCHITECTURE", "LANG"}
            }
            env.update(TMP=str(work), TEMP=str(work), TMPDIR=str(work))
            if key in ("native", "manual_native"):
                result["sources"] = copy_reference(args.reference.resolve(), work)
                assert result["sources"]["verified_blobs"] == MANIFEST_BLOBS
                shutil.copytree(PROBE, work / "gsuid_core/plugins" / PROBE.name)
                if key == "manual_native":
                    (work / "gsuid_core/plugins" / PROBE.name / "manual-start").touch()
                subprocess.run(
                    [sys.executable, "-IB", "-X", "utf8", __file__, "--native"],
                    cwd=work,
                    env=env,
                    check=True,
                    timeout=60,
                )
                result[key] = trace(work)
            else:
                result[key] = loader(
                    work,
                    plugin,
                    args.python.resolve(),
                    env,
                    cancel=key == "cancel_probe",
                    manual=key == "manual_probe",
                    worker=worker,
                )
        assert result["native"] == result[PROBE.name]["hooks"] == EXPECTED
        assert result["manual_native"] == result["manual_probe"]["hooks"] == MANUAL
        assert result["cancel_probe"]["hooks"] == [
            *EXPECTED[:3],
            ["peer cancelled", True],
            EXPECTED[-1],
        ]
    args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf8")


if __name__ == "__main__":
    main()
