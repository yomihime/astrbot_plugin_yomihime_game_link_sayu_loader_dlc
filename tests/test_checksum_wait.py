"""A first resource read can share its generation's already running verifier."""

import asyncio
from concurrent.futures import Future
from hashlib import sha256
import json
from pathlib import Path
from threading import Event, Timer
from time import monotonic
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
from weakref import ref

from tests import test_resource_demand as fixture


class ChecksumWaitTest(IsolatedAsyncioTestCase):
    setUp = fixture.DemandTest.setUp
    read = fixture.DemandTest.read
    declare = fixture.DemandTest.declare

    async def configure(self, *, collection=False, valid=True):
        self.reads.hash_route = "hash"
        self.entered, self.release = Event(), Event()
        self.addCleanup(self.release.set)
        self.target = self.local / "table.json"
        name = "table.json"
        if collection:
            self.target = self.local / "models" / name
            self.reads.collections = {"wiki/art": ("models",)}
        key = "wiki/art/" + self.target.relative_to(self.local).as_posix()
        manifest = json.dumps(
            {key: sha256(b"{}" if valid else b"[]").hexdigest()}
        ).encode()
        self.checks = self.base + "/Fixture/hash/"

        def delayed():
            self.entered.set()
            if not self.release.wait(4):
                raise AssertionError("fixture checksum barrier not released")
            return manifest

        self.wire = {
            self.index: fixture.listing(
                [("models/", "-")] if collection else [(name, 2)]
            ),
            self.index + "models/": fixture.listing([(name, 2)]),
            self.index + self.target.relative_to(self.local).as_posix(): b"{}",
            self.checks: fixture.listing([("part.json", len(manifest))]),
            self.checks + "part.json": delayed,
        }
        await self.declare({"wiki/art": self.local, "hash": self.local.parent / "hash"})

    async def startup(self):
        self.reads.start()
        self.assertTrue(await asyncio.to_thread(self.entered.wait, 2))

    async def first_read(self, *, collection):
        await self.configure(collection=collection)
        with patch.object(fixture.resource_demand, "_foreground_seconds", 0.15):
            await self.startup()
            timer = Timer(0.35, self.release.set)
            timer.start()
            try:
                with self.reads.scope():
                    lease = fixture.resource_demand._scope.get()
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

    async def test_single_file_joins_once(self):
        await self.first_read(collection=False)

    async def test_collection_joins_once(self):
        await self.first_read(collection=True)

    async def test_demand_started_job_has_only_foreground_budget(self):
        await self.configure()
        with patch.object(fixture.resource_demand, "_foreground_seconds", 0.1):
            with (
                self.reads.scope(),
                self.assertRaisesRegex(TimeoutError, "still loading"),
            ):
                self.target.read_bytes()
        self.assertFalse(Path(self.target).exists())
        self.assertEqual(self.calls[self.checks], 1)

    async def test_warmed_job_never_gets_a_new_deadline(self):
        await self.configure()
        now = [100.0]
        with patch.object(
            fixture.resource_demand, "monotonic", side_effect=lambda: now[0]
        ):
            await self.startup()
            original_deadline = self.reads.warmed[self.checks][1]
            self.assertEqual(original_deadline, 124.0)
            # A timed wait returning on Windows does not establish that the
            # worker's monotonic clock has passed its original deadline.
            now[0] = original_deadline + 1
            with (
                self.reads.scope(),
                self.assertRaisesRegex(TimeoutError, "still loading"),
            ):
                self.target.read_bytes()
            self.release.set()
            with self.assertRaisesRegex(TimeoutError, "did not complete in time"):
                await asyncio.to_thread(self.reads.metadata_jobs[self.checks].result, 2)
            self.assertFalse(Path(self.target).exists())
            self.assertFalse(self.reads.checksums)

    async def test_partial_wait_cannot_publish_unverified_data(self):
        await self.configure(valid=False)
        await self.startup()
        self.release.set()
        with (
            self.reads.scope(),
            self.assertRaisesRegex(fixture.Unsupported, "incorrect"),
        ):
            self.target.read_bytes()
        self.assertFalse(Path(self.target).exists())

    def test_second_origin_only_gets_unused_wait_time(self):
        demand = fixture.resource_demand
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
        real_wait = fixture.resource_demand.wait

        def observe(*args, **kwargs):
            waiting.set()
            return real_wait(*args, **kwargs)

        with patch.object(fixture.resource_demand, "wait", observe):
            with self.reads.scope():
                reader = asyncio.create_task(asyncio.to_thread(self.target.read_bytes))
                self.assertTrue(await asyncio.to_thread(waiting.wait, 2))
                if retire:
                    self.reads.close()
                    with self.assertRaisesRegex(fixture.Unsupported, "retired"):
                        await asyncio.wait_for(reader, 1)
            if not retire:
                with self.assertRaisesRegex(fixture.Unsupported, "retired"):
                    await asyncio.wait_for(reader, 1)
        self.assertFalse(self.release.is_set())
        self.assertFalse(Path(self.target).exists())
        self.release.set()
        if not retire:
            with self.reads.scope():
                self.assertEqual(self.target.read_bytes(), b"{}")
            self.assertEqual(self.calls[self.checks], 1)

    async def test_ended_invocation_cannot_publish(self):
        await self.cancelled(retire=False)

    async def test_retired_generation_wakes_blocked_reader(self):
        await self.cancelled(retire=True)
