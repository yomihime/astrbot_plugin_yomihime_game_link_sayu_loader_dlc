"""Image settings and observations for isolated native/Loader comparisons."""

import hashlib
import json
from io import BytesIO
from itertools import groupby


def set_image_quality(resources, quality):
    configs = resources / "configs"
    configs.mkdir(parents=True, exist_ok=True)
    (configs / "pic_gen_config.json").write_text(
        json.dumps(
            {"PicQuality": {"type": "GsIntConfig", "title": "Quality", "desc": "", "data": quality}}
        ),
        encoding="utf8",
    )


def check_poster_tiles(node, expected):
    """Before rasterization every source pixel must survive in row-major order."""
    from PIL import Image

    with Image.new("RGB", expected.size) as grid:
        for rank, item in enumerate(node.items):
            row, column = divmod(rank, node.columns)
            with Image.open(BytesIO(item.image.content)) as tile:
                grid.paste(tile, (column * node.cell_width, row * node.cell_height))
        assert grid.tobytes() == expected.tobytes(), "source pixels were omitted or reordered"


def check_poster_pages(layout, font, card, pages, frames, expected, *, limit, border=0, check_rows=False):
    """Measure page offsets with Core's layout and compare every page to its source rows."""
    from PIL import Image, ImageChops, ImageStat

    assert len(frames) == len(pages) >= 2
    selected = layout.apply_theme_selection(card, "warm_paper")
    bounds = layout.BitmapBounds(max_bytes=4 * 1024**2, max_chars=160_000, max_input_lines=6000)
    cursor = 0
    results = []
    for planned, content in zip(pages, frames, strict=True):
        _, measured = layout._prepare(selected, bounds, font(), planned)
        top = int(next(box.bounds[1] for box in measured.boxes if box.kind == "collage_tile"))
        rows = min(planned.height, expected.height - cursor)
        assert rows > 2 * border and expected.width > 2 * border
        with Image.open(BytesIO(content)) as page:
            assert len(content) <= 4 * 1024**2 and page.width * page.height <= (128 * 2**20) // 36
            body = page.convert("RGB").crop((0, top, expected.width, top + rows))
            target = expected.crop((0, cursor, expected.width, cursor + rows))
            inner = (border, border, expected.width - border, rows - border)
            diff = ImageChops.difference(body.crop(inner), target.crop(inner))
            error = max(ImageStat.Stat(diff).mean)
            assert error < limit, (planned.index, cursor, error)
            if check_rows:
                # The green channel identifies every 251-row band of the synthetic image.
                x = expected.width // 2
                for y in range(border, rows - border):
                    assert abs(body.getpixel((x, y))[1] - target.getpixel((x, y))[1]) < 4
            results.append({
                "page": planned.index, "rows": rows, "size": page.size,
                "sha256": hashlib.sha256(content).hexdigest(), "bytes": len(content),
                "max_channel_mean_error": round(error, 3),
            })
        cursor += rows
    assert cursor == expected.height
    return results


def pixel_signature(data):
    from PIL import Image

    with Image.open(BytesIO(data)) as image, image.convert("RGB") as rgb:
        return {"size": list(rgb.size), "rgb_sha256": hashlib.sha256(rgb.tobytes()).hexdigest()}


def pixels(image):
    return [image.mode, image.size, hashlib.sha256(image.tobytes()).hexdigest()]


def consume_pixels(image):
    with image:
        return pixels(image)


def observe_images(root, worker, flags, *, name="loader"):
    """Run each renderer in its own interpreter and compare all observation keys."""
    import sys

    from contracts.cli import observe_child

    runs = {}
    for side, exe in (("native", sys.executable), (name, worker.resolve())):
        runs[side] = observe_child(
            exe,
            "--child",
            side,
            *flags,
            output=root / (side + ".json"),
            cwd=root / side,
            timeout=90,
        )
    expected, actual = runs["native"]["observations"], runs[name]["observations"]
    runs["differences"] = sorted(
        key
        for key in expected.keys() | actual.keys()
        if key not in expected or key not in actual or expected[key] != actual[key]
    )
    return runs


