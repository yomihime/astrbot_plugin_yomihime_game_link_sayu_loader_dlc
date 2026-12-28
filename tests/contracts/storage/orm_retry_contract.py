"""Compare decorated SQLite retries on a private plugin database."""

import asyncio
from contextlib import ExitStack
from pathlib import Path
import sqlite3
import sys
from unittest import TestCase
from unittest.mock import patch

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.native_contract import offline  # noqa: E402
from contracts.support.paired_worker import compare  # noqa: E402

raises = TestCase().assertRaises


def probes(script="tests/contracts/storage/orm_retry_contract.py"):
    methods = "with_session with_read_session with_session_budget"
    return (("utils.database.bind.DatabaseBind", script, methods),
            ("utils.database.base_models", script, methods))


def declare(directory):
    from gsuid_core.utils.database.bind import register_plugin_database

    bind = register_plugin_database("retry_probe", sqlite_path=directory / "retry.db", register_backup=False)

    class Item(bind.make_base_model(), table=True):
        __tablename__ = "retry_item"
        value: int

    return bind, Item


def fault(message="database is locked", *, lost=False):
    from sqlalchemy.exc import OperationalError

    return OperationalError("SELECT 1", (), sqlite3.OperationalError(message), connection_invalidated=lost)


async def observe(bind, model):
    from gsuid_core.utils.database import base_models as base
    from sqlalchemy import text
    from sqlalchemy.exc import OperationalError

    delays = []
    sleep = asyncio.sleep

    async def fast(seconds, *args, **kwargs):
        if seconds in (0.5, 1.0):
            delays.append(seconds)
            seconds = 0
        await sleep(seconds, *args, **kwargs)

    calls = dict(write=0, nested=0, read=0, joined=0)

    @bind.with_session_budget(5.0)
    async def nested(cls, session):
        calls["nested"] += 1
        await session.execute(text("INSERT INTO retry_item(value) VALUES (2)"))
        if calls["nested"] < 3:
            raise fault("database table is locked")

    @base.with_read_session
    async def joined(cls, session):
        calls["joined"] += 1
        raise fault()

    @base.with_session
    async def write(cls, session):
        calls["write"] += 1
        await session.execute(text("INSERT INTO retry_item(value) VALUES (1)"))
        if calls["write"] < 2:
            raise fault()
        await nested(cls)
        with raises(OperationalError):
            await joined(cls)

    @bind.with_read_session
    async def read(cls, session):
        calls["read"] += 1
        if calls["read"] < 3:
            raise fault("disk I/O error")
        return list((await session.execute(text("SELECT value FROM retry_item ORDER BY value"))).scalars())

    attempts = []

    @base.with_session_budget(5.0)
    async def fail(cls, session, message):
        attempts.append(message)
        raise fault(message)

    with patch.object(asyncio, "sleep", fast):
        await write(model)
        assert await read(model) == [1, 2]
        assert calls == dict(write=2, nested=3, read=3, joined=1)
        for message, count in (("busy", 3), ("QueuePool limit busy", 1),
                               ("unable to open database file busy", 1), ("no such table", 1)):
            with raises(OperationalError):
                await fail(model, message)
            assert attempts.count(message) == count
    assert delays == [0.5, 0.5, 1.0, 0.5, 1.0, 0.5, 1.0], delays
    return dict(calls=calls, delays=delays, attempts=attempts)


async def boundaries(bind, model):
    from gsuid_core.utils.database import base_models as base
    from plugin_bindings import binding_scope
    from port_errors import Unsupported
    from sqlalchemy import text
    from sqlalchemy.exc import OperationalError

    seen = []

    @bind.with_session
    async def probe(cls, session, mode, external=None):
        seen.append(mode)
        if mode == "commit":
            await session.execute(text("INSERT INTO retry_item(value) VALUES (3)"))
            await session.commit()
        elif mode == "separate":
            async with base.core_db.write_session() as other:
                await other.execute(text("SELECT 1"))
        elif mode == "cancel":
            raise asyncio.CancelledError
        raise fault(lost=mode == "lost")

    for mode in ("commit", "lost", "separate", "cancel"):
        with raises(asyncio.CancelledError if mode == "cancel" else OperationalError):
            await probe(model, mode)
    async with bind.write_session() as session:
        with raises(OperationalError):
            await probe(model, "explicit")
    async with bind.read_session() as session:
        with raises(OperationalError):
            await probe(model, "external", session)
        assert (await session.execute(text("SELECT count(*) FROM retry_item WHERE value=3"))).scalar() == 1

    # Change the caller during backoff, after the write task returned its grant.
    sleep = asyncio.sleep

    async def replace(seconds, *args, **kwargs):
        if seconds == 0.5:
            stack.enter_context(binding_scope("other", "fixture", True, writable=True))
        else:
            await sleep(seconds, *args, **kwargs)

    with ExitStack() as stack, patch.object(asyncio, "sleep", replace), raises(Unsupported):
        await probe(model, "owner")
    assert seen == ["commit", "lost", "separate", "cancel", "explicit", "external", "owner"], seen


async def exercise(side, worker):
    sys.addaudithook(offline)
    root = Path.cwd()
    if side == "native":
        sys.path.insert(0, str(root))
        from gsuid_core.utils.database import base_models as base

        await base.init_database()
        try:
            bind, model = declare(root)
            await bind.init()
            try:
                await bind.create_tables()
                return await observe(bind, model)
            finally:
                await bind.dispose()
        finally:
            await base.engine.dispose()

    sys.path.insert(0, str(worker))
    from plugin_bindings import binding_scope
    from plugin_runtime import PluginRuntime
    from sayu_compat import install
    from service_settings import management_scope

    data = root / "profile"
    install("RetryProbe", "", data, source_root=root)
    runtime = PluginRuntime(data)
    runtime.install(root, "RetryProbe")
    try:
        with management_scope(writable=True):
            async with runtime.orm.startup():
                bind, model = declare(data / "resources")
                await runtime.orm.migrate()
        with binding_scope("reader", "fixture", True, writable=True):
            result = await observe(bind, model)
            await boundaries(bind, model)
        return result
    finally:
        await runtime.stop()


if __name__ == "__main__":
    compare(__file__, exercise, __doc__)
