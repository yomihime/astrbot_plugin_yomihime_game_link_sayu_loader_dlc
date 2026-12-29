"""The same caller runs against the public API of the reference and the worker."""

import json

from gsuid_core.sv import SV
from gsuid_core.utils.api.mys_api import mys_api
from gsuid_core.utils.database.models import GsUser


service = SV("Game records", area="DIRECT")


def batch_items():
    levels = {
        "max_level": 10, "levelRange": [1, 10],
        "level_current": 1, "level_target": 10,
    }
    rows = []
    for n in range(64):
        row = {
            "avatar_id": n, "avatar_level_current": 1, "avatar_level_target": 90,
            "element_attr_id": 4, "level": 5, "name": f"角色{n}",
            "skill_list": [
                {**levels, "id": str(i), "group_id": str(i), "name": f"技能{i}"}
                for i in (1, 2, 9)
            ],
        }
        if n % 2:
            row["weapon"] = {
                **levels, "id": n, "name": "测试", "weapon_cat_id": 1,
                "weapon_level": 5, "is_recommend": False,
            }
        rows.append(row)
    return rows


async def run_record(user, adapter, uid, account, operation):
    if operation == "seed":
        return await GsUser.insert_data(
            user_id=user,
            bot_id=adapter,
            uid=uid,
            region=mys_api.get_server_id(uid, "gs"),
            mys_id=account,
            cookie=f"account_id={account};cookie_token=local-test-input",
            device_id=mys_api.get_overseas_device_id(account),
            fp=mys_api.get_overseas_device_fp(account),
        )
    if operation == "calculate":
        return await mys_api.get_calculate_info(uid, 42)
    if operation == "compute":
        return await mys_api.get_batch_compute_info(uid, batch_items())
    if operation == "compute_ids":
        return await mys_api.get_batch_compute_info(uid, ["007", 3, 3])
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
