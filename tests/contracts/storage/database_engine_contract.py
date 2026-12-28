"""Compare SQLite override, transaction and session behavior without starting Core."""

from __future__ import annotations

import argparse
import ast
import asyncio
from contextlib import chdir
from hashlib import sha256
from pathlib import Path
import sys
import tempfile
from types import ModuleType
from unittest.mock import patch

from sqlalchemy import Column, Integer, Table, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.reference import REFERENCE  # noqa: E402
from contracts.support.native_contract import offline  # noqa: E402
from contracts.storage.orm_retention_contract import raises  # noqa: E402

MEMORY = "sqlite+aiosqlite:///:memory:"


def original(name, checksum):
    path = REFERENCE / "gsuid_core/utils/database" / (name + ".py")
    data = path.read_bytes()
    if sha256(data).hexdigest() != checksum:
        raise ValueError(f"unexpected native database source: {name}")
    return ast.parse(data).body


def declare(bind):
    return Table("probe", bind.metadata, Column("n", Integer, primary_key=True))


async def values(session, table):
    return list((await session.execute(select(table.c.n).order_by(table.c.n))).scalars())


async def transactions(bind, table, engine, factory, path):
    old = (bind.engine, bind.async_maker, bind.db_path, bind.read_semaphore, bind.initialized, bind.needs_setup())
    with raises(ZeroDivisionError):
        with bind.override_for_test(engine, db_type="SQLite", db_path=path):
            assert bind.db_path == path and bind.initialized and bind.needs_setup()
            assert bind.engine is engine and bind.read_semaphore is None
            await bind.create_tables()
            assert not bind.has_pending_tables()
            async with bind.write_session(immediate=True) as session:
                await session.execute(table.insert().values(n=1))
                with raises(ValueError):
                    async with bind.write_session() as nested:
                        assert nested is session
                        await nested.execute(table.insert().values(n=2))
                        raise ValueError
                async with bind.read_session() as read:
                    assert read is session
                    inside = await values(read, table)
            with raises(RuntimeError):
                async with bind.write_session() as session:
                    await session.execute(table.insert().values(n=3))
                    raise RuntimeError
            maker = factory(engine, expire_on_commit=False, info={"key": "value"}, autoflush=False)
            async with maker(autobegin=False, info={"local": "only"}, autoflush=True) as session:
                assert not session.sync_session.autobegin and session.autoflush
                assert session.info == {"key": "value", "local": "only"}
                async with session.begin():
                    assert await values(session, table) == [1]
            async with maker.begin() as session:
                assert not session.autoflush and session.info == {"key": "value"}
                await session.execute(table.insert().values(n=4))
            with raises(ValueError):
                async with maker.begin() as session:
                    await session.execute(table.insert().values(n=5))
                    raise ValueError
            async with bind.read_session() as read:
                result = await values(read, table)
            raise ZeroDivisionError
    assert old == (bind.engine, bind.async_maker, bind.db_path, bind.read_semaphore, bind.initialized, bind.needs_setup())
    return (inside, result), maker


async def reference(base, path):
    import plugin_db_budget as budget

    source = original("bind", "10ee31f56ce6e070d66b798468e956cf81b08add37c53b89cb1b305be177dc59")
    stop = next(i for i, node in enumerate(source) if getattr(node, "name", "") == "DatabaseBind")
    native = ModuleType("native_bind")
    exec(compile(ast.Module(source[:stop + 1], []), "bind.py", "exec"), vars(native))
    source = original("base_models", "91bf12e21616c91395ec7394e01c3f095dbc845e09b7972476d2f33c0ca018f8")
    helpers = [n for n in source if getattr(n, "name", "") in {
        "_retry_db", "_is_pool_timeout", "_is_transient_db_error",
    }]
    ns = {**vars(native), **vars(budget), "WriteGateTimeout": base.WriteGateTimeout}
    exec(compile(ast.Module(helpers, []), "base_models.py", "exec"), ns)
    bind = native.DatabaseBind("native", db_type="sqlite")
    engine = create_async_engine(MEMORY)
    try:
        additions = {k: v for k, v in vars(budget).items() if not k.startswith("__")}
        with patch.dict(vars(base), {**additions, "_retry_db": ns["_retry_db"]}):
            return (await transactions(bind, declare(bind), engine, async_sessionmaker, path))[0]
    finally:
        await engine.dispose()


