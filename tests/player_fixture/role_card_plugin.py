"""A normal account handler exercising the public role-card API."""

import json

from gsuid_core.sv import SV
from gsuid_core.utils.api.mys import MysApi
from gsuid_core.utils.api.mys.api import DAILY_NOTE, MIHOYO_BBS_PLAYER_INFO
from gsuid_core.utils.api.mys.request import MysApi as RequestClass
from gsuid_core.utils.api import mys_api as legacy
from gsuid_core.utils.database.models import GsUser

api = SV("Role card fixture", area="DIRECT")
DEVICE_ID = "fixture-existing-device"
DEVICE_FP = "fixture-existing-fp"


async def seed_game_device(user, adapter, account, cookie, enrolled=False):
    device_id = f"00000000-0000-4000-8000-{account.zfill(12)}" if enrolled else DEVICE_ID
    fp = account.zfill(13) if enrolled else DEVICE_FP
    assert await GsUser.insert_data(
        user_id=user, bot_id=adapter, uid=account, mys_id=account, cookie=cookie,
        device_id=device_id, fp=fp,
    ) == 0
    row = await GsUser.base_select_data(user_id=user, bot_id=adapter, uid=account)
    assert row and (row.device_id, row.fp, row.cookie) == (device_id, fp, cookie)


async def role_query(account, overseas, mode, cookie):
    mys_api = legacy.mys_api
    assert MysApi is RequestClass and isinstance(mys_api, MysApi)
    if mode == "argument_keys":
        calls = []

        class CountingApi(legacy._MysApi):
            async def get_ck(self, *args, **kwargs):
                calls.append("credential")
                return await super().get_ck(*args, **kwargs)

            async def simple_mys_req_by_region(self, *args, **kwargs):
                calls.append("read")
                return await super().simple_mys_req_by_region(*args, **kwargs)

        read = CountingApi().get_mihoyo_bbs_info
        explicit = await read(account, cookie)
        assert await read(account, cookie=cookie) is explicit
        region = await read(account, cookie, False)
        assert await read(account, cookie=cookie, is_os=False) is region
        implicit = await read(account)
        assert await read(account, None) is implicit
        assert explicit == region == implicit
        assert calls == ["read", "read", "credential", "read"]
        return implicit

    if mode == "subclass":
        from gsuid_core.utils.plugins_config.gs_config import core_plugins_config

        assert legacy._MysApi is not MysApi and legacy._MysApi.__bases__ == (MysApi,)
        assert type(mys_api) is legacy._MysApi and not hasattr(legacy, "MysApi")
        assert legacy.gsconfig is legacy.core_plugins_config is core_plugins_config
        calls = []

        class PluginApi(legacy._MysApi):
            async def simple_mys_req_by_region(self, endpoint, region, params, **kwargs):
                calls.append((endpoint, region, params, kwargs))
                return await super().simple_mys_req_by_region(endpoint, region, params, **kwargs)

            async def endpoint_request(self, endpoint, uid, **kwargs):
                calls.append((endpoint, uid, kwargs))
                return await super().endpoint_request(endpoint, uid, **kwargs)

        plugin_api = PluginApi()
        result = await plugin_api.get_mihoyo_bbs_info(account, cookie, overseas)
        assert await plugin_api.get_mihoyo_bbs_info(account, cookie, overseas) is result
        assert len(calls) == 1
        endpoint, region, params, kwargs = calls[0]
        assert endpoint is MIHOYO_BBS_PLAYER_INFO and region is overseas
        assert params == {"uid": account} and kwargs == {"game_name": "account", "cookie": cookie}
        unbound = "100000009"
        assert await plugin_api.get_daily_data(unbound) == -51
        assert calls[1:] == [(DAILY_NOTE, unbound, {
            "method": "GET", "params": {"role_id": unbound, "server": "cn_gf01"},
            "header": None, "cookie": None, "cookie_mode": "RANDOM", "game_name": "gs",
        })]
        return result
    if mode.startswith("direct_"):
        kwargs = {} if mode in ("direct_default_game", "direct_enrolled_game") else {"game_name": "account"}
        if mode in {"direct_header", "direct_precedence"}:
            kwargs["header"] = {"Cookie": cookie if mode == "direct_header" else "unused-fixture"}
        if mode != "direct_header":
            kwargs["cookie"] = cookie
        return await mys_api.simple_mys_req_by_region(
            MIHOYO_BBS_PLAYER_INFO, overseas, {"uid": account}, **kwargs
        )
    result = await mys_api.get_mihoyo_bbs_info(account, cookie, overseas)
    assert await mys_api.get_mihoyo_bbs_info(account, cookie, overseas) is result
    return result


@api.on_prefix("rolefixture", prefix=False, block=True)
async def query(bot, ev):
    account, zone, source = ev.text.strip().split()
    cookie = f"account_id={account};cookie_token=local-test-input"
    if source in ("seed_device", "seed_enrolled"):
        await seed_game_device(ev.user_id, ev.bot_id, account, cookie, source == "seed_enrolled")
        await bot.send("role fixture confirmed stored device")
        return
    if source in ("stored", "argument_keys"):
        await GsUser.insert_data(
            user_id=ev.user_id, bot_id=ev.bot_id, uid=account, mys_id=account, cookie=cookie
        )
        if source == "stored":
            cookie = None
    try:
        result = await role_query(account, zone == "os", source, cookie)
    except (KeyError, TypeError) as exc:
        result = type(exc).__name__
    await bot.send("role-result=" + json.dumps(result, separators=(",", ":")))
