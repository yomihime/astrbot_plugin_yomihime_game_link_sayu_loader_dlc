import sys
import subprocess
import tempfile
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
from plugin_downloads import Downloads
from port_errors import Unsupported


class StaticDownloadsTest(IsolatedAsyncioTestCase):
    def setUp(self):
        import httpx2

        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.hits = []
        buf = BytesIO()
        Image.new("RGB", (5, 3), "#452615").save(buf, "PNG")
        self.raw = buf.getvalue()

        def respond(request):
            self.hits.append(str(request.url))
            if request.url.path.endswith("/missing.png"):
                return httpx2.Response(404)
            if request.url.path.endswith("/redirect.png"):
                return httpx2.Response(
                    302, headers={"location": "https://elsewhere.invalid/"}
                )
            return httpx2.Response(200, content=self.raw)

        self.port = Downloads(
            self.root,
            transport=httpx2.MockTransport(respond),
            image_origins=["https://enka.network"],
        )
        self.url = "https://enka.network/ui/fixture.png"

    async def test_json_cache_and_remote_are_confined_independently(self):
        self.port.profile = SimpleNamespace(
            PACKAGE="Fixture", PUBLIC_BULK_MIRRORS=("https://mirror.example.test",),
            STATIC_RESOURCE_DIRECTORIES=("assets",), PUBLIC_IMAGE_ORIGINS=(), STATIC_RESOURCE_URLS=(),
        )
        root = self.root / "resources" / "Fixture"
        root.mkdir(parents=True)
        url = "https://mirror.example.test/Fixture/assets/item.json"
        foreign = self.root / "resources" / "other.json"
        foreign.write_text("{}", encoding="utf8")
        for path in (foreign, root / "item.png", root / ".." / "other.json"):
            with self.assertRaises(Unsupported):
                await self.port.get_data_from_url(url, path)
        for source in (self.url, url.replace("Fixture", "Other"), url.replace("/assets/", "/%2F/")):
            with self.assertRaises(Unsupported):
                await self.port.get_data_from_url(source, root / "item.json")
        self.assertEqual(self.hits, [])

    async def test_image_download_and_existing_cache(self):
        original = await self.port.get_image(self.url, self.root)
        self.assertEqual(original.size, (5, 3))
        small = await self.port.get_image(self.url, self.root, (2, 2))
        self.assertEqual(small.size, (2, 2))
        self.assertEqual(self.hits, [self.url])
        self.assertEqual((self.root / "fixture.png").read_bytes(), self.raw)
        self.assertEqual(
            await self.port.download(self.url, self.root, "other.png"), 200
        )
        self.assertEqual((self.root / "other.png").read_bytes(), self.raw)

    async def test_supplied_session_is_not_a_network_or_credential_grant(self):
        import httpx2

        def unexpected(request):
            self.fail("caller transport must never run")

        def authorized(request):
            self.assertNotIn("authorization", request.headers)
            self.assertNotIn("cookie", request.headers)
            self.hits.append(str(request.url))
            return httpx2.Response(302, headers={"location": "https://other.invalid/"})

        self.port.transport = httpx2.MockTransport(authorized)
        async with httpx2.AsyncClient(
            headers={"authorization": "fixture", "cookie": "test=fixture"},
            transport=httpx2.MockTransport(unexpected),
            follow_redirects=True, trust_env=False,
        ) as session:
            args = self.url, self.root, "test.png", session
            self.assertEqual(await self.port.download(*args, tag="example"), 302)
            self.assertFalse(session.is_closed)
            with self.assertRaises(Unsupported):
                await self.port.download("https://other.invalid/test.png", *args[1:])
            self.port.transport = object()
            with self.assertRaises(Unsupported):
                await self.port.download(*args)
        self.assertIsNone(await self.port.download(*args))
        self.assertEqual(self.hits, [self.url])
        self.assertFalse((self.root / "test.png").exists())

    async def test_supplied_session_uses_only_bound_broker(self):
        import httpx2
        import resource_broker

        def read(url, limit):
            self.hits.append(url)
            self.assertGreaterEqual(limit, len(self.raw))
            return 200, "image/png", self.raw

        self.port.transport = None
        with patch("plugin_public_http.read_public_https", side_effect=AssertionError("direct HTTPS")):
            async with httpx2.AsyncClient(transport=httpx2.MockTransport(self.fail), trust_env=False) as session:
                args = self.url, self.root, "test.png", session
                with patch.object(resource_broker, "CLIENT", None), self.assertRaises(Unsupported):
                    await self.port.download(*args)
                with patch.object(resource_broker, "CLIENT", SimpleNamespace(read=read)):
                    self.assertEqual(await self.port.download(*args), 200)
        self.assertEqual(self.hits, [self.url])
        self.assertEqual((self.root / "test.png").read_bytes(), self.raw)

    async def test_retired_callbacks_cannot_read_or_publish_during_reload(self):
        import httpx2

        generation = SimpleNamespace(retired=False)
        mirror = "https://mirror.example.test"
        profile = SimpleNamespace(
            PACKAGE="Fixture",
            PUBLIC_BULK_MIRRORS=(mirror,),
            STATIC_RESOURCE_DIRECTORIES=("assets",),
            PUBLIC_IMAGE_ORIGINS=(),
            STATIC_RESOURCE_URLS=(),
        )
        folder = self.root / "resources" / profile.PACKAGE
        folder.mkdir(parents=True)
        json_url = mirror + "/Fixture/assets/item.json"

        def retire(request):
            self.hits.append(str(request.url))
            generation.retired = True
            content = b'{"test":1}' if request.url.path.endswith(".json") else self.raw
            return httpx2.Response(200, content=content)

        with patch.dict(sys.modules, {"gsuid_core.app_life": generation}):
            port = Downloads(
                self.root,
                plugin=profile.PACKAGE,
                profile=profile,
                transport=httpx2.MockTransport(retire),
                image_origins=("https://enka.network",),
            )
            for fetch, args in (
                (port.download, (self.url, folder, "fixture.png")),
                (port.get_image, (self.url, folder)),
                (port.get_data_from_url, (json_url, folder / "item.json")),
            ):
                generation.retired = False
                with self.assertRaises(Unsupported):
                    await fetch(*args)
                with self.assertRaises(Unsupported):
                    await fetch(*args)
            with self.assertRaises(Unsupported):
                await port.mirror.check_speed()
        self.assertEqual(self.hits, [self.url, self.url, json_url])
        self.assertEqual(list(folder.iterdir()), [])

    async def test_non_success_keeps_prior_file(self):
        target = self.root / "cached.png"
        target.write_bytes(b"prior")
        for suffix, code in (("missing.png", 404), ("redirect.png", 302)):
            status = await self.port.download(
                "https://enka.network/ui/" + suffix, self.root, target.name
            )
            self.assertEqual(status, code)
            self.assertEqual(target.read_bytes(), b"prior")
        missing = await self.port.get_image(
            "https://enka.network/ui/missing.png", self.root
        )
        self.assertEqual(
            (missing.mode, missing.size, missing.getbbox()), ("RGBA", (256, 256), None)
        )

    async def test_unavailable_permissions(self):
        for url in (
            "https://example.org/a.png",
            "https://enka.network@localhost/a.png",
            "http://enka.network/ui/a.png",
            "https://enka.network/ui/a.png?credential=fixture",
            "https://enka.network/%2e%2e/a.png",
        ):
            with self.assertRaises(Unsupported):
                await self.port.download(url, self.root, "a.png")
        for folder, name in (
            (self.root, "../a.png"),
            (self.root.parent, "a.png"),
            (self.root, "a.py"),
        ):
            with self.assertRaises(Unsupported):
                await self.port.download(self.url, folder, name)
        with self.assertRaises(Unsupported):
            await self.port.mirror.download_all_file("Fixture", {"icons": self.root})
        self.assertEqual(self.hits, [])

    async def test_default_origins_and_offline_failures(self):
        from httpx2 import MockTransport, Response
        from plugin_resource_mirror import DEFAULT_MIRRORS
        from port_errors import OfflineNetwork

        calls = []

        def controlled(request):
            calls.append((request.url.host, request.url.path))
            if request.url.host == DEFAULT_MIRRORS[-1].split("//")[1]:
                if request.url.path == "/":
                    return Response(200, content=b"Index of /")
                return Response(404)
            raise OfflineNetwork("offline fixture")

        port = Downloads(
            self.root, plugin="Fixture", transport=MockTransport(controlled)
        )
        folder = self.root / "assets"
        result = await port.mirror.download_all_file("Fixture", {"images": folder})
        self.assertIsNone(result)
        self.assertEqual(len(calls), len(DEFAULT_MIRRORS) + 1)
        self.assertTrue(folder.is_dir())
        self.assertFalse(list(folder.iterdir()))
        diag = port.mirror.diagnostics()
        self.assertEqual(diag["counts"], {"offline": 4, "http_error": 1})
        self.assertEqual(diag["bytes_written"], 0)
        self.assertEqual(diag["failures"][-1]["stage"], "index")

    async def test_single_index_uses_only_approved_transport_namespace_and_directories(
        self,
    ):
        from httpx2 import AsyncClient, MockTransport, Response

        base = "https://mirror.example.test"
        plugin_root = base + "/Fixture"
        profile = SimpleNamespace(
            PACKAGE="Fixture",
            PUBLIC_BULK_MIRRORS=(base,),
            STATIC_RESOURCE_DIRECTORIES=("assets",),
            STATIC_RESOURCE_URLS=(),
            PUBLIC_IMAGE_ORIGINS=(),
        )
        calls = []

        def controlled(request):
            calls.append(str(request.url))
            self.assertNotIn("authorization", request.headers)
            return Response(403)

        def forbidden(request):
            raise AssertionError("caller transport used")

        mirror = Downloads(
            self.root,
            profile=profile,
            plugin="Fixture",
            transport=MockTransport(controlled),
            bulk_mirrors=(base,),
        ).mirror
        api = SimpleNamespace()
        mirror.install(api)
        async with AsyncClient(
            transport=MockTransport(forbidden), headers={"Authorization": "fixture"}
        ) as client:
            for origin, endpoint, folder, owner in (
                (base + "/Other", "assets", self.root, "Fixture"),
                (plugin_root, "assets", self.root, "Other"),
                (plugin_root, "assets", self.root.parent, "Fixture"),
                (plugin_root, "other", self.root, "Fixture"),
                (plugin_root, "assets/../secret", self.root, "Fixture"),
                (plugin_root, "assets/%2F", self.root, "Fixture"),
                (plugin_root + "?key", "assets", self.root, "Fixture"),
            ):
                with self.subTest(endpoint=endpoint), self.assertRaises(Unsupported):
                    await api.download_atag_file(
                        origin, endpoint, {endpoint: folder}, client, "", owner
                    )
            self.assertFalse(calls)
            with self.assertRaises(PermissionError):
                await api.download_atag_file(
                    plugin_root,
                    "assets/sub/",
                    {"assets": self.root},
                    client,
                    "",
                    "Fixture",
                )
            self.assertFalse(client.is_closed)
        with self.assertRaises(Unsupported):
            await api.download_atag_file(
                plugin_root, "assets", {"assets": self.root}, client, "", "Fixture"
            )
        self.assertEqual(calls, [plugin_root + "/assets/sub/"])
        # Both the off-profile destination and the HTTP refusal reach the
        # existing batch reporter. Only the latter reached a transport.
        self.assertEqual(mirror.diagnostics()["batch_outcomes"], {"failed": 2})

    async def test_nested_index_mapping_cannot_redirect_outside_the_profile(self):
        import httpx
        import httpx2

        base = "https://mirror.example.test"
        profile = SimpleNamespace(
            PACKAGE="Fixture",
            PUBLIC_BULK_MIRRORS=(base,),
            STATIC_RESOURCE_DIRECTORIES=("assets",),
            STATIC_RESOURCE_URLS=(),
            PUBLIC_IMAGE_ORIGINS=(),
        )
        folder = self.root / "cache"
        routes = {"assets": folder, "assets/sub/": self.root.parent}

        def listing(request):
            self.assertNotIn("authorization", request.headers)
            self.hits.append(str(request.url))
            return httpx2.Response(200, content=b'<pre><a href="sub/">sub/</a> -</pre>')

        def forbidden(request):
            raise AssertionError("unexpected access to caller transport")

        mirror = Downloads(
            self.root,
            profile=profile,
            plugin="Fixture",
            transport=httpx2.MockTransport(listing),
            bulk_mirrors=(base,),
        ).mirror
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(forbidden),
            headers={"Authorization": "fixture"},
        ) as client:
            with self.assertRaises(Unsupported):
                await mirror.download_atag_file(
                    base + "/Fixture", "assets", routes, client, "", "Fixture"
                )
            self.assertFalse(client.is_closed)
        self.assertEqual(self.hits, [base + "/Fixture/assets/"])
        self.assertFalse((folder / "sub").exists())
        with self.assertRaises(Unsupported):
            await mirror.download_atag_file(
                base + "/Fixture", "assets", routes, client, "", "Fixture"
            )
        for origin in (base, None):
            for mapping in (routes, {"undeclared": folder}, {"assets//": folder}):
                with self.assertRaises(Unsupported):
                    await mirror.download_all_file("Fixture", mapping, URL=origin)
        self.assertEqual(self.hits, [base + "/Fixture/assets/"])

    async def test_mirror_does_not_swallow_permission_or_integrity(self):
        from httpx2 import MockTransport, Response
        import ssl

        base = "https://fixture.example.test"
        cases = {
            "bad_tls": ssl.SSLCertVerificationError("fixture"),
            "local_acl": PermissionError("fixture"),
            "http_forbidden": 403,
            "escape": "..%2Foutside.json",
            "program": "not-data.exe",
            "damaged": "data.json",
            "short": "image.png",
        }
        for case, adversarial in cases.items():
            with self.subTest(case=case):

                def send(request):
                    if isinstance(adversarial, Exception):
                        raise adversarial
                    if isinstance(adversarial, int):
                        return Response(adversarial)
                    if request.url.path.endswith("/"):
                        html = f'<pre><a href="{adversarial}">{adversarial}</a>  17:00 2\n</pre>'
                        return Response(200, content=html.encode())
                    return Response(200, content=b"!" if case == "short" else b"xx")

                port = Downloads(
                    self.root,
                    plugin="Fixture",
                    bulk_mirrors=(base,),
                    transport=MockTransport(send),
                )
                folder = self.root / case
                with self.assertRaises(
                    (
                        Unsupported,
                        PermissionError,
                        ssl.SSLCertVerificationError,
                        ValueError,
                    )
                ):
                    await port.mirror.download_all_file(
                        "Fixture", {"images": folder}, URL=base
                    )
                self.assertTrue(port.mirror.diagnostics()["failures"])
                self.assertFalse(list(folder.iterdir()))

    async def test_dns_resolved_to_local_address_is_not_contacted(self):
        from unittest.mock import patch
        from socket import AF_INET, SOCK_STREAM

        with (
            patch(
                "socket.getaddrinfo",
                return_value=[(AF_INET, SOCK_STREAM, 6, "", ("127.0.0.1", 443))],
            ),
            patch("socket.socket") as sock,
        ):
            from plugin_public_http import read_public_https

            with self.assertRaises(Unsupported):
                read_public_https(
                    "https://approved.example.test/Fixture/", 128, accept="*/*"
                )
            sock.assert_not_called()

    async def test_offline_worker_uses_real_port_and_creates_empty_directories(self):
        worker = Path(__file__).resolve().parents[1] / "worker"
        subprocess.run(
            [
                sys.executable,
                "-IB",
                "-c",
                """
import asyncio, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from plugin_downloads import Downloads
from plugin_resource_mirror import DEFAULT_MIRRORS
from worker_storage import install_offline_guard

async def observe():
    root = Path.cwd()
    port = Downloads(root, plugin="Fixture")
    install_offline_guard()
    result = await port.mirror.download_all_file("Fixture", {"icons": root / "a", "art": root / "b"})
    evidence = port.mirror.diagnostics()
    assert result is None
    assert evidence["counts"] == {"offline": len(DEFAULT_MIRRORS), "no_available_mirror": 2}, evidence
    assert evidence["bytes_written"] == 0
    assert len(evidence["failures"]) == len(DEFAULT_MIRRORS) + 2
    assert all(folder.is_dir() and not list(folder.iterdir()) for folder in (root / "a", root / "b"))
asyncio.run(observe())
""",
                str(worker),
            ],
            cwd=self.root,
            check=True,
            timeout=25,
        )
