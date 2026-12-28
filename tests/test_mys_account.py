import asyncio
from io import BytesIO
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from packages.sayu_loader.sayu import player_sources

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
import plugin_mys as mys
from plugin_bindings import binding_scope

# The builder packages this same module at the root of each worker.pyz.
sys.modules.setdefault("player_sources", player_sources)


class MysAccountTest(unittest.IsolatedAsyncioTestCase):
    def test_role_cookie_selector_binds_endpoint_device_and_role_without_raw_cookie(self):
        from plugin_role_cookie import _selector

        data = {"uid": "1", "region": "cn_gf01"}
        args = ("1", "id=example;session=fixture", "https://example.test/login", data,
                {"x-rpc-device_id": "device"}, True)
        selected = _selector(*args)
        self.assertNotIn("session=fixture", selected)
        for index, value in enumerate((
            "2", "id=example;session=other", "https://example.test/other", dict(data, uid="2"),
            {"x-rpc-device_id": "other"}, False,
        )):
            self.assertNotEqual(_selector(*args[:index], value, *args[index + 1:]), selected)

    def test_ordered_get_requires_original_fields_and_separate_issued_cookie(self):
        from plugin_account_intake import IssuerUnavailable
        from plugin_role_cookie import ordered_application

        spec = player_sources.ORDERED_GETS["sayu_gs_regtime_cn"]
        cookie = "id=example;token=fixture"
        badge = "e_hk4e_token=yglc1_" + "a" * 64
        bundle = badge + ";" + cookie
        params = dict(spec.prefix, badge_uid="1", badge_region="cn_gf01")
        args = (spec, params, {"Cookie": bundle}, cookie, {"User-Agent": "Fixture"})
        self.assertEqual(ordered_application(*args), (bundle, args[-1]))
        for value in (
            cookie, cookie + ";" + badge, bundle + ";extra=1", bundle.replace("yglc1_", "ygls1_"),
            bundle.replace("fixture", "rotated"),
        ):
            with self.assertRaises(IssuerUnavailable):
                ordered_application(spec, params, {"Cookie": value}, *args[3:])
        with self.assertRaises(IssuerUnavailable):
            ordered_application(spec, dict(reversed(list(params.items()))), *args[2:])
        with self.assertRaises(IssuerUnavailable):
            ordered_application(spec, params, dict(args[2], DS="forged"), *args[3:])

    async def test_game_cookie_selector_binds_both_fields_and_requires_its_own_grant(self):
        from plugin_account_intake import IssuerUnavailable, _game_cookie_selector, _session_credential

        value = "example-input"
        selector = _game_cookie_selector(value, self.uid)
        self.assertNotIn(value, selector)
        self.assertNotEqual(selector, _game_cookie_selector(value, self.uid + "0"))
        self.assertNotEqual(selector, _game_cookie_selector(value + "x", self.uid))
        with self.assertRaises(IssuerUnavailable):
            _session_credential(selector, self.uid, None)
        for method in (self.api.get_cookie_token, self.api.get_cookie_token_by_game_token):
            for token, uid in (
                (value, self.uid), (value, "other"), (value, 7), ("", self.uid),
                ("a" * 4097, self.uid), ("a\nb", self.uid), (True, self.uid),
            ):
                with self.assertRaises(IssuerUnavailable):
                    await method(token, uid)

    def test_cookie_templates_are_not_interchangeable(self):
        from plugin_account_intake import _cookie_binding

        source = "synthetic-input"
        template = ["app", "GET", "/sample", [["name", "value"]], ["field"]]
        original = _cookie_binding(self.uid, source, template)
        self.assertNotIn(source, original)
        self.assertNotIn("value", original)
        for index, replacement in enumerate(("other", "POST", "/other", [], ["other"])):
            changed = template.copy()
            changed[index] = replacement
            self.assertNotEqual(original, _cookie_binding(self.uid, source, changed))
        self.assertNotEqual(original, _cookie_binding(self.uid + "0", source, template))
        self.assertNotEqual(original, _cookie_binding(self.uid, source + "0", template))

    def test_device_selector_binds_session_profile_and_existing_fingerprint(self):
        from plugin_account_intake import IssuerUnavailable, _device_selector

        info = "Fixture/ExampleModel/ExampleOS/Build.Sample"
        fingerprint = "fixture-fp"
        requests = [
            ("session", info, fingerprint),
            ("other", info, fingerprint),
            ("session", info + "2", fingerprint),
            ("session", info, "other-fp"),
            ("session", info, None),
        ]
        self.assertEqual(len({_device_selector(*r) for r in requests}), len(requests))
        with self.assertRaises(IndexError):
            _device_selector("session", "invalid", fingerprint)
        for value in ("", "a" * 65, "mixed field", True):
            with self.assertRaises(IssuerUnavailable):
                _device_selector("session", info, value)

    def setUp(self):
        self.uid = "100000001"
        self.authorize = Mock(return_value={"DS": "issuer-fixture"})
        self.account = mys.Account(self.uid, "session-fixture", self.authorize)
        self.endpoint = mys.ENDPOINTS["DAILY_NOTE"]
        self.api = mys.MysApi()

    async def test_public_account_methods_dispatch_to_the_selected_region(self):
        from plugin_account_intake import IssuerUnavailable, intake_issuer

        self.assertIsInstance(self.api, mys.AccountMysApi)
        self.assertIs(
            self.api.get_stoken_by_login_ticket.__func__,
            intake_issuer.get_stoken_by_login_ticket.__func__,
        )
        cn, overseas = AsyncMock(return_value=-100), AsyncMock(return_value=-999)
        with (
            patch.object(self.api, "get_all_token_by_stoken_os", overseas),
            patch.object(self.api, "get_cookie_token_by_stoken_cn", cn),
        ):
            for is_os, expected in ((False, -100), (True, -999)):
                self.assertEqual(await self.api.get_cookie_token_by_stoken(
                    "fixture", self.uid, "", is_os=is_os,
                ), expected)
        for regional in (cn, overseas):
            regional.assert_awaited_once_with("fixture", self.uid, "")
        with self.assertRaises(IssuerUnavailable):
            await self.api.get_all_token_by_stoken_os("fixture", self.uid, "ungranted=field")
        with self.assertRaises(IssuerUnavailable):
            await self.api.get_stoken_by_login_ticket("fixture", self.uid, True)

    async def test_implicit_region_requires_a_confirmed_rejection_to_advance(self):
        from player_http import PlayerExchangeUnknown
        from plugin_account_intake import IssuerUnavailable

        for outcomes in ((-100, "session-reference"), (-100, -200), (IssuerUnavailable(),), (PlayerExchangeUnknown(),)):
            exchange = AsyncMock(side_effect=outcomes)
            with patch("plugin_account_intake._private_reference", exchange):
                if isinstance(outcomes[0], Exception):
                    with self.assertRaises(type(outcomes[0])):
                        await self.api.get_stoken_by_login_ticket("ticket", self.uid)
                else:
                    actual = await self.api.get_stoken_by_login_ticket("ticket", self.uid)
                    expected = outcomes[1]
                    if isinstance(expected, str):
                        expected = {"list": [{"name": "stoken", "token": expected}]}
                    self.assertEqual(actual, expected)
            self.assertEqual([c.args for c in exchange.await_args_list], [
                ("session", self.uid, "ticket", region) for region in (False, True)[:len(outcomes)]
            ])

    async def test_uncertain_exchange_receipts_stay_uncertain_after_submission(self):
        import player_http

        source = player_sources.SOURCES["os"]
        frame = {"player_reference": source, "kind": "cookie", "projection": "account_tokens"}
        nonce = "0" * 32
        envelope = {"source": source, "invocation": nonce, "seq": 1}
        denied = json.dumps({**envelope, "error": "player_read_unavailable"}).encode() + b"\n"
        packet = json.dumps({**envelope, "code": -100, "fields": None}).encode()
        for data, expected in (
            (b"", player_http.PlayerExchangeUnknown),
            (b"{}\n", player_http.PlayerExchangeUnknown),
            (packet, player_http.PlayerExchangeUnknown),
            (packet[:-1] + b', "code": -200}\n', player_http.PlayerExchangeUnknown),
            (denied.replace(nonce.encode(), b"other"), player_http.PlayerExchangeUnknown),
            (denied, player_http.MissingPlayerAuthority),
        ):
            writes = []
            lease = player_http.Lease("sayugs", nonce, writes.append, "actor", "adapter")
            with patch.object(sys, "stdin", SimpleNamespace(buffer=BytesIO(data))):
                with self.assertRaises(expected):
                    await player_http._locked_exchange(lease, source, frame)
            self.assertEqual(writes, [{**frame, "invocation": nonce, "seq": 1}])

    async def test_session_selector_includes_every_nonlegacy_field(self):
        from plugin_account_intake import _session_credential

        token = "v2_fixture=="
        plain = f"stuid={self.uid};stoken={token}"
        for explicit in ("", token):
            self.assertEqual(_session_credential(explicit, self.uid, plain), (token, token))
            for full in (
                plain + ";mid=alias_1",
                plain + ";mid=alias_2",
                plain.replace("stoken=", "stoken_v2="),
                plain.replace("stoken=", "stoken_v2=") + ";mid=alias_1",
            ):
                self.assertEqual(_session_credential(explicit, self.uid, full), (token, full))

    async def test_full_session_input_cannot_smuggle_cookie_fields(self):
        from plugin_account_intake import IssuerUnavailable

        exchange = AsyncMock()
        with patch("plugin_account_intake._private_reference", exchange):
            for explicit, full in (
                ("a;mid=b", None),
                ("", f"stuid={self.uid};stoken=a;mid="),
                ("", f"stuid={self.uid};stoken=a;mid=b;mid=b"),
                ("", f"stuid={self.uid};stoken=a;mid=b\n"),
                ("", f"stuid={self.uid};stoken=a;mid=" + "a" * 65),
                ("", f"stuid={self.uid};stoken=a;stoken_v2=a"),
                ("", f"stuid={self.uid};stoken=a;other=b"),
                ("", f"stuid={self.uid};stoken_v2=;mid=b"),
                ("", f"stuid={self.uid};stoken_v2=a;mid=b;"),
                ("", f"stuid={self.uid};stoken_v2=" + "a" * 4096),
                ("a", f"stuid={self.uid};stoken=b"),
                ("a", f"stuid={self.uid};stoken=b;mid=alias"),
                ("a", f"stuid={self.uid};stoken=a;account_id=other;mid=alias"),
                ("", "stuid=other;stoken=a"),
                ("", f"stuid={self.uid};stoken=a\nb"),
            ):
                with self.subTest(explicit=bool(explicit)), self.assertRaises(IssuerUnavailable):
                    await self.api.get_cookie_token_by_stoken(explicit, self.uid, full)
        exchange.assert_not_awaited()

    async def test_private_owner_scope_required_for_provisioning(self):
        for actor, adapter, private, writable in (
            ("", "adapter", True, True),
            ("actor", "", True, True),
            ("actor", "adapter", False, True),
            ("actor", "adapter", True, False),
        ):
            with self.subTest(
                actor=actor, adapter=adapter, private=private, writable=writable
            ):
                with (
                    binding_scope(actor, adapter, private, writable=writable),
                    self.assertRaises(PermissionError),
                    mys.account_scope("gs", self.account),
                ):
                    self.fail("unsupported scope was granted")
        self.assertEqual(await self.api.get_daily_data(self.uid), -51)
        self.assertEqual(
            await self.api.endpoint_request(
                self.endpoint, self.uid, cookie=self.account.cookie
            ),
            -51,
        )
        self.authorize.assert_not_called()

    async def test_injected_session_rotation_withholds_completed_http_result(self):
        import httpx2

        for field, replacement in (
            ("cookie", "replacement"),
            ("uid", "100000002"),
            ("authorize", None),
        ):
            with self.subTest(field=field):
                session = mys.Account(self.uid, "fixture", self.authorize)
                calls = []

                def reply(request):
                    calls.append(request.headers["Cookie"])
                    setattr(session, field, replacement)
                    return httpx2.Response(200, json={"retcode": 0, "data": "old"})

                client = httpx2.AsyncClient
                with (
                    binding_scope("actor", "adapter", True, writable=True),
                    mys.account_scope("gs", session),
                    patch.object(
                        httpx2,
                        "AsyncClient",
                        lambda **kw: client(
                            transport=httpx2.MockTransport(reply), **kw
                        ),
                    ),
                ):
                    value = await self.api.endpoint_request(
                        self.endpoint,
                        self.uid,
                        params={"uid": self.uid},
                        ds_mode="none",
                    )
                    self.assertEqual(value, -51)
                    self.assertEqual(calls, ["fixture"])

    async def test_lease_and_cache_are_isolated_from_other_actors_and_late_tasks(self):
        async def wait_and_read(event):
            await event.wait()
            return await self.api.get_ck(self.uid)

        event = asyncio.Event()
        with binding_scope("actor", "adapter", True, writable=True):
            with mys.account_scope("gs", self.account):
                late = asyncio.create_task(wait_and_read(event))
                self.assertEqual(await self.api.get_ck(self.uid), self.account.cookie)
                self.assertIsNone(await self.api.get_ck(self.uid, game_name="sr"))
                with patch.object(
                    self.api, "_record", new=AsyncMock(return_value={"sample": 1})
                ) as record:
                    self.assertEqual(await self.api.get_info(self.uid), {"sample": 1})
                    self.assertEqual(await self.api.get_info(self.uid), {"sample": 1})
                    record.assert_awaited_once()
                # The other actor has a cache miss. Exercise the real authorization
                # check below _record, not the successful first actor's mock.
                with binding_scope("other", "adapter", True, writable=True):
                    self.assertIsNone(await self.api.get_ck(self.uid))
                    self.assertEqual(await self.api.get_info(self.uid), -51)
                    self.authorize.assert_not_called()
            event.set()
            self.assertIsNone(await late)
            with mys.account_scope("gs", self.account):
                with patch.object(
                    self.api, "_record", new=AsyncMock(return_value={"sample": 2})
                ):
                    self.assertEqual(await self.api.get_info(self.uid), {"sample": 2})

    async def test_owner_record_routing_denials_never_open_http(self):
        with (
            binding_scope("actor", "adapter", True, writable=True),
            mys.account_scope("gs", self.account),
        ):
            for fields in (
                {"cookie": "foreign-session"},
                {"cookie_mode": "unknown"},
                {"ds_mode": "unknown"},
                {"params": {"role_id": self.uid, "uid": "100000002"}},
                {"params": {"role_id": self.uid, "server": "os_usa"}},
                {"params": {"sample": 1}},
            ):
                self.assertEqual(
                    await self.api.endpoint_request(self.endpoint, self.uid, **fields),
                    -51,
                )
            self.assertEqual(await self.api.get_ck(self.uid, mode="unknown"), self.account.cookie)
            self.assertIsNone(await self.api.get_ck("100000002", mode="unknown"))
            self.assertIsNone(await self.api.get_ck("100000002"))
            self.assertEqual(
                await self.api._mys_request(
                    self.endpoint.os,
                    header={"Cookie": self.account.cookie},
                    params={"uid": self.uid},
                ),
                -51,
            )
            for method, url in (
                ("GET", "https://example.invalid/"),
                ("POST", self.endpoint.cn),
            ):
                with self.assertRaises(NotImplementedError):
                    await self.api._mys_request(
                        url, method, {"Cookie": self.account.cookie}, {"uid": self.uid}
                    )
            self.authorize.assert_not_called()
            self.assertEqual(
                await self.api.endpoint_request(
                    self.endpoint,
                    self.uid,
                    params={"uid": self.uid},
                    header={"x-rpc-device_fp": "other"},
                ),
                -51,
            )
            self.authorize.assert_called_once()

    async def test_live_inherited_task_and_adapter_do_not_receive_lease(self):
        from plugin_mys_cache import cache_decorator

        @cache_decorator()
        async def cached_cookie(uid):
            return await self.api.get_ck(uid)

        async def child():
            self.assertIsNone(await self.api.get_ck(self.uid))
            self.assertIsNone(await cached_cookie(self.uid))
            self.assertEqual(await self.api.get_daily_data(self.uid), -51)
            with (
                self.assertRaises(PermissionError),
                mys.account_scope("gs", self.account),
            ):
                self.fail("a child task issued a grant")

        with (
            binding_scope("actor", "adapter", True, writable=True),
            mys.account_scope("gs", self.account),
        ):
            self.assertEqual(await cached_cookie(self.uid), self.account.cookie)
            await asyncio.create_task(child())
            for actor, adapter, private in (
                ("actor", "different", True),
                ("actor", "adapter", False),
                ("other", "adapter", True),
            ):
                with binding_scope(actor, adapter, private, writable=True):
                    self.assertIsNone(await self.api.get_ck(self.uid))
                    self.assertEqual(await self.api.get_daily_data(self.uid), -51)
            self.assertEqual(await self.api.get_ck(self.uid), self.account.cookie)
        self.authorize.assert_not_called()

    async def test_missing_issuer_or_empty_signature_stops_before_http(self):
        with binding_scope("actor", "adapter", True, writable=True):
            unsigned = mys.Account(self.uid, "test")
            with (
                mys.account_scope("gs", unsigned),
                self.assertRaises(NotImplementedError),
            ):
                await self.api.get_daily_data(self.uid)
            self.authorize.return_value = {}
            with mys.account_scope("gs", self.account):
                self.assertEqual(await self.api.get_daily_data(self.uid), -51)

    async def test_cancellation_and_parallel_owners_at_transport(self):
        import httpx2

        arrivals = {}
        sent = []
        both_arrived = asyncio.Event()
        release = asyncio.Event()

        async def respond(req):
            cookie = req.headers["cookie"]
            sent.append(cookie)
            arrivals[cookie] = mys._current_account.get()
            if len(arrivals) == 2:
                both_arrived.set()
            await release.wait()
            return httpx2.Response(200, json={"retcode": 0, "data": {"owner": cookie}})

        async def deliver(actor):
            account = mys.Account(self.uid, actor, self.authorize)
            with (
                binding_scope(actor, "adapter", True, writable=True),
                mys.account_scope("gs", account),
            ):
                return await self.api.get_info(self.uid)

        client = httpx2.AsyncClient
        with patch.object(
            httpx2,
            "AsyncClient",
            lambda **kw: client(transport=httpx2.MockTransport(respond), **kw),
        ):
            first = asyncio.create_task(deliver("owner-a"))
            second = asyncio.create_task(deliver("owner-b"))
            try:
                await asyncio.wait_for(both_arrived.wait(), 5)
                first.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await first
                self.assertFalse(arrivals["owner-a"].active)
                self.assertFalse(arrivals["owner-a"].owner.active)
                self.assertFalse(arrivals["owner-a"].cache)
                self.assertTrue(arrivals["owner-b"].active)
                release.set()
                self.assertEqual(await second, {"owner": "owner-b"})
                self.assertFalse(arrivals["owner-b"].active)
                self.assertFalse(arrivals["owner-b"].cache)
            finally:
                first.cancel()
                second.cancel()
                await asyncio.gather(first, second, return_exceptions=True)
        self.assertCountEqual(sent, ["owner-a", "owner-b"])

    async def test_pinned_endpoint_and_servers(self):
        ep = mys.ApiEndpoint(os="https://example.invalid/{x}", name="sample")
        self.assertTrue(ep.has_os)
        self.assertFalse(ep.has_cn)
        self.assertEqual(str(ep), ep.get(True))
        with self.assertRaisesRegex(ValueError, "endpoint sample has no cn URL"):
            ep.format(x="a")
        self.assertTrue(self.api.check_os("700000001", "sr"))
        self.assertEqual(
            self.api.get_server_id("700000001", "sr"), "prod_official_euro"
        )
        self.assertEqual(self.api.get_server_id("500000001"), "cn_qd01")

    async def test_stored_session_requires_one_unchanged_owner_through_delivery(self):
        from player_http import MissingPlayerAuthority

        row = SimpleNamespace(
            id=7, uid=self.uid, region="cn_gf01", mys_id="700000007", cookie=None,
            stoken="local-session", device_id="fixture", fp="fixture", device_info=None,
        )
        users = SimpleNamespace(
            get_gameid_name=Mock(return_value="uid"),
            select_data_by_uid=AsyncMock(return_value=row),
            select_rows=AsyncMock(),
        )
        models = SimpleNamespace(
            GsUser=users, GsUID=SimpleNamespace(get_main_uid=AsyncMock(return_value=self.uid)),
        )
        request = AsyncMock(return_value=b'{"retcode":0,"data":"local"}')

        async def read():
            return await self.api.endpoint_request(
                mys.endpoint_schema.WIDGET_RESIN, self.uid, params={"game_id": 2},
                ds_mode="web", cookie_type="stoken",
            )

        with (
            binding_scope("actor", "adapter", True, account_records=True),
            patch.object(mys, "_owner_models", return_value=models),
            patch("player_http.has_player_lease", return_value=True),
            patch("player_http.read_account", request),
        ):
            users.select_rows.return_value = [row, row]
            with self.assertRaises(MissingPlayerAuthority):
                await read()
            request.assert_not_awaited()

            changed = SimpleNamespace(**(vars(row) | {"fp": "rotated"}))
            users.select_rows.side_effect = [[row], [changed]]
            with self.assertRaises(MissingPlayerAuthority):
                await read()
            request.assert_awaited_once()

            users.select_rows.side_effect = None
            users.select_rows.return_value = [row]
            self.assertEqual(await read(), {"retcode": 0, "data": "local"})
            self.assertEqual(request.await_count, 2)
            self.assertEqual(
                request.await_args.args[1], {"role_id": self.uid, "server": row.region, "game_id": 2}
            )
            # The first selection was direct. Installing an alias invalidates
            # it even when the previous credential row has not changed.
            models.GsUID.get_main_uid.return_value = "100000009"
            with self.assertRaises(MissingPlayerAuthority):
                await request.await_args.kwargs["guard"]()
            self.assertEqual(request.await_count, 2)

    async def test_domestic_profile_rechecked_after_read(self):
        from port_errors import Unsupported

        params = {"role_id": self.uid, "server": "cn_gf01"}
        users = SimpleNamespace(select_data_by_uid=AsyncMock())
        request = AsyncMock(return_value=b'{"retcode":0,"data":{"ok":true}}')
        profile = "fixture/Model/OS/Build.sample"

        def row(info):
            return SimpleNamespace(
                id=3, uid=self.uid, region="cn_gf01", cookie=self.account.cookie,
                mys_id="test-owner", status=0, device_info=info, device_id="device", fp="fp",
            )

        async def read(header=None):
            return await self.api._read_stored_role(
                self.account, "gs", self.endpoint.cn, params, header,
                mys._StoredSession(3, "cookie", "OWNER"), lambda: True,
            )

        with (
            patch.object(mys, "_owner_models", return_value=SimpleNamespace(
                GsUser=users, GsUID=SimpleNamespace(get_main_uid=AsyncMock(return_value=self.uid)),
            )),
            patch("player_http.read_account", request),
        ):
            self.assertEqual(
                self.api._parse_device_info("invalid"), ("invalid", "PHK110", "14", "SKQ1.221119.001")
            )
            self.assertIn("Android 14; PHK110", self.api._device_user_agent("invalid", None))
            for agent in ("okhttp/4.9.3", "HYPContainer/1.3.3.182"):
                self.assertEqual(self.api._device_user_agent("invalid", agent), agent)
            users.select_data_by_uid.side_effect = [row(profile)] * 4
            with self.assertRaises(Unsupported):
                await read({"x-rpc-device_id": "foreign", "x-rpc-device_fp": "fp"})
            for untrusted in ({"Cookie": "other"}, {"cookie": "other"}, {"DS": "untrusted"}):
                with self.assertRaises(Unsupported):
                    await read(untrusted)
            request.assert_not_awaited()
            users.select_data_by_uid.side_effect = [row(profile), row(None), row(profile), row(profile)]
            self.assertEqual(await read(), -51)
            expected = request.await_args
            result = await read({"User-Agent": "ignored", "x-rpc-device_id": "ignored"})
            self.assertEqual(result["data"], {"ok": True})
            self.assertEqual(request.await_args.args, expected.args)
            actual_fields, expected_fields = dict(request.await_args.kwargs), dict(expected.kwargs)
            users.select_data_by_uid.side_effect = [row(profile), row(None)]
            self.assertTrue(await actual_fields.pop("guard")())
            self.assertFalse(await expected_fields.pop("guard")())
            self.assertEqual(actual_fields, expected_fields)
            users.select_data_by_uid.side_effect = [row(profile)]
            mys._owner_models().GsUID.get_main_uid.side_effect = [self.uid, "100000009"]
            self.assertFalse(await request.await_args.kwargs["guard"]())

    async def test_mapped_role_requires_a_private_signed_cookie_read_in_its_territory(self):
        models = SimpleNamespace(GsUser=SimpleNamespace(select_data_by_uid=AsyncMock()))
        with (
            patch.object(mys, "_owner_models", return_value=models),
            patch.object(self.api, "get_uid", AsyncMock(return_value=self.uid)),
            patch("player_http.has_player_lease") as permitted,
        ):
            for active, target, options in (
                (False, "200000001", {}),
                (True, "600000001", {}),
                (True, "200000001", {"cookie_type": "stoken"}),
                (True, "200000001", {"ds_mode": "none"}),
                (True, "2invalid", {}),
            ):
                permitted.return_value = active
                with self.assertRaises(NotImplementedError):
                    await self.api.endpoint_request(self.endpoint, target, **options)
            models.GsUser.select_data_by_uid.assert_not_awaited()

    async def test_enrolled_record_device_before_and_after_authorized_read(self):
        from port_errors import Unsupported

        account = mys.Account("600000071", "test-session")
        params = {"role_id": account.uid, "server": "os_usa"}
        identity = "700000007"
        original = {
            "id": 7, "uid": account.uid, "region": "os_usa", "cookie": account.cookie,
            "mys_id": identity, "status": 0, "device_info": None,
            "device_id": self.api.get_overseas_device_id(identity),
            "fp": self.api.get_overseas_device_fp(identity),
        }
        users = SimpleNamespace(select_data_by_uid=AsyncMock())
        request = AsyncMock(return_value=b'{"retcode":0,"data":{"ok":true}}')
        with (
            patch.object(mys, "_owner_models", return_value=SimpleNamespace(
                GsUser=users, GsUID=SimpleNamespace(get_main_uid=AsyncMock(return_value=account.uid)),
            )),
            patch("player_http.read_account", request),
        ):
            for name in ("GCG_INFO", "GCG_DECK", "PLAYER_INFO"):
                async def read():
                    return await self.api._read_stored_role(
                        account, "gs", mys.ENDPOINTS[name].os, params, None,
                        mys._StoredSession(7, "cookie", "RANDOM"), lambda: True,
                    )

                for changes in ({"fp": None}, {"device_id": None}, {"device_info": "custom-device"}):
                    changed = SimpleNamespace(**(original | changes))
                    users.select_data_by_uid.side_effect = [changed]
                    request.reset_mock()
                    with self.assertRaises(Unsupported):
                        await read()
                    request.assert_not_awaited()
                    users.select_data_by_uid.side_effect = [SimpleNamespace(**original), changed]
                    self.assertEqual(await read(), -51)
                    request.assert_awaited_once()
