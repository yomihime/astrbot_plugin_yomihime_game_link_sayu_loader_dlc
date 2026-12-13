"""A status snapshot never grants the underlying administrator's private ORM access."""

import asyncio
from contextlib import contextmanager
from contextvars import copy_context
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch

from sqlalchemy import Column, Integer, select, text
from sqlalchemy.orm import declarative_base

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
from plugin_bindings import GsBind, binding_scope
from plugin_enumeration import EnumerationUnavailable, install_enumeration
from plugin_mys import GsUser
from plugin_status import collect_status
from plugin_status_inventory import active_snapshot
from port_errors import Unsupported


class Member(declarative_base()):
    __tablename__ = "member"
    id = Column(Integer, primary_key=True)


class StatusTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.data = {"member": [{"id": 5}], "users": [{"cookie": "fixture", "status": None}]}
        models = ModuleType("gsuid_core.utils.database.models")
        models.GsBind, models.GsUser = GsBind, GsUser
        self.authority = install_enumeration(
            models, admins={("reader", "adapter")}, read_rows=self.data.__getitem__
        )
        self.user = models.GsUser
        base = ModuleType("gsuid_core.utils.database.base_models")
        base.Bind, base.User = GsBind, Member
        self.enterContext(patch.dict(sys.modules, {models.__name__: models, base.__name__: base}))
        self.runtime = SimpleNamespace(
            shutdown_event=asyncio.Event(), enumeration=self.authority,
            orm=SimpleNamespace(bindings={}, accounts={Member: None}),
            status=SimpleNamespace(retired=False, plugins_status={}),
        )

    @contextmanager
    def delivery(self):
        with binding_scope("reader", "adapter", True, writable=True), self.authority.delivery():
            yield

    async def collect(self, callback):
        self.runtime.status.plugins_status["plugin"] = {"icon": None, "status": {"count": callback}}
        return await collect_status(self.runtime, [Member, self.user])

    async def test_snapshot_preserves_rows_and_expires(self):
        saved = []

        async def count():
            view = active_snapshot()
            saved.append(copy_context())
            self.data["users"].clear()
            self.assertEqual(await self.user.get_all_cookie(), ["fixture"])
            with self.assertRaises(Unsupported):
                await asyncio.create_task(self.user.get_all_cookie())

            async def read(model, session):
                return (await session.execute(select(model.id))).scalar_one()

            return await view.query(self.runtime.orm, Member, read, (), {})

        with self.assertRaises(EnumerationUnavailable):
            await self.collect(count)
        with self.delivery():
            rows = await self.collect(count)
            self.assertEqual(rows[0].badges, [("count", 5)])
            self.assertIsNone(active_snapshot())
            with self.assertRaises(Unsupported):
                saved[0].run(active_snapshot)
            self.assertEqual(await self.user.get_all_cookie(), [])
        self.runtime.shutdown_event.set()
        with self.delivery(), self.assertRaises(Unsupported):
            await self.collect(count)

    async def test_sql_cannot_write_attach_or_reconfigure_the_snapshot(self):
        for sql in (
            "UPDATE member SET id=6", "DELETE FROM member", "PRAGMA query_only=OFF",
            "ATTACH ':memory:' AS other", "CREATE TEMP TABLE t(id INTEGER)",
        ):
            async def attempt():
                async def operation(model, session):
                    await session.execute(text(sql))

                return await active_snapshot().query(self.runtime.orm, Member, operation, (), {})

            with self.subTest(sql=sql), self.delivery(), self.assertRaises(Unsupported):
                await self.collect(attempt)
            self.assertEqual(self.data["member"], [{"id": 5}])

    async def test_cancelled_callback_revokes_the_lease(self):
        ready = asyncio.Event()
        saved = []

        async def pending():
            saved.append(active_snapshot())
            ready.set()
            await asyncio.Event().wait()

        async def run():
            with self.delivery():
                return await self.collect(pending)

        task = asyncio.create_task(run())
        await asyncio.wait_for(ready.wait(), 5)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(saved[0].live)
        self.assertFalse(saved[0].rows)
