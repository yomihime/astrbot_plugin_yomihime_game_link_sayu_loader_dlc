"""Translate the adapter media API without widening a delivery's data grant."""

import asyncio
import base64
import binascii
from hashlib import sha256
from importlib import import_module
from io import BytesIO
import mimetypes
from pathlib import Path
import re
import sys
from weakref import WeakSet

from PIL import Image

from plugin_image_io import _EncodedImage, encode_pil_image, decode_data_or_base64_uri, unwrap_image_url
from plugin_image_tools import _pixels, bind_drawing
from plugin_inbound import TrustedAdapterRoles, msg_process
from port_errors import Unsupported


class _MediaStore(dict):
    """Keep native eviction order and a single byte budget across partitions."""

    def __init__(self, partition):
        super().__init__()
        self.partition = partition
        self.owners = {}

    def __setitem__(self, key, item):
        self.owners[key] = self.partition()
        super().__setitem__(key, item)

    def check_write(self, key):
        owner = self.partition()
        if self.owners.get(key, owner) != owner:
            raise Unsupported("resource belongs to a different delivery")

    def pop(self, key, default=None):
        self.owners.pop(key, None)
        return super().pop(key, default)

    def __contains__(self, key):
        return super().__contains__(key) and self.owners[key] == self.partition()

    def get(self, key, default=None):
        return super().get(key, default) if key in self else default

    def visible_count(self):
        partition = self.partition()
        return sum(owner == partition for owner in self.owners.values())


