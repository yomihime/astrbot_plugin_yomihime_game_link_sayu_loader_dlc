"""Locate the first ordinary package import gap in each pinned nested game archive."""

import argparse
import asyncio
import hashlib
import importlib.util
import inspect
import json
import os
from collections import Counter, deque
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import traceback
import zipfile
from urllib.parse import urlsplit
from urllib.request import url2pathname

ROOT = Path(__file__).resolve().parents[3]
if not __package__:
    sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "scripts")]

LOCAL = ROOT / ".sayu-local"


def route_manifest(triggers):
    """Compare expanded registrations as a multiset, independent of import order."""
    rows = []
    for service, trigger in triggers:
        callback = inspect.unwrap(trigger.func)
        rows.append({
            "service": service.name,
            "handler": callback.__module__ + "." + callback.__qualname__,
            "priority": service.priority,
            "permission": service.pm,
            "area": service.area,
            "mode": trigger.type,
            "keyword": trigger.keyword,
            "prefix": trigger.prefix,
            "block": trigger.block,
            "to_me": trigger.to_me,
            "aside": trigger.aside,
        })
    return sorted(rows, key=lambda row: json.dumps(row, sort_keys=True))


def registration_audit(compat):
    # The native runner imports just the game. The worker also hosts private
    # account services, registered separately from the game package.
    def counts(routes):
        return {
            "services": len({id(route.sv) for route in routes}),
            "handlers": len({inspect.unwrap(route.func) for route in routes}),
            "triggers": len(routes),
        }

    return {
        "package_routes": counts(compat._routes),
        "account_routes": counts(compat._account_routes),
        "package_manifest": route_manifest((r.sv, r) for r in compat._routes),
    }


def active_registrations(compat, runtime):
    """Copy live declarations before closing a generation removes its routes."""
    return {
        "registered": compat.registration_counts(),
        **registration_audit(compat),
        "lifecycle_registrations": {
            "before": len(runtime.before_hooks),
            "start": len(runtime.start_hooks),
            "shutdown": len(runtime.shutdown_hooks),
            "jobs": len(runtime.scheduler.get_jobs()),
        },
    }


def guard_files(source, roots, *, networking_guarded=False):
    """Reject mutating operations outside allowed temporary directories and network/process actions."""

    source_operations = Counter()
    writable_paths = deque(maxlen=128)

    def check(event, args):
        if event.startswith("socket.") and not networking_guarded:
            raise PermissionError(event)
        if event.startswith(
            (
                "subprocess.",
                "ctypes.",
                "os.spawn",
                "os.exec",
                "os.posix_spawn",
                "os.fork",
                "os.system",
                "os.startfile",
                "winreg.",
            )
        ):
            raise PermissionError(event)
        if event == "import" and len(args) > 1 and isinstance(args[1], str):
            native = Path(args[1])
            if native.suffix.lower() in {
                ".pyd",
                ".dll",
                ".so",
            } and native.resolve().is_relative_to(source):
                raise PermissionError("native extension in staged package")
        paths = ()
        if event == "open":
            path, _, flags = args
            if flags & (
                os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
            ):
                paths = (path,)
        elif event == "sqlite3.connect":
            if args[0] == ":memory:":
                return
            database = os.fsdecode(args[0])
            if database.startswith("file:"):
                uri = urlsplit(database)
                if uri.netloc or uri.fragment:
                    raise PermissionError("non-local SQLite URI")
                database = url2pathname(uri.path)
            paths = (database,)
        elif event in {
            "os.remove",
            "os.rmdir",
            "os.mkdir",
            "os.chmod",
            "os.utime",
            "os.truncate",
        }:
            paths = args[:1]
        elif event in {"os.rename", "os.link", "os.symlink"}:
            paths = args[:2]
        for raw in paths:
            if event == "open" and isinstance(raw, int):
                # os.fdopen wraps the handle from a preceding os.open. Accept
                # only a regular file still identifiable inside an allowed root.
                descriptor = os.fstat(raw)
                if descriptor.st_ino and stat.S_ISREG(descriptor.st_mode):
                    for item in reversed(tuple(writable_paths)):
                        try:
                            if any(
                                item.resolve().is_relative_to(root) for root in roots
                            ) and os.path.samestat(descriptor, item.stat()):
                                return
                        except OSError:
                            continue
            if not isinstance(raw, (str, bytes)):
                raise PermissionError(f"{event} requires an auditable path")
            path = Path(os.fsdecode(raw)).resolve()
            if path.is_relative_to(source):
                # pathlib.mkdir(exist_ok=True) issues a syscall even for an
                # already existing directory; this cannot create or change it.
                if event == "os.mkdir" and path.is_dir():
                    continue
                relative = path.relative_to(source).as_posix()
                source_operations[(event, relative)] += 1
            if not any(path.is_relative_to(root) for root in roots):
                raise PermissionError(f"{event} outside allowed temporary directories")
            if event == "open":
                writable_paths.append(path)

    sys.addaudithook(check)
    return source_operations


