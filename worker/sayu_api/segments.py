"""Message construction and bounded media conversion for plugin callbacks."""

import base64
import binascii
from io import BytesIO
from os import PathLike
from pathlib import Path

from plugin_adapter_log import log_segment
from plugin_messages import Button, Message
from target_transport import UnsupportedMessage, file_payload


_data_root = None
_source = None


def configure_paths(source, data_root):
    global _source, _data_root
    _source, _data_root = source, data_root


class MessageSegment:
    def __add__(self, other):
        return [self, other]

    @staticmethod
    def text(content):
        return Message("text", content)

    @staticmethod
    def image(img):
        from PIL import Image

        if isinstance(img, Image.Image):
            from gsuid_core.segment import pic_quality

            with img.convert("RGB") as rgb:
                data = _encode_image(rgb, quality=pic_quality, subsampling=0)
        elif isinstance(img, str) and img.startswith("http"):
            return Message("image", "link://" + img)
        elif isinstance(img, str) and img.startswith(("file://", "base64://")):
            return Message("image", img)
        else:
            data = _media_bytes(img)
        return Message("image", "base64://" + base64.b64encode(data).decode("ascii"))

    @staticmethod
    def node(content_list):
        items = []
        for part in content_list:
            if isinstance(part, Message):
                items.append(part)
            elif isinstance(part, bytes) or (
                isinstance(part, str)
                and part.startswith(("http", "base64://", "file://"))
            ):
                items.append(MessageSegment.image(part))
            elif not isinstance(part, (bytearray, memoryview)):
                items.append(MessageSegment.text(part))
        return Message("node", items)

    @staticmethod
    def file(content, file_name):
        if isinstance(content, str) and content.startswith("http"):
            return Message("file", f"{file_name}|link://{content}")
        return Message("file", file_payload(_media_bytes(content), file_name))

    @staticmethod
    def buttons(buttons=None):
        import msgspec

        return Message("buttons", msgspec.to_builtins(process_buttons(buttons)))

    @staticmethod
    def template_buttons(template_id):
        return Message("template_buttons", template_id)

    @staticmethod
    def markdown(content, buttons=None):
        parts = [Message("markdown", content)]
        if buttons:
            parts.append(MessageSegment.buttons(buttons))
        return parts

    @staticmethod
    def template_markdown(template_id, para, buttons=None):
        parts = [
            Message("template_markdown", {"template_id": template_id, "para": para})
        ]
        if buttons:
            parts.append(MessageSegment.buttons(buttons))
        return parts

    @staticmethod
    def card(content, card_type="tuwen"):
        return [Message("card", {"type": card_type, "content": content})]

    @staticmethod
    def image_size(size):
        return Message("image_size", size)

    @staticmethod
    def at(user):
        return Message("at", user)

    log = staticmethod(log_segment)

    @staticmethod
    def record(content):
        return Message("record", _media_uri(content))

    @staticmethod
    def video(content):
        return Message("video", _media_uri(content))


def process_buttons(buttons):
    if not buttons:
        return buttons

    def prepare(button):
        if button.prefix and not button._edited:
            button.data = button.prefix + button.data
            button._edited = True
        return button

    first = buttons[0]
    if isinstance(first, list) and (not first or isinstance(first[0], Button)):
        return [[prepare(item) for item in row] for row in buttons]
    return [prepare(item) for item in buttons]


def _image_bytes(value):
    from sayu_compat import MAX_INPUT_IMAGE_BYTES

    if isinstance(value, str) and value.startswith("base64://"):
        encoded = value[9:]
        if len(encoded) > ((MAX_INPUT_IMAGE_BYTES + 2) // 3) * 4:
            raise UnsupportedMessage("image exceeds response limit")
        try:
            value = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise UnsupportedMessage("invalid encoded image") from exc
    if isinstance(value, PathLike):
        path = Path(value).resolve()
        if not any(
            root and path.is_relative_to(root) for root in (_source, _data_root)
        ):
            raise UnsupportedMessage("image path outside plugin directories")
        with path.open("rb") as stream:
            value = stream.read(MAX_INPUT_IMAGE_BYTES + 1)
    if not isinstance(value, bytes):
        from PIL import Image

        if not isinstance(value, Image.Image):
            raise UnsupportedMessage("unsupported image source")
        value = _encode_image(value)
    if not 0 < len(value) <= MAX_INPUT_IMAGE_BYTES:
        raise UnsupportedMessage("invalid image size")
    if not value.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n")):
        raise UnsupportedMessage("expected an encoded PNG or JPEG")
    return value


def _encode_image(image, **options):
    from sayu_compat import MAX_INPUT_PIXELS

    if not 0 < image.width * image.height <= MAX_INPUT_PIXELS:
        raise UnsupportedMessage("invalid image dimensions")
    stream = BytesIO()
    image.save(stream, format="PNG", **options)
    return stream.getvalue()


def _media_bytes(value):
    from sayu_compat import MAX_INPUT_IMAGE_BYTES

    if isinstance(value, (str, PathLike)):
        path = Path(value).resolve()
        if not any(
            root and path.is_relative_to(root) for root in (_source, _data_root)
        ):
            raise UnsupportedMessage("media path outside plugin directories")
        with path.open("rb") as stream:
            value = stream.read(MAX_INPUT_IMAGE_BYTES + 1)
    if (
        not isinstance(value, (bytes, bytearray, memoryview))
        or len(value) > MAX_INPUT_IMAGE_BYTES
    ):
        raise UnsupportedMessage("unsupported media payload")
    return bytes(value)


def _media_uri(value):
    if isinstance(value, str) and value.startswith(("base64://", "file://")):
        return value
    return "base64://" + base64.b64encode(_media_bytes(value)).decode("ascii")


def convert_img_sync(img, is_base64=False):
    from PIL import Image
    from sayu_compat import MAX_INPUT_PIXELS

    if not isinstance(img, Image.Image):
        return "base64://" + base64.b64encode(_media_bytes(img)).decode("ascii")
    if not 0 < img.width * img.height <= MAX_INPUT_PIXELS:
        raise UnsupportedMessage("invalid image dimensions")
    stream = BytesIO()
    if img.format == "GIF":
        img.save(stream, format="GIF")
    else:
        from gsuid_core.utils.image.convert import pic_quality

        with img.convert("RGB") as rgb:
            rgb.save(stream, format="JPEG", quality=pic_quality)
    data = _media_bytes(stream.getvalue())
    return "base64://" + base64.b64encode(data).decode("ascii") if is_base64 else data


async def convert_img(img, is_base64=False):
    from gsuid_core.utils.image.convert import _convert_img_sync

    return await _convert_img_sync(img, is_base64)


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
