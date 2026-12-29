"""Profile-local downloads from public static origins used by the pinned packages."""

import asyncio
from datetime import datetime
from io import BytesIO
import json
import os
import re
import ssl
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Dict, Optional, Tuple
from urllib.parse import unquote, urlsplit

from PIL import Image, UnidentifiedImageError

from port_errors import Unsupported
from plugin_data_store import storage_lifetime
from plugin_resource_mirror import Mirror, segment, settle_thread

EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}
MAX_BYTES = 8 * 1024 * 1024


def parse_autoindex_names(page: bytes) -> list[str]:
    from bs4 import BeautifulSoup

    listing = BeautifulSoup(page, "lxml").find("pre")
    if listing is None:
        return []
    names = []
    for link in listing.find_all("a", href=True):
        href = link["href"]
        if isinstance(href, str):
            path = href.split("?", 1)[0].split("#", 1)[0]
            name = unquote(path.rsplit("/", 1)[-1])
            if name not in {"", ".", ".."}:
                names.append(name)
    return names


def _size(size):
    from sayu_compat import MAX_INPUT_PIXELS

    if (
        len(size) != 2
        or any(type(n) is not int or n <= 0 for n in size)
        or size[0] * size[1] > MAX_INPUT_PIXELS
    ):
        raise Unsupported("invalid static image dimensions")


def _origin(base, *, mirror=False):
    p = urlsplit(base)
    host = p.netloc.lower()
    # Hosts are issued by the pinned profile, never by a caller or mirror index.
    if (
        p.scheme != "https"
        or not re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z][a-z0-9-]+", host)
        or host.endswith((".local", ".localhost", ".internal", ".localdomain"))
        or p.query
        or p.fragment
        or (not mirror and p.path.strip("/"))
    ):
        raise Unsupported("invalid public resource origin")
    for chunk in p.path.strip("/").split("/"):
        if chunk:
            segment(unquote(chunk))
    return "https://" + host + (p.path.rstrip("/") if mirror else "")


def _public_url(url, origins):
    if not isinstance(url, str) or len(url) > 2048:
        raise Unsupported("invalid static resource URL")
    parsed = urlsplit(url)
    path = unquote(parsed.path)
    if (
        parsed.scheme != "https"
        or "https://" + parsed.netloc.lower() not in origins
        or parsed.query
        or parsed.fragment
        or "\\" in path
        or any(ord(ch) < 32 for ch in path)
        or any(p in (".", "..") for p in path.split("/"))
        or Path(path).suffix.lower() not in EXTENSIONS
    ):
        raise Unsupported("unapproved static image URL")
    return url


def _open_session(sess):
    # Legacy HTTPX is optional. As in GsCore, a client can only be present
    # when its library has already been imported by the caller.
    from httpx2 import AsyncClient

    if isinstance(sess, AsyncClient):
        return not sess.is_closed
    if "httpx" in sys.modules:
        from httpx import AsyncClient as LegacyClient

        if isinstance(sess, LegacyClient):
            return not sess.is_closed
    if "aiohttp.client" in sys.modules:
        from aiohttp.client import ClientSession

        if isinstance(sess, ClientSession):
            return not sess.closed
    return False


