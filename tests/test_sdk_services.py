"""Run the SDK's own decorators through the same SV and dispatch path as legacy code."""

import asyncio
from pathlib import Path
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
import sayu_compat as host
from port_errors import Unsupported
from reply_stream import read_reply
from service_settings import management_scope


class ReplyStreamTests(unittest.IsolatedAsyncioTestCase):
    async def test_repeated_cancellation_drains_exactly_one_reply(self):
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        revoked = asyncio.Event()
        allow_read = threading.Event()
        lines = iter((b"late\n", b"next\n"))

        class Stream:
            def readline(self, limit):
                loop.call_soon_threadsafe(started.set)
                if not allow_read.wait(5):
                    raise AssertionError("test stream did not advance")
                return next(lines)[:limit]

        stream = Stream()
        task = asyncio.create_task(read_reply(stream, 128, revoke=revoked.set))
        try:
            await asyncio.wait_for(started.wait(), 5)
            task.cancel()
            await asyncio.wait_for(revoked.wait(), 5)
            task.cancel()
            await asyncio.sleep(0)
            self.assertFalse(task.done())
        finally:
            allow_read.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(await read_reply(stream, 128), b"next\n")


class SdkServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.install()

    def install(self):
        host.install("Source", "src", self.root, runtime_mode="package")

    async def test_catalog_and_host_agree_on_expansion_and_metadata(self):
        from gscore_sdk import Plugin
        from gsuid_core.sv import SL

        sdk = Plugin(
            "Source", prefix=["p", "", "pp", "p"], force_prefix=["!", "pp"],
            alias=["alias"], priority=3,
        )

        @sdk.on_command(
            ["probe", "read"], sv_name="queries", block=True, to_ai="lookup",
            covers=["one"], aliases=["two"], timeout=17,
        )
        async def query(ctx, ev):
            self.assertIs(ctx.ev, ev)
            await ctx.send(f"{ev.command}/{ev.text}")

        owner = SL.plugins["Source"]
        service = SL.lst["queries"]
        self.assertEqual(SL.detail_lst[owner], [SL.lst["Source"], service])
        self.assertIs(service.plugins, owner)
        self.assertEqual(service.self_plugin_name, sdk.name)
        self.assertEqual((service.priority, service.area), (3, "ALL"))
        self.assertEqual(owner.alias, ["alias"])
        expected = [
            (word, prefix) for word in ("probe", "read") for prefix in ("p", "pp", "!", "")
        ]
        catalog = sdk.build_catalog().svs[0].triggers
        self.assertEqual([(t.keyword, t.prefix) for t in catalog], expected)
        self.assertEqual([t.to_ai_doc for t in catalog], ["lookup"] + [None] * 7)
        triggers = list(service.TL["command"].values())
        self.assertEqual([(t.keyword, t.prefix) for t in triggers], expected)
        for trigger in triggers:
            self.assertTrue(trigger.block)
            self.assertIsNone(trigger.worker_to_ai_meta)
            self.assertEqual(trigger.func.__qualname__, query.__qualname__)
        for text in ("pp probe body", "!probe body", "probe body"):
            self.assertEqual(await host.dispatch(text), [{"text": "probe/body"}])

    async def test_literal_prefix_priority_and_to_me_share_the_native_queue(self):
        from gscore_sdk import Plugin
        from gsuid_core.sv import SL, SV

        sdk = Plugin("Source", prefix="?", force_prefix=["!"], priority=3)

        @sdk.on_fullmatch("ping", prefix="/", to_me=True, block=True)
        async def ping(ctx, ev):
            await ctx.send("sdk")

        @sdk.on_prefix("read", prefix="")
        async def read(ctx, ev):
            await ctx.send(ev.text)

        legacy = SV("legacy", priority=4)

        @legacy.on_fullmatch("ping", prefix="/")
        async def fallback(bot, ev):
            await bot.send("legacy")

        @legacy.on_fullmatch("plain", prefix=False)
        async def plain(bot, ev):
            await bot.send("plain")

        self.assertEqual(list(SL.lst["Source"].TL["fullmatch"]), ["/ping"])
        self.assertEqual(await host.dispatch("/ping"), [{"text": "legacy"}])
        event = host.Event(raw_text="/ping", is_tome=True)
        self.assertEqual(await host.dispatch_event(event, mapped=True), [{"text": "sdk"}])
        self.assertEqual(await host.dispatch("read body"), [{"text": "body"}])
        self.assertEqual(await host.dispatch("plain"), [{"text": "plain"}])
        for text in ("!ping", "?ping", "?read body", "!plain", "read"):
            with self.assertRaises(host.NoMatch):
                await host.dispatch(text)

    async def test_prefixless_events_and_disabled_forced_prefix(self):
        owner = host.Plugins(
            "Source", prefix=["ab", "a", "ab"], force_prefix=["!"],
            disable_force_prefix=True, allow_empty_prefix=True,
        )
        service = host.SV("listeners", plugins=owner, plugin_name=" Source ")

        @service.on_regex("(.*)", block=True)
        async def text(bot, ev):
            await bot.send(ev.command)

        @service.on_file("txt", prefix="ignored")
        @service.on_message("once", prefix="ignored")
        @service.on_meta("poke")
        async def other(bot, ev):
            await bot.send(ev.command)

        for mode in ("file", "message", "meta"):
            self.assertEqual([t.prefix for t in service.TL[mode].values()], [""])
        self.assertEqual([t.prefix for t in service.TL["regex"].values()], ["ab", "a", ""])
        self.assertEqual(await host.dispatch("abxyz"), [{"text": "once"}, {"text": "xyz"}])

    async def test_named_declarations_keep_source_policy_and_private_store(self):
        from gscore_sdk import Plugin
        from gsuid_core.sv import SL, config_plugins

        owner = host.Plugins("Source", pm=2)
        first = Plugin("First", prefix="a", area="GROUP")
        second = Plugin("Second", prefix="b")

        @first.on_command("check")
        @second.on_command("check")
        async def query(ctx, ev):
            await ctx.send("yes")

        self.assertEqual(set(config_plugins), {"Source"})
        for name in ("First", "Second"):
            self.assertEqual(SL.lst[name].self_plugin_name, name)
            self.assertIs(SL.lst[name].plugins, SL.plugins[name])
        event = host.Event(user_type="direct", raw_text="acheck", user_pm=2)
        with self.assertRaises(host.NoMatch):
            await host.dispatch_event(event, mapped=True)
        event.raw_text = "bcheck"
        self.assertEqual(await host.dispatch_event(event, mapped=True), [{"text": "yes"}])
        event.user_pm = 6
        with self.assertRaises(host.NoMatch):
            await host.dispatch_event(event, mapped=True)
        with management_scope(writable=True):
            owner.set(enabled=False, is_lazy=False)
        self.install()
        Plugin("Second", prefix="b").on_command("check")(query)
        event.user_pm = 2
        with self.assertRaises(host.NoMatch):
            await host.dispatch_event(event, mapped=True)

    async def test_failed_or_stale_binding_never_enters_the_registry(self):
        previous = host.Plugins("Source")
        self.install()
        from gsuid_core.sv import SL, SV

        with self.assertRaises(Unsupported):
            SV("bad", plugin_name="Source", plugins=previous)
        with self.assertRaises(ValueError):
            SV("bad", priority="invalid")
        self.assertNotIn("bad", SL.lst)
        self.assertFalse(SL.detail_lst)
        service = SV("bad", priority=2)
        self.assertIs(SL.lst["bad"], service)
        with self.assertRaises(Unsupported):
            SV("bad", plugin_name="Other")

    async def test_bound_alias_requires_authority_for_replacement(self):
        from gsuid_core.sv import SL

        alias = host.Plugins("Alias", enabled=False, priority=7)
        service = host.SV("private", plugin_name="Alias", plugins=alias)
        with management_scope():
            for force in (False, True):
                with self.assertRaises(Unsupported):
                    host.Plugins("Alias", enabled=True, priority=1, force=force)
            with self.assertRaises(Unsupported):
                alias.enabled = True
            with self.assertRaises(Unsupported):
                alias.priority = 1
        self.assertIs(SL.plugins["Alias"], alias)
        self.assertIs(service.plugins, alias)
        self.assertEqual((alias.enabled, alias.priority), (False, 7))
        with management_scope(writable=True):
            alias.enabled = True
        self.assertTrue(alias.enabled)

    async def test_alias_reassignment_cannot_relax_a_declaration(self):
        source = host.Plugins("Source")
        alias = host.Plugins("Another", pm=2)
        service = host.SV("reader", plugin_name="Another", plugins=alias)

        @service.on_command("show")
        async def show(bot, ev):
            await bot.send("visible")

        with self.assertRaises(Unsupported):
            host.Plugins("Another", force=True)
        with self.assertRaises(Unsupported):
            host.Plugins("Another", pm=6)
        service.plugins = source
        with self.assertRaises(host.NoMatch):
            await host.dispatch("show")

    async def test_runtime_declarations_are_profile_metadata(self):
        owner = host.Plugins(
            "Source", runtime_mode="isolated", worker_max_memory_mb=256,
            worker_auto_restart=False, worker_concurrency=4,
        )
        host.SV("sample")
        with self.assertRaises(Unsupported):
            owner.set(worker_concurrency=9)
        with management_scope(writable=True):
            with self.assertRaises(ValueError):
                owner.set(worker_auto_restart=1)
            owner.set(worker_concurrency=8, is_lazy=False)
        self.install()
        restored = host.Plugins("Source")
        self.assertEqual(restored.runtime_mode, "isolated")
        self.assertEqual(restored.worker_max_memory_mb, 256)
        self.assertFalse(restored.worker_auto_restart)
        self.assertEqual(restored.worker_concurrency, 8)
