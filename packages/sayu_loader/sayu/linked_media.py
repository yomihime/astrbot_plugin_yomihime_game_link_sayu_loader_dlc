"""Read static images listed by the bound invocation鈥檚 trusted publisher document."""

from hashlib import sha256
import asyncio
import re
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


# Stop at the next marker, skipping entropy bytes, stuffed FFs and restart markers.
_JPEG_SCAN_END = re.compile(rb"\xff[^\x00\xd0-\xd7\xff]")


def verify_jpeg(data):
    """Bound baseline/progressive, 8-bit static JPEGs before worker pixel decode."""
    if not data.startswith(b"\xff\xd8"):
        raise ValueError("invalid public JPEG signature")
    offset, scans = 2, 0
    frame = None
    components = set()
    for _ in range(1024):
        if data[offset : offset + 1] != b"\xff":
            break
        while data[offset : offset + 1] == b"\xff":
            offset += 1
        if offset >= len(data):
            break
        marker = data[offset]
        offset += 1
        if marker == 0xD9:
            if scans and offset == len(data):
                return sha256(data).digest()
            break
        if offset + 2 > len(data):
            break
        size = struct.unpack_from(">H", data, offset)[0]
        end = offset + size
        if size < 2 or end > len(data):
            break
        start = offset + 2
        if marker in (0xC0, 0xC2):
            if frame is not None or size < 11:
                break
            precision, height, width, count = struct.unpack_from(">BHHB", data, start)
            # Progressive decoding also allocates coefficient planes in the worker.
            if (
                precision != 8
                or not width
                or not height
                or width * height > 4_000_000
                or count not in (1, 3)
                or size != 8 + 3 * count
            ):
                break
            frame = marker
            for i in range(start + 6, end, 3):
                ident, sampling, table = data[i : i + 3]
                if (
                    ident in components
                    or sampling >> 4 not in (1, 2)
                    or sampling & 15 not in (1, 2)
                    or table > 3
                ):
                    raise ValueError("unsupported JPEG components")
                components.add(ident)
        elif marker == 0xDA:
            if frame is None or size < 8 or scans >= 64:
                break
            count = data[start]
            if size != 6 + 2 * count or not 1 <= count <= len(components):
                break
            selectors = data[start + 1 : end - 3 : 2]
            if len(set(selectors)) != count or not set(selectors) <= components:
                break
            lo, hi, approx = data[end - 3 : end]
            if frame == 0xC0 and (lo, hi, approx) != (0, 63, 0):
                break
            if frame == 0xC2 and not (
                lo <= hi <= 63
                and (hi == 0 if lo == 0 else count == 1)
                and max(approx >> 4, approx & 15) <= 13
            ):
                break
            scan_end = _JPEG_SCAN_END.search(data, end)
            if scan_end is None or scan_end.start() == end:
                break
            scans += 1
            offset = scan_end.start()
            continue
        elif marker not in (0xC4, 0xDB, 0xDD, 0xFE) and not 0xE0 <= marker <= 0xEF:
            break
        offset = end
    raise ValueError("invalid or unsupported public JPEG")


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


class MediaBudget:
    def __init__(self, max_calls):
        self.max_calls = max_calls
        self.calls = 0
        self.bytes = 0


class InvocationMedia:
    def __init__(self, spec, sdk, http, nonce, budget=None):
        self.spec, self.sdk, self.http = spec, sdk, http
        self.live = True
        self.revision = 0
        self.parent_hash = None
        self.entries = {}
        self.nonce = nonce
        self.verified = {}
        self.parent_calls = 0
        self.budget = budget if budget is not None else MediaBudget(16)

    def close(self):
        self.live = False
        self.invalidate_parent()
        self.verified.clear()

    def invalidate_parent(self):
        self.revision += 1
        self.parent_hash = None
        self.entries.clear()

    def check(self):
        if not self.live:
            raise ValueError("media invocation ended")

    async def read(self, source, domain, path, mime, limit):
        self.check()
        revision = self.revision
        response = await self.http.fetch(self.sdk.HttpRequest(source, path))
        self.check()
        if self.revision != revision:
            raise ValueError("publisher read superseded")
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
        await self.bind_parent(raw)
        return raw

    async def bind_parent(self, raw, revision=None):
        self.check()
        try:
            digest, entries = await asyncio.to_thread(parse_parent, raw, self.spec, self.nonce)
        except ValueError:
            if revision is None:
                self.close()
            raise
        self.check()
        if revision is not None and revision != self.revision:
            raise ValueError("publisher refresh superseded")
        if self.parent_hash is not None and self.parent_hash != digest:
            self.close()
            raise ValueError("publisher index changed during invocation")
        self.entries = entries
        self.parent_hash = digest

    async def media(self, ticket):
        self.check()
        if (
            ticket not in self.entries
            or self.budget.calls >= self.budget.max_calls
            or self.budget.bytes >= 8 * 1024 * 1024
        ):
            raise ValueError("unbound public attachment")
        self.budget.calls += 1
        revision = self.revision
        s = self.spec
        path = self.entries[ticket]
        mime = s.media_type(path)
        verify = {"image/png": verify_png, "image/jpeg": verify_jpeg}[mime]
        raw = await self.read(
            s.media_source,
            s.media_host,
            path,
            mime,
            min(2 * 1024 * 1024, 8 * 1024 * 1024 - self.budget.bytes),
        )
        self.budget.bytes += len(raw)
        if self.budget.bytes > 8 * 1024 * 1024:
            self.close()
            raise ValueError("public media byte budget exceeded")
        try:
            checksum = await asyncio.to_thread(verify, raw)
        except ValueError:
            if self.revision == revision:
                self.close()
            raise
        self.check()
        if self.revision != revision:
            raise ValueError("publisher attachment superseded")
        if self.verified.setdefault(ticket, checksum) != checksum:
            self.close()
            raise ValueError("publisher attachment changed during invocation")
        return raw
