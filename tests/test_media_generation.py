"""Local and linked media are scoped to one worker generation and document."""

import asyncio
import base64
import json
import sys
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from threading import Event, get_ident
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from PIL import Image, UnidentifiedImageError

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "worker"), str(ROOT / "packages")]
import sayu_compat as host
from anonymous_http import read_scope
from linked_media_reader import bind_document
from plugin_image_fetch import install_image_fetch
from plugin_segments import _encode_image_b64_sync, _linked_image
from plugin_web_images import ResourceImages
from port_errors import Unsupported
from sayu_loader.sayu import media_sources
from service_settings import management_scope
from target_transport import UnsupportedMessage


def media_builders(factory):
    return {
        "image": factory.image, "record": factory.record, "video": factory.video,
        "file": lambda path: factory.file(path, "safe.png"),
    }


class InstalledMedia(IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(sys.modules))
        self.enterContext(patch.object(sys, "path", [*sys.path, str(ROOT / "packages/sayu_loader/sayu")]))
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.data = self.root / "data"

    def install(self, source, prefix=""):
        source.mkdir(exist_ok=True)
        host.install("Fixture", prefix, self.data, source_root=source)
        from gsuid_core import app_life, bot, pool, segment
        from gsuid_core.utils.cookie_manager import qrlogin
        from gsuid_core.utils.image import convert

        self.addCleanup(pool.shutdown_pools)
        self.assertIs(segment.MessageSegment, bot.MessageSegment)
        self.assertIs(segment.MessageSegment, host.MessageSegment)
        self.assertIs(convert.convert_img_sync, host.convert_img_sync)
        self.assertIs(convert.convert_img, host.convert_img)
        return app_life, segment, convert, qrlogin.get_qrcode_base64


class MediaLifetimeTests(InstalledMedia):
    def setUp(self):
        super().setUp()
        self.path = self.data / "image.png"
        self.old = self.install(self.root / "old")
        self.path.write_bytes(b"old")

    async def test_saved_factories_cannot_read_reused_or_new_paths(self):
        _, old, conversions, qr = self.old
        factory = old.MessageSegment
        self.assertEqual(factory.image(self.path).data, "base64://b2xk")
        self.assertEqual(await conversions.convert_img(self.path), "base64://b2xk")
        _, current, fresh, write_qr = self.install(self.root / "new")
        self.assertIsNot(current.MessageSegment, factory)
        self.path.write_bytes(b"new")
        new_path = self.root / "new" / "media.png"
        new_path.write_bytes(b"new")
        self.assertEqual(await fresh.convert_img(self.path), "base64://bmV3")
        self.assertEqual(current.MessageSegment.record(new_path).data, "base64://bmV3")
        current_qr = await write_qr("fixture", self.path, "onebot")
        with patch.object(Path, "open", side_effect=AssertionError("stale media access")):
            for path in (self.path, new_path):
                for kind, build in {**media_builders(factory), "convert": conversions.convert_img_sync}.items():
                    with self.subTest(path=path, kind=kind), self.assertRaises(Unsupported):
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


