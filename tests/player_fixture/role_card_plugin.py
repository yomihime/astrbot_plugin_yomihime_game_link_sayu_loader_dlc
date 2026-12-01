"""A normal account handler exercising the public role-card API."""

import json

from gsuid_core.sv import SV
from gsuid_core.utils.api.mys import MysApi
from gsuid_core.utils.api.mys.request import MysApi as RequestClass
from gsuid_core.utils.api.mys_api import mys_api
from gsuid_core.utils.database.models import GsUser

api = SV("Role card fixture", area="DIRECT")


@api.on_prefix("rolefixture", prefix=False, block=True)
async def query(bot, ev):
    account, zone, source = ev.text.strip().split()
    cookie = f"account_id={account};cookie_token=local-test-input"
    assert MysApi is RequestClass and isinstance(mys_api, MysApi)
    if source == "stored":
        await GsUser.insert_data(
            user_id=ev.user_id, bot_id=ev.bot_id, uid=account, mys_id=account, cookie=cookie
        )
        cookie = None
    try:
        result = await mys_api.get_mihoyo_bbs_info(account, cookie, zone == "os")
    except (KeyError, TypeError) as exc:
        result = type(exc).__name__
    await bot.send("role-result=" + json.dumps(result, separators=(",", ":")))
