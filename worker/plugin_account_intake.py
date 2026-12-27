"""Private, invocation-scoped dispatch for native account intake services."""

import asyncio
import hashlib
from http.cookies import SimpleCookie
from importlib import import_module
import json
from pathlib import Path
import re
import sys

from plugin_bindings import _current
from port_errors import IssuerUnavailable, Unsupported


# Public sentinel used by the upstream migration, never an issued value.
LEGACY_SHARED_FAKE_FP = "38d7f191c78a0"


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


def _game_cookie_selector(token, uid):
    if (
        type(uid) is not str or not re.fullmatch("[0-9]{1,32}", uid)
        or type(token) is not str or not re.fullmatch("[!-~]{1,4096}", token)
    ):
        raise IssuerUnavailable()
    # The issuer covers both GET fields and the input type. The quoted array
    # cannot be a legacy session token or an stuid=... cookie selector.
    digest = hashlib.sha256(token.encode("ascii")).hexdigest()
    return json.dumps(["game-cookie-v1", uid, digest], separators=(",", ":"))


def _cookie_binding(account, selector, template):
    application = json.dumps(template, ensure_ascii=True, separators=(",", ":"))
    return json.dumps([
        "cookie-application-v1", account, hashlib.sha256(selector.encode("ascii")).hexdigest(),
        hashlib.sha256(application.encode("ascii")).hexdigest(),
    ], separators=(",", ":"))


async def _game_cookie(api, token, uid):
    from plugin_mys_schema.api import GET_COOKIE_TOKEN_BY_GAME_TOKEN

    # This GET takes account_id, not uid. Native sends the base headers
    # without looking up any game role or preparing a fingerprint.
    bound = _cookie_binding(uid, _game_cookie_selector(token, uid), [
        "game-cookie-cn-v1", "GET", GET_COOKIE_TOKEN_BY_GAME_TOKEN.get(),
        sorted((name.lower(), value) for name, value in api._HEADER.items()),
        ["game_token", "account_id"],
    ])
    result = await _private_reference("cookie", uid, bound, False)
    if type(result) is int:
        return result
    return {"uid": uid, "cookie_token": result}


async def _cn_cookie(api, account, selector):
    """Authorize an account-scoped GET without reading or creating a role."""
    from player_http import has_player_lease
    from player_sources import digits
    from plugin_mys import _owner_models, _require_root_operation
    from plugin_mys_schema.api import GET_COOKIE_TOKEN

    if not digits(account) or _owner_models() is None or not has_player_lease():
        raise IssuerUnavailable()
    _require_root_operation()
    headers = dict(api._HEADER)
    device = headers.pop("x-rpc-device_id", api.get_overseas_device_id(account))
    fp = headers.pop("x-rpc-device_fp", api.get_overseas_device_fp(account))
    # An old consent for a role device or a different account cannot be reused.
    bound = _cookie_binding(account, selector, [
        "session-cookie-cn-account-v1", "GET", GET_COOKIE_TOKEN.get(),
        sorted((name.lower(), value) for name, value in headers.items()),
        device, fp, "stoken-uid",
    ])
    return await _private_reference("cookie", account, bound, False)


