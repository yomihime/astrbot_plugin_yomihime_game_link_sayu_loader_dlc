"""Local image rendering and bounded canvas operations."""

import base64
import math
import sys
from io import BytesIO
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, mock
from unittest.mock import patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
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
            with patch.object(
                source, "resize", side_effect=AssertionError("allocated")
            ):
                with self.assertRaises(Unsupported):
                    drawing.crop_canvas(source, 12000, 1500)
                with self.assertRaises(Unsupported):
                    drawing.crop_canvas(source, 100, 12000)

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
            with self.assertRaisesRegex(
                sayu_compat.UnsupportedMessage, "source pixel limit"
            ):
                images.prepare_public_parts([forged], None, None)
            with self.assertRaisesRegex(
                sayu_compat.UnsupportedMessage, "source pixel limit"
            ):
                images.prepare_owner_parts([part, part], None, None)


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
                    with mock.patch("plugin_image_tools._STRIP_PIXELS", 183):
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

        with mock.patch.object(Image.Image, "resize", observe):
            actual = _crop_center_img(img, w, h, limit, limit)
        self.assertEqual(actual.tobytes(), expected.tobytes())
        self.assertTrue(all(x * y <= limit for x, y in sizes))
        self.assertNotIn((virtual_w, h), sizes)

    def test_cumulative_sampling_budget_is_checked_even_when_strips_fit(self):
        image = Image.new("RGB", (120, 100))
        with mock.patch.object(
            Image.Image, "resize", side_effect=AssertionError("allocated")
        ):
            with self.assertRaisesRegex(Unsupported, "sampling budget"):
                _crop_resampled_axes(image, (8000, 1000), (3995, 0, 4005, 1000), 12000)

    def test_unrepresentable_or_unbounded_operations_stop_before_resizing(self):
        img = Image.new("RGB", (11, 7))
        with mock.patch.object(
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
