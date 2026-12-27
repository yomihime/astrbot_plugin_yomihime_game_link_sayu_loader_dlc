"""Authorized routing settings affect future registrations in the active profile."""

from contextvars import copy_context
from copy import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
import sayu_compat as loader
from port_errors import Unsupported
from service_settings import management_scope


class RoutingTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        loader.install("sample", "sp", self.root, runtime_mode="package")
        self.plugin = loader.Plugins(
            "sample", prefix=["old"], force_prefix=["forced"], alias=["declared"]
        )
        self.service = loader.SV("query")

    def test_ordinary_and_expired_grants_cannot_edit_routing(self):
        from gsuid_core.config import plugin_config_store

        with management_scope(writable=True):
            arg = ["new"]
            self.plugin.set(prefix=arg)
            old_grant = copy_context()
            prefixes = self.plugin.prefix
            aliases = plugin_config_store.get("sample")["alias"]
        arg.append("retained-argument")
        for action in [
            lambda: self.plugin.set(prefix=["ordinary"]),
            lambda: setattr(self.plugin, "prefix", ["ordinary"]),
            lambda: prefixes.append("ordinary"),
            lambda: prefixes.sort(),
            lambda: prefixes.__imul__(0),
            lambda: old_grant.run(aliases.clear),
            lambda: aliases.__setitem__(slice(None), ["ordinary"]),
        ]:
            with self.assertRaises(Unsupported):
                action()
        self.assertEqual(self.plugin.prefix, ["new"])
        self.assertEqual(self.plugin.alias, ["declared"])
        loader.install("another", "an", self.root / "another", runtime_mode="package")
        with management_scope(writable=True), self.assertRaises(Unsupported):
            prefixes.append("another")

    def test_prefix_serialization_and_routing_use_authorized_values(self):
        from gsuid_core.sv import get_plugin_prefixs
        from gsuid_core.config import plugin_config_store

        items = get_plugin_prefixs(plugin_name="sample")
        self.assertIsInstance(items, list)
        with management_scope(writable=True):
            items.append("a")
            items.sort()
            items *= 2
            del items[2:]
            self.assertEqual(json.loads(json.dumps(items)), ["a", "old"])
            self.assertEqual(items, ["a", "old"])
        # Unbound built-in list methods cannot change the backing settings.
        list.append(items, "unauthorized")
        self.assertEqual(self.plugin.prefixes, ("a", "old", "forced"))
        with management_scope(writable=True):
            plugin_config_store.save_all()
        loader.install("sample", "sp", self.root, runtime_mode="package")
        self.assertEqual(loader.Plugins("sample").prefix, ["a", "old"])

    def test_bulk_changes_validate_before_changing_routes_or_acl(self):
        from gsuid_core.config import plugin_config_store

        with management_scope(writable=True):
            for changes in [
                {"prefix": ["partial"], "pm": 0},
                {"prefix": ["partial"], "area": "ALL"},
                {"prefix": ["partial"], "allow_empty_prefix": "no"},
                {"prefix": ["valid", 2]},
            ]:
                with self.assertRaises((ValueError, Unsupported)):
                    self.plugin.set(**changes)
                self.assertEqual(self.plugin.prefix, ["old"])
                self.assertEqual(self.plugin.pm, 6)
            with self.assertRaises(Unsupported):
                self.service.set(prefix=["sv"], priority=1)
            self.assertEqual(self.service.priority, 5)
            with self.assertRaises(Unsupported):
                plugin_config_store.set("other", {"prefix": ["foreign"]})
            with self.assertRaises(ValueError):
                self.plugin.alias.extend(["valid", False])
            self.assertEqual(self.plugin.alias, ["declared"])

    def test_retained_lists_are_live_until_replaced_and_reload_uses_declaration(self):
        from gsuid_core.config import plugin_config_store

        with management_scope(writable=True):
            values = plugin_config_store.get("sample")
            old = values["prefix"]
            self.assertIs(old, self.plugin.prefix)
            old.extend(["appended"])
            self.assertEqual(self.plugin.prefixes, ("old", "appended", "forced"))
            self.plugin.set(
                prefix=["new"], alias=["override"], force_prefix=["override-force"]
            )
            old[0] = "detached"
            self.assertEqual(values["prefix"], ["new"])
            plugin_config_store.save_all()
        loader.install("sample", "sp", self.root, runtime_mode="package")
        explicit = loader.Plugins(
            "sample", prefix=["default"], force_prefix=["latest"], alias=["updated"]
        )
        self.assertEqual(explicit.prefix, ["new"])
        self.assertEqual(explicit.force_prefix, ["latest"])
        self.assertEqual(explicit.alias, ["updated"])

    def test_implicit_registration_restores_profile_prefix_metadata(self):
        with management_scope(writable=True):
            self.plugin.set(False, force_prefix=["kept"], alias=["retained"])
        loader.install("sample", "sp", self.root, runtime_mode="package")
        inferred = loader.SV("implicit").plugins
        self.assertEqual(inferred.force_prefix, ["kept"])
        self.assertEqual(inferred.alias, ["retained"])


class TriggerTableTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.install()

    def install(self):
        loader.install("sample", "", self.root, runtime_mode="package")
        self.service = loader.SV("public")
        self.service.on_fullmatch("run", prefix=False, block=True)(self.reply)
        self.table = self.service.TL["fullmatch"]

    async def reply(self, bot, event):
        await bot.send("exact")

    async def fallback(self, bot, event):
        await bot.send("other")

    async def test_copy_preserves_block_and_rollback_then_redecoration_replaces_it(self):
        from gsuid_core.trigger_index import get_trigger_index, reset_trigger_index

        self.service.on_keyword("run", prefix=False)(self.fallback)
        original = self.table["run"]
        index = get_trigger_index()
        replacement = self.table["run"] = copy(original)
        self.assertIsNone(index.owner_of(replacement))
        reset_trigger_index()
        self.assertIs(get_trigger_index().owner_of(replacement), self.service)
        self.assertIsNone(get_trigger_index().owner_of(original))
        self.assertEqual(await loader.dispatch("run"), [{"text": "exact"}])
        with self.assertRaises(ValueError), loader.registration_scope():
            self.service.on_fullmatch("run", prefix=False)(self.fallback)
            raise ValueError("failed import")
        self.assertIs(self.table["run"], replacement)
        self.service.on_fullmatch("run", prefix=False, block=True)(self.fallback)
        self.assertEqual(await loader.dispatch("run"), [{"text": "other"}])
        self.assertEqual(loader.registration_counts()["triggers"], 2)
        self.table["run"] = replacement
        reset_trigger_index()
        self.assertIsNone(get_trigger_index().owner_of(replacement))

    async def test_clear_then_redecorate_does_not_leave_a_duplicate(self):
        from gsuid_core.trigger_index import reset_trigger_index

        self.service.TL.clear()
        reset_trigger_index()
        self.assertEqual(loader.registered_triggers(), [])
        with self.assertRaises(loader.NoMatch):
            await loader.dispatch("run")
        with self.assertRaises(ValueError), loader.registration_scope():
            self.service.on_fullmatch("run", prefix=False)(self.fallback)
            raise ValueError("failed import")
        self.assertFalse(self.service.TL)
        self.service.on_fullmatch("run", prefix=False)(self.fallback)
        self.assertEqual(await loader.dispatch("run"), [{"text": "other"}])
        self.assertEqual(loader.registration_counts()["triggers"], 1)

    async def test_only_current_same_service_declaration_can_supply_copies(self):
        expired = self.table["run"]
        self.install()
        from gsuid_core.trigger_index import get_trigger_index, reset_trigger_index

        restricted = loader.SV("restricted", pm=1)
        restricted.on_fullmatch("run", prefix=False)(self.reply)
        with loader.private_service_registration("reserved"):
            private = loader.SV("private")
            private.on_fullmatch("run", prefix=False)(self.reply)
        public = self.table["run"]
        for foreign in (expired, restricted.TL["fullmatch"]["run"], private.TL["fullmatch"]["run"]):
            transferred = copy(foreign)
            transferred.sv = self.service
            swapped = copy(public)
            swapped.func = foreign.func
            for candidate in (transferred, swapped):
                self.table["run"] = candidate
                reset_trigger_index()
                self.assertIsNone(get_trigger_index().owner_of(candidate))
        self.service.on_fullmatch("run", prefix=False)(self.reply)
        self.assertIs(get_trigger_index().owner_of(self.table["run"]), self.service)
