"""Only a live publisher grant can reuse an attachment during conversion."""

import asyncio
from io import BytesIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "worker"), str(ROOT / "packages")]
from anonymous_http import read_scope  # noqa: E402
from linked_media_reader import bind_document  # noqa: E402
from plugin_image_fetch import install_image_fetch  # noqa: E402
from plugin_segments import _encode_image_b64_sync, _linked_image  # noqa: E402
from port_errors import Unsupported  # noqa: E402
from sayu_loader.sayu import media_sources  # noqa: E402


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
