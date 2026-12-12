import math
from pathlib import Path
from random import Random
import sys
from unittest import TestCase, mock

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
from plugin_image_tools import _crop_center_img, _crop_resampled_axes  # noqa: E402
from port_errors import Unsupported  # noqa: E402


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