async def run(worker, work):
    sys.addaudithook(offline)
    sys.path.insert(0, str(worker))
    import sayu_compat
    from plugin_bindings import binding_scope
    from plugin_runtime import PluginRuntime
    from port_errors import Unsupported
    from service_settings import management_scope

    data = work / "data"
    sayu_compat.install("Probe", "probe", data, source_root=work, runtime_mode="package")
    runtime = PluginRuntime(data)
    runtime.install(work, "Probe")
    try:
        from gsuid_core.utils.database import base_models as base, bind as api, startup

        path = data / "resources" / "test.db"
        expected = await reference(base, path)
        assert expected == ([1], [1, 4])
        assert base.db_type == "SQLite" and base.core_db.db_type == "sqlite"
        assert base.base_url + base.db_url == base.core_db.dsn == str(base.engine.url)
        assert startup.async_maker is base.async_maker and startup.engine is base.engine
        assert api.create_async_engine is base.create_async_engine
        assert base.create_async_engine(base.finally_url, **base.db_config) is base.engine
        with raises(Unsupported):
            base.create_async_engine(MEMORY)
        with management_scope(writable=True):
            async with runtime.orm.startup():
                bind = api.register_plugin_database("engine_test", sqlite_path=path.with_name("data.db"))
                table = declare(bind)
                await runtime.orm.migrate()
                assert bind.initialized
                with raises(Unsupported):
                    await base.get_simple_schema_info(object())
                async with bind.engine.connect() as connection:
                    with raises(Unsupported):
                        await connection.get_raw_connection()
                    with raises(Unsupported):
                        await connection.run_sync(lambda conn: conn.connection)
                    assert (await connection.execute(select(table.c.n))).all() == []
                async with bind.engine.begin() as connection:
                    await connection.run_sync(table.create, checkfirst=True)
                for url in ("sqlite+aiosqlite:///" + str(path), MEMORY + "?uri=true", "postgresql://invalid"):
                    with raises(Unsupported):
                        base.create_async_engine(url)
                with raises(Unsupported):
                    base.create_async_engine(base.finally_url, creator=lambda: None)
                engine = base.create_async_engine(MEMORY)
                with raises(Unsupported):
                    base.create_engine("sqlite://")
                with raises(Unsupported):
                    base.async_sessionmaker(bind.engine, class_=object)
                with raises(Unsupported), api.core_db.override_for_test(engine):
                    pass
                with raises(Unsupported), bind.override_for_test(base.engine):
                    pass
                with raises(Unsupported), bind.override_for_test(engine, db_path=data / "outside.db"):
                    pass
                observed, old = await transactions(bind, table, engine, base.async_sessionmaker, path)
                assert observed == expected and not path.exists()
                with raises(Unsupported):
                    async with old():
                        pass
                with bind.override_for_test(engine):
                    with raises(Unsupported):
                        api.unregister_plugin_database(bind.name)
                    with raises(Unsupported):
                        api.register_plugin_database("shadow", sqlite_path=path.with_name("data.db"))
                    with raises(Unsupported):
                        await bind.dispose()
                    async with bind.read_session() as read:
                        assert await values(read, table) == [1, 4]
                    with raises(Unsupported):
                        await asyncio.create_task(bind.create_tables())
                await engine.dispose()
                async with bind.read_session() as read:
                    assert await values(read, table) == []
        maker = base.async_sessionmaker(base.create_async_engine(bind.engine.url))
        with binding_scope("owner", "adapter", True, writable=True):
            for options in ({"bind": bind.engine}, {"binds": {}}, {"close_resets_only": True}, {"twophase": True}):
                with raises(Unsupported):
                    async with maker(**options):
                        raise AssertionError("session override was allowed")
            async with maker.begin() as session:
                await session.execute(table.insert().values(n=6))
            for setting in ("query_only=OFF", "journal_mode=DELETE", "busy_timeout=1"):
                with raises(Unsupported):
                    async with bind.read_session() as read:
                        assert await read.scalar(text("PRAGMA query_only")) == 1
                        await read.execute(text("PRAGMA " + setting))
            with raises(Unsupported):
                async with maker.begin() as session:
                    await session.execute(text("ATTACH DATABASE ':memory:' AS forbidden"))
        for user in ("other", "owner"):
            with binding_scope(user, "adapter", True):
                async with maker() as session:
                    assert await values(session, table) == ([6] if user == "owner" else [])
                with raises(Unsupported):
                    async with maker.begin() as session:
                        await session.execute(table.insert().values(n=7))
        with raises(Unsupported):
            async with maker():
                pass
    finally:
        await runtime.stop()
    with raises(Unsupported):
        async with maker():
            pass


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", required=True, type=Path)
    parser.add_argument("--work", required=True, type=Path)
    args = parser.parse_args()
    worker = args.worker.resolve()
    args.work.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.work.resolve()) as folder, chdir(folder):
        asyncio.run(run(worker, Path(folder)))
    print("Matched native SQLite override and transactions, denied expired and cross-owner access")
