import asyncio
from contextlib import closing
from contextvars import copy_context
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
from plugin_bindings import GsBind, binding_scope


class BindingFieldsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())

        class Profile(GsBind):
            path = Path(folder) / "bindings.sqlite3"

        self.model = Profile
        with closing(sqlite3.connect(Profile.path)) as db, db:
            db.execute(
                "CREATE TABLE bindings (user_id TEXT, bot_id TEXT, group_id TEXT, "
                "uid TEXT, sr_uid TEXT, bb_uid TEXT, bbb_uid TEXT, zzz_uid TEXT, wd_uid TEXT, "
                "PRIMARY KEY(user_id,bot_id))"
            )
            db.execute(
                "INSERT INTO bindings (rowid,user_id,bot_id,group_id,uid) "
                "VALUES(9,'a','bot','room','0001'),(10,'b','bot',NULL,'0002')"
            )

    async def test_private_fields_and_identity(self):
        model = self.model
        with binding_scope("a", "bot", True, account_records=True):
            await model.update_data("a", "bot", mys_id="0008", uid="0003_0001")
            for actor, bot in (("b", "bot"), ("a", "alt")):
                with self.assertRaises(NotImplementedError):
                    await model.update_data(actor, bot, mys_id="0007")
                with self.assertRaises(NotImplementedError):
                    await model.select_data(actor, bot)
            for change in ({"id": 12}, {"rowid": "1"}, {"cookie": "sample"},
                           {"group_id": "newroom", "mys_id": "0007"}):
                with self.assertRaises(NotImplementedError):
                    await model.update_data("a", "bot", **change)
            with self.assertRaises(NotImplementedError):
                await asyncio.create_task(model.update_data("a", "bot", mys_id=None))
            context = copy_context()
        with self.assertRaises(NotImplementedError):
            await asyncio.create_task(model.select_data("a", "bot"), context=context)
        for options in ({}, {"uid_write": True}, {"writable": True}):
            with binding_scope("a", "bot", True, **options):
                row = await model.select_data("a", "bot")
                self.assertIsNone(row.mys_id)
                self.assertEqual((row.id, row.uid, row.group_id), (9, "0003_0001", "room"))
                for field in ("mys_id", "uid", "sr_uid"):
                    with self.assertRaises(NotImplementedError):
                        await model.update_data("a", "bot", **{field: None})
        with binding_scope("a", "bot", False, account_records=True):
            with self.assertRaises(NotImplementedError):
                await model.update_data("a", "bot", uid=None)
        with binding_scope("a", "bot", True, account_records=True):
            self.assertEqual((await model.select_data("a")).mys_id, "0008")
        with binding_scope("b", "bot", True, account_records=True):
            row = await model.select_data("b")
            self.assertEqual((row.id, row.uid, row.mys_id), (10, "0002", None))

    async def test_failed_first_update_rolls_back_schema_and_data(self):
        with closing(sqlite3.connect(self.model.path)) as db, db:
            db.execute("CREATE TRIGGER reject_migration BEFORE UPDATE ON bindings "
                       "BEGIN SELECT RAISE(ABORT, 'fixture interruption'); END")
        with binding_scope("a", "bot", True, account_records=True):
            with self.assertRaises(sqlite3.IntegrityError):
                await self.model.update_data("a", "bot", mys_id="0004", uid="0003")
        with closing(sqlite3.connect(self.model.path)) as db:
            self.assertNotIn("mys_id", [r[1] for r in db.execute("PRAGMA table_info(bindings)")])
            self.assertEqual(db.execute("SELECT rowid,uid FROM bindings ORDER BY rowid").fetchall(),
                             [(9, "0001"), (10, "0002")])


if __name__ == "__main__":
    unittest.main()
