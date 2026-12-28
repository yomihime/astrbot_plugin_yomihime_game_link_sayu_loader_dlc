"""Scoped writes through plugin-defined account models."""

import asyncio
import sqlite3
import sys
import unittest
from contextlib import closing, contextmanager
from dataclasses import replace
from functools import wraps
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from sqlalchemy import event, select, update
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlmodel import Field, SQLModel

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
import plugin_bindings
import plugin_orm
import plugin_record_tasks
from plugin_orm_accounts import account_columns
from plugin_orm_derived import DerivedWrite, FieldMapping, watch_enrollment
from plugin_orm_receipts import issuance_scope, pending
from plugin_orm_touch import AccountTouch, declarations
from port_errors import Unsupported


class IssuedAccount(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    reader_key: str
    adapter_key: str
    character: str
    realm: int
    secret: str
    device_key: str
    derived_value: str


class IssuedWriteTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.orm = plugin_orm.PluginORM(self.root, "test", None)
        self.enterContext(patch.object(plugin_orm, "_runtime", self.orm))
        self.enterContext(patch.object(plugin_record_tasks, "_generation", object()))
        self.mapping = FieldMapping("library", __name__, "IssuedAccount", "issuedaccount", "character",
                                    ("realm", 77), "reader_key", "adapter_key", "secret", "device_key", "derived_value")
        self.physical = account_columns(IssuedAccount.__table__)
        self.db = self.root / "owner.db"
        self.filters = {"character": "123", "realm": 77}
        self.changes = {"derived_value": "new"}
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("""CREATE TABLE issuedaccount(id INTEGER PRIMARY KEY,reader_key VARCHAR,
                adapter_key VARCHAR,character VARCHAR,realm INTEGER,secret VARCHAR,device_key VARCHAR,derived_value VARCHAR)""")
            db.executemany("INSERT INTO issuedaccount VALUES(?, 'owner','bot',?,77,'secret','device','old')",
                           [(1, "123"), (2, "123"), (3, "321")])

    @contextmanager
    def delivery(self):
        with issuance_scope() as issue, plugin_bindings.binding_scope(
            "owner", "bot", True, account_records=True
        ):
            yield lambda: issue(role="123", region="region", token="secret", device="device", bat="new")

    def grant(self):
        return DerivedWrite(IssuedAccount, self.physical, self.mapping, self.filters, self.changes)

    async def execute(self, grant, query=None, after_sql=None):
        owner = plugin_bindings._current.get()
        access = plugin_orm.Access(self.orm, self.db, True, False, owner, asyncio.current_task(),
                                   account=self.physical, derived=grant)
        if query is None:
            query = update(IssuedAccount).where(IssuedAccount.character == "123", IssuedAccount.realm == 77).values(derived_value="new")
        async with self.orm.open_engine(access) as engine, AsyncSession(engine) as session:
            await session.execute(query)
            if after_sql:
                after_sql()
            await session.commit()

    def rows(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            return db.execute("SELECT derived_value FROM issuedaccount ORDER BY id").fetchall()

    async def test_engine_refuses_a_grant_issued_for_another_store(self):
        other = plugin_orm.PluginORM(self.root, "second", None)
        with self.delivery():
            access = plugin_orm.Access(
                self.orm, self.db, True, False, plugin_bindings._current.get(), asyncio.current_task()
            )
            with self.assertRaisesRegex(Unsupported, "different store"):
                async with other.open_engine(access):
                    self.fail("foreign grant opened a database")
        self.assertFalse(other.opened)

    async def test_canonical_model_and_field_types(self):
        accounts = {IssuedAccount: self.physical}
        def resolve(mapping, plugin="library", ambiguous=()):
            return mapping.resolve(plugin, accounts, SQLModel, ambiguous)
        self.assertIs(resolve(self.mapping), IssuedAccount)
        self.assertIsNone(resolve(self.mapping, plugin="another"))
        self.assertIsNone(resolve(self.mapping, ambiguous={"issuedaccount"}))
        for mapping in (replace(self.mapping, model_module="not_loaded"),
                        replace(self.mapping, table="another"),
                        replace(self.mapping, token="device_key"),
                        replace(self.mapping, partition=("character", 77)),
                        replace(self.mapping, value="missing")):
            self.assertIsNone(resolve(mapping))

    async def test_only_the_issued_value_and_role_are_authorized(self):
        with self.delivery() as issue:
            issue()
            for filters, changes in (
                ({**self.filters, "realm": 76}, self.changes),
                ({**self.filters, "character": "321"}, self.changes),
                (self.filters, {"derived_value": "different"}),
                (self.filters, {**self.changes, "secret": "different"}),
                ({"character": "123"}, self.changes),
            ):
                with self.assertRaises(Unsupported):
                    DerivedWrite(IssuedAccount, self.physical, self.mapping, filters, changes)

    async def test_native_update_all_matches_once(self):
        with self.delivery() as issue:
            issue()
            await self.execute(self.grant())
            with self.assertRaises(Unsupported):
                self.grant()
        self.assertEqual(self.rows(), [("new",), ("new",), ("old",)])

    async def test_blank_device_requires_newly_committed_identity(self):
        filters = {**self.filters, "reader_key": "owner", "adapter_key": "bot"}
        changes = {**self.changes, "device_key": "device", "realm": 77}
        query = update(IssuedAccount)
        for k, v in filters.items():
            query = query.where(getattr(IssuedAccount, k) == v)
        query = query.values(**changes)
        # A matching credential by itself cannot authenticate a preexisting
        # empty-device row. New accounts must come from this receipt's insert.
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("DELETE FROM issuedaccount WHERE id=2")
            db.execute("UPDATE issuedaccount SET device_key='', derived_value='' WHERE id=1")
        with self.delivery() as issue:
            issue()
            with self.assertRaises(Unsupported):
                await self.execute(DerivedWrite(IssuedAccount, self.physical, self.mapping, filters, changes), query)
            with closing(sqlite3.connect(self.db)) as db, db:
                db.execute("DELETE FROM issuedaccount WHERE id=1")
            issue()
            receipt = pending()
            seed = create_async_engine("sqlite+aiosqlite:///" + self.db.as_posix())
            try:
                async with AsyncSession(seed) as session:
                    ids = watch_enrollment(session, IssuedAccount, self.mapping, receipt)
                    session.add(IssuedAccount(reader_key="owner", adapter_key="bot", character="123",
                                              realm=77, secret="secret", device_key="", derived_value=""))
                    await session.commit()
                    self.assertEqual(len(ids), 1)
                    receipt.inserted_id = ids[0]
            finally:
                await seed.dispose()
            await self.execute(DerivedWrite(IssuedAccount, self.physical, self.mapping, filters, changes), query)
        self.assertEqual(self.rows(), [("old",), ("new",)])

    async def test_mixed_rows_rollback(self):
        for key in ("secret", "device_key", "reader_key", "adapter_key"):
            with self.subTest(key=key), closing(sqlite3.connect(self.db)) as db, db:
                old = db.execute(f"SELECT {key} FROM issuedaccount WHERE id=2").fetchone()[0]
                db.execute(f"UPDATE issuedaccount SET {key}='other' WHERE id=2")
                db.commit()
                with self.delivery() as issue, self.assertRaises(Unsupported):
                    issue()
                    await self.execute(self.grant())
                db.execute(f"UPDATE issuedaccount SET {key}=? WHERE id=2", (old,))
        self.assertEqual(self.rows(), [("old",)] * 3)

    async def test_wrong_statement_and_expiration_before_commit(self):
        with self.delivery() as issue, patch("plugin_orm_receipts.monotonic", return_value=10) as clock:
            issue()
            grant = self.grant()
            with self.assertRaises(Unsupported):
                await self.execute(grant, update(IssuedAccount).values(derived_value="new"))
            issue()
            with self.assertRaises(Unsupported):
                await self.execute(self.grant(), after_sql=lambda: setattr(clock, "return_value", 21))
        self.assertEqual(self.rows(), [("old",)] * 3)

    async def test_scope_generation_and_task(self):
        with self.delivery() as issue:
            with self.assertRaises(Unsupported):
                self.grant()
            issue()
            async def detached_claim():
                with self.assertRaises(Unsupported):
                    self.grant()
            await asyncio.create_task(detached_claim())
            with patch.object(plugin_record_tasks, "_generation", object()), self.assertRaises(Unsupported):
                self.grant()
            issue()
            grant = self.grant()
            issue()
            with self.assertRaises(Unsupported):
                grant.receipt.check()
        with self.assertRaises(Unsupported):
            grant.receipt.check()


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
