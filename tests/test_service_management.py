"""Fail closed when service declarations require unavailable permissions or inputs."""

import asyncio
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
import sayu_compat as host
from port_errors import Unsupported
from service_settings import management_scope


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.install()

    def install(self):
        host.install("Example", "ex", self.root, runtime_mode="package")

    def manual_service(self, plugin, *, pm=6, priority=5, area="ALL"):
        from gsuid_core.sv import SV

        item = SV.__new__(SV, "manual")
        item.plugins = plugin
        item.pm, item.priority, item.area = pm, priority, area
        item.enabled = True
        item.black_list, item.white_list = [], []
        return item

    def test_declaration_defaults_and_prefix_inference(self):
        from gsuid_core.sv import Plugins, SV

        for prefix, forced, empty in (
            ([], [], True), ([""], [], True), ([], [""], True),
            (["", ""], [], False), ([""], [""], False), (["", "x"], [], False),
        ):
            name = f"owner {prefix} {forced}"
            plugin = Plugins(name, prefix=prefix, force_prefix=forced)
            self.assertIs(plugin.allow_empty_prefix, empty)
        first = Plugins("first")
        first.white_list.append("user")
        first.prefix.append("changed")
        second = Plugins("second")
        self.assertEqual(second.white_list, [])
        self.assertEqual(second.prefix, [])
        a = SV("first-service")
        a.black_list.append("user")
        self.assertEqual(SV("second-service").black_list, [])

    async def test_pre_registered_service_binds_only_its_own_slot(self):
        from gsuid_core.sv import Plugins, SL, SV

        plugin = Plugins("Example", prefix=["ex"])

        current, conflict = self.manual_service(plugin), self.manual_service(plugin)
        SL.lst[current.name] = current

        @current.on_fullmatch("bound")
        async def read(bot, ev):
            await bot.send("ready")

        self.assertIs(SV("manual"), current)
        self.assertEqual(SL.detail_lst[plugin], [current])
        with self.assertRaises(Unsupported):
            conflict.on_fullmatch("stale")(read)
        self.assertEqual(await host.dispatch("exbound"), [{"text": "ready"}])

    async def test_manually_populated_service_keeps_its_scope_and_first_policy(self):
        from gsuid_core.handler import _sv_authorized
        from gsuid_core.models import Event
        from gsuid_core.sv import Plugins, SL, SV
        from gsuid_core.trigger_index import get_trigger_index

        manual = self.manual_service(Plugins("Example", prefix=["ex"]), pm=2, priority=3, area="GROUP")
        self.assertNotIn("manual", SL.lst)

        @manual.on_command("check")
        async def callback(bot, ev):
            await bot.send(ev.command)

        self.assertIs(SL.lst["manual"], manual)
        self.assertIs(SV("manual"), manual)
        manual.pm = 6
        event = Event("test", "self", "id", "group", "room", "actor", {}, 2)
        event.text = event.raw_text = "excheck"
        index = get_trigger_index()
        triggers = list(index.candidates(event))
        self.assertTrue(any(index.owner_of(t) is manual for t in triggers))
        self.assertTrue(_sv_authorized(manual, event, 2))
        self.assertFalse(_sv_authorized(manual, event, 6))
        stale = SV.__new__(SV, "pending")
        self.install()
        with self.assertRaises(Unsupported):
            stale.on_command("late")(callback)

    async def test_saved_decorator_and_service_index_do_not_cross_reload(self):
        from gsuid_core.sv import SL, SV, get_plugin_prefixs

        service = SV("old")
        late = service.on_command("late")
        self.install()
        host.SV("new")
        self.assertNotIn("new", SL.lst)
        self.assertNotIn("new", [s.name for services in SL.detail_lst.values() for s in services])
        with self.assertRaises(Unsupported):
            get_plugin_prefixs(plugin_name="Example")
        with self.assertRaises(Unsupported):
            late(self.asyncTearDown)
        self.assertFalse(host.registered_triggers())

    async def test_force_cannot_drop_existing_declaration_restrictions(self):
        from gsuid_core.sv import Plugins, SL

        owner = Plugins("Example", pm=2, bot_white_list=["receiver"])
        for options in ({}, {"pm": 2}, {"pm": 6, "bot_white_list": ["receiver"]}):
            with self.assertRaises(Unsupported):
                Plugins("Example", force=True, **options)
            self.assertIs(SL.plugins["Example"], owner)
        fresh = Plugins("Example", force=True, pm=2, bot_white_list=["receiver"])
        self.assertIsNot(fresh, owner)
        self.assertEqual(fresh, owner)
        self.assertIs(SL.plugins["Example"], fresh)

    async def test_extra_declaration_has_no_store_or_dispatch_authority(self):
        from gsuid_core.sv import Plugins, SL, SV, config_plugins

        owner = Plugins("Example", prefix="owner")
        label = Plugins("Display", pm=0, force_prefix=["first"])
        label.force_prefix.append("second")
        self.assertEqual(label.prefixes, ("first", "second"))
        self.assertIs(Plugins("Display", enabled=False), label)
        self.assertFalse(label.enabled)
        service = SV("sample")
        self.assertIs(service.plugins, owner)

        @service.on_fullmatch("text")
        async def send(bot, event):
            await bot.send("displayed")

        with management_scope(writable=True):
            with self.assertRaises(KeyError):
                label.set(enabled=True)
            self.assertEqual(set(config_plugins), {"Example"})
        self.assertEqual(await host.dispatch("ownertext"), [{"text": "displayed"}])
        self.assertIs(SL.plugins["Display"], label)
        self.install()
        from gsuid_core import sv

        self.assertNotIn("Display", sv.SL.plugins)
        with self.assertRaises(Unsupported):
            label.set(enabled=True)

    async def test_forced_owner_controls_existing_services_without_erasing_restrictions(self):
        owner = host.Plugins("Example")
        service = host.SV("existing")
        calls = []

        @service.on_fullmatch("ping", prefix=False)
        async def ping(bot, event):
            calls.append(event.command)
            await bot.send("pong")

        replacement = host.Plugins("Example", force=True)
        with management_scope(writable=True):
            replacement.set(enabled=False)
        with self.assertRaises(host.NoMatch):
            await host.dispatch("ping", conversation_kind="direct")
        with management_scope(writable=True):
            replacement.set(enabled=True)
        self.assertEqual(await host.dispatch("ping"), [{"text": "pong"}])
        owner.enabled = False
        with self.assertRaises(host.NoMatch):
            await host.dispatch("ping")
        self.assertEqual(calls, ["ping"])

    async def test_failed_listener_does_not_abort_independent_command(self):
        service = host.SV("listeners")
        calls = []

        @service.on_message("observe")
        async def observe(bot, event):
            calls.append("listener")
            raise ModuleNotFoundError("optional plugin dependency")

        @service.on_fullmatch("ping", prefix=False)
        async def ping(bot, event):
            calls.append("command")
            await bot.send("pong")

        self.assertEqual(await host.dispatch("ping"), [{"text": "pong"}])
        self.assertEqual(calls, ["listener", "command"])
        with self.assertRaises(ModuleNotFoundError):
            await host.dispatch("unmatched")

    async def test_redeclaration_needs_management_and_does_not_edit_the_saved_prefix(self):
        from gsuid_core.sv import Plugins, config_plugins

        owner = Plugins("Example", prefix=["initial"], pm=2)
        service = host.SV("service")
        for change in (dict(prefix=["ordinary"]), dict(pm=2, force=True, force_prefix=["ordinary"])):
            with self.subTest(change=change), management_scope(), self.assertRaises(Unsupported):
                Plugins("Example", **change)
        self.assertEqual(owner.prefix, ["initial"])
        with management_scope(writable=True):
            with self.assertRaises(ValueError):
                Plugins("Example", prefix=["temporary", 2], enabled=False)
            self.assertTrue(owner.enabled)
            self.assertIs(Plugins("Example", prefix=["late"], enabled=False), owner)
            self.assertEqual(owner.pm, 2)
            self.assertFalse(owner.enabled)
            self.assertEqual(service.plugins.prefix, ["late"])
            self.assertEqual(config_plugins["Example"]["prefix"], ["initial"])
            self.assertIs(host.SV("reload").plugins, owner)
            self.assertTrue(owner.enabled)
            self.assertEqual(owner.prefix, ["initial"])

    async def test_passive_listener_has_separate_event_and_cannot_block_command(self):
        service = host.SV("listening")
        tasks = []

        @service.on_message("observer", block=True)
        async def observe(bot, event):
            tasks.append(event.task_id)
            event.sender["edited"] = True
            await bot.send("observer")

        @service.on_command("ping", block=True)
        async def reply(bot, event):
            self.assertIs(event, bot.ev)
            self.assertNotIn("edited", event.sender)
            tasks.append(event.task_id)
            await bot.send("command")

        self.assertEqual(
            await host.dispatch("ping"), [{"text": "observer"}, {"text": "command"}]
        )
        self.assertTrue(all(tasks))
        self.assertEqual(len(set(tasks)), 2)

    async def test_unsupported_decorators_and_options_leave_no_route(self):
        service = host.SV("limited")

        async def handler(bot, event):
            self.fail("unsupported registration executed")

        for register in (
            lambda: service.on_fullmatch("run", unknown=False)(handler),
            lambda: host.SV("limited", unknown=True),
        ):
            with self.assertRaisesRegex(TypeError, "unknown"):
                register()
            self.assertEqual(host.registered_triggers(), [])

    async def test_failed_registration_restores_replaced_and_indexed_routes(self):
        service = host.SV("transaction")

        @service.on_command("original")
        async def original(bot, event):
            await bot.send("original")

        async def temporary(bot, event):
            await bot.send("temporary")

        with self.assertRaises(ValueError):
            with host.registration_scope():
                service.on_command("original")(temporary)
                service.on_fullmatch("new")(temporary)
                self.assertEqual(
                    await host.dispatch("original"), [{"text": "temporary"}]
                )
                raise ValueError("module initialization failed")
        self.assertEqual(await host.dispatch("original"), [{"text": "original"}])
        with self.assertRaises(host.NoMatch):
            await host.dispatch("new")

    async def test_handler_checks_follow_live_restrictions_without_relaxing_declarations(self):
        from gsuid_core.handler import _check_command, _extract_meta_segment, _sv_authorized
        from gsuid_core.models import Message, MessageReceive

        owner = host.Plugins("Example", bot_white_list=["receiver"])
        service = host.SV("moderation", pm=2, area="GROUP", white_list=["room"])

        @service.on_command("show", prefix=False)
        async def respond(bot, event):
            await bot.send("allowed")

        event = host.Event(raw_text="show", user_id="actor", group_id="room", user_type="group",
                           bot_self_id="receiver", user_pm=2)
        trigger = service.TL["command"]["show"]
        valid = {}
        await _check_command(trigger, 9, event, valid)
        self.assertEqual(valid, {trigger: 9})
        frame = MessageReceive(content=[Message("text", "body"), Message("meta-poke")])
        self.assertIs(_extract_meta_segment(frame), frame.content[1])
        self.assertTrue(_sv_authorized(service, event, 2))
        self.assertFalse(_sv_authorized(service, event, 6))
        for acl, value in (
            (owner.bot_black_list, "receiver"),
            (owner.white_list, "elsewhere"),
            (service.black_list, "actor"),
        ):
            acl.append(value)
            self.assertFalse(_sv_authorized(service, event, 2))
            with self.assertRaises(host.NoMatch):
                await host.dispatch_event(event, mapped=True)
            acl.pop()
        owner.bot_white_list.clear()
        owner.area = "ALL"
        service.area = "ALL"
        service.pm = 6
        service.white_list.clear()
        for field, attempted in (
            ("user_pm", 6),
            ("group_id", "elsewhere"),
            ("user_type", "direct"),
            ("bot_self_id", "other"),
        ):
            previous = getattr(event, field)
            setattr(event, field, attempted)
            with self.assertRaises(host.NoMatch):
                await host.dispatch_event(event, mapped=True)
            setattr(event, field, previous)
        self.assertEqual(
            await host.dispatch_event(event, mapped=True), [{"text": "allowed"}]
        )
        self.install()
        with self.assertRaises(Unsupported):
            _sv_authorized(service, event, 2)
        with self.assertRaises(Unsupported):
            _extract_meta_segment(frame)
        with self.assertRaises(Unsupported):
            await _check_command(trigger, 9, event, valid)

    async def test_enabling_cannot_grant_permission(self):
        plugin = host.Plugins("Example", pm=1, force_prefix=["ex"])
        service = host.SV("reader")

        @service.on_command("read")
        async def blocked(bot, event):
            self.fail("permission check bypassed")

        with management_scope(writable=True):
            plugin.set(enabled=True)
            service.disable()
            service.enable()
            with self.assertRaises(NotImplementedError):
                plugin.set(pm=6)
            with self.assertRaises(NotImplementedError):
                service.set(enabled=False, white_list=[])
        self.assertTrue(service.enabled)
        with self.assertRaises(Unsupported):
            host.SV("reader", white_list=["someone"])
        with self.assertRaises(Unsupported):
            host.Plugins("Example", pm=6)
        with self.assertRaises(host.NoMatch):
            await host.dispatch("exread", conversation_kind="direct")

    async def test_readonly_and_background_tasks_cannot_manage(self):
        service = host.SV("probe")
        release = asyncio.Event()

        async def delayed():
            await release.wait()
            service.disable()

        with management_scope(writable=True):
            stale = asyncio.create_task(delayed())
        with management_scope():
            with self.assertRaises(NotImplementedError):
                service.disable()
            with self.assertRaises(NotImplementedError):
                with management_scope(writable=True):
                    service.disable()
            chat = asyncio.create_task(delayed())
            with self.assertRaises(NotImplementedError):
                await asyncio.to_thread(service.disable)
        release.set()
        for task in (stale, chat):
            with self.assertRaises(NotImplementedError):
                await task
        self.assertTrue(service.enabled)
        self.assertFalse((self.root / "services.sqlite3").exists())

    async def test_declarations_and_stale_objects_cannot_write_settings(self):
        previous = host.SV("reader")
        host.install("Other", "ot", self.root / "other", runtime_mode="declarations")
        with self.assertRaises(Unsupported):
            previous.enable()
        denied = host.SV("reader", white_list=["other"])
        with self.assertRaises(Unsupported):
            denied.set(enabled=True)
        with self.assertRaises(Unsupported):
            denied.on_fullmatch("read")(lambda *_: None)
        self.assertFalse((self.root / "other" / "services.sqlite3").exists())
