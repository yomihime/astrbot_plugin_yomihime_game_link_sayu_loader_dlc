"""Compare a registered SQLModel table on native GsCore and a frozen worker."""

import argparse
import asyncio
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from builtins import anext
from contextlib import closing
from hashlib import sha256
from importlib import import_module
from pathlib import Path

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.native_contract import offline
from contracts.support.reference import COMMIT, REFERENCE, copy_reference

PLUGIN = Path(__file__).resolve().parents[3] / "tests/player_fixture/table_plugin.py"


def _read(path):
    # The backup must be usable without borrowing any WAL or SHM from its source.
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        return [row[0] for row in db.execute("SELECT value FROM snapshot_probe ORDER BY rowid")]


def _denied(call, *args):
    from port_errors import Unsupported

    try:
        call(*args)
    except Unsupported:
        return
    raise AssertionError("SQLite maintenance escaped its startup or path grant")


async def _worker_checks(base, runtime, bind, dest, pending, physical):
    from gsuid_core.data_store import backup_path
    from port_errors import Unsupported

    snapshot = base.sqlite_consistent_snapshot
    logical = bind.db_path
    _denied(snapshot, physical, dest)
    _denied(snapshot, logical, backup_path / ".." / "escape.db")
    _denied(snapshot, logical, runtime.data / "escape.db")
    _denied(snapshot, logical, backup_path / "file.db:stream.db")
    _denied(base.apply_pending_db_restore, runtime.data / "unregistered.db")
    existing = backup_path / "preserve.db"
    existing.write_bytes(b"keep")
    _denied(snapshot, logical, existing)
    assert existing.read_bytes() == b"keep"
    linked = backup_path / "linked.db"
    linked.hardlink_to(dest)
    _denied(snapshot, logical, linked)
    linked.unlink()
    side = dest.with_name(dest.name + "-wal")
    side.write_bytes(b"keep")
    _denied(snapshot, logical, dest)
    assert side.read_bytes() == b"keep"
    side.unlink()

    async def borrowed():
        _denied(snapshot, logical, dest)

    await asyncio.create_task(borrowed())
    await asyncio.to_thread(_denied, snapshot, logical, dest)
    core_snapshot = backup_path / "core.sqlite3"
    shutil.copyfile(core_snapshot, pending)
    _denied(base.apply_pending_db_restore, logical)
    await bind.dispose()
    for invalid in (core_snapshot.read_bytes(), dest.read_bytes() + b"changed"):
        pending.write_bytes(invalid)
        try:
            await bind.init()
        except Unsupported:
            assert not bind.initialized and pending.read_bytes() == invalid
            assert _read(physical) == ["committed", "after"]
        else:
            raise AssertionError("unverified or foreign database restored")


async def observe_legacy(runtime=None):
    """Simulate the pre-migration layout before opening any engine sessions."""
    from gsuid_core.data_store import backup_path, gs_data_path
    from gsuid_core.utils.database import base_models as base
    from gsuid_core.utils.database import startup

    old = gs_data_path.parent / "GsData.db"
    snapshot = backup_path / "core.sqlite3"
    physical = base.DB_PATH if runtime is None else runtime.orm.path("schema.sqlite3")
    assert old.is_relative_to(Path.cwd()) and not old.exists() and physical.is_relative_to(Path.cwd())
    with closing(sqlite3.connect(physical)) as db:
        db.execute("CREATE TABLE snapshot_probe(value TEXT)")
        db.execute("INSERT INTO snapshot_probe VALUES ('original')")
        db.commit()
    base.sqlite_consistent_snapshot(base.DB_PATH, snapshot)
    physical.rename(Path.cwd() / "original.sqlite3")
    if runtime is not None:
        from port_errors import Unsupported

        old.write_bytes(b"unknown")
        try:
            await startup.move_database()
        except Unsupported:
            assert old.read_bytes() == b"unknown" and not physical.exists()
        else:
            raise AssertionError("unverified legacy database imported")
    shutil.copyfile(snapshot, old)
    await startup.move_database()
    assert not old.exists() and _read(physical) == ["original"]
    with closing(sqlite3.connect(physical)) as db:
        db.execute("INSERT INTO snapshot_probe VALUES ('later')")
        db.commit()
    pending = base.DB_PATH.with_name("GsData.db.restore-pending")
    shutil.copyfile(snapshot, pending)
    base.apply_pending_db_restore()
    archived, = backup_path.glob("pre-restore-db-*/GsData.db")
    if runtime is not None:
        _denied(base.sqlite_consistent_snapshot, base.DB_PATH, archived)
    before, restored = _read(archived), _read(physical)
    assert not pending.exists() and before == ["original", "later"] and restored == ["original"]
    return dict(before=before, restored=restored)


