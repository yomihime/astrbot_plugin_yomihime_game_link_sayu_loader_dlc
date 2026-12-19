import asyncio
from collections import Counter
from http.client import IncompleteRead
from pathlib import Path
import ssl
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx2

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
import resource_broker
from plugin_downloads import Downloads
from plugin_resource_mirror import DEFAULT_MIRRORS
from port_errors import OfflineNetwork, StartupTransferLimit, Unsupported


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
