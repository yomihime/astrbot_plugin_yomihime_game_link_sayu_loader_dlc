from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
from offline_httpx import offline_httpx


class OfflineHttpxTests(unittest.IsolatedAsyncioTestCase):
    async def test_default_and_proxy_fail_at_request_without_tls(self):
        url = "https://offline.invalid/data"
        factories = (httpx._client.HTTPTransport, httpx._client.AsyncHTTPTransport)
        with patch("httpx._transports.default.create_ssl_context", side_effect=AssertionError("TLS pool")):
            with offline_httpx():
                for proxy in (None, "http://proxy.invalid:8123"):
                    with self.subTest(proxy=proxy), httpx.Client(proxy=proxy, trust_env=False) as client:
                        with self.assertRaises(httpx.ConnectError) as error:
                            client.get(url)
                        self.assertEqual(str(error.exception.request.url), url)
                    async with httpx.AsyncClient(proxy=proxy, trust_env=False) as client:
                        with self.assertRaises(httpx.ConnectError) as error:
                            await client.get(url)
                        self.assertEqual(str(error.exception.request.url), url)
        self.assertEqual((httpx._client.HTTPTransport, httpx._client.AsyncHTTPTransport), factories)

    async def test_explicit_transports_and_mounts_keep_native_dispatch(self):
        calls = []

        def answer(request):
            calls.append(request.url.host)
            return httpx.Response(207, text=request.url.path)

        mock = httpx.MockTransport(answer)
        with offline_httpx():
            with httpx.Client(transport=mock) as client:
                self.assertEqual(client.get("http://fixture.invalid/plain").status_code, 207)
            async with httpx.AsyncClient(
                mounts={"http://fixture.invalid": mock}, trust_env=False
            ) as client:
                self.assertEqual((await client.get("http://fixture.invalid/mounted")).text, "/mounted")
                with self.assertRaises(httpx.ConnectError):
                    await client.get("http://other.invalid/private")
        self.assertEqual(calls, ["fixture.invalid", "fixture.invalid"])
