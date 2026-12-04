"""An independently named mapped usage method shares the same narrow SQL grant."""

from functools import wraps
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlmodel import Field, SQLModel

from plugin_orm_accounts import account_columns
from plugin_orm_touch import AccountTouch, declarations
from port_errors import Unsupported


def decorated(fn):
    @wraps(fn)
    async def call(*args, **kwargs):
        return await fn(*args, **kwargs)
    return call


class LibraryAccount(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    user_id: str
    bot_id: str
    cookie: str
    created_time: int | None = None
    last_used_time: int | None = None

    @classmethod
    @decorated
    async def note_usage(cls, session, minimum):
        peers = (await session.execute(select(cls).where(cls.id >= minimum).order_by(cls.id))).scalars().all()
        assert len(peers) == 3
        peer = peers[0]
        peer.last_used_time = 888
        if peer.created_time is None:
            peer.created_time = 888
        return True

    @classmethod
    @decorated
    async def lookup(cls, session, minimum):
        return (await session.execute(select(cls).where(cls.id >= minimum))).scalars().first()


class AccountUsageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.clock = self.enterContext(patch("plugin_orm_touch.time.time", return_value=888))
        self.engine = create_async_engine("sqlite+aiosqlite://")
        self.addAsyncCleanup(self.engine.dispose)
        async with self.engine.begin() as conn:
            await conn.run_sync(LibraryAccount.__table__.create)
        self.owner = SimpleNamespace(actor="reader", adapter="local")
        self.physical = account_columns(LibraryAccount.__table__)
        self.touch = AccountTouch(LibraryAccount, self.physical, self.owner)
        async with AsyncSession(self.engine) as seed:
            for cookie, created in (("group", None), ("group", 122), ("unrelated", 34)):
                seed.add(LibraryAccount(user_id="reader", bot_id="local", cookie=cookie, created_time=created))
            await seed.commit()

    async def exercise(self, change=None):
        def verify(_conn, _cursor, sql, params, ctx, many):
            self.touch.statement(sql, params, ctx, many)
        event.listen(self.engine.sync_engine, "before_cursor_execute", verify)
        try:
            async with AsyncSession(self.engine) as real:
                result = await LibraryAccount.note_usage(self.touch.session(real), 1)
                self.assertTrue(result)
                if change:
                    change(self.touch.rows[1][0])
                await self.touch.flush(real)
                await real.commit()
        finally:
            event.remove(self.engine.sync_engine, "before_cursor_execute", verify)

    async def test_independent_name_and_table_supported_and_same_signature_lookup_preserved(self):
        self.assertEqual(declarations(LibraryAccount, self.physical), {LibraryAccount.note_usage.__wrapped__})
        await self.exercise()
        async with AsyncSession(self.engine) as session:
            self.assertEqual((await session.execute(select(
                LibraryAccount.created_time, LibraryAccount.last_used_time
            ).order_by(LibraryAccount.id))).all(), [(888, 888), (122, None), (34, None)])

    async def test_other_changed_field_rejected_before_flush(self):
        with self.assertRaises(Unsupported):
            await self.exercise(lambda row: setattr(row, "cookie", "other"))
        async with AsyncSession(self.engine) as session:
            self.assertEqual((await session.get(LibraryAccount, 1)).cookie, "group")
            self.assertIsNone((await session.get(LibraryAccount, 1)).last_used_time)

    async def test_non_clock_value_rejected(self):
        with self.assertRaises(Unsupported):
            await self.exercise(lambda row: setattr(row, "last_used_time", 887))

    async def test_existing_creation_time_and_added_or_deleted_rows_refused(self):
        for change in ("replace creation", "add", "delete"):
            touch = AccountTouch(LibraryAccount, self.physical, self.owner)
            def verify(conn, cursor, sql, params, ctx, many):
                touch.statement(sql, params, ctx, many)
            event.listen(self.engine.sync_engine, "before_cursor_execute", verify)
            try:
                async with AsyncSession(self.engine) as session:
                    row = (await touch.session(session).execute(select(LibraryAccount).where(
                        LibraryAccount.id == 2
                    ))).scalars().one()
                    if change == "add":
                        session.add(LibraryAccount(user_id="reader", bot_id="local", cookie="new"))
                    elif change == "delete":
                        await session.delete(row)
                    else:
                        row.created_time = 888
                    with self.assertRaises(Unsupported, msg=change):
                        await touch.flush(session)
            finally:
                event.remove(self.engine.sync_engine, "before_cursor_execute", verify)

    async def test_scalar_projection_and_unrelated_reads_refused(self):
        self.assertFalse(self.touch.permits(sqlite3.SQLITE_READ, self.physical[0], "cookie", "main", None))
        async with AsyncSession(self.engine) as session:
            async def run():
                await self.touch.session(session).execute(select(LibraryAccount.cookie))
            def verify(conn, cursor, sql, params, ctx, many):
                self.touch.statement(sql, params, ctx, many)
            event.listen(self.engine.sync_engine, "before_cursor_execute", verify)
            try:
                with self.assertRaises(Unsupported):
                    await run()
            finally:
                event.remove(self.engine.sync_engine, "before_cursor_execute", verify)
