"""Synthetic existing mainland player record, inserted through the public ORM."""

import json

from gsuid_core.sv import SV
from gsuid_core.utils.api.mys.api import ApiEndpoint
from gsuid_core.utils.api.mys_api import mys_api
from gsuid_core.utils.database.models import GsUser

if __package__:
    from .fixture_role_ids import NOTE_DEVICE, NOTE_FP, NOTE_PROFILE, PRIMARY_ROLE
else:
    from fixture_role_ids import NOTE_DEVICE, NOTE_FP, NOTE_PROFILE, PRIMARY_ROLE


service = SV("CN note fixture", area="DIRECT")


@service.on_fullmatch("fixturemyswrite", prefix=False, block=True)
async def insert_through_public_model(bot, ev):
    await seed_role(bot, ev, PRIMARY_ROLE)


@service.on_prefix("fixtureledgerrole", prefix=False, block=True)
async def ledger_role(bot, ev):
    await seed_role(bot, ev, ev.text.strip())


@service.on_prefix("fixtureactivity", prefix=False, block=True)
async def read_activity(bot, ev):
    name, game, uid = ev.text.strip().split()
    methods = {"info": mys_api.get_sign_info, "home": mys_api.get_sign_list}
    try:
        result = await methods[name](uid, game)
    except KeyError as exc:
        result = {"missing": exc.args[0]}
    await bot.send(json.dumps(result, sort_keys=True, separators=(",", ":")))


async def seed_role(bot, ev, uid):
    await GsUser.insert_data(
        user_id=ev.user_id,
        bot_id=ev.bot_id,
        uid=uid,
        region=mys_api.get_server_id(uid, "gs"),
        sr_uid=uid,
        sr_region=mys_api.get_server_id(uid, "sr"),
        mys_id="700000077",
        cookie="account_id=700000077;cookie_token=TEST-ONLY-ACCOUNT-FIXTURE",
        device_id=NOTE_DEVICE,
        fp=NOTE_FP,
    )
    await bot.send("synthetic record inserted")


@service.on_fullmatch("fixturemysprofile", prefix=False, block=True)
async def update_device(bot, ev):
    await GsUser.update_data_by_uid_without_bot_id(
        PRIMARY_ROLE, "gs", device_info=NOTE_PROFILE
    )
    await bot.send("synthetic profile updated")


@service.on_fullmatch("fixturecnnotedefault", prefix=False, block=True)
async def headerless_account_query(bot, ev):
    if "GenshinUID" in __name__.split("."):
        result = await mys_api.get_daily_data(PRIMARY_ROLE)
        return await bot.send("confirmed resin " + str(result["current_resin"]))
    note = ApiEndpoint(
        cn="https://api-takumi-record.mihoyo.com/game_record/app/hkrpg/api/note",
        os="https://bbs-api-os.hoyolab.com/game_record/hkrpg/api/note",
        name="STAR_RAIL_NOTE",
    )
    result = await mys_api.simple_mys_req(note, PRIMARY_ROLE, game_name="sr")
    await bot.send("confirmed stamina " + str(result["data"]["current_stamina"]))


@service.on_prefix("fixturecnapi", prefix=False, block=True)
async def read_record(bot, ev):
    method, *args = {
        "detail": (mys_api.get_character_detail, [42, 7, 42]),
        "characters": (mys_api.get_character, [42, 7]),
        "calendar": (mys_api.get_calendar_data,),
        "achievement": (mys_api.get_achievement_info,),
        "season": (mys_api.get_season_post_data,),
        "abyss": (mys_api.get_spiral_abyss_info, "2"),
    }[ev.text.strip()]
    result = await method(PRIMARY_ROLE, *args)
    await bot.send("value=" + json.dumps(result, separators=(",", ":")))
