import asyncio
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "worker"))
sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "scripts")]
import sayu_compat as compat  # noqa: E402
from contracts.config.adapter_log_contract import observe  # noqa: E402
from plugin_adapter_log import GsLogger, WebSocketDisconnect, WebSocketState  # noqa: E402


class AdapterLogTests(unittest.TestCase):
    def test_frames_reconnect_and_disconnect(self):
        result = asyncio.run(
            observe(
                compat.Bot,
                compat.Event,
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
            compat.install("Example", "ex", root)
            from gsuid_core.gs_logger import GsLogger as PublicLogger
            from gsuid_core.logger import logger

            old_logger = compat.Bot(None, compat.Event()).logger
            self.assertIsInstance(old_logger, PublicLogger)
            before = list(logger._diagnostics.recent)
            marker = "synthetic-log-only-marker"
            service = compat.SV("example")

            @service.on_fullmatch("test")
            async def handle(bot, ev):
                await bot.logger.warning({"recipient": marker})
                await bot.send("reply")

            captured = StringIO()
            with redirect_stdout(captured), redirect_stderr(captured):
                parts = asyncio.run(compat.dispatch("test"))
            self.assertEqual(parts, [{"text": "reply"}])
            self.assertEqual(compat.adapter_log_counts(), {"WARNING": 1})
            self.assertEqual(list(logger._diagnostics.recent), before)
            self.assertNotIn(marker, captured.getvalue())
            self.assertNotIn(marker, repr(vars(old_logger.bot)))
            compat.install("Example", "ex", root)
            asyncio.run(old_logger.success("previous generation"))
            self.assertEqual(compat.adapter_log_counts(), {})
