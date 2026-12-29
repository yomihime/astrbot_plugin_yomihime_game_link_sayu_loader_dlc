"""Local media passed to MCP tools, scoped like the worker's image handles."""

import os
from pathlib import Path, PureWindowsPath
import tempfile

from plugin_resource_mirror import settle_thread
from port_errors import Unsupported


def require_dns():
    import game_profile

    if game_profile.OFFLINE or getattr(game_profile, "PUBLIC_RESOURCES_ONLY", False):
        raise Unsupported("public DNS lookup requires unrestricted worker networking")


class TemporaryMedia:
    """Only accept this generation's own temp files or the plugin's packaged inputs."""

    def __init__(self):
        from gsuid_core import ai_core
        from gsuid_core.data_store import RES

        self.check = ai_core.check_active
        self.source = Path(ai_core.skill_files.source).absolute()
        # Outside the tree that templates and other plugin resource readers may open.
        self.directory = Path(RES).parent / "mcp_temp"
        self.files = {}
        self.retired = False

    def partition(self):
        from gsuid_core import _media_scope

        self.check()
        return _media_scope.store().partition()

    def _directory(self):
        if self.directory.resolve() != self.directory:
            raise Unsupported("MCP temp directory cannot be linked")
        return self.directory

    async def save(self, data, suffix):
        self.check()
        key = self.partition()
        if any(char in suffix for char in '/\\:\0*?<>|"') or suffix.endswith((" ", ".")):
            raise Unsupported("invalid MCP temporary file suffix")
        directory = self._directory()
        directory.mkdir(exist_ok=True)
        fd, filename = tempfile.mkstemp(suffix=suffix, dir=directory)
        path = Path(filename)
        self.files[path] = key, os.fstat(fd)
        try:
            with os.fdopen(fd, "wb") as output:
                await settle_thread(output.write, data)
            self.check()
            if not self._owned(path):
                raise Unsupported("MCP media was removed while writing")
        except BaseException:
            self._remove(path, retiring=True)
            raise
        return filename

    def _owned(self, path, *, retiring=False):
        self._directory()
        record = self.files.get(path)
        if record is None or (not retiring and record[0] != self.partition()):
            raise Unsupported("MCP temp file belongs to another delivery")
        try:
            info = path.lstat()
        except FileNotFoundError:
            return False
        if info.st_nlink != 1 or not os.path.samestat(info, record[1]) or path.resolve() != path:
            raise Unsupported("MCP temporary file was replaced")
        return True

    def _remove(self, path, *, retiring=False):
        if retiring and path not in self.files:
            return
        if self._owned(path, retiring=retiring):
            path.unlink()
        self.files.pop(path, None)

    def cleanup(self, value):
        self.check()
        if not value:
            return
        path = Path(value)
        if path.parent == self._directory() and path not in self.files and not path.exists():
            return
        self._remove(path)

    def close(self):
        self.retired = True
        for path in tuple(self.files):
            try:
                self._remove(path, retiring=True)
            except (OSError, Unsupported):
                # Never remove a replacement, even when retiring the worker.
                continue

    def path(self, value):
        self.check()
        if not value or len(value) > 4096 or value.startswith(("base64://", "data:", "http://", "https://")):
            return None
        path = Path(value)
        if path.parent == self.directory and path in self.files:
            return path if self._owned(path) else None
        # A raw JPEG base64 string can start with /9j/. Do not probe it as a filename.
        if (not path.is_relative_to(self.source) and len(value) % 4 == 0
                and all(c in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=\n\r " for c in value)):
            return None
        if not path.anchor and ".." not in path.parts:
            return None
        if (not path.is_relative_to(self.source) or ".." in path.parts
                or any(":" in p or PureWindowsPath(p).is_reserved() for p in path.relative_to(self.source).parts)):
            raise Unsupported("MCP input is outside the current plugin")
        if path.resolve() != path or (path.is_file() and path.stat().st_nlink != 1):
            raise Unsupported("MCP input must be a plain file")
        return path if path.is_file() else None

    async def read(self, value):
        path = self.path(value)
        if path is None:
            return None
        try:
            with path.open("rb") as source:
                if path in self.files and not os.path.samestat(os.fstat(source.fileno()), self.files[path][1]):
                    raise Unsupported("MCP temporary file was replaced")
                payload = await settle_thread(source.read)
        finally:
            # Windows can defer removal until the in-flight read releases its handle.
            if self.retired and path in self.files:
                self._remove(path, retiring=True)
        self.check()
        if self.path(value) != path:
            raise Unsupported("MCP input changed while reading")
        return payload


async def resolve_image(handle):
    """Materialize a local resource without ever invoking a network downloader."""
    from gsuid_core.utils.image.image_io import bytes_to_data_uri, sniff_image_mime
    from gsuid_core.utils.resource_manager import RM
    from plugin_ai.media import require_local_image

    from gsuid_core import ai_core

    if handle.startswith("res_"):
        from gsuid_core.ai_core.planning.models import AIAgentArtifact
        from plugin_ai.planning import checked_payload, workspace
        from sayu_compat import MAX_INPUT_IMAGE_BYTES

        art = await ai_core.resume(AIAgentArtifact.get_by_id(handle))
        if art is None or not art.payload_path:
            return None, "unknown image artifact"
        directory = workspace(art.root_task_id, art.task_id)
        path = checked_payload(art.payload_path, directory)
        if not path.is_file():
            return None, "missing image artifact"
        with path.open("rb") as stream:
            data = await ai_core.resume(settle_thread(stream.read, MAX_INPUT_IMAGE_BYTES + 1))
        checked_payload(path, directory)
    else:
        require_local_image(RM, handle)
        if not RM.has(handle):
            return None, "unknown resource"
        data = await ai_core.resume(RM.get(handle))
    if not isinstance(data, (bytes, bytearray)) or sniff_image_mime(data) is None:
        return None, "not an image"
    uri, _, _ = bytes_to_data_uri(bytes(data), flatten_animation=False)
    return uri, None
