"""Plugin-facing, offline meme operations in a private worker generation."""

from io import BytesIO
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import patch
from zipfile import ZipFile

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "worker"), str(ROOT / "scripts")]
from sayu_build.ai.package import verified_ai  # noqa: E402
from sayu_build.reference import REFERENCE  # noqa: E402
from port_errors import Unsupported  # noqa: E402
import sayu_compat  # noqa: E402


def image_bytes(*, animated=False):
    buf = BytesIO()
    first = Image.new("RGBA", (960, 480), "red")
    if animated:
        first.save(buf, "GIF", save_all=True, append_images=[Image.new("RGBA", first.size, "blue")],
                   duration=[80, 120], loop=3)
    else:
        first.save(buf, "PNG")
    return buf.getvalue()


@skipUnless(REFERENCE.is_dir(), "requires the local pinned AI sources")
class MemeTests(IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(cls.enterClassContext(TemporaryDirectory())).resolve()
        cls.archive = root / "worker.pyz"
        with ZipFile(cls.archive, "w") as archive:
            for name, data in verified_ai().items():
                archive.writestr(name, data)

    def setUp(self):
        self.enterContext(patch.dict(sys.modules, {"pydantic_ai": None}))
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        source = root / "source"
        source.mkdir()
        sayu_compat.install("Fixture", "", root / "data", source_root=source)
        from gsuid_core import ai_core, pool

        self.addCleanup(pool.shutdown_pools)
        ai_core.__path__ = [str(self.archive / "plugin_ai_resources")]
        media = sayu_compat.package("gsuid_core._media_scope")
        media.store = lambda: SimpleNamespace(partition=lambda: "owner")
        self.core = ai_core

    def test_images(self):
        from gsuid_core.ai_core.meme import normalize, thumb

        raw = image_bytes()
        prepared = normalize.prepare_meme_image(raw, "image/png")
        self.assertEqual((prepared.width, prepared.height, prepared.mime), (800, 400, "image/png"))
        gif = normalize.prepare_outbound_meme_bytes("gif", image_bytes(animated=True), "image/gif")
        with Image.open(BytesIO(gif)) as im:
            self.assertEqual((im.size, im.n_frames, im.info["loop"]), ((256, 128), 2, 3))
            self.assertEqual(im.info["duration"], 80)
            im.seek(1)
            self.assertEqual(im.info["duration"], 120)
        preview = thumb.make_thumb_jpeg(gif)
        with Image.open(BytesIO(preview)) as im:
            self.assertEqual((im.format, im.size), ("JPEG", (160, 80)))
            self.assertGreater(im.getpixel((0, 0))[0], 200)
        self.assertIsNone(thumb.thumb_or_none(b"bad"))
        with patch.object(thumb, "MAX_INPUT_IMAGE_BYTES", 16):
            with self.assertRaises(Unsupported):
                thumb.thumb_or_none(raw)
        with self.assertRaises(Unsupported):
            normalize.prepare_meme_image(raw, "image/png", short_side=100000, upscale=True)
        with patch.object(sayu_compat, "MAX_INPUT_PIXELS", 960 * 480):
            with self.assertRaises(Unsupported):
                normalize.prepare_meme_image(image_bytes(animated=True), "image/gif")

    def test_cache_visibility_and_expiry(self):
        from gsuid_core.ai_core.meme import normalize, thumb

        raw = image_bytes()
        sent = normalize.prepare_outbound_meme_bytes("id", raw, "image/png")
        self.assertFalse(normalize.is_known_outbound_meme(sent, 256, 128))
        normalize.record_outbound_variant("id", sent)
        thumb.remember_thumb("id", thumb.make_thumb_jpeg(raw))
        with patch.object(thumb, "_partition", return_value="other"), patch.object(
            normalize, "_partition", return_value="other"
        ):
            self.assertIsNone(thumb.cached_thumb("id"))
            self.assertFalse(normalize.is_known_outbound_meme(sent, 256, 128))
            other = normalize.prepare_outbound_meme_bytes("id", image_bytes(animated=True), "image/gif")
            self.assertNotEqual(other, sent)
            normalize.clear_outbound_meme_cache()
        self.assertTrue(normalize.is_known_outbound_meme(sent, 256, 128))
        self.assertEqual(normalize.prepare_outbound_meme_bytes("id", b"", "image/png"), sent)
        self.assertIsNotNone(thumb.cached_thumb("id"))
        normalize.evict_outbound_meme_cache("id")
        self.assertFalse(normalize.is_known_outbound_meme(sent, 256, 128))
        self.core.retired = True
        for call in (lambda: thumb.cached_thumb("id"), lambda: thumb.thumb_or_none(raw),
                     normalize.clear_outbound_meme_cache):
            with self.assertRaises(Unsupported):
                call()

    async def test_local_decisions(self):
        from gsuid_core.ai_core.meme import config, database_model, library, observer, pack_model, selector, store, tagger
        from gsuid_core.ai_core.meme.filter import MemeFilter

        self.assertEqual(observer.MemeCollectRecord("src", "key", "g", "u").b64_bytes, 0)
        self.assertFalse(hasattr(config, "meme_config"))
        self.assertFalse(config.CONFIG_DEFAULT["meme_auto_collect"].data)
        self.assertFalse(hasattr(store, "install_pack_from_url"))
        self.assertFalse(hasattr(tagger, "enqueue_tag"))
        tag = tagger.parse_tag_result(dict(title=" 晚安 ", emotion_tags=["日常", "开心", "开心"],
                                           nsfw_score=1.2, usage_hint="问候，不适合回复早安"))
        self.assertEqual((tag.title, tag.emotion_tags, tag.usage_hint, tag.nsfw_score), ("晚安", ["开心"], "问候", 1))
        record = database_model.AiMemeRecord(meme_id="a", file_path="unused", title=tag.title,
                                             emotion_tags=tag.emotion_tags)
        self.assertFalse(hasattr(record, "get_by_meme_id"))
        self.assertEqual(record.all_tags, ["开心"])
        self.assertAlmostEqual(library.compute_lexical_score("晚安", record), 0.9)
        self.assertIn("情绪：开心", library.build_meme_index_text(record))
        scored = [library.ScoredMeme(record, 0.9, 0, 0.9)]
        self.assertEqual(selector.select_from_scored(scored, ["a"], threshold=0.4), (None, "exhausted"))
        self.assertEqual(selector.select_from_scored(scored, [], threshold=0.4), (record, "ok"))
        row = pack_model.TagMembershipInput("missing", False, False, True)
        self.assertEqual(pack_model.decide_tag_membership(row).join_pack_id, pack_model.DEFAULT_PACK_ID)
        self.assertFalse(await MemeFilter.check_and_filter(b"x", "text/plain", 80, 80, "group"))
        self.assertFalse(await MemeFilter.check_and_filter(b"x", "image/png", 30, 80, "group"))
        with self.assertRaises(Unsupported):
            await MemeFilter.check_and_filter(b"x", "image/png", 80, 80, "group")
        self.core.retired = True
        with self.assertRaises(Unsupported):
            await MemeFilter.check_and_filter(b"x", "text/plain", 80, 80, "group")
        with self.assertRaises(Unsupported):
            tagger.parse_tag_result({})