class AccountExchangeMethods:
    """The public account API and built-in enrollment share one issuer boundary."""

    __slots__ = ()

    HYP_VERSION = "1.3.3.182"

    @staticmethod
    def _hyp_qrcode_header(device_id):
        return {
            "x-rpc-device_id": device_id,
            "User-Agent": f"HYPContainer/{AccountExchangeMethods.HYP_VERSION}",
            "x-rpc-app_id": "ddxf5dufpuyo",
            "x-rpc-client_type": "3",
        }

    @staticmethod
    def _parse_stoken_fields(stoken, mys_id, full_sk=None):
        fields = SimpleCookie(full_sk) if full_sk else {}

        def first(*keys):
            return next((fields[key].value for key in keys if key in fields), "")

        return (
            stoken or first("stoken", "stoken_v2"),
            mys_id or first("stuid", "stuid_v2", "account_id_v2", "account_id", "ltuid_v2", "ltuid"),
            first("mid", "stmid_v2", "stmid", "account_mid_v2", "ltmid_v2"),
        )

    @staticmethod
    def _check_session_input(stoken, mys_id, full_sk):
        if type(stoken) is not str or type(mys_id) is not str:
            raise IssuerUnavailable()
        if full_sk is None:
            return
        if type(full_sk) is not str or len(full_sk) > 4096 or not full_sk.isprintable():
            raise IssuerUnavailable()
        if not full_sk:
            return
        # SimpleCookie silently collapses duplicate keys. Reject ambiguous
        # credentials before the native parser selects its preferred alias.
        keys = set()
        for pair in full_sk.split(";"):
            name, sep, value = pair.strip().partition("=")
            if not sep or not name or not value or name in keys:
                raise IssuerUnavailable()
            keys.add(name)
        fields = SimpleCookie(full_sk)
        if set(fields) != keys:
            raise IssuerUnavailable()
        for name in ("stoken", "stoken_v2"):
            if name in fields and stoken and fields[name].value != stoken:
                raise IssuerUnavailable()

    @staticmethod
    def _validate_passport(token, account, mid, full_sk):
        _session_credential(token, account, None)
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", mid) or not full_sk.isascii():
            raise IssuerUnavailable()
        fields = SimpleCookie(full_sk)
        for name in ("stuid", "stuid_v2", "account_id_v2", "account_id", "ltuid_v2", "ltuid"):
            if name in fields and fields[name].value != account:
                raise IssuerUnavailable()

    async def exchange_hyp_stoken_to_bbs_stoken(
        self, stoken, mys_id="", full_sk=None, device_id=None, device_fp=None, device_info=None,
    ):
        from plugin_mys_schema.api import CREATE_AUTH_TICKET_BY_GAME_BIZ, LOGIN_BY_AUTH_TICKET

        self._check_session_input(stoken, mys_id, full_sk)
        token, account, mid = self._parse_stoken_fields(stoken, mys_id, full_sk)
        if not token or not mid or not account.isdigit():
            return -100
        self._validate_passport(token, account, mid, full_sk)
        if any(value is not None and (type(value) is not str or len(value) > 1024)
               for value in (device_id, device_fp, device_info)):
            raise IssuerUnavailable()
        brand, model, version, _ = self._parse_device_info(device_info or "")
        # One grant covers both calls. The issuer retains the one-time ticket
        # and shares a single device across verification and login.
        application = [
            "hyp-bbs-cn-v1", "POST", CREATE_AUTH_TICKET_BY_GAME_BIZ.get(),
            LOGIN_BY_AUTH_TICKET.get(), self.HYP_VERSION, self.mysVersion,
            hashlib.sha256(token.encode("ascii")).hexdigest(), mid,
            device_id or None, device_fp or None, brand, model, version,
        ]
        selector = _cookie_binding(account, full_sk, application)
        issued = await _private_reference("session", account, selector, False, account_tokens=True)
        if type(issued) is int:
            return issued
        session = issued["session"]
        alias = issued.get("mid") or mid
        return {
            "stoken": session, "uid": account, "mid": alias,
            "app_cookie": f"stuid={account};stoken={session};mid={alias}",
        }

    async def get_stoken_by_game_token(self, account_id, game_token):
        if (type(account_id) is not int or not 0 < account_id < 10**32
                or type(game_token) is not str or not re.fullmatch("[!-~]{1,4096}", game_token)):
            raise IssuerUnavailable()
        digest = hashlib.sha256(game_token.encode("ascii")).hexdigest()
        selector = json.dumps(["game-session-v1", account_id, digest], separators=(",", ":"))
        return await _private_reference("session", str(account_id), selector, False, game_session=True)

    async def get_cookie_token(self, token, uid):
        return await _game_cookie(self, token, uid)

    async def get_cookie_token_by_game_token(self, token, uid):
        return await _game_cookie(self, token, uid)

    async def get_cookie_token_by_stoken(
        self, stoken, mys_id, full_sk=None, is_os=False
    ):
        if type(is_os) is not bool:
            raise IssuerUnavailable()
        if is_os:
            return await self.get_all_token_by_stoken_os(stoken, mys_id, full_sk)
        return await self.get_cookie_token_by_stoken_cn(stoken, mys_id, full_sk)

    async def get_cookie_token_by_stoken_cn(self, stoken, mys_id, full_sk=None):
        self._check_session_input(stoken, mys_id, full_sk)
        token, account, mid = self._parse_stoken_fields(stoken, mys_id, full_sk)
        if not token:
            return -100
        if mid:
            from plugin_account_projection import project_cn_account_tokens
            from plugin_mys_schema.api import EXCHANGE_TOKEN

            # The issuer owns the two correlated passport requests. A scalar
            # GET authorization must not authorize this exchange or vice versa.
            self._validate_passport(token, account, mid, full_sk)
            selector = _cookie_binding(account, full_sk, [
                "passport-cn-v1", "POST", EXCHANGE_TOKEN.get(), self.mysVersion,
                hashlib.sha256(token.encode("ascii")).hexdigest(), mid, [4, 2],
            ])
            issued = await _private_reference("cookie", account, selector, False, account_tokens=True)
            if type(issued) is int:
                return issued
            return project_cn_account_tokens(account, mid, **issued)
        if token.startswith("v2_"):
            return -100
        _, selector = _session_credential(token, account, full_sk)
        value = await _cn_cookie(self, account, selector)
        if type(value) is int:
            return value
        return {"uid": account, "cookie_token": value}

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
    return _profile_selector(selector, [info, fingerprint])


