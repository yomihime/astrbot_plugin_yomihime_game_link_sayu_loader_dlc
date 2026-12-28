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

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.reference import COMMIT, MANIFEST_BLOBS, REFERENCE, copy_reference
from contracts.support.native_contract import offline


FIXTURE = Path(__file__).resolve().parents[3] / "tests/database_fixture/DatabaseFixture/__init__.py"


async def writer_queue(bind, owner):
    """Each concurrent invocation has its own owner context on the Loader."""
    from sqlalchemy import text
    from gsuid_core.utils.database.base_models import DatabaseWriteTimeout

    gate = bind.write_gate
    visits = []

    @bind.with_session
    async def decorated(cls, session):
        visits.append("decorated")

    async def writer(name):
        with owner():
            if name == "decorated":
                await decorated(None)
            elif name == "core":
                async with gate.hold(core=True, label=name):
                    visits.append(name)
            else:
                async with bind.write_session(label=name):
                    visits.append(name)

    async with gate.hold(core=False):
        queue = []
        for name in ("decorated", "explicit", "cancelled", "core"):
            queue.append(asyncio.create_task(writer(name)))
            await asyncio.sleep(0)
        queue[2].cancel()
        assert not visits
    completed = await asyncio.gather(*queue, return_exceptions=True)
    assert isinstance(completed[2], asyncio.CancelledError)
    assert visits == ["core", "decorated", "explicit"], visits
    assert completed[:2] + completed[3:] == [None] * 3

    with owner():
        try:
            async with bind.write_session(label="interrupt", budget_s=0.15) as session:
                await session.execute(text("INSERT INTO entry(value) VALUES ('interrupted')"))
                await session.execute(text(
                    "WITH RECURSIVE n(v) AS (VALUES(0) UNION ALL SELECT v+1 FROM n WHERE v<10000000) "
                    "SELECT sum(v) FROM n"
                ))
        except DatabaseWriteTimeout:
            pass
        else:
            raise AssertionError("explicit SQLite write budget did not interrupt SQL")
        async with bind.write_session(immediate=True) as session:
            assert not (await session.execute(text(
                "SELECT 1 FROM entry WHERE value='interrupted'"
            ))).all()
    return visits