class SegmentResources(InstalledMedia):
    def setUp(self):
        super().setUp()
        self.source = self.root / "source"
        fixture = self.source / "Fixture"
        fixture.mkdir(parents=True)
        self.links = [f"https://fixture.invalid/{i}.png" for i in range(34)]
        (fixture / "__init__.py").write_text(f"LINKS = {self.links!r}", "utf8")
        self.api = self.install_segment()

    def install_segment(self):
        return self.install(self.source, "fx")[1]

    async def convert(self, url):
        return await self.api.convert_message(self.api.MessageSegment.image(url), "onebot", "bot")

    async def test_only_successful_static_responses_enter_a_bounded_private_cache(self):
        api = self.api
        api.sget = AsyncMock(return_value=SimpleNamespace(content=b"bytes"))
        for url in self.links:
            await self.convert(url)
        self.assertEqual(list(api.URL_MAP), self.links[-32:])
        api.URL_MAP.clear()
        api.sget.side_effect = PermissionError
        with self.assertRaises(PermissionError):
            await self.convert(self.links[0])
        self.assertFalse(api.URL_MAP)
        api.sget.side_effect = None
        with patch.object(host, "MAX_INPUT_IMAGE_BYTES", 12):
            for url in self.links[:3]:
                await self.convert(url)
            self.assertEqual(list(api.URL_MAP), self.links[2:3])
        self.assertFalse(self.install_segment().URL_MAP)
        with self.assertRaises(Unsupported):
            await self.convert(self.links[-1])

    async def test_document_attachment_never_enters_or_reads_static_url_cache(self):
        import linked_media_reader

        api = self.api
        url = self.links[0]
        api.sget = AsyncMock(return_value=SimpleNamespace(content=b"dynamic"))
        api.URL_MAP[url] = "base64://c3RhdGlj"
        message = api.MessageSegment.image(url)
        with patch.object(
            linked_media_reader, "attachment", return_value=("fixture", {})
        ):
            (image,) = await api.convert_message(message, "onebot", "bot")
        self.assertEqual(image.data, "base64://ZHluYW1pYw==")
        self.assertEqual(api.URL_MAP[url], "base64://c3RhdGlj")
        with patch.object(linked_media_reader, "attachment", side_effect=Unsupported):
            with self.assertRaises(Unsupported):
                await api.convert_message(message, "onebot", "bot")
        api.sget.assert_awaited_once()

    async def test_configured_publisher_has_no_upload_delete_or_local_serving_grant(self):
        with management_scope(writable=True):
            config = self.api.pic_upload_config
            config.set_config("EnablePicSrv", True)
            config.set_config("PicUploader", "custom")
            config.set_config("PicSrv", "https://fixture.invalid")
        api = self.install_segment()
        self.assertEqual(
            (api.IS_UPLOAD, api.SERVER, api.pic_srv),
            (True, "custom", "https://fixture.invalid"),
        )
        for call, args in (
            (api.pclient.upload, ("sample.png", object())), (api.pclient.delete, ()),
            (api.convert_message, (b"sample", "qqgroup", "bot")), (api._image_to_local_url, (b"sample",)),
        ):
            with self.subTest(operation=call.__name__), self.assertRaises(Unsupported):
                await call(*args)

    def test_local_media_rejects_external_hard_links_and_oversized_buffers(self):
        sample = self.root / "outside.png"
        sample.write_bytes(b"fixture")
        alias = self.source / "alias.png"
        alias.write_bytes(b"fixture")
        factory = self.api.MessageSegment
        for kind, build in media_builders(factory).items():
            # Some Windows filesystems prohibit creating links. Exercise the
            # link count check independently of filesystem privileges.
            info = SimpleNamespace(st_nlink=2, st_mode=alias.stat().st_mode)
            with (
                self.subTest(kind=kind, case="hard link"),
                patch.object(Path, "stat", return_value=info),
                self.assertRaises(UnsupportedMessage),
            ):
                build(alias)
            with self.assertRaises(UnsupportedMessage):
                build(sample)
            with patch.object(host, "MAX_INPUT_IMAGE_BYTES", 4):
                with self.assertRaises(UnsupportedMessage):
                    build(memoryview(b"12345678").cast("I"))
        self.assertEqual(
            factory.image("file://adapter/image").data, "file://adapter/image"
        )

    def test_animation_magic_requires_explicit_support_and_preserves_byte_limits(self):
        from sayu_api.segments import _image_bytes

        for raw in (b"GIF87a-data", b"GIF89a-data", b"RIFF\x04\0\0\0WEBP"):
            uri = "base64://" + base64.b64encode(raw).decode()
            for source in (raw, uri):
                with self.assertRaises(UnsupportedMessage):
                    _image_bytes(source)
                self.assertEqual(_image_bytes(source, animated=True), raw)
                with patch.object(host, "MAX_INPUT_IMAGE_BYTES", len(raw) - 1):
                    with self.assertRaises(UnsupportedMessage):
                        _image_bytes(source, animated=True)
        for malformed in (b"GIF87", b"GIF88a", b"RIFF\0\0\0\0WAVE", b"RIFFWEBP"):
            with self.assertRaises(UnsupportedMessage):
                _image_bytes(malformed, animated=True)


