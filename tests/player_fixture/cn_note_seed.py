"""Synthetic existing mainland player record, inserted through the public ORM."""

import json
from hashlib import sha256

from gsuid_core.sv import SV
from gsuid_core.utils.api.mys.api import ApiEndpoint
from gsuid_core.utils.api.mys_api import mys_api
from gsuid_core.utils.database.models import GsUser

if __package__:
    from .fixture_role_ids import NOTE_DEVICE, NOTE_FP, NOTE_PROFILE, OTHER_ROLE, PRIMARY_ROLE
else:
    from contracts.mys.fixture_role_ids import NOTE_DEVICE, NOTE_FP, NOTE_PROFILE, OTHER_ROLE, PRIMARY_ROLE


service = SV("CN note fixture", area="DIRECT")


@service.on_prefix("fixtureprofile", prefix=False, block=True)
async def profile_settings(bot, ev):
    from gsuid_core.utils.database.models import CoreUser

    action = ev.text.strip()
    if action in ("First", "Second"):
        result = await CoreUser.insert_user(ev.bot_id, ev.user_id, None, action, None)
        assert result == 1
        if action == "First":
            await CoreUser.set_user_lang(ev.user_id, ev.bot_id, "ja")
    names = await CoreUser.get_names_by_ids([ev.user_id], ev.bot_id)
    name = names.get(ev.user_id)
    if not name:
        return await bot.send("no profile")
    language = await CoreUser.get_user_lang(ev.user_id, ev.bot_id)
    if action == "read":
        assert await bot.get_lang() == language
    await bot.send(f"profile {name} {language}")


@service.on_prefix("fixtureinitial", prefix=False, block=True)
async def initial_fingerprint(bot, ev):
    action, game, uid = ev.text.strip().split()
    if action == "seed":
        role = {"uid" if game == "gs" else "sr_uid": uid}
        await GsUser.full_insert_data(user_id=ev.user_id, bot_id=ev.bot_id, cookie="", **role)
        return await bot.send("role only")
    if action in ("shared", "legacy"):
        from gsuid_core.utils.api.mys.base_request import LEGACY_SHARED_FAKE_FP

        await GsUser.update_data_by_uid_without_bot_id(
            uid, game, device_id=NOTE_DEVICE, fp=LEGACY_SHARED_FAKE_FP,
            device_info=NOTE_PROFILE if action == "shared" else None,
        )
        return await bot.send(action)
    if action == "authorize":
        result = await mys_api.get_authkey_by_cookie(uid, game_name=game)
    elif action == "inspect":
        result = None
    else:
        result = sha256((await mys_api.get_user_fp(uid, game)).encode()).hexdigest()
    row = await GsUser.select_data_by_uid(uid, game)
    if action in ("retained", "migrated"):
        assert row.device_id == NOTE_DEVICE
    state = None if row is None else [
        sha256(row.fp.encode()).hexdigest() if row.fp else None,
        row.device_id is None, row.stoken is None, not row.cookie,
    ]
    await bot.send(json.dumps([result, state]))


