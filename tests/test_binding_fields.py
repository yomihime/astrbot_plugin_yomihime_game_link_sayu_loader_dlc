"""Binding field updates and consistent snapshots across private connections."""

import asyncio
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from contextvars import copy_context
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
from plugin_bindings import GsBind, binding_scope
from plugin_enumeration import EnumerationUnavailable, install_enumeration
from plugin_mys import GsUser, account_scope


class BindingDatabase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())

        class Profile(GsBind):
            path = Path(folder) / "bindings.sqlite3"

        self.model = Profile


class BindingFieldsTests(BindingDatabase):
    def setUp(self):
        super().setUp()
        with closing(sqlite3.connect(self.model.path)) as db, db:
            db.execute(
                "CREATE TABLE bindings (user_id TEXT, bot_id TEXT, group_id TEXT, "
                "uid TEXT, sr_uid TEXT, bb_uid TEXT, bbb_uid TEXT, zzz_uid TEXT, wd_uid TEXT, "
                "PRIMARY KEY(user_id,bot_id))"
            )
            db.execute(
                "INSERT INTO bindings (rowid,user_id,bot_id,group_id,uid) "
                "VALUES(9,'a','bot','room','0001'),(10,'b','bot',NULL,'0002')"
            )

    async def test_full_insert_accepts_unassigned_id_only_for_owned_records(self):
        model = self.model
        data = {"user_id": "owner", "bot_id": "bot", "id": None, "group_id": None}
        with binding_scope("owner", "bot", True, account_records=True):
            for uid in ("0001", "0002"):
                self.assertEqual(await model.full_insert_data(**data, uid=uid), 0)
            for override in (
                {"id": 40}, {"id": False}, {"user_id": "a"},
                {"bot_id": "other"}, {"group_id": "unowned"},
            ):
                with self.subTest(override=override), self.assertRaises(NotImplementedError):
                    await model.full_insert_data(**(data | override))
            rows = await model.select_data_list("owner", "bot")
            self.assertEqual([row.uid for row in rows], ["0001", "0002"])
            self.assertGreater(rows[0].id, 10)
            self.assertGreater(rows[1].id, rows[0].id)
        with binding_scope("owner", "bot", True, uid_write=True):
            with self.assertRaises(NotImplementedError):
                await model.full_insert_data(**data)

    async def test_new_role_migrates_both_tables_only_on_write(self):
        model = self.model
        with closing(sqlite3.connect(model.path)) as db, db:
            db.execute(
                "CREATE TABLE binding_extra (id INTEGER PRIMARY KEY, user_id TEXT NOT NULL, "
                "bot_id TEXT NOT NULL, group_id TEXT, uid TEXT, sr_uid TEXT, bb_uid TEXT, "
                "bbb_uid TEXT, zzz_uid TEXT, wd_uid TEXT, mys_id TEXT)"
            )
            db.execute(
                "INSERT INTO binding_extra (id, user_id, bot_id, uid) VALUES(11, 'a', 'bot', '0001')"
            )
        before = model.path.read_bytes()
        with binding_scope("a", "bot", True, account_records=True):
            rows = await model.select_data_list("a", "bot")
            self.assertEqual([(r.id, r.uid, r.pp_uid) for r in rows], [(9, "0001", None), (11, "0001", None)])
            self.assertEqual(model.path.read_bytes(), before)
            await model.update_data("a", "bot", pp_uid="007")
        with closing(sqlite3.connect(model.path)) as db, db:
            for table in ("bindings", "binding_extra"):
                self.assertIn("pp_uid", [r[1] for r in db.execute(f"PRAGMA table_info({table})")])
            db.execute("UPDATE bindings SET uid='0003' WHERE rowid=9")
            self.assertEqual(db.execute("SELECT uid, pp_uid FROM bindings WHERE rowid=9").fetchone(),
                             ("0003", "007"))
            self.assertIsNone(db.execute("SELECT pp_uid FROM bindings WHERE rowid=10").fetchone()[0])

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

    async def test_uid_only_missing_group_ack_and_invalid_game(self):
        with binding_scope("absent", "bot", True, uid_write=True):
            self.assertEqual(await self.model.update_data("absent", "bot", group_id=""), 0)
            self.assertIsNone(await self.model.get_uid_by_game("absent", "bot", "account"))
            with self.assertRaises(NotImplementedError):
                await self.model.update_data("absent", "bot", group_id="room")
            with self.assertRaises(NotImplementedError):
                await self.model.update_data("other", "bot", group_id="")
            self.assertIsNone(await self.model.select_data("absent", "bot"))
        with binding_scope("a", "bot", True, uid_write=True):
            with self.assertRaises(NotImplementedError):
                await self.model.update_data("a", "bot", group_id="")
            with self.assertRaises(ValueError):
                await self.model.get_uid_by_game("a", "bot", "account")
            with self.assertRaises(ValueError):
                await self.model.insert_uid("a", "bot", "123", game_name="insert")

    async def test_non_string_legacy_uid_has_no_list(self):
        with closing(sqlite3.connect(self.model.path)) as db, db:
            db.execute("UPDATE bindings SET uid=? WHERE user_id='a'", (b"invalid",))
        with binding_scope("a", "bot", True, uid_write=True):
            self.assertIsNone(await self.model.get_uid_list_by_game("a", "bot"))
            self.assertEqual(await self.model.switch_uid_by_game("a", "bot"), -1)
            self.assertEqual(await self.model.insert_uid("a", "bot", "002"), 0)
            self.assertEqual(await self.model.get_uid_by_game("a", "bot"), "002")

    async def test_uid_only_normalizes_empty_groups_without_clearing_an_extra_row(self):
        model = self.model
        with binding_scope("b", "bot", True, uid_write=True):
            for value in ("", None):
                self.assertEqual(await model.update_data("b", "bot", group_id=value), 0)
                self.assertEqual((await model.select_data("b", "bot")).group_id, value)
            for bad in (False, 0, "room", " "):
                with self.assertRaises(NotImplementedError):
                    await model.update_data("b", "bot", group_id=bad)
        with binding_scope("b", "bot", True, writable=True, account_records=True):
            await model.full_insert_data(user_id="b", bot_id="bot", uid="0003", group_id="extra-room")
        with binding_scope("b", "bot", True, uid_write=True):
            for value in ("", None):
                with self.assertRaises(NotImplementedError):
                    await model.update_data("b", "bot", group_id=value)
                rows = await model.select_data_list("b", "bot")
                self.assertEqual([r.group_id for r in rows], [None, "extra-room"])

    async def test_multirow_native_ids_survive_legacy_inserts(self):
        model = self.model
        with binding_scope("a", "bot", True, account_records=True):
            await model.full_insert_data(user_id="a", bot_id="bot", uid="0300")
            self.assertEqual([r.id for r in await model.select_data_list("a")], [9, 11])
            for scope in ({"uid": "0300"}, {"user_id": "a"}, {"user_id": "b", "bot_id": "bot"}):
                with self.assertRaises(NotImplementedError):
                    await model.data_exist(**scope)
            with self.assertRaises(NotImplementedError):
                await model.full_insert_data(user_id="b", bot_id="bot", uid="0500")
            with self.assertRaises(NotImplementedError):
                await model.full_insert_data(user_id="a", bot_id="bot", id=40)
        # The downgraded writer names legacy columns and allocates an implicit rowid.
        with closing(sqlite3.connect(model.path)) as db, db:
            db.execute("INSERT INTO bindings (user_id,bot_id,uid) VALUES ('c','bot','0400')")
            self.assertEqual(db.execute("SELECT rowid FROM bindings WHERE user_id='c'").fetchone(), (12,))
            db.execute("UPDATE bindings SET uid='0200' WHERE user_id='a' AND bot_id='bot'")
            db.execute("CREATE TRIGGER fail_extra BEFORE UPDATE ON binding_extra "
                       "BEGIN SELECT RAISE(ABORT, 'fixture interruption'); END")
        with binding_scope("a", "bot", True, account_records=True):
            with self.assertRaises(sqlite3.IntegrityError):
                await model.insert_data("a", "bot", uid="0300", sr_uid="1000")
            rows = await model.select_data_list("a", "bot")
            self.assertEqual([(r.id,r.uid,r.sr_uid) for r in rows], [(9,"0200",None),(11,"0300",None)])
        with binding_scope("a", "bot", True, uid_write=True):
            for fn in (model.insert_data, model.full_insert_data, model.delete_data):
                with self.assertRaises(NotImplementedError):
                    await fn(user_id="a", bot_id="bot", uid="0200")
            with self.assertRaises(NotImplementedError):
                await model.select_rows(user_id="a", bot_id="bot")

    async def test_concurrent_binding_inserts_use_one_id_sequence(self):
        async def insert(index):
            actor = "a" if index % 2 else "new-owner"
            with binding_scope(actor, "bot", True, account_records=True):
                return await self.model.full_insert_data(user_id=actor, bot_id="bot", uid=str(index))

        await asyncio.gather(*(asyncio.to_thread(asyncio.run, insert(i)) for i in range(6)))
        with closing(sqlite3.connect(self.model.path)) as db:
            rows = db.execute(
                "SELECT rowid,user_id,uid FROM bindings UNION ALL "
                "SELECT id,user_id,uid FROM binding_extra ORDER BY 1"
            ).fetchall()
        self.assertEqual([r[0] for r in rows], list(range(9, 17)))
        self.assertEqual({(r[1], r[2]) for r in rows[2:]},
                         {("a" if i % 2 else "new-owner", str(i)) for i in range(6)})


