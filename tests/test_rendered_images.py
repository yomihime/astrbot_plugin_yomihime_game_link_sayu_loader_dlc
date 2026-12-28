"""Local image rendering and bounded canvas operations."""

import asyncio
import base64
import math
import sys
from importlib import import_module
from io import BytesIO
from pathlib import Path
from random import Random
from tempfile import NamedTemporaryFile, TemporaryDirectory
from types import ModuleType, SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase, skipUnless
from unittest.mock import Mock, patch
from zipfile import ZipFile

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "worker"), str(ROOT / "scripts")]
from plugin_downloads import Downloads
from plugin_render import install_render
from sayu_build.html import verified_html
from sayu_build.reference import REFERENCE
import images
import plugin_help
import rendered_images as drawing
import sayu_compat
from plugin_image_tools import _crop_center_img, _crop_resampled_axes
from port_errors import Unsupported


class LocalCanvasesTest(TestCase):
    def setUp(self):
        self.enterContext(patch.dict(sys.modules, {
            "gsuid_core.utils.image.convert": SimpleNamespace(pic_quality=73),
        }))
        drawing.clear_generated()
        self.addCleanup(drawing.clear_generated)

    def test_bounded_native_crop_keeps_pixels_and_rejects_large_intermediate(self):
        from plugin_image_tools import crop_center_img

        with Image.new("RGBA", (17, 9)) as source:
            source.putdata([(i % 229, i, 59, i) for i in range(153)])
            for size in ((7, 9), (4, 2), (80, 6)):
                native = crop_center_img(source, *size)
                self.assertEqual(
                    drawing.crop_canvas(source, *size).tobytes(), native.tobytes()
                )
            with patch.object(source, "resize", side_effect=AssertionError("allocated")):
                for size in ((12000, 1500), (100, 12000)):
                    with self.subTest(size=size), self.assertRaises(Unsupported):
                        drawing.crop_canvas(source, *size)

    def test_footer_budget_precedes_resize_and_preserves_custom_alpha(self):
        from plugin_image_tools import add_footer

        image = Image.new("RGBA", (16, 18), "white")
        footer = Image.new("RGBA", (8, 4), (255, 0, 0, 128))
        self.assertIs(add_footer(image, 8, footer), image)
        self.assertEqual(image.getpixel((4, 4)), (255, 127, 127, 191))
        self.assertEqual(image.getpixel((3, 4)), (255, 255, 255, 255))
        with patch.object(footer, "resize", side_effect=AssertionError("allocated")):
            with self.assertRaises(Unsupported):
                add_footer(image, 12000, footer)

    def test_cache_reopens_only_issued_bytes_above_input_budget(self):
        with (
            TemporaryDirectory() as tmp,
            patch.object(sayu_compat, "MAX_INPUT_PIXELS", 64),
        ):
            root = Path(tmp).resolve()
            with patch.object(plugin_help, "_assets", plugin_help._Assets(root, root)):
                target = root / "help.jpg"
                image = Image.new("RGB", (20, 15), "red")
                drawing.save_canvas(image, target, "JPEG", quality=85, subsampling=0)
                with drawing.open_cached_canvas(target) as cached:
                    self.assertEqual(cached.size, image.size)
                with self.assertRaises(Unsupported):
                    plugin_help.open_help_image(target)
                Image.new("RGB", image.size, "green").save(target)
                with self.assertRaises(Unsupported):
                    drawing.open_cached_canvas(target)

    def test_generated_encoding_and_decorations_stay_bounded(self):
        with Image.new("RGBA", (32, 46), "teal") as image:
            from plugin_image_tools import CustomizeImage

            self.assertEqual(
                drawing.canvas_color(image, True),
                CustomizeImage.get_bg_color(image, True),
            )
            with patch.object(sayu_compat, "MAX_INPUT_IMAGE_BYTES", 80):
                with self.assertRaisesRegex(Unsupported, "encoded canvas"):
                    drawing.encode_canvas(image)
            with patch.object(image, "resize", side_effect=AssertionError("allocated")):
                with self.assertRaises(Unsupported):
                    drawing.resize_decoration(image, (8192, 8192))

    def test_generated_output_uses_original_dimensions_for_owner_and_public(self):
        image = Image.new("RGB", (80, 64), "#ADFF2F")
        with (
            patch.object(sayu_compat, "MAX_INPUT_PIXELS", 64),
            patch.object(images, "MAX_INPUT_PIXELS", 64),
        ):
            with self.assertRaises(sayu_compat.UnsupportedMessage):
                sayu_compat.convert_img_sync(image)
            output = drawing.encode_canvas(image)
            stream = BytesIO()
            image.save(stream, "JPEG", quality=73)
            self.assertEqual(output, stream.getvalue())
            part = {"image": base64.b64encode(output).decode("ascii")}
            with patch.object(images, "MAX_PIXELS", 500):
                with self.assertRaisesRegex(
                    sayu_compat.UnsupportedMessage, "too small to read"
                ):
                    images.prepare_owner_parts([part], None, None)
            with patch.object(images, "PUBLIC_SIDE", 64):
                (public,) = images.prepare_public_parts([part], None, None)
                with Image.open(
                    BytesIO(base64.b64decode(public["image"]))
                ) as projected:
                    self.assertEqual(projected.size, (64, 51))
            # Re-encoding an unrelated image with the same shape must not inherit
            # permission to decode a locally rendered oversized image.
            other = BytesIO()
            Image.new("RGB", image.size, "blue").save(other, "JPEG", quality=85)
            forged = {"image": base64.b64encode(other.getvalue()).decode("ascii")}
            for prepare, parts in (
                (images.prepare_public_parts, [forged]), (images.prepare_owner_parts, [part, part]),
            ):
                with self.subTest(prepare=prepare.__name__), self.assertRaisesRegex(
                    sayu_compat.UnsupportedMessage, "source pixel limit"
                ):
                    prepare(parts, None, None)


