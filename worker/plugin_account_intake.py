"""Private, invocation-scoped dispatch for native account intake services."""

import asyncio
from importlib import import_module
from pathlib import Path
import sys

from plugin_bindings import _current
from port_errors import Unsupported


class IssuerUnavailable(Unsupported):
    def __init__(self):
        super().__init__("account intake requires a trusted host issuer")


class _CookieIssuer:
    """Use owner-authorized role reads for enrollment."""

    __slots__ = ()

    async def get_cookie_token_by_stoken(
        self, stoken, mys_id, full_sk=None, is_os=False
    ):
        raise IssuerUnavailable()

    async def get_stoken_by_login_ticket(self, lt, mys_id, is_os=None):
        raise IssuerUnavailable()

    async def get_mihoyo_bbs_info(self, mys_id, cookie=None, is_os=False):
        from gsuid_core.utils.api.mys_api import mys_api
        from player_http import has_player_lease

        if not has_player_lease():
            raise IssuerUnavailable()
        roles = await mys_api.get_mihoyo_bbs_info(mys_id, cookie, is_os)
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
