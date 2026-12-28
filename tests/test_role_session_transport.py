"""The host must fence indeterminate issuance even when the plugin retries."""

import asyncio
import json
import secrets
import time
import unittest
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import AsyncMock

from contracts.support.runtime_fixture import adapter


@dataclass(frozen=True)
class ExchangeResult:
    code: int
    reference: str | None


@dataclass(frozen=True)
class ReferenceField:
    purpose: str
    version: int
    reference: str


@dataclass(frozen=True)
class FieldsResult:
    code: int
    fields: tuple = ()
    account_alias: str | None = None
    profile_json: str | None = None


@dataclass(frozen=True)
class DeviceResult:
    code: int
    fingerprint: str
    device_id: str
    seed_id: str
    seed_time: str


class RoleSessionTransportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        loader = self.loader = adapter(None)
        self.sdk = loader.ygl
        loader.ygl.PlayerReadExpectation = SimpleNamespace
        loader.ygl.HttpRequest = lambda source, path, method, query=(), body=None: SimpleNamespace(
            source_id=source, path=path, method=method, query=query, body=body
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

    def reference_frame(self, source, kind, **fields):
        return dict(
            player_reference=source, kind=kind, account_id="1",
            credential_sha256=self.frame["credential_sha256"], invocation=self.nonce,
            seq=self.reader.sequence + 1, **fields,
        )

    def field_exchange(self):
        self.sdk.PlayerExchangeFieldsResult = FieldsResult
        self.sdk.PlayerReferenceField = ReferenceField
        self.reader.module = "sayugs"
        self.reader.http.exchange_player_fields = AsyncMock()
        return self.reader.http.exchange_player_fields

    async def test_device_stage_must_match_source_and_metadata_type(self):
        self.sdk.PlayerDeviceResult = DeviceResult
        for source, module, stage, code, denied in (
            ("sayu_role_device", "sayugs", "initialize", 0, (
                ("sayuww", {}), ("sayugs", {"projection": "account_tokens"}),
                ("sayusr", {"kind": "cookie"}), ("sayusr", {"kind": "device_register"}),
                ("sayugs", {"kind": "device_login"}), ("sayugs", {"kind": "device_save"}),
            )),
            ("sayu_player_cn", "sayusr", "register", -1, (
                ("sayusr", {"player_reference": "sayu_player_os"}), ("sayusr", {"projection": "account_tokens"}),
                ("sayusr", {"kind": "device_other"}), ("sayusr", {"account_id": ""}),
            )),
        ):
            with self.subTest(source=source, stage=stage):
                self.reader = self.loader.PlayerReads(module, self.nonce, SimpleNamespace(fetch_player=self.fetch))
                scalar = self.reader.http.exchange_player_reference = AsyncMock()
                frame = self.reference_frame(source, "device_" + stage)
                metadata = [secrets.token_hex(8) for _ in range(3)] + ["1700000000000"]
                device = AsyncMock(return_value=DeviceResult(code, *metadata))
                if stage == "initialize":
                    self.reader.http.exchange_player_device = device
                for owner, changes in denied:
                    self.reader.module = owner
                    with self.subTest(module=owner, changes=changes), self.assertRaises(ValueError):
                        await self.reader.reply(frame | changes)
                self.reader.module = module
                device.assert_not_called()
                if stage == "register":
                    self.assertEqual((await self.reader.reply(frame))["error"], "player_read_unavailable")
                    frame["seq"] += 1
                    self.reader.http.exchange_player_device = device
                reply = await self.reader.reply(frame)
                self.assertEqual((reply["code"], reply["metadata"]), (code, metadata))
                device.assert_awaited_once_with(
                    source, account_id="1", stage=stage, input_sha256=frame["credential_sha256"]
                )
                for invalid in (ExchangeResult(-1, None), DeviceResult(False, *metadata),
                                DeviceResult(-1, *metadata[:3], "bad")):
                    device.return_value = invalid
                    reply = await self.reader.reply(dict(frame, seq=self.reader.sequence + 1))
                    self.assertEqual(reply["error"], "player_exchange_unknown")
                scalar.assert_not_called()
        self.fetch.assert_not_called()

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

    async def test_account_resource_rejects_role_before_dispatch(self):
        frame = dict(self.frame)
        frame["owner_form"] = frame.pop("role_session")
        frame["resource"] = "session_status"
        with self.assertRaises(ValueError):
            await self.reader.reply(frame)
        self.fetch.assert_not_called()
        path = "/user/login/log"
        self.fetch.return_value = SimpleNamespace(
            status_code=200,
            headers={"Content-Type": "application/json"},
            body=b'{"code":0}',
            final_url="https://api.kurobbs.com" + path,
        )
        await self.reader.reply({**frame, "role_id": None, "region": None})
        request = self.fetch.await_args.args[0]
        self.assertEqual((request.method, request.path), ("POST", path))
        self.assertIsNone(self.fetch.await_args.kwargs["expected"].role_id)

    def test_versioned_scalar_reference_is_session_only(self):
        from packages.sayu_loader.sayu.player_sources import valid_exchange_result

        token = secrets.token_hex(32)
        session = "v2_ygls1_" + token
        self.assertTrue(valid_exchange_result("session", 0, session))
        self.assertFalse(valid_exchange_result("cookie", 0, session))
        self.assertFalse(valid_exchange_result("cookie", 0, "v2_yglc1_" + token))
        for value in ("v2_" + session, session[:-1], session + "0", "v2_" + token):
            self.assertFalse(valid_exchange_result("session", 0, value))

    async def test_secondary_cookie_has_no_primary_or_cross_module_projection(self):
        self.sdk.PlayerExchangeResult = ExchangeResult
        self.reader.http.exchange_player_reference = exchange = AsyncMock(return_value=ExchangeResult(-100, None))
        frame = self.reference_frame("sayu_gs_badge_cn", "cookie")
        self.reader.module = "sayusr"
        with self.assertRaises(ValueError):
            await self.reader.reply(frame)
        self.reader.module = "sayugs"
        for change in ({"kind": "session"}, {"projection": "account_tokens"}, {"projection": "game_session"}):
            with self.assertRaises(ValueError):
                await self.reader.reply({**frame, **change})
        exchange.assert_not_called()
        for seq, source in enumerate(("sayu_gs_badge_cn", "sayu_gs_badge_os"), 1):
            result = await self.reader.reply({**frame, "seq": seq, "player_reference": source})
            self.assertEqual(result["code"], -100)
            self.assertEqual(exchange.await_args.args, (source,))

    async def test_reference_is_limited_to_issuer_purpose_and_module(self):
        self.sdk.PlayerExchangeResult = ExchangeResult
        token = secrets.token_hex(32)
        frame = self.reference_frame("sayu_player_os", "cookie")
        with self.assertRaises(ValueError):
            await self.reader.reply(frame)
        self.reader.module = "sayugs"
        legacy = self.reader.http.resolve_player_reference = AsyncMock()
        self.assertEqual(
            (await self.reader.reply(frame))["error"], "player_read_unavailable"
        )
        legacy.assert_not_called()
        self.reader.http.exchange_player_reference = exchange = AsyncMock(
            return_value=ExchangeResult(0, "ygls1_" + token)
        )
        self.assertEqual(
            (await self.reader.reply({**frame, "seq": 2}))["error"], "player_exchange_unknown"
        )
        exchange.return_value = ExchangeResult(0, "yglc1_" + token)
        self.assertEqual(
            (await self.reader.reply({**frame, "seq": 3}))["reference"],
            exchange.return_value.reference,
        )
        exchange.assert_awaited_with(
            "sayu_player_os",
            kind="cookie",
            account_id="1",
            input_sha256=frame["credential_sha256"],
        )
        exchange.return_value = ExchangeResult(-100, None)
        reply = await self.reader.reply({**frame, "seq": 4})
        self.assertEqual((reply["code"], reply["reference"]), (-100, None))
        for seq, invalid in enumerate((ExchangeResult(True, None), ExchangeResult(-100, "extra")), 5):
            exchange.return_value = invalid
            reply = await self.reader.reply({**frame, "seq": seq})
            self.assertEqual(reply["error"], "player_exchange_unknown")
        unknown = self.sdk.SourceHttpError()
        unknown.code = "outcome_unknown"
        exchange.side_effect = unknown
        calls = exchange.await_count
        reply = await self.reader.reply({**frame, "seq": 7})
        self.assertEqual(reply["error"], "player_exchange_unknown")
        self.assertEqual(exchange.await_count, calls + 1)
        legacy.assert_not_called()

    async def test_domestic_cookie_and_session_grants_cannot_be_interchanged(self):
        exchange = self.field_exchange()
        cookie = ReferenceField("cookie", 2, "v2_yglc1_" + secrets.token_hex(32))
        session = ReferenceField("session", 2, "v2_ygls1_" + secrets.token_hex(32))
        for kind, projection, field, other, key in (
            ("cookie", "account_tokens_cn_v1", cookie, session, "cookie_token"),
            ("session", "app_session_cn_v1", session, cookie, "session"),
        ):
            frame = self.reference_frame("sayu_player_cn", kind, projection=projection)
            for change in ({"kind": other.purpose}, {"player_reference": "sayu_player_os"}):
                with self.assertRaises(ValueError):
                    await self.reader.reply({**frame, **change, "seq": self.reader.sequence + 1})
            exchange.assert_not_awaited()
            exchange.return_value = FieldsResult(0, (field,), "fixture")
            reply = await self.reader.reply({**frame, "seq": self.reader.sequence + 1})
            self.assertEqual(reply["fields"], {key: field.reference, "mid": "fixture"})
            for invalid in ((field, other), (other,), (ReferenceField(kind, 1, "not-a-reference"),)):
                exchange.return_value = FieldsResult(0, invalid)
                reply = await self.reader.reply({**frame, "seq": self.reader.sequence + 1})
                self.assertEqual(reply["error"], "player_exchange_unknown")
            exchange.reset_mock()

    async def test_complete_scoped_fields_or_a_single_explicit_error(self):
        self.sdk.PlayerExchangeFieldsResult = FieldsResult
        self.sdk.PlayerReferenceField = ReferenceField
        self.reader.module = "sayugs"
        scalar = self.reader.http.exchange_player_reference = AsyncMock()
        frame = self.reference_frame("sayu_player_os", "cookie", projection="account_tokens")
        self.assertEqual((await self.reader.reply(frame))["error"], "player_read_unavailable")
        exchange = self.reader.http.exchange_player_fields = AsyncMock()
        cookie = ReferenceField("cookie", 2, "v2_yglc1_" + secrets.token_hex(32))
        session = ReferenceField("session", 1, "ygls1_" + secrets.token_hex(32))
        login = ReferenceField("login", 2, "v2_ygll1_" + secrets.token_hex(32))
        valid = FieldsResult(0, (cookie, session, login), "fixture-alias")
        exchange.return_value = valid
        reply = await self.reader.reply({**frame, "seq": 2})
        self.assertEqual(reply["fields"], {
            "cookie_token": cookie.reference, "session": session.reference,
            "ltoken": login.reference, "mid": valid.account_alias,
        })
        exchange.return_value = FieldsResult(-100)
        reply = await self.reader.reply({**frame, "seq": 3})
        self.assertEqual((reply["code"], reply["fields"]), (-100, None))
        for seq, invalid in enumerate((
            FieldsResult(0, (session,)), FieldsResult(0, (cookie, cookie)),
            FieldsResult(0, (ReferenceField("cookie", 1, cookie.reference),)),
            FieldsResult(0, (ReferenceField("cookie", 1, session.reference),)),
            FieldsResult(0, (cookie,), "extra=value"), FieldsResult(-100, (cookie,)),
            ExchangeResult(0, cookie.reference),
        ), 4):
            exchange.return_value = invalid
            self.assertEqual(
                (await self.reader.reply({**frame, "seq": seq}))["error"], "player_exchange_unknown"
            )
        calls = exchange.await_count
        for override in ({"player_reference": "sayu_player_cn"}, {"kind": "session"}):
            with self.assertRaises(ValueError):
                await self.reader.reply({**frame, "seq": self.reader.sequence + 1, **override})
        self.assertEqual(exchange.await_count, calls)
        scalar.assert_not_awaited()

    async def test_role_profile_requires_owner_role_alias_and_an_unversioned_reference(self):
        exchange = self.field_exchange()
        frame = self.reference_frame("sayu_gs_key_cn", "session", role_id="2", projection="role_session_v1")
        ref = ReferenceField("session", 1, "ygls1_" + secrets.token_hex(32))
        info = dict(subject="1", role="2", authkey_ver=1, sign_type=2)
        for change in ({"player_reference": "sayu_player_cn"}, {"kind": "cookie"}, {"role_id": None}):
            with self.assertRaises(ValueError):
                await self.reader.reply({**frame, **change, "seq": 1})
        exchange.assert_not_called()
        for seq, change in enumerate(({}, {"role": "3"}, {"subject": "2"}, {"sign_type": True},
                                      {"authkey": "other"}, {"extra": "unexpected"}), 1):
            raw = json.dumps({**info, **change}, sort_keys=True, separators=(",", ":"))
            exchange.return_value = FieldsResult(0, (ref,), "2", raw)
            answer = await self.reader.reply({**frame, "seq": seq})
            if not change:
                self.assertEqual(answer["fields"], dict(authkey_ver=1, sign_type=2, authkey=ref.reference))
            else:
                self.assertEqual(answer["error"], "player_exchange_unknown")

    def test_history_rejects_query_injection_and_invalid_cursors(self):
        from packages.sayu_loader.sayu.player_sources import role_arguments

        source = "sayu_gs_history_cn"
        args = dict(page=1, gacha_type="400", timestamp=123, end_id=str(2**64 - 1))
        self.assertEqual(dict(role_arguments(source, args))["end_id"], args["end_id"])
        for patch in ({"page": True}, {"end_id": str(2**64)}, {"end_id": "01"}, {"gacha_type": "-2"},
                      {"timestamp": None}, {"authkey": "outside"}, {"region": "other"}):
            with self.assertRaises(ValueError):
                role_arguments(source, {**args, **patch})

    async def test_session_profile_refuses_unbound_or_ambiguous_metadata(self):
        scalar = self.reader.http.exchange_player_reference = AsyncMock()
        exchange = self.field_exchange()
        frame = self.reference_frame("sayu_player_cn", "session", projection="game_session_cn_v1")
        reference = ReferenceField("session", 2, "v2_ygls1_" + secrets.token_hex(32))
        info = dict(
            aid="1", mid="alias", account_name="", email="", is_email_verify=0,
            area_code="", mobile="", safe_area_code="", safe_mobile="", realname="",
            identity_code="", rebind_area_code="", rebind_mobile="", rebind_mobile_time="", links=[],
        )

        def encode(data):
            return json.dumps(data, sort_keys=True, separators=(",", ":"))

        exchange.return_value = FieldsResult(0, (reference,), "alias", encode(info))
        parts = await self.reader.reply({**frame, "seq": 1})
        self.assertEqual(parts["fields"], {"token": {"token": reference.reference}, "user_info": info})
        self.assertEqual(exchange.await_args.kwargs["profile_id"], frame["projection"])
        for seq, raw in enumerate((
            None, "{}", encode({**info, "aid": "2"}), encode({**info, "mid": "another"}),
            encode({**info, "links": [{}]}), encode({**info, "is_email_verify": False}),
            encode({**info, "extra": "other"}), encode(info)[:-1] + ',"mid":"alias"}',
        ), 2):
            exchange.return_value = FieldsResult(0, (reference,), "alias", raw)
            answer = await self.reader.reply({**frame, "seq": seq})
            self.assertEqual(answer["error"], "player_exchange_unknown")
            self.assertNotIn("fields", answer)
        previous = exchange.await_count
        for patch in ({"kind": "cookie"}, {"player_reference": "sayu_player_os"}):
            with self.assertRaises(ValueError):
                await self.reader.reply({**frame, **patch, "seq": self.reader.sequence + 1})
        self.assertEqual(exchange.await_count, previous)
        scalar.assert_not_awaited()
