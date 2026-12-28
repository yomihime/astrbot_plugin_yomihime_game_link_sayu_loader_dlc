"""MysApi projections, serialization and restrictions on read grants."""

import ast
import asyncio
import sys
import unittest
from hashlib import sha1
from http.cookies import SimpleCookie
from itertools import product
from pathlib import Path
from typing import Any, Dict
from unittest.mock import AsyncMock, Mock, patch

from packages.sayu_loader.sayu import player_sources

ROOT = Path(__file__).resolve().parents[1]
LEGACY = ROOT / ".sayu-local/reference"
sys.path[:0] = [str(ROOT / "worker"), str(ROOT / "scripts")]
import plugin_mys as mys
from plugin_account_projection import (
    project_cn_account_tokens,
    project_os_account_tokens,
)
from plugin_bindings import binding_scope
from plugin_mys_schema import api, bbs_request, tools, topup_request
from port_errors import Unsupported
from sayu_build.reference import REFERENCE


class MysApiBoundary(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # The packaged comparison exercises install_mys and real GsUser rows.
        # Use the source declarations for this smaller lease/denial suite.
        self.enterContext(patch.object(
            sys, "path", [*sys.path, str(Path(__file__).resolve().parents[1] / "packages/sayu_loader/sayu")]
        ))
        self.enterContext(patch.dict(sys.modules, {
            "gsuid_core.utils.api.mys.topup_request": topup_request,
            "gsuid_core.utils.api.mys.bbs_request": bbs_request,
        }))
        self.client = mys.MysApi()
        self.uid = "100000001"
        self.read = self.enterContext(patch.object(
            mys, "_read_response", side_effect=AssertionError("unexpected network operation")
        ))
        self.goods = dict(goods_name="example", goods_unit="1", price="1", goods_id="item", tier_id="fixture")

    def test_selectors_bind_each_input_without_disclosing_credentials(self):
        from plugin_account_intake import _game_cookie_selector, _cookie_binding
        from plugin_role_cookie import _selector

        role = {"uid": "1", "region": "cn_gf01"}
        template = ["app", "GET", "/sample", [["name", "value"]], ["field"]]
        for select, fields, changes, hidden in (
            (_selector, ("1", "id=example;session=fixture", "https://example.test/login",
                         role, {"x-rpc-device_id": "device"}, True),
             ("2", "id=example;session=other", "https://example.test/other",
              dict(role, uid="2"), {"x-rpc-device_id": "other"}, False), ("session=fixture",)),
            (_game_cookie_selector, ("example-input", self.uid),
             ("example-inputx", self.uid + "0"), ("example-input",)),
            (_cookie_binding, (self.uid, "synthetic-input", template),
             (self.uid + "0", "synthetic-input0", []), ("synthetic-input", "value")),
        ):
            with self.subTest(selector=select.__name__):
                original = select(*fields)
                for secret in hidden:
                    self.assertNotIn(secret, original)
                for index, replacement in enumerate(changes):
                    with self.subTest(field=index):
                        self.assertNotEqual(original, select(*fields[:index], replacement, *fields[index + 1:]))
        original = _cookie_binding(self.uid, "synthetic-input", template)
        for index, replacement in enumerate(("other", "POST", "/other", [], ["other"])):
            changed = template.copy()
            changed[index] = replacement
            with self.subTest(template_field=index):
                self.assertNotEqual(original, _cookie_binding(self.uid, "synthetic-input", changed))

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
        invalid = (cookie, cookie + ";" + badge, bundle + ";extra=1",
                   bundle.replace("yglc1_", "ygls1_"), bundle.replace("fixture", "rotated"))
        for index, (fields, headers) in enumerate((
            *((params, {"Cookie": value}) for value in invalid),
            (dict(reversed(list(params.items()))), args[2]), (params, dict(args[2], DS="forged")),
        )):
            with self.subTest(case=index), self.assertRaises(IssuerUnavailable):
                ordered_application(spec, fields, headers, *args[3:])

    async def test_game_cookie_requires_its_own_grant(self):
        from plugin_account_intake import IssuerUnavailable, _game_cookie_selector, _session_credential

        value = "example-input"
        selector = _game_cookie_selector(value, self.uid)
        with self.assertRaises(IssuerUnavailable):
            _session_credential(selector, self.uid, None)
        for method in (self.client.get_cookie_token, self.client.get_cookie_token_by_game_token):
            for index, (token, uid) in enumerate((
                (value, self.uid), (value, "other"), (value, 7), ("", self.uid),
                ("a" * 4097, self.uid), ("a\nb", self.uid), (True, self.uid),
            )):
                with self.subTest(call=method.__name__, case=index), self.assertRaises(IssuerUnavailable):
                    await method(token, uid)

    def test_device_selector_binds_session_profile_and_existing_fingerprint(self):
        from plugin_account_intake import IssuerUnavailable, _device_selector

        info = "Fixture/ExampleModel/ExampleOS/Build.Sample"
        fingerprint = "fixture-fp"
        requests = (
            ("session", info, fingerprint), ("other", info, fingerprint), ("session", info + "2", fingerprint),
            ("session", info, "other-fp"), ("session", info, None),
        )
        self.assertEqual(len({_device_selector(*r) for r in requests}), len(requests))
        with self.assertRaises(IndexError):
            _device_selector("session", "invalid", fingerprint)
        for value in ("", "a" * 65, "mixed field", True):
            with self.assertRaises(IssuerUnavailable):
                _device_selector("session", info, value)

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
                    await self.client.get_cookie_token_by_stoken(explicit, self.uid, full)
        exchange.assert_not_awaited()

    async def test_empty_owner_returns_native_error_before_signature_or_token_lookup(self):
        with patch.object(topup_request, "gen_payment_sign") as sign, patch.object(
            self.client, "get_hk4e_token"
        ) as badge:
            for call, kwargs in (
                (self.client.topup, {"goods": {}}), (self.client.check_order, {"order": {}}),
                (self.client.post_draw, {"role_id": 1}),
            ):
                with self.subTest(operation=call.__name__):
                    self.assertEqual(await call(uid=self.uid, **kwargs), -51)
            sign.assert_not_called()
            badge.assert_not_called()
        self.read.assert_not_called()

    async def test_account_authority_never_grants_shop_or_draw_operations(self):
        with binding_scope("actor", "adapter", True, writable=True):
            account = mys.Account(self.uid, "account_id=1;fixture=example", Mock())
            with mys.account_scope("gs", account):
                self.assertEqual(await self.client.get_ck(self.uid, "OWNER", "gs"), account.cookie)
                with self.assertRaisesRegex(Unsupported, "payment signing"):
                    await self.client.topup(uid=self.uid, goods=self.goods)
                with patch.object(topup_request, "gen_payment_sign", return_value=None), patch.object(
                    self.client, "_mys_request", side_effect=AssertionError("attempt to place order")
                ):
                    with self.assertRaisesRegex(Unsupported, "order creation"):
                        await self.client.topup(uid=self.uid, goods=self.goods)
                with self.assertRaisesRegex(Unsupported, "payment grant"):
                    await self.client.get_fetchgoods()
                with self.assertRaisesRegex(Unsupported, "payment grant"):
                    await self.client.check_order(order={"order_no": "sample"}, uid=self.uid)
                with patch.object(self.client, "get_hk4e_token", AsyncMock(return_value="fixture")):
                    with self.assertRaisesRegex(Unsupported, "activity write"):
                        await self.client.post_draw(uid=self.uid, role_id=1)
        self.read.assert_not_called()

    async def test_standalone_credentials_and_raw_endpoints_are_unavailable(self):
        with self.assertRaisesRegex(Unsupported, "passport signatures"):
            tools.generate_passport_ds(q="", b={})
        with self.assertRaisesRegex(Unsupported, "payment signing"):
            tools.gen_payment_sign({})
        with self.assertRaisesRegex(NotImplementedError, "trusted issuer"):
            tools.generate_os_ds(salt="custom")
        with self.assertRaisesRegex(Unsupported, "login issuer"):
            await self.client._exchange_token_cn("fixture", "", 0, "", "")
        with self.assertRaisesRegex(Unsupported, "identity issuer"):
            await self.client.generate_fake_fp(device_id="", seed_id="", seed_time="")
        with self.assertRaisesRegex(Unsupported, "identity issuer"):
            await self.client.generate_fp("", "", "", "", "", "", "", "", "")
        for endpoint in (api.GET_FP, api.RECEIVE, api.CREATE_ORDER, api.CHECK_ORDER, api.FETCH_GOODS):
            with self.subTest(endpoint=endpoint.name), self.assertRaises(Unsupported):
                await self.client._mys_request(endpoint.get(), method="POST", data={})
        self.read.assert_not_called()

    async def test_payment_parameters_never_outlive_owner_task(self):
        with binding_scope("actor", "adapter", True, writable=True):
            with mys.account_scope("gs", mys.Account(self.uid, "account_id=1;")):
                with patch.object(topup_request, "gen_payment_sign") as sign:
                    self.assertEqual(await asyncio.create_task(self.client.topup(self.uid, self.goods)), -51)
                    sign.assert_not_called()
        self.read.assert_not_called()


class AccountProjectionTests(unittest.TestCase):
    account = "00017"
    submitted = "test-submitted-session"
    cookie = "yglc1_" + "1" * 64
    session = "ygls1_" + "2" * 64
    login = "ygll1_" + "3" * 64
    mid = "test-account-alias"

    def project(self, **fields):
        return project_os_account_tokens(self.account, self.submitted, **fields)

    def test_domestic_aliases_are_ordered_and_session_free(self):
        for v2_cookie in (True, False):
            for v2_login in (None, True, False):
                for mid in (None, "issued_mid"):
                    cookie = ("v2_" if v2_cookie else "") + self.cookie
                    login = None if v2_login is None else ("v2_" if v2_login else "") + self.login
                    result = project_cn_account_tokens(
                        self.account, self.mid, cookie_token=cookie, mid=mid, ltoken=login,
                    )
                    expected = [("account_id", self.account), ("cookie_token", cookie)]
                    if v2_cookie:
                        expected.extend([("account_id_v2", self.account), ("cookie_token_v2", cookie),
                                         ("account_mid_v2", mid or self.mid)])
                    if login:
                        expected.extend([("ltuid", self.account), ("ltoken", login)])
                    if v2_login:
                        expected.extend([("ltuid_v2", self.account), ("ltoken_v2", login),
                                         ("ltmid_v2", mid or self.mid)])
                    self.assertEqual(list(result["cookies"].items()), expected)
                    self.assertEqual(result["cookie_token_name"], "cookie_token_v2" if v2_cookie else "cookie_token")
        self.assertEqual(project_cn_account_tokens(self.account, self.mid, cookie_token=None), -999)

    def test_confirmed_scalar_cookie_keeps_current_session_and_account_spelling(self):
        result = self.project(cookie_token=self.cookie)
        self.assertEqual(list(result), ["uid", "cookie_token", "cookie_token_name", "cookies"])
        self.assertEqual(result["uid"], self.account)
        self.assertEqual(result["cookie_token"], self.cookie)
        self.assertEqual(result["cookie_token_name"], "cookie_token")
        self.assertEqual(list(result["cookies"].items()), [
            ("stuid", self.account), ("stoken", self.submitted),
            ("cookie_token", self.cookie), ("account_id", self.account),
        ])

    def test_cookie_and_login_token_versions_are_independent(self):
        for cookie_version in ("", "v2_"):
            for login_version in ("", "v2_"):
                for mid in (None, self.mid):
                    with self.subTest(cookie=cookie_version, login=login_version, mid=bool(mid)):
                        cookie = cookie_version + self.cookie
                        login = login_version + self.login
                        session = "v2_" + self.session
                        result = self.project(cookie_token=cookie, session=session, ltoken=login, mid=mid)
                        expected = [("stuid", self.account), ("stoken", session)]
                        if mid:
                            expected.append(("mid", mid))
                        suffix = "_v2" if login_version else ""
                        expected.extend([("ltoken" + suffix, login), ("ltuid" + suffix, self.account)])
                        if login_version and mid:
                            expected.append(("ltmid_v2", mid))
                        suffix = "_v2" if cookie_version else ""
                        expected.extend([("cookie_token" + suffix, cookie), ("account_id" + suffix, self.account)])
                        if cookie_version and mid:
                            expected.append(("account_mid_v2", mid))
                        self.assertEqual(result["cookie_token_name"], "cookie_token" + suffix)
                        self.assertEqual(result["cookie_token"], cookie)
                        self.assertEqual(list(result["cookies"].items()), expected)

    def test_no_cookie_is_native_failure_even_with_other_returned_fields(self):
        for missing in (None, ""):
            with self.subTest(cookie=missing):
                result = self.project(cookie_token=missing, session=self.session, ltoken=self.login, mid=self.mid)
                self.assertIs(type(result), int)
                self.assertEqual(result, -999)


def pinned_tree(path, blob):
    data = path.read_bytes()
    if sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest() != blob:
        raise ValueError(f"unexpected native source for {path.name}")
    return ast.parse(data)


def reference_projection(root, blob):
    path = root / "gsuid_core/utils/api/mys/account_request.py"
    tree = pinned_tree(path, blob)
    cls, = [node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "AccountMysApi"]
    method, = [node for node in cls.body if isinstance(node, ast.AsyncFunctionDef)
               and node.name == "get_all_token_by_stoken_os"]
    boundary, = [i for i, node in enumerate(method.body)
                 if isinstance(node, ast.Assign) and isinstance(node.value, ast.Await)]
    # Execute only the original statements following the issuer response.
    function = ast.parse("def project(mys_id, stoken, data): pass").body[0]
    function.body = method.body[boundary + 1:]
    module = ast.Module(body=[function], type_ignores=[])
    namespace = {"Any": Any, "Dict": Dict}
    exec(compile(module, str(path), "exec"), namespace)
    return namespace["project"]


def native_cookie_serializer(root, blob):
    path = root / "gsuid_core/utils/cookie_manager/add_ck.py"
    tree = pinned_tree(path, blob)
    keys = {"id_list", "sk_list", "ck_list", "mid_list", "persist_cookie_keys"}
    helpers = {"get_persist_cookie_data", "serialize_cookie"}
    selected = [node for node in tree.body if (
        isinstance(node, ast.Assign) and any(isinstance(dest, ast.Name) and dest.id in keys for dest in node.targets)
    ) or (isinstance(node, ast.FunctionDef) and node.name in helpers)]
    assert len(selected) == len(keys) + len(helpers)
    namespace = {"SimpleCookie": SimpleCookie, "Dict": Dict}
    exec(compile(ast.Module(selected, []), str(path), "exec"), namespace)
    return namespace["get_persist_cookie_data"], namespace["serialize_cookie"]


class PinnedAccountProjectionTests(unittest.TestCase):
    """Compare the post-issuer branch and Cookie serialization without any HTTP."""

    def test_pinned_account_projections(self):
        for revision, root, request, cookie in (
            ("current", REFERENCE, "0769c9251eae0476b3420e8f862f88f80d992573", "0a0126e06d3b16415705b074436aadf7453763e3"),
            ("legacy", LEGACY, "0d2e6bced22d6afa2c4645977043af1d041f0fb9", "3bb7a0496dbcebc8c63fd0939f5ea65876f9d4ee"),
        ):
            with self.subTest(revision=revision):
                if not root.is_dir():
                    self.skipTest(f"requires the {revision} native account sources")
                self.check_projection(root, request, cookie)

    def check_projection(self, root, request_blob, cookie_blob):
        native = reference_projection(root, request_blob)
        initial_fields, serialize = native_cookie_serializer(root, cookie_blob)
        account = "00017"
        current = "ygls1_" + "a" * 64
        session_ref = "ygls1_" + "b" * 64
        login_ref = "ygll1_" + "c" * 64
        cookie_ref = "yglc1_" + "d" * 64
        inputs = (
            (current, f"account_id={account};stoken={current};ignored=value"),
            ("v2_" + current, f"account_id_v2={account};stoken_v2=v2_{current};mid=prior-test-alias"),
            (current, f"login_uid={account};login_ticket=local-test-ticket"),
        )
        success = missing = 0
        for (submitted, message), session, login, cookie, mid in product(
            inputs,
            (None, session_ref, "v2_" + session_ref),
            (None, login_ref, "v2_" + login_ref),
            (None, cookie_ref, "v2_" + cookie_ref),
            (None, "test-account-alias"),
        ):
            with self.subTest(message=message, session=session, login=login, cookie=cookie, mid=mid):
                issued = [(1, session), (2, login), (4, cookie)]
                tokens = [{"token_type": kind, "token": value} for kind, value in issued if value]
                wire = {"data": {"tokens": tokens, "user_info": {"mid": mid}}}
                expected = native(account, submitted, wire)
                actual = project_os_account_tokens(account, submitted, session=session, ltoken=login,
                                                   cookie_token=cookie, mid=mid)
                self.assertIs(type(actual), type(expected))
                self.assertEqual(actual, expected)
                if expected == -999:
                    missing += 1
                else:
                    self.assertEqual(list(actual["cookies"].items()), list(expected["cookies"].items()))
                    outputs = []
                    for result in (expected, actual):
                        fields = initial_fields(SimpleCookie(message))
                        fields.update(result["cookies"])
                        outputs.append(serialize(fields))
                    self.assertEqual(outputs[0], outputs[1])
                    success += 1
        self.assertEqual((success, missing), (108, 54))