def _profile_selector(selector, values):
    profile = json.dumps(values, ensure_ascii=True, separators=(",", ":"))
    session_digest = hashlib.sha256(selector.encode("ascii")).hexdigest()
    profile_digest = hashlib.sha256(profile.encode("ascii")).hexdigest()
    return f"device-profile-v1:{session_digest}:{profile_digest}"


async def initialize_role_fingerprint(api, users, row, uid, game_name):
    """Obtain an approved role fingerprint before a game session exists."""
    from player_sources import digits
    from plugin_account_devices import device_snapshot, finish_role_fingerprint
    from plugin_mys_schema.api import GET_FP

    game = game_name or "gs"
    role = str(uid)
    if game not in ("gs", "sr", "zzz") or not digits(role):
        raise IssuerUnavailable()
    original = device_snapshot(row)
    region = api.get_server_id(role, game)
    if row is not None:
        column = "region" if game == "gs" else game + "_region"
        stale = api.is_legacy_shared_fp(row.fp) and not row.device_info
        if (
            row.cookie not in (None, "") or row.stoken is not None
            or (row.fp is not None and not stale)
            or getattr(row, column, None) not in (None, region)
        ):
            raise IssuerUnavailable()
    # For a role-only grant the issuer must approve that role as its subject.
    # Neither this identifier nor the result substitutes for a game session.
    subject = row.mys_id if row is not None and row.mys_id is not None else role
    template = json.dumps([
        "role-fingerprint-v1", game, "POST", GET_FP.get(),
        sorted((k.lower(), v) for k, v in api._HEADER.items()),
        "native-default", "fresh-device-and-seed",
    ], ensure_ascii=True, separators=(",", ":"))
    request = json.dumps([
        "role-device-v1", subject, role, region, hashlib.sha256(template.encode("ascii")).hexdigest(),
    ], ensure_ascii=True, separators=(",", ":"))
    code, metadata = await _private_reference("device_initialize", subject, request, False, standalone=True)
    if code or (row is not None and row.device_id is not None and row.device_id != metadata[1]):
        raise IssuerUnavailable()
    return await finish_role_fingerprint(users, uid, game_name, original, metadata)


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


def _direct_device_profile(api, device_id, fingerprint, info, cookie):
    """Bind the issuer to both native requests, including the caller's device."""
    from plugin_mys_schema.api import DEVICE_LOGIN, SAVE_DEVICE

    if type(info) is not str or len(info) > 1024:
        raise IssuerUnavailable()
    from device_application import application

    if (
        any(ord(c) < 32 or ord(c) == 127 for c in info)
        or any(type(x) is not str or not re.fullmatch("[A-Za-z0-9_-]{8,64}", x)
               for x in (device_id, fingerprint))
        or type(cookie) is not str or not 0 < len(cookie) <= 4096 or not cookie.isprintable()
    ):
        raise IssuerUnavailable()
    body, headers = application(api, device_id, fingerprint, info)
    return [
        "device-login-v1", info, hashlib.sha256(cookie.encode()).hexdigest(),
        "POST", DEVICE_LOGIN.get(), SAVE_DEVICE.get(), list(body.items()),
        sorted((k.lower(), v) for k, v in headers.items()), ["shared-hex-19", "shared-passport-ds"],
    ]


