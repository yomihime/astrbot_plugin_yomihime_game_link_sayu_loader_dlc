"""Private, invocation-scoped dispatch for native account intake services."""

import asyncio
import hashlib
from importlib import import_module
import json
from pathlib import Path
import re
import sys

from plugin_bindings import _current
from port_errors import Unsupported


class IssuerUnavailable(Unsupported):
    def __init__(self):
        super().__init__("account intake requires a trusted host issuer")


def _session_credential(stoken, mys_id, full_sk):
    """Return the projection token and the exact input covered by issuer consent."""
    if type(stoken) is not str or type(mys_id) is not str:
        raise IssuerUnavailable()
    if full_sk is not None and type(full_sk) is not str:
        raise IssuerUnavailable()
    selector = None
    if full_sk:
        if len(full_sk) > 4096 + len(f"stuid={mys_id};stoken="):
            raise IssuerUnavailable()
        fields = full_sk.split(";")
        if len(fields) not in (2, 3) or fields[0] != f"stuid={mys_id}":
            raise IssuerUnavailable()
        name, _, embedded = fields[1].partition("=")
        if name not in ("stoken", "stoken_v2"):
            raise IssuerUnavailable()
        if len(fields) == 3 and not re.fullmatch(r"mid=[A-Za-z0-9_-]{1,64}", fields[2]):
            raise IssuerUnavailable()
        if stoken and stoken != embedded:
            raise IssuerUnavailable()
        stoken = embedded
        # Additional fields or a different cookie name must never inherit the
        # legacy token-only grant. The transport sends only the selector hash.
        if len(fields) == 3 or name != "stoken":
            if len(full_sk) > 4096:
                raise IssuerUnavailable()
            selector = full_sk
    if not re.fullmatch(r"[!-~]{1,4096}", stoken) or any(c in stoken for c in '",;\\'):
        raise IssuerUnavailable()
    return stoken, selector or stoken


