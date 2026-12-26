"""A readable role does not grant other MysApi operations."""

import asyncio
import sys
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
import plugin_mys as mys
from plugin_bindings import binding_scope
from plugin_mys_schema import api, bbs_request, tools, topup_request
from port_errors import Unsupported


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
