"""Registration, callback snapshots and cached service authority."""

from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
import sayu_compat as host  # noqa: E402
from port_errors import Unsupported  # noqa: E402


class TriggerGenerationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.install()

    def install(self):
        host.install("Probe", "probe", self.root, runtime_mode="package")

    async def test_missing_plugin_prefixes_follow_active_language(self):
        from gsuid_core import i18n, sv
        from unittest.mock import patch

        with patch.object(i18n, "t", return_value="translated error") as translate:
            for query in (sv.get_plugin_prefix, sv.get_plugin_prefixs, sv.get_plugin_force_prefix,
                          sv.get_plugin_force_prefixs, sv.get_plugin_available_prefix):
                with self.assertRaises(ValueError) as raised:
                    query("absent")
                translate.assert_called_with("插件{plugin_name}不存在!", plugin_name="absent")
                self.assertEqual(str(raised.exception), "translated error")

    async def test_saved_constructors_and_version_helpers_retire(self):
        from gsuid_core import sv, trigger

        owner = host.Plugins("Probe")
        self.assertIs(type(owner), sv.Plugins)
        self.assertIs(type(host.SV("first")), sv.SV)
        self.install()
        from gsuid_core import sv as fresh, trigger as current

        before = current.registry_version()
        for operation in (
            lambda: sv.SV("late"),
            lambda: sv.Plugins("Probe"),
            lambda: sv.modify_func(self.install),
            trigger.registry_version,
            trigger.bump_registry_version,
        ):
            with self.assertRaises(Unsupported):
                operation()
        self.assertEqual(current.registry_version(), before)
        self.assertEqual(fresh.SL.lst, {})
        self.assertEqual(fresh.SL.plugins, {})
        self.assertIs(type(fresh.SV("second").plugins), fresh.Plugins)

    async def test_cached_callback_cannot_switch_service_permissions(self):
        from gsuid_core.sv import SV
        from gsuid_core.trigger_index import get_trigger_index, reset_trigger_index

        restricted = SV("restricted", pm=1)
        ordinary = SV("ordinary")

        @restricted.on_fullmatch("settings")
        async def restricted_action(bot, event):
            self.fail("cross-service callback")

        trigger = restricted.TL["fullmatch"]["settings"]
        index = get_trigger_index()
        trigger.sv = ordinary
        self.assertIs(index.owner_of(trigger), restricted)
        for _ in range(2):
            with self.assertRaises(host.NoMatch):
                await host.dispatch("settings", conversation_kind="direct")
            reset_trigger_index()

    async def test_listener_changes_apply_to_next_message(self):
        from gsuid_core.sv import SV

        service = SV("mutable")

        async def next_handler(bot, event):
            await bot.send("new")

        @service.on_message("observe", block=True)
        async def observe(bot, event):
            service.TL["command"]["go"].func = next_handler
            await bot.send("observe")

        @service.on_command("go")
        async def original(bot, event):
            await bot.send("original")

        for label in ("original", "new"):
            self.assertEqual(await host.dispatch("go"), [{"text": "observe"}, {"text": label}])

    async def test_block_selects_callbacks_before_priority_queue_delivery(self):
        from gsuid_core.sv import SV

        service = SV("overlap")

        async def send(bot, event):
            await bot.send(event.command)

        service.on_message("observe")(send)
        service.on_fullmatch("go now")(send)
        service.on_command("go")(send)
        service.on_prefix("g", block=True)(send)
        service.on_keyword("now")(send)

        # Equal user priorities in _Bot produce a different dequeue order.
        self.assertEqual(
            await host.dispatch("go now"),
            [{"text": label} for label in ("observe", "go", "go now", "g")],
        )
