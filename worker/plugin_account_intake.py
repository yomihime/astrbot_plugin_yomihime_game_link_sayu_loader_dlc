"""Private, invocation-scoped dispatch for native account intake services."""

import asyncio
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
    if type(stoken) is not str or type(mys_id) is not str:
        raise IssuerUnavailable()
    prefix = f"stuid={mys_id};stoken="
    if full_sk is not None and type(full_sk) is not str:
        raise IssuerUnavailable()
    if full_sk:
        if not full_sk.startswith(prefix):
            raise IssuerUnavailable()
        embedded = full_sk[len(prefix):]
        if stoken and stoken != embedded:
            raise IssuerUnavailable()
        stoken = embedded
    # Exactly one unquoted RFC 6265 cookie value. Other fields require a
    # separate host grant, including when supplied inside the token argument.
    if not re.fullmatch(r"[!-~]{1,4096}", stoken) or any(c in stoken for c in '",;\\'):
        raise IssuerUnavailable()
    return stoken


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
        stoken = _session_credential(stoken, mys_id, full_sk)
        value = await _private_reference("cookie", mys_id, stoken, False)
        if type(value) is int:
            return value
        return {"uid": mys_id, "cookie_token": value}

    async def get_all_token_by_stoken_os(self, stoken, mys_id, full_sk=None):
        stoken = _session_credential(stoken, mys_id, full_sk)
        value = await _private_reference("cookie", mys_id, stoken, True)
        if type(value) is int:
            return value
        return {
            "uid": mys_id,
            "cookie_token": value,
            "cookie_token_name": "cookie_token",
            "cookies": {
                "stuid": mys_id, "stoken": stoken, "cookie_token": value, "account_id": mys_id,
            },
        }

    async def get_stoken_by_login_ticket(self, lt, mys_id, is_os=None):
        # Native tries domestic first when the caller does not specify a
        # territory. Only a confirmed business rejection advances to overseas.
        territories = (False, True) if is_os is None else (is_os,)
        for territory in territories:
            value = await _private_reference("session", mys_id, lt, territory)
            if type(value) is not int:
                return {"list": [{"name": "stoken", "token": value}]}
        return value


class _CookieIssuer(AccountExchangeMethods):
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

    async def ck_in_new_device(self, uid, app_cookie=None, game_name=None):
        raise IssuerUnavailable()

    @staticmethod
    def get_overseas_device_id(account_id):
        from plugin_mys import BaseMysApi

        return BaseMysApi.get_overseas_device_id(account_id)

    @staticmethod
    def get_overseas_device_fp(account_id):
        from plugin_mys import BaseMysApi

        return BaseMysApi.get_overseas_device_fp(account_id)


intake_issuer = _CookieIssuer()


async def _private_reference(kind, account_id, value, is_os):
    from player_http import MissingPlayerAuthority, exchange_player_reference

    if (type(is_os) is not bool or type(account_id) is not str
            or not re.fullmatch("[0-9]{1,32}", account_id)
            or type(value) is not str or not 0 < len(value) <= 4096):
        raise IssuerUnavailable()
    try:
        return await exchange_player_reference(kind, account_id, value, territory="os" if is_os else "cn")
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
