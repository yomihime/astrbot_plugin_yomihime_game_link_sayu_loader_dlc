"""Pending image and template operations cannot outlive their profile."""

import asyncio
from pathlib import Path
import sys
import tempfile
from types import ModuleType, SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "worker"))
from plugin_downloads import Downloads  # noqa: E402
from plugin_render import install_render  # noqa: E402
from port_errors import Unsupported  # noqa: E402


class RenderLifecycleTest(IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.life = SimpleNamespace(retired=False)
        self.enterContext(patch.dict(sys.modules, {"gsuid_core.app_life": self.life}))

    async def test_private_cache_checks_the_generation_before_replace(self):
        port = Downloads(self.root)
        target = self.root / "card.png"
        target.write_bytes(b"previous")

        def start_writing(**kwargs):
            stream = tempfile.NamedTemporaryFile(**kwargs)
            self.life.retired = True
            return stream

        with patch("plugin_downloads.NamedTemporaryFile", side_effect=start_writing):
            with self.assertRaises(Unsupported):
                await port._publish(target, b"replacement")
        self.assertEqual(target.read_bytes(), b"previous")
        self.assertEqual(list(self.root.iterdir()), [target])

    async def test_queued_render_and_finished_result_check_the_generation(self):
        def package(name):
            sys.modules[name] = ModuleType(name)
            return sys.modules[name]

        package("gsuid_core.utils")
        install_render(package, self.root, self.root, self.life)
        scope = sys.modules["gsuid_core._render_scope"]
        calls = []

        async def retire_queued(invoke):
            self.life.retired = True
            return invoke()

        with patch.object(asyncio, "to_thread", retire_queued):
            with self.assertRaises(Unsupported):
                await scope.run(calls.append, "stale")
        self.assertEqual(calls, [])
        self.life.retired = False
        with self.assertRaises(Unsupported):
            await scope.run(setattr, self.life, "retired", True)
