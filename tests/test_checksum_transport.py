"""Public checksum JSON can use gzip without changing its verification budget."""

import gzip
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
import socket
import sys
from time import monotonic
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
import plugin_public_http as public  # noqa: E402
from port_errors import Unsupported  # noqa: E402
from resource_broker import fetch  # noqa: E402
from resource_demand import ResourceReads, _Lease  # noqa: E402


class ChecksumTransport(TestCase):
    host = "mirror.example.org"
    base = "https://" + host
    profile = SimpleNamespace(
        PACKAGE="Fixture",
        SHA256_MANIFEST_DIRECTORY="hash",
        STATIC_RESOURCE_URLS=(),
        PUBLIC_IMAGE_ORIGINS=(),
        PUBLIC_BULK_MIRRORS=(base,),
        STATIC_RESOURCE_DIRECTORIES=("hash", "map"),
    )

    def read(self, path, raw, encoding, limit, *, status=200):
        stream = BytesIO(raw)
        reply = Mock(status=status, length=0, will_close=True)
        reply.read1.side_effect = stream.read
        reply.getheader.side_effect = (
            lambda name, default=None: encoding
            if name.lower() == "content-encoding"
            else default
        )
        reply.getheaders.return_value = [("Content-Encoding", encoding)]
        conn = Mock()
        conn.getresponse.return_value = reply
        peers = [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("8.8.8.8", 443))]
        with (
            patch.object(public.socket, "getaddrinfo", return_value=peers),
            patch.object(public, "_open_checked", return_value=conn),
            patch.object(public, "_mirror_connections", public._IdleConnections()),
        ):
            try:
                return fetch(self.base + path, limit, self.profile)
            finally:
                self.accepted = conn.request.call_args.kwargs["headers"][
                    "Accept-Encoding"
                ]

    def test_supported_metadata_encoding_yields_original_bytes(self):
        path = "/Fixture/hash/published.json"
        body = b'{"entries":"' + b"a" * 8192 + b'"}'
        for encoding, raw in (("gzip", gzip.compress(body)), ("identity", body)):
            with self.subTest(encoding=encoding):
                self.assertEqual(
                    self.read(path, raw, encoding, len(body)),
                    (
                        200,
                        [("Content-Type", "application/json")],
                        body,
                    ),
                )
                self.assertEqual(self.accepted, "gzip, identity")
        for path, limit in (
            ("/Fixture/map/entries.json", 8192),
            ("/Fixture/hash/nested/entries.json", 8192),
            ("/Fixture/hash/small.json", 2),
        ):
            with self.subTest(path=path):
                self.assertEqual(self.read(path, b"{}", "identity", limit)[2], b"{}")
                self.assertEqual(self.accepted, "identity")

    def test_rejects_partial_trailing_or_over_budget_data(self):
        path = "/Fixture/hash/manifest.json"
        limit = 4096
        valid = gzip.compress(b"{}")
        broken_crc = bytearray(valid)
        broken_crc[-8] ^= 1
        for raw in (
            valid[:-1],
            bytes(broken_crc),
            valid + gzip.compress(b"{}"),
            valid + b"extra",
            gzip.compress(b" " * limit + b"{}"),
            b"a" * (limit + 1),
        ):
            with self.subTest(wire=len(raw)), self.assertRaises(Unsupported):
                self.read(path, raw, "gzip", limit)
        self.assertEqual(
            self.read(path, valid, "gzip", limit, status=403), (403, [], b"")
        )

    def test_largest_manifests_start_first_on_the_existing_three_lanes(self):
        order = []
        pool_sizes = []

        class Pool(ThreadPoolExecutor):
            def __init__(self, max_workers):
                pool_sizes.append(max_workers)
                super().__init__(max_workers)

            def submit(self, function, item):
                order.append(item[0])
                return super().submit(function, item)

        data = {
            "first.json": b"{}",
            "large.json": b"{}" + b" " * 128,
            "middle.json": b"{}" + b" " * 32,
        }
        reads = ResourceReads(SimpleNamespace(root=Path.cwd()), self.profile, None)
        listing = [(key, str(len(value))) for key, value in data.items()]

        def read(url, size, end):
            return data[url.rsplit("/", 1)[1]]

        with (
            patch("resource_demand.ThreadPoolExecutor", Pool),
            patch.object(reads, "_index", return_value=listing),
            patch.object(reads, "_read", side_effect=read),
        ):
            self.assertEqual(
                reads._load_checksums(
                    "https://example.org/", _Lease(reads, end=monotonic() + 5)
                ),
                {},
            )
        self.assertEqual(pool_sizes, [3])
        self.assertEqual(order, ["large.json", "middle.json", "first.json"])
