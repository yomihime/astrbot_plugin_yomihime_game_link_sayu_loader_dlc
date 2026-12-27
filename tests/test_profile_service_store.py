"""Configuration authority, migration recovery and live route state in one profile."""

import asyncio
from contextlib import closing
from contextvars import copy_context
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
import sayu_compat as loader
from port_errors import Unsupported
from service_settings import management_scope


class ProfileStoreTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.install()

    def install(self, name="probe", path=None):
        loader.install(name, "cp", path or self.root, runtime_mode="package")
        from gsuid_core.config import plugin_config_store
        from gsuid_core.sv import config_plugins

        self.store = plugin_config_store
        self.assertIs(self.store.get_all(), config_plugins)

    def test_independent_store_shares_authority_but_not_dirty_or_retired_state(self):
        from gsuid_core.config import PluginConfigStore

        with management_scope(writable=True):
            self.store.set("probe", {"priority": 5})
            self.store.save_all()
            other = PluginConfigStore()
            self.store.get("probe")["priority"] = 7
            self.assertEqual(other.get("probe")["priority"], 5)
            other.set("probe", {"priority": 3})
            other.save_dirty()
            self.assertEqual(PluginConfigStore().get("probe")["priority"], 3)
            with self.assertRaises(RuntimeError):
                self.store.save_all()
            with self.assertRaises(Unsupported):
                other.set("foreign", {"enabled": True})
        with self.assertRaises(Unsupported):
            other.save_all()
        self.install()
        with management_scope(writable=True):
            for action in (other.get_all, other.save_dirty, PluginConfigStore):
                with self.assertRaises(Unsupported):
                    action()

    def test_routing_uses_the_active_projection_and_declared_role(self):
        plugin = loader.Plugins("probe", force_prefix=["cp"])
        service = loader.SV("test")
        restricted = loader.SV("admins", pm=0)

        @service.on_command("show")
        async def callback(bot, event):
            await bot.send("visible")

        @restricted.on_command("restricted")
        async def admin(bot, event):
            self.fail("profile settings elevated the caller")

        def dispatch(command):
            return asyncio.run(
                loader.dispatch(command, actor_id="actor", conversation_kind="direct")
            )

        with management_scope(writable=True):
            config = self.store.get("probe")
            config["sv"]["test"]["enabled"] = False
            service.set(priority=14)
            self.assertTrue(service.enabled)
            self.assertFalse(config["sv"]["test"]["enabled"])
            self.assertEqual(dispatch("cpshow"), [{"text": "visible"}])
            service.disable()
            self.assertFalse(service.enabled)
            with self.assertRaises(loader.NoMatch):
                dispatch("cpshow")
            service.enable()
            self.assertEqual(config["sv"]["test"]["priority"], 14)
            self.assertEqual(dispatch("cpshow"), [{"text": "visible"}])
            plugin.set(enabled=False, is_lazy=False)
            self.assertFalse(config["enabled"])
            self.store.set(
                "probe", {"enabled": True, "sv": {"admins": {"enabled": True}}}
            )
            self.assertFalse(plugin.enabled)
            with self.assertRaises(loader.NoMatch):
                dispatch("cpshow")
            plugin.set(enabled=True)
            self.assertEqual(dispatch("cpshow"), [{"text": "visible"}])
            with self.assertRaises(loader.NoMatch):
                dispatch("cprestricted")
            self.assertEqual(restricted.pm, 0)
            self.assertEqual(service.priority, 14)

    def test_argument_edits_are_checked_and_detached_on_close(self):
        raw = {"priority": 2, "sv": {"test": {"enabled": True}}, "prefix": ["old"]}
        with management_scope(writable=True):
            self.store.set("probe", raw)
            view = self.store.get("probe")
            nested = view["sv"]["test"]
            prefixes = view["prefix"]
            raw["sv"]["test"]["enabled"] = False
            self.assertFalse(nested["enabled"])
            nested["priority"] = 11
            self.assertEqual(raw["sv"]["test"]["priority"], 11)
            raw["prefix"].append("next")
            prefixes.append("extra")
            self.assertEqual(raw["prefix"], ["old", "next", "extra"])
            raw["priority"] = True
            with self.assertRaises(ValueError):
                self.store.save_all()
            raw["priority"] = 8
            raw["sv"]["test"]["pm"] = 0
            with self.assertRaises(Unsupported):
                self.store.save_all()
            del raw["sv"]["test"]["pm"]
            self.assertFalse((self.root / "services.sqlite3").exists())
            raw["sv"]["test"] = {"priority": 16}
            nested["priority"] = 17
            self.assertEqual(view["sv"]["test"]["priority"], 16)
            raw["priority"] = 12
        raw["priority"] = 19
        raw["prefix"].clear()
        self.assertEqual(view["priority"], 12)
        self.assertIs(prefixes, view["prefix"])
        self.assertEqual(prefixes, ["old", "next", "extra"])
        with management_scope(writable=True):
            self.store.save_dirty()
        self.install()
        self.assertEqual(self.store.get("probe")["priority"], 12)

    def test_invalid_last_write_revokes_captured_scope(self):
        raw = {"priority": 5}
        with self.assertRaises(Unsupported), management_scope(writable=True):
            self.store.set("probe", raw)
            view = self.store.get("probe")
            saved_grant = copy_context()
            raw.update(priority=8, pm=0)
        self.assertEqual(view["priority"], 5)
        with self.assertRaises(Unsupported):
            saved_grant.run(view.update, priority=12)

    def test_raw_route_replacement_takes_effect_on_new_service_only(self):
        plugin = loader.Plugins("probe", prefix=["old"], force_prefix=["forced"])
        first = loader.SV("first")
        with management_scope(writable=True):
            view = self.store.get("probe")
            view.update(prefix=["next"], force_prefix=["ignored"], enabled=False)
            view["sv"]["first"].update(enabled=False, priority=18)
            self.assertTrue(plugin.enabled)
            self.assertEqual(plugin.prefixes, ("old", "forced"))
            self.assertIs(loader.SV("first"), first)
            self.assertTrue(plugin.enabled)
            self.assertIs(loader.SV("second").plugins, plugin)
            self.assertFalse(plugin.enabled)
            self.assertEqual(plugin.prefixes, ("next", "forced"))
            self.assertTrue(first.enabled)
            self.assertEqual(first.priority, 5)
            self.store.save_all()
        self.install()
        reloaded = loader.SV("first")
        self.assertFalse(reloaded.enabled)
        self.assertEqual(reloaded.priority, 18)

    def test_unknown_or_foreign_fields_are_rejected_atomically(self):
        with management_scope(writable=True):
            self.store.set("probe", {"priority": 2, "sv": {"test": {"enabled": False}}})
            view = self.store.get("probe")
            for bad in [
                {"priority": 9, "pm": 0},
                {"unknown": 1},
                {"sv": {"test": {"enabled": True, "white_list": []}}},
            ]:
                with self.assertRaises(Unsupported):
                    view.update(bad)
                self.assertEqual(view["priority"], 2)
                self.assertFalse(view["sv"]["test"]["enabled"])
            for action in [
                lambda: self.store.get("foreign"),
                lambda: self.store.get_all()["foreign"],
                lambda: self.store.set("foreign", {}),
                lambda: self.store.save("foreign"),
                lambda: view.get("pm"),
                lambda: self.store.mark_dirty("foreign"),
            ]:
                with self.assertRaises(Unsupported):
                    action()
            with self.assertRaises(ValueError):
                self.store.set("probe", {"priority": True})
            self.assertIs(view, self.store.get("probe"))

    def test_registered_declarations_are_readable_without_granting_policy_writes(self):
        from gsuid_core.sv import config_plugins

        plugin = loader.Plugins(
            "probe", pm=3, area="GROUP", bot_white_list=["receiver"]
        )
        service = loader.SV("admins", pm=2, area="GROUP", white_list=["room"])
        view = config_plugins["probe"]
        nested = view["sv"]["admins"]
        self.assertEqual(
            (view["name"], view.get("pm"), view["area"]), ("probe", 3, "GROUP")
        )
        self.assertEqual(
            dict(nested), {"enabled": True, "priority": 5, "pm": 2, "area": "GROUP"}
        )
        for node in (view, nested):
            self.assertEqual(len(node), len(dict(node.items())))
            self.assertEqual(node.copy(), dict(node))
            self.assertTrue({"pm", "area"}.issubset(node.keys()))
            for key in ("white_list", "black_list", "bot_white_list", "bot_black_list"):
                self.assertNotIn(key, list(node))
                with self.assertRaises(Unsupported):
                    node.get(key)

        with management_scope(writable=True):
            for node, key, value in (
                (view, "name", "other"),
                (view, "pm", 6),
                (nested, "area", "ALL"),
            ):
                with self.assertRaises(Unsupported):
                    node.update({"priority": 9, key: value})
                with self.assertRaises(Unsupported):
                    del node[key]
                self.assertEqual(node["priority"], 5)
            with self.assertRaises(Unsupported):
                self.store.set("probe", view.copy())
            with self.assertRaises(Unsupported):
                plugin.set(area="ALL")
            with self.assertRaises(Unsupported):
                service.set(pm=6)
        plugin.area = "ALL"
        service.pm = 6
        self.assertEqual((view["area"], nested["pm"]), ("GROUP", 2))
        self.install()
        for node in (view, nested):
            with self.assertRaises(Unsupported):
                node["pm"]
            with self.assertRaises(Unsupported):
                list(node)

    def test_only_live_local_declarations_supply_metadata_and_none_is_persisted(self):
        from gsuid_core.config import PluginConfigStore

        loader.Plugins("probe", pm=3)
        loader.SV("admins", pm=2, area="GROUP")
        loader.SV("named", plugin_name="Display")
        view = self.store.get("probe")
        with self.assertRaises(Unsupported):
            view["sv"]["named"]["pm"]
        with management_scope(writable=True):
            raw = {"priority": 7, "sv": {"admins": {"enabled": False}}}
            self.store.set("probe", raw)
            current = self.store.get("probe")
            self.assertEqual(current["pm"], 3)
            self.assertEqual(current["sv"]["admins"]["area"], "GROUP")
            self.store.save_all()
            reopened = PluginConfigStore().get("probe")
            self.assertEqual(reopened, raw)
            with self.assertRaises(Unsupported):
                reopened["pm"]
        self.assertEqual(raw, {"priority": 7, "sv": {"admins": {"enabled": False}}})
        with closing(sqlite3.connect(self.root / "services.sqlite3")) as db:
            (payload,) = db.execute(
                "SELECT payload FROM profile_service_config"
            ).fetchone()
        self.assertEqual(json.loads(payload), raw)
        self.install()
        loader.SV("admins", pm=1, area="DIRECT")
        restored = self.store.get("probe")["sv"]["admins"]
        self.assertEqual(
            (restored["pm"], restored["area"], restored["enabled"]),
            (1, "DIRECT", False),
        )

    def test_retained_arguments_views_and_grants_cannot_write_after_expiry(self):
        arg = {"sv": {"test": {"enabled": True}}}
        with management_scope(writable=True):
            self.store.set("probe", arg)
            view = self.store.get_all()["probe"]["sv"]["test"]
            saved_grant = copy_context()
        arg["sv"]["test"]["enabled"] = False
        self.assertTrue(view["enabled"])
        for action in [
            lambda: view.update({"enabled": False}),
            view.clear,
            lambda: saved_grant.run(view.pop, "enabled"),
            self.store.save_all,
            self.store.save_dirty,
            lambda: self.store.mark_dirty("probe"),
        ]:
            with self.assertRaises(Unsupported):
                action()
        with management_scope(writable=True):
            old = self.store
            self.install("other", self.root / "other")
            with self.assertRaises(Unsupported):
                self.store.set("other", {})
            with self.assertRaises(Unsupported):
                old.get("probe")
            with self.assertRaises(Unsupported):
                view.get("enabled")
        with management_scope(writable=True):
            self.store.set("other", {"priority": 1})

    def install_standalone(self):
        source = self.root / "source"
        source.mkdir(exist_ok=True)
        (source / "probe.py").touch()
        loader.install("probe", "cp", self.root, source_root=source, runtime_mode="package")
        from gsuid_core.config import plugin_config_store

        self.store = plugin_config_store
        plugin = loader.Plugins("probe", force_prefix=["!"])
        service = loader.SV("lookup")

        @service.on_command("read")
        async def callback(bot, event):
            await bot.send("owner")

        return plugin, service

    def test_single_file_registration_reopens_its_physical_partition(self):
        path = self.root / "services.sqlite3"
        saved = {"enabled": True, "priority": 9, "sv": {"lookup": {"enabled": False}}}
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE profile_service_config(name TEXT PRIMARY KEY,payload TEXT)")
            db.execute("INSERT INTO profile_service_config VALUES(?,?)", ("probe.py", json.dumps(saved)))

        plugin, service = self.install_standalone()
        from gsuid_core import logger
        from gsuid_core.config import PluginConfigStore
        from plugin_trace import TraceScope

        self.assertEqual(TraceScope(logger).resources.name, sha256(b"probe.py").hexdigest())
        self.assertEqual(set(self.store.get_all()), {"probe"})
        self.assertEqual(plugin.priority, 9)
        self.assertFalse(service.enabled)
        self.assertEqual(PluginConfigStore().get("probe")["priority"], 9)
        self.assertEqual(self.store.get("probe.py"), {})
        with self.assertRaises(Unsupported):
            self.store.get("other.py")
        with management_scope(writable=True):
            service.enable()
            service.set(priority=7, is_lazy=False)
        _, service = self.install_standalone()
        self.assertTrue(service.enabled)
        self.assertEqual(service.priority, 7)
        with self.assertRaises(loader.NoMatch):
            asyncio.run(loader.dispatch("read", actor_id="actor", conversation_kind="direct"))
        self.assertEqual(
            asyncio.run(loader.dispatch("!read", actor_id="actor", conversation_kind="direct")),
            [{"text": "owner"}],
        )
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("SELECT name FROM profile_service_config").fetchall(), [("probe.py",)])
        with self.assertRaises(Unsupported):
            self.install("probe")

    def test_filename_settings_do_not_mutate_registered_services(self):
        folder = self.root / "plugins_configs"
        folder.mkdir()
        (folder / "probe.py.json").write_text(
            '{"priority":4,"sv":{"lookup":{"enabled":false}}}', encoding="utf8"
        )
        (folder / "probe.json").write_text('{"priority":8}', encoding="utf8")
        plugin, service = self.install_standalone()
        from gsuid_core.config import PluginConfigStore

        self.assertEqual(set(self.store.get_all()), {"probe", "probe.py"})
        self.assertEqual(plugin.priority, 8)
        self.assertTrue(service.enabled)
        file_config = self.store.get("probe.py")
        self.assertEqual(file_config["priority"], 4)
        self.assertNotIn("pm", dict(file_config["sv"]["lookup"]))
        with management_scope(writable=True):
            self.store.save("probe")
            self.assertEqual(PluginConfigStore().get("probe")["priority"], 8)
            self.store.set("probe.py", {"priority": 9})
            self.store.save_dirty()
            with self.assertRaises(Unsupported):
                self.store.set("unrelated.py", {})
            with self.assertRaises(Unsupported):
                self.store.set("probe.py", {"pm": 0})

        plugin, service = self.install_standalone()
        self.assertEqual(self.store.get("probe.py")["priority"], 9)
        self.assertEqual(plugin.priority, 8)
        self.assertTrue(service.enabled)

    def test_standalone_partial_migration_and_conflicting_writes(self):
        core = self.root / "config.json"
        raw = b'{"plugins":{"probe":{"priority":3},"probe.py":{"priority":4}}}'
        core.write_bytes(raw)
        self.install_standalone()
        from gsuid_core.config import PluginConfigStore

        with management_scope(writable=True):
            self.store.save("probe")
            self.assertEqual(core.read_bytes(), raw)
            self.store.save_dirty()
            self.assertEqual(json.loads(core.read_bytes()), {})
            self.assertEqual((self.root / "config_backup.json").read_bytes(), raw)
            stale = PluginConfigStore()
            self.store.set("probe.py", {"priority": 7})
            self.store.save("probe.py")
            stale.set("probe", {"priority": 6})
            stale.set("probe.py", {"priority": 5})
            with self.assertRaises(RuntimeError):
                stale.save_all()
            current = PluginConfigStore()
            self.assertEqual(current.get("probe")["priority"], 3)
            self.assertEqual(current.get("probe.py")["priority"], 7)

    def test_prior_sqlite_rows_reopen_and_the_lazy_flag_controls_commit(self):
        path = self.root / "services.sqlite3"
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE settings(kind,name,enabled,priority)")
            db.executemany(
                "INSERT INTO settings VALUES(?,?,?,?)",
                [
                    ("plugin", "probe", 1, 9),
                    ("service", "test", 0, 4),
                ],
            )
        self.install()
        query = loader.SV("test")
        self.assertFalse(query.enabled)
        self.assertEqual(query.priority, 4)
        with management_scope(writable=True):
            loader.flush_loaded_service_settings()
            query.set(priority=8)
        self.install()
        query = loader.SV("test")
        self.assertEqual(query.priority, 4)
        with management_scope(writable=True):
            query.set(priority=8, is_lazy=False)
        self.install()
        self.assertEqual(loader.SV("test").priority, 8)
        self.assertEqual(self.store.get("probe")["priority"], 9)

    def test_legacy_rejection_and_incomplete_cleanup_preserve_user_files(self):
        core = self.root / "config.json"
        for invalid in [
            {"other": {"priority": 4}},
            {"probe": {"enabled": False, "media": 1}},
        ]:
            raw = json.dumps({"plugins": invalid}).encode()
            core.write_bytes(raw)
            with self.assertRaises(Unsupported):
                self.install()
            self.assertEqual(core.read_bytes(), raw)
            self.assertFalse((self.root / "config_backup.json").exists())
        original = b'{"plugins":{"probe":{"priority":7}},"marker":"untouched"}'
        core.write_bytes(original)
        self.install()
        with management_scope(writable=True):
            with patch(
                "plugin_service_store.os.replace", side_effect=OSError("fixture abort")
            ):
                with self.assertRaises(OSError):
                    loader.flush_loaded_service_settings()
        self.assertEqual(core.read_bytes(), original)
        self.install()
        with management_scope(writable=True):
            loader.flush_loaded_service_settings()
        self.assertEqual((self.root / "config_backup.json").read_bytes(), original)
        self.assertEqual(json.loads(core.read_bytes()), {"marker": "untouched"})
        self.assertEqual(self.store.get("probe")["priority"], 7)

    def test_stale_database_change_cannot_overwrite_another_generation(self):
        with management_scope(writable=True):
            self.store.set("probe", {"priority": 3})
            self.store.save_all()
            self.store.set("probe", {"priority": 7})
            with closing(sqlite3.connect(self.root / "services.sqlite3")) as db, db:
                db.execute(
                    "UPDATE profile_service_config SET payload=?", ('{"priority": 5}',)
                )
            with self.assertRaisesRegex(RuntimeError, "another generation"):
                self.store.save_dirty()
            with self.assertRaisesRegex(RuntimeError, "another generation"):
                self.store.save_dirty()
        self.install()
        self.assertEqual(self.store.get("probe")["priority"], 5)
