"""Exercise the public methods without exposing synthetic inputs in replies."""

import hashlib
import json

from gsuid_core.sv import SV
from gsuid_core.utils.api.mys_api import mys_api

service = SV("Exchange arguments", area="DIRECT")


@service.on_prefix("exchangefixture", prefix=False, block=True)
async def exchange(bot, ev):
    case, region, account, value = ev.text.split()
    if case == "ticket":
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
