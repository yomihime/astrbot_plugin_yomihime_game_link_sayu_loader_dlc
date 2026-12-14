"""Fail closed when service declarations require unavailable permissions or inputs."""

import asyncio
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
import sayu_compat as host
from declarations import Unsupported
from service_settings import management_scope


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        host.install("Example", "ex", self.root, runtime_mode="package")

    async def test_saved_decorator_and_service_index_do_not_cross_reload(self):
        from gsuid_core.sv import SL, SV, get_plugin_prefixs

        service = SV("old")
        late = service.on_command("late")
        host.install("Example", "ex", self.root, runtime_mode="package")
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

    async def test_index_excludes_private_handlers_and_rejects_retired_access(self):
        from gsuid_core.trigger_index import get_trigger_index, reset_trigger_index
        from gsuid_core.models import Event

        regular = host.SV("public")

        @regular.on_keyword("test", prefix=False)
        async def handler(bot, event):
            await bot.send("seen")

        with host.private_service_registration("reserved"):
            private = host.SV("private")
            private.on_keyword("test", prefix=False)(handler)
            self.assertIsNone(get_trigger_index().owner_of(private.TL["keyword"]["test"]))
        index = get_trigger_index()
        event = Event(raw_text="test", is_tome=True)
        self.assertEqual([index.owner_of(t) for t in index.candidates(event)], [regular])
        self.assertIsNone(index.owner_of(private.TL["keyword"]["test"]))
        host.install("Example", "ex", self.root, runtime_mode="package")
        for action in (get_trigger_index, reset_trigger_index, lambda: index.candidates(event),
                       lambda: index.owner_of(regular.TL["keyword"]["test"])):
            with self.assertRaises(Unsupported):
                action()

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

        with self.assertRaises(Unsupported):
            service.on_fullmatch("run", unknown=False)(handler)
        self.assertEqual(host.registered_triggers(), [])
        with self.assertRaises(Unsupported):
            host.SV("limited", unknown=True)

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

    async def test_meta_callback_keeps_adapter_text(self):
        service = host.SV("meta-event")

        @service.on_meta("poke")
        async def observe(bot, event):
            await bot.send(event.command + ":" + event.text)

        event = host.Event(
            raw_text="poke raw", text="adapter text", meta_event_type="poke"
        )
        self.assertEqual(
            await host.dispatch_event(event, mapped=True),
            [{"text": "poke:adapter text"}],
        )

    async def test_structured_triggers_require_compatible_event(self):
        service = host.SV("inputs")

        async def echo(bot, event):
            await bot.send(event.command)

        service.on_fullmatch("run", to_me=True, to_ai="tool")(echo)
        service.on_file("json")(echo)
        service.on_meta("poke")(echo)
        with self.assertRaises(host.NoMatch):
            await host.dispatch("run")
        for expected, event in (
            ("run", host.Event(raw_text="run", is_tome=True)),
            ("json", host.Event(file="base64://e30=", file_name="data.json")),
            ("poke", host.Event(meta_event_type="poke")),
        ):
            self.assertEqual(
                await host.dispatch_event(event, mapped=True), [{"text": expected}]
            )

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