@service.on_prefix("fixturedirect", prefix=False, block=True)
async def direct_device(bot, ev):
    action, uid = ev.text.strip().split()
    session = "fixture-device-session"
    if action == "prepare":
        issued = await mys_api.get_cookie_token_by_stoken_cn(session, uid)
        await GsUser.update_data_by_uid_without_bot_id(
            uid, "gs", cookie=f"account_id={uid};cookie_token={issued['cookie_token']}",
            stoken=f"stuid={uid};stoken={session}",
        )
        return await bot.send("session confirmed")
    if action == "malformed":
        return await bot.send(json.dumps(mys_api._parse_device_info("bad")))
    if action == "aliases":
        from gsuid_core.utils.cookie_manager.add_fp import deal_fp

        both = dict(fp=NOTE_FP, device_id=NOTE_DEVICE, deviceId="unused",
                    device_info=NOTE_PROFILE, deviceInfo="unused")
        assert await deal_fp(both) == (NOTE_FP, NOTE_DEVICE, NOTE_PROFILE)
        assert await deal_fp(dict(fp=NOTE_FP, deviceId=NOTE_DEVICE)) == (
            NOTE_FP, NOTE_DEVICE, "OnePlus/PHK110/OP5913L1:14/SKQ1.221119.001",
        )
        return await bot.send("device fields matched")
    if action in ("stored", "both"):
        rows = await GsUser.get_user_all_data_by_user_id(ev.user_id)
        if rows is None:
            return await bot.send("no private row")
        assert sorted(row.uid for row in rows) == sorted([uid, OTHER_ROLE] if action == "both" else [uid])
        expected = sha256(b"synthetic device exchange").hexdigest()
        for row in rows:
            assert (row.user_id, row.bot_id) == (ev.user_id, ev.bot_id)
            assert row.device_id == NOTE_DEVICE and row.fp == NOTE_FP and row.device_info == NOTE_PROFILE
            assert row.stoken == f"stuid={uid};stoken={session}" and row.mys_id == uid
            assert row.cookie == f"account_id={uid};cookie_token=yglc1_{expected}"
        return await bot.send("two roles matched" if action == "both" else "stored device matched")
    row = await GsUser.select_data_by_uid(uid, "gs")
    if row is None:
        return await bot.send("no private row")
    if action == "share":
        await GsUser.full_insert_data(
            user_id=ev.user_id, bot_id=ev.bot_id, uid=OTHER_ROLE,
            region=mys_api.get_server_id(OTHER_ROLE, "gs"), mys_id=row.mys_id,
            cookie=row.cookie, stoken=row.stoken, device_id="previous-id", fp="previous-fp",
        )
        shared = await GsUser.select_rows(cookie=row.cookie)
        assert len(shared) == 2 and {r.uid for r in shared} == {uid, OTHER_ROLE}
        return await bot.send("second role added")
    if action in ("subject", "different", "missing", "restore", "secondary"):
        patch = {
            "subject": {"mys_id": OTHER_ROLE},
            "different": {"stoken": row.stoken + "-changed"},
            "missing": {"stoken": None},
            "restore": {"mys_id": row.mys_id, "stoken": row.stoken},
            "secondary": {"device_info": None},
        }[action]
        await GsUser.update_data_by_data({"uid": OTHER_ROLE}, patch)
        changed = await GsUser.select_data_by_uid(OTHER_ROLE, "gs")
        assert all(getattr(changed, k) == v for k, v in patch.items())
        return await bot.send("second role updated")
    if action == "rotate":
        await GsUser.update_data_by_uid_without_bot_id(
            uid, "gs", device_id="old-device", fp="old-fingerprint", device_info=None,
        )
        changed = await GsUser.select_data_by_uid(uid, "gs")
        assert (changed.device_id, changed.fp, changed.device_info) == ("old-device", "old-fingerprint", None)
        return await bot.send("old device restored")
    before = (row.cookie, row.stoken, row.device_id, row.fp, row.device_info)
    if action == "inspect":
        return await bot.send("changed" if row.device_info else "original")
    try:
        result = await mys_api.device_login_and_save(
            NOTE_DEVICE + ("x" if action == "device" else ""),
            NOTE_FP + ("x" if action == "fp" else ""),
            NOTE_PROFILE + ("x" if action == "profile" else ""),
            row.stoken if action == "session" else row.cookie + ("x" if action == "cookie" else ""),
        )
    except IndexError as exc:
        result = [type(exc).__name__, str(exc)]
    row = await GsUser.select_data_by_uid(uid, "gs")
    same = before == (row.cookie, row.stoken, row.device_id, row.fp, row.device_info)
    await bot.send(json.dumps([result, same]))


@service.on_prefix("fixtureseedhistory", prefix=False, block=True)
async def seed_history(bot, ev):
    await GsUser.update_data_by_uid_without_bot_id(
        ev.text.strip(), "gs", stoken="fixture-history-session"
    )
    await bot.send("synthetic session stored")


@service.on_prefix("fixturehistory", prefix=False, block=True)
async def read_history(bot, ev):
    action, uid = ev.text.strip().split()
    try:
        if action == "key":
            data = await mys_api.get_authkey_by_cookie(uid)
            if isinstance(data, dict):
                value = data["authkey"]
                data["authkey"] = value if value.startswith("ygls1_") else "ygls1_" + sha256(value.encode()).hexdigest()
                data["authkey"] = sha256(data["authkey"].encode()).hexdigest()
        elif action == "pools":
            data = [
                await mys_api.get_gacha_log_by_authkey(uid, pool)
                for pool in ("100", "200", "301", "400", "302", "500")
            ]
        else:
            data = await mys_api.get_gacha_log_by_authkey(uid, "400", 3, "12345678901234567890")
    except KeyError as exc:
        data = {"missing": exc.args[0]}
    await bot.send(json.dumps(data, separators=(",", ":"), sort_keys=True))


@service.on_prefix("fixturebadge", prefix=False, block=True)
async def badge_record(bot, ev):
    action, uid = ev.text.strip().split()
    method = {
        "exchange": mys_api.get_hk4e_token,
        "calendar": mys_api.get_draw_calendar,
        "index": mys_api.get_bs_index,
    }[action]
    try:
        value = await method(uid)
    except KeyError as exc:
        value = {"missing": exc.args[0]}
    if action == "exchange" and value is not None:
        value = sha256(value.encode("utf8")).hexdigest()
    await bot.send(json.dumps(value, separators=(",", ":"), sort_keys=True))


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


@service.on_prefix("fixturehard", prefix=False, block=True)
async def read_fixed_json(bot, ev):
    result = await mys_api.get_hard_challenge_data(ev.text.strip())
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
