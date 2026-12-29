"""Local gsuid_core image helpers used by the three pinned plugin packages.

Pixel behavior follows GsCore 0.12.6 (167b37c9)
(GPL-3.0, see licenses/gsuid_core-COPYING.txt). The generation owns its
source and data roots. Remote reads require a host-supplied bounded transport.
"""

import asyncio
import math
import os
import pkgutil
import random
import sys
from io import BytesIO
from pathlib import Path
from typing import Optional, Tuple, Union

from PIL import Image, ImageDraw, ImageFilter, ImageFont

from port_errors import Unsupported
from plugin_image_io import install_image_io

_STRIP_PIXELS = 1024 * 1024


def _pixels(size):
    from sayu_compat import MAX_INPUT_PIXELS

    if size[0] * size[1] > MAX_INPUT_PIXELS:
        raise Unsupported("image dimensions exceed the worker limit")


def bind_drawing(module, check):
    """Keep the verified helpers and their bundled font lazy until first use."""
    def tint_image(input_image, color):
        check()
        _pixels(input_image.size)
        from plugin_help_native.image_helpers import tint_image as tint

        return tint(input_image, color)

    def draw_color_badge(
        text: str, color: Union[Tuple[int, int, int], str] = (252, 69, 69),
        font: Optional[ImageFont.FreeTypeFont] = None,
        font_color: Tuple[int, int, int] = (255, 255, 255),
    ):
        check()
        from plugin_help_native.image_helpers import draw_color_badge as badge

        if font is None:
            font = module.core_font(30)
        x1, y1, x2, y2 = font.getbbox(text)
        width, height = x2 - x1, y2 - y1
        _pixels((int(width + 2 * int(width * 0.3)), int(height + 2 * int(height * 0.5))))
        return badge(text, color, font, font_color)

    module.tint_image = tint_image
    module.draw_color_badge = draw_color_badge


def _decode(data):
    from sayu_compat import MAX_INPUT_IMAGE_BYTES

    if len(data) > MAX_INPUT_IMAGE_BYTES:
        raise Unsupported("image bytes exceed the worker limit")
    with Image.open(BytesIO(data)) as image:
        _pixels(image.size)
        return image.convert("RGBA")


def _asset(name):
    raw = pkgutil.get_data(__name__, "plugin_image_assets/" + name)
    if raw is None:
        raise Unsupported(f"missing native image asset: {name}")
    return Image.open(BytesIO(raw))


def get_status_icon(status):
    return _asset("yes.png" if status else "no.png")


def get_v4_footer():
    return _asset("footer.png")


def add_footer(img, w=0, footer=None):
    if footer is None:
        footer = get_v4_footer()
    width = w or img.width
    if width != footer.width:
        size = (width, int(footer.height * width / footer.width))
        _pixels(size)
        footer = footer.resize(size)
    position = (int((img.width - footer.width) / 2), img.height - footer.height - 10)
    img.paste(footer, position, footer)
    return img


def get_v4_bg(w, h, is_dark=False, is_blur=False):
    # The pinned default_bg directory contains one image. The crop enforces
    # the worker's input, canvas and intermediate resize budgets.
    with _asset("bg.jpg") as background:
        image = crop_center_img(background.convert("RGBA"), w, h)
    if is_blur:
        image = image.filter(ImageFilter.GaussianBlur(radius=20))
    if is_dark:
        layer = Image.new("RGBA", (w, h), (0, 0, 0, 180))
        image.paste(layer, (0, 0), layer)
    return image


def crop_center_img(img, based_w, based_h):
    from sayu_compat import MAX_INPUT_PIXELS

    return _crop_center_img(img, based_w, based_h, MAX_INPUT_PIXELS, MAX_INPUT_PIXELS)


def _crop_center_img(img, based_w, based_h, canvas_limit, resize_limit):
    _pixels(img.size)
    if based_w * based_h > canvas_limit:
        raise Unsupported("image dimensions exceed the canvas limit")
    # Native compares two *formatted strings*, then calculates both sizes
    # with the rounded source ratio. Numeric aspect comparison differs at 10:1.
    target_ratio = f"{based_w / based_h:.3f}"
    source_ratio = f"{img.width / img.height:.3f}"
    width = math.ceil(based_h * float(source_ratio))
    height = math.ceil(based_w / float(source_ratio))
    size = (width, based_h) if source_ratio > target_ratio else (based_w, height)
    left = (size[0] - based_w) / 2
    top = (size[1] - based_h) / 2
    box = (int(left), int(top), int(left + based_w), int(top + based_h))
    if size[0] * size[1] > resize_limit:
        return _crop_resampled_axes(img, size, box, resize_limit)
    with img.resize(size, Image.Resampling.LANCZOS) as resized:
        return resized.crop(box)


