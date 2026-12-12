"""The same caller runs against the public API of the reference and the worker."""

import json

from gsuid_core.sv import SV
from gsuid_core.utils.api.mys_api import mys_api
from gsuid_core.utils.database.models import GsUser


service = SV("Game records", area="DIRECT")


async def run_record(user, adapter, uid, account, operation):
    if operation == "seed":
        return await GsUser.insert_data(
            user_id=user,
            bot_id=adapter,
            uid=uid,
            region="os_usa",
            mys_id=account,
            cookie=f"account_id={account};cookie_token=local-test-input",
            device_id=mys_api.get_overseas_device_id(account),
            fp=mys_api.get_overseas_device_fp(account),
        )
    if operation == "detail":
        return await mys_api.get_character_detail(uid, [42, 7, 42])
    if operation == "denied":
        return await mys_api.get_character_detail(uid, [7])
    if operation == "normalized":
        return await mys_api.get_character(uid, [42])
    if operation == "list":
        return await mys_api.get_character_list(uid, "OWNER")
    if operation == "calendar":
        return await mys_api.get_calendar_data(uid)
    if operation == "achievement":
        return await mys_api.get_achievement_info(uid)
    if operation == "season":
        return await mys_api.get_season_post_data(uid)
    raise ValueError("unknown record")


@service.on_prefix("recordfixture", prefix=False, block=True)
async def query(bot, ev):
    result = await run_record(ev.user_id, ev.bot_id, *ev.text.strip().split())
    await bot.send("record-result=" + json.dumps(result, separators=(",", ":")))
