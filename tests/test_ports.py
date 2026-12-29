"""Adapter events, command dispatch and isolated diagnostics."""

import asyncio
import base64
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "worker")]
import sayu_compat as host
from contracts.config.adapter_log_contract import observe
from plugin_adapter_log import GsLogger, WebSocketDisconnect, WebSocketState


class PortsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.install()

    def install(self):
        host.install(
            "Example", "ex", self.root / "data", source_root=self.root / "source"
        )

    def dispatch(self, text, **event):
        return asyncio.run(host.dispatch(text, **event))

    def test_order_aliases_block_and_event_fields(self):
        host.Plugins("Example", force_prefix=["ex"])
        service = host.SV("reader")
        calls = []

        @service.on_prefix(("a", "ab"))
        async def prefix(bot, ev):
            calls.append(ev)
            await bot.send(ev.text)

        @service.on_command("abc")
        async def command(bot, ev):
            calls.append(ev)
            await bot.send(ev.command)

        @service.on_regex("b(?P<value>c)")
        async def regex(bot, ev):
            calls.append(ev)
            await bot.send(ev.regex_dict["value"])

        @service.on_fullmatch("abc", block=True)
        async def exact(bot, ev):
            calls.append(ev)
            await bot.send("one")

        self.assertEqual(self.dispatch("exabc"), [{"text": "one"}])
        parts = self.dispatch("ex abc d", actor_id="A", group_id="G", message_id="M")
        # The native PriorityQueue pops the third of four equal-priority
        # callbacks second, after enqueuing the longer prefix first.
        self.assertEqual(
            parts, [{"text": "abc"}, {"text": "bc d"}, {"text": "c d"}, {"text": "c"}]
        )
        self.assertEqual(calls[-1].regex_group, ("c",))
        self.assertEqual(
            (calls[-1].user_id, calls[-1].user_type, calls[-1].msg_id),
            ("A", "group", "M"),
        )
        self.assertEqual(calls[-1].raw_text, "ex abc d")
        self.assertIsNot(calls[-1], calls[-2])

    def test_gates_prefix_and_area(self):
        host.Plugins("Example", force_prefix=["ex"])
        for service in (
            host.SV("restricted", pm=2),
            host.SV("disabled", enabled=False),
            host.SV("permission list", white_list=["A"]),
        ):

            @service.on_command("example")
            async def rejected(bot, ev):
                self.fail("ineligible service executed")

        sv = host.SV("direct", area="DIRECT")

        @sv.on_prefix("example", block=True)
        async def direct(bot, ev):
            await bot.send(ev.text)

        for text, event in (
            ("example arg", {"conversation_kind": "direct"}),
            ("exexample", {"conversation_kind": "direct"}),
            ("exexample arg", {}),
            ("exexample arg", {"group_id": "g"}),
        ):
            with self.subTest(text=text, event=event), self.assertRaises(host.NoMatch):
                self.dispatch(text, **event)
        self.assertEqual(
            self.dispatch("exexample arg", conversation_kind="direct"),
            [{"text": "arg"}],
        )

    def test_keyword_tie_preserves_registration_order(self):
        host.Plugins("Example", force_prefix=["ex"])
        service = host.SV("keywords")

        @service.on_keyword("a", block=True)
        async def short(bot, ev):
            await bot.send("first")

        @service.on_keyword("ab", block=True)
        async def long(bot, ev):
            await bot.send("second")

        self.assertEqual(self.dispatch("exabc"), [{"text": "first"}])

    def test_plugin_authorization_applies_to_public_services(self):
        host.Plugins("Example", pm=2, force_prefix=["ex"])

        @host.SV("public").on_command("ping")
        async def ping(bot, ev):
            self.fail("privileged plugin executed")

        with self.assertRaises(host.NoMatch):
            self.dispatch("exping")

    def test_suffix_and_priority(self):
        @host.SV("early", priority=1).on_suffix("tail", prefix=False, block=True)
        async def first(bot, ev):
            await bot.send(ev.text)

        self.assertEqual(self.dispatch("body tail"), [{"text": "body"}])
        with self.assertRaises(host.NoMatch):
            self.dispatch("tail")

    def test_registration_rollback_and_reinstall(self):
        host.Plugins("Example", force_prefix=["ex"])
        async def handler(bot, ev):
            await bot.send("handled")

        with self.assertRaises(ValueError):
            with host.registration_scope():
                host.SV("pending").on_command("sample")(handler)
                raise ValueError("failed initializer")
        with self.assertRaises(host.NoMatch):
            self.dispatch("exsample")
        host.SV("enabled").on_command(("sample", "alias"))(handler)
        self.assertEqual(
            host.registration_counts(), {"services": 1, "handlers": 1, "triggers": 2}
        )
        self.assertEqual(self.dispatch("exsample"), [{"text": "handled"}])
        self.install()
        with self.assertRaises(host.NoMatch):
            self.dispatch("exsample")

    def test_ordered_nodes_images_and_unsupported_output(self):
        host.Plugins("Example", force_prefix=["ex"])
        pixel = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAA"
            "C0lEQVR42mP8/x8AAwMCAO+jgd8AAAAASUVORK5CYII="
        )
        encoded = base64.b64encode(pixel).decode("ascii")

        @host.SV("segments").on_command("sample", block=True)
        async def segments(bot, ev):
            if ev.text:
                await bot.send(host.MessageSegment.file(pixel, "file.png"))
                return
            await bot.send("before")
            await bot.send(
                host.MessageSegment.node(
                    [
                        host.MessageSegment.text("middle"),
                        host.MessageSegment.image("base64://" + encoded),
                    ]
                )
            )
            await bot.send_option("after", [[host.Button("🧪", "selection")]])

        self.assertEqual(
            self.dispatch("exsample"),
            [
                {"text": "before"},
                {"node": [{"text": "middle"}, {"image": encoded}]},
                {"text": "after"},
            ],
        )
        with self.assertRaises(host.UnsupportedMessage):
            self.dispatch("exsample file")

    def test_text_only_send_option(self):
        buttons = [[host.Button("display", "action", prefix="unused"), "literal"]]
        prompt = "请在60秒内做出选择..."

        async def send(**kwargs):
            bot = host.Bot(None, host.Event())
            await bot.send_option(**kwargs)
            return [part["text"] for part in bot.messages]

        for fallback in ({}, {"unsuported_platform": False}):
            self.assertEqual(asyncio.run(send(option_list=buttons, **fallback)), [prompt])
            self.assertEqual(
                asyncio.run(send(reply="caption", option_list=buttons, **fallback)),
                ["caption"],
            )
        self.assertEqual(
            asyncio.run(send(option_list=buttons, unsuported_platform=True,
                             command_tips="choices", sep=" | ", command_start_text="!")),
            [prompt, "\nchoices\n!action | !literal"],
        )
        self.assertEqual(asyncio.run(send()), [])
        self.assertEqual(asyncio.run(send(reply="caption", option_list=[])), ["caption"])

    def test_thread_port_resolves_coroutines_on_another_thread(self):
        import threading

        from gsuid_core.pool import to_thread

        @to_thread
        async def compute():
            await asyncio.sleep(0)
            return threading.get_ident()

        self.assertNotEqual(asyncio.run(compute()), threading.get_ident())

    def test_adapter_log_is_separate_from_chat(self):
        bot = host.Bot(None, host.Event())
        asyncio.run(bot.logger.info("fixture diagnostic"))
        self.assertEqual(bot.messages, [])
        self.assertEqual(host.adapter_log_counts(), {"INFO": 1})
        self.assertNotIn("fixture diagnostic", repr(vars(bot.logger.bot)))

    def test_resources_and_public_prefix(self):
        expected = self.root / "data" / "resources" / "Example" / "nested"
        self.assertEqual(host.get_res_path(["Example", "nested"]), expected)
        self.assertTrue(expected.is_dir())
        for part in ("..", "../another", str(self.root.resolve())):
            with self.assertRaises(ValueError):
                host.get_res_path(["Example", part])
        host.Plugins("Example", force_prefix=["ex"])
        self.assertEqual(host.get_plugin_available_prefix("Example"), "ex")
        with self.assertRaises(ValueError):
            host.get_plugin_available_prefix("another")


