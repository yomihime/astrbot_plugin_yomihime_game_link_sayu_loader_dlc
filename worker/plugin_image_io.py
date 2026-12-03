"""In-memory image references from GsCore 0.12.2, bounded for a private worker.

The original functions are from gsuid_core/utils/image/image_io.py, commit
96cd7353be3100ff982bccc33e554961837c778e (GPL-3.0, licenses/gsuid_core-COPYING.txt).
"""

import base64
import binascii
from io import BytesIO

from PIL import Image

from port_errors import Unsupported

_MAX_FRAMES = 256


def sniff_image_mime(data: bytes, *, allow_svg: bool = False) -> str | None:
    """按文件头魔数推断图片 MIME；非图片返回 None。"""
    if not data or len(data) < 3:
        return None
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if len(data) >= 6 and data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:2] == b"BM":
        return "image/bmp"
    if allow_svg:
        head = data[:200].lstrip().lower()
        if head.startswith(b"<svg") or b"<svg" in data[:500].lower():
            return "image/svg+xml"
    return None


def guess_image_mime_from_name(name_or_url: str, default: str = "image/jpeg") -> str:
    """按路径或 URL 扩展名推断图片 MIME。"""
    low = name_or_url.lower().split("?", 1)[0].split("#", 1)[0]
    if low.endswith((".png", ".apng")):
        return "image/png"
    if low.endswith(".gif"):
        return "image/gif"
    if low.endswith(".webp"):
        return "image/webp"
    if low.endswith(".bmp"):
        return "image/bmp"
    if low.endswith((".jpg", ".jpeg")):
        return "image/jpeg"
    return default


def unwrap_image_url(raw: str) -> str:
    """剥离早柚协议 link:// 前缀，保留内部 http(s) 或原始字符串。"""
    trimmed = raw.strip()
    if trimmed.startswith("link://"):
        return trimmed[7:].strip()
    return trimmed


class _EncodedImage(BytesIO):
    def write(self, data):
        from sayu_compat import MAX_INPUT_IMAGE_BYTES

        if self.tell() + len(data) > MAX_INPUT_IMAGE_BYTES:
            raise Unsupported("encoded image exceeds the worker byte limit")
        return super().write(data)


def _check_frames(img):
    from sayu_compat import MAX_INPUT_PIXELS

    total = 0
    try:
        for frame in range(_MAX_FRAMES + 1):
            try:
                img.seek(frame)
            except EOFError:
                return frame
            total += img.width * img.height
            if frame == _MAX_FRAMES or total > MAX_INPUT_PIXELS:
                raise Unsupported("image frames exceed the worker pixel or frame limit")
    finally:
        img.seek(0)


def encode_pil_image(img: Image.Image) -> tuple[bytes, str]:
    """将 PIL Image 编码为带文件头的图片字节（保留多帧 GIF/WebP/APNG 动画）。"""
    buf = _EncodedImage()
    if _check_frames(img) > 1:
        fmt = img.format if img.format in ("GIF", "WEBP", "PNG") else "PNG"
        img.seek(0)
        img.save(buf, format=fmt, save_all=True)
        img.seek(0)
        mime_map = {"GIF": "image/gif", "WEBP": "image/webp", "PNG": "image/png"}
        return buf.getvalue(), mime_map[fmt]
    has_alpha = img.mode in ("RGBA", "LA") or (
        img.mode == "P" and "transparency" in img.info
    )
    if has_alpha or img.format != "JPEG":
        out = (
            img if img.mode in ("RGB", "RGBA", "L", "LA", "P") else img.convert("RGBA")
        )
        out.save(buf, format="PNG")
        return buf.getvalue(), "image/png"
    rgb = img if img.mode == "RGB" else img.convert("RGB")
    rgb.save(buf, format="JPEG", quality=92)
    return buf.getvalue(), "image/jpeg"


def decode_data_or_base64_uri(raw: str) -> tuple[bytes | None, str | None]:
    """解析 data:image/… 或 base64:// 为字节；非内联 URI 返回 (None, None)。"""
    from sayu_compat import MAX_INPUT_IMAGE_BYTES

    # Bound the input before slicing/decoding. Reserve room for a short MIME header.
    if isinstance(raw, str) and len(raw) > 4 * ((MAX_INPUT_IMAGE_BYTES + 2) // 3) + 256:
        raise Unsupported("inline reference exceeds the worker byte limit")
    trimmed = raw.strip()
    if trimmed.startswith("base64://"):
        b64 = trimmed[9:].strip()
        if not b64:
            return None, "❌ base64:// 载荷为空"
        try:
            return _decode(b64, MAX_INPUT_IMAGE_BYTES), None
        except Unsupported:
            raise
        except (binascii.Error, ValueError) as e:
            return None, f"❌ base64:// 解码失败: {e}"
    if trimmed.startswith("data:image/"):
        if "," not in trimmed:
            return None, "❌ data:image URI 缺少 payload（无逗号分隔）"
        header, b64 = trimmed.split(",", 1)
        if ";base64" not in header.lower() and not b64:
            return None, "❌ data:image URI 为空"
        try:
            return _decode(b64.strip(), MAX_INPUT_IMAGE_BYTES), None
        except Unsupported:
            raise
        except (binascii.Error, ValueError) as e:
            return None, f"❌ data:image base64 解码失败: {e}"
    return None, None


def _decode(payload, byte_limit):
    data = base64.b64decode(payload, validate=False)
    if len(data) > byte_limit:
        raise Unsupported("decoded image exceeds the worker byte limit")
    return data


def bytes_from_inline_image_ref(url_or_ref: str) -> bytes | None:
    """从 DataURI 或 base64:// 提取图片字节；远程 URL 返回 None。"""
    data, err = decode_data_or_base64_uri(url_or_ref)
    if err is not None or not data:
        return None
    return data


def install_image_io(package):
    module = package("gsuid_core.utils.image.image_io")
    for helper in (
        sniff_image_mime,
        guess_image_mime_from_name,
        unwrap_image_url,
        encode_pil_image,
        decode_data_or_base64_uri,
        bytes_from_inline_image_ref,
    ):
        setattr(module, helper.__name__, helper)
