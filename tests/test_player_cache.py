"""Exercise both halves of the player GET protocol with an isolated service."""

import asyncio
import json
from contextlib import contextmanager
from pathlib import Path
from queue import Queue
import secrets
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from packages.sayu_loader.sayu import player_sources
from contracts.support.runtime_fixture import adapter

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
sys.modules.setdefault("player_sources", player_sources)
import player_http  # noqa: E402
from player_cache import SavedReads, cache_player_calls  # noqa: E402
from plugin_bindings import binding_scope  # noqa: E402


URL = "https://bbs-api-os.hoyolab.com/game_record/card/wapi/getGameRecordCard"


class PlayerCacheTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.loader = adapter(None)
        sdk = self.loader.ygl
        sdk.PlayerReadExpectation = SimpleNamespace
        sdk.HttpRequest = lambda source, path, method, **rest: SimpleNamespace(
            source_id=source, path=path, method=method, headers=None, **rest,
        )
        self.cache = SavedReads()
        self.addCleanup(self.cache.close)
        self.receipts = {}
        self.requests = []
        self.checks = []
        self.approval = True
        self.current = True
        self.headers = {"content-type": "application/json"}
        self.secret = secrets.token_hex(12)
        self.frames = []
        self.on_check = None

    async def fetch_player(self, request, *, expected):
        request.headers = {}
        self.requests.append((request, expected))
        return SimpleNamespace(
            status_code=200, final_url=URL, headers=self.headers,
            body=json.dumps({"read": len(self.requests)}).encode(),
        )

    async def can_reuse_player_read(self, request, *, expected):
        self.assertTrue(any(original is request and identity == expected for original, identity in self.requests))
        self.checks.append(request)
        if self.on_check:
            self.on_check()
        if self.approval == "revoked":
            raise self.loader.ygl.AccessDenied()
        return self.approval

    @contextmanager
    def invoke(self, actor="one", service=None):
        nonce = secrets.token_hex(16)
        reader = self.loader.PlayerReads("sayugs", nonce, service or self, receipts=self.receipts)
        responses = Queue()

        async def answer(frame):
            try:
                response = await reader.reply(frame)
                responses.put(json.dumps(response).encode() + b"\n")
            except BaseException:
                responses.put(b"")
                raise

        def send(frame):
            self.assertNotIn(self.secret, repr(frame))
            self.frames.append(frame)
            pending.append(asyncio.create_task(answer(frame)))

        # Keep the real pipe decoder; only replace its byte stream.
        pending = []
        stream = SimpleNamespace(buffer=SimpleNamespace(readline=lambda limit: responses.get(timeout=3)))
        with (
            patch.object(sys, "stdin", stream),
            binding_scope(actor, "test", True, account_records=True),
            player_http.player_scope("sayugs", nonce, send, actor, "test", saved_reads=self.cache),
        ):
            yield reader
        for task in pending:
            task.result()

    @cache_player_calls(360)
    async def query(self, account="7"):
        async def current():
            return self.current

        raw = await player_http.read_account(URL, {"uid": account}, account, self.secret, guard=current)
        return json.loads(raw)

    async def test_same_owner_rechecked_in_each_command_and_different_owner_cold(self):
        with self.invoke():
            first = await self.query()
            self.assertIs(await self.query(), first)
        with self.invoke():
            self.assertEqual(await self.query(), first)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(len(self.checks), 2)
        with self.invoke("two"):
            self.assertEqual(await self.query(), {"read": 2})
        with self.invoke():
            self.assertEqual(await self.query("8"), {"read": 3})
            self.assertEqual(await self.query(), first)
        self.assertEqual(len(self.checks), 3)
        self.secret = secrets.token_hex(12)
        with self.invoke():
            self.assertEqual(await self.query(), {"read": 4})
        self.assertEqual(len(self.checks), 3)

    async def test_revocation_and_invalid_verdict_do_not_fetch_again(self):
        for verdict in ("revoked", None, 1):
            with self.invoke():
                self.approval = True
                await self.query()
                count = len(self.requests)
                self.approval = verdict
                with self.assertRaises(player_http.MissingPlayerAuthority):
                    await self.query()
                self.assertEqual(len(self.requests), count)
            self.cache.clear()

    async def test_row_changed_during_check_no_stale_result(self):
        with self.invoke():
            await self.query()
            self.on_check = lambda: setattr(self, "current", False)
            self.assertEqual(await self.query(), {"read": 2})
        self.assertEqual(len(self.checks), 1)

    async def test_expired_receipt_is_cold_and_no_store_never_retained(self):
        with self.invoke():
            await self.query()
        self.approval = False
        self.headers["Cache-Control"] = "no-store"
        with self.invoke():
            self.assertEqual(await self.query(), {"read": 2})
            self.assertEqual(await self.query(), {"read": 3})
        self.assertEqual(len(self.checks), 1)
        self.assertFalse(self.cache._items)
        self.assertFalse(self.cache._timers)

    async def test_receipt_cannot_change_caller_input_or_use_older_host(self):
        with self.invoke() as reader:
            await self.query()
            original, = self.frames
            check = {**original, "verify_read": next(iter(self.receipts)), "seq": 2}
            with self.assertRaises(ValueError):
                await reader.reply(check)
            del check["remember"]
            for invalid in (True, "", "old"):
                with self.assertRaises(ValueError):
                    await reader.reply({**check, "verify_read": invalid})
            denied = await reader.reply({**check, "account_id": "9"})
            self.assertEqual(denied["error"], "player_read_unavailable")
            self.assertFalse(self.checks)
        with self.invoke(service=SimpleNamespace(fetch_player=self.fetch_player)):
            with self.assertRaises(player_http.MissingPlayerAuthority):
                await self.query()
        self.assertEqual(len(self.requests), 1)

    async def test_fetch_only_service_cannot_issue_a_reuse_receipt(self):
        service = SimpleNamespace(fetch_player=self.fetch_player)
        with self.invoke(service=service):
            self.assertEqual(await self.query(), {"read": 1})
            self.assertEqual(await self.query(), {"read": 2})
        self.assertFalse(self.receipts)
        self.assertFalse(self.cache._items)
        self.assertFalse(self.checks)

    async def test_cache_dies_with_generation(self):
        with self.invoke():
            await self.query()
        self.cache.close()
        with self.invoke():
            self.assertEqual(await self.query(), {"read": 2})
        self.assertFalse(self.cache._items)
        self.assertFalse(self.cache._timers)
