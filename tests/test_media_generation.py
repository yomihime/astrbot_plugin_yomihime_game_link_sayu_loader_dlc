"""A retained media callback must never acquire a later plugin's paths."""

import asyncio
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory
from threading import Event, get_ident
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
import sayu_compat as host
from port_errors import Unsupported


class MediaLifetimeTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(sys.modules))
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.data = self.root / "data"
        self.path = self.data / "image.png"
        self.old = self.install("old")
        self.path.write_bytes(b"old")

    def install(self, name):
        source = self.root / name
        source.mkdir()
        host.install("Fixture", "", self.data, source_root=source)
        from gsuid_core import app_life, bot, pool, segment
        from gsuid_core.utils.cookie_manager import qrlogin
        from gsuid_core.utils.image import convert

        self.addCleanup(pool.shutdown_pools)
        self.assertIs(segment.MessageSegment, bot.MessageSegment)
        self.assertIs(segment.MessageSegment, host.MessageSegment)
        self.assertIs(convert.convert_img_sync, host.convert_img_sync)
        self.assertIs(convert.convert_img, host.convert_img)
        return app_life, segment, convert, qrlogin.get_qrcode_base64

    async def test_saved_factories_cannot_read_reused_or_new_paths(self):
        _, old, conversions, qr = self.old
        factory = old.MessageSegment
        self.assertEqual(factory.image(self.path).data, "base64://b2xk")
        self.assertEqual(await conversions.convert_img(self.path), "base64://b2xk")
        _, current, fresh, write_qr = self.install("new")
        self.assertIsNot(current.MessageSegment, factory)
        self.path.write_bytes(b"new")
        new_path = self.root / "new" / "media.png"
        new_path.write_bytes(b"new")
        self.assertEqual(await fresh.convert_img(self.path), "base64://bmV3")
        self.assertEqual(current.MessageSegment.record(new_path).data, "base64://bmV3")
        current_qr = await write_qr("fixture", self.path, "onebot")
        with patch.object(Path, "open", side_effect=AssertionError("stale media access")):
            for path in (self.path, new_path):
                for build in (
                    factory.image, factory.record, factory.video,
                    lambda p: factory.file(p, "sample.png"), conversions.convert_img_sync,
                ):
                    with self.assertRaises(Unsupported):
                        build(path)
                with self.assertRaises(Unsupported):
                    await conversions.convert_img(path)
            for bot_id in ("onebot", "onebot_v12", "astrbot"):
                with self.assertRaises(Unsupported):
                    await qr("stale", self.path, bot_id)
        self.assertEqual(self.path.read_bytes(), current_qr)

    def test_retirement_before_and_during_read(self):
        life, old, _, _ = self.old

        class Source(BytesIO):
            def read(self, *args):
                life.retired = True
                return super().read(*args)

        with patch.object(Path, "open", return_value=Source(b"secret")), self.assertRaises(Unsupported):
            old.MessageSegment.image(self.path)
        life.retired = False
        stream = BytesIO(b"secret")

        def open_then_retire(*args, **kwargs):
            life.retired = True
            return stream

        with (
            patch.object(Path, "open", open_then_retire),
            patch.object(stream, "read", side_effect=AssertionError("read after retirement")),
            self.assertRaises(Unsupported),
        ):
            old.MessageSegment.file(self.path, "test.png")

    async def test_retirement_while_waiting_for_conversion(self):
        life, _, conversions, _ = self.old
        loop = asyncio.get_running_loop()
        dispatch = loop.run_in_executor

        async def retire_after_result(*args):
            result = await dispatch(*args)
            life.retired = True
            return result

        with patch.object(loop, "run_in_executor", retire_after_result), self.assertRaises(Unsupported):
            await conversions.convert_img(self.path)

        def retire_after_background_work(*args):
            life.retired = True
            return "stale"

        life.retired = False
        with patch.object(conversions, "_text2pic_sync", retire_after_background_work), self.assertRaises(Unsupported):
            await conversions.text2pic("sample")

    async def test_retired_message_cannot_update_counters_or_continue_batch(self):
        life, old, _, _ = self.old
        counters = {"image": 0}

        async def retire_before_count(*args):
            life.retired = True
            return counters

        with patch.object(old, "get_global_val", retire_before_count), self.assertRaises(Unsupported):
            await old.convert_message(b"sample", "onebot", "bot")
        self.assertEqual(counters["image"], 0)

        calls = []

        async def retire_after_first(item, *args):
            calls.append(item)
            life.retired = True
            return []

        life.retired = False
        with patch("plugin_segments._convert_message", retire_after_first), self.assertRaises(Unsupported):
            await old.convert_message([b"first", b"second"], "onebot", "bot")
        self.assertEqual(calls, [b"first"])

    async def test_cancelled_link_encoding_does_not_publish_to_cache(self):
        _, segment, _, _ = self.old
        from types import SimpleNamespace

        root = Path(__file__).resolve().parents[1]
        self.enterContext(patch.object(sys, "path", [*sys.path, str(root / "packages/sayu_loader/sayu")]))
        url = "https://fixture.invalid/sample.png"
        segment._published_urls = frozenset((url,))
        loop = asyncio.get_running_loop()
        loop_thread = get_ident()
        started, finished = asyncio.Event(), asyncio.Event()
        release = Event()
        encode = segment._encode_image_b64_sync

        def pause(data):
            self.assertNotEqual(get_ident(), loop_thread)
            loop.call_soon_threadsafe(started.set)
            try:
                self.assertTrue(release.wait(timeout=5))
                return encode(data)
            finally:
                loop.call_soon_threadsafe(finished.set)

        async def read(approved):
            self.assertEqual(approved, url)
            return SimpleNamespace(content=b"sample")

        with patch.object(segment, "_encode_image_b64_sync", pause), patch.object(segment, "sget", read):
            task = asyncio.create_task(segment.convert_message(segment.MessageSegment.image(url), "onebot", "bot"))
            try:
                await asyncio.wait_for(started.wait(), 3)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            finally:
                release.set()
                if started.is_set():
                    await asyncio.wait_for(finished.wait(), 3)
                else:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(segment.URL_MAP, {})

    async def test_qr_rechecks_before_publication_and_cleans_pending_file(self):
        life, _, _, qr = self.old
        original = set(self.data.iterdir())

        @contextmanager
        def retire_after_write(*args, **kwargs):
            with NamedTemporaryFile(*args, **kwargs) as stream:
                yield stream
            life.retired = True

        with self.assertRaises(Unsupported):
            await qr("fixture", self.root / "outside.png", "onebot")
        with (
            patch("plugin_qrlogin.tempfile.NamedTemporaryFile", retire_after_write),
            patch("plugin_qrlogin.os.replace", side_effect=AssertionError("stale publish")),
            self.assertRaises(Unsupported),
        ):
            await qr("fixture", self.path, "onebot")
        self.assertEqual(set(self.data.iterdir()), original)
        self.assertEqual(self.path.read_bytes(), b"old")
