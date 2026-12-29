"""WebConsole resource images, limited to the active plugin's private files."""

import asyncio
from contextvars import Context
from io import BytesIO
import os
from pathlib import Path
from stat import S_ISREG
from uuid import uuid4

from PIL import Image

from plugin_image_tools import _pixels
from port_errors import Unsupported


def _version(stat):
    # Windows' stat and fstat can report different rounding of legacy ctime.
    # Python 3.12 provides the same high precision birth time on both paths.
    stamp = stat.st_birthtime_ns if os.name == "nt" else stat.st_ctime_ns
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stamp


class ResourceImages:
    def __init__(self, resources, image_dir, check, authorize):
        self.resources = Path(resources).absolute()
        self.image_dir = Path(image_dir).absolute()
        self._check = check
        self._authorize = authorize
        self._pending = set()
        self._closed = False

    def _current(self):
        self._check()
        if self._closed:
            raise Unsupported("image service generation retired")

    def _file(self, value, *, temporary=False):
        self._current()
        base = self.image_dir if temporary else self.resources
        path = Path(value).absolute()
        if path.drive.startswith("\\\\") or ".." in path.parts or not path.is_relative_to(base) or path.resolve() != path:
            raise Unsupported("image outside the private resource directory")
        try:
            info = path.stat()
        except FileNotFoundError:
            return None
        if not S_ISREG(info.st_mode):
            return None
        if info.st_nlink != 1:
            raise Unsupported("resource image must be a private file")
        return path, _version(info)

    def save(self, image):
        """Write a private image for an in-process consumer, without publishing it."""
        from plugin_segments import _to_image_bytes

        self._current()
        data = _to_image_bytes(image)
        with Image.open(BytesIO(data)) as frame:
            size = frame.size
            _pixels(size)
            suffix = ".gif" if frame.format == "GIF" else ".jpg"
            frame.verify()
        path = self.image_dir / (str(uuid4()) + suffix)
        # The configured public URL and mutable segment.image_res are not
        # authorities for choosing a storage directory.
        if not path.is_relative_to(self.resources) or self._file(path, temporary=True) is not None:
            raise Unsupported("invalid private image destination")
        with path.open("xb") as stream:
            stream.write(data)
        self._current()
        return path.name, size

    def read(self, primary, fallback=None):
        from sayu_compat import MAX_INPUT_IMAGE_BYTES

        self._authorize()
        found = self._file(primary)
        if found is None and fallback is not None and not Path(primary).exists():
            found = self._file(fallback)
        if found is None:
            return None
        path, version = found
        with path.open("rb") as stream:
            info = os.fstat(stream.fileno())
            if info.st_nlink != 1 or _version(info) != version or info.st_size > MAX_INPUT_IMAGE_BYTES:
                raise Unsupported("resource image changed or exceeds the byte limit")
            data = stream.read(MAX_INPUT_IMAGE_BYTES + 1)
        if len(data) != info.st_size or self._file(path) != found:
            raise Unsupported("resource image changed during read")
        with Image.open(BytesIO(data)) as image:
            _pixels(image.size)
            if path.suffix.lower() == ".gif" and image.format == "GIF":
                image.verify()
                result = path, data, "image/gif"
            else:
                buffer = BytesIO()
                image.convert("RGB").save(buffer, format="JPEG")
                result = path, buffer.getvalue(), "image/jpeg"
        self._authorize()
        return result, version

    async def _expire(self, found, delay):
        await asyncio.sleep(delay)
        if self._file(found[0], temporary=True) == found:
            found[0].unlink(missing_ok=True)

    async def delete(self, path, delay):
        self._authorize()
        found = self._file(path, temporary=True)
        if found is not None:
            await self._expire(found, delay)

    def schedule(self, path, version, delay):
        self._authorize()
        self._current()
        # A cleanup owns only the version just read. It has no access to
        # the request or permission to remove a later file at the same path.
        task = asyncio.create_task(self._expire((path, version), delay), context=Context())
        self._pending.add(task)
        task.add_done_callback(self._finished, context=Context())

    def _finished(self, task):
        self._pending.discard(task)
        if not task.cancelled() and (error := task.exception()) is not None:
            task.get_loop().call_exception_handler({
                "message": f"private resource image cleanup failed ({type(error).__name__})"
            })

    async def close(self):
        self._closed = True
        pending = tuple(self._pending)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