class LinkedImageTests(IsolatedAsyncioTestCase):
    async def test_attachment_reuse_is_scoped_to_the_live_document_and_task(self):
        spec = media_sources.PUBLISHED_MEDIA[0]
        url = f"https://{spec.media_host}/upload/ann/2026/01/02/{'a' * 32}_1_transformed.png"
        parent = json.dumps({"event": {"banner": {"CHS": url}}}).encode()
        image = BytesIO()
        Image.new("RGB", (2, 2), "red").save(image, format="PNG")
        with (
            TemporaryDirectory() as data,
            patch.dict(sys.modules, media_sources=media_sources),
            patch("linked_media_reader._exchange", return_value=(200, image.getvalue())) as read,
        ):
            fetch = install_image_fetch(lambda _: SimpleNamespace(), data)
            segment = SimpleNamespace(
                sget=fetch.sget, _check_media=lambda: None,
                _encode_image_b64_sync=_encode_image_b64_sync,
                _published_urls=frozenset(), URL_MAP={},
            )
            for count in (1, 2):
                with read_scope(str(count) * 32, None):
                    with self.assertRaises(Unsupported):
                        await _linked_image(segment, url)
                    bind_document(spec, parent)
                    first = await _linked_image(segment, url)
                    self.assertEqual(first.data, _encode_image_b64_sync(image.getvalue()))
                    self.assertEqual(first, await _linked_image(segment, url))
                    with self.assertRaises(Unsupported):
                        await asyncio.create_task(_linked_image(segment, url))
                    bind_document(spec, b"{}")
                    with self.assertRaises(Unsupported):
                        await _linked_image(segment, url)
                    self.assertEqual(read.await_count, count)
            self.assertFalse(segment.URL_MAP)
            self.assertFalse(list(Path(data).iterdir()))


class WebImages(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.assets = self.root / "resources"
        self.temp = self.assets / "IMAGE_TEMP"
        self.temp.mkdir(parents=True)
        self.allowed = True
        self.images = ResourceImages(self.assets, self.temp, lambda: None, self.authorize)
        self.addAsyncCleanup(self.images.close)
        self.file = self.temp / "frame.jpg"
        Image.new("RGBA", (5, 6), "blue").save(self.file, format="PNG")

    def authorize(self):
        if not self.allowed:
            raise Unsupported("management authority required")

    async def test_fallback_transcoding_scope_and_retirement(self):
        primary = self.file.with_suffix("")
        (path, data, mime), _ = self.images.read(primary, self.file)
        self.assertEqual((path, mime), (self.file, "image/jpeg"))
        with Image.open(BytesIO(data)) as img:
            self.assertEqual((img.format, img.size), ("JPEG", (5, 6)))
        self.assertIsNone(self.images.read(primary))
        gif = self.temp / "frame.gif"
        Image.new("P", (5, 6)).save(gif)
        self.assertEqual(self.images.read(gif)[0], (gif, gif.read_bytes(), "image/gif"))
        with self.assertRaises(Unsupported):
            self.images.read(primary, self.root / "private")
        self.allowed = False
        with self.assertRaises(Unsupported):
            self.images.read(gif)
        self.allowed = True
        await self.images.close()
        with self.assertRaises(Unsupported):
            self.images.read(gif)

    async def test_expiry_only_consumes_the_version_read_from_the_temporary_directory(self):
        _, version = self.images.read(self.file)
        self.images.schedule(self.file, version, 0)
        self.file.write_bytes(b"replacement")
        await asyncio.gather(*self.images._pending)
        self.assertEqual(self.file.read_bytes(), b"replacement")
        with self.assertRaises(Unsupported):
            await self.images.delete(self.assets / "saved.jpg", 0)
        await self.images.delete(self.file, 0)
        self.assertFalse(self.file.exists())

    async def test_shutdown_cancels_delayed_cleanup(self):
        _, version = self.images.read(self.file)
        self.images.schedule(self.file, version, 90)
        pending = list(self.images._pending)
        await self.images.close()
        self.assertTrue(pending and all(t.cancelled() for t in pending))
        self.assertTrue(self.file.exists())

    async def test_disguised_files_are_not_forwarded_as_gifs(self):
        disguised = self.temp / "frame.gif"
        disguised.write_bytes(b"not an image")
        with self.assertRaises(UnidentifiedImageError):
            self.images.read(disguised)
        disguised.write_bytes(self.file.read_bytes())
        self.assertEqual(self.images.read(disguised)[0][2], "image/jpeg")
        with self.assertRaises(Unsupported):
            self.images.read(self.temp / ".." / self.temp.name / disguised.name)
