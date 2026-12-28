"""Exercise the public methods without exposing synthetic inputs in replies."""

import hashlib
import json

from gsuid_core.sv import SV
from gsuid_core.utils.api.mys_api import mys_api

service = SV("Exchange arguments", area="DIRECT")


async def projection(bot, result, *, ordered=False):
    payload = json.dumps(result, sort_keys=not ordered, separators=(",", ":")).encode("ascii")
    await bot.send("projection " + hashlib.sha256(payload).hexdigest())


async def store_game_session(ev, account, value):
    from gsuid_core.utils.database.models import GsUser

    session = await mys_api.get_stoken_by_game_token(int(account), value)
    if type(session) is int:
        return session
    identity = session["user_info"]
    full = "stuid={};stoken={};mid={}".format(
        identity["aid"], session["token"]["token"], identity["mid"]
    )
    cookie = await mys_api.get_cookie_token_by_stoken("", identity["aid"], full)
    if type(cookie) is int:
        return cookie
    credential = "account_id={};cookie_token={}".format(cookie["uid"], cookie["cookie_token"])
    roles = await mys_api.get_mihoyo_bbs_info(identity["aid"], credential)
    if type(roles) is int:
        return roles
    await GsUser.insert_data(
        user_id=ev.user_id, bot_id=ev.bot_id, mys_id=identity["aid"],
        stoken=full, cookie=credential,
    )
    return roles


@service.on_prefix("exchangefixture", prefix=False, block=True)
async def exchange(bot, ev):
    case, region, account, value = ev.text.split()
    if case == "game":
        result = await mys_api.get_cookie_token(value, account)
    elif case == "game_session":
        result = await mys_api.get_stoken_by_game_token(account_id=int(account), game_token=value)
    elif case == "store_session":
        result = await store_game_session(ev, account, value)
    elif case == "read_session":
        from gsuid_core.utils.database.models import GsUser

        result = [
            await GsUser.get_user_cookie_by_user_id(ev.user_id, ev.bot_id),
            await GsUser.get_user_stoken_by_user_id(ev.user_id, ev.bot_id),
        ]
    elif case == "game_explicit":
        result = await mys_api.get_cookie_token_by_game_token(token=value, uid=account)
    elif case == "ticket":
        kwargs = {} if region == "auto" else {"is_os": region == "os"}
        result = await mys_api.get_stoken_by_login_ticket(value, account, **kwargs)
    else:
        full = f"stuid={account};stoken={value}"
        if case == "extra":
            full += ";mid=fixture"
        elif case == "versioned":
            full = f"stuid={account};stoken_v2={value};mid=fixture"
        result = await mys_api.get_cookie_token_by_stoken(
            "", account, full, is_os=region == "os"
        )
    await projection(bot, result)


@service.on_prefix("fixturepassport", prefix=False, block=True)
async def passport_probe(bot, ev):
    case, account = ev.text.strip().split()
    token = "v2_probe_" + case
    session = f"stuid={account};stoken={token};mid=probe_mid"
    if case == "missing":
        session = None
    if case.startswith("hyp_"):
        if case == "hyp_missing":
            session = None
        device = {} if case == "hyp_automatic" else {
            "device_id": "test-device-id", "device_fp": "test-device-fp",
            "device_info": "Test/Model/A:13/TestBuild",
        }
        result = await mys_api.exchange_hyp_stoken_to_bbs_stoken("", "", session, **device)
    else:
        result = await mys_api.get_cookie_token_by_stoken_cn(token, account, session)
    if isinstance(result, int):
        return await bot.send(str(result))
    # Compare every ordered value without disclosing any credential material.
    await projection(bot, result, ordered=True)
