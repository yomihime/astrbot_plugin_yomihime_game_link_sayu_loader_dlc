"""Exercise the public methods without exposing synthetic inputs in replies."""

import hashlib
import json

from gsuid_core.sv import SV
from gsuid_core.utils.api.mys_api import mys_api

service = SV("Exchange arguments", area="DIRECT")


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
    encoded = json.dumps(result, sort_keys=True, separators=(",", ":")).encode("ascii")
    await bot.send("projection " + hashlib.sha256(encoded).hexdigest())
