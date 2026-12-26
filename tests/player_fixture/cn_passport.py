"""One public account call per event, shared verbatim by both runners."""

from hashlib import sha256
import json

from gsuid_core.sv import SV
from gsuid_core.utils.api.mys_api import mys_api


service = SV("Private account exchange probe", area="DIRECT")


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
    payload = json.dumps(result, separators=(",", ":")).encode()
    await bot.send("projection " + sha256(payload).hexdigest())
