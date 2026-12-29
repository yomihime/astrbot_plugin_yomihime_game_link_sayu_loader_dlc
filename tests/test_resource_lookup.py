"""Remote asset discovery, mirror selection and private JSON cache misses."""

import asyncio
import json
import ssl
import sys
import unittest
from collections import Counter
from hashlib import sha256
from http.client import IncompleteRead
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit

import httpx2

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "worker")]
from contracts.support.resource_fixture import resource_snapshot
import resource_broker
from plugin_downloads import Downloads
from plugin_minigg import MiniGG, MiniggNotFoundError, _write_cache
from plugin_resource_mirror import DEFAULT_MIRRORS
from port_errors import OfflineNetwork, StartupTransferLimit, Unsupported
from resource_broker import MAX_INDEX, allowed, fetch
from sayu_build.resource_policy import from_snapshot


class PlatformIndexTests(unittest.TestCase):
    origin = "https://mirror.example.org"
    source = """from gsuid_core.utils.download_resource.download_core import download_all_file
def target_package():
    return 'test-3.12'
PLATFORM = target_package()
async def load():
    mapping = {'resource/known': OTHER, f'resource/build/{PLATFORM}/tools': HERE,
               f'resource/build/{user}/secret': THERE}
    unreferenced = {f'resource/{PLATFORM}/ignored': OTHER}
    await download_all_file('Fixture', mapping)
"""
    target = "win-amd64/cpython-312"
    declaration = "Fixture/resources.py"
    base = origin + "/Fixture/resource/build/test-3.12/tools/"

    def setUp(self):
        self.archive, self.lock = resource_snapshot(
            Path(self.enterContext(TemporaryDirectory())), "Fixture", {self.declaration: self.source},
        )
        self.spec = {
            "declaration": self.declaration,
            "sha256": sha256(self.source.encode()).hexdigest(),
            "binding": "PLATFORM",
            "resolver": "target_package",
            "targets": {self.target: "test-3.12", "win-amd64/cpython-313": "test-3.13"},
        }
        indexes = {}
        self.policy = {"platform_indexes": self.spec, "bulk_mirrors": [self.origin]}
        _, directories = from_snapshot(
            self.archive, self.lock, platform_indexes=indexes, policy=self.policy
        )
        self.assertEqual(indexes[self.target], {self.base})
        self.assertEqual(directories, ["resource/known"])
        self.profile = SimpleNamespace(
            PACKAGE="Fixture",
            STATIC_RESOURCE_DIRECTORIES=directories,
            STATIC_RESOURCE_URLS=(),
            PUBLIC_IMAGE_ORIGINS=(),
            PUBLIC_BULK_MIRRORS=(self.origin,),
            STATIC_PLATFORM_INDEXES=indexes,
        )
        self.enterContext(
            patch("resource_broker.sysconfig.get_platform", return_value="win-amd64")
        )
        self.enterContext(
            patch(
                "resource_broker.sys.implementation",
                SimpleNamespace(cache_tag="cpython-312"),
            )
        )

    def test_declaration_and_resolver_must_match(self):
        for value in (
            {"sha256": "0" * 64},
            {"resolver": "unused"},
            {"declaration": "Fixture/other.py"},
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                from_snapshot(
                    self.archive,
                    self.lock,
                    platform_indexes={},
                    policy=dict(self.policy, platform_indexes={**self.spec, **value}),
                )

    def test_transport_never_receives_undeclared_url(self):
        with patch("plugin_public_http.read_public_https") as read:
            for url in (
                self.base.removesuffix("/"),
                self.base + "sub/",
                self.base + "plugin.pyd",
                self.base + "archive.json",
                self.base + "cover.png",
                self.base + "?query",
                self.base.replace("tools/", "else/"),
                self.base.replace("test-3.12", "test-3.13"),
                self.base.replace("mirror.example.org", "other.example.org"),
                self.base.replace("https:", "http:"),
            ):
                with self.subTest(url=url), self.assertRaises(Unsupported):
                    fetch(url, MAX_INDEX, self.profile)
            read.assert_not_called()

    def test_read_is_bounded_and_listing_cannot_grant_files(self):
        path = urlsplit(self.base).path
        body = f'<html><title>Index of {path}</title><pre><a href="module.pyd">module.pyd</a> 01-Jan-2000 00:00 141</pre></html>'.encode()
        with patch(
            "plugin_public_http.read_public_https", return_value=(200, [], body)
        ) as read:
            self.assertEqual(
                allowed(self.base, self.profile), ("exact_index", MAX_INDEX)
            )
            self.assertEqual(
                fetch(self.base, 2 * MAX_INDEX, self.profile),
                (200, [("Content-Type", "text/html")], body),
            )
            read.assert_called_once_with(
                self.base, MAX_INDEX, accept="text/html", skip_error_body=True
            )
            with self.assertRaises(Unsupported):
                fetch(self.base + "module.pyd", 1024, self.profile)
            self.assertEqual(read.call_count, 1)

    def test_denied_missing_redirect_and_empty_are_not_successes(self):
        cases = [(status, b"denied") for status in (301, 302, 307, 403, 404)]
        cases.extend((200, body) for body in (
            b"", b"<pre>error</pre>", b"<title>Index of /wrong/</title><pre></pre>",
            f"<title>Index of {urlsplit(self.base).path}</title><pre>".encode(),
        ))
        for status, body in cases:
            headers = [] if status == 200 else [("Location", self.base + "sub/")]
            with (
                self.subTest(status=status, body=body),
                patch("plugin_public_http.read_public_https", return_value=(status, headers, body)) as read,
            ):
                if status == 200:
                    with self.assertRaises(Unsupported):
                        fetch(self.base, MAX_INDEX, self.profile)
                else:
                    self.assertEqual(fetch(self.base, MAX_INDEX, self.profile), (status, [], b""))
                read.assert_called_once()


class MirrorSpeedTests(unittest.IsolatedAsyncioTestCase):
    def mirror(self, handler, **kwargs):
        return Downloads(Path.cwd(), transport=httpx2.MockTransport(handler), **kwargs).mirror

    async def test_validate_entire_list_before_first_request(self):
        calls = []

        def respond(request):
            calls.append(str(request.url))
            return httpx2.Response(200, content=b"Index of /")

        base = "https://mirror.example.org/cache"
        mirror = self.mirror(respond, bulk_mirrors=[base])
        for other in ("http://mirror.example.org/cache", "https://other.example.org",
                      base + "/file", base + "?q", base + "#", base + "//", base + "/.."):
            with self.subTest(other=other), self.assertRaises(Unsupported):
                await mirror.find_fastest_url({"ok": base, "bad": other})
        self.assertFalse(calls)
        self.assertEqual(await mirror.find_fastest_url({"source": base + "/"}), ("source", base + "/"))
        self.assertEqual(calls, [base + "/"])

    async def test_denied_or_incomplete_probe_does_not_publish_another_success(self):
        for error in (PermissionError(), ssl.SSLError(), IncompleteRead(b""), StartupTransferLimit()):
            calls = Counter()
            entered = asyncio.Event()
            release = asyncio.Event()

            async def respond(request):
                base = str(request.url).rstrip("/")
                calls[base] += 1
                if base == DEFAULT_MIRRORS[0] and calls[base] == 1:
                    entered.set()
                    await release.wait()
                    raise error
                return httpx2.Response(200, content=b"Index of /")

            mirror = self.mirror(respond)
            async with asyncio.timeout(5):
                leader = asyncio.create_task(mirror.check_speed())
                await entered.wait()
                waiter = asyncio.create_task(mirror.check_speed())
                await asyncio.sleep(0)
                self.assertFalse(waiter.done())
                release.set()
                with self.assertRaises(type(error)):
                    await leader
                tag, base = await waiter
                self.assertIn(base, DEFAULT_MIRRORS)
                self.assertEqual(await mirror.check_speed(), (tag, base))
                self.assertEqual(calls, Counter(DEFAULT_MIRRORS * 2))

    async def test_empty_result_shared_with_batch_and_retried_after_limited_startup(self):
        calls = []

        def respond(request):
            calls.append(str(request.url))
            raise OfflineNetwork()

        mirror = self.mirror(respond, plugin="Fixture")
        with patch.object(resource_broker, "CLIENT", SimpleNamespace(budget=None)):
            with resource_broker.startup_resources():
                results = await asyncio.gather(*(mirror.check_speed() for _ in range(5)))
                self.assertEqual(results, [("", "")] * 5)
                self.assertEqual(len(calls), len(DEFAULT_MIRRORS))
            self.assertEqual(await mirror.check_speed(), ("", ""))
            await mirror.download_all_file("Fixture", {})
            self.assertEqual(len(calls), 2 * len(DEFAULT_MIRRORS))


class MiniGGTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve() / "resources"
        self.port = MiniGG(self.root)

    async def test_cache_is_atomic_and_persists_across_instances(self):
        fetch = AsyncMock(
            return_value=(SimpleNamespace(status_code=200), b'{"name":"fixture"}')
        )
        ports = [MiniGG(self.root), self.port]
        with patch.object(MiniGG, "_get", fetch):
            results = await asyncio.gather(
                *[ports[i % 2].get_character_info("fixture") for i in range(16)]
            )
        self.assertEqual(results, [{"name": "fixture"}] * 16)
        fetch.assert_awaited_once()
        cache = self.root / "DATA_CACHE_PATH" / "get_character_info"
        self.assertEqual([p.name for p in cache.iterdir()], ["fixture.json"])
        self.assertEqual(json.loads((cache / "fixture.json").read_bytes()), results[0])
        new = MiniGG(self.root)
        with patch.object(new, "_get", side_effect=AssertionError("unexpected HTTP")):
            self.assertEqual(await new.get_character_info("fixture"), results[0])

    async def test_concurrent_publishers_and_open_readers_agree_on_one_entry(self):
        path = self.root / "entry.json"
        published = await asyncio.gather(
            *(asyncio.to_thread(_write_cache, path, {"value": i}) for i in range(16))
        )
        self.assertEqual(published, [published[0]] * 16)
        with path.open("rb") as reader:
            self.assertEqual(
                await asyncio.to_thread(_write_cache, path, {"value": -1}), published[0]
            )
            self.assertEqual(json.load(reader), published[0])
        self.assertEqual(list(self.root.iterdir()), [path])

    async def test_cache_misses_retry_transport_exceptions(self):
        for expected, response in (
            (OSError, OSError("unavailable")),
            (MiniggNotFoundError, (SimpleNamespace(status_code=404), b'{"error":"missing"}')),
        ):
            with self.subTest(error=expected.__name__), patch.object(
                self.port, "_get", new=AsyncMock(side_effect=[response])
            ):
                with self.assertRaises(expected) as error:
                    await self.port.get_talent_info("fixture")
                if expected is MiniggNotFoundError:
                    self.assertEqual(error.exception.raw, {"error": "missing"})
                self.assertFalse(any(self.root.rglob("*.json")))

    async def test_confines_cache_and_transport(self):
        with patch.object(
            self.port, "_get", side_effect=AssertionError("unexpected HTTP")
        ):
            with self.assertRaises(ValueError):
                await self.port.get_character_info("test", cache_path=self.root.parent)
            for name in ("../other", "name:stream", "NUL", "some\\file"):
                with self.subTest(name=name), self.assertRaises(ValueError):
                    await self.port.get_character_info(name)
            for path in (
                "//other.test",
                "https://other.test/x",
                "/../external",
                "x?override=1",
            ):
                with self.subTest(path=path), self.assertRaises(ValueError):
                    await self.port.minigg_request(path, "name")