class CenterCropTests(TestCase):
    def test_separable_resample_matches_full_pillow_at_every_pixel(self):
        rng = Random(94)
        # The half-pixel and near-edge crops exercise odd margins, up/downsampling
        # on either axis, and Lanczos filter support outside the retained region.
        for mode in ("L", "LA", "RGB", "RGBA"):
            channels = Image.getmodebands(mode)
            for src, dst, box in (
                ((31, 24), (119, 83), (31, 0, 52, 83)),
                ((31, 24), (113, 211), (0, 101, 17, 107)),
                ((81, 37), (17, 11), (0, 0, 7, 3)),
                ((81, 37), (17, 11), (10, 8, 17, 11)),
                ((18, 11), (18, 77), (2, 33, 17, 41)),
                ((18, 11), (67, 11), (31, 0, 48, 11)),
                ((13, 11), (83, 9), (7, 1, 24, 8)),
            ):
                with self.subTest(mode=mode, src=src, dst=dst, box=box):
                    raw = rng.randbytes(src[0] * src[1] * channels)
                    image = Image.frombytes(mode, src, raw)
                    expected = image.resize(dst, Image.Resampling.LANCZOS).crop(box)
                    with patch("plugin_image_tools._STRIP_PIXELS", 183):
                        actual = _crop_resampled_axes(image, dst, box, 5000)
                    self.assertEqual(actual.mode, expected.mode)
                    self.assertEqual(actual.size, expected.size)
                    self.assertEqual(actual.tobytes(), expected.tobytes())

    def test_normal_entry_preserves_original_odd_crop_and_allocation_limit(self):
        raw = Random(55).randbytes(19 * 31 * 4)
        img = Image.frombytes("RGBA", (19, 31), raw)
        w, h = 18, 157
        virtual_w = math.ceil(h * float(f"{img.width / img.height:.3f}"))
        start = (virtual_w - w) / 2
        expected = img.resize((virtual_w, h), Image.Resampling.LANCZOS).crop(
            (int(start), 0, int(start + w), h)
        )
        limit = 3000
        sizes = []
        original = Image.Image.resize

        def observe(image, size, *args, **kwargs):
            sizes.append(size)
            return original(image, size, *args, **kwargs)

        with patch.object(Image.Image, "resize", observe):
            actual = _crop_center_img(img, w, h, limit, limit)
        self.assertEqual(actual.tobytes(), expected.tobytes())
        self.assertTrue(all(x * y <= limit for x, y in sizes))
        self.assertNotIn((virtual_w, h), sizes)

    def test_cumulative_sampling_budget_is_checked_even_when_strips_fit(self):
        image = Image.new("RGB", (120, 100))
        with patch.object(
            Image.Image, "resize", side_effect=AssertionError("allocated")
        ):
            with self.assertRaisesRegex(Unsupported, "sampling budget"):
                _crop_resampled_axes(image, (8000, 1000), (3995, 0, 4005, 1000), 12000)

    def test_unrepresentable_or_unbounded_operations_stop_before_resizing(self):
        img = Image.new("RGB", (11, 7))
        with patch.object(
            Image.Image, "resize", side_effect=AssertionError("allocated")
        ):
            for size, box, budget in (
                ((21000, 3), (0, 0, 11, 3), 100),
                ((27, 22), (-1, 0, 5, 5), 100),
                ((27, 22), (0, 0, 26, 3), 100),
            ):
                with self.assertRaises(Unsupported):
                    _crop_resampled_axes(img, size, box, budget)
            with self.assertRaises(Unsupported):
                _crop_resampled_axes(img.convert("P"), (80, 20), (1, 1, 7, 4), 100)
            with self.assertRaises(Unsupported):
                _crop_center_img(img, 24, 24, 100, 100)


def package(name):
    module = sys.modules[name] = ModuleType(name)
    module.__path__ = []
    parent, _, child = name.rpartition(".")
    if parent:
        setattr(sys.modules[parent], child, module)
    return module


