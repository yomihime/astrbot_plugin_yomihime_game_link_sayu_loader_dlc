"""Transport and task boundaries for the framework's account activity helpers."""

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

import plugin_bindings
from port_errors import Unsupported


@dataclass
class _SignGrant:
    owner: object
    uid: str
    game: str
    transport: object
    authorize: object
    active: bool = True


_current = ContextVar("sayu_sign_grant", default=None)


def _owner():
    owner = plugin_bindings._current.get()
    if (not owner or not owner.active or not owner.account_records or not owner.writable
            or owner.task is not asyncio.current_task()):
        raise Unsupported("private account operation required")
    return owner


@contextmanager
def sign_scope(uid, game, transport, *, authorize):
    """Allow a controlled service in tests. No live sign POST is authorized."""
    from httpx2 import MockTransport

    if type(transport) is not MockTransport or not callable(authorize):
        raise Unsupported("only an in-memory sign transport is available")
    grant = _SignGrant(_owner(), uid, game, transport, authorize)
    token = _current.set(grant)
    try:
        yield
    finally:
        grant.active = False
        _current.reset(token)


def owner_batch():
    from plugin_enumeration import owner_inventory

    return owner_inventory(_owner().adapter)


async def drain_batch(*batch):
    # Native daily_sign awaits each user before scheduling the next one.
    if len(batch) > 1:
        raise Unsupported("parallel account actions require independent grants")
    for operation in batch:
        await operation


def is_sign_target(target, game):
    from gsuid_core.utils.api.mys.sign_request import _BASE_URL, _SIGN_END_POINT

    if game not in _SIGN_END_POINT:
        return False
    endpoint = _SIGN_END_POINT[game]
    return any(
        path and target == _BASE_URL[game][region] + path
        for region, path in (("cn", endpoint.cn), ("os", endpoint.os))
    )


async def post_sign(api, game, target, header, data):
    from httpx2 import AsyncClient
    from gsuid_core.utils.api.mys.sign_request import _ACT_ID, _BASE_URL, _SIGN_END_POINT
    from gsuid_core.utils.database.models import GsUser
    from plugin_mys import _IssuerProofIntent, _WebProofIntent, _decode_response

    grant = _current.get()
    if (not grant or not grant.active or grant.owner is not _owner()
            or grant.game != game or grant.uid != data.get("uid")):
        raise Unsupported("account-changing sign-in requires a dedicated transport grant")
    uid = grant.uid
    overseas = api.check_os(uid, game)
    region = api.get_server_id(uid, game)
    base = _BASE_URL[game]["os" if overseas else "cn"]
    if target != base + _SIGN_END_POINT[game].get(overseas) or data != {
        "uid": uid, "region": region, "act_id": _ACT_ID[game][region], "lang": "zh-cn",
    }:
        raise Unsupported("invalid activity target")
    headers = dict(header)
    proof = headers.pop("DS", None)
    if type(proof) is not (_IssuerProofIntent if overseas else _WebProofIntent) or not proof.current():
        raise Unsupported("activity proof is outside the current owner")
    main_uid = await api.get_uid(uid, game)
    row = await GsUser.select_data_by_uid(main_uid, game)
    if row is None or not row.cookie or headers.get("Cookie") != row.cookie:
        raise Unsupported("activity credential differs from the selected role")
    if overseas:
        headers["x-rpc-device_id"] = await api.get_user_device_id(uid, game)
        headers["x-rpc-device_fp"] = await api.get_user_fp(uid, game)
    if row.device_info is not None and main_uid == uid:
        headers["User-Agent"] = api._device_user_agent(row.device_info, headers.get("User-Agent"))
    headers["DS"] = grant.authorize("POST", target, "os" if overseas else "web")
    if not headers["DS"]:
        raise Unsupported("missing activity authorization")
    async with AsyncClient(transport=grant.transport, follow_redirects=False, trust_env=False) as client:
        async with client.stream("POST", target, json=data, headers=headers) as response:
            buf = bytearray()
            async for part in response.aiter_bytes(chunk_size=65536):
                if len(buf) + len(part) > 512 * 1024:
                    raise Unsupported("oversized sign response")
                buf.extend(part)
    return _decode_response(bytes(buf), complete_json=True)
