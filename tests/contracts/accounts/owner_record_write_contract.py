"""Check mapped owner/role writes against a real packaged SQLite ORM."""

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

    plugin = "Observatory"
    source = folder / "plugins"
    source.mkdir()
    install(plugin, "", folder, source_root=source)
    runtime = PluginRuntime(folder)
    runtime.install(source, plugin)
    from gsuid_core.utils.database.base_models import BaseModel, with_session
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
        with closing(sqlite3.connect(path)) as db, db:
            return db.execute(stmt, values).fetchall()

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


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", type=Path, required=True)
    with TemporaryDirectory() as temp:
        asyncio.run(check(parser.parse_args().worker.resolve(), Path(temp).resolve()))