def _confirmed_role_list(raw):
    """Require an unambiguous publisher success before persisting a credential."""
    def distinct_keys(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("duplicate response field")
        return obj

    try:
        body = json.loads(raw.decode("utf8"), object_pairs_hook=distinct_keys) if raw is not None else None
    except (ValueError, RecursionError):
        raise Unsupported("invalid account role response") from None
    if isinstance(body, dict):
        codes = [body[name] for name in ("retcode", "code") if name in body]
        data = body.get("data")
        if codes and all(type(code) is int and code == 0 for code in codes):
            if isinstance(data, dict) and isinstance(data.get("list"), list):
                return data["list"]
    raise Unsupported("the account service did not confirm any game roles")


class AccountExchangeMethods:
    """The public account API and built-in enrollment share one issuer boundary."""

    __slots__ = ()

    async def get_cookie_token_by_stoken(
        self, stoken, mys_id, full_sk=None, is_os=False
    ):
        if type(is_os) is not bool:
            raise IssuerUnavailable()
        if is_os:
            return await self.get_all_token_by_stoken_os(stoken, mys_id, full_sk)
        return await self.get_cookie_token_by_stoken_cn(stoken, mys_id, full_sk)

    async def get_cookie_token_by_stoken_cn(self, stoken, mys_id, full_sk=None):
        _, selector = _session_credential(stoken, mys_id, full_sk)
        value = await _private_reference("cookie", mys_id, selector, False)
        if type(value) is int:
            return value
        return {"uid": mys_id, "cookie_token": value}

    async def get_all_token_by_stoken_os(self, stoken, mys_id, full_sk=None):
        from plugin_account_projection import project_os_account_tokens

        stoken, selector = _session_credential(stoken, mys_id, full_sk)
        value = await _private_reference("cookie", mys_id, selector, True, account_tokens=True)
        if type(value) is int:
            return value
        return project_os_account_tokens(mys_id, stoken, **value)

    async def get_stoken_by_login_ticket(self, lt, mys_id, is_os=None):
        # Native tries domestic first when the caller does not specify a
        # territory. Only a confirmed business rejection advances to overseas.
        territories = (False, True) if is_os is None else (is_os,)
        for territory in territories:
            value = await _private_reference("session", mys_id, lt, territory)
            if type(value) is not int:
                return {"list": [{"name": "stoken", "token": value}]}
        return value


def _device_selector(selector, info, fingerprint):
    if type(info) is not str or len(info) > 1024:
        raise IssuerUnavailable()
    if len(info.split("/")) < 2:
        # Native device_login_and_save reads the brand and model before I/O.
        raise IndexError("list index out of range")
    if fingerprint is not None and (
        type(fingerprint) is not str or not re.fullmatch("[A-Za-z0-9_-]{8,64}", fingerprint)
    ):
        raise IssuerUnavailable()
    profile = json.dumps([info, fingerprint], ensure_ascii=True, separators=(",", ":"))
    session_digest = hashlib.sha256(selector.encode("ascii")).hexdigest()
    profile_digest = hashlib.sha256(profile.encode("ascii")).hexdigest()
    return f"device-profile-v1:{session_digest}:{profile_digest}"


async def initialize_user_fingerprint(users, row, uid, game_name):
    """Resolve a missing stored fingerprint using a separately approved operation."""
    from plugin_account_devices import device_snapshot, finish_fingerprint

    if not row.stoken or not row.device_info or not row.device_id or not row.mys_id:
        raise IssuerUnavailable()
    region = getattr(row, "region" if game_name in ("gs", None) else game_name + "_region", None)
    if not region:
        raise IssuerUnavailable()
    original = device_snapshot(row)
    _, selector = _session_credential("", row.mys_id, row.stoken)
    profile = _device_selector(selector, row.device_info, None)
    request = json.dumps(
        ["device-initialize-v1", hashlib.sha256(profile.encode("ascii")).hexdigest(),
         str(uid), region, row.device_id],
        ensure_ascii=True, separators=(",", ":"),
    )
    code, metadata = await _private_reference("device_initialize", row.mys_id, request, False)
    if code or metadata[1] != row.device_id:
        raise IssuerUnavailable()
    return await finish_fingerprint(users, uid, game_name, original, metadata[0])


class DeviceExchangeMethods:
    __slots__ = ()

    async def ck_in_new_device(self, uid, app_cookie=None, game_name=None):
        from player_http import PlayerExchangeUnknown
        from player_sources import DEVICE_STAGES
        from plugin_account_devices import device_snapshot, finish_enrollment
        from plugin_mys import _owner_models, _require_role

        models = _owner_models()
        if models is None:
            raise IssuerUnavailable()
        _require_role(uid)
        users = models.GsUser
        if app_cookie is None:
            app_cookie = await self.get_stoken(uid, game_name)
            if app_cookie is None:
                return None
        match = re.match(r"stuid=([0-9]{1,32});", app_cookie) if type(app_cookie) is str else None
        if not match:
            raise IssuerUnavailable()
        account_id = match[1]
        _, selector = _session_credential("", account_id, app_cookie)
        stored = await users.base_select_data(stoken=app_cookie)
        row = await users.select_data_by_uid(uid, game_name)
        if any(record is not None and record.mys_id != account_id for record in (stored, row)):
            raise IssuerUnavailable()
        source, role = device_snapshot(stored), device_snapshot(row)
        stages = DEVICE_STAGES
        fingerprint = None
        if stored and stored.device_info:
            fingerprint = stored.fp
            selector = _device_selector(selector, stored.device_info, fingerprint)
            if fingerprint is not None:
                stages = DEVICE_STAGES[1:]
        metadata = None
        for kind in stages:
            # The reference returns metadata even for completed refusals.
            # An absent receipt or a changed identity must abort before writing.
            _, current = await _private_reference(kind, account_id, selector, False)
            if (metadata is not None and metadata != current) or (
                fingerprint is not None and current[0] != fingerprint
            ):
                raise PlayerExchangeUnknown()
            metadata = current
        await finish_enrollment(users, uid, game_name, app_cookie, source, role, metadata)
        return metadata


class _CookieIssuer(AccountExchangeMethods, DeviceExchangeMethods):
    """Require an authorized, confirmed role list before recording enrollment."""

    __slots__ = ()

    async def get_mihoyo_bbs_info(self, mys_id, cookie=None, is_os=False):
        from gsuid_core.utils.api.mys_api import mys_api
        from player_http import has_player_lease

        if not has_player_lease():
            raise IssuerUnavailable()
        roles = _confirmed_role_list(await mys_api._read_role_card(mys_id, cookie, is_os))
        # The native intake continues after some integer API errors. Enrollment
        # needs an authenticated role response before it may write any rows.
        supported = {1, 2, 3, 4, 6, 8}
        if not isinstance(roles, list) or not any(
            isinstance(role, dict) and type(role.get("game_id")) is int
            and role["game_id"] in supported for role in roles
        ):
            raise Unsupported("the account service did not confirm any game roles")
        for role in roles:
            if not isinstance(role, dict) or type(role.get("game_id")) is not int:
                raise Unsupported("invalid account role response")
            if role["game_id"] in supported:
                uid = role.get("game_role_id")
                if type(uid) is not str or not uid.isascii() or not uid.isdigit():
                    raise Unsupported("invalid account role identifier")
        return roles

    async def get_stoken(self, uid, game_name=None):
        from gsuid_core.utils.api.mys_api import mys_api

        return await mys_api.get_stoken(uid, game_name)

    @staticmethod
    def get_overseas_device_id(account_id):
        from plugin_mys import BaseMysApi

        return BaseMysApi.get_overseas_device_id(account_id)

    @staticmethod
    def get_overseas_device_fp(account_id):
        from plugin_mys import BaseMysApi

        return BaseMysApi.get_overseas_device_fp(account_id)


intake_issuer = _CookieIssuer()


async def _private_reference(kind, account_id, value, is_os, *, account_tokens=False):
    from player_http import MissingPlayerAuthority, exchange_player_reference

    if (type(is_os) is not bool or type(account_id) is not str
            or not re.fullmatch("[0-9]{1,32}", account_id)
            or type(value) is not str or not 0 < len(value) <= 4096):
        raise IssuerUnavailable()
    try:
        return await exchange_player_reference(
            kind, account_id, value, territory="os" if is_os else "cn", account_tokens=account_tokens
        )
    except MissingPlayerAuthority:
        raise IssuerUnavailable() from None


def require_account_owner(bot_id, user_id):
    owner = _current.get()
    if (
        owner is None
        or not owner.active
        or not owner.account_records
        or owner.task is not asyncio.current_task()
        or (owner.adapter, owner.actor) != (bot_id, user_id)
    ):
        raise Unsupported("account intake requires the current private account owner")


def install_account_services(package, registration):
    namespace = "gsuid_core.buildin_plugins"
    package(namespace, Path(__file__).parent / "native_account_services")
    plugin = "core_command"
    module = namespace + "." + plugin
    # A fresh runtime must replay decorators, including in same-process tests.
    for name in (module + ".user_login", module):
        sys.modules.pop(name, None)
    with registration(plugin):
        import_module(module + ".user_login")