async def _device_stages(account, selector, stages, unchanged, fingerprint=None, device_id=None):
    from player_http import PlayerExchangeUnknown

    metadata = None
    for kind in stages:
        code, current = await _private_reference(kind, account, selector, False)
        if (
            (metadata is not None and current != metadata)
            or (fingerprint is not None and current[0] != fingerprint)
            or (device_id is not None and current[1] != device_id)
        ):
            raise PlayerExchangeUnknown()
        await unchanged()
        metadata = current
        if code and kind in ("device_login", "device_save"):
            return metadata, code
    return metadata, code


class DeviceExchangeMethods:
    __slots__ = ()

    @staticmethod
    def _parse_device_info(device_info):
        parts = [item.strip() for item in device_info.split("/")]
        brand = parts[0] or "OnePlus"
        model = (parts[1] if len(parts) > 1 else "") or "PHK110"
        version = (parts[2].partition(":")[2].strip() if len(parts) > 2 else "") or "14"
        build = (parts[3] if len(parts) > 3 else "") or "SKQ1.221119.001"
        return brand, model, version, build

    async def device_login_and_save(self, device_id, device_fp, device_info, cookie):
        from player_sources import DEVICE_STAGES
        from plugin_account_devices import device_snapshot
        from plugin_mys import _owner_models, _require_root_operation

        profile = _direct_device_profile(self, device_id, device_fp, device_info, cookie)
        _require_root_operation()
        models = _owner_models()
        if models is None:
            raise IssuerUnavailable()

        async def selected():
            field = "stoken" if cookie.startswith("stuid=") else "cookie"
            rows = await models.GsUser.select_rows(**{field: cookie})
            if not rows:
                raise IssuerUnavailable()
            # The native handler updates one role at a time. Their device
            # fields may differ, but they must share one exact authorization.
            account, credential = rows[0].mys_id, rows[0].stoken
            bound_cookie = rows[0].cookie
            if not account or not credential or not bound_cookie:
                raise IssuerUnavailable()
            # Both values identify the same authorization. Looking up only
            # the submitted one could hide a concurrent change to a sibling
            # role sharing the other credential.
            other = {"cookie": bound_cookie} if field == "stoken" else {"stoken": credential}
            siblings = await models.GsUser.select_rows(**other)
            if {row.id for row in rows} != {row.id for row in siblings}:
                raise IssuerUnavailable()
            snapshots = {}
            for row in rows:
                require_account_owner(row.bot_id, row.user_id)
                if (row.mys_id, row.stoken, row.cookie) != (account, credential, bound_cookie):
                    raise IssuerUnavailable()
                snapshots[row.id] = device_snapshot(row)
            return account, credential, snapshots

        original = await selected()
        account, credential, _ = original
        _, session = _session_credential("", account, credential)
        selector = _profile_selector(session, profile)

        async def unchanged():
            if await selected() != original:
                raise IssuerUnavailable()

        _, code = await _device_stages(account, selector, DEVICE_STAGES[1:], unchanged, device_fp, device_id)
        # PlayerDeviceResult carries the verified status only. Do not fabricate
        # provider payloads, messages or any other fields.
        return code if code else {"retcode": code}

    @staticmethod
    def is_legacy_shared_fp(fp):
        return fp == LEGACY_SHARED_FAKE_FP

    async def ck_in_new_device(self, uid, app_cookie=None, game_name=None, mys_id=None):
        from player_sources import DEVICE_STAGES
        from plugin_account_devices import device_snapshot, enrollment_rows, finish_enrollment
        from plugin_mys import _owner_models, _require_role, _require_root_operation

        _require_root_operation()
        models = _owner_models()
        if models is None:
            raise IssuerUnavailable()
        _require_role(uid)
        users = models.GsUser
        if not app_cookie:
            by_account = await users.base_select_data(mys_id=mys_id) if mys_id else None
            app_cookie = (by_account.stoken if by_account else None) or await self.get_stoken(uid, game_name)
        match = re.match(r"stuid=([0-9]{1,32});", app_cookie) if type(app_cookie) is str else None
        if not match or (mys_id and match[1] != mys_id):
            raise IssuerUnavailable()
        account_id = match[1]
        _, selector = _session_credential("", account_id, app_cookie)

        async def select():
            return await enrollment_rows(users, uid, game_name, app_cookie, mys_id)

        rows = await select()
        for row in rows:
            if row is not None:
                require_account_owner(row.bot_id, row.user_id)
                if row.mys_id != account_id:
                    raise IssuerUnavailable()
        stored = next((row for row in rows if row is not None), None)
        original = tuple(map(device_snapshot, rows))
        stages = DEVICE_STAGES
        fingerprint = None
        device_id = stored.device_id or None if stored is not None else None
        if stored and stored.device_info:
            fingerprint = stored.fp
            selector = _device_selector(selector, stored.device_info, fingerprint)
        elif stored and stored.fp and not self.is_legacy_shared_fp(stored.fp):
            fingerprint = stored.fp
            selector = _device_selector(selector, "OnePlus/PHK110/OP2020L1", fingerprint)
        if fingerprint is not None:
            stages = DEVICE_STAGES[1:]

        async def unchanged():
            if tuple(map(device_snapshot, await select())) != original:
                raise IssuerUnavailable()

        metadata, _ = await _device_stages(account_id, selector, stages, unchanged, fingerprint, device_id)
        await finish_enrollment(users, uid, game_name, app_cookie, mys_id, original, metadata)
        return metadata


