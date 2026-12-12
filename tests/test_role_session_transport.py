"""The host must fence indeterminate issuance even when the plugin retries."""

import asyncio
import secrets
import time
import unittest
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import AsyncMock

from test_module_worker_recovery import adapter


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


@dataclass(frozen=True)
class DeviceResult:
    code: int
    fingerprint: str
    device_id: str
    seed_id: str
    seed_time: str


class RoleSessionTransportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        loader = adapter(None)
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

    async def test_private_device_stage_is_typed_and_source_bound(self):
        self.sdk.PlayerDeviceResult = DeviceResult
        self.reader.module = "sayusr"
        source = "sayu_player_cn"
        frame = {
            "player_reference": source, "kind": "device_register",
            "account_id": "1", "credential_sha256": self.frame["credential_sha256"],
            "invocation": self.nonce, "seq": 1,
        }
        scalar = self.reader.http.exchange_player_reference = AsyncMock()
        for changed in ({"player_reference": "sayu_player_os"}, {"projection": "account_tokens"},
                        {"kind": "device_other"}, {"account_id": ""}):
            with self.assertRaises(ValueError):
                await self.reader.reply({**frame, **changed})
        self.assertEqual((await self.reader.reply(frame))["error"], "player_read_unavailable")
        metadata = [secrets.token_hex(8) for _ in range(3)] + ["1700000000000"]
        device = self.reader.http.exchange_player_device = AsyncMock(
            return_value=DeviceResult(-1, *metadata)
        )
        reply = await self.reader.reply(dict(frame, seq=2))
        device.assert_awaited_once_with(
            source, account_id="1", stage="register", input_sha256=frame["credential_sha256"]
        )
        self.assertEqual((reply["code"], reply["metadata"]), (-1, metadata))
        for seq, result in enumerate((
            ExchangeResult(-1, None), DeviceResult(False, *metadata),
            DeviceResult(-1, *metadata[:3], "bad"),
        ), 3):
            device.return_value = result
            reply = await self.reader.reply(dict(frame, seq=seq))
            self.assertEqual(reply["error"], "player_exchange_unknown")
        scalar.assert_not_called()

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

    async def test_reference_is_limited_to_issuer_purpose_and_module(self):
        self.sdk.PlayerExchangeResult = ExchangeResult
        token = secrets.token_hex(32)
        frame = {
            "player_reference": "sayu_player_os",
            "kind": "cookie",
            "account_id": "1",
            "credential_sha256": self.frame["credential_sha256"],
            "invocation": self.nonce,
            "seq": 1,
        }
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

    async def test_complete_scoped_fields_or_a_single_explicit_error(self):
        self.sdk.PlayerExchangeFieldsResult = FieldsResult
        self.sdk.PlayerReferenceField = ReferenceField
        self.reader.module = "sayugs"
        scalar = self.reader.http.exchange_player_reference = AsyncMock()
        frame = {
            "player_reference": "sayu_player_os",
            "projection": "account_tokens",
            "kind": "cookie",
            "account_id": "1",
            "credential_sha256": self.frame["credential_sha256"],
            "invocation": self.nonce,
            "seq": 1,
        }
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

    async def test_role_json_post_only_carries_the_declared_identifier_list(self):
        self.reader.module = "sayugs"
        frame = {
            "player_get": "sayu_gs_char_detail_os",
            "role_id": self.frame["role_id"],
            "account_id": "1",
            "region": "os_usa",
            "invocation": self.nonce,
            "seq": 1,
            "credential_sha256": self.frame["credential_sha256"],
        }
        ids = {"character_ids": [3, "007", 3]}
        for extra in (
            {}, {"role_json": {}}, {"role_json": {**ids, "role_id": "2"}},
            {"role_json": {"character_ids": [True]}},
            {"role_json": {"character_ids": [1] * 129}},
            {"role_json": ids, "arguments": {"page": "1"}},
            {"role_json": ids, "player_get": "sayu_gs_index_os"},
        ):
            with self.assertRaises(ValueError):
                await self.reader.reply({**frame, **extra})
        self.fetch.assert_not_called()
        self.fetch.return_value = SimpleNamespace(
            status_code=200, headers={"Content-Type": "application/json"},
            final_url="https://bbs-api-os.hoyolab.com/game_record/genshin/api/character/detail",
            body=b"{}",
        )
        result = await self.reader.reply({**frame, "role_json": ids})
        self.assertIn("body", result)
        request = self.fetch.await_args.args[0]
        self.assertEqual((request.method, request.query), ("POST", ()))
        self.assertEqual(request.body, b'{"character_ids":[3,"007",3]}')
        self.assertEqual(self.fetch.await_args.kwargs["expected"].role_id, frame["role_id"])

    async def test_calculator_sources_cannot_substitute_identity_or_application(self):
        self.reader.module = "sayugs"
        frame = {
            "player_get": "sayu_gs_compute_cn", "account_id": "1",
            "role_id": self.frame["role_id"], "region": "cn_gf01",
            "credential_sha256": self.frame["credential_sha256"],
            "invocation": self.nonce, "seq": 1,
        }
        body = {"items": ["007", 1, 1]}
        with self.assertRaises(ValueError):
            await self.reader.reply(dict(frame, role_json=body))
        frame["application_sha256"] = "b" * 64
        for invalid in (
            {**body, "uid": "1"}, {"items": [True]}, {"items": []},
            {"items": [{"region": "os_usa"}]}, {"items": [1] * 257},
        ):
            with self.assertRaises(ValueError):
                await self.reader.reply(dict(frame, role_json=invalid))
        query = dict(frame, player_get="sayu_gs_calculate_cn")
        for args in ({}, {"avatar_id": True}, {"avatar_id": 1, "uid": "2"}):
            with self.assertRaises(ValueError):
                await self.reader.reply(dict(query, arguments=args))
        self.fetch.assert_not_called()
        self.fetch.return_value = SimpleNamespace(
            status_code=200, headers={"Content-Type": "application/json"},
            final_url="https://api-takumi.mihoyo.com/event/e20200928calculate/v3/batch_compute",
            body=b"{}",
        )
        self.assertIn("body", await self.reader.reply(dict(frame, role_json=body)))
        request = self.fetch.await_args.args[0]
        self.assertEqual(request.source_id, "sayu_calc_cn")
        self.assertEqual(request.body, b'{"items":["007",1,1]}')

    async def test_activity_read_cannot_change_role_application_or_fixed_fields(self):
        self.reader.module = "sayugs"
        fields = {"act_id": "e202311201442471", "lang": "zh-cn"}
        frame = {
            "player_get": "sayu_gs_home_cn", "account_id": "1",
            "role_id": self.frame["role_id"], "region": "cn_gf01",
            "credential_sha256": self.frame["credential_sha256"],
            "invocation": self.nonce, "seq": 1, "arguments": fields,
        }
        with self.assertRaises(ValueError):
            await self.reader.reply(frame)
        frame["application_sha256"] = "b" * 64
        for change in (
            {"role_id": None}, {"region": "os_usa"}, {"player_get": "sayu_sr_home_cn"},
            {"arguments": dict(fields, lang="en")}, {"arguments": dict(fields, uid="3")},
            {"arguments": dict(fields, act_id="e202304121516551")}, {"forward_role": True},
            {"player_get": "sayu_gs_sign_cn"}, {"arguments": {}},
        ):
            with self.assertRaises(ValueError):
                await self.reader.reply(dict(frame, **change))
        self.fetch.assert_not_called()
        self.fetch.return_value = SimpleNamespace(
            status_code=200, headers={"Content-Type": "application/json"},
            final_url="https://api-takumi.mihoyo.com/event/luna/home", body=b"{}",
        )
        self.assertIn("body", await self.reader.reply(frame))
        self.assertEqual(self.fetch.await_args.args[0].query, tuple(fields.items()))
        self.assertEqual(self.fetch.await_args.kwargs["expected"].role_id, frame["role_id"])

    async def test_shared_ledger_origin_still_checks_subject_region_and_month(self):
        self.reader.module = "sayusr"
        frame = {
            "player_get": "sayu_sr_ledger", "account_id": "1",
            "role_id": self.frame["role_id"], "region": "prod_gf_cn",
            "credential_sha256": self.frame["credential_sha256"],
            "invocation": self.nonce, "seq": 1, "arguments": {"month": 3},
        }
        with self.assertRaises(ValueError):
            await self.reader.reply(frame)
        frame["application_sha256"] = "b" * 64
        for month in (None, 0, True, "3", 13):
            with self.assertRaises(ValueError):
                await self.reader.reply(dict(frame, arguments={"month": month}))
        for change in (
            {"region": "os_usa"}, {"player_get": "sayu_gs_ledger_cn"},
            {"arguments": {"month": 3, "uid": "2"}}, {"request_id": "a" * 32},
        ):
            with self.assertRaises(ValueError):
                await self.reader.reply(dict(frame, **change))
        self.fetch.assert_not_called()
        self.fetch.return_value = SimpleNamespace(
            status_code=200, headers={"Content-Type": "application/json"},
            final_url="https://api-takumi.mihoyo.com/event/srledger/month_info",
            body=b"{}",
        )
        for seq, region in enumerate(("prod_gf_cn", "prod_official_usa"), 1):
            self.assertIn("body", await self.reader.reply(dict(frame, seq=seq, region=region)))
            request = self.fetch.await_args.args[0]
            self.assertEqual(request.source_id, "sayu_sr_ledger")
            self.assertEqual(request.query, (("month", "3"),))
            self.assertEqual(self.fetch.await_args.kwargs["expected"].region, region)

    async def test_fixed_session_query_cannot_select_another_game_or_role(self):
        self.reader.module = "sayugs"
        frame = {
            "player_get": "sayu_gs_widget_cn",
            "role_id": self.frame["role_id"],
            "account_id": "1",
            "region": "cn_gf01",
            "invocation": self.nonce,
            "seq": 1,
            "application_sha256": secrets.token_hex(32),
            "credential_sha256": self.frame["credential_sha256"],
        }
        for fields in (
            {}, {"game_id": "2"}, {"game_id": 2.0}, {"game_id": 6},
            {"game_id": 2, "role_id": "2"}, {"game_id": 2, "uid": "1"},
        ):
            with self.assertRaises(ValueError):
                await self.reader.reply({**frame, "arguments": fields})
        self.fetch.assert_not_called()
        self.fetch.return_value = SimpleNamespace(
            status_code=200, headers={"Content-Type": "application/json"},
            final_url="https://api-takumi-record.mihoyo.com/game_record/genshin/aapi/widget/v2",
            body=b"{}",
        )
        result = await self.reader.reply({**frame, "arguments": {"game_id": 2}})
        self.assertIn("body", result)
        self.assertEqual(self.fetch.await_args.args[0].query, (("game_id", "2"),))
        self.assertEqual(self.fetch.await_args.kwargs["expected"].role_id, frame["role_id"])

    async def test_role_query_validates_dates_and_rejects_identity_injection(self):
        self.reader.module = "sayugs"
        frame = {
            "player_get": "sayu_gs_season_os",
            "role_id": self.frame["role_id"],
            "account_id": "1",
            "region": "os_usa",
            "invocation": self.nonce,
            "seq": 1,
            "credential_sha256": self.frame["credential_sha256"],
        }
        date_fields = {"year": "2024", "month": "2", "day": "29"}
        for arguments in (
            {}, {**date_fields, "year": "2023"}, {**date_fields, "role_id": "2"},
            {**date_fields, "day": True}, {"month": "2", "day": "29"},
        ):
            with self.assertRaises(ValueError):
                await self.reader.reply({**frame, "arguments": arguments})
        self.fetch.assert_not_called()
        self.fetch.return_value = SimpleNamespace(
            status_code=200, headers={"Content-Type": "application/json"},
            final_url="https://bbs-api-os.hoyolab.com/game_record/genshin/wapi/query_tool",
            body=b"{}",
        )
        result = await self.reader.reply({**frame, "arguments": date_fields})
        self.assertIn("body", result)
        self.assertEqual(self.fetch.await_args.args[0].query, tuple(date_fields.items()))

    async def test_application_records_require_a_profile_and_exact_query(self):
        self.reader.module = "sayusr"
        frame = {
            "role_id": self.frame["role_id"],
            "account_id": "1",
            "region": "prod_official_usa",
            "invocation": self.nonce,
            "seq": 1,
            "credential_sha256": self.frame["credential_sha256"],
        }
        proof = secrets.token_hex(32)
        fields = {"need_all": "true", "schedule_type": "2"}
        challenge = dict(frame, player_get="sayu_sr_challenge_os", application_sha256=proof)
        for resource in ("index", "rogue_tourn", "challenge"):
            query = {"arguments": fields} if resource == "challenge" else {}
            read = dict(frame, player_get=f"sayu_sr_{resource}_os", **query)
            for extra in ({}, {"application_sha256": ""}, {"application_sha256": proof, "region": "os_usa"}):
                with self.assertRaises(ValueError):
                    await self.reader.reply({**read, **extra})
            read["application_sha256"] = proof
            invalid = (
                {}, {"schedule_type": "2"}, dict(fields, need_all=True),
                dict(fields, schedule_type=2), dict(fields, schedule_type="3"),
                dict(fields, role_id="2"), dict(fields, server="prod_official_asia"),
            ) if resource == "challenge" else (fields,)
            for arguments in invalid:
                with self.assertRaises(ValueError):
                    await self.reader.reply({**read, "arguments": arguments})
        self.fetch.assert_not_called()
        self.fetch.return_value = SimpleNamespace(
            status_code=200, headers={"Content-Type": "application/json"},
            final_url="https://bbs-api-os.hoyolab.com/game_record/hkrpg/api/challenge",
            body=b"{}",
        )
        for seq, period in enumerate(("1", "2"), start=1):
            arguments = {"schedule_type": period, "need_all": "true"}
            result = await self.reader.reply({**challenge, "seq": seq, "arguments": arguments})
            self.assertIn("body", result)
            request = self.fetch.await_args.args[0]
            self.assertEqual(request.query, (("need_all", "true"), ("schedule_type", period)))
            self.assertEqual(self.fetch.await_args.kwargs["expected"].application_sha256, proof)

    async def test_device_comparison_is_never_dropped_on_an_older_host(self):
        self.reader.module = "sayusr"
        frame = {
            "player_get": "sayu_sr_note_os",
            "role_id": self.frame["role_id"],
            "account_id": "1",
            "region": "prod_official_asia",
            "invocation": self.nonce,
            "seq": 1,
            "credential_sha256": self.frame["credential_sha256"],
            "application_sha256": secrets.token_hex(32),
        }
        self.fetch.return_value = SimpleNamespace(
            status_code=200,
            headers={"Content-Type": "application/json"},
            final_url="https://bbs-api-os.hoyolab.com/game_record/hkrpg/api/note",
            body=b"{}",
        )
        response = await self.reader.reply(frame)
        self.assertIn("body", response)
        self.assertEqual(
            self.fetch.await_args.kwargs["expected"].application_sha256,
            frame["application_sha256"],
        )
        self.reader.http.fetch_player = AsyncMock()

        def legacy(account_id, role_id, region, credential_sha256):
            raise AssertionError("issuer comparison was discarded")

        self.sdk.PlayerReadExpectation = legacy
        self.assertEqual(
            (await self.reader.reply({**frame, "seq": 2}))["error"],
            "player_read_unavailable",
        )
        self.reader.http.fetch_player.assert_not_called()

    async def test_domestic_notes_cannot_omit_the_enrolled_profile(self):
        for module, resource, region in (
            ("sayugs", "sayu_gs_note_cn", "cn_gf01"),
            ("sayusr", "sayu_sr_note_cn", "prod_gf_cn"),
        ):
            self.reader.module = module
            frame = {
                "player_get": resource,
                "role_id": self.frame["role_id"],
                "account_id": "1",
                "region": region,
                "invocation": self.nonce,
                "seq": 1,
                "credential_sha256": self.frame["credential_sha256"],
            }
            with self.assertRaisesRegex(ValueError, "missing application comparison"):
                await self.reader.reply(frame)
        self.fetch.assert_not_called()

    async def test_domestic_records_reject_foreign_context_or_altered_schema(self):
        proof = secrets.token_hex(32)
        base = {
            "role_id": self.frame["role_id"], "account_id": "1",
            "invocation": self.nonce, "seq": 1,
            "credential_sha256": self.frame["credential_sha256"],
        }
        self.reader.module = "sayusr"
        fields = {"isPrev": "true", "need_all": "true", "schedule_type": "2"}
        for name in ("challenge", "challenge_story", "challenge_boss", "challenge_peak"):
            fields["schedule_type"] = "3" if name == "challenge_peak" else "2"
            frame = dict(base, player_get=f"sayu_sr_{name}_cn", region="prod_gf_cn", arguments=fields)
            with self.assertRaisesRegex(ValueError, "missing application comparison"):
                await self.reader.reply(frame)
            for changes in (
                {"region": "prod_official_usa"}, {"arguments": dict(fields, isPrev="false")},
                {"arguments": dict(fields, isprev="true")}, {"arguments": dict(fields, server="other")},
                {"arguments": dict(fields, schedule_type="2" if name == "challenge_peak" else "3")},
                {"role_json": {}},
            ):
                with self.assertRaises(ValueError):
                    await self.reader.reply({**frame, "application_sha256": proof, **changes})
        self.reader.module = "sayugs"
        for name in ("detail", "list"):
            frame = dict(
                base, player_get=f"sayu_gs_char_{name}_cn", region="cn_gf01",
                role_json={"character_ids": [7, 42, 7]},
            )
            with self.assertRaisesRegex(ValueError, "missing application comparison"):
                await self.reader.reply(frame)
            for changes in (
                {"role_json": {}}, {"role_json": {"character_ids": [True]}},
                {"role_json": {"character_ids": [7], "role_id": "2"}},
                {"region": "os_usa"}, {"arguments": {"page": "1"}},
            ):
                with self.assertRaises(ValueError):
                    await self.reader.reply({**frame, "application_sha256": proof, **changes})
        self.fetch.assert_not_called()