def _crop_resampled_axes(img, size, box, limit):
    left, top, right, bottom = box
    if (
        img.mode not in {"L", "LA", "RGB", "RGBA"}
        or max(*size, *img.size) > min(16384, limit)
        or not 0 <= left < right <= size[0]
        or not 0 <= top < bottom <= size[1]
    ):
        raise Unsupported("intermediate resize exceeds the canvas limit")
    # Pillow 13.0.0's ImagingResampleInner changes pass order when the height
    # shrinks by more than twice the change in width. The 8-bit intermediate
    # makes that ordering observable. Transposition keeps each sampling axis
    # whole without changing its original pixel coordinates.
    dy = img.height - size[1]
    vertical_first = dy > 0 and dy > 2 * (img.width - size[0])
    sw, sh = img.size
    dw, dh = size
    kept = right - left
    if vertical_first:
        sw, sh, dw, dh, kept = sh, sw, dh, dw, bottom - top
    # Lanczos uses up to 6 * max(1, input/output) + 1 taps per output
    # sample. Bound the combined axis work (including downsampling support),
    # even when both intermediate surfaces are processed one strip at a time.
    work = sh * max(sw, dw) + kept * max(sh, dh)
    if kept * sh > limit or work > 2 * limit:
        raise Unsupported("intermediate resize exceeds the canvas or sampling budget")
    if vertical_first:
        with img.transpose(Image.Transpose.TRANSPOSE) as swapped:
            swapped_box = (top, left, bottom, right)
            with _crop_horizontal_first(
                swapped, size[::-1], swapped_box, limit
            ) as result:
                return result.transpose(Image.Transpose.TRANSPOSE)
    return _crop_horizontal_first(img, size, box, limit)


