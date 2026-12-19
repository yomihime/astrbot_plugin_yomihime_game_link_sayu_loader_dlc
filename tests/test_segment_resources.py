import base64
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
import sayu_compat
from port_errors import Unsupported
from service_settings import management_scope
from target_transport import UnsupportedMessage

ROOT = Path(__file__).resolve().parents[1]


class SegmentResources(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(
            patch.object(
                sys, "path", [*sys.path, str(ROOT / "packages/sayu_loader/sayu")]
            )
        )
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.source = self.root / "source"
        self.data = self.root / "data"
        fixture = self.source / "Fixture"
        fixture.mkdir(parents=True)
        self.links = [f"https://fixture.invalid/{i}.png" for i in range(34)]
        (fixture / "__init__.py").write_text(f"LINKS = {self.links!r}", "utf8")
        self.api = self.install()

    def install(self):
        sayu_compat.install("Fixture", "fx", self.data, source_root=self.source)
        from gsuid_core import segment

        return segment

    async def test_only_successful_static_responses_enter_a_bounded_private_cache(self):
        api = self.api
        api.sget = AsyncMock(return_value=SimpleNamespace(content=b"bytes"))
        for url in self.links:
            await api.convert_message(api.MessageSegment.image(url), "onebot", "bot")
        self.assertEqual(list(api.URL_MAP), self.links[-32:])
        api.URL_MAP.clear()
        api.sget.side_effect = PermissionError
        with self.assertRaises(PermissionError):
            await api.convert_message(
                api.MessageSegment.image(self.links[0]), "onebot", "bot"
            )
        self.assertFalse(api.URL_MAP)
        api.sget.side_effect = None
        with patch.object(sayu_compat, "MAX_INPUT_IMAGE_BYTES", 12):
            for url in self.links[:3]:
                await api.convert_message(
                    api.MessageSegment.image(url), "onebot", "bot"
                )
            self.assertEqual(list(api.URL_MAP), self.links[2:3])
        self.assertFalse(self.install().URL_MAP)
        with self.assertRaises(Unsupported):
            await api.convert_message(
                api.MessageSegment.image(self.links[-1]), "onebot", "bot"
            )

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

    async def test_configured_publisher_has_no_upload_delete_or_local_serving_grant(
        self,
    ):
        with management_scope(writable=True):
            config = self.api.pic_upload_config
            config.set_config("EnablePicSrv", True)
            config.set_config("PicUploader", "custom")
            config.set_config("PicSrv", "https://fixture.invalid")
        api = self.install()
        self.assertEqual(
            (api.IS_UPLOAD, api.SERVER, api.pic_srv),
            (True, "custom", "https://fixture.invalid"),
        )
        with self.assertRaises(Unsupported):
            await api.pclient.upload("sample.png", object())
        with self.assertRaises(Unsupported):
            await api.pclient.delete()
        with self.assertRaises(Unsupported):
            await api.convert_message(b"sample", "qqgroup", "bot")
        with self.assertRaises(Unsupported):
            await api._image_to_local_url(b"sample")

    def test_local_media_rejects_external_hard_links_and_oversized_buffers(self):
        sample = self.root / "outside.png"
        sample.write_bytes(b"fixture")
        alias = self.source / "alias.png"
        alias.write_bytes(b"fixture")
        factory = self.api.MessageSegment
        for build in (
            factory.image,
            factory.record,
            factory.video,
            lambda path: factory.file(path, "safe.png"),
        ):
            # Some Windows filesystems prohibit creating links. Exercise the
            # link count check independently of filesystem privileges.
            info = SimpleNamespace(st_nlink=2, st_mode=alias.stat().st_mode)
            with (
                patch.object(Path, "stat", return_value=info),
                self.assertRaises(UnsupportedMessage),
            ):
                build(alias)
            with self.assertRaises(UnsupportedMessage):
                build(sample)
            with patch.object(sayu_compat, "MAX_INPUT_IMAGE_BYTES", 4):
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
                with patch.object(sayu_compat, "MAX_INPUT_IMAGE_BYTES", len(raw) - 1):
                    with self.assertRaises(UnsupportedMessage):
                        _image_bytes(source, animated=True)
        for malformed in (b"GIF87", b"GIF88a", b"RIFF\0\0\0\0WAVE", b"RIFFWEBP"):
            with self.assertRaises(UnsupportedMessage):
                _image_bytes(malformed, animated=True)
