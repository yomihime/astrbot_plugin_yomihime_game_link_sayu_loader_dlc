"""The host must fence indeterminate issuance even when the plugin retries."""

import asyncio
import secrets
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from test_module_worker_recovery import adapter


class RoleSessionTransportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        loader = adapter(None)
        loader.ygl.PlayerReadExpectation = SimpleNamespace
        loader.ygl.HttpRequest = lambda source, path, method: SimpleNamespace(
            source_id=source, path=path, method=method
        )
        self.fetch = AsyncMock()
        self.nonce = secrets.token_hex(16)
        self.reader = loader.PlayerReads(
            "sayuww", self.nonce, SimpleNamespace(fetch_player=self.fetch)
        )
        self.frame = {
            "role_session": "sayu_waves_roles",
            "role_id": str(secrets.randbelow(100_000_000)),
            "region": secrets.token_hex(16),
            "credential_sha256": secrets.token_hex(32),
            "invocation": self.nonce,
            "seq": 1,
            "deadline_ns": time.monotonic_ns() + 10**10,
        }

    async def test_cancel_after_dispatch_fences_native_retry(self):
        started = asyncio.Event()

        async def block(request, *, expected):
            self.assertEqual(request.method, "POST")
            self.assertEqual(request.path, "/aki/roleBox/requestToken")
            self.assertIsNone(expected.account_id)
            self.assertEqual(expected.role_id, self.frame["role_id"])
            self.assertEqual(expected.region, self.frame["region"])
            started.set()
            await asyncio.Future()

        self.fetch.side_effect = block
        first = asyncio.create_task(self.reader.reply(self.frame))
        await asyncio.wait_for(started.wait(), 2)
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        second = await self.reader.reply({**self.frame, "seq": 2})
        self.assertEqual(second["error"], "upstream_error")
        self.fetch.assert_awaited_once()

    async def test_expired_before_dispatch_preserves_later_request(self):
        self.assertEqual(
            (await self.reader.reply({**self.frame, "deadline_ns": 1}))["error"],
            "timeout",
        )
        self.fetch.assert_not_called()
        self.fetch.return_value = SimpleNamespace(
            status_code=200,
            headers={"Content-Type": "application/json"},
            final_url="https://api.kurobbs.com/aki/roleBox/requestToken",
            body=b'{"code":405,"data":{}}',
        )
        for seq in (2, 3):
            self.assertIn("body", await self.reader.reply({**self.frame, "seq": seq}))
        self.assertEqual(self.fetch.await_count, 2)
