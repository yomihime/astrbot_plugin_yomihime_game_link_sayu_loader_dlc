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

    async def test_empty_owner_returns_native_error_before_signature_or_token_lookup(self):
        with patch.object(topup_request, "gen_payment_sign") as sign, patch.object(
            self.client, "get_hk4e_token"
        ) as badge:
            self.assertEqual(await self.client.topup(uid=self.uid, goods={}), -51)
            self.assertEqual(await self.client.check_order(order={}, uid=self.uid), -51)
            self.assertEqual(await self.client.post_draw(uid=self.uid, role_id=1), -51)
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

    @unittest.skipUnless(REFERENCE.is_dir(), "requires the pinned native account sources")
    def test_current_projection(self):
        self.check_projection(
            REFERENCE,
            "0769c9251eae0476b3420e8f862f88f80d992573",
            "0a0126e06d3b16415705b074436aadf7453763e3",
        )

    @unittest.skipUnless(LEGACY.is_dir(), "requires the legacy native account sources")
    def test_legacy_projection(self):
        self.check_projection(
            LEGACY,
            "0d2e6bced22d6afa2c4645977043af1d041f0fb9",
            "3bb7a0496dbcebc8c63fd0939f5ea65876f9d4ee",
        )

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