def glyph_masks(region):
    # Isolate consecutive occupied columns; different FreeType builds may
    # place otherwise identical glyphs a few pixels apart along a line.
    columns = range(region.width)
    for occupied, group in groupby(
        columns,
        lambda x: region.crop((x, 0, x + 1, region.height)).getbbox() is not None,
    ):
        positions = list(group)
        if occupied:
            left, right = positions[0], positions[-1] + 1
            yield left, region.crop((left, 0, right, region.height)).convert("L")


def compare_glyphs(left, right, expected_count):
    from PIL import Image, ImageChops, ImageFilter

    a, b = list(glyph_masks(left)), list(glyph_masks(right))
    assert len(a) == len(b) == expected_count
    scores = []
    for (x, original), (y, stored) in zip(a, b):
        assert abs(x - y) <= 3 and abs(original.width - stored.width) <= 1
        size = (max(original.width, stored.width) + 4, original.height)
        first = Image.new("L", size)
        first.paste(original, (2, 0))
        best = 0.0
        for shift in (-1, 0, 1):
            other = Image.new("L", size)
            other.paste(stored, (2 + shift, 0))
            if (
                ImageChops.subtract(first, other.filter(ImageFilter.MaxFilter(3))).getbbox()
                or ImageChops.subtract(other, first.filter(ImageFilter.MaxFilter(3))).getbbox()
            ):
                continue
            intersection = ImageChops.darker(first, other).histogram()[255]
            union = ImageChops.lighter(first, other).histogram()[255]
            best = max(best, intersection / union)
        assert best >= 0.95, ("different glyph", len(scores), best)
        scores.append(best)
    return min(scores)


def compare_pixels(native, delivered):
    from PIL import Image, ImageChops

    # Run with the profile's pinned Pillow build. The original renderer fixes
    # these cell positions before the owner projection resizes the entire image.
    with Image.open(native) as source, Image.open(delivered) as output:
        assert source.format == output.format == "PNG" and source.size == (1500, 3460)
        scale = ((128 * 1024 * 1024 // 36) / (source.width * source.height)) ** 0.5
        assert output.size == tuple(int(n * scale) for n in source.size)
        projected = source.convert("RGB").resize(output.size, Image.Resampling.LANCZOS)
        diff = ImageChops.difference(projected, output.convert("RGB"))
        x, y = output.width / source.width, output.height / source.height
        portraits = [
            (64 + c * 150, 620 + i * 190, 178 + c * 150, 750 + i * 190)
            for i in range(14)
            for c in range(4)
        ]
        statistics = [(718, 638 + i * 190, 1410, 740 + i * 190) for i in range(14)]
        for a, b, c, d in portraits + statistics:
            assert diff.crop((round(a * x), round(b * y), round(c * x), round(d * y))).getbbox() is None
        print(
            json.dumps(
                {
                    "portraits": len(portraits),
                    "statistics_rows": len(statistics),
                    "size": output.size,
                    "whole_image_equal": diff.getbbox() is None,
                }
            )
        )


def observe_pixels(compact):
    """Keep native text and attachment observations and include exact rendered pixels."""
    from base64 import b64decode

    def observe(kind, data):
        part = compact(kind, data)
        if kind == "image":
            part["pixels"] = pixel_signature(b64decode(data.removeprefix("base64://"), validate=True))
        return part

    return observe


async def capture_private_images(services, context, document, images):
    from yomihime_game_link_sdk import CacheVisibility

    if document is None:
        return
    for block in document.ordered_blocks:
        if block.kind == "image":
            assert block.visibility.value == "private"
            scope = await services.scopes.bind(context)
            data = await scope.resources.read(block.asset_id, visibility=CacheVisibility.USER)
            images[block.asset_id] = pixel_signature(data)
