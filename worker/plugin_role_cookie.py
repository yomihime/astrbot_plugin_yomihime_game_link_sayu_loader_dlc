"""Owner-bound secondary cookie exchange and ordered resource projections."""

import hashlib
import json

from plugin_account_intake import IssuerUnavailable, _private_reference


def _selector(account, cookie, url, data, headers, signed):
    # This request cannot be confused with a bare session or game token.
    # Dynamic signatures stay with the issuer. Only the input hash crosses IPC.
    return json.dumps([
        "role-cookie-v1", account, hashlib.sha256(cookie.encode("utf8")).hexdigest(),
        "POST", url, list(data.items()), sorted((k.lower(), v) for k, v in headers.items()), signed,
    ], ensure_ascii=True, separators=(",", ":"))


async def exchange_role_cookie(api, uid):
    from player_sources import digits
    from plugin_mys import _owner_models, _require_root_operation
    from plugin_mys_schema.api import HK4E_LOGIN

    _require_root_operation()
    models = _owner_models()
    if not digits(uid) or uid[0] not in api.RECOGNIZE_SERVER or models is None:
        raise IssuerUnavailable()
    cookie = await api.get_ck(uid, "OWNER", "gs")
    if type(cookie) is not str or not cookie:
        raise IssuerUnavailable()
    canonical = await api.get_uid(uid, "gs")
    overseas = api.check_os(uid, "gs")
    region = api.RECOGNIZE_SERVER[uid[0]]
    if not digits(canonical) or api.check_os(canonical, "gs") != overseas:
        raise IssuerUnavailable()
    headers = {
        "Content-Type": "application/json;charset=UTF-8",
        "Referer": "https://webstatic.mihoyo.com/",
        "Origin": "https://webstatic.mihoyo.com",
    }
    if overseas:
        headers.update(api._HEADER_OS)
        headers["x-rpc-device_id"] = await api.get_user_device_id(uid, "gs")
        headers["x-rpc-device_fp"] = await api.get_user_fp(uid, "gs")

    async def snapshot():
        if await api.get_uid(uid, "gs") != canonical:
            raise IssuerUnavailable()
        row = await models.GsUser.select_data_by_uid(canonical, "gs")
        if (
            row is None or not digits(row.mys_id) or row.uid != canonical
            or row.region != api.get_server_id(canonical, "gs") or row.cookie != cookie
            or overseas and (
                not row.device_id or not row.fp
                or headers["x-rpc-device_id"] != row.device_id or headers["x-rpc-device_fp"] != row.fp
            )
        ):
            raise IssuerUnavailable()
        return row.mys_id, row.id, row.device_id, row.fp, row.status

    before = await snapshot()
    payload = {
        "game_biz": "hk4e_global" if overseas else "hk4e_cn",
        "lang": "zh-cn", "uid": uid, "region": region,
    }
    selector = _selector(before[0], cookie, HK4E_LOGIN.get(overseas), payload, headers, overseas)
    bound = json.dumps([
        "role-exchange-v1", "cookie", before[0], uid, region,
        hashlib.sha256(cookie.encode("utf8")).hexdigest(), hashlib.sha256(selector.encode("ascii")).hexdigest(),
    ], separators=(",", ":"))
    value = await _private_reference("cookie", before[0], bound, overseas, role_cookie=True)
    if before != await snapshot():
        raise IssuerUnavailable()
    if type(value) is int:
        return None
    return "e_hk4e_token=" + value


def ordered_application(spec, params, header, cookie, defaults):
    """Validate the native client layout before comparing the whole bundle."""
    from player_sources import issued_reference

    if type(header) is not dict or set(header) != {"Cookie"} or type(header["Cookie"]) is not str:
        raise IssuerUnavailable()
    keys = [k for k, _ in spec.prefix] + ["badge_uid", "badge_region"] + [k for k, _ in spec.suffix]
    if list(params) != keys or not cookie or "e_hk4e_token=" in cookie:
        raise IssuerUnavailable()
    bundle = header["Cookie"]
    if spec.extra_cookie_first:
        extra, _, original = bundle.partition(";")
    else:
        original, _, extra = bundle.rpartition(";")
    name, _, ref = extra.partition("=")
    if original != cookie or name != "e_hk4e_token" or not issued_reference("cookie", ref):
        raise IssuerUnavailable()
    # The low-level client fills device metadata for uid and role_id only.
    # badge_uid sends the application's static headers or just the cookies.
    return bundle, dict(defaults) if spec.signed else {}