class BindingSnapshotTests(BindingDatabase):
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
            for call, args in ((self.model.insert_uid, ("000000731",)), (self.model.update_data, ())):
                with self.subTest(operation=call.__name__), self.assertRaises(NotImplementedError):
                    await call("a", "bot", *args, group_id="room")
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

    async def test_conditional_account_edits_use_only_the_current_private_owner(self):
        model = self.model
        owner = {"user_id": "owner", "bot_id": "adapter"}
        change = {"uid": "0002"}
        with binding_scope("owner", "adapter", True, account_records=True):
            await model.full_insert_data(**owner, uid="0001")
            for selector in (
                {}, {"user_id": "owner"}, {**owner, "bot_id": "other"},
                {**owner, "user_id": "other"}, {**owner, "missing": "x"},
            ):
                with self.assertRaises(NotImplementedError):
                    await model.update_data_by_data(selector, change)
            for fields in ({"group_id": "other"}, {"id": 5}, {"user_id": "other"}):
                with self.assertRaises(NotImplementedError):
                    await model.update_data_by_data(owner, fields)
            with self.assertRaises(NotImplementedError):
                await asyncio.create_task(model.update_data_by_data(owner, change))
            self.assertEqual((await model.select_data(**owner)).uid, "0001")
        for private, accounts in ((True, False), (False, True)):
            with binding_scope("owner", "adapter", private, account_records=accounts):
                with self.assertRaises(NotImplementedError):
                    await model.update_data_by_data(owner, change)

    async def test_conditional_delete_preserves_group_authority_and_legacy_reader(self):
        model = self.model
        owner = dict(user_id="owner", bot_id="adapter")
        with binding_scope("owner", "adapter", True, account_records=True, writable=True):
            await model.full_insert_data(**owner, uid="0001")
            await model.full_insert_data(**owner, uid="0002", group_id="group")
            first, second = await model.select_data_list(**owner)
        with binding_scope("owner", "adapter", True, account_records=True):
            for selector in (owner, {}, {**owner, "bot_id": "other"}):
                with self.assertRaises(NotImplementedError):
                    await model.delete_row(**selector)
            self.assertEqual(len(await model.select_data_list(**owner)), 2)
            self.assertEqual(await model.delete_row(**owner, id=first.id), 1)
            self.assertEqual(await model.delete_row(**owner, id=first.id), 0)
        with closing(sqlite3.connect(model.path)) as old_reader:
            self.assertEqual(old_reader.execute(
                "SELECT rowid, uid, group_id FROM bindings WHERE user_id=? AND bot_id=?",
                ("owner", "adapter"),
            ).fetchall(), [(second.id, "0002", "group")])


if __name__ == "__main__":
    unittest.main()
