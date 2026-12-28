"""SQLite schema upgrades, transactional visibility and durability."""

import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "worker")]
from contracts.storage.sqlite_transaction_contract import driver_control
from plugin_orm_schema import reconcile, snapshot
from port_errors import Unsupported


class SchemaUpgradeTests(unittest.TestCase):
    def setUp(self):
        self.template = self.enterContext(closing(sqlite3.connect(":memory:")))
        self.user = self.enterContext(closing(sqlite3.connect(":memory:")))
        for db in (self.template, self.user):
            db.execute("CREATE TABLE settings(id INTEGER PRIMARY KEY, owner TEXT)")
        self.user.execute("INSERT INTO settings VALUES (1, 'user')")
        self.user.commit()
        self.models = {"settings": {"id", "owner", "lang"}, "record": {"id"}}

    def sync(self):
        schema = snapshot(self.template.execute, self.models)
        with self.user:
            self.user.execute("BEGIN")
            reconcile(self.user.execute, schema, self.models)

    def names(self):
        return [r[1] for r in self.user.execute("PRAGMA table_info(settings)")]

    def test_final_schema_reapplied_to_old_owner_without_hook_or_data_replay(self):
        self.template.executescript("""
            ALTER TABLE settings ADD COLUMN lang VARCHAR DEFAULT 'x,'')' NOT NULL;
            CREATE INDEX lang_index ON settings(lang);
            CREATE TABLE record(id INTEGER PRIMARY KEY);
            INSERT INTO record VALUES (12);
            INSERT INTO settings(id,owner) VALUES (75, 'bootstrap');
        """)
        self.sync()
        self.sync()
        self.assertEqual(
            self.user.execute("SELECT * FROM settings").fetchall(),
            [(1, "user", "x,')")],
        )
        self.assertEqual(self.user.execute("SELECT * FROM record").fetchall(), [])
        self.assertEqual(
            self.user.execute("PRAGMA index_info(lang_index)").fetchone()[2], "lang"
        )

    def test_template_and_owner_additional_fields_are_not_shared(self):
        self.template.execute("ALTER TABLE settings ADD COLUMN retired TEXT")
        self.user.execute("ALTER TABLE settings ADD COLUMN local_only TEXT")
        self.sync()
        self.assertEqual(self.names(), ["id", "owner", "local_only"])
        self.template.execute("ALTER TABLE settings ADD COLUMN lang TEXT")
        with self.assertRaises(Unsupported):
            self.sync()
        self.assertEqual(self.names(), ["id", "owner", "local_only"])

    def test_failed_unique_index_rolls_back_column_and_all_rows(self):
        self.user.execute("INSERT INTO settings VALUES (2, 'other')")
        self.user.commit()
        self.template.executescript("""
            ALTER TABLE settings ADD COLUMN lang TEXT DEFAULT 'fixed';
            CREATE UNIQUE INDEX lang_singleton ON settings(lang);
        """)
        with self.assertRaises(sqlite3.IntegrityError):
            self.sync()
        self.assertEqual(self.names(), ["id", "owner"])
        self.assertEqual(
            self.user.execute("SELECT owner FROM settings ORDER BY id").fetchall(),
            [("user",), ("other",)],
        )

    def test_unsupported_constraints_do_not_create_weaker_columns(self):
        for declaration in (
            "TEXT CHECK(length(lang)>0)",
            "TEXT REFERENCES record(id)",
            "TEXT GENERATED ALWAYS AS (owner)",
            "TEXT NOT NULL",
        ):
            with self.subTest(declaration=declaration):
                with closing(sqlite3.connect(":memory:")) as fixture:
                    fixture.execute(
                        f"CREATE TABLE settings(id INTEGER PRIMARY KEY, owner TEXT, lang {declaration})"
                    )
                    schema = snapshot(fixture.execute, self.models)
                    with self.assertRaises(Unsupported), self.user:
                        self.user.execute("BEGIN")
                        reconcile(self.user.execute, schema, self.models)
                self.assertEqual(self.names(), ["id", "owner"])

    def test_retained_column_drift_blocks_only_a_requested_addition(self):
        for decl in (
            "TEXT NOT NULL",
            "TEXT DEFAULT 'fallback'",
            "TEXT COLLATE NOCASE",
            "TEXT CHECK(length(owner)>0)",
            "TEXT REFERENCES parent(id)",
        ):
            with (
                self.subTest(declaration=decl),
                closing(sqlite3.connect(":memory:")) as src,
            ):
                src.execute(
                    f"CREATE TABLE settings(id INTEGER PRIMARY KEY, owner {decl})"
                )
                reconcile(
                    self.user.execute, snapshot(src.execute, self.models), self.models
                )
                src.execute("ALTER TABLE settings ADD COLUMN lang TEXT")
                with self.assertRaises(Unsupported), self.user:
                    self.user.execute("BEGIN")
                    reconcile(
                        self.user.execute,
                        snapshot(src.execute, self.models),
                        self.models,
                    )
                self.assertEqual(self.names(), ["id", "owner"])

    def test_new_foreign_table_and_index_collision_rollback(self):
        self.template.execute("CREATE TABLE record(id INTEGER REFERENCES settings(id))")
        with self.assertRaises(Unsupported):
            self.sync()
        self.template.executescript("""
            DROP TABLE record;
            ALTER TABLE settings ADD COLUMN lang TEXT;
            CREATE INDEX lookup ON settings(lang);
        """)
        self.user.executescript(
            "CREATE TABLE local(x TEXT); CREATE INDEX lookup ON local(x)"
        )
        with self.assertRaises(Unsupported):
            self.sync()
        self.assertEqual(self.names(), ["id", "owner"])
        self.assertEqual(
            self.user.execute("PRAGMA index_info(lookup)").fetchone()[2], "x"
        )


@unittest.skipUnless(
    hasattr(sqlite3, "LEGACY_TRANSACTION_CONTROL"),
    "requires Python sqlite3 transaction controls",
)
class TransactionControlTests(unittest.TestCase):
    def test_first_savepoint_durability_and_read_view(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = driver_control(Path(tmp))
        legacy, explicit = report["driver_default"], report["explicit_begin"]
        self.assertEqual(legacy["autocommit"], sqlite3.LEGACY_TRANSACTION_CONTROL)
        for field in (
            "first_savepoint_survived",
            "ddl_survived_rollback",
            "repeat_read_saw_intervening_commit",
        ):
            self.assertTrue(legacy[field], field)
            self.assertFalse(explicit[field], field)
        self.assertFalse(legacy["outer_transaction_after_release"])
        self.assertTrue(explicit["outer_transaction_after_release"])