async def write_failures(bind, owner):
    """Keep the write gate usable when a caller cancels or the driver stalls."""
    from unittest.mock import patch

    from aiosqlite import Connection
    from sqlalchemy import text
    from gsuid_core.utils.database.base_models import DatabaseWriteTimeout

    async def cancel_writer():
        with owner():
            async with bind.write_session() as session:
                await session.execute(text("INSERT INTO entry(value) VALUES ('cancelled')"))
                asyncio.get_running_loop().call_soon(asyncio.current_task().cancel)
                await asyncio.sleep(1)

    try:
        await asyncio.create_task(cancel_writer())
    except asyncio.CancelledError:
        pass
    else:
        raise AssertionError("write swallowed external cancellation")

    with owner():
        try:
            async with bind.write_session(budget_s=0.2) as session:
                await session.execute(text("INSERT INTO entry(value) VALUES ('rejected')"))
                try:
                    await asyncio.sleep(2)
                except asyncio.CancelledError:
                    raise ValueError("plugin cleanup") from None
        except ValueError as error:
            assert str(error) == "plugin cleanup"
        else:
            raise AssertionError("write swallowed plugin exception")

        pending = asyncio.Event()
        release = asyncio.Event()
        finished = asyncio.Event()
        overlap = []

        async def stall(driver):
            pending.set()
            try:
                await release.wait()
            finally:
                finished.set()

        def watch(method):
            async def invoke(driver):
                if pending.is_set() and not finished.is_set():
                    overlap.append(method.__name__)
                await method(driver)

            return patch.object(Connection, method.__name__, invoke)

        with patch.object(Connection, "interrupt", stall), watch(Connection.close), watch(Connection.rollback):
            held = None
            try:
                async with bind.write_session(budget_s=0.2) as session:
                    held = session
                    await session.execute(text("SELECT 1"))
                    await asyncio.sleep(8)
            except DatabaseWriteTimeout:
                assert pending.is_set() and not finished.is_set()
            else:
                raise AssertionError("stalled interrupt suppressed the write timeout")
            finally:
                release.set()
                if pending.is_set():
                    await asyncio.wait_for(finished.wait(), timeout=2)
                if held is not None:
                    await held.close()
            assert not overlap, f"driver operations overlapped an unfinished interrupt: {overlap}"

        async with bind.write_session(immediate=True) as session:
            assert not (await session.execute(text(
                "SELECT 1 FROM entry WHERE value IN ('cancelled', 'rejected')"
            ))).all()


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
    def owner():
        return binding_scope("owner", "fixture", True, writable=True) if loader else nullcontext()

    with owner():
        result = await plugin.exercise(models, reopen)
        result["startup"] = plugin.STARTED[0]
    result["writer_order"] = await writer_queue(first, owner)
    if not reopen:
        await write_failures(first, owner)
    if loader:
        from gsuid_core.utils.api.utils import cache_data
        from gsuid_core.utils.database import admin_api, csv_import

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
        with binding_scope("other", "fixture", True, uid_read=False):
            assert await cached_owner("same-key", 5) == 5
        with binding_scope("owner", "fixture", False, uid_read=False):
            assert await cached_owner("same-key", 6) == 6

        for actor, adapter in (("other", "fixture"), ("owner", "different")):
            with binding_scope(actor, adapter, True, writable=True):
                assert await Roles.get_uid_by_game(actor, adapter) is None
                assert await Session.select_data_by_uid("222") is None
                assert await Entry.select_rows() == []
                assert not (await admin_api.get_table_data("other:inventoryitem")).total

        with binding_scope("owner", "fixture", True, account_records=True):
            table = "other:inventoryitem"
            await denied(admin_api.get_table_data(table))
            await denied(admin_api.delete_record(table, 1))
            await denied(csv_import.import_table_csv(table, b"id,value\n1,other\n", "replace", table))
            await denied(run_migration_statements(maker, ["SELECT 1"]))
            saved = await Session.select_data_by_uid("222")
            assert saved and saved.cookie == "fixture-only"
            await denied(Session.update_data("other", "fixture", cookie="foreign"))
            await denied(asyncio.create_task(cached_owner("same-key", 0)))

        with binding_scope("owner", "fixture", True, plugin_data=True):
            await denied(admin_api.get_table_data("other:item_note"))
            await denied(csv_import.import_table_csv(
                "other:item_note", b"id,value\n1,other\n", "merge", "other:item_note"
            ))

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
        from sqlalchemy import inspect
        from gsuid_core.utils.database.models import CoreUser

        shared = inspect(CoreUser)
        with owner():
            classes = [admin_api.get_table_info(key).model_class for key in
                       ("inventoryitem", "entry", "other:item_note")]
            mappers = [inspect(cls) for cls in classes]
        await runtime.stop()
        assert inspect(CoreUser) is shared
        for cls, mapper in zip(classes, mappers):
            assert inspect(cls, raiseerr=False) is None and mapper not in mapper.registry.mappers
            table = mapper.local_table
            assert table.key not in table.metadata.tables
        await denied(run_migration_statements(factory, ["SELECT 1"]))
        with binding_scope("owner", "fixture", True, writable=True):
            await denied(Entry.select_rows())
            await denied(admin_api.get_table_data(table))
            await denied(admin_api.create_record(table, {"value": "retired"}))
            await denied(csv_import.import_table_csv(table, b"id,value\n1,old\n", "replace", table))
            await denied(cached_owner("same-key", 0))
            try:
                async with factory():
                    raise AssertionError("retired factory returned a session")
            except Unsupported:
                pass
        assert not first.initialized and not second.initialized
        if not reopen:
            sayu_compat.install("DatabaseFixture", "fixture", here / "data", source_root=source,
                                runtime_mode="package")
            replacement = PluginRuntime(here / "data")
            try:
                with management_scope(writable=True):
                    await replacement.start(source, "DatabaseFixture")
                    assert not replacement.hook_errors, replacement.hook_errors
                from gsuid_core.utils.database import admin_api as current_api, base_models as current

                with owner():
                    assert inspect(CoreUser) is shared
                    assert (await current_api.get_table_data("other:item_note")).items == [
                        {"id": 1, "value": "other:item_note"}
                    ]
                    for cls in classes:
                        try:
                            current._resolve_bind(cls)
                        except Unsupported:
                            pass
                        else:
                            raise AssertionError("retired model followed a replacement bind")
                    await denied(Entry.select_rows())
            finally:
                await replacement.stop()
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
        "independent table management grants", "retired table registry", "mapper disposal", "same-process reload",
    ])