class RenderContractTest(IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.source = self.root / "plugin"
        self.source.mkdir()
        self.enterContext(patch.dict(sys.modules))
        package("gsuid_core")
        package("gsuid_core.utils")
        self.life = SimpleNamespace(retired=False)
        sys.modules["gsuid_core.app_life"] = self.life
        install_render(package, self.source, self.root, self.life)
        self.scope = sys.modules["gsuid_core._render_scope"]

    def test_inputs_are_relative_to_plugin(self):
        self.assertEqual(self.scope.file("card.css"), self.source / "card.css")
        for path in (self.root / "card.css", "../card.css"):
            with self.assertRaises(Unsupported):
                self.scope.file(path)

    def test_hardlinks_are_rejected(self):
        outside = self.root / "card.css"
        outside.write_bytes(b"private")
        link = self.source / "card.css"
        try:
            link.hardlink_to(outside)
        except PermissionError:
            self.skipTest("filesystem denied creation of the fixture hard link")
        with self.assertRaises(Unsupported):
            self.scope.file(link)

    @skipUnless(REFERENCE.is_dir(), "requires local pinned renderer and fonts")
    async def test_zip_layout_shared_owners_and_real_render(self):
        files = verified_html()
        worker = self.root / "worker.pyz"
        fonts = BytesIO()
        with ZipFile(fonts, "w") as archive:
            for name in ("MiSansVF.ttf", "TwemojiMozilla-colr.woff2"):
                archive.write(REFERENCE / "gsuid_core/utils/fonts" / name, "fonts/" + name)
        with ZipFile(worker, "w") as archive:
            for name, data in files.items():
                archive.writestr(name, data)
            archive.writestr("plugin_help_assets.zip", fonts.getvalue())
            archive.write(ROOT / "worker/plugin_help.py", "plugin_help.py")
        sys.modules["gsuid_core.utils"].__path__ = [str(worker / "plugin_utils")]
        sys.modules.pop("plugin_help", None)
        with patch.object(sys, "path", [str(worker), *sys.path]):
            plugin_help = import_module("plugin_help")
        assets = plugin_help._Assets(self.root, self.source)
        plugin_help._assets = assets
        root = assets.root()
        self.addCleanup(assets.directory.cleanup)
        package("gsuid_core.logger").logger = Mock()
        package("gsuid_core.i18n").t = lambda key, **kw: key
        package("gsuid_core.utils.fonts")
        primary = root / "fonts/MiSansVF.ttf"
        package("gsuid_core.utils.fonts.fonts").FONT_ORIGIN_PATH = primary
        html = import_module("gsuid_core.utils.html_render")
        module = Path(html.__file__)
        self.assertEqual(module.read_bytes(), files["plugin_utils/html_render/__init__.py"])
        emoji = module.parent.parent / "fonts/TwemojiMozilla-colr.woff2"
        self.assertTrue(emoji.is_file())
        for file, error in (("missing.ttf", FileNotFoundError), (worker, Unsupported)):
            with self.subTest(file=file), self.assertRaises(error):
                html.register_html_font(file, name="Shared")
        self.assertFalse(html.register_html_font(b"invalid", name="Shared"))
        for weight in (400, 700):
            self.assertTrue(html.register_html_font(primary, name="Shared", weight=weight, plugin="a"))
        self.assertTrue(html.register_html_font(primary, name="shared", weight=400, plugin="b"))
        self.assertFalse(html.register_html_font(emoji, name="Shared", weight=700, plugin="b"))
        self.assertEqual(html.get_registered_html_fonts()[0].plugins, ("a", "b"))
        self.assertEqual(html.unregister_html_fonts("a"), 2)
        remaining, = html.get_registered_html_fonts()
        self.assertEqual((remaining.name, remaining.weight, remaining.plugins), ("Shared", 400, ("b",)))
        with patch.object(Path, "home", side_effect=AssertionError("user font probe")):
            mono = html._find_mono_font()
            first = Path(r"C:\Windows\Fonts\consola.ttf")
            if first.is_absolute() and first.is_file() and first.resolve() == first:
                self.assertEqual(mono, first.read_bytes())
                with self.assertRaises(Unsupported):
                    html.register_html_font(first, name="Arbitrary")
            png = await html.render_html_to_bytes("<div>测试 123</div>", max_width=240, font_families=["Shared"])
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n") and len(png) > 100)
        self.assertEqual(html.unregister_html_fonts("b"), 1)
        self.assertEqual(html.get_registered_html_fonts(), ())
        emoji.write_bytes(b"changed")
        with self.assertRaises(Unsupported):
            html.register_html_font(emoji, name="Changed")
        self.life.retired = True
        with self.assertRaises(Unsupported):
            html.get_registered_html_fonts()
        with self.assertRaises(Unsupported):
            html._find_mono_font()

    async def test_private_cache_checks_the_generation_before_replace(self):
        port = Downloads(self.root)
        target = self.root / "card.png"
        target.write_bytes(b"previous")

        def start_writing(**kwargs):
            stream = NamedTemporaryFile(**kwargs)
            self.life.retired = True
            return stream

        with patch("plugin_downloads.NamedTemporaryFile", side_effect=start_writing):
            with self.assertRaises(Unsupported):
                await port._publish(target, b"replacement")
        self.assertEqual(target.read_bytes(), b"previous")
        self.assertCountEqual(self.root.iterdir(), [target, self.source])

    async def test_queued_render_and_finished_result_check_the_generation(self):
        scope = self.scope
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
