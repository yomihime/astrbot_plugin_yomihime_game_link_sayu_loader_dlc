"""Message construction and bounded media conversion for plugin callbacks."""

import asyncio
import base64
import binascii
from io import BytesIO
from os import PathLike
from os.path import abspath
from pathlib import Path, PureWindowsPath
import sys
from typing import Any, Dict, List, Literal, Optional, Tuple, Union

from PIL import Image

from plugin_adapter_log import log_segment
from plugin_data_store import storage_lifetime
from plugin_messages import Button, ButtonList, Message
from target_transport import UnsupportedMessage, file_payload


_Buttons = Optional[Union[List[Button], List[List[Button]]]]


class _Segments:
    def __add__(self, other):
        return [self, other]

    @staticmethod
    def text(content: str) -> Message:
        return Message("text", content)

    @staticmethod
    def buttons(buttons: _Buttons = None) -> Message:
        import msgspec

        return Message("buttons", msgspec.to_builtins(process_buttons(buttons)))

    @staticmethod
    def template_buttons(template_id: str) -> Message:
        return Message("template_buttons", template_id)

    @staticmethod
    def markdown(content: str, buttons: _Buttons = None) -> List[Message]:
        parts = [Message("markdown", content)]
        if buttons:
            parts.append(MessageSegment.buttons(buttons))
        return parts

    @staticmethod
    def template_markdown(
        template_id: str, para: Dict[str, str], buttons: _Buttons = None
    ) -> List[Message]:
        parts = [
            Message("template_markdown", {"template_id": template_id, "para": para})
        ]
        if buttons:
            parts.append(MessageSegment.buttons(buttons))
        return parts

    @staticmethod
    def card(content: Dict[str, Any], card_type: str = "tuwen") -> List[Message]:
        return [Message("card", {"type": card_type, "content": content})]

    @staticmethod
    def image_size(size: Tuple[int, int]) -> Message:
        return Message("image_size", size)

    @staticmethod
    def at(user: str) -> Message:
        return Message("at", user)

    @staticmethod
    def log(
        type: Literal["INFO", "WARNING", "ERROR", "SUCCESS"], content: str
    ) -> Message:
        return log_segment(type, content)


def _media_factory(check, read, segment=None):
    class MessageSegment(_Segments):
        @staticmethod
        def image(img: Union[str, Image.Image, bytes, Path]) -> Message:
            check()
            settings = segment or sys.modules.get("gsuid_core.segment")
            if isinstance(img, Image.Image):
                data = _encode_image(img, rgb=True, quality=settings.pic_quality, subsampling=0)
            elif isinstance(img, str) and img.startswith("http"):
                return Message("image", "link://" + img)
            elif isinstance(img, str) and img.startswith("file://"):
                return Message("image", img)
            elif isinstance(img, str) and img.startswith("base64://"):
                if not getattr(settings, "IS_UPLOAD", False):
                    return Message("image", img)
                data = _decode_inline(img)
            else:
                data = _media_bytes(img, read)
            return Message("image", "base64://" + base64.b64encode(data).decode("ascii"))

        @staticmethod
        def node(content_list: Union[List[Message], List[str], List[bytes]]) -> Message:
            items = []
            for part in content_list:
                if isinstance(part, Message):
                    items.append(part)
                elif isinstance(part, str) and part.startswith(("base64://", "file://")):
                    items.append(Message("image", part))
                elif (
                    isinstance(part, bytes)
                    or isinstance(part, str)
                    and part.startswith("http")
                ):
                    items.append(MessageSegment.image(part))
                elif not isinstance(part, (bytearray, memoryview)):
                    items.append(MessageSegment.text(part))
            return Message("node", items)

        @staticmethod
        def file(content: Union[Path, str, bytes], file_name: str) -> Message:
            check()
            if isinstance(content, str) and content.startswith("http"):
                return Message("file", f"{file_name}|link://{content}")
            return Message("file", file_payload(_media_bytes(content, read), file_name))

        @staticmethod
        def record(content: Union[str, bytes, Path]) -> Message:
            check()
            return Message("record", _media_uri(content, read))

        @staticmethod
        def video(content: Union[str, bytes, Path]) -> Message:
            check()
            return Message("video", _media_uri(content, read))

    MessageSegment.__qualname__ = "MessageSegment"
    return MessageSegment


# Internal callers can construct in-memory messages before installation.
MessageSegment = _media_factory(lambda: None, None)


def install_media_paths(segment, source, data_root):
    check = storage_lifetime()
    roots = (source, data_root)

    def read(value):
        check()
        return _read_media(value, roots, check)

    segment._check_media = check
    segment._read_media = read
    segment.MessageSegment = _media_factory(check, read, segment)


def process_buttons(buttons: ButtonList) -> ButtonList:
    if not buttons:
        return buttons

    def prepare(button):
        if button.prefix and button._edited is False:
            button.data = button.prefix + button.data
            button._edited = True
        return button

    first = buttons[0]
    if isinstance(first, list) and (not first or isinstance(first[0], Button)):
        return [[prepare(item) for item in row] for row in buttons]
    return [prepare(item) for item in buttons]


