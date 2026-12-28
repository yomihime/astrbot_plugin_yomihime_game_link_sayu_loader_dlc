"""Public plugin callbacks, including handled commands without a reply."""

import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
import sayu_compat as host
from plugin_bindings import GsBind, binding_scope
from port_errors import Unsupported


class WorkerApiTests(IsolatedAsyncioTestCase):
    async def test_utility_service_survives_failed_registration_but_not_reinstall(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            host.install("Clock", "", root / "clock", runtime_mode="package")
            from gsuid_core import bot, data_store, segment, sv

            resource = data_store.get_res_path
            saved = resource(["Clock", "records"]) / "last.txt"
            saved.write_text("12:00")
            self.assertEqual(resource(saved), saved)

            self.assertIs(bot.Bot, host.Bot)
            self.assertIs(segment.MessageSegment, host.MessageSegment)
            self.assertIs(sv.SV, host.SV)
            self.assertIs(sv.Plugins, host.Plugins)
            service = sv.SV("time")

            @service.on_fullmatch("now", prefix=False)
            async def report(bot, event):
                await bot.send(segment.MessageSegment.text("12:00"))

            routes = host._routes
            with self.assertRaises(RuntimeError), host.registration_scope():

                @service.on_fullmatch("now", prefix=False)
                async def other(bot, event):
                    await bot.send("unexpected")

                raise RuntimeError("plugin import failed")

            identity = dict(actor_id="reader", conversation_kind="direct")
            self.assertEqual(
                await host.dispatch("now", **identity), [{"text": "12:00"}]
            )
            self.assertEqual(len(routes), 1)
            host.install("Notes", "", root / "notes", runtime_mode="package")
            with self.assertRaises(Unsupported):
                resource("old-task")
            self.assertFalse((root / "notes/resources/old-task").exists())
            self.assertEqual(saved.read_text(), "12:00")
            self.assertIsNot(host._routes, routes)
            self.assertEqual(host.registered_triggers(), [])
            self.assertIn("time", sv.SL.lst)
            with self.assertRaises(Unsupported):
                service.on_fullmatch("later")(report)
            with self.assertRaises(host.NoMatch):
                await host.dispatch("now", **identity)

    def test_restricted_utility_without_game_manifest_has_no_remote_images(self):
        profile = SimpleNamespace(
            OFFLINE=True, RUNTIME_MODE="package", PUBLIC_RESOURCES_ONLY=True
        )
        with (
            TemporaryDirectory() as folder,
            patch.dict(
                sys.modules,
                {"game_profile": profile, "gsuid_core.utils._mihoyo_compat": None},
            ),
            patch.object(host, "PublishedImages", wraps=host.PublishedImages) as images,
        ):
            host.install("Notes", "", folder)
            self.assertEqual(host.active_account_routes(), [])
            self.assertEqual(images.call_args.kwargs["verified_urls"], ())


class SilentCallbackTests(IsolatedAsyncioTestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        host.install("QuietFixture", "q", self.root, runtime_mode="package")
        host.Plugins("QuietFixture", force_prefix=["q"])

    async def invoke(self, text):
        return await host.dispatch(
            text, actor_id="owner", adapter_id="fixture", conversation_kind="direct"
        )

    async def test_two_silent_callbacks_commit_only_the_current_owners_changes(self):
        class FixtureBinding(GsBind):
            path = self.root / "account.sqlite"

        early = host.SV("first", priority=1)
        late = host.SV("second", priority=2)
        calls = []

        @early.on_fullmatch("add", block=False)
        async def update(bot, ev):
            calls.append(
                await FixtureBinding.insert_uid(ev.user_id, ev.bot_id, "00000284")
            )

        @late.on_fullmatch("add", block=True)
        async def audit(bot, ev):
            calls.append("completed")

        with binding_scope("owner", "fixture", True, uid_write=True):
            for _ in range(2):
                self.assertIs(await self.invoke("qadd"), host.HANDLED_NO_OUTPUT)
            self.assertEqual(
                await FixtureBinding.get_uid_list_by_game("owner", "fixture"),
                ["00000284"],
            )
        self.assertEqual(calls, [0, "completed", -2, "completed"])
        with binding_scope("other", "fixture", True, uid_write=True):
            with self.assertRaises(NotImplementedError):
                await self.invoke("qadd")
            self.assertIsNone(
                await FixtureBinding.get_uid_list_by_game("other", "fixture")
            )

    async def test_no_match_exceptions_and_rejected_or_empty_sends_stay_distinct(self):
        service = host.SV("commands")

        @service.on_fullmatch("error")
        async def fail(bot, ev):
            raise ValueError("callback failed")

        @service.on_fullmatch("empty")
        async def blank(bot, ev):
            await bot.send(" ")

        @service.on_fullmatch("caught")
        async def caught(bot, ev):
            try:
                await bot.send(host.Message("unsupported-kind", "payload"))
            except host.UnsupportedMessage:
                pass

        @service.on_fullmatch("optional")
        async def optional(bot, ev):
            assert await bot.send_option(None, []) is None
            assert await bot.receive_resp(is_recive=False) is None

        @service.on_fullmatch("filtered")
        async def filtered(bot, ev):
            await bot.send(host.MessageSegment.at(ev.user_id))

        @service.on_fullmatch("rejected")
        async def rejected(bot, ev):
            await caught(bot, ev)
            await optional(bot, ev)
            await filtered(bot, ev)

        @service.on_fullmatch("data")
        async def data(bot, ev):
            return b"unsubmitted"

        @service.on_message("observer")
        async def observer(bot, ev):
            pass

        with self.assertRaises(host.NoMatch):
            await self.invoke("qabsent")
        with self.assertRaisesRegex(ValueError, "callback failed"):
            await self.invoke("qerror")
        for text in ("qdata", "qoptional", "qfiltered"):
            self.assertIs(await self.invoke(text), host.HANDLED_NO_OUTPUT)
        for text in ("qempty", "qcaught", "qrejected"):
            with self.assertRaises(host.UnsupportedMessage):
                await self.invoke(text)
