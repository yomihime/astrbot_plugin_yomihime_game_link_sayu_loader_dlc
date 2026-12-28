"""Exercise supervised restarts of a single plugin. No shell commands, listeners or host restart."""

import argparse
import asyncio
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[3]
if not __package__:
    sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "scripts")]

from contracts.support.reference import COMMIT, MANIFEST_BLOBS, REFERENCE, copy_reference  # noqa: E402
from contracts.support.native_contract import offline  # noqa: E402

FIXTURE = ROOT / "tests/lifecycle_fixture/LifecycleFixture/__init__.py"


async def native(last):
    sys.addaudithook(offline)
    sys.path.insert(0, str(Path.cwd()))
    from gsuid_core.supervisor import is_supervised
    from gsuid_core.utils.database import base_models
    from gsuid_core.aps import start_scheduler, shutdown_scheduler
    from gsuid_core.server import GsServer, core_start_before_execute, core_start_execute, core_shutdown_execute

    if not is_supervised():
        raise RuntimeError("requires a disposable supervised child")
    await base_models.init_database()
    server = GsServer()
    entry, = server.load_plugin(Path.cwd() / "gsuid_core/plugins/LifecycleFixture")
    plugin = server.cached_import(*entry)
    from gsuid_core.buildin_plugins.core_command.core_restart.restart import is_custom_restart_enabled

    if is_custom_restart_enabled():
        raise RuntimeError("custom restart is forbidden in this probe")
    await core_start_before_execute()
    await start_scheduler()
    await core_start_execute()
    if not last:
        # Supervised native shutdown exits this isolated interpreter with 51.
        await asyncio.sleep(8)
        raise AssertionError("native worker did not request supervisor restart")
    assert plugin.LOG.is_file()
    await shutdown_scheduler()
    await core_shutdown_execute()
    await base_models.engine.dispose()


def events(root):
    log = root / "fixture/events.jsonl"
    return [json.loads(line) for line in log.read_text("utf-8").splitlines()] if log.exists() else []


async def loader(root, worker, digest):
    sys.path.insert(0, str(ROOT / "tests"))
    from contracts.support.runtime_fixture import adapter

    data, source = root / "profile", root / "source.zip"
    with ZipFile(source, "w") as bundle:
        bundle.writestr("LifecycleFixture/__init__.py", FIXTURE.read_bytes())
    binding = (sys.executable, str(worker), digest, str(source), sha256(source.read_bytes()).hexdigest(), str(data))
    module = adapter(binding).Module("probe", None)
    resources = data / "resources"
    try:
        async with asyncio.timeout(80):
            await module.start()
            while not any(event == "ready" for event, _, _ in events(resources)):
                if module.recovery and module.recovery.done():
                    module.recovery.result()
                if module.supervisor.done():
                    module.supervisor.result()
                    raise AssertionError("supervisor exited")
                await asyncio.sleep(0.1)
            report = await module.exchange({"op": "inventory"})
            assert not any(report["modules"].values()) and not report["failed_hook_phases"]
            assert not report["failed_jobs"]
            process = module.process
            reply = await module.exchange(dict(
                event=dict(actor_id="tester", adapter_id="fixture", bot_self_id="bot", message_id="probe",
                           conversation_kind="direct", group_id=""),
                private_image=False, text="recycle", capability_id="query",
            ))
            assert reply == {"error": "missing_port"}, reply
            assert events(resources)[-1][0] == "user-request"
            assert not process.recycle_marker.exists()
    finally:
        await module.stop()
    assert module.process is None and module.supervisor is None
    assert module.recovery is None and module.retiring is None
    return resources


def compare(worker, digest):
    if sha256(worker.read_bytes()).hexdigest() != digest:
        raise ValueError("worker digest mismatch")
    with ZipFile(worker) as bundle:
        if b"PACKAGE = 'LifecycleFixture'" not in bundle.read("game_profile.py"):
            raise ValueError("build an offline worker for LifecycleFixture")
    with tempfile.TemporaryDirectory(prefix="restart-contract-") as folder:
        root = Path(folder)
        reference = root / "native"
        sources = copy_reference(REFERENCE, reference)
        assert sources["verified_blobs"] == MANIFEST_BLOBS
        target = reference / "gsuid_core/plugins/LifecycleFixture/__init__.py"
        target.parent.mkdir(parents=True)
        target.write_bytes(FIXTURE.read_bytes())
        codes = []
        for index, expected in enumerate([51, 51, 0]):
            child = subprocess.run(
                [sys.executable, "-IB", "-X", "utf8", str(Path(__file__).resolve()),
                 "--native", *(["--last"] if not expected else [])],
                cwd=reference, timeout=60, env={**os.environ, "GSUID_CORE_SUPERVISED": "1"},
            )
            codes.append(child.returncode)
            if child.returncode != expected:
                raise RuntimeError(f"native phase {index} returned {child.returncode}")
        assert target.read_bytes() == FIXTURE.read_bytes()
        result = dict(reference=COMMIT, sources=sources, native_exit_codes=codes, worker_sha256=digest,
                      fixture_sha256=sha256(FIXTURE.read_bytes()).hexdigest())
        for kind, resources in (("native", reference / "data"), ("loader", asyncio.run(loader(root, worker, digest)))):
            rows = events(resources)
            assert len(json.loads((resources / "core_restart_guard.json").read_bytes())) == 2
            started = [pid for phase, _, pid in rows if phase == "started"]
            stopped = [pid for phase, _, pid in rows if phase == "stopped"]
            assert len(set(started)) == len(started) == 3 and started == stopped, (kind, rows)
            if kind == "loader":
                for pid in started:
                    assert [event for event, _, owner in rows if pid == owner and event.startswith("router-")] == [
                        "router-open", "router-close"
                    ]
            result[kind] = [[phase, value, started.index(pid)] for phase, value, pid in rows
                            if not phase.startswith("router-") and phase != "user-request"]
            if kind == "loader":
                result["loader_only"] = [phase for phase, _, _ in rows if phase.startswith("router-")
                                         or phase == "user-request"]
        assert result["native"] == result["loader"], result
        assert [e[0] for e in result["loader"]] == [
            "started", "guard", "stopped", "returned", "started", "scheduled",
            "stopped", "returned", "started", "ready", "stopped"
        ]
        return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", type=Path)
    parser.add_argument("--sha256")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--native", action="store_true")
    parser.add_argument("--last", action="store_true")
    args = parser.parse_args()
    if args.native:
        asyncio.run(native(args.last))
    else:
        args.output.write_text(json.dumps(compare(args.worker.resolve(), args.sha256), indent=2), encoding="utf-8")