class _CookieIssuer(AccountExchangeMethods, DeviceExchangeMethods):
    """Require an authorized, confirmed role list before recording enrollment."""

    __slots__ = ()

    @property
    def _HEADER(self):
        from gsuid_core.utils.api.mys_api import mys_api

        return mys_api._HEADER

    async def get_cookie_token_by_stoken_cn(self, stoken, mys_id, full_sk=None):
        from gsuid_core.utils.api.mys_api import mys_api

        return await mys_api.get_cookie_token_by_stoken_cn(stoken, mys_id, full_sk)

    async def get_mihoyo_bbs_info(self, mys_id, cookie=None, is_os=False):
        from gsuid_core.utils.api.mys_api import mys_api
        from player_http import has_player_lease

        if not has_player_lease():
            raise IssuerUnavailable()
        roles = _confirmed_role_list(await mys_api._read_role_card(mys_id, cookie, is_os))
        if roles == []:
            # The pinned validator returns its unbound-account error before
            # cache, device or account writes, even with an existing binding.
            return roles
        # The native intake continues after some integer API errors. Enrollment
        # needs an authenticated role response before it may write any rows.
        supported = {1, 2, 3, 4, 6, 8, 10}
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


async def _private_reference(kind, account_id, value, is_os, *, account_tokens=False, game_session=False, role_cookie=False, role_session=None, standalone=False):
    from player_http import MissingPlayerAuthority, exchange_player_reference

    if (type(is_os) is not bool or type(account_id) is not str
            or not re.fullmatch("[0-9]{1,32}", account_id)
            or type(value) is not str or not 0 < len(value) <= 4096):
        raise IssuerUnavailable()
    try:
        return await exchange_player_reference(
            kind, account_id, value, territory="os" if is_os else "cn",
            account_tokens=account_tokens, game_session=game_session,
            **({"role_cookie": True} if role_cookie else {}),
            **({"standalone": True} if standalone else {}),
            **({"role_session": role_session} if role_session is not None else {}),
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
    card = module + ".core_user"
    for name in (card + ".draw_user_card", card, module + ".user_login", module):
        sys.modules.pop(name, None)
    with registration(plugin):
        import_module(module + ".user_login")
        import_module(card)
        # Release both lazy PIL file handles before the generation can retire.
        drawing = import_module(card + ".draw_user_card")
        drawing.status_off.load()
        drawing.status_on.load()
