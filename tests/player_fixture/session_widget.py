"""One test plugin for public session reads, loaded separately from the upstream source."""

from copy import deepcopy
import json

from gsuid_core.sv import SV
from gsuid_core.utils.api.mys.api import WIDGET_RESIN
from gsuid_core.utils.api.mys.tools import get_web_ds_token
from gsuid_core.utils.api.mys_api import mys_api

if __package__:
    from .fixture_role_ids import PRIMARY_ROLE
else:
    from contracts.mys.fixture_role_ids import PRIMARY_ROLE


service = SV("Web session probe", area="DIRECT")


@service.on_fullmatch("fixturesessiontyped", prefix=False, block=True)
async def session_typed(bot, ev):
    value = await mys_api.get_widget_resin_data(PRIMARY_ROLE)
    await bot.send(json.dumps(value, sort_keys=True))


@service.on_fullmatch("fixturesessiondirect", prefix=False, block=True)
async def session_direct(bot, ev):
    await send_session(bot, await mys_api.get_stoken(PRIMARY_ROLE))


@service.on_fullmatch("fixturesessionmapped", prefix=False, block=True)
async def session_mapped(bot, ev):
    await send_session(bot, await mys_api.get_stoken(PRIMARY_ROLE, "gs"))


async def send_session(bot, credential):
    header = deepcopy(mys_api._HEADER)
    header["Cookie"] = credential
    header["DS"] = get_web_ds_token(True)
    header["x-rpc-channel"] = "miyousheluodi"
    value = await mys_api._mys_request(
        WIDGET_RESIN.get(False), "GET", header, {"game_id": 2}
    )
    await bot.send(json.dumps(value, sort_keys=True))