class Downloads:
    def __init__(
        self,
        data_root,
        *,
        transport=None,
        image_origins=(),
        bulk_mirrors=(),
        plugin=None,
        profile=None,
    ):
        self.root = Path(data_root).resolve()
        self.transport = transport
        self.profile = profile
        self._active = storage_lifetime()

        self.origins = frozenset(_origin(base) for base in image_origins)
        self.mirror = Mirror(
            self, (_origin(base, mirror=True) for base in bulk_mirrors), plugin
        )

    def directory(self, path):
        self._active()
        target = Path(path)
        if (
            not target.is_absolute()
            or not target.is_relative_to(self.root)
            or ".." in target.parts
            or target.resolve() != target
        ):
            raise Unsupported("static file outside profile")
        return target

    def _file(self, path, name, *, allow_json=False):
        target = self.directory(path) / segment(name)
        ext = target.suffix.lower()
        if ext not in EXTENSIONS and not (allow_json and ext == ".json"):
            raise Unsupported("invalid static file type")
        if target.resolve() != target or (
            target.exists() and target.stat().st_nlink != 1
        ):
            raise Unsupported("static file outside profile")
        return target

    async def _read(self, url, *, limit=MAX_BYTES, session_required=False):
        from httpx2 import AsyncClient, MockTransport
        from plugin_public_http import read_public_https

        if self.transport is None:
            if session_required:
                from resource_broker import CLIENT

                if CLIENT is None:
                    raise Unsupported("session downloads require the resource broker")
                # Capture the broker before yielding. Its retirement must not
                # cause a session download to fall back to direct HTTPS.
                code, _, body = await settle_thread(CLIENT.read, url, limit)
            else:
                code, _, body = await settle_thread(
                    read_public_https, url, limit, accept="*/*", skip_error_body=True
                )
            return code, body
        if not isinstance(self.transport, MockTransport):
            raise Unsupported("only an in-memory alternate transport is supported")

        async with AsyncClient(
            transport=self.transport, timeout=8, follow_redirects=False, trust_env=False
        ) as client:
            async with client.stream("GET", url) as response:
                if response.status_code != 200:
                    return response.status_code, b""
                body = bytearray()
                async for part in response.aiter_bytes(chunk_size=65536):
                    if len(body) + len(part) > limit:
                        raise Unsupported("static file exceeds size limit")
                    body.extend(part)
                return 200, bytes(body)

    @staticmethod
    def _image(data, size=None):
        image = Image.open(BytesIO(data))
        if image.format not in {"PNG", "JPEG", "WEBP"}:
            raise Unsupported("invalid static image format")
        _size(image.size)
        image.load()
        if size is not None:
            _size(size)
            return image.resize(size)
        return image

    def _json_target(self, path):
        if self.profile is None:
            raise Unsupported("JSON resources require a pinned profile")
        private = self.root / "resources" / segment(self.profile.PACKAGE)
        target = self._file(path.parent, path.name, allow_json=True)
        if not target.is_relative_to(private) or target.suffix.lower() != ".json":
            raise Unsupported("JSON cache outside plugin resources")
        return target

    async def get_data_from_url(
        self, url: str, path: Path, expire_sec: Optional[float] = None
    ) -> Dict:
        from resource_broker import allowed

        def cached():
            target = self._json_target(path)
            try:
                info = target.stat()
            except FileNotFoundError:
                return None
            if expire_sec is not None:
                age = datetime.now() - datetime.fromtimestamp(info.st_mtime)
                if age.total_seconds() >= expire_sec:
                    return None
            if info.st_size > MAX_BYTES:
                raise Unsupported("JSON cache exceeds size limit")
            return target.read_text(encoding="utf8")

        self._active()
        source = await settle_thread(cached)
        self._active()
        if source is not None:
            return json.loads(source)
        kind, limit = allowed(url, self.profile)
        if kind != "json":
            raise Unsupported("expected a declared public JSON resource")
        _, body = await self._read(url, limit=min(MAX_BYTES, limit))
        self._active()
        data = json.loads(body)
        encoded = json.dumps(data, indent=4, ensure_ascii=False).encode("utf8")
        if len(encoded) > MAX_BYTES:
            raise Unsupported("JSON cache exceeds size limit")
        await self._publish(self._json_target(path), encoded)
        return data

    async def _publish(self, target, data):
        def check():
            if target.suffix.lower() == ".json":
                self._json_target(target)
            else:
                self._file(target.parent, target.name)

        await settle_thread(self._write, target, data, check=check)
        self._active()

    @staticmethod
    def _write(target, data, *, replace=True, check=None):
        # Preserve the upstream requirement for an existing destination directory.
        if check is not None:
            check()
        with NamedTemporaryFile(dir=target.parent, delete=False) as stream:
            temp = Path(stream.name)
            try:
                stream.write(data)
            except BaseException:
                stream.close()
                temp.unlink(missing_ok=True)
                raise
        try:
            if check is not None:
                check()
            if replace:
                os.replace(temp, target)
                return True
            from worker_storage import publish_new_config

            return publish_new_config(temp, target)
        finally:
            temp.unlink(missing_ok=True)

    async def download(self, url: str, path: Path, name: str, sess=None, tag: str = ""):
        from httpx2 import RequestError

        self._active()
        target = self._file(path, name)
        _public_url(url, self.origins)
        # The caller owns the session. Honor its lifetime, never its
        # headers, credentials, proxies, redirects or network transport.
        if sess is not None and not _open_session(sess):
            return None
        try:
            code, data = await self._read(url, session_required=sess is not None)
            self._active()
            if code == 200:
                await asyncio.to_thread(self._image, data)
                self._active()
                await self._publish(target, data)
            return code
        except (ssl.SSLError, PermissionError):
            raise
        except (RequestError, OSError):
            return None

    async def get_image(
        self,
        url: str,
        path: Path,
        size: Optional[Tuple[int, int]] = None,
        name: Optional[str] = None,
    ) -> Image.Image:
        from httpx2 import ConnectError

        self._active()
        if size is not None:
            _size(size)
        target = self._file(path, name if name is not None else url.split("/")[-1])
        if target.is_file():
            try:
                with target.open("rb") as stream:
                    data = stream.read(MAX_BYTES + 1)
                if len(data) > MAX_BYTES:
                    raise Unsupported("static file exceeds size limit")
                return self._image(data, size)
            except UnidentifiedImageError:
                pass
        try:
            status, data = await self._read(_public_url(url, self.origins))
        except (PermissionError, ssl.SSLError):
            raise
        except (ConnectError, OSError):
            status, data = 0, b""
        self._active()
        if status != 200:
            return Image.new("RGBA", (256, 256))
        image = await asyncio.to_thread(self._image, data, size)
        self._active()
        await self._publish(target, data)
        return image


def install_downloads(package, data_root, *, transport=None):
    profile = sys.modules.get("game_profile")
    port = Downloads(
        data_root,
        transport=transport,
        plugin=getattr(profile, "PACKAGE", None),
        image_origins=getattr(profile, "PUBLIC_IMAGE_ORIGINS", ()),
        bulk_mirrors=getattr(profile, "PUBLIC_BULK_MIRRORS", ()),
        profile=profile,
    )
    package("gsuid_core.utils.download_resource")
    core = package("gsuid_core.utils.download_resource.download_core")
    port.mirror.install(core)
    core.parse_autoindex_names = parse_autoindex_names
    files = package("gsuid_core.utils.download_resource.download_file")
    core.download = files.download = port.download
    files.get_data_from_url = port.get_data_from_url
    package(
        "gsuid_core.utils.download_resource.download_image"
    ).get_image = port.get_image
    return port
