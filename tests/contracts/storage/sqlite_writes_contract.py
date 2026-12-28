"""Compare SQLite transaction batches, retries and grant boundaries."""

import asyncio
import sqlite3
from contextlib import ExitStack, asynccontextmanager, contextmanager
from unittest import TestCase
from unittest.mock import patch

from contracts.support.runtime_fixture import installed_runtime, select_side

raises = TestCase().assertRaises


def probes(script="tests/contracts/storage/sqlite_writes_contract.py::orm_retry"):
    methods = "with_session with_read_session with_session_budget"
    return (
        ("utils.database.bind.DatabaseBind", script, methods),
        ("utils.database.base_models", script, methods),
    )


@asynccontextmanager
async def native_database():
    from gsuid_core.utils.database import base_models

    await base_models.init_database()
    try:
        yield
    finally:
        await base_models.engine.dispose()


@asynccontextmanager
async def migration(runtime):
    from service_settings import management_scope

    with management_scope(writable=True):
        async with runtime.orm.startup():
            yield


class InterruptedBatch(Exception):
    pass


@contextmanager
def writes(*, interrupt=False):
    """Observe real UPDATE sizes and committed connections across pooled engines."""
    from sqlalchemy import event
    from sqlalchemy.engine import Engine

    batches = []
    commits = []
    pending = set()

    def executed(conn, cursor, sql, params, context, many):
        statement = sql.lstrip().upper()
        if statement.startswith(("UPDATE COREGROUP ", "INSERT INTO COREGROUP ")):
            pending.add(conn)
        if statement.startswith("UPDATE COREGROUP "):
            batches.append(len(params))
            if interrupt and len(batches) == 2:
                raise InterruptedBatch

    def committed(conn):
        if conn in pending:
            pending.remove(conn)
            commits.append(True)

    event.listen(Engine, "after_cursor_execute", executed)
    event.listen(Engine, "commit", committed)
    try:
        yield batches, commits
    finally:
        event.remove(Engine, "after_cursor_execute", executed)
        event.remove(Engine, "commit", committed)


async def counts():
    from gsuid_core.utils.database.models import CoreGroup

    return {r.group_name: r.group_count for r in await CoreGroup.get_all_group()}


async def group_counts():
    from gsuid_core.utils.database import base_models, models
    from gsuid_core.utils.database.models import CoreGroup, CoreUser

    def group(name, gid, count=99, bot="a"):
        return CoreGroup(group_name=name, group_id=gid, group_count=count, bot_id=bot)

    assert models._GROUP_COUNT_UPDATE_CHUNK == 250 and base_models._UPSERT_CHUNK == 400
    async with base_models.core_db.write_session() as session:
        session.add_all(
            [
                group("main", "shared"),
                group("mirror", "shared", 5, "b"),
                group("empty", "unused"),
                group("same", "steady", 1),
                group("placeholder", "1"),
                group("blank", ""),
            ]
        )
        for i, gid in enumerate(("shared", "shared", "steady", "1", "", None)):
            session.add(CoreUser(user_id=f"user-{i}", group_id=gid, bot_id="b" if i == 1 else "a"))

    expected = dict(main=2, mirror=2, empty=0, same=1, placeholder=99, blank=99)
    with patch.object(models, "_GROUP_COUNT_UPDATE_CHUNK", 2):
        with writes() as (sizes, commits):
            await CoreGroup.update_group_counts()
        assert sizes == [6, 3] and len(commits) == 2, (sizes, commits)
        assert await counts() == expected
        with writes() as (unchanged, commits):
            await CoreGroup.update_group_counts()
        assert not unchanged and not commits

    rows = [group(f"group-{i}", f"id-{i}") for i in range(251)]
    await CoreGroup.batch_insert_data(rows)
    with writes(interrupt=True) as (failed, commits), raises(InterruptedBatch):
        await CoreGroup.update_group_counts()
    assert failed == [750, 3] and len(commits) == 1
    partial = await counts()
    assert sum(partial[row.group_name] == 0 for row in rows) == 250
    with writes() as (retry, commits):
        await CoreGroup.update_group_counts()
    assert retry == [3] and len(commits) == 1
    assert await counts() == expected | {r.group_name: 0 for r in rows}

    def extra(count):
        return [group(f"extra-{i}", f"extra-id-{i}", count) for i in range(3)]

    with patch.object(base_models, "_UPSERT_CHUNK", 2):
        with writes() as (_, inserted):
            await CoreGroup.batch_insert_data(extra(7))
        with writes() as (_, updated):
            await CoreGroup.batch_insert_data_with_update(
                extra(8), ["group_count"], ["group_id", "group_name"]
            )
        assert len(inserted) == len(updated) == 2
    current = await counts()
    assert all(current[row.group_name] == 8 for row in extra(8))
    return dict(counts=expected, batches=sizes, interrupted=failed, retry=retry, total=len(current))


