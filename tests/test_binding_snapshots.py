import asyncio
from contextlib import closing
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
from plugin_bindings import GsBind, binding_scope


class BindingSnapshotTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())

        class Bind(GsBind):
            path = Path(folder) / "bindings.sqlite3"

        self.model = Bind

    async def test_read_during_first_schema_creation(self):
        with (
            closing(sqlite3.connect(self.model.path)) as writer,
            binding_scope("owner", "adapter", True, account_records=True),
        ):
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("CREATE TABLE unrelated (id INTEGER)")
            self.assertIsNone(await self.model.select_data("owner", "adapter"))
            self.assertFalse(
                await self.model.data_exist(
                    user_id="owner", bot_id="adapter", mys_id=None
                )
            )
            with self.assertRaises(NotImplementedError):
                await self.model.select_rows(
                    user_id="owner", bot_id="adapter", unknown=1
                )
            writer.rollback()
            self.assertEqual(
                writer.execute("SELECT name FROM sqlite_schema").fetchall(), []
            )

    async def test_unmigrated_bindings_and_account_mask(self):
        model = self.model
        with binding_scope("owner", "adapter", True, uid_write=True):
            self.assertEqual(await model.insert_uid("owner", "adapter", "0001"), 0)
        with (
            closing(sqlite3.connect(model.path)) as writer,
            binding_scope("owner", "adapter", True, account_records=True),
        ):
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("ALTER TABLE bindings ADD COLUMN mys_id TEXT")
            writer.execute("UPDATE bindings SET mys_id='sample',uid='0002'")
            owner = dict(user_id="owner", bot_id="adapter")
            old = await model.base_select_data(**owner, mys_id=None)
            self.assertEqual((old.uid, old.mys_id), ("0001", None))
            self.assertFalse(await model.data_exist(**owner, mys_id="sample"))
            for actor, adapter in (("other", "adapter"), ("owner", "other")):
                with self.assertRaises(NotImplementedError):
                    await model.select_data(actor, adapter)
            with self.assertRaises(NotImplementedError):
                await asyncio.create_task(model.select_data("owner", "adapter"))
            writer.commit()
            new = await model.base_select_data(**owner, mys_id="sample")
            self.assertEqual((new.id, new.uid, new.mys_id), (old.id, "0002", "sample"))
        with binding_scope("owner", "adapter", True):
            self.assertIsNone((await model.select_data("owner")).mys_id)
            with self.assertRaises(NotImplementedError):
                await model.base_select_data(**owner, mys_id="sample")
        with binding_scope("owner", "adapter", False, account_records=True):
            with self.assertRaises(NotImplementedError):
                await model.select_data("owner", "adapter")
