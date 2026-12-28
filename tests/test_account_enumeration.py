"""Owner-scoped UID discovery, inventory snapshots and lease revocation."""

import asyncio
import sys
import tempfile
import unittest
from contextlib import contextmanager
from contextvars import copy_context
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

from sqlalchemy import Column, Integer, select, text
from sqlalchemy.orm import declarative_base

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
from plugin_bindings import GsBind, binding_scope
from plugin_enumeration import EnumerationUnavailable, install_enumeration
from plugin_mys import GsUser, account_scope
from plugin_status import collect_status
from plugin_status_inventory import active_snapshot
from port_errors import Unsupported


def install(**kwargs):
    models = SimpleNamespace(GsBind=GsBind, GsUser=GsUser)
    authority = install_enumeration(models, **kwargs)
    return models, authority


class EnumerationTests(unittest.IsolatedAsyncioTestCase):
    async def test_stopping_inventory_revokes_a_live_lease_without_revoking_its_successor(self):
        settings = dict(admins={("admin", "adapter")}, read_rows=lambda _: [])
        models, first = install(**settings)
        with binding_scope("admin", "adapter", True, writable=True):
            with first.delivery():
                self.assertEqual(await models.GsBind.get_all_data(), [])
                first.retire()
                with self.assertRaises(EnumerationUnavailable):
                    await models.GsBind.get_all_data()
            replacement, second = install(**settings)
            first.retire()
            with second.delivery():
                self.assertEqual(await replacement.GsBind.get_all_data(), [])

    async def test_default_and_ordinary_contexts_never_open_inventory(self):
        with binding_scope("admin", "adapter", True, writable=True):
            public, disabled = install()
            with self.assertRaises(EnumerationUnavailable):
                await public.GsBind.get_all_uid_list_by_game("adapter")
            with self.assertRaises(EnumerationUnavailable):
                await public.GsBind.get_group_all_uid("%")
            with self.assertRaises(EnumerationUnavailable), disabled.delivery():
                self.fail("production acquired an unconfigured grant")
        source = Mock(side_effect=AssertionError("read before authorization"))
        models, authority = install(admins={("admin", "adapter")}, read_rows=source)
        for actor, adapter, private, writable in (
            ("member", "adapter", True, True),
            ("admin", "other", True, True),
            ("admin", "adapter", False, True),
            ("admin", "adapter", True, False),
        ):
            with (
                self.subTest(
                    actor=actor, adapter=adapter, private=private, writable=writable
                ),
                binding_scope(actor, adapter, private, writable=writable),
            ):
                with self.assertRaises(EnumerationUnavailable), authority.delivery():
                    self.fail("foreign role was granted inventory access")
                with self.assertRaises(EnumerationUnavailable):
                    await models.GsUser.get_all_cookie()
                with self.assertRaises(EnumerationUnavailable):
                    await models.GsBind.get_group_all_uid("")
        source.assert_not_called()

    async def test_scope_expiry_copy_and_profile_change(self):
        rows = {
            "users": [
                {"cookie": "synthetic-only", "stoken": "test-token", "status": None}
            ],
            "bindings": [{"uid": "one_two", "bot_id": "adapter"}],
        }
        source = Mock(side_effect=rows.__getitem__)
        models, authority = install(admins={("admin", "adapter")}, read_rows=source)
        with binding_scope("admin", "adapter", True, writable=True):
            with self.assertRaises(EnumerationUnavailable):
                await models.GsUser.get_all_cookie()
            with authority.delivery():
                self.assertEqual(
                    await models.GsBind.get_all_uid_list_by_game("adapter"),
                    ["one", "two"],
                )
                self.assertEqual(await models.GsUser.get_all_stoken(), ["test-token"])
                cloned = await models.GsUser.get_all_data()
                cloned[0].cookie = "edited-copy"
                saved = copy_context()
                self.assertEqual(
                    await models.GsUser.get_all_cookie(), ["synthetic-only"]
                )
                with self.assertRaises(EnumerationUnavailable):
                    await asyncio.create_task(models.GsUser.get_all_cookie())
                with (
                    binding_scope("admin", "adapter", True, writable=True),
                    self.assertRaises(EnumerationUnavailable),
                ):
                    await models.GsUser.get_all_cookie()
            # Resume the captured Context on the original task after delivery exit.
            with self.assertRaises(EnumerationUnavailable):
                saved.run(authority.rows, "users", models.GsUser)
            with authority.delivery():
                next_models, _ = install(
                    admins={("admin", "adapter")},
                    read_rows=Mock(side_effect=AssertionError()),
                )
                for model in (models.GsUser, next_models.GsUser):
                    with self.assertRaises(EnumerationUnavailable):
                        await model.get_all_cookie()
            with self.assertRaises(EnumerationUnavailable), authority.delivery():
                self.fail("stale profile issued a new grant")
        self.assertEqual(source.call_count, 4)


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


class OwnerUidTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())

        class Profile(GsBind):
            path = Path(folder) / "bindings.sqlite3"

        self.model = Profile

    async def test_list_operations_preserve_existing_owner_and_profile(self):
        # Create a pre-existing record with the original binding port.
        with binding_scope("a", "bot", True, writable=True):
            await self.model.insert_uid("a", "bot", "000000731", lenth_limit=9)
        with binding_scope("a", "bot", True, uid_write=True):
            self.assertEqual(await self.model.insert_uid("a", "bot", "000000731"), -2)
            self.assertEqual(await self.model.insert_uid("a", "bot", "000000732"), 0)
            self.assertEqual(await self.model.switch_uid_by_game("a", "bot"), 0)
            self.assertEqual(await self.model.delete_uid("a", "bot", "000000731"), 0)
            self.assertEqual(await self.model.update_data("a", "bot", group_id=""), 0)
        with binding_scope("a", "bot", True):
            self.assertEqual(await self.model.get_uid_by_game("a", "bot"), "000000732")
        with binding_scope("b", "bot", True, uid_write=True):
            self.assertIsNone(await self.model.get_uid_by_game("b", "bot"))
            with self.assertRaises(NotImplementedError):
                await self.model.get_uid_by_game("a", "bot")

    async def test_uid_action_cannot_supply_credentials_enumerate_or_set_group(self):
        models = SimpleNamespace(GsBind=self.model, GsUser=GsUser)
        authority = install_enumeration(
            models, admins={("a", "bot")}, read_rows=lambda _: ()
        )
        with binding_scope("a", "bot", True, uid_write=True):
            for uid in ("x", "０１２３４５", "0" * 33):
                self.assertEqual(
                    await self.model.insert_uid("a", "bot", uid, is_digit=False), -3
                )
            with self.assertRaises(NotImplementedError):
                await self.model.insert_uid("a", "bot", "000000731", group_id="room")
            with self.assertRaises(NotImplementedError):
                await self.model.update_data("a", "bot", group_id="room")
            with self.assertRaises(PermissionError), account_scope("gs", object()):
                self.fail("unexpected credential capability")
            with self.assertRaises(EnumerationUnavailable), authority.delivery():
                self.fail("unexpected inventory capability")
            with self.assertRaises(NotImplementedError):
                await asyncio.create_task(
                    self.model.insert_uid("a", "bot", "000000731")
                )
            copied = copy_context()
        with self.assertRaises(NotImplementedError):
            await asyncio.create_task(
                self.model.insert_uid("a", "bot", "000000731"), context=copied
            )
        with binding_scope("a", "bot", True, uid_read=False):
            with self.assertRaises(NotImplementedError):
                await self.model.get_uid_by_game("a", "bot")
