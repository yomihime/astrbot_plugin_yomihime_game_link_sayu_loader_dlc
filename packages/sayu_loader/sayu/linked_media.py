"""Read static images listed by the bound invocation鈥檚 trusted publisher document."""

from hashlib import sha256
import asyncio
import struct
from zlib import crc32
import json

from .media_sources import attachment_key


def verify_png(data):
    """Check one bounded static PNG container before its normal plugin-side decode."""
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("invalid public PNG signature")
    view = memoryview(data)
    offset, has_idat, chunks = 8, False, 0
    while offset + 12 <= len(view):
        size, kind = struct.unpack_from(">I4s", view, offset)
        end = offset + 8 + size
        chunks += 1
        if chunks > 2048 or end + 4 > len(view):
            raise ValueError("invalid public PNG chunk bounds")
        if crc32(view[offset + 4 : end]) != struct.unpack_from(">I", view, end)[0]:
            raise ValueError("invalid public PNG checksum")
        if chunks == 1:
            if kind != b"IHDR" or size != 13:
                raise ValueError("invalid public PNG header")
            width, height, bits, color, compression, filtering, interlace = (
                struct.unpack_from(">IIBBBBB", view, offset + 8)
            )
            depths = {
                0: (1, 2, 4, 8, 16),
                2: (8, 16),
                3: (1, 2, 4, 8),
                4: (8, 16),
                6: (8, 16),
            }
            if (
                not width
                or not height
                or width * height > 12_000_000
                or bits not in depths.get(color, ())
                or compression
                or filtering
                or interlace not in (0, 1)
            ):
                raise ValueError("unsupported public PNG layout")
        elif kind in (b"IHDR", b"acTL", b"fcTL", b"fdAT"):
            raise ValueError("unexpected PNG header or animation")
        elif kind == b"IDAT":
            has_idat = has_idat or size > 0
        elif kind == b"IEND":
            if not has_idat or size or end + 4 != len(view):
                raise ValueError("invalid public PNG end")
            return sha256(data).digest()
        offset = end + 4
    raise ValueError("incomplete public PNG")


def unique(pairs):
    result = {}
    for k, v in pairs:
        if k in result:
            raise ValueError("duplicate publisher key")
        result[k] = v
    return result


def parse_parent(raw, spec, nonce):
    try:
        doc = json.loads(raw, object_pairs_hook=unique)
        digest = sha256(raw).hexdigest()
        return digest, {
            attachment_key(nonce, digest, url): path for url, path in spec.children(doc)
        }
    except RecursionError as exc:
        raise ValueError("invalid publisher document depth") from exc


class InvocationMedia:
    def __init__(self, spec, sdk, http, nonce):
        self.spec, self.sdk, self.http = spec, sdk, http
        self.live = True
        self.parent_hash = None
        self.entries = {}
        self.nonce = nonce
        self.verified = {}
        self.parent_calls = 0
        self.bytes = 0
        self.calls = 0

    def close(self):
        self.live = False
        self.entries.clear()
        self.verified.clear()

    def check(self):
        if not self.live:
            raise ValueError("media invocation ended")

    async def read(self, source, domain, path, mime, limit):
        self.check()
        response = await self.http.fetch(self.sdk.HttpRequest(source, path))
        self.check()
        types = [
            v.partition(";")[0].strip().lower()
            for k, v in response.headers.items()
            if k.lower() == "content-type"
        ]
        if (
            response.final_url != "https://" + domain + path
            or response.status_code != 200
            or types != [mime]
            or not 0 < len(response.body) <= limit
        ):
            self.close()
            raise ValueError("invalid public response")
        return response.body

    async def parent(self):
        self.check()
        if self.parent_calls >= 4:
            raise ValueError("public parent request budget exceeded")
        self.parent_calls += 1
        s = self.spec
        raw = await self.read(
            s.parent_source,
            s.parent_host,
            s.parent_path,
            "application/json",
            512 * 1024,
        )
        try:
            digest, entries = await asyncio.to_thread(parse_parent, raw, s, self.nonce)
        except ValueError:
            self.close()
            raise
        self.check()
        if self.parent_hash is not None and self.parent_hash != digest:
            self.close()
            raise ValueError("publisher index changed during invocation")
        self.entries = entries
        self.parent_hash = digest
        return raw

    async def media(self, ticket):
        self.check()
        if (
            ticket not in self.entries
            or self.calls >= 16
            or self.bytes >= 8 * 1024 * 1024
        ):
            raise ValueError("unbound public attachment")
        self.calls += 1
        s = self.spec
        raw = await self.read(
            s.media_source,
            s.media_host,
            self.entries[ticket],
            "image/png",
            min(2 * 1024 * 1024, 8 * 1024 * 1024 - self.bytes),
        )
        self.bytes += len(raw)
        try:
            checksum = await asyncio.to_thread(verify_png, raw)
        except ValueError:
            self.close()
            raise
        self.check()
        if self.verified.setdefault(ticket, checksum) != checksum:
            self.close()
            raise ValueError("publisher attachment changed during invocation")
        return raw