async def exercise_database_group(side, worker):
    root = select_side(side, worker)
    if side == "native":
        async with native_database():
            from gsuid_core.utils.database.startup import create_core_tables

            await create_core_tables()
            return await group_counts()

    from plugin_bindings import binding_scope
    from port_errors import Unsupported

    async with installed_runtime(root, "GroupProbe", root / "profile", source_root=root) as runtime:
        from gsuid_core.utils.database.models import CoreGroup

        async with migration(runtime):
            await runtime.orm.migrate()
            result = await group_counts()
            with raises(Unsupported):
                await asyncio.create_task(CoreGroup.update_group_counts())
        for private in (False, True):
            with binding_scope("reader", "local", private, writable=private):
                with raises(Unsupported):
                    await CoreGroup.update_group_counts()
                with raises(Unsupported):
                    await CoreGroup._apply_group_count_chunk([(1, 3)])
        return result


def declare(directory):
    from gsuid_core.utils.database.bind import register_plugin_database

    bind = register_plugin_database(
        "retry_probe", sqlite_path=directory / "retry.db", register_backup=False
    )

    class Item(bind.make_base_model(), table=True):
        __tablename__ = "retry_item"
        value: int

    return bind, Item


def fault(message="database is locked", *, lost=False):
    from sqlalchemy.exc import OperationalError

    return OperationalError(
        "SELECT 1", (), sqlite3.OperationalError(message), connection_invalidated=lost
    )


async def retries(bind, model):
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
        return list(
            (await session.execute(text("SELECT value FROM retry_item ORDER BY value"))).scalars()
        )

    attempts = []

    @base.with_session_budget(5.0)
    async def fail(cls, session, message):
        attempts.append(message)
        raise fault(message)

    with patch.object(asyncio, "sleep", fast):
        await write(model)
        assert await read(model) == [1, 2]
        assert calls == dict(write=2, nested=3, read=3, joined=1)
        for message, count in (
            ("busy", 3),
            ("QueuePool limit busy", 1),
            ("unable to open database file busy", 1),
            ("no such table", 1),
        ):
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
        assert (
            await session.execute(text("SELECT count(*) FROM retry_item WHERE value=3"))
        ).scalar() == 1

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


async def exercise_orm_retry(side, worker):
    root = select_side(side, worker)
    if side == "native":
        async with native_database():
            bind, model = declare(root)
            await bind.init()
            try:
                await bind.create_tables()
                return await retries(bind, model)
            finally:
                await bind.dispose()

    from plugin_bindings import binding_scope

    async with installed_runtime(root, "RetryProbe", root / "profile", source_root=root) as runtime:
        async with migration(runtime):
            bind, model = declare(root / "profile/resources")
            await runtime.orm.migrate()
        with binding_scope("reader", "fixture", True, writable=True):
            result = await retries(bind, model)
            await boundaries(bind, model)
        return result
