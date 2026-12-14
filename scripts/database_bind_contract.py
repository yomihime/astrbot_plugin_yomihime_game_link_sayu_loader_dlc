"""Compare the same independent SQLModel plugin on a pinned native tree and a sealed worker."""

import argparse
import asyncio
from contextlib import nullcontext
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from current_reference import COMMIT, MANIFEST_BLOBS, REFERENCE, copy_reference
from native_contract import offline


FIXTURE = Path(__file__).resolve().parents[1] / "tests/database_fixture/DatabaseFixture/__init__.py"


async def phase(mode, worker, reopen):
    sys.addaudithook(offline)
    here = Path.cwd()
    loader = mode == "loader"
    if loader:
        sys.path.insert(0, str(worker))
        import sayu_compat
        from plugin_bindings import binding_scope
        from plugin_runtime import PluginRuntime
        from port_errors import Unsupported
        from service_settings import management_scope

        async def denied(call):
            try:
                await call
            except Unsupported:
                return
            raise AssertionError("expected a grant denial")

        source = here / "source"
        sayu_compat.install("DatabaseFixture", "fixture", here / "data", source_root=source,
                            runtime_mode="package")
        runtime = PluginRuntime(here / "data")
        with management_scope(writable=True):
            await runtime.start(source, "DatabaseFixture")
            assert len(runtime.modules) == 1 and not any(runtime.modules.values()), runtime.modules
            assert not runtime.hook_errors, runtime.hook_errors
            plugin = sys.modules[next(iter(runtime.modules))]
            models = plugin.MODELS
            async with runtime.orm.startup():
                from gsuid_core.utils.database import register_plugin_database
                from gsuid_core.utils.database.bind import run_migration_statements

                maker = models[0].async_maker
                await denied(run_migration_statements(object(), ["SELECT 1"]))
                await denied(asyncio.create_task(run_migration_statements(maker, ["SELECT 1"])))
                await denied(run_migration_statements(maker, [
                    "ATTACH DATABASE ':memory:' AS forbidden", "CREATE TABLE forbidden_tail(id INTEGER)",
                ]))
                async with models[0].engine.connect() as conn:
                    assert not (await conn.exec_driver_sql("PRAGMA table_info(forbidden_tail)")).all()

                for options in (dict(sqlite_path=here / "outside.db"),
                                dict(dsn="postgresql://localhost/fixture"),
                                dict(sqlite_path=Path(str(models[0].db_path) + "-wal"))):
                    try:
                        register_plugin_database("denied", **options)
                    except Unsupported:
                        pass
                    else:
                        raise AssertionError("out-of-scope database accepted")
    else:
        sys.path.insert(0, str(here))
        from gsuid_core.utils.database import base_models as base

        await base.init_database()
        from gsuid_core.utils.database import startup
        from gsuid_core.server import GsServer, core_start_before_execute, core_start_execute, core_shutdown_execute

        server = GsServer()
        entries = server.load_plugin(here / "gsuid_core/plugins/DatabaseFixture")
        assert isinstance(entries, list) and len(entries) == 1
        plugin = server.cached_import(*entries[0])
        models = plugin.MODELS
        await core_start_before_execute()
        await core_start_execute()
        assert not startup.has_pending_plugin_databases()
    assert len(plugin.STARTED) == 1 and plugin.STARTED[0]["cached"] == reopen
    first, second, Roles, _, Session, Entry, _ = models
    with binding_scope("owner", "fixture", True, writable=True) if loader else nullcontext():
        result = await plugin.exercise(models, reopen)
        result["startup"] = plugin.STARTED[0]
    if loader:
        from gsuid_core.utils.api.utils import cache_data

        @cache_data
        async def cached_owner(name, value):
            return value

        for actor, adapter, expected in (
            ("owner", "fixture", 1), ("other", "fixture", 2), ("owner", "different", 3)
        ):
            with binding_scope(actor, adapter, True, account_records=True):
                assert await cached_owner("same-key", -1 if reopen else expected) == expected
                assert await cached_owner("same-key", 0) == expected
        with binding_scope("owner", "fixture", True, uid_read=False):
            assert await cached_owner("same-key", 4) == 4

        for actor, adapter in (("other", "fixture"), ("owner", "different")):
            with binding_scope(actor, adapter, True, writable=True):
                assert await Roles.get_uid_by_game(actor, adapter) is None
                assert await Session.select_data_by_uid("222") is None
                assert await Entry.select_rows() == []

        with binding_scope("owner", "fixture", True, account_records=True):
            await denied(run_migration_statements(maker, ["SELECT 1"]))
            saved = await Session.select_data_by_uid("222")
            assert saved and saved.cookie == "fixture-only"
            await denied(Session.update_data("other", "fixture", cookie="foreign"))
            await denied(asyncio.create_task(cached_owner("same-key", 0)))

        with binding_scope("owner", "fixture", True, uid_write=True):
            assert await cached_owner("same-key", 5) == 5
            assert await Roles.get_uid_by_game("owner", "fixture") == "222"
            assert await Roles.insert_uid("owner", "fixture", "444") == 0
            assert await Roles.delete_uid("owner", "fixture", "444") == 0
            await denied(Session.select_data_by_uid("222"))
            await denied(Roles.get_uid_by_game("other", "fixture"))
            await denied(asyncio.create_task(Entry.select_rows()))
            try:
                register_plugin_database("runtime", sqlite_path=first.db_path.parent / "late.db")
            except Unsupported:
                pass
            else:
                raise AssertionError("registered without startup grant")
        factory = first.async_maker
        await runtime.stop()
        await denied(run_migration_statements(factory, ["SELECT 1"]))
        with binding_scope("owner", "fixture", True, writable=True):
            await denied(Entry.select_rows())
            await denied(cached_owner("same-key", 0))
            try:
                async with factory():
                    raise AssertionError("retired factory returned a session")
            except Unsupported:
                pass
        assert not first.initialized and not second.initialized
    else:
        await core_shutdown_execute()
        assert not first.initialized and not second.initialized
        await base.engine.dispose()
    assert plugin.SHUTDOWN == [True, False]
    result["shutdown"] = plugin.SHUTDOWN
    Path("result.json").write_text(json.dumps(result), "utf8")


