"""Packaged ORM writes and cleanup in isolated, plugin-owned SQLite tables."""

import argparse
import asyncio
import sqlite3
import sys
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory


async def check(case, folder):
    from plugin_runtime import PluginRuntime
    from sayu_compat import install

    plugin, exercise = CASES[case]
    source = folder / "plugins"
    source.mkdir()
    install(plugin, "", folder, source_root=source)
    runtime = PluginRuntime(folder)
    try:
        runtime.install(source, plugin)
        await exercise(runtime)
    finally:
        await runtime.stop()


def query(path, statement, args=()):
    with closing(sqlite3.connect(path)) as db, db:
        return db.execute(statement, args).fetchall()


async def cleanup(runtime):
    from gsuid_core.utils.database.base_models import BaseModel, with_session
    from plugin_bindings import binding_scope
    from port_errors import Unsupported
    from service_settings import management_scope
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
        return query(path, statement, args)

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


async def write(runtime):
    from gsuid_core.utils.database.base_models import BaseModel, with_session
    from plugin_bindings import binding_scope
    from port_errors import Unsupported
    from service_settings import management_scope
    from sqlalchemy import select, update
    from sqlmodel import Field

    branch = "normal"
    entered = asyncio.Event()

    class SkyReading(BaseModel, table=True):
        __module__ = "plugins.Observatory.records"
        uid: str = Field(default="")
        depth: int = Field(default=0)
        note: str = Field(default="unchanged")

        @classmethod
        @with_session
        async def observe(cls, session, user_id, bot_id, uid, depth):
            stmt = select(cls).where(
                cls.uid == uid, cls.user_id == user_id, cls.bot_id == bot_id
            )
            if branch == "incomplete":
                stmt = select(cls).where(cls.uid == uid)
            rows = (await session.execute(stmt)).scalars()
            if branch == "second":
                row = rows.all()[1]
            else:
                row = rows.first()
            if branch == "just-read":
                return row.depth
            if row is None:
                row = cls(user_id=user_id, bot_id=bot_id, uid=uid)
            row.depth = depth
            if branch == "wrong-value":
                row.depth += 1
            if branch == "wrong-role":
                row.uid = "other"
            if branch == "extra-field":
                row.note = "different"
            if branch == "manual-pk":
                row.id = 42
            if branch == "direct-dml":
                await session.execute(update(cls).values(depth=depth))
            if branch == "split-transaction":
                await session.commit()
            if branch == "nested":
                await cls.inner_note(user_id, bot_id, uid)
            session.add(row)
            if branch == "rollback":
                raise ValueError("synthetic callback failure")
            if branch == "cancel":
                entered.set()
                await asyncio.Future()
            return True

        @classmethod
        @with_session
        async def inner_note(cls, session, user_id, bot_id, uid):
            await session.execute(select(cls.id).where(cls.uid == uid))

    with management_scope(writable=True):
        async with runtime.orm.startup():
            await runtime.orm.migrate()
    actor, adapter = "reader", "platform"

    def owner(**kwargs):
        return binding_scope(actor, adapter, True, **kwargs)

    def save(value, uid="001", actor_id=actor, platform=adapter):
        return SkyReading.observe(actor_id, platform, uid, value)

    async def denied(call):
        try:
            await call
        except Unsupported:
            return
        raise AssertionError(f"write unexpectedly completed ({branch})")

    with owner(account_records=True):
        assert await save(10)
        path = runtime.orm.access().path

    table = SkyReading.__table__.name

    def sql(stmt, values=()):
        return query(path, stmt, values)

    def rows():
        return sql(
            f'SELECT id,uid,user_id,bot_id,depth,note FROM "{table}" ORDER BY id'
        )

    def add(role, actor_id=actor, platform=adapter):
        return sql(
            f'INSERT INTO "{table}"(uid,user_id,bot_id,depth,note) VALUES(?,?,?,20,?)',
            (role, actor_id, platform, "preserved"),
        )

    assert rows() == [(1, "001", actor, adapter, 10, "unchanged")]
    add("001")
    add("002")
    with owner(account_records=True):
        assert await save(30)
        assert await save(30)
    initial = rows()
    assert [r[4] for r in initial] == [30, 20, 20]
    assert [r[5] for r in initial] == ["unchanged", "preserved", "preserved"]
    for grants in ({}, {"uid_write": True, "uid_read": True}):
        with owner(**grants):
            await denied(save(0))
    with owner(account_records=True):
        await denied(asyncio.create_task(save(0)))
        await denied(save(0, actor_id="another"))
        await denied(save(0, platform="another"))
        for branch in (
            "wrong-role",
            "extra-field",
            "manual-pk",
            "wrong-value",
            "direct-dml",
            "incomplete",
            "second",
            "split-transaction",
            "nested",
        ):
            await denied(save(0))
            assert rows() == initial
        for branch in ("wrong-role", "extra-field", "manual-pk"):
            await denied(save(0, "unseen"))
            assert rows() == initial
        branch = "rollback"
        try:
            await save(0)
        except ValueError:
            pass
        else:
            raise AssertionError("callback failure was lost")
    branch = "cancel"

    async def wait_in_owner():
        with owner(account_records=True):
            await save(0)

    task = asyncio.create_task(wait_in_owner())
    await asyncio.wait_for(entered.wait(), timeout=5)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    else:
        raise AssertionError("cancellation was lost")
    assert rows() == initial
    branch = "normal"
    for ddl, undo in [
        (
            f'CREATE UNIQUE INDEX legacy ON "{table}"(depth) WHERE id IN (1,3)',
            "DROP INDEX legacy",
        ),
        (
            f'CREATE TRIGGER linked AFTER UPDATE ON "{table}" BEGIN SELECT 1; END',
            "DROP TRIGGER linked",
        ),
        (
            f'CREATE TABLE linked(debug REFERENCES "{table}"(id) ON UPDATE CASCADE)',
            "DROP TABLE linked",
        ),
    ]:
        sql(ddl)
        with owner(account_records=True):
            branch = "just-read"
            assert await save(0) == 30
            branch = "normal"
            await denied(save(20))
        assert rows() == initial
        sql(undo)
    for actor_id, platform in (("another", adapter), (actor, "another")):
        add("002", actor_id, platform)
        with owner(account_records=True):
            await denied(save(0))
            branch = "just-read"
            await denied(save(0))
            branch = "normal"
        assert rows()[:-1] == initial
        sql(f'DELETE FROM "{table}" WHERE id=?', (rows()[-1][0],))
        with binding_scope(actor_id, platform, True, account_records=True):
            assert await SkyReading.observe(actor_id, platform, "001", 77)
            assert runtime.orm.access().path != path
    assert rows() == initial

    async def concurrent(value):
        with owner(account_records=True):
            return await save(value, "new-role")

    assert all(await asyncio.gather(concurrent(101), concurrent(102)))
    assert rows()[:-1] == initial
    assert rows()[-1][1] == "new-role" and rows()[-1][4] in (101, 102)
    print(
        "Mapped owner record creation, first-row update, isolation, physical guards, rollback and cancellation passed"
    )


CASES = {"cleanup": ("ReadingRoom", cleanup), "write": ("Observatory", write)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", choices=CASES)
    parser.add_argument("--worker", type=Path, required=True)
    parser.add_argument("--worker-sha256", required=True)
    args = parser.parse_args()
    worker = args.worker.resolve()
    if sha256(worker.read_bytes()).hexdigest() != args.worker_sha256:
        parser.error("worker fingerprint mismatch")
    sys.path.insert(0, str(worker))
    with TemporaryDirectory() as temp:
        asyncio.run(check(args.case, Path(temp).resolve()))
