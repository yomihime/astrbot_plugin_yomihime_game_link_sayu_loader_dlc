"""Player read requests, profile binding and reuse receipts on the real local protocol."""

import asyncio
import json
from contextlib import contextmanager
from pathlib import Path
from queue import Queue
import secrets
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from packages.sayu_loader.sayu import player_sources
from contracts.support.runtime_fixture import adapter

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
sys.modules.setdefault("player_sources", player_sources)
import player_http  # noqa: E402
from player_cache import SavedReads, cache_player_calls  # noqa: E402
from plugin_bindings import binding_scope  # noqa: E402


URL = "https://bbs-api-os.hoyolab.com/game_record/card/wapi/getGameRecordCard"


class PlayerService(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.loader = adapter(None)
        self.sdk = self.loader.ygl
        self.sdk.PlayerReadExpectation = SimpleNamespace
        self.sdk.HttpRequest = lambda source, path, method, query=(), body=None: SimpleNamespace(
            source_id=source, path=path, method=method, query=query, body=body, headers=None,
        )


class PlayerCacheTest(PlayerService):
    async def asyncSetUp(self):
        await super().asyncSetUp()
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
            with self.subTest(verdict=verdict), self.invoke():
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
            del check["remember"]
            for change in ({"remember": original["remember"]}, {"verify_read": True},
                           {"verify_read": ""}, {"verify_read": "old"}):
                with self.subTest(change=change), self.assertRaises(ValueError):
                    await reader.reply(check | change)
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


class PlayerRequestTests(PlayerService):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.fetch = AsyncMock()
        self.nonce = secrets.token_hex(16)
        self.reader = self.loader.PlayerReads("sayugs", self.nonce, SimpleNamespace(fetch_player=self.fetch))
        self.role = str(secrets.randbelow(100_000_000))
        self.digest = secrets.token_hex(32)

    def read_frame(self, source, region, **kwargs):
        return dict(
            player_get=source, account_id="1", role_id=self.role, region=region,
            invocation=self.nonce, seq=self.reader.sequence + 1,
            credential_sha256=self.digest, **kwargs,
        )

    async def reject_reads(self, frame, changes):
        calls = self.fetch.call_count
        for change in changes:
            with self.subTest(source=frame["player_get"], change=change), self.assertRaises(ValueError):
                await self.reader.reply(frame | change)
        self.assertEqual(self.fetch.call_count, calls)

    async def require_application(self, frame):
        calls = self.fetch.call_count
        with self.assertRaisesRegex(ValueError, "missing application comparison"):
            await self.reader.reply(frame)
        self.assertEqual(self.fetch.call_count, calls)
        frame["application_sha256"] = secrets.token_hex(32)

    async def assert_read(self, frame, url, *, source=None, query=(), body=None):
        self.fetch.return_value = SimpleNamespace(
            status_code=200, headers={"Content-Type": "application/json"}, final_url=url, body=b"{}"
        )
        calls = self.fetch.await_count
        self.assertIn("body", await self.reader.reply(frame))
        self.assertEqual(self.fetch.await_count, calls + 1)
        request = self.fetch.await_args.args[0]
        self.assertEqual(request.source_id, source or frame["player_get"])
        self.assertEqual(request.path, "/" + url.split("/", 3)[3])
        self.assertEqual((request.method, request.query, request.body), ("POST" if body else "GET", query, body))
        expected = self.fetch.await_args.kwargs["expected"]
        for field in ("role_id", "region", "credential_sha256", "application_sha256"):
            self.assertEqual(getattr(expected, field, None), frame.get(field))

    async def test_role_json_preserves_identifiers_and_fixed_get_has_no_body(self):
        self.reader.module = "sayugs"
        ids = {"character_ids": [3, "007", 3]}
        items = {"items": ["007", 1, 1]}
        for resource, region, fields, invalid, changes, url, source, body in (
            ("sayu_gs_char_detail_os", "os_usa", ids, (
                {}, dict(ids, role_id="2"), {"character_ids": [True]}, {"character_ids": [1] * 129},
            ), ({"arguments": {"page": "1"}}, {"player_get": "sayu_gs_index_os"}),
             "https://bbs-api-os.hoyolab.com/game_record/genshin/api/character/detail",
             "sayu_player_os", b'{"character_ids":[3,"007",3]}'),
            ("sayu_gs_compute_cn", "cn_gf01", items, (
                dict(items, uid="1"), {"items": [True]}, {"items": []},
                {"items": [{"region": "os_usa"}]}, {"items": [1] * 257},
            ), (), "https://api-takumi.mihoyo.com/event/e20200928calculate/v3/batch_compute",
             "sayu_calc_cn", b'{"items":["007",1,1]}'),
            ("sayu_gs_app_hard_cn", "cn_gf01", {"need_detail": True}, (
                {}, {"need_detail": 1}, {"need_detail": False}, {"need_detail": True, "server": "cn_gf01"},
            ), ({"arguments": {}}, {"region": "os_usa"}, {"role_id": None}),
             "https://api-takumi-record.mihoyo.com/game_record/app/genshin/api/hard_challenge",
             "sayu_gs_app_hard_cn", None),
        ):
            with self.subTest(resource=resource):
                frame = self.read_frame(resource, region)
                if region == "os_usa":
                    await self.reject_reads(frame, [{}])
                frame["role_json"] = fields
                if region == "cn_gf01":
                    await self.require_application(frame)
                await self.reject_reads(frame, ({"role_json": data} for data in invalid))
                await self.reject_reads(frame, changes)
                await self.assert_read(frame, url, source=source, body=body)

    async def test_ordered_get_rejects_changed_query_route_or_identity(self):
        self.reader.module = "sayugs"
        calculator = self.read_frame("sayu_gs_calculate_cn", "cn_gf01", application_sha256=secrets.token_hex(32))
        await self.reject_reads(calculator, ({"arguments": args} for args in (
            {}, {"avatar_id": True}, {"avatar_id": 1, "uid": "2"},
        )))
        calendar = dict(lang="zh-cn", game_biz="hk4e_cn", activity_id=20220301153521, year=2023)
        home = dict(act_id="e202311201442471", lang="zh-cn")
        date = dict(year="2024", month="2", day="29")
        for resource, region, args, invalid, changes, url, source in (
            ("sayu_gs_draw_calendar_cn", "cn_gf01", calendar, (
                dict(calendar, year="2023"), dict(calendar, activity_id=False), dict(calendar, badge_uid="1"),
            ), ({"player_get": "sayu_gs_draw_index_cn"}, {"player_get": "sayu_gs_regtime_cn"},
                {"region": "os_asia"}, {"role_json": {}}),
             "https://hk4e-api.mihoyo.com/event/birthdaystar/account/calendar", "sayu_gs_draw_calendar_cn"),
            ("sayu_gs_home_cn", "cn_gf01", home, (
                dict(home, lang="en"), dict(home, uid="3"), dict(home, act_id="e202304121516551"), {},
            ), ({"role_id": None}, {"region": "os_usa"}, {"player_get": "sayu_sr_home_cn"},
                {"forward_role": True}, {"player_get": "sayu_gs_sign_cn"}),
             "https://api-takumi.mihoyo.com/event/luna/hk4e/home", "sayu_gs_home_cn"),
            ("sayu_gs_widget_cn", "cn_gf01", {"game_id": 2}, (
                {}, {"game_id": "2"}, {"game_id": 2.0}, {"game_id": 6},
                {"game_id": 2, "role_id": "2"}, {"game_id": 2, "uid": "1"},
            ), (), "https://api-takumi-record.mihoyo.com/game_record/genshin/aapi/widget/v2", "sayu_player_cn"),
            ("sayu_gs_season_os", "os_usa", date, (
                {}, dict(date, year="2023"), dict(date, role_id="2"), dict(date, day=True), {"month": "2", "day": "29"},
            ), (), "https://bbs-api-os.hoyolab.com/game_record/genshin/wapi/query_tool", "sayu_player_os"),
        ):
            with self.subTest(resource=resource):
                frame = self.read_frame(resource, region, arguments=args)
                if region == "cn_gf01":
                    await self.require_application(frame)
                await self.reject_reads(frame, changes)
                await self.reject_reads(frame, ({"arguments": data} for data in invalid))
                await self.assert_read(frame, url, source=source, query=tuple((k, str(v)) for k, v in args.items()))

    async def test_role_roster_and_calculator_bind_origin_profile_and_arguments(self):
        self.reader.module = "sayusr"
        fields = dict(game="hkrpg", lang="zh-cn", item_id="1001", tab_from="TabOwned", change_target_level="0")
        avatar_changes = [{"need_wiki": v} for v in (False, "True", "1")]
        calc_changes = [
            *({"item_id": i} for i in (0, "0", "01", "-1", "1&uid=2", "2147483648")),
            {"game": "other"}, {"change_target_level": "1"},
        ]
        for resource, region, args, changes, expected, url in (
            ("sayu_sr_avatar_cn", "prod_gf_cn", {"need_wiki": "true"}, avatar_changes,
             "sayu_player_cn", "https://api-takumi-record.mihoyo.com/game_record/app/hkrpg/api/avatar/info"),
            ("sayu_sr_avatar_os", "prod_official_usa", {"need_wiki": "false"}, avatar_changes,
             "sayu_player_os", "https://bbs-api-os.hoyolab.com/game_record/hkrpg/api/avatar/info"),
            ("sayu_sr_calc_cn", "prod_gf_cn", fields, calc_changes,
             "sayu_sr_calc_cn", "https://api-takumi.mihoyo.com/event/rpgcalc/avatar/detail"),
        ):
            with self.subTest(resource=resource):
                frame = self.read_frame(resource, region, arguments=args)
                await self.require_application(frame)
                other = "prod_gf_cn" if region == "prod_official_usa" else "prod_official_usa"
                await self.reject_reads(frame, [{"region": other}])
                invalid = [dict(args, uid="7"), dict(args, role_id="7"), {}, dict(args, server=region)]
                invalid.extend(args | change for change in changes)
                await self.reject_reads(frame, ({"arguments": item} for item in invalid))
                await self.assert_read(frame, url, source=expected, query=tuple(args.items()))

    async def test_shared_ledger_origin_still_checks_subject_region_and_month(self):
        self.reader.module = "sayusr"
        frame = self.read_frame("sayu_sr_ledger", "prod_gf_cn", arguments={"month": 3})
        await self.require_application(frame)
        await self.reject_reads(frame, (
            {"region": "os_usa"}, {"player_get": "sayu_gs_ledger_cn"},
            {"arguments": {"month": 3, "uid": "2"}}, {"request_id": "a" * 32},
            *({"arguments": {"month": month}} for month in (None, 0, True, "3", 13)),
        ))
        for seq, region in enumerate(("prod_gf_cn", "prod_official_usa"), 1):
            with self.subTest(region=region):
                await self.assert_read(dict(frame, seq=seq, region=region),
                                       "https://api-takumi.mihoyo.com/event/srledger/month_info", query=(("month", "3"),))

    async def test_application_records_require_a_profile_and_exact_query(self):
        self.reader.module = "sayusr"
        proof = secrets.token_hex(32)
        fields = {"need_all": "true", "schedule_type": "2"}
        for resource in ("index", "rogue_tourn", "challenge"):
            query = {"arguments": fields} if resource == "challenge" else {}
            read = self.read_frame(f"sayu_sr_{resource}_os", "prod_official_usa", **query)
            await self.reject_reads(read, ({}, {"application_sha256": ""}, {"application_sha256": proof, "region": "os_usa"}))
            read["application_sha256"] = proof
            invalid = (
                {}, {"schedule_type": "2"}, dict(fields, need_all=True),
                dict(fields, schedule_type=2), dict(fields, schedule_type="3"),
                dict(fields, role_id="2"), dict(fields, server="prod_official_asia"),
            ) if resource == "challenge" else (fields,)
            await self.reject_reads(read, ({"arguments": args} for args in invalid))
        for period in ("1", "2"):
            with self.subTest(period=period):
                frame = self.read_frame("sayu_sr_challenge_os", "prod_official_usa", application_sha256=proof,
                                        arguments={"schedule_type": period, "need_all": "true"})
                await self.assert_read(frame, "https://bbs-api-os.hoyolab.com/game_record/hkrpg/api/challenge",
                                       source="sayu_player_os", query=(("need_all", "true"), ("schedule_type", period)))

    async def test_device_comparison_is_never_dropped_on_an_older_host(self):
        self.reader.module = "sayusr"
        frame = self.read_frame("sayu_sr_note_os", "prod_official_asia", application_sha256=secrets.token_hex(32))
        await self.assert_read(frame, "https://bbs-api-os.hoyolab.com/game_record/hkrpg/api/note", source="sayu_player_os")
        self.reader.http.fetch_player = AsyncMock()

        def legacy(account_id, role_id, region, credential_sha256):
            raise AssertionError("issuer comparison was discarded")

        self.sdk.PlayerReadExpectation = legacy
        self.assertEqual((await self.reader.reply(dict(frame, seq=2)))["error"], "player_read_unavailable")
        self.reader.http.fetch_player.assert_not_called()

    async def test_domestic_records_require_enrollment_and_reject_changed_schema(self):
        for module, resource, region in (
            ("sayugs", "sayu_gs_note_cn", "cn_gf01"),
            ("sayusr", "sayu_sr_note_cn", "prod_gf_cn"),
        ):
            with self.subTest(resource=resource):
                self.reader.module = module
                await self.require_application(self.read_frame(resource, region))
        self.reader.module = "sayusr"
        for name in ("challenge", "challenge_story", "challenge_boss", "challenge_peak"):
            fields = dict(isPrev="true", need_all="true", schedule_type="3" if name == "challenge_peak" else "2")
            frame = self.read_frame(f"sayu_sr_{name}_cn", "prod_gf_cn", arguments=fields)
            await self.require_application(frame)
            await self.reject_reads(frame, (
                {"region": "prod_official_usa"}, {"arguments": dict(fields, isPrev="false")},
                {"arguments": dict(fields, isprev="true")}, {"arguments": dict(fields, server="other")},
                {"arguments": dict(fields, schedule_type="2" if name == "challenge_peak" else "3")},
                {"role_json": {}},
            ))
        self.reader.module = "sayugs"
        for name in ("detail", "list"):
            frame = self.read_frame(f"sayu_gs_char_{name}_cn", "cn_gf01", role_json={"character_ids": [7, 42, 7]})
            await self.require_application(frame)
            await self.reject_reads(frame, (
                {"role_json": {}}, {"role_json": {"character_ids": [True]}},
                {"role_json": {"character_ids": [7], "role_id": "2"}},
                {"region": "os_usa"}, {"arguments": {"page": "1"}},
            ))
        self.fetch.assert_not_called()