async def check_generations(runtime, previous):
    from gsuid_core.data_store import backup_path
    from gsuid_core.utils.database import base_models as base
    from port_errors import Unsupported
    from service_settings import management_scope

    snapshot, restore, move = previous
    with management_scope(writable=True):
        async with runtime.orm.startup():
            _denied(snapshot, base.DB_PATH, backup_path / "retired.db")
            _denied(restore)
            try:
                await move()
            except Unsupported:
                pass
            else:
                raise AssertionError("retired startup could archive current statistics")
            # The fixture created 204 rows in an owner store. Do not export
            # them in a lifecycle snapshot or replace them on restore.
            dest = backup_path / "lifecycle.sqlite3"
            base.sqlite_consistent_snapshot(base.DB_PATH, dest)
            with closing(sqlite3.connect(dest.as_uri() + "?mode=ro", uri=True)) as db:
                assert db.execute("SELECT COUNT(*) FROM inventoryitem").fetchone() == (0,)
            pending = base.DB_PATH.with_name("GsData.db.restore-pending")
            shutil.copyfile(dest, pending)
            assert runtime.orm.owner_files()
            _denied(base.apply_pending_db_restore)
            assert pending.exists()


async def observe_maintenance(runtime=None):
    from gsuid_core.data_store import backup_path, gs_data_path
    from gsuid_core.global_val import global_val_path
    from gsuid_core.utils.database import base_models as base
    from gsuid_core.utils.database import (
        register_plugin_database,
        startup,
        unregister_plugin_database,
    )

    legacy = global_val_path / "stats.json"
    assert global_val_path.is_dir()
    archive = global_val_path / "_legacy_backup"
    archive.mkdir(parents=True, exist_ok=True)
    (archive / legacy.name).write_text("older", encoding="utf8")
    legacy.write_text("recent", encoding="utf8")
    await startup.move_database()
    await startup.move_database()
    assert not legacy.exists() and (archive / legacy.name).read_text("utf8") == "older"
    archived = sorted(p.read_text("utf8") for p in archive.glob("stats*.json"))
    assert archived == ["older", "recent"]

    logical = gs_data_path / "Inventory" / "maintenance.sqlite"
    logical.parent.mkdir(exist_ok=True)
    bind = register_plugin_database("maintenance", sqlite_path=logical)
    await bind.init()
    physical = logical if runtime is None else runtime.orm.databases.resolve(bind=bind).path("schema.sqlite3")
    dest = backup_path / ".sqlite" / "copy.sqlite"
    pending = logical.with_name(logical.name + ".restore-pending")
    try:
        with closing(sqlite3.connect(physical)) as db:
            assert db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
            db.execute("PRAGMA wal_autocheckpoint=0")
            db.execute("CREATE TABLE snapshot_probe(value TEXT)")
            db.execute("INSERT INTO snapshot_probe VALUES ('committed')")
            db.commit()
            db.execute("INSERT INTO snapshot_probe VALUES ('uncommitted')")
            assert Path(str(physical) + "-wal").stat().st_size > 0
            base.sqlite_consistent_snapshot(logical, dest)
            assert _read(dest) == ["committed"]
            db.rollback()
            db.execute("INSERT INTO snapshot_probe VALUES ('after')")
            db.commit()
        try:
            base.sqlite_consistent_snapshot(logical, logical)
        except RuntimeError:
            pass
        else:
            raise AssertionError("SQLite source could overwrite itself")
        if runtime is not None:
            await _worker_checks(base, runtime, bind, dest, pending, physical)
        else:
            await bind.dispose()
        shutil.copyfile(dest, pending)
        await bind.init()
        assert not pending.exists()
        base.apply_pending_db_restore(logical, archive_tag=bind.name)
        old, = backup_path.glob("pre-restore-db-maintenance-*/maintenance.sqlite")
        before, restored = _read(old), _read(physical)
        assert before == ["committed", "after"] and restored == ["committed"]
        return dict(archived=archived, before=before, restored=restored)
    finally:
        await bind.dispose()
        unregister_plugin_database(bind.name)