class AdapterLogTests(unittest.TestCase):
    def test_frames_reconnect_and_disconnect(self):
        result = asyncio.run(
            observe(
                host.Bot,
                host.Event,
                GsLogger,
                WebSocketState.CONNECTED,
                WebSocketDisconnect(1006),
            )
        )
        self.assertEqual(len(set(result["wire_sha256"])), 5)
        self.assertEqual(
            result["errors"],
            {
                "closed_before_send": [None, 0, False],
                "disconnect": [None, 1, True],
                "closed_during_send": [None, 1, True],
                "asgi_close": [None, 1, True],
                "connected_runtime_error": ["RuntimeError", 1, False],
                "other_io_error": ["OSError", 1, False],
            },
        )

    def test_handler_logs_remain_severity_only_across_dispatch_and_reinstall(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            host.install("Example", "ex", root)
            from gsuid_core.gs_logger import GsLogger as PublicLogger
            from gsuid_core.logger import logger

            old_logger = host.Bot(None, host.Event()).logger
            self.assertIsInstance(old_logger, PublicLogger)
            before = list(logger._diagnostics.recent)
            marker = "synthetic-log-only-marker"
            service = host.SV("example")

            @service.on_fullmatch("test")
            async def handle(bot, ev):
                await bot.logger.warning({"recipient": marker})
                await bot.send("reply")

            captured = StringIO()
            with redirect_stdout(captured), redirect_stderr(captured):
                parts = asyncio.run(host.dispatch("test"))
            self.assertEqual(parts, [{"text": "reply"}])
            self.assertEqual(host.adapter_log_counts(), {"WARNING": 1})
            self.assertEqual(list(logger._diagnostics.recent), before)
            self.assertNotIn(marker, captured.getvalue())
            self.assertNotIn(marker, repr(vars(old_logger.bot)))
            host.install("Example", "ex", root)
            asyncio.run(old_logger.success("previous generation"))
            self.assertEqual(host.adapter_log_counts(), {})