def compare(args, script, fixture, loader_checks):
    digest = sha256(args.worker.read_bytes()).hexdigest()
    if digest != args.sha256:
        raise ValueError("worker hash mismatch")
    results = {}
    with tempfile.TemporaryDirectory(prefix="database-bind-") as root:
        for mode in ("native", "loader"):
            folder = Path(root) / mode
            folder.mkdir()
            if mode == "native":
                assert copy_reference(REFERENCE, folder)["verified_blobs"] == MANIFEST_BLOBS
            source = folder / ("gsuid_core/plugins" if mode == "native" else "source")
            target = source / fixture.parent.name / "__init__.py"
            target.parent.mkdir(parents=True)
            target.write_bytes(fixture.read_bytes())
            results[mode] = []
            for reopen in (False, True):
                python = args.loader_python if mode == "loader" else sys.executable
                subprocess.run([str(python), "-I", "-X", "utf8", "-B", str(Path(script).resolve()),
                                "--worker", str(args.worker.resolve()), "--sha256", digest,
                                "--child", mode, *(["--reopen"] if reopen else [])],
                               cwd=folder, check=True, timeout=75,
                               env={**os.environ, "PYTHONUTF8": "1"})
                assert target.read_bytes() == fixture.read_bytes()
                result = folder / "result.json"
                results[mode].append(json.loads(result.read_bytes()))
                result.unlink()
    assert results["native"] == results["loader"]
    args.output.write_text(json.dumps(dict(reference=COMMIT, worker_sha256=digest, **results,
        fixture_sha256=sha256(fixture.read_bytes()).hexdigest(), loader_only=loader_checks),
        indent=2), encoding="utf8")


def run_contract(script, fixture, observe, loader_checks):
    parser = argparse.ArgumentParser(description=observe.__doc__)
    parser.add_argument("--loader-python", type=Path, default=Path(sys.executable))
    parser.add_argument("--worker", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--child", choices=["native", "loader"])
    parser.add_argument("--reopen", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.child:
        if sha256(args.worker.read_bytes()).hexdigest() != args.sha256:
            raise ValueError("worker hash mismatch")
        asyncio.run(observe(args.child, args.worker, args.reopen))
    else:
        args.loader_python = args.loader_python.resolve()
        compare(args, script, fixture, loader_checks)


if __name__ == "__main__":
    run_contract(__file__, FIXTURE, phase, [
        "owner", "adapter", "credential", "private cache", "uid grant", "task", "late registration",
        "path confinement", "external DSN", "sidecar", "retirement", "migration factory", "migration SQL authorization",
    ])