def _crop_horizontal_first(img, size, box, limit):
    left, top, right, bottom = box
    width, height = right - left, bottom - top
    mode = {"RGBA": "RGBa", "LA": "La"}.get(img.mode, img.mode)
    strip_limit = min(limit, _STRIP_PIXELS)
    rows = max(1, strip_limit // max(img.width, size[0]))
    cols = max(1, strip_limit // max(img.height, size[1]))
    with Image.new(mode, (width, img.height)) as intermediate:
        for y in range(0, img.height, rows):
            end = min(y + rows, img.height)
            with img.crop((0, y, img.width, end)) as band:
                with band.convert(mode) as source:
                    with source.resize(
                        (size[0], end - y), Image.Resampling.LANCZOS
                    ) as scaled:
                        with scaled.crop((left, 0, right, end - y)) as visible:
                            intermediate.paste(visible, (0, y))
        output = Image.new(img.mode, (width, height))
        for x in range(0, width, cols):
            end = min(x + cols, width)
            with intermediate.crop((x, 0, end, img.height)) as band:
                with band.resize(
                    (end - x, size[1]), Image.Resampling.LANCZOS
                ) as scaled:
                    with scaled.crop((0, top, end - x, bottom)) as visible:
                        with visible.convert(img.mode) as pixels:
                            output.paste(pixels, (x, 0))
        return output


def _background_color(image, is_light):
    with image.quantize(colors=8, method=Image.Quantize.FASTOCTREE) as quantized:
        palette = quantized.getpalette()
    colors = (tuple(palette[i : i + 3]) for i in range(0, 24, 3))
    target = 195 if is_light else 120
    return min(colors, key=lambda c: abs(c[0] * 0.3 + c[1] * 0.6 + c[2] * 0.1 - target))


def easy_alpha_composite(im, im_paste, pos=(0, 0), direction="lt"):
    _pixels(im.size)
    _pixels(im_paste.size)
    x, y = pos
    w, h = im_paste.size
    if "d" in direction:
        y -= h
    if "r" in direction:
        x -= w
    if "c" in direction:
        x -= w // 2
        y -= h // 2
    layer = Image.new("RGBA", im.size)
    layer.paste(im_paste, (x, y, x + w, y + h), im_paste)
    return Image.alpha_composite(im, layer)


def draw_text_by_line(
    img, pos, text, font, fill, max_length, center=False, line_space=None
):
    def measure(value):
        if hasattr(font, "getsize"):
            return font.getsize(value)
        left, top, right, bottom = font.getbbox(value)
        return right - left, bottom - top

    x, y = pos
    unit_width, height = measure("X")
    step = math.ceil(height * 1.3 if line_space is None else height + line_space)
    draw = ImageDraw.Draw(img)
    row = ""
    length = 0
    for char in text:
        width = measure(char)[0] if hasattr(font, "getsize") else unit_width
        row += char
        if length + width * 2 <= max_length:
            length += width
            continue
        if center:
            # On Pillow >= 10 the original centers a wrapped row by its last glyph.
            span = measure(row if hasattr(font, "getsize") else char)[0]
            x = math.ceil((img.width - span) / 2)
        draw.text((x, y), row, font=font, fill=fill)
        row, length = "", 0
        y += step
    if row:
        if center:
            x = math.ceil((img.width - measure(row)[0]) / 2)
        draw.text((x, y), row, font=font, fill=fill)
    return y


class CustomizeImage:
    def __init__(self, bg_path):
        self.bg_path = bg_path

    @staticmethod
    def get_dominant_color(pil_img):
        _pixels(pil_img.size)
        return (
            pil_img.convert("RGBA")
            .resize((1, 1), Image.Resampling.NEAREST)
            .getpixel((0, 0))
        )

    @staticmethod
    def get_bg_color(edit_bg, is_light=False):
        _pixels(edit_bg.size)
        return _background_color(edit_bg, is_light)

    @staticmethod
    def get_text_color(bg_color):
        delta = -125 if max(*bg_color) > 130 else 125
        return tuple(math.floor(min(value + delta, 255)) for value in bg_color[:3])

    @staticmethod
    def _detail(color, offset):
        delta = -140 if max(*color) > 115 else 140
        return tuple(
            math.floor(v + offset if v + delta <= 255 else 255) for v in color[:3]
        )

    @staticmethod
    def get_char_color(bg_color):
        return CustomizeImage._detail(bg_color, 5)

    @staticmethod
    def get_char_high_color(bg_color):
        return CustomizeImage._detail(bg_color, 20)

    @staticmethod
    def get_bg_detail_color(bg_color):
        return CustomizeImage._detail(bg_color, -20)

    @staticmethod
    def get_highlight_color(color):
        adjusted = [v - 127 if v > 127 else 127 for v in color[:3]]
        # Ties in the native red, green, blue iteration keep the last channel.
        channel = max(range(3), key=lambda i: (adjusted[i], i))
        adjusted[channel] = color[channel]
        return tuple(adjusted)


def _draw_pic_with_ring_sync(pic, size, bg_color, is_ring):
    _pixels((size, size))
    result = Image.new("RGBA", (size, size))
    face = crop_center_img(pic, size, size).convert("RGBA")
    if bg_color:
        background = Image.new("RGBA", (size, size), bg_color)
        background.paste(face, (0, 0), face)
        face = background
    result.paste(face, (0, 0), _asset("mask.png").resize(result.size))
    if is_ring:
        ring = _asset("ring.png").resize(result.size)
        result.paste(ring, (0, 0), ring)
    return result


def install_image_tools(package, source_root, data_root, *, fetch=None):
    """Install the native import name and bind this generation's local/remote reads."""
    from gsuid_core.utils.image.utils import sget
    from gsuid_core.data_store import get_res_path
    from plugin_data_store import storage_lifetime
    from plugin_help import core_font

    roots = tuple(Path(p).resolve() for p in (source_root, data_root) if p is not None)
    live = storage_lifetime()
    install_image_io(package)
    module = package("gsuid_core.utils.image.image_tools")
    module.sget = sget
    module.core_font = core_font
    module.ImageInput = str | Path | bytes | BytesIO | Image.Image

    def check():
        live()
        if sys.modules.get(module.__name__) is not module:
            raise Unsupported("image tools were replaced")

    async def offload(func, *args):
        check()
        result = await asyncio.to_thread(func, *args)
        check()
        return result

    def _inside(path):
        check()
        resolved = Path(os.path.abspath(path))
        if (not any(resolved.is_relative_to(root) for root in roots)
                or resolved.resolve() != resolved
                or (resolved.is_file() and resolved.stat().st_nlink != 1)):
            raise Unsupported("image path outside plugin directories")
        return resolved

    def _local_image(path):
        from sayu_compat import MAX_INPUT_IMAGE_BYTES

        with _inside(path).open("rb") as stream:
            return _decode(stream.read(MAX_INPUT_IMAGE_BYTES + 1))

    def _response(url):
        from sayu_compat import MAX_INPUT_IMAGE_BYTES

        check()
        if fetch is None:
            raise Unsupported("remote image requires a permitted HTTP transport")
        status, content = fetch(url)
        check()
        if not isinstance(status, int) or not isinstance(content, bytes):
            raise TypeError("invalid image transport response")
        if len(content) > MAX_INPUT_IMAGE_BYTES:
            raise Unsupported("image bytes exceed the worker limit")
        return status, content

    class ProfileImage(CustomizeImage):
        def get_image(self, image, based_w, based_h):
            check()
            if isinstance(image, Image.Image):
                source = image
            elif image:
                _, raw = _response(image)
                source = _decode(raw)
            else:
                choices = list(_inside(self.bg_path).iterdir())
                source = (
                    _local_image(random.choice(choices))
                    if choices
                    else _asset("bg.jpg").convert("RGBA")
                )
            return crop_center_img(source, based_w, based_h)

    ProfileImage.__name__ = ProfileImage.__qualname__ = "CustomizeImage"
    ProfileImage.__module__ = module.__name__
    module.CustomizeImage = ProfileImage

    def _decode_pic_sync(status, content, size):
        if size is not None:
            _pixels(size)
        if status != 200:
            return Image.new("RGBA", (960, 600) if size is None else size)
        image = _decode(content)
        return image if size is None else image.resize(size)

    async def get_pic(url, size=None):
        status, content = await offload(_response, url)
        return await offload(_decode_pic_sync, status, content, size)

    async def _avatar(url):
        import httpx2

        check()
        try:
            response = await sget(url, use_cache=True)
            return await offload(_decode, response.content)
        except (httpx2.HTTPError, OSError, TimeoutError):
            check()
            return None

    async def get_qq_avatar(qid=None, avatar_url=None):
        if qid:
            avatar_url = f"http://q1.qlogo.cn/g?b=qq&nk={qid}&s=640"
        elif avatar_url is None:
            avatar_url = "https://q1.qlogo.cn/g?b=qq&nk=3399214199&s=640"
        return await _avatar(avatar_url)

    async def get_qqgroup_avatar(bot_id=None, qid=None, avatar_url=None):
        if not bot_id or not qid:
            return None
        return await _avatar(f"https://q.qlogo.cn/qqapp/{bot_id}/{qid}/100")

    def _pick_avatar(path):
        choices = list(_inside(path).iterdir())
        return _local_image(random.choice(choices)) if choices else None

    def _default_avatar():
        with _asset("icon.jpg") as icon:
            return icon.convert("RGBA")

    async def get_event_avatar(ev, avatar_path=None):
        check()
        image = None
        if ev.bot_id == "onebot" and ev.at:
            image = await get_qq_avatar(ev.at)
        if image is None and "avatar" in ev.sender and ev.sender["avatar"]:
            url = ev.sender["avatar"]
            if url.startswith(("http", "https")):
                image = await _avatar(url)
        if image is None and ev.bot_id == "onebot" and not ev.sender:
            image = await get_qq_avatar(ev.user_id)
        elif image is None and ev.bot_id == "qqgroup":
            image = await get_qqgroup_avatar(ev.bot_self_id, ev.user_id)
        if image is None and avatar_path:
            image = await offload(_pick_avatar, avatar_path)
        return await offload(_default_avatar) if image is None else image

    async def draw_pic_with_ring(
        pic: Image.Image, size: int, bg_color: Optional[Tuple[int, int, int]] = None, is_ring: bool = True,
    ) -> Image.Image:
        return await offload(_draw_pic_with_ring_sync, pic, size, bg_color, is_ring)

    async def get_avatar_with_ring(
        ev, size=300, avatar_path=None, bg_color=None, is_ring=True
    ):
        image = await get_event_avatar(ev, avatar_path)
        return await draw_pic_with_ring(image, size, bg_color, is_ring)

    def get_color_bg_sync(
        based_w: int, based_h: int, bg_path: Optional[Path] = None,
        without_mask: bool = False, is_full: bool = False,
        color: Optional[Tuple[int, int, int]] = None, full_opacity: int = 200,
    ) -> Image.Image:
        check()
        if bg_path is None:
            bg_path = get_res_path(["GsCore", "bg"])
        custom = ProfileImage(bg_path)
        image = custom.get_image(None, based_w, based_h)
        if color is None:
            color = custom.get_bg_color(image)
        if is_full or not without_mask:
            size = (based_w, based_h)
            layer = Image.new("RGBA", size, color)
            mask = (
                Image.new("RGBA", size, (255, 255, 255, full_opacity))
                if is_full
                else _asset("bg_mask.png").resize(size)
            )
            image.paste(layer, (0, 0), mask)
        check()
        return image

    async def get_color_bg(
        based_w: int, based_h: int, bg_path: Optional[Path] = None,
        without_mask: bool = False, is_full: bool = False,
        color: Optional[Tuple[int, int, int]] = None, full_opacity: int = 200,
    ) -> Image.Image:
        return await offload(
            get_color_bg_sync, based_w, based_h, bg_path, without_mask, is_full, color, full_opacity,
        )

    for helper in (
        get_status_icon,
        get_v4_bg,
        get_v4_footer,
        add_footer,
        crop_center_img,
        easy_alpha_composite,
        draw_text_by_line,
        draw_pic_with_ring,
        get_color_bg,
        get_color_bg_sync,
        get_qq_avatar,
        get_qqgroup_avatar,
        get_event_avatar,
        get_avatar_with_ring,
        get_pic,
    ):
        setattr(module, helper.__name__, helper)
    return module
