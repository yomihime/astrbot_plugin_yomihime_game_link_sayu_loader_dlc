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


class DatasetAttachmentTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.spec = next(
            s for s in PUBLISHED_MEDIA if s.media_source == "sayu_inews_avatar"
        )
        self.url = "https://" + self.spec.media_host + "/om_bt/Synthetic_id-2/0"
        row = {"role": [{"avatar": self.url}]}
        self.doc = {"result": [[], [], [], [row]]}
        self.raw = json.dumps(self.doc).encode()

    def test_document_grants_only_named_json_fields_and_literal_image_sources(self):
        spec = next(s for s in PUBLISHED_MEDIA if s.dataset == "announcement_content")
        url = "https://" + spec.media_host + "/upload/ann/2026/08/23/" + "c" * 32
        banner, artwork, other = [url + suffix for suffix in ("_12.jpg", "_13_transformed.png", "_14.jpg")]
        row = {
            "banner": banner,
            "content": (
                f'<p><img alt="drawing" src="{artwork}"></p>'
                f'<!-- <img src="{other}"> --><script>var img=\'<img src="{other}">\';</script>'
                f'<a href="{other}">link</a><img data-src="{other}"><img src="{other}" src="{banner}">'
                f'<img src="{other}?unreviewed"><img src="{other.replace(spec.media_host, "example.org")}">'
            ),
            "description": f'<img src="{other}">',
        }
        doc = {"retcode": 0, "data": {"list": [row], "other": [{"banner": other}]}}
        self.assertEqual([item for item, _ in spec.children(doc)], [banner, artwork])
        for code in (None, False, 0.0, 1, "0"):
            self.assertEqual(list(spec.children({**doc, "retcode": code})), [])
        row["content"] = "x" * (64 * 1024) + f'<img src="{other}">'
        self.assertEqual([item for item, _ in spec.children(doc)], [banner])

    async def test_cached_document_names_require_a_new_parent_in_each_invocation(self):
        from unittest.mock import AsyncMock, patch

        root = Path(__file__).resolve().parents[1]
        with patch.object(sys, "path", [str(root / "worker"), str(root / "packages/sayu_loader/sayu"), *sys.path]):
            from anonymous_http import read_scope
            from anonymous_sources import DATASETS
            from linked_media_reader import DatasetReader
            from port_errors import Unsupported

            parent = DATASETS["announcement_content"]
            key = "announcement_content"
            reader = DatasetReader({parent.url: (key, parent)})
            url = "https://sdk-webstatic.mihoyo.com/upload/ann/2026/03/21/" + "d" * 32 + "_25.jpg"
            doc = json.dumps({"retcode": 0, "data": {"list": [{"banner": url}]}}).encode()
            wire = AsyncMock(return_value=(200, doc))
            with patch("anonymous_http.get_dataset", wire):
                with read_scope("1" * 32, None):
                    with self.assertRaises(Unsupported):
                        await reader.attachment(url, {})
                    wire.assert_not_awaited()
                    await reader.fetch(key, parent, {})
                    first = (await reader.attachment(url, {}))[1]
                with read_scope("2" * 32, None):
                    with self.assertRaises(Unsupported):
                        await reader.attachment(url.replace("_25", "_26"), {})
                    self.assertEqual(wire.await_count, 1)
                    second = (await reader.attachment(url, {}))[1]
                    self.assertNotEqual(first, second)
                    wire.assert_awaited_with(key, parent.source, {})
                    self.assertEqual((await reader.attachment(url, {}))[1], second)
                    self.assertEqual(wire.await_count, 2)
                for idx, changed in enumerate(((503, b""), (200, b'{"retcode":0,"data":{"list":[]}}'))):
                    with read_scope(str(3 + idx) * 32, None):
                        wire.return_value = (200, doc)
                        await reader.fetch(key, parent, {})
                    with read_scope(str(6 + idx) * 32, None):
                        wire.return_value = changed
                        with self.assertRaises(Unsupported):
                            await reader.attachment(url, {})
                        calls = wire.await_count
                        with self.assertRaises(Unsupported):
                            await reader.attachment(url, {})
                        self.assertEqual(wire.await_count, calls)

    def test_only_declared_rows_and_safe_object_paths(self):
        spec = self.spec
        invalid = (
            self.url + "?token=x",
            self.url + "#anchor",
            self.url + "/tail",
            self.url.replace("https:", "http:"),
            self.url.replace("/om_bt/", "/other/"),
            self.url.replace("Synthetic_id-2", "a" * 129),
            self.url.replace("Synthetic_id-2", "%2Fadmin"),
        )
        self.doc["result"][3][0]["role"] += [{"avatar": url} for url in invalid]
        self.doc["result"][2] = [{"role": [{"avatar": self.url.replace("-2", "-1")}]}]
        self.assertEqual(
            list(spec.children(self.doc)), [(self.url, "/om_bt/Synthetic_id-2/0")]
        )

        malformed = {"result": [[], [], [], {"*": {"role": [{"avatar": self.url}]}}]}
        self.assertEqual(list(spec.children(malformed)), [])

    async def test_cache_needs_the_authorized_parent_and_owner_task(self):
        from tempfile import TemporaryDirectory
        from unittest.mock import AsyncMock, patch

        shared = Path(__file__).resolve().parents[1] / "packages/sayu_loader/sayu"
        worker = Path(__file__).resolve().parents[1] / "worker"
        with patch.object(sys, "path", [str(worker), str(shared), *sys.path]):
            from anonymous_http import read_scope
            import linked_media_reader as reader
            from plugin_image_fetch import install_image_fetch
            from port_errors import Unsupported

            wire = AsyncMock(return_value=(200, png()))
            # The image helpers require only these constants from the real runtime.
            compat = SimpleNamespace(
                MAX_INPUT_IMAGE_BYTES=2**20, MAX_INPUT_PIXELS=2**20
            )
            with (
                TemporaryDirectory() as root,
                patch.dict(sys.modules, {"sayu_compat": compat}),
                patch.object(reader, "_exchange", wire),
            ):
                api = install_image_fetch(lambda _: SimpleNamespace(), root)
                with read_scope("1" * 32, None):
                    reader.bind_dataset("abyss", 200, self.raw)
                    self.assertEqual((await api.sget(self.url, True)).content, png())
                    self.assertEqual((await api.sget(self.url, True)).content, png())
                    self.assertEqual(wire.await_count, 1)
                    self.assertEqual(
                        (await api.download_pic_to_image(self.url)).size, (1, 1)
                    )
                    with self.assertRaises(Unsupported):
                        await asyncio.create_task(api.sget(self.url, True))
                    with read_scope("2" * 32, None), self.assertRaises(Unsupported):
                        await api.sget(self.url, True)
                    reader.bind_dataset("abyss", 503, b"")
                    with self.assertRaises(Unsupported):
                        await api.sget(self.url, True)
                with self.assertRaises(Unsupported):
                    await api.sget(self.url, True)
                self.assertEqual(wire.await_count, 2)
                import aiohttp
                import httpx2

                with read_scope("3" * 32, None), reader.aiohttp_reader():
                    reader.bind_dataset("abyss", 200, self.raw)
                    wire.side_effect = reader.PublicSourceError("upstream_error", 403)
                    async with aiohttp.ClientSession(raise_for_status=True) as strict:
                        with self.assertRaises(aiohttp.ClientResponseError) as raised:
                            await strict.get(self.url)
                        self.assertEqual(raised.exception.status, 403)
                        async with strict.get(self.url, raise_for_status=False) as res:
                            self.assertEqual((res.status, await res.read()), (403, b""))
                            self.assertNotIn("Content-Type", res.headers)
                        with self.assertRaises(Unsupported):
                            await strict.get(self.url, raise_for_status=lambda _: None)
                        with self.assertRaises(Unsupported):
                            await strict.get(self.url, headers={"X-Test": "denied"})
                    with self.assertRaises(httpx2.HTTPStatusError) as raised:
                        await api.sget(self.url, True)
                    self.assertEqual(raised.exception.response.status_code, 403)
                    self.assertEqual(wire.await_count, 5)

    async def test_extensionless_response_requires_png_headers_container_and_decode(
        self,
    ):
        raw = png()
        responses = [
            ("image/jpeg", raw),
            ("image/png", b"<html>error</html>"),
            ("image/png", raw),
        ]
        for content_type, body in responses:

            async def fetch(request):
                return SimpleNamespace(
                    final_url=self.url,
                    status_code=200,
                    headers={"Content-Type": content_type},
                    body=body,
                )

            port = InvocationMedia(
                self.spec,
                SimpleNamespace(HttpRequest=lambda *args: args),
                SimpleNamespace(fetch=fetch),
                "2" * 32,
            )
            await port.bind_parent(self.raw)
            if content_type == "image/png" and body == raw:
                self.assertEqual(await port.media(next(iter(port.entries))), raw)
            else:
                with self.assertRaises(ValueError):
                    await port.media(next(iter(port.entries)))

    async def test_refresh_revokes_old_tickets_before_io_and_can_recover(self):
        from importlib.util import module_from_spec, spec_from_file_location
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        import sayu_loader

        class SourceError(Exception):
            code = "upstream_error"
            status_code = 503

        sdk = SimpleNamespace(
            HttpRequest=lambda *a, **kw: a,
            SourceHttpError=SourceError,
            ServiceUnavailable=RuntimeError,
            AccessDenied=PermissionError,
        )
        host_file = (
            Path(__file__).resolve().parents[1]
            / "packages/sayu_loader/sayu/anonymous_http.py"
        )
        module_spec = spec_from_file_location(
            "sayu_loader.sayu.fixture_anonymous", host_file
        )
        module = module_from_spec(module_spec)
        with patch.object(sayu_loader, "_api_v2", sdk, create=True):
            module_spec.loader.exec_module(module)
        http = SimpleNamespace(fetch=AsyncMock())
        scope = SimpleNamespace(
            module_id="sayu_loader/sayugs",
            capability_id="query",
            origin="command",
            parent_id=None,
        )
        port = module.AnonymousReads("sayugs", "3" * 32, http, scope)
        registry = port.attachments[self.spec.media_source]
        good = dict(
            status_code=200,
            body=self.raw,
            final_url=self.spec.url(),
            headers={"Content-Type": "text/html; charset=utf-8"},
        )

        def ask(source, selector):
            return port.reply(
                {
                    "get": source,
                    "invocation": port.nonce,
                    "seq": port.sequence + 1,
                    "timeout_ms": 4000,
                    "selector": selector,
                }
            )

        async def valid():
            http.fetch.side_effect = None
            http.fetch.return_value = SimpleNamespace(**good)
            await ask(self.spec.parent_source, "abyss")
            return next(iter(registry.entries))

        for override in (
            SourceError(),
            TimeoutError(),
            {"final_url": "https://other.invalid/"},
            {"body": bytes(1024**2 + 1)},
            {"body": b"not json"},
            {"headers": {"Content-Type": "text/plain"}},
        ):
            ticket = await valid()
            if isinstance(override, Exception):
                http.fetch.side_effect = override
            else:
                http.fetch.return_value = SimpleNamespace(**{**good, **override})
            await ask(self.spec.parent_source, "abyss")
            before = http.fetch.await_count
            self.assertIn("error", await ask(self.spec.media_source, ticket))
            self.assertEqual(before, http.fetch.await_count)
        ticket = await valid()
        http.fetch.return_value = SimpleNamespace(
            status_code=200,
            body=png(),
            final_url=self.url,
            headers={"Content-Type": "image/png"},
        )
        self.assertIn("body", await ask(self.spec.media_source, ticket))
        self.assertEqual(registry.budget.calls, 1)
        other_url = self.url.replace("-2", "-3")
        good["body"] = self.raw.replace(self.url.encode(), other_url.encode())
        next_ticket = await valid()
        self.assertNotEqual(ticket, next_ticket)
        self.assertEqual(registry.budget.calls, 1)
        self.assertIn("error", await ask(self.spec.media_source, ticket))
        http.fetch.return_value = SimpleNamespace(
            status_code=200,
            body=png(),
            final_url=other_url,
            headers={"Content-Type": "image/png"},
        )
        self.assertIn("body", await ask(self.spec.media_source, next_ticket))

    async def test_late_media_from_the_old_index_cannot_publish_or_close_the_new_index(
        self,
    ):
        entered, finish = asyncio.Event(), asyncio.Event()

        async def delayed(request):
            entered.set()
            await finish.wait()
            return SimpleNamespace(
                final_url=self.url,
                status_code=200,
                headers={"Content-Type": "text/html"},
                body=b"invalid",
            )

        port = InvocationMedia(
            self.spec,
            SimpleNamespace(HttpRequest=lambda *a: a),
            SimpleNamespace(fetch=delayed),
            "4" * 32,
        )
        await port.bind_parent(self.raw, port.revision)
        old = next(iter(port.entries))
        pending = asyncio.create_task(port.media(old))
        await entered.wait()
        port.invalidate_parent()
        await port.bind_parent(self.raw.replace(b"-2/0", b"-3/0"), port.revision)
        new = next(iter(port.entries))
        finish.set()
        with self.assertRaises(ValueError):
            await pending
        self.assertTrue(port.live)
        self.assertNotEqual(new, old)
        self.assertIn(new, port.entries)