async def inspect_package(package, prefix, writable_source, lifecycle=False):
    work = Path.cwd()
    source = work / "plugins"
    data = work / "data"
    data.mkdir()
    sys.path.insert(0, str(work / "worker.pyz"))
    import platform
    from worker_architecture import configure_worker_architecture

    # The audit enters PluginRuntime directly, before entry.main would rebuild
    # the Windows process architecture in its deliberately minimal environment.
    configure_worker_architecture()
    machine = platform.machine()
    import game_profile
    import sayu_compat
    from plugin_runtime import PluginRuntime
    from service_settings import management_scope
    from worker_storage import install_offline_guard

    if (package, prefix, game_profile.RUNTIME_MODE) != (
        game_profile.PACKAGE, game_profile.PREFIX, "package"
    ):
        raise ValueError("audit profile differs from the packed worker")
    import_errors = []

    def record_error(name, exc):
        frames = [
            {
                "file": Path(frame.filename).relative_to(source).as_posix(),
                "line": frame.lineno,
            }
            for frame in traceback.extract_tb(exc.__traceback__)
            if Path(frame.filename).is_relative_to(source)
        ]
        import_errors.append(
            {
                "name": name,
                "type": type(exc).__name__,
                "detail": str(exc),
                "frames": frames,
            }
        )

    runtime = PluginRuntime(data, on_import_error=record_error)
    downloads = sayu_compat.install(package, prefix, data, source_root=source)
    if sys.platform == "win32" and importlib.util.find_spec("truststore"):
        # The pinned HTTP client binds Windows certificate APIs at import time.
        # Load the dependency before applying the offline plugin audit.
        importlib.import_module("truststore")
    install_offline_guard()
    operations = guard_files(
        source, (data, source) if writable_source else (data,), networking_guarded=True
    )
    phase = "startup" if lifecycle else "import"
    try:
        with management_scope(writable=True):
            if lifecycle:
                await runtime.start(source, package)
                try:
                    snapshot = active_registrations(sayu_compat, runtime)
                finally:
                    phase = "shutdown"
                    await runtime.stop()
            else:
                runtime.import_package(source, package)
                snapshot = active_registrations(sayu_compat, runtime)
    except Exception as exc:
        frames = [
            {
                "file": Path(frame.filename).relative_to(source).as_posix(),
                "line": frame.lineno,
            }
            for frame in traceback.extract_tb(exc.__traceback__)
            if Path(frame.filename).is_relative_to(source)
        ]
        row = {
            "status": phase + "_blocked",
            "type": type(exc).__name__,
            "detail": str(exc),
            "frames": frames,
            "partial_registrations": sayu_compat.registration_counts(),
            **registration_audit(sayu_compat),
        }
    else:
        row = {
            "status": "started_and_stopped" if lifecycle else "imported",
            **snapshot,
        }
        if lifecycle:
            row["migration_result"] = runtime.orm.report
            row["remaining_registrations"] = sayu_compat.registration_counts()
            if any(row["remaining_registrations"].values()):
                raise RuntimeError("stopped plugin still has registered routes")
    if import_errors and row["status"] in ("imported", "started_and_stopped"):
        row["status"] += "_with_module_errors"
    row["machine"] = machine
    row["modules"] = runtime.modules
    row["import_errors"] = import_errors
    row["failed_hook_phases"] = runtime.hook_errors
    row["downloads"] = downloads.mirror.diagnostics()
    from gsuid_core.logger import logger

    diagnostics = logger._diagnostics
    with diagnostics.lock:
        row["log_counts"] = dict(diagnostics.counts)
        row["recent_warnings_and_errors"] = [
            (level, site)
            for level, site in diagnostics.recent
            if level in ("WARNING", "ERROR", "CRITICAL")
        ]
    row["source_write_attempts"] = [
        {"event": event, "path": path, "count": count}
        for (event, path), count in sorted(operations.items())
    ]
    return row


