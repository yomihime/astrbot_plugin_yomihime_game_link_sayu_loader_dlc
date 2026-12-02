"""Bound the publisher-controlled media types and the lifetime of their parent data."""

import asyncio
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import struct
import sys
from types import SimpleNamespace
import unittest
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "packages"))
from sayu_loader.sayu.linked_media import (
    InvocationMedia,
    parse_parent,
    verify_jpeg,
    verify_png,
)
from sayu_loader.sayu.media_sources import PUBLISHED_MEDIA, attachment_key


def chunk(kind, body):
    return (
        struct.pack(">I", len(body))
        + kind
        + body
        + struct.pack(">I", zlib.crc32(kind + body))
    )


def png(*, width=1, height=1, before=b"", pixel=0):
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0))
        + before
        + chunk(b"IDAT", zlib.compress(bytes((0, pixel))))
        + chunk(b"IEND", b"")
    )


SPEC = PUBLISHED_MEDIA[0]
URL = f"https://{SPEC.media_host}/upload/ann/2026/01/02/{'a' * 32}_1_transformed.png"


class MediaPolicyTests(unittest.TestCase):
    def test_baseline_and_progressive_jpeg(self):
        from PIL import Image

        for progressive in (False, True):
            with self.subTest(progressive=progressive):
                dest = BytesIO()
                Image.new("RGB", (63, 19), "orange").save(
                    dest, "JPEG", progressive=progressive
                )
                image = dest.getvalue()
                self.assertEqual(verify_jpeg(image), sha256(image).digest())
                sof = image.index(bytes((255, 194 if progressive else 192)))
                for bad in (
                    png(),
                    image[:-2],
                    image + b"trailing",
                    image[: sof + 5] + bytes.fromhex("ffff ffff") + image[sof + 9 :],
                    image[: sof + 2] + b"\x00\x01" + image[sof + 4 :],
                ):
                    with self.assertRaises(ValueError):
                        verify_jpeg(bad)

    def test_worker_confirms_pixel_decode(self):
        from PIL import Image

        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
        from linked_media_reader import validate_jpeg

        stream = BytesIO()
        Image.new("L", (33, 8), 17).save(stream, "JPEG")
        image = stream.getvalue()
        validate_jpeg(image)
        # A broken quantization table is only detectable at codec decode time.
        corrupt = image.replace(b"\xff\xdb", b"\xff\xe1", 1)
        self.assertEqual(verify_jpeg(corrupt), sha256(corrupt).digest())
        with self.assertRaises(OSError):
            validate_jpeg(corrupt)

    def test_static_png_container(self):
        image = png()
        self.assertEqual(verify_png(image), sha256(image).digest())
        for raw in (
            b"<html>upstream</html>",
            image[:-1],
            image + b"trailing",
            image[:28] + bytes([image[28] ^ 1]) + image[29:],
            png(width=0),
            png(width=4001, height=3000),
            png(before=chunk(b"acTL", bytes(8))),
            png(before=chunk(b"IHDR", bytes(13))),
            png(before=chunk(b"tEXt", b"a") * 2048),
        ):
            with self.subTest(raw_size=len(raw)), self.assertRaises(ValueError):
                verify_png(raw)

    def test_only_declared_fields_and_uris_are_bound(self):
        invalid = [
            URL + "?lang=CHS",
            URL + "#fragment",
            URL.replace("https:", "http:"),
            URL.replace(SPEC.media_host, SPEC.media_host + ".invalid"),
            URL.replace("/ann/", "/other/"),
        ]
        parent = {"right": {"banner": {"CHS": URL}}, "wrong": {"banner": {"EN": URL}}}
        parent.update(
            {str(i): {"banner": {"CHS": url}} for i, url in enumerate(invalid)}
        )
        raw = json.dumps(parent).encode()
        nonce = "1" * 32
        digest, entries = parse_parent(raw, SPEC, nonce)
        self.assertEqual(
            entries,
            {
                attachment_key(nonce, digest, URL): URL.removeprefix(
                    "https://" + SPEC.media_host
                )
            },
        )
        for malformed in (
            b'{"a":{},"a":{}}',
            b"[]",
            json.dumps(dict.fromkeys(range(257))).encode(),
        ):
            with self.assertRaises(ValueError):
                parse_parent(malformed, SPEC, nonce)


class MediaBudgetTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.parent = json.dumps({"entry": {"banner": {"CHS": URL}}}).encode()
        self.body = png()
        self.calls = []
        self.sdk = SimpleNamespace(HttpRequest=lambda source, path: (source, path))
        self.port = InvocationMedia(SPEC, self.sdk, self, "1" * 32)

    async def fetch(self, args):
        source, path = args
        self.calls.append(args)
        if source == SPEC.parent_source:
            host, mime, body = SPEC.parent_host, "application/json", self.parent
        else:
            host, mime, body = SPEC.media_host, "image/png", self.body
        return SimpleNamespace(
            final_url="https://" + host + path,
            status_code=200,
            body=body,
            headers={"Content-Type": mime},
        )

    async def test_finite_budgets(self):
        for _ in range(4):
            await self.port.parent()
        with self.assertRaises(ValueError):
            await self.port.parent()
        (ticket,) = self.port.entries
        for _ in range(16):
            await self.port.media(ticket)
        with self.assertRaises(ValueError):
            await self.port.media(ticket)
        self.assertEqual(len(self.calls), 20)

    async def test_changed_parent_and_child(self):
        await self.port.parent()
        (ticket,) = self.port.entries
        await self.port.media(ticket)
        self.body = png(pixel=19)
        with self.assertRaises(ValueError):
            await self.port.media(ticket)
        self.assertFalse(self.port.live)
        self.port = InvocationMedia(SPEC, self.sdk, self, "2" * 32)
        await self.port.parent()
        self.parent += b" "
        with self.assertRaises(ValueError):
            await self.port.parent()
        self.assertFalse(self.port.live)

    async def test_total_media_bytes_and_late_completion(self):
        await self.port.parent()
        (ticket,) = self.port.entries
        self.body = png(before=chunk(b"tEXt", bytes(1536 * 1024)))
        for _ in range(5):
            await self.port.media(ticket)
        with self.assertRaises(ValueError):
            await self.port.media(ticket)
        self.assertFalse(self.port.live)
        entered, finish = asyncio.Event(), asyncio.Event()

        async def delayed(args):
            entered.set()
            await finish.wait()
            return await self.fetch(args)

        port = InvocationMedia(SPEC, self.sdk, SimpleNamespace(fetch=delayed), "3" * 32)
        pending = asyncio.create_task(port.parent())
        await entered.wait()
        port.close()
        finish.set()
        with self.assertRaises(ValueError):
            await pending
        self.assertEqual(port.entries, {})
