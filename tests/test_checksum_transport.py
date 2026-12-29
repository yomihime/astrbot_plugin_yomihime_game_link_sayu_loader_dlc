"""Checksum transport and shared verifier deadlines."""

import asyncio
import gzip
import json
import socket
import sys
from concurrent.futures import Future, ThreadPoolExecutor
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from threading import Event, Timer
from time import monotonic
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import Mock, patch
from weakref import ref

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
import plugin_public_http as public
import resource_demand
from contracts.support.resource_fixture import DemandFixture, listing
from port_errors import Unsupported
from resource_broker import fetch
from resource_demand import ResourceReads, _Lease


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

    def test_reuse_requires_same_host_current_public_peer_and_complete_response(self):
        from http.client import IncompleteRead

        host = self.host
        url = self.base + "/manifest.json"

        def read():
            return public.read_public_https(url, 16, accept="*/*", reuse_connection=True)[2]

        def response(body, missing=0):
            reply = Mock(status=200, length=missing, will_close=False)
            reply.getheader.return_value = "identity"
            reply.getheaders.return_value = []
            reply.read1.side_effect = [body, b""]
            return reply

        conn = Mock(host=host)
        conn.sock.getpeername.return_value = ("8.8.8.8", 443)
        conn.getresponse.side_effect = [
            response(b"a"),
            response(b"b"),
            response(b"", missing=1),
        ]
        pool = public._IdleConnections()
        dns = [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("8.8.8.8", 443))]
        with (
            patch.object(public, "_mirror_connections", pool),
            patch.object(public.socket, "getaddrinfo", return_value=dns) as resolve,
            patch.object(public, "_open_checked", return_value=conn) as opening,
        ):
            self.assertEqual(read(), b"a")
            self.assertIsNone(pool.take("other.example.org", []))
            resolve.return_value = [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", 443))]
            with self.assertRaises(Unsupported):
                read()
            resolve.return_value = dns
            self.assertEqual(read(), b"b")
            with self.assertRaises(IncompleteRead):
                read()
            self.assertEqual(opening.call_count, 1)
            self.assertEqual(resolve.call_count, 4)
            self.assertEqual(pool.idle, [])
            conn.close.assert_called_once()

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


class ChecksumWaitTest(DemandFixture, IsolatedAsyncioTestCase):
    def hold_manifest(self, manifest):
        self.reads.hash_route = "hash"
        self.checks = self.base + "/Fixture/hash/"
        self.entered, self.release = Event(), Event()
        self.mirror_stack.callback(self.release.set)

        def delayed():
            self.entered.set()
            if not self.release.wait(4):
                raise AssertionError("fixture checksum barrier not released")
            return manifest

        return delayed

    async def configure(self, *, collection=False, valid=True):
        self.target = self.local / "table.json"
        name = "table.json"
        if collection:
            self.target = self.local / "models" / name
            self.reads.collections = {"wiki/art": ("models",)}
        key = "wiki/art/" + self.target.relative_to(self.local).as_posix()
        manifest = json.dumps(
            {key: sha256(b"{}" if valid else b"[]").hexdigest()}
        ).encode()
        delayed = self.hold_manifest(manifest)
        self.wire = {
            self.index: listing(
                [("models/", "-")] if collection else [(name, 2)]
            ),
            self.index + "models/": listing([(name, 2)]),
            self.index + self.target.relative_to(self.local).as_posix(): b"{}",
            self.checks: listing([("part.json", len(manifest))]),
            self.checks + "part.json": delayed,
        }
        await self.declare({"wiki/art": self.local, "hash": self.local.parent / "hash"})

    async def startup(self):
        self.reads.start()
        self.assertTrue(await asyncio.to_thread(self.entered.wait, 2))

    async def first_read(self, *, collection):
        await self.configure(collection=collection)
        with patch.object(resource_demand, "_foreground_seconds", 0.15):
            await self.startup()
            timer = Timer(0.35, self.release.set)
            timer.start()
            try:
                with self.reads.scope():
                    lease = resource_demand._scope.get()
                    before = monotonic()
                    if collection:
                        self.assertEqual(
                            list(self.target.parent.rglob("*.json")), [self.target]
                        )
                    self.assertEqual(self.target.read_bytes(), b"{}")
                    elapsed = monotonic() - before
                    self.assertGreater(elapsed, 0.15)
                    self.assertLessEqual(lease.end, before + 0.15 + elapsed + 0.01)
                    self.assertLess(lease.checksum_wait_remaining, 24 - 0.15)
            finally:
                self.release.set()
                timer.join()
        self.assertEqual(self.calls[self.checks], 1)
        self.assertEqual(self.calls[self.checks + "part.json"], 1)

    async def test_first_read_joins_one_checksum_job(self):
        for collection in (False, True):
            with self.subTest(collection=collection), self.mirror():
                await self.first_read(collection=collection)

    def assert_pending(self):
        with self.reads.scope(), self.assertRaisesRegex(TimeoutError, "still loading"):
            self.target.read_bytes()
        self.assertFalse(Path(self.target).exists())

    async def test_demand_started_job_has_only_foreground_budget(self):
        self.enterContext(self.mirror())
        await self.configure()
        with patch.object(resource_demand, "_foreground_seconds", 0.1):
            self.assert_pending()
        self.assertEqual(self.calls[self.checks], 1)

    async def test_warmed_job_never_gets_a_new_deadline(self):
        self.enterContext(self.mirror())
        await self.configure()
        now = [100.0]
        with patch.object(
            resource_demand, "monotonic", side_effect=lambda: now[0]
        ):
            await self.startup()
            original_deadline = self.reads.warmed[self.checks][1]
            self.assertEqual(original_deadline, 124.0)
            # A timed wait returning on Windows does not establish that the
            # worker's monotonic clock has passed its original deadline.
            now[0] = original_deadline + 1
            self.assert_pending()
            self.release.set()
            with self.assertRaisesRegex(TimeoutError, "did not complete in time"):
                await asyncio.to_thread(self.reads.metadata_jobs[self.checks].result, 2)
            self.assertFalse(Path(self.target).exists())
            self.assertFalse(self.reads.checksums)

    async def test_partial_wait_cannot_publish_unverified_data(self):
        self.enterContext(self.mirror())
        await self.configure(valid=False)
        await self.startup()
        self.release.set()
        with (
            self.reads.scope(),
            self.assertRaisesRegex(Unsupported, "incorrect"),
        ):
            self.target.read_bytes()
        self.assertFalse(Path(self.target).exists())

    def test_second_origin_only_gets_unused_wait_time(self):
        self.enterContext(self.mirror())
        demand = resource_demand
        first, second = Future(), Future()
        lease = demand._Lease(self.reads, end=112, checksum_wait_remaining=24)
        self.reads.warmed = {"first": (ref(first), 124), "second": (ref(second), 144)}
        intervals = []

        def finish(futures, *, timeout, return_when):
            intervals.append(timeout)
            job = futures[0]
            job.set_result(({}, 0))
            return {job}, set(futures[1:])

        with (
            patch.object(demand, "monotonic", side_effect=[100, 120, 122, 125]),
            patch.object(demand, "wait", finish),
        ):
            self.reads._wait_for_digests("first", first, lease)
            self.reads._wait_for_digests("second", second, lease)
        self.assertEqual(intervals, [24, 14])
        self.assertEqual(lease.checksum_wait_remaining, 1)
        self.assertEqual(lease.end, 135)

    async def cancelled(self, *, retire):
        await self.configure()
        await self.startup()
        waiting = Event()
        real_wait = resource_demand.wait

        def observe(*args, **kwargs):
            waiting.set()
            return real_wait(*args, **kwargs)

        with patch.object(resource_demand, "wait", observe):
            with self.reads.scope():
                reader = asyncio.create_task(asyncio.to_thread(self.target.read_bytes))
                self.assertTrue(await asyncio.to_thread(waiting.wait, 2))
                if retire:
                    self.reads.close()
                    with self.assertRaisesRegex(Unsupported, "retired"):
                        await asyncio.wait_for(reader, 1)
            if not retire:
                with self.assertRaisesRegex(Unsupported, "retired"):
                    await asyncio.wait_for(reader, 1)
        self.assertFalse(self.release.is_set())
        self.assertFalse(Path(self.target).exists())
        self.release.set()
        if not retire:
            with self.reads.scope():
                self.assertEqual(self.target.read_bytes(), b"{}")
            self.assertEqual(self.calls[self.checks], 1)

    async def test_expired_readers_cannot_publish(self):
        for retire in (False, True):
            with self.subTest(retire_generation=retire), self.mirror():
                await self.cancelled(retire=retire)

    async def test_declared_background_set_is_shared_and_outlives_a_slow_read(self):
        self.enterContext(self.mirror())
        doc = json.dumps({"wiki/art/first.json": sha256(b"{}").hexdigest()}).encode()
        delayed = self.hold_manifest(doc)
        checks = self.checks
        self.wire = {
            checks: listing([("one.json", len(doc))]),
            checks + "one.json": delayed,
            self.index: listing([("first.json", 2)]),
            self.index + "first.json": b"{}",
        }
        await self.declare({"wiki/art": self.local, "hash": self.local.parent / "hash"})
        self.assertFalse(self.calls)  # Actual declaration alone cannot delay ready.
        await self.startup()
        try:
            self.reads.start()
            with self.reads.scope():
                resource_demand._scope.get().end = monotonic() + 0.05
                with self.assertRaisesRegex(TimeoutError, "still loading"):
                    (self.local / "first.json").read_bytes()
            self.assertFalse(Path(self.local / "first.json").is_file())
            self.assertEqual(
                self.reads.diagnostics()["checksum_sets"][0]["state"], "loading"
            )
        finally:
            self.release.set()
        await asyncio.to_thread(self.reads.metadata_jobs[checks].result, 2)
        with self.reads.scope():
            self.assertEqual((self.local / "first.json").read_bytes(), b"{}")
        self.assertEqual(self.calls[checks + "one.json"], 1)
        self.assertEqual(self.calls[checks], 1)
        self.assertEqual(self.reads.counts["checksum_set_joined"], 1)

    async def test_retire_discards_inflight_checksum_result(self):
        self.enterContext(self.mirror())
        delayed = self.hold_manifest(b"{}")
        checks = self.checks
        self.wire = {checks: listing([("one.json", 2)]), checks + "one.json": delayed}
        await self.declare({"hash": self.local.parent / "hash"})
        await self.startup()
        try:
            self.reads.close()
        finally:
            self.release.set()
        await asyncio.to_thread(self.reads.join)
        self.assertFalse(self.reads.checksums)
        self.assertEqual(
            self.reads.diagnostics()["checksum_sets"][0]["state"], "retired"
        )