def audit(writable_source, profile=None, lifecycle=False, *, worker=None, expected=None, local=LOCAL):
    from sayu_build.environments import selected
    from build_local import worker_archive

    local = local.resolve(strict=True)
    specs = json.loads((ROOT / "profiles/lock.json").read_bytes())
    report = {}
    for key, spec in specs.items():
        if profile is not None and key != profile:
            continue
        plugin = spec["package"]
        digest = spec["snapshot_sha256"]
        archive = local / "runtime" / f"{plugin}-{digest}.zip"
        exe, _ = selected(
            local / key, (ROOT / "profiles" / f"{key}-requirements.txt").read_bytes()
        )
        with tempfile.TemporaryDirectory(prefix="sayu-import-probe-") as tmp:
            work = Path(tmp)
            blob = worker.read_bytes() if worker else worker_archive(spec, offline=True)
            if worker and hashlib.sha256(blob).hexdigest() != expected:
                raise ValueError("worker digest mismatch")
            (work / "worker.pyz").write_bytes(blob)
            with archive.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                    raise ValueError("package digest mismatch")
                stream.seek(0)
                with zipfile.ZipFile(stream) as z:
                    z.extractall(work / "plugins")
            environment = {
                k: v
                for k, v in os.environ.items()
                if k.upper() in {"SYSTEMROOT", "WINDIR", "LANG"}
            }
            environment.update(TMP=tmp, TEMP=tmp, TMPDIR=tmp)
            try:
                child = subprocess.run(
                    [
                        exe,
                        "-I",
                        "-B",
                        "-X",
                        "utf8",
                        __file__,
                        "--package",
                        plugin,
                        "--prefix",
                        spec["prefix"],
                        *(["--writable-source"] if writable_source else []),
                        *(["--lifecycle"] if lifecycle else []),
                    ],
                    cwd=work,
                    env=environment,
                    capture_output=True,
                    timeout=180 if lifecycle else 45,
                    check=False,
                )
                if child.returncode:
                    row = {"status": "probe_exited", "exit_code": child.returncode}
                else:
                    row = json.loads(child.stdout.decode("utf-8").splitlines()[-1])
            except subprocess.TimeoutExpired:
                row = {"status": "probe_timeout"}
            report[key] = {
                "worker_sha256": hashlib.sha256(
                    (work / "worker.pyz").read_bytes()
                ).hexdigest(),
                "snapshot_sha256": digest,
                "requirements_sha256": hashlib.sha256(
                    (ROOT / "profiles" / f"{key}-requirements.txt").read_bytes()
                ).hexdigest(),
                "writable_staged_source": writable_source,
                **row,
            }
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--local", type=Path, default=LOCAL, help="Prepared environments and source archives")
    parser.add_argument(
        "--profile", choices=json.loads((ROOT / "profiles/lock.json").read_bytes())
    )
    parser.add_argument(
        "--writable-source",
        action="store_true",
        help="permit writes to the disposable source copy",
    )
    parser.add_argument("--package", help=argparse.SUPPRESS)
    parser.add_argument(
        "--lifecycle",
        action="store_true",
        help="also run real startup, migrations, scheduling and shutdown",
    )
    parser.add_argument("--prefix", help=argparse.SUPPRESS)
    parser.add_argument("--worker", type=Path)
    parser.add_argument("--worker-sha256")
    args = parser.parse_args()
    if bool(args.worker) != bool(args.worker_sha256) or (args.worker and not args.profile):
        parser.error("frozen observations require --profile, --worker and --worker-sha256")
    result = (
        asyncio.run(
            inspect_package(
                args.package, args.prefix, args.writable_source, args.lifecycle
            )
        )
        if args.package
        else audit(args.writable_source, args.profile, args.lifecycle,
                   worker=args.worker, expected=args.worker_sha256, local=args.local)
    )
    encoded = json.dumps(result, ensure_ascii=True)
    if args.output:
        args.output.write_text(encoded + "\n", encoding="utf-8")
    else:
        print(encoded)