def install_media(package, source, data, lifetime, history, *, upload_service=None):
    from plugin_uploads import bind_uploads
    from gsuid_core import handler
    from gsuid_core.config import core_config
    from gsuid_core.utils import image
    from gsuid_core.utils.image.utils import sget
    from sayu_compat import MAX_INPUT_IMAGE_BYTES

    uploads = bind_uploads(upload_service)
    scope = package("gsuid_core._media_scope")
    managers = WeakSet()
    root, resources = Path(source).resolve(), Path(data).resolve() / "resources"

    def check():
        if lifetime.retired or sys.modules.get(scope.__name__) is not scope:
            raise Unsupported("media generation has stopped")

    def partition():
        check()
        return history.partition(allow_unbound=True)

    async def run_io(operation, *args):
        owner = partition()
        result = await asyncio.to_thread(operation, *args)
        if partition() != owner:
            raise Unsupported("media delivery changed during I/O")
        return result

    def size(data):
        check()
        length = data.nbytes if isinstance(data, memoryview) else len(data)
        if length > MAX_INPUT_IMAGE_BYTES:
            raise Unsupported("image exceeds the worker byte limit")
        return data

    def check_image(data):
        if not data:
            return
        size(data)
        try:
            with Image.open(BytesIO(data)) as frame:
                _pixels(frame.size)
        except OSError:
            return  # The native encoder reports malformed images as False.

    def checked_path(path):
        path = Path(path).absolute()
        if (path.drive.startswith("\\\\") or ".." in path.parts
                or not (path.is_relative_to(root) or path.is_relative_to(resources))
                or path.resolve() != path or (path.is_file() and path.stat().st_nlink != 1)):
            raise Unsupported("media outside the plugin source or resources")
        return path

    def group_directory(gid=None):
        key = partition()
        if key is None or len(key) != 7 or key[3] != "group" or not key[4] or not key[1]:
            raise Unsupported("group media requires an active group delivery")
        if gid is not None and key[4] != gid:
            raise Unsupported("group media belongs to a different group")
        segment = sha256(repr(key).encode()).hexdigest()
        return resources / "ai_core" / "group_media" / segment

    def group_path(gid, rid):
        return checked_path(group_directory(gid) / f"{rid}.webp")

    async def has_group_image(gid, rid):
        path = group_directory(gid) / f"{rid}.webp"
        return await run_io(lambda: checked_path(path).is_file())

    scope.check = check
    scope.run_io = run_io
    scope.store = lambda: _MediaStore(partition)
    scope.size = size
    scope.group_path = group_path
    scope.has_group_image = has_group_image
    scope.count_groups = lambda: int(checked_path(group_directory()).is_dir())
    scope.check_image = check_image
    scope.track = managers.add
    for name in ("_image_codec", "_drawing", "resource_manager", "cooldown", "image.qrcode", "message"):
        sys.modules.pop("gsuid_core.utils." + name, None)
    vars(sys.modules["gsuid_core.utils"]).pop("message", None)
    image.__path__.append(str(Path(__file__).parent / "plugin_utils/image"))
    image.qrcode = import_module("gsuid_core.utils.image.qrcode")
    drawing = import_module("gsuid_core.utils._drawing")
    bind_drawing(image.image_tools, check)
    for name in ("easy_paste", "get_font_x", "shift_image_hue"):
        setattr(image.image_tools, name, getattr(drawing, name))
    codec = import_module("gsuid_core.utils._image_codec")
    for name in ("MAX_INLINE_IMAGE_BYTES", "MAX_INLINE_IMAGE_EDGE", "VISION_MIMES", "reencode_image",
                 "normalize_inline_image", "bytes_to_data_uri", "slice_large_image_for_vision",
                 "not_image_error_message", "provider_prefers_binary_image", "to_provider_image_content",
                 "image_bytes_to_provider_part", "adapt_messages_images_for_model"):
        setattr(image.image_io, name, getattr(codec, name))

    def decode_local_or_inline_image_bytes(source, *, allow_raw_base64=True):
        check()
        if isinstance(source, (bytes, bytearray, memoryview)):
            return bytes(size(source)), None
        if isinstance(source, BytesIO):
            return size(source.getvalue()), None
        if isinstance(source, Image.Image):
            return encode_pil_image(source)[0], None
        if isinstance(source, Path):
            try:
                with checked_path(source).open("rb") as stream:
                    return size(stream.read(MAX_INPUT_IMAGE_BYTES + 1)), None
            except OSError as exc:
                return None, f"❌ 本地图片读取失败: {exc}"
        raw = unwrap_image_url(source)
        if not raw:
            return None, "❌ 图片内容为空"
        if raw.startswith(("http://", "https://")):
            return None, None
        value, error = decode_data_or_base64_uri(raw)
        if value is not None or error is not None:
            return value, error
        if len(raw) <= 4096 and raw.lower().endswith(codec._LOCAL_IMAGE_EXTS) and checked_path(raw).is_file():
            return decode_local_or_inline_image_bytes(Path(raw))
        if allow_raw_base64:
            try:
                decoded = base64.b64decode(raw, validate=False)
            except (binascii.Error, ValueError) as exc:
                return None, f"❌ base64 解码失败: {exc}"
            if decoded:
                return size(decoded), None
        return None, "❌ 无法识别的图片格式"

    async def change_ev_image_to_bytes(img):
        check()
        single = isinstance(img, (str, bytes, Image.Image))
        items = [img] if single else [] if img is None else list(img)
        if not items:
            return None
        results = []
        for item in items:
            if isinstance(item, str):
                url = unwrap_image_url(item)
                if url.startswith(("http://", "https://")):
                    results.append(size((await sget(url)).content))
                    continue
            value, error = await asyncio.to_thread(
                decode_local_or_inline_image_bytes, item, allow_raw_base64=True
            )
            check()
            if value is None:
                raise ValueError(error or "无法解码图片对象")
            results.append(value)
        return results[0] if single else results

    def local_image(value):
        if isinstance(value, str) and len(value) > 4096:
            return None
        file = Path(value)
        if isinstance(value, str):
            # Bare base64 and prefixed payloads are not local paths. Never
            # stat arbitrary strings relative to the worker's current directory.
            if not file.suffix and re.fullmatch("[a-zA-Z0-9+/=]*", value):
                return None
            if (not file.anchor and ".." not in file.parts
                    and file.suffix.lower() not in codec._LOCAL_IMAGE_EXTS):
                return None
        file = checked_path(file)
        if not file.is_file():
            return None
        if file.suffix.lower() not in codec._LOCAL_IMAGE_EXTS:
            raise Unsupported("local media must be an image file")
        return file

    def image_to_base64(image):
        check()
        try:
            return encode_media(image)
        except (Unsupported, PermissionError):
            raise
        except (OSError, ValueError, TypeError):
            # The plugin API uses an empty string for a failed conversion
            # (closed streams, malformed base64 and unsupported PNG modes).
            return ""

    def encode_media(image):
        mime = "image/png"
        if isinstance(image, str) and image.startswith("data:image"):
            return image
        if isinstance(image, Image.Image):
            _pixels(image.size)
            buffer = _EncodedImage()
            if image.mode in ("RGBA", "P"):
                image = image.convert("RGB")
            image.save(buffer, format="PNG")
            data = size(buffer.getvalue())
        elif isinstance(image, (str, Path)) and (path := local_image(image)) is not None:
            mime = mimetypes.guess_type(path)[0] or mime
            with path.open("rb") as handle:
                data = size(handle.read(MAX_INPUT_IMAGE_BYTES + 1))
        else:
            if isinstance(image, str):
                if len(image) > 4 * ((MAX_INPUT_IMAGE_BYTES + 2) // 3) + 256:
                    raise Unsupported("image reference exceeds the worker byte limit")
                data = size(base64.b64decode(image.split(",", 1)[-1]))
            elif isinstance(image, (bytes, BytesIO)):
                data = size(image if isinstance(image, bytes) else image.getvalue())
            else:
                return ""
            try:
                with Image.open(BytesIO(data)) as bitmap:
                    if bitmap.format == "JPEG":
                        mime = "image/jpeg"
            except OSError:
                pass
        return "data:" + mime + ";base64," + base64.b64encode(data).decode("ascii")

    def normalize_image_to_url_or_data(image):
        check()
        if not image:
            return ""
        if isinstance(image, str):
            value = unwrap_image_url(image)
            if value.startswith(("http://", "https://", "data:image/")):
                return value
            if value.startswith("base64://"):
                value = value[9:]
            elif (file := local_image(value)) is not None:
                return image_to_base64(file)
            return "data:image/png;base64," + value
        return image_to_base64(image) if isinstance(image, (bytes, BytesIO, Image.Image, Path)) else str(image)

    codec.decode_local_or_inline_image_bytes = decode_local_or_inline_image_bytes
    image.image_tools.image_to_base64 = image_to_base64
    image.image_tools.normalize_image_to_url_or_data = normalize_image_to_url_or_data
    image.image_io.decode_local_or_inline_image_bytes = decode_local_or_inline_image_bytes
    image.image_tools.change_ev_image_to_bytes = change_ev_image_to_bytes
    rm = import_module("gsuid_core.utils.resource_manager").RM
    from gsuid_core.message_history import inbound, register_node_media
    from gsuid_core.models import Message, format_node_preview

    inbound.RM = rm

    class References:
        unregister = staticmethod(rm.unregister)

        @staticmethod
        def register(prefix, payload):
            return {"img": rm.register, "vid": rm.register_video, "aud": rm.register_audio}[prefix](payload)

        @staticmethod
        def node_ids(items, group_id):
            return register_node_media(items, group_id=group_id)

    async def process(msg):
        check()
        return msg_process(msg, References)

    async def get_user_pml(msg):
        check()
        roles = TrustedAdapterRoles(frozenset(core_config.get_config("masters")),
                                    frozenset(core_config.get_config("superusers")))
        return roles.effective(msg.user_id, msg.user_pm)

    def attach(event, *, inline_only=False):
        if inline_only and (
            event.node
            or any(
                not isinstance(part.data, str) or not part.data.startswith("base64://")
                for part in event.content
                if part.type in ("image", "record", "video")
            )
        ):
            raise Unsupported("command media requires inline image, audio or video data")
        # Adapter frames can be decoded before the delivery lease is entered.
        # Only import generated IDs, never accept a caller-selected cache key.
        for kind, prefix, ids in (("image", "img", event.image_id_list),
                                  ("record", "aud", event.audio_id_list),
                                  ("video", "vid", event.video_id_list)):
            values = (part.data for part in event.content if part.type == kind and part.data)
            for rid, value in zip(ids, values):
                if not re.fullmatch(prefix + "_[a-f0-9]{16}", rid):
                    raise Unsupported("invalid adapter resource reference")
                if dict.__contains__(rm._store, rid):
                    if not rm.has(rid) or rm.peek(rid) != value:
                        raise Unsupported("adapter resource identity mismatch")
                else:
                    rm._put(rid, value)
        if event.node:
            # First lookup of saved handles happens inside the actor's lease.
            # Never publish an adapter-selected key or rewrite a manual quote.
            preview = format_node_preview(event.node, media_ids=event.node_media_ids)
            # A public msg_process call made inside this same lease has
            # already registered its payloads. Reuse only checked handles.
            items = list(event.node)
            for index, item in enumerate(items):
                rid = event.node_media_ids.get(index)
                data = item.data.strip() if isinstance(item.data, str) else item.data
                if rid and rm.has(rid) and rm.peek(rid) == data:
                    items[index] = Message(item.type, rid)
            event.node_media_ids = References.node_ids(items, event.group_id or "")
            if event.reply == preview:
                event.reply = format_node_preview(event.node, media_ids=event.node_media_ids)

    async def close():
        await uploads.close()
        for manager in tuple(managers):
            if manager._cleanup_task is not None:
                await manager.stop_cleanup_loop()

    handler.msg_process, handler.get_user_pml, handler.RM = process, get_user_pml, rm
    handler.cooldown_tracker = import_module("gsuid_core.utils.cooldown").cooldown_tracker
    scope.attach, scope.close = attach, close
    return scope
