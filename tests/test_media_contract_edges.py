"""Conversion of published attachments and web image references."""

import asyncio
import json
import sys
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from PIL import Image, UnidentifiedImageError

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "worker"), str(ROOT / "packages")]
from anonymous_http import read_scope
from linked_media_reader import bind_document
from plugin_image_fetch import install_image_fetch
from plugin_segments import _encode_image_b64_sync, _linked_image
from plugin_web_images import ResourceImages
from port_errors import Unsupported
from sayu_loader.sayu import media_sources


class LinkedImageTests(unittest.IsolatedAsyncioTestCase):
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
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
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
