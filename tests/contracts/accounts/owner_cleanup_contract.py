"""Exercise two differently named model methods through the packaged ORM and SQLite."""

import argparse
import asyncio
from contextlib import closing
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory


async def check(worker, folder):
    sys.path.insert(0, str(worker))
    from plugin_bindings import binding_scope
    from plugin_runtime import PluginRuntime
    from port_errors import Unsupported
    from sayu_compat import install
    from service_settings import management_scope

    plugin = "ReadingRoom"
    source = folder / "plugins"
    source.mkdir()
    install(plugin, "", folder, source_root=source)
    runtime = PluginRuntime(folder)
    runtime.install(source, plugin)
    from gsuid_core.utils.database.base_models import BaseModel, with_session
    from sqlalchemy import and_, delete, select, text, update
    from sqlmodel import Field

    class ReadingHistory(BaseModel, table=True):
        __module__ = "plugins.ReadingRoom.records"
        uid: str = Field(default="")
        note: str = Field(default="")

        @classmethod
        @with_session
        async def discard_volume(cls, session, user_id, bot_id, uid):
            stmt = delete(cls).where(
                and_(cls.uid == uid, cls.bot_id == bot_id, cls.user_id == user_id)
            )
            result = await session.execute(stmt)
            return result.rowcount

        @classmethod
        @with_session
        async def forget_history(cls, session, user_id, bot_id):
            result = await session.execute(
                delete(cls).where(cls.user_id == user_id, cls.bot_id == bot_id)
            )
            return result.rowcount

        @classmethod
        @with_session
        async def operation(cls, session, user_id, bot_id, uid):
            return await exercise(cls, session, user_id, bot_id, uid)

    class AnotherRecord(BaseModel, table=True):
        __module__ = "plugins.ReadingRoom.records"
        uid: str = Field(default="")
        note: str = Field(default="")

    orm = runtime.orm
    with management_scope(writable=True):
        async with orm.startup():
            await orm.migrate()

    assert ReadingHistory in orm.cleanups and AnotherRecord not in orm.cleanups
    me, adapter = "reader", "test-platform"
    one, two = "001", "002"
    table = ReadingHistory.__table__.name
    with binding_scope(me, adapter, True, account_records=True):
        assert await ReadingHistory.forget_history(me, adapter) == 0
        path = orm.access().path

    def sql(statement, args=()):
        with closing(sqlite3.connect(path)) as db, db:
            return db.execute(statement, args).fetchall()

    def add(uid, actor=me, bot=adapter):
        sql(
            f'INSERT INTO "{table}"(uid,user_id,bot_id,note) VALUES(?,?,?,?)',
            (uid, actor, bot, "fixture"),
        )

    def remaining():
        return sql(f'SELECT uid,user_id,bot_id,note FROM "{table}" ORDER BY id')

    async def denied(call):
        try:
            await call
        except (Unsupported, PermissionError):
            return
        raise AssertionError("operation unexpectedly completed")

    add(one)
    add(two)
    add(one)
    initial = remaining()
    for grants in (dict(uid_write=True), dict()):
        with binding_scope(me, adapter, True, **grants):
            await denied(ReadingHistory.discard_volume(me, adapter, one))
    with binding_scope(me, adapter, True, account_records=True):
        await denied(
            asyncio.create_task(ReadingHistory.discard_volume(me, adapter, one))
        )
        await denied(ReadingHistory.discard_volume("other", adapter, one))
        await denied(ReadingHistory.forget_history(me, "other"))
    assert remaining() == initial

    async def exercise(cls, session, user_id, bot_id, uid):
        owner = [cls.user_id == user_id, cls.bot_id == bot_id]
        exact = delete(cls).where(*owner, cls.uid == uid)
        cases = {
            "without-owner": delete(cls).where(cls.uid == uid),
            "without-role": delete(cls).where(*owner),
            "foreign-value": delete(cls).where(*owner, cls.uid == two),
            "or": delete(cls).where((cls.user_id == user_id) | (cls.bot_id == bot_id)),
            "returning": exact.returning(cls.note),
            "foreign-model": delete(AnotherRecord).where(
                AnotherRecord.user_id == user_id
            ),
            "raw": text(f'DELETE FROM "{table}"'),
            "update": update(cls).where(*owner).values(note="changed"),
        }
        if case == "existing-read":
            return (
                (await session.execute(select(cls.uid).where(*owner))).scalars().all()
            )
        if case == "rollback":
            await session.execute(exact)
            raise RuntimeError("callback failed")
        if case == "cancel":
            await session.execute(exact)
            reached.set()
            await asyncio.Future()
        if case == "read-then-delete":
            await session.execute(select(cls.uid).where(*owner))
            await session.execute(exact)
        if case == "swallow-second":
            await session.execute(exact)
            try:
                await session.execute(exact)
            except Unsupported:
                return
        if case == "after-delete-read":
            await session.execute(exact)
            await session.execute(select(cls.note))
        elif case == "general-write":
            await session.execute(update(cls).where(*owner).values(note="fixture"))
            return (
                (await session.execute(select(cls.uid).where(*owner))).scalars().all()
            )
        else:
            await session.execute(cases[case])

    with binding_scope(me, adapter, True, writable=True):
        case = "general-write"
        assert await ReadingHistory.operation(me, adapter, one) == [one, two, one]
    with binding_scope(me, adapter, True, account_records=True):
        case = "existing-read"
        assert await ReadingHistory.operation(me, adapter, one) == [one, two, one]
        for case in (
            "without-owner",
            "without-role",
            "foreign-value",
            "or",
            "returning",
            "foreign-model",
            "raw",
            "update",
            "after-delete-read",
            "read-then-delete",
            "swallow-second",
        ):
            await denied(ReadingHistory.operation(me, adapter, one))
            assert remaining() == initial, case
        case = "rollback"
        try:
            await ReadingHistory.operation(me, adapter, one)
        except RuntimeError as exc:
            assert str(exc) == "callback failed"
        else:
            raise AssertionError("callback exception lost")
    assert remaining() == initial
    case = "cancel"
    reached = asyncio.Event()

    async def cancel_in_owner():
        with binding_scope(me, adapter, True, account_records=True):
            await ReadingHistory.operation(me, adapter, one)

    running = asyncio.create_task(cancel_in_owner())
    await asyncio.wait_for(reached.wait(), 3)
    running.cancel()
    try:
        await running
    except asyncio.CancelledError:
        pass
    else:
        raise AssertionError("owner cancellation did not propagate")
    assert remaining() == initial
    for ddl, undo in [
        (
            f'CREATE TRIGGER bad AFTER DELETE ON "{table}" BEGIN SELECT 1; END',
            "DROP TRIGGER bad",
        ),
        (
            f'CREATE TABLE dependent(parent REFERENCES "{table}"(id) ON DELETE CASCADE)',
            "DROP TABLE dependent",
        ),
    ]:
        sql(ddl)
        with binding_scope(me, adapter, True, account_records=True):
            await denied(ReadingHistory.forget_history(me, adapter))
        assert remaining() == initial
        sql(undo)
    add(one, "other")
    with binding_scope(me, adapter, True, account_records=True):
        await denied(ReadingHistory.discard_volume(me, adapter, one))
    assert remaining() == initial + [(one, "other", adapter, "fixture")]
    sql(f'DELETE FROM "{table}" WHERE user_id=?', ("other",))
    with binding_scope(me, adapter, True, account_records=True):
        assert await ReadingHistory.discard_volume(me, adapter, one) == 2
        assert remaining() == [initial[1]]
        assert await ReadingHistory.discard_volume(me, adapter, one) == 0
        assert await ReadingHistory.forget_history(me, adapter) == 1
        assert await ReadingHistory.forget_history(me, adapter) == 0
    print(
        "Mapped role and owner cleanup, physical guards, isolation, rowcount and rollback passed"
    )


if __name__ == "__main__":
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("--worker", type=Path, required=True)
    with TemporaryDirectory() as temp:
        asyncio.run(check(args.parse_args().worker.resolve(), Path(temp).resolve()))
