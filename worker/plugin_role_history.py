"""Role-scoped credentials and private query reads through the host issuer."""

import hashlib
import json
import time

from plugin_account_intake import IssuerUnavailable, _private_reference


def _digest(value):
    return hashlib.sha256(value.encode("utf8")).hexdigest()


def _json(value):
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"))


async def _owner(api, uid, game, credential):
    from player_sources import digits
    from plugin_mys import _owner_models, _require_root_operation

    _require_root_operation()
    models = _owner_models()
    if models is None or not digits(uid) or game != "gs":
        raise IssuerUnavailable()
    canonical = await api.get_uid(uid, game)
    if not digits(canonical) or api.check_os(canonical, game) != api.check_os(uid, game):
        raise IssuerUnavailable()
    row = await models.GsUser.select_data_by_uid(canonical, game)
    if (
        row is None or not digits(row.mys_id) or row.uid != canonical
        or row.region != api.get_server_id(canonical, game)
        or not credential or row.stoken != credential
    ):
        raise IssuerUnavailable()
    return row.mys_id, row.id, canonical, row.status, row.device_id, row.fp


def _selector(api, overseas, device, fingerprint, account, credential, payload):
    from plugin_mys_schema.api import GET_AUTHKEY

    headers = dict(api._HEADER_OS if overseas else api._HEADER)
    if overseas:
        if not device or not fingerprint:
            raise IssuerUnavailable()
        headers.update({"x-rpc-device_id": device, "x-rpc-device_fp": fingerprint})
        dynamic = ["os-ds"]
    else:
        headers.update({
            "User-Agent": "okhttp/4.8.0", "x-rpc-app_version": api.mysVersion,
            "x-rpc-sys_version": "12", "x-rpc-client_type": "5", "x-rpc-channel": "mihoyo",
            "x-rpc-device_model": "Mi 10", "Referer": "https://app.mihoyo.com",
            "Host": "api-takumi.mihoyo.com",
        })
        # Fresh device fields are generated at issuance. Bind their native
        # profiles, never an arbitrary identifier provided by the caller.
        dynamic = ["web-ds", "upper-hex-32", "distinct-lower-alnum-1-10"]
    return _json([
        "role-session-v1", account, _digest(credential), "POST", GET_AUTHKEY.get(overseas),
        list(payload.items()), sorted((k.lower(), v) for k, v in headers.items()), dynamic,
    ])


async def authorize(api, uid, game_biz, server_id, game_name):
    region = server_id or api.RECOGNIZE_SERVER.get(str(uid)[0], "cn_gf01")
    overseas = api.check_os(uid, game_name)
    device = fingerprint = None
    if overseas:
        game_biz = "hk4e_global"
        device = await api.get_user_device_id(uid, game_name)
        fingerprint = await api.get_user_fp(uid, game_name)
    credential = await api.get_stoken(uid, game_name)
    if credential is None:
        return -51
    before = await _owner(api, uid, game_name, credential)
    if (overseas and (device, fingerprint) != before[-2:]) or region != api.get_server_id(uid, game_name):
        raise IssuerUnavailable()
    if not isinstance(game_biz, str) or not game_biz or len(game_biz) > 64:
        raise IssuerUnavailable()
    payload = {"auth_appid": "webview_gacha", "game_biz": game_biz, "game_uid": uid, "region": region}
    selection = _selector(api, overseas, device, fingerprint, before[0], credential, payload)
    bound = _json([
        "role-exchange-v1", "session", before[0], uid, region, _digest(credential), _digest(selection),
    ])
    result = await _private_reference("session", before[0], bound, overseas, role_session=uid)
    if before != await _owner(api, uid, game_name, credential):
        raise IssuerUnavailable()
    return result


async def history(api, uid, gacha_type, page, end_id):
    from player_http import read_account
    from player_sources import history_projection, valid_role_session
    from plugin_mys import _decode_response
    from plugin_mys_schema.api import GET_GACHA_LOG

    overseas = api.check_os(uid, "gs")
    region = api.get_server_id(uid, "gs")
    session = await api.get_stoken(uid, "gs")
    before = await _owner(api, uid, "gs", session) if session else None
    authorization = await api.get_authkey_by_cookie(uid)
    if isinstance(authorization, int):
        return authorization
    if not valid_role_session(authorization) or before != await _owner(api, uid, "gs", session):
        raise IssuerUnavailable()
    headers = api._HEADER_OS if overseas else api._HEADER
    application = _json(["ds", sorted((k.lower(), v) for k, v in headers.items()), history_projection(overseas)])
    params = {
        "uid": uid, "region": region, "gacha_type": gacha_type, "timestamp": int(time.time()),
        "page": page, "end_id": end_id,
    }
    raw = await read_account(
        GET_GACHA_LOG.get(overseas), params, before[0], authorization["authkey"],
        application_sha256=_digest(application), unsigned=not overseas,
    )
    if before != await _owner(api, uid, "gs", session):
        raise IssuerUnavailable()
    result = _decode_response(raw, complete_json=True)
    return result["data"] if isinstance(result, dict) else result