def _decode_inline(value, *, validate=False):
    from sayu_compat import MAX_INPUT_IMAGE_BYTES

    if len(value) - 9 > ((MAX_INPUT_IMAGE_BYTES + 2) // 3) * 4:
        raise UnsupportedMessage("image exceeds response limit")
    raw = base64.b64decode(value[9:], validate=validate)
    if len(raw) > MAX_INPUT_IMAGE_BYTES:
        raise UnsupportedMessage("image exceeds response limit")
    return raw


def _read_media(value, roots, check):
    from sayu_compat import MAX_INPUT_IMAGE_BYTES

    if PureWindowsPath(value).drive.startswith("\\\\"):
        raise UnsupportedMessage("network media paths are unavailable")
    path = Path(abspath(value))
    if (
        not any(root and path.is_relative_to(root) for root in roots)
        or path.resolve() != path
        or (path.exists() and (not path.is_file() or path.stat().st_nlink != 1))
    ):
        raise UnsupportedMessage("media path outside plugin directories")
    check()
    with path.open("rb") as stream:
        check()
        data = stream.read(MAX_INPUT_IMAGE_BYTES + 1)
    check()
    return data


def _image_bytes(value, *, animated=False):
    from sayu_compat import MAX_INPUT_IMAGE_BYTES

    if isinstance(value, str) and value.startswith("base64://"):
        try:
            value = _decode_inline(value, validate=True)
        except UnsupportedMessage:
            raise
        except (ValueError, binascii.Error) as exc:
            raise UnsupportedMessage("invalid encoded image") from exc
    if isinstance(value, PathLike):
        read = getattr(sys.modules.get("gsuid_core.segment"), "_read_media", None)
        if read is None:
            raise UnsupportedMessage("media path outside plugin directories")
        value = read(value)
    if not isinstance(value, bytes):
        if not isinstance(value, Image.Image):
            raise UnsupportedMessage("unsupported image source")
        value = _encode_image(value)
    if not 0 < len(value) <= MAX_INPUT_IMAGE_BYTES:
        raise UnsupportedMessage("invalid image size")
    if animated is True and (
        value.startswith((b"GIF87a", b"GIF89a"))
        or (value.startswith(b"RIFF") and value[8:12] == b"WEBP")
    ):
        return value
    if not value.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n")):
        raise UnsupportedMessage("expected an encoded PNG or JPEG")
    return value


def _encode_image(image, *, rgb=False, **options):
    from sayu_compat import MAX_INPUT_PIXELS

    if not 0 < image.width * image.height <= MAX_INPUT_PIXELS:
        raise UnsupportedMessage("invalid image dimensions")
    stream = BytesIO()
    if rgb:
        with image.convert("RGB") as converted:
            converted.save(stream, format="PNG", **options)
    else:
        image.save(stream, format="PNG", **options)
    return stream.getvalue()


def _media_bytes(value, read=None):
    from sayu_compat import MAX_INPUT_IMAGE_BYTES

    if isinstance(value, (str, PathLike)):
        if read is None:
            raise UnsupportedMessage("media path outside plugin directories")
        value = read(value)
    if not isinstance(value, (bytes, bytearray, memoryview)):
        raise UnsupportedMessage("unsupported media payload")
    length = value.nbytes if isinstance(value, memoryview) else len(value)
    if length > MAX_INPUT_IMAGE_BYTES:
        raise UnsupportedMessage("unsupported media payload")
    return bytes(value)


def _media_uri(value, read):
    if isinstance(value, str) and value.startswith(("base64://", "file://")):
        return value
    return "base64://" + base64.b64encode(_media_bytes(value, read)).decode("ascii")


def _convert(img, is_base64, read, module):
    from sayu_compat import MAX_INPUT_PIXELS

    if not isinstance(img, Image.Image):
        return "base64://" + base64.b64encode(_media_bytes(img, read)).decode("ascii")
    if not 0 < img.width * img.height <= MAX_INPUT_PIXELS:
        raise UnsupportedMessage("invalid image dimensions")
    stream = BytesIO()
    if img.format == "GIF":
        img.save(stream, format="GIF")
    else:
        with img.convert("RGB") as rgb:
            rgb.save(stream, format="JPEG", quality=module.pic_quality)
    data = _media_bytes(stream.getvalue())
    return "base64://" + base64.b64encode(data).decode("ascii") if is_base64 else data


def convert_img_sync(img, is_base64=False):
    return _convert(img, is_base64, None, sys.modules.get("gsuid_core.utils.image.convert"))


async def convert_img(img, is_base64=False):
    return await asyncio.to_thread(convert_img_sync, img, is_base64)


def install_conversions(module, segment):
    from plugin_text_image import render_text

    check, read = segment._check_media, segment._read_media

    def convert_img_sync(
        img: Union[Image.Image, str, Path, bytes], is_base64: bool = False,
    ) -> Union[bytes, str]:
        check()
        value = _convert(img, is_base64, read, module)
        check()
        return value

    async def convert_img(
        img: Union[Image.Image, str, Path, bytes], is_base64: bool = False,
    ) -> Union[bytes, str]:
        check()
        value = await asyncio.to_thread(module.convert_img_sync, img, is_base64)
        check()
        return value

    def _text2pic_sync(text: str, max_size: int = 800, font_size: int = 24) -> bytes:
        check()
        image = render_text(text, max_size, font_size)
        return module.convert_img_sync(image, is_base64=False)

    async def text2pic(text: str, max_size: int = 800, font_size: int = 24) -> bytes:
        check()
        value = await asyncio.to_thread(module._text2pic_sync, text, max_size, font_size)
        check()
        return value

    module.convert_img_sync = convert_img_sync
    module.convert_img = convert_img
    module._text2pic_sync = _text2pic_sync
    module.text2pic = text2pic


def worker_font(source, package_name, size):
    """Load a CJK face available to this isolated renderer."""
    from PIL import ImageFont

    repository = Path(source) / package_name
    candidates = [
        *sorted((repository / package_name / "utils" / "fonts").glob("*origin.ttf")),
        *sorted((repository / "utils" / "fonts").glob("*origin.ttf")),
        "msyh.ttc",
        "NotoSansCJK-Regular.ttc",
    ]
    for face in candidates:
        try:
            return ImageFont.truetype(str(face), size)
        except OSError:
            continue
    raise UnsupportedMessage("no CJK font available")
