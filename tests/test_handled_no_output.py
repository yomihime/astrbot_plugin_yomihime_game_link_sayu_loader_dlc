"""Distinguish a completed silent command from absent, failed or unusable output."""

from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
import sayu_compat as host
from plugin_bindings import GsBind, binding_scope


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