async def child(args):
    sys.addaudithook(offline)
    work = Path.cwd()
    source = work / "gsuid_core/plugins"
    target = source / "Inventory"
    target.mkdir(parents=True)
    shutil.copyfile(PLUGIN, target / "__init__.py")
    if args.mode == "native":
        sys.path.insert(0, str(work))
        from gsuid_core.utils.database import base_models as base

        await base.init_database()
        try:
            legacy = await observe_legacy()
            sys.path.insert(0, str(source.parent))
            plugin = import_module("plugins.Inventory")
            async with base.engine.begin() as connection:
                await connection.run_sync(plugin.InventoryItem.__table__.create)
            maintenance = await observe_maintenance()
            return dict(await plugin.observe(), legacy=legacy, maintenance=maintenance)
        finally:
            await base.engine.dispose()

    sys.path.insert(0, str(args.worker))
    from plugin_bindings import binding_scope
    from plugin_runtime import PluginRuntime
    from port_errors import Unsupported
    from sayu_compat import install
    from service_settings import management_scope

    data = work / "profile"
    install("Inventory", "inv", data, source_root=source)
    runtime = PluginRuntime(data)
    runtime.install(source, "Inventory")
    from gsuid_core.utils.database import base_models as base
    from gsuid_core.utils.database import startup

    previous = base.sqlite_consistent_snapshot, base.apply_pending_db_restore, startup.move_database
    with management_scope(writable=True):
        async with runtime.orm.startup():
            legacy = await observe_legacy(runtime)
            plugin = import_module("plugins.Inventory")
            await runtime.orm.migrate()
            maintenance = await observe_maintenance(runtime)
    api, table = plugin.api, plugin.TABLE
    with binding_scope("owner", "adapter", True, writable=True):
        result = dict(await plugin.observe(), legacy=legacy, maintenance=maintenance)
        stream = api.iter_table_csv(table)
        await anext(stream)
    with binding_scope("other", "adapter", True, writable=True):
        assert (await api.get_table_data(table)).total == 0
        try:
            await anext(stream)
        except Unsupported:
            pass
        else:
            raise AssertionError("table stream crossed an owner boundary")
    with binding_scope("owner", "adapter", True, account_records=True):
        for op in (
            api.get_table_data(table),
            api.delete_record(table, 1),
            plugin.csv.import_table_csv(table, b"id,label\n1,item\n", "replace", table),
        ):
            try:
                await op
            except Unsupported:
                continue
            raise AssertionError("account access granted administrative table access")
    with binding_scope("owner", "adapter", True, writable=True):
        assert (await api.get_table_data(table)).total == 204
    await runtime.stop()
    install("Inventory", "inv", data, source_root=source)
    fresh = PluginRuntime(data)
    fresh.install(source, "Inventory")
    try:
        from gsuid_core.utils.database import admin_api, csv_import

        assert admin_api is not api and csv_import is not plugin.csv
        await check_generations(fresh, previous)
        assert admin_api.get_table_info(table) is None
        try:
            api.get_table_info(table)
        except Unsupported:
            pass
        else:
            raise AssertionError("retired table registry remained accessible")
        with binding_scope("owner", "adapter", True, writable=True):
            for op in (
                api.get_table_data(table),
                api.delete_record(table, 1),
                plugin.csv.import_table_csv(table, b"id,label\n1,item\n", "replace", table),
                anext(api.iter_table_csv(table)),
            ):
                try:
                    await op
                except Unsupported:
                    continue
                raise AssertionError("retired table operation reached the next generation")
    finally:
        await fresh.stop()
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("native", "loader"))
    parser.add_argument("--reference", type=Path, default=REFERENCE)
    parser.add_argument("--worker", type=Path, required=True)
    parser.add_argument("--loader-python", type=Path)
    parser.add_argument("--worker-sha256", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    assert sha256(args.worker.read_bytes()).hexdigest() == args.worker_sha256
    if args.mode:
        result = asyncio.run(child(args))
    else:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            files = copy_reference(args.reference.resolve(), root / "native")
            (root / "loader").mkdir()
            runs = {}
            for mode, exe in (
                ("native", sys.executable),
                ("loader", args.loader_python.resolve()),
            ):
                output = root / (mode + ".json")
                subprocess.run(
                    [
                        exe,
                        "-IB",
                        "-X",
                        "utf8",
                        __file__,
                        "--mode",
                        mode,
                        "--worker",
                        args.worker.resolve(),
                        "--worker-sha256",
                        args.worker_sha256,
                        "--output",
                        output,
                    ],
                    cwd=root / mode,
                    check=True,
                    timeout=120,
                )
                runs[mode] = json.loads(output.read_bytes())
            assert runs["native"] == runs["loader"]
            result = dict(
                reference=COMMIT,
                verified=files,
                worker=args.worker_sha256,
                plugin=sha256(PLUGIN.read_bytes()).hexdigest(),
                matched=runs["loader"],
                other_owner_rows=0,
                rejected_management_calls=3,
                expired_stream_denied=True,
                retired_registry_denied=True,
            )
    args.output.write_text(
        json.dumps(result, ensure_ascii=False, default=str), encoding="utf8"
    )


if __name__ == "__main__":
    main()
