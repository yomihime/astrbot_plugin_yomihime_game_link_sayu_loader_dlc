"""Owner-scoped, read-only game record queries for Sayu package plugins."""

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import hashlib
from importlib import import_module
import json
from pathlib import Path
import random
import string
import sys
import time
from typing import Callable
import uuid

import plugin_bindings
import plugin_logger
from plugin_account_intake import AccountExchangeMethods, DeviceExchangeMethods
from plugin_mys_schema import api as endpoint_schema
from plugin_mys_schema.api import ApiEndpoint


RECORD_BASE = "https://api-takumi-record.mihoyo.com"
BBS_URL = "https://bbs-api.mihoyo.com"
RECORD_BASE_OS = "https://bbs-api-os.hoyolab.com"
SERVER = dict(
    zip(
        "123456789",
        (
            "cn_gf01",
            "cn_gf01",
            "cn_gf01",
            "cn_gf01",
            "cn_qd01",
            "os_usa",
            "os_euro",
            "os_asia",
            "os_cht",
        ),
    )
)
SR_SERVER = {
    "1": "prod_gf_cn",
    "2": "prod_gf_cn",
    "5": "prod_qd_cn",
    **{k: v.replace("os_", "prod_official_") for k, v in SERVER.items() if k in "6789"},
}
ZZZ_SERVER = {
    "10": "prod_gf_us",
    "13": "prod_gf_jp",
    "15": "prod_gf_eu",
    "17": "prod_gf_sg",
}


def _record_endpoint(name, game, path):
    return ApiEndpoint(
        f"{RECORD_BASE}/game_record/app/{game}/api/{path}",
        f"{RECORD_BASE_OS}/game_record/{game}/api/{path}",
        name,
    )


ENDPOINTS = {
    name: getattr(endpoint_schema, name)
    for name in ("DAILY_NOTE", "PLAYER_INFO", "PLAYER_ABYSS_INFO", "GCG_INFO", "GCG_DECK")
}
PUBLIC_BBS_READ_ROUTES = {
    "BBS_DETAIL": BBS_URL + "/post/api/getPostFull",
    "BBS_COLLECTION": BBS_URL + "/post/wapi/getPostFullInCollection",
}
SIGNED_RECORDS = (endpoint_schema.POETRY_ABYSS, endpoint_schema.SEASON_POST)
SIGNED_RECORD_URLS = {url for endpoint in SIGNED_RECORDS for url in (endpoint.cn, endpoint.os)}
APP_RECORD_OS = RECORD_BASE_OS + "/game_record/app/genshin/api/role_combat"
SIGNED_RECORD_URLS.add(APP_RECORD_OS)
READ_ROUTES = {
    url: (game, is_os)
    for game, endpoints in (
        ("gs", (*ENDPOINTS.values(), *SIGNED_RECORDS)),
        (
            "sr",
            [
                _record_endpoint("", "hkrpg", p)
                for p in ("note", "index", "avatar/info")
            ],
        ),
    )
    for endpoint in endpoints
    for is_os, url in ((False, endpoint.cn), (True, endpoint.os))
}
READ_ROUTES[APP_RECORD_OS] = ("gs", True)
ROLE_MODULES = {"gs": "sayugs", "sr": "sayusr"}


@dataclass(repr=False)
class Account:
    uid: str
    cookie: str
    # Only the host supplying the authenticated session can authorize its headers.
    # The callback receives the exact method, URL, query, body and signature mode.
    authorize: Callable | None = None
    stoken: str | None = None
    device_id: str | None = None
    fp: str | None = None
    device_info: str | None = None


_current_account = ContextVar("mys_account", default=None)


@dataclass
class _Grant:
    owner: plugin_bindings.Owner
    game: str
    account: Account
    active: bool = True
    cache: dict = field(default_factory=dict)
    task: object = field(default_factory=asyncio.current_task)


def _owns_task(owner):
    try:
        return owner.task is not None and owner.task is asyncio.current_task()
    except RuntimeError:
        return False


def _can_read_records(owner):
    if _owns_task(owner):
        return True
    from player_http import has_role_read_lease

    return has_role_read_lease()


def _require_root_operation():
    from player_http import MissingPlayerAuthority

    owner = plugin_bindings._current.get()
    if owner is None or not owner.active or not _owns_task(owner):
        raise MissingPlayerAuthority()


@contextmanager
def _lease(owner, game, account):
    value = _Grant(owner, game, account)
    token = _current_account.set(value)
    try:
        yield
    finally:
        value.active = False
        value.cache.clear()
        _current_account.reset(token)


@contextmanager
def account_scope(game, account):
    """Supply a trusted session for this one private owner invocation."""
    owner = plugin_bindings._current.get()
    if not owner or not owner.active or not owner.writable or not _owns_task(owner):
        raise PermissionError("a writable owner scope is required to supply an account")
    with _lease(owner, game, account):
        yield


def _account(uid, game):
    current = _current_account.get()
    owner = plugin_bindings._current.get()
    if (
        not current
        or not owner
        or not owner.active
        or not (owner.writable or owner.account_records)
        or not _owns_task(current)
        or not _can_read_records(owner)
        or not current.active
        or current.owner is not owner
        or current.game != (game or "gs")
        or current.account.uid != uid
    ):
        return None
    return current.account


def _owner_models():
    owner = plugin_bindings._current.get()
    if owner and owner.active and owner.account_records and _can_read_records(owner):
        return sys.modules["gsuid_core.utils.database.models"]
    return None


def _require_role(uid):
    if type(uid) is not int and (not isinstance(uid, str) or not uid.strip()):
        raise ValueError("account queries require a role ID")


async def _account_reader(api, uid, game_name):
    canonical = await api.get_uid(uid, game_name)
    models = _owner_models()
    if models is None:
        return canonical, GsUser
    # A plugin may override the resolver. SQL NULL must not select an unset role column.
    _require_role(canonical)
    return canonical, models.GsUser


class GsUser:
    @classmethod
    async def get_user_attr_by_uid(cls, uid, attr, game_name=None):
        account = _account(uid, game_name)
        if account and attr in ("cookie", "stoken", "device_id", "fp"):
            return getattr(account, attr)
        return None

    @classmethod
    async def get_user_cookie_by_uid(cls, uid, game_name=None):
        return await cls.get_user_attr_by_uid(uid, "cookie", game_name)

    @classmethod
    async def get_user_stoken_by_uid(cls, uid, game_name=None):
        return await cls.get_user_attr_by_uid(uid, "stoken", game_name)

    @classmethod
    async def get_random_cookie(
        cls, uid, cache_model=None, condition=None, game_name=None
    ):
        if condition:
            game = game_name or "gs"
            key = "region" if game == "gs" else f"{game}_region"
            if condition != {key: BaseMysApi().get_server_id(uid, game)}:
                return None
        return await cls.get_user_cookie_by_uid(uid, game_name)


@dataclass(frozen=True)
class _RandomSelection:
    first_id: int
    row_id: int
    cookie: str = field(repr=False)


@dataclass(frozen=True)
class _StoredSession:
    row_id: int
    field: str
    mode: str
    selection: _RandomSelection | None = None
    main_uid: str | None = None

    async def current_row(self, users, account, game):
        if self.main_uid is not None:
            from plugin_account_cookie import mapped_role_row

            return await mapped_role_row(users, account.uid, game, self)
        return await self.select_row(users, account.uid, game)

    async def select_row(self, users, uid, game):
        if self.selection is None:
            return await users.select_data_by_uid(uid, game)
        from plugin_account_cookie import replacement_row

        return await replacement_row(
            users, uid, game, self.selection.first_id, self.selection.cookie,
            self.selection.row_id, return_first=self.row_id == self.selection.first_id,
        )


class BaseMysApi(DeviceExchangeMethods):
    mysVersion = "2.102.1"
    RECOGNIZE_SERVER = SERVER
    _HEADER = {
        "x-rpc-app_version": mysVersion,
        "X-Requested-With": "com.mihoyo.hyperion",
        "User-Agent": f"Mozilla/5.0 (Linux; Android 13; PHK110 Build/SKQ1.221119.001; wv) AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/126.0.6478.133 Mobile Safari/537.36 miHoYoBBS/{mysVersion}",
        "x-rpc-client_type": "5",
        "Referer": "https://webstatic.mihoyo.com/",
        "Origin": "https://webstatic.mihoyo.com/",
    }
    _HEADER_OS = {
        "x-rpc-app_version": "1.5.0",
        "x-rpc-client_type": "5",
        "x-rpc-language": "zh-cn",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/111.0.5563.116 Safari/537.36",
    }

    def check_os(self, uid, game_name="gs"):
        if game_name in ("gs", "sr"):
            return int(str(uid)[0]) >= 6
        return game_name == "zzz" and len(str(uid)) >= 10

    def get_server_id(self, uid, game_name="gs"):
        if game_name in (None, "gs"):
            return self.RECOGNIZE_SERVER.get(str(uid)[0], "cn_gf01")
        if game_name == "sr":
            return SR_SERVER.get(str(uid)[0], "prod_gf_cn")
        if game_name == "zzz" and len(uid) >= 10:
            return ZZZ_SERVER.get(uid[:2], "prod_gf_jp")
        return "prod_gf_cn"

    def get_device_id(self):
        return str(uuid.uuid4())

    def get_seed(self):
        return self.get_device_id(), str(int(time.time() * 1000))

    # Local formatting helpers only. Neither device enrollment nor a resource
    # request accepts these values in place of issuer confirmation.
    def generate_random_fp(self, length=13):
        return "".join(random.choices(string.hexdigits[:16], k=length))

    def generate_seed(self, length):
        return "".join(random.choices(string.hexdigits[:16], k=length))

    def generate_ID(self, length=64):
        return "".join(random.choices(string.digits + string.ascii_uppercase, k=length))

    def generate_model_name(self):
        return self.generate_ID(6)

    @staticmethod
    def get_overseas_device_id(account_id):
        return str(uuid.uuid3(uuid.NAMESPACE_URL, str(account_id)))

    @classmethod
    def get_overseas_device_fp(cls, account_id):
        device_id = cls.get_overseas_device_id(account_id)
        return hashlib.md5(device_id.encode(), usedforsecurity=False).hexdigest()[:13]

    async def get_uid(self, uid, game_name=None):
        models = _owner_models()
        if models is not None:
            # Unset alias columns are SQL NULL; looking up None could select
            # an arbitrary role instead of proving the caller named a role.
            _require_role(uid)
            return await models.GsUID.get_main_uid(uid, game_name)
        return uid

    async def get_ck(self, uid, mode="RANDOM", game_name=None):
        uid, users = await _account_reader(self, uid, game_name)
        if mode != "RANDOM":
            return await users.get_user_cookie_by_uid(uid, game_name=game_name)
        condition = None
        if game_name in ("gs", "sr") or (game_name == "zzz" and len(uid) >= 10):
            column = "region" if game_name == "gs" else f"{game_name}_region"
            condition = {column: self.get_server_id(uid, game_name)}
        return await users.get_random_cookie(uid, condition=condition, game_name=game_name)

    async def get_stoken(self, uid, game_name=None):
        uid, users = await _account_reader(self, uid, game_name)
        return await users.get_user_stoken_by_uid(uid, game_name)

    async def get_user_fp(self, uid, game_name=None):
        uid, users = await _account_reader(self, uid, game_name)
        if users is GsUser:
            return await users.get_user_attr_by_uid(uid, "fp", game_name)
        row = await users.select_data_by_uid(uid, game_name)
        if row is not None and row.fp is not None:
            return row.fp
        from plugin_account_intake import initialize_role_fingerprint, initialize_user_fingerprint

        _require_root_operation()
        if row is None or (row.cookie in (None, "") and row.stoken is None):
            return await initialize_role_fingerprint(self, users, row, uid, game_name)
        return await initialize_user_fingerprint(users, row, uid, game_name)

    async def get_user_device_id(self, uid, game_name=None):
        canonical, users = await _account_reader(self, uid, game_name)
        if users is not GsUser:
            row = await users.select_data_by_uid(canonical, game_name)
            if row is None:
                # Native returns a fresh UUID even when its UPDATE matched zero
                # rows. This identifier does not enroll a role or authorize GET.
                return self.get_device_id()
            if row.device_id is not None:
                return row.device_id
            from plugin_account_devices import initialize_device

            _require_root_operation()
            return await initialize_device(
                users, canonical, game_name, self.get_device_id()
            )
        return await GsUser.get_user_attr_by_uid(canonical, "device_id", game_name)

    async def simple_mys_req(
        self, endpoint, uid, params=None, header=None, cookie=None, game_name=None
    ):
        server = self.get_server_id(uid, game_name)
        params = params or {
            "role_id": uid,
            "server": server,
        }
        return await self.endpoint_request(
            endpoint,
            uid,
            method="GET",
            params=params,
            header=header or None,
            cookie=cookie,
            cookie_mode="RANDOM",
            game_name=game_name,
        )

    async def endpoint_request(
        self,
        endpoint,
        uid,
        *,
        method="GET",
        params=None,
        data=None,
        header=None,
        cookie=None,
        cookie_mode="OWNER",
        cookie_type="cookie",
        game_name="gs",
        ds_mode="auto",
        ds_q=None,
        ds_body=None,
    ):
        game = game_name or "gs"
        account = _account(uid, game)
        stored = None
        if (
            cookie_type not in ("cookie", "stoken")
            or cookie_mode not in ("RANDOM", "OWNER")
            or ds_mode not in ("none", "web", "auto")
        ):
            return -51
        if account is None:
            models = _owner_models()
            if models is None:
                return -51
            canonical = await self.get_uid(uid, game)
            _require_role(canonical)
            main_uid = None
            if canonical != uid:
                from player_http import has_player_lease, has_role_read_lease
                from player_sources import digits

                # GsUID chooses the credential, never the target of the grant.
                # Only the host's signed role or session channel may read it.
                if (
                    game not in ROLE_MODULES or not digits(uid) or not digits(canonical)
                    or (cookie_type, ds_mode) not in (("cookie", "auto"), ("stoken", "web"))
                    or not (has_role_read_lease() if cookie_type == "cookie" else has_player_lease())
                    or self.check_os(canonical, game) != self.check_os(uid, game)
                ):
                    raise NotImplementedError("mapped role requires a verified same-territory read")
                main_uid = canonical
            if method != "GET" or data is not None or cookie_type != "cookie" or ds_mode != "auto":
                _require_root_operation()
            row = await models.GsUser.select_data_by_uid(canonical, game)
            if row is None:
                return -51
            selection = None
            effective_mode = cookie_mode
            if cookie_mode == "RANDOM" and row.status:
                if cookie_type != "cookie" or game not in ("gs", "sr"):
                    return -51
                from plugin_account_cookie import replacement_row

                selected = cookie if cookie is not None else await self.get_ck(uid, "RANDOM", game)
                if type(selected) is not str or not selected:
                    return -51
                eligible = await replacement_row(models.GsUser, canonical, game, row.id, selected)
                if eligible is None:
                    return -51
                selection = _RandomSelection(row.id, eligible.id, selected)
                # Native merges an explicit owner Cookie after selecting a default.
                # Only the protected host read can authorize the resulting request.
                if (cookie is None and ds_mode == "auto" and ds_q is None and ds_body is None
                        and header and header.get("Cookie") == row.cookie
                        and type(header.get("DS")) is _IssuerProofIntent and header["DS"].current()):
                    effective_mode = "OWNER"
                else:
                    row = eligible
            account = Account(
                uid,
                row.cookie,
                stoken=row.stoken,
                device_id=row.device_id,
                fp=row.fp,
                device_info=row.device_info,
            )
            stored = _StoredSession(row.id, cookie_type, effective_mode, selection, main_uid)
        credential = account.stoken if cookie_type == "stoken" else account.cookie
        if not credential or (cookie is not None and cookie != credential):
            return -51
        url = endpoint.get(self.check_os(uid, game))
        if stored and cookie_type == "stoken" and ds_mode == "web":
            if method != "GET" or data is not None or self.check_os(uid, game):
                raise NotImplementedError("unsupported session request")
            application = {**self._HEADER, "Cookie": credential, **(header or {})}
            if "DS" in application or application["Cookie"] != credential:
                raise NotImplementedError("unverified session material")
            application["DS"] = _web_proof_intent(True)
            return await self._read_stored_session(
                url, application, game, application["DS"], params, selection=(stored, account)
            )
        owner = plugin_bindings._current.get()
        with _lease(owner, game, account):
            return await self._send_owner(
                account,
                game,
                method,
                url,
                header,
                params,
                data,
                credential,
                ds_mode,
                ds_q,
                ds_body,
                stored=stored,
                credential_field=cookie_type,
            )

    def _matches_role_region(self, uid, is_os, game_name):
        if (
            type(uid) not in (str, int)
            or not str(uid).isascii()
            or not str(uid).isdigit()
        ):
            return False
        if not _account(uid, game_name) and _owner_models() is None:
            return False
        return is_os == self.check_os(uid, game_name or "gs")

    async def simple_mys_req_by_region(
        self, endpoint, is_os, params=None, header=None, cookie=None, game_name=None
    ):
        url = endpoint.get(is_os)
        if url == endpoint_schema.MIHOYO_BBS_PLAYER_INFO.get(is_os):
            from player_http import MissingPlayerAuthority

            # An omitted game selects the native game-device lookup. The
            # account-scoped grant only covers the explicitly account-level read.
            if game_name != "account" or type(params) is not dict or set(params) != {"uid"}:
                raise MissingPlayerAuthority()
            if set(header or ()) - {"Cookie"}:
                raise MissingPlayerAuthority()
            credential = cookie if cookie is not None else (header or {}).get("Cookie")
            raw = await _role_card_response(url, params, credential)
            return -51 if raw is None else _decode_response(raw, complete_json=True)
        uid = (params or {}).get("role_id") or (params or {}).get("uid")
        if not self._matches_role_region(uid, is_os, game_name):
            return -51
        credential = cookie if cookie is not None else (header or {}).get("Cookie")
        if not credential:
            return -51
        headers = dict(header or {})
        if cookie is not None:
            # An explicit cookie takes precedence over the header. The
            # endpoint still compares it with the current owner's session.
            headers.pop("Cookie", None)
        return await self.endpoint_request(
            endpoint,
            uid,
            params=params,
            header=headers,
            cookie=credential,
            game_name=game_name,
        )

    async def _mys_req_get(self, endpoint, is_os, params, header=None, game_name=None):
        uid = params.get("role_id") or params.get("uid")
        if not self._matches_role_region(uid, is_os, game_name):
            return -51
        cookie = (header or {}).get("Cookie")
        if cookie is None and "uid" not in params:
            # Native does not look up a cookie for role_id-only input.
            return -51
        return await self.endpoint_request(
            endpoint,
            uid,
            params=params,
            header=header,
            cookie=cookie,
            cookie_mode="RANDOM" if cookie is None else "OWNER",
            game_name=game_name,
            ds_mode="none",
        )

    async def _mys_request(
        self,
        url,
        method="GET",
        header=None,
        params=None,
        data=None,
        use_proxy=False,
        base_url=None,
        game_name=None,
        time_out=300,
    ):
        uid = (params or {}).get("role_id") or (params or {}).get("uid")
        account = _account(uid, game_name)
        proof = (header or {}).get("DS")
        from player_sources import (
            ACTIVITY_READS, DIRECT_ROLE_GETS, FIXED_GETS, ORDERED_GETS, resolve_route, role_parameters,
        )

        game = game_name or "gs"
        module = ROLE_MODULES.get(game)
        target = (base_url or "") + url
        if method == "POST" and isinstance(data, dict) and "uid" in data:
            from plugin_sign import is_sign_target, post_sign

            if is_sign_target(target, game):
                return await post_sign(self, game, target, header, data)
        if target in {
            endpoint_schema.CREATE_QRCODE.get(), endpoint_schema.CHECK_QRCODE.get(),
            endpoint_schema.CREATE_QRCODE_HYP.get(), endpoint_schema.CHECK_QRCODE_HYP.get(),
            endpoint_schema.VERIFICATION.get(), endpoint_schema.BBS_VERIFICATION.get(),
            endpoint_schema.VERIFY.get(), endpoint_schema.BBS_VERIFY.get(),
        }:
            from port_errors import Unsupported

            raise Unsupported("interactive account requests require a host login transport")
        route = resolve_route(module, target, unsigned=True)
        if route and route[0] in ORDERED_GETS:
            role = params.get(role_parameters(route[0])[0]) if type(params) is dict else None
            if (
                ORDERED_GETS[route[0]].signed or type(role) is not str
                or not role.isascii() or not role.isdigit()
                or method != "GET" or data is not None or use_proxy or time_out != 300
            ):
                raise NotImplementedError("expected an ordered cookie GET")
            return await self.endpoint_request(
                ApiEndpoint(target, target), role, params=params, header=header,
                game_name=game, ds_mode="none",
            )
        if route and route[0] in FIXED_GETS:
            role = data.get(role_parameters(route[0])[0]) if type(data) is dict else None
            if (
                type(role) is not str or not role.isascii() or not role.isdigit()
                or method != "GET" or params is not None or use_proxy or time_out != 300
                or type(header) is not dict or not header.get("Cookie")
                or header != {**self._HEADER, "Cookie": header["Cookie"]}
            ):
                raise NotImplementedError("invalid fixed GET application or target")
            return await self.endpoint_request(
                ApiEndpoint(target, target), role, data=data, header=header,
                cookie=header["Cookie"], game_name=game, ds_mode="none",
            )
        if route and (module, route[0]) in DIRECT_ROLE_GETS:
            resource = route[0]
            profile = ACTIVITY_READS.get(resource)
            if (
                method != "GET" or data is not None or type(params) is not dict
                or not header or not header.get("Cookie") or time_out != 300
            ):
                raise NotImplementedError("invalid authorized role request")
            uid_key, region_key = role_parameters(resource)
            if profile and not profile.forward_role:
                scope = _comparison_role.get()
                if (
                    scope is None or scope[1] != game or scope[2] is not asyncio.current_task()
                    or uid_key in params or region_key in params
                ):
                    raise NotImplementedError("fixed read requires a role for comparison")
                role = scope[0]
                # These two values are routed only to Core's role verifier.
                params = {**params, uid_key: role, region_key: self.get_server_id(role, game)}
            else:
                role = params.get(uid_key)
            if (
                type(role) is not str or not role.isascii() or not role.isdigit()
                or use_proxy is not (profile is None and self.check_os(role, game))
            ):
                raise NotImplementedError("invalid role or transport")
            return await self.endpoint_request(
                ApiEndpoint(target, target), role, params=params, header=header,
                cookie=header["Cookie"], game_name=game,
            )
        if type(proof) is _WebProofIntent or type(proof) is _IssuerProofIntent and proof.query == "":
            if method != "GET" or data is not None or use_proxy:
                raise NotImplementedError("session proof requires an approved GET")
            return await self._read_stored_session(
                (base_url or "") + url, header, game_name or "gs", proof, params
            )
        if not account and type(proof) is _IssuerProofIntent:
            from player_sources import APPLICATION_RECORDS, DOMESTIC_RECORDS, ROLE_JSON
            overseas = self.check_os(uid, game) if uid else False
            application_get = (
                overseas and route is not None and (module, route[0]) in APPLICATION_RECORDS
                and route[0] not in ROLE_JSON and proof.query is None
            )
            domestic_get = (
                not overseas and route is not None
                and (module, route[0]) in DOMESTIC_RECORDS and route[0] not in ROLE_JSON
            )
            if (
                not proof.current() or not uid or method != "GET" or data is not None
                or use_proxy is not application_get or not header.get("Cookie")
                or (not application_get and not domestic_get and READ_ROUTES.get(target) != (game, overseas))
                or (not application_get and proof.query != "&".join(f"{key}={value}" for key, value in params.items()))
            ):
                raise NotImplementedError("player proof requires a matching authorized GET")
            return await self.endpoint_request(
                ApiEndpoint(target, target), uid, params=params, header=header,
                cookie=header["Cookie"], game_name=game,
            )
        if not account:
            return -51
        credential = (header or {}).get("Cookie")
        if not credential or credential not in (account.cookie, account.stoken):
            return -51
        return await self._send_owner(
            account,
            game_name or "gs",
            method,
            (base_url or "") + url,
            header,
            params,
            data,
            credential,
            "none",
            None,
            None,
            time_out,
        )

    async def _read_stored_session(self, url, header, game, proof, params, *, selection=None):
        """Session requests still require one exact, enrolled owner role."""
        from player_http import MissingPlayerAuthority, read_account
        from player_sources import resolve_route, role_arguments, WEB_SESSION_ARGUMENTS

        models = _owner_models()
        route = resolve_route(ROLE_MODULES.get(game), url)
        application = dict(header)
        credential = application.pop("Cookie", None)
        if (
            models is None or not proof.current() or not route or route[1][3] != "session"
            or application.pop("DS", None) is not proof
            or type(credential) is not str or not credential
            or not all(type(k) is str and type(v) is str for k, v in application.items())
            or len({k.lower() for k in application}) != len(application)
        ):
            raise MissingPlayerAuthority()
        web = route[0] in WEB_SESSION_ARGUMENTS
        params = {} if params is None else params
        if web != (type(proof) is _WebProofIntent):
            raise MissingPlayerAuthority()
        try:
            role_arguments(route[0], params)
        except ValueError:
            raise MissingPlayerAuthority() from None
        users = models.GsUser
        column = users.get_gameid_name(game)
        territory = "region" if game == "gs" else game + "_region"

        async def selected():
            rows = await users.select_rows(stoken=credential)
            if not rows or len(rows) != 1:
                raise MissingPlayerAuthority()
            row = rows[0]
            if selection is not None:
                stored, account = selection
                # The widget has no role parameter. Authorize the session
                # holder and revalidate the typed caller's role selection.
                holder = stored.main_uid or account.uid
                if row.id != stored.row_id or getattr(row, column) != holder:
                    raise MissingPlayerAuthority()
                if stored.main_uid is not None:
                    current = await stored.current_row(users, account, game)
                    if (
                        current is None or current.id != row.id or current.mys_id != row.mys_id
                        or current.stoken != credential or getattr(current, column) != holder
                        or getattr(current, territory) != getattr(row, territory)
                        or getattr(row, territory) != self.get_server_id(holder, game)
                    ):
                        raise MissingPlayerAuthority()
            return (row.id, row.mys_id, getattr(row, column), getattr(row, territory),
                    row.device_id, row.fp, row.device_info)

        original = await selected()
        _, account_id, role, region, device_id, fp, _ = original
        if not proof.current():
            raise MissingPlayerAuthority()
        if not web and (not device_id or not fp or application.get("x-rpc-device_id") != device_id
                        or application.get("x-rpc-device_fp") != fp):
            raise MissingPlayerAuthority()
        encoded = json.dumps(
            ["ds", sorted((k.lower(), v) for k, v in application.items())],
            ensure_ascii=True, separators=(",", ":"),
        ).encode("ascii")
        # Role and region are verified against the grant, never added to the URL.
        raw = await read_account(
            url, {"role_id": role, "server": region, **params}, account_id, credential,
            application_sha256=hashlib.sha256(encoded).hexdigest(),
        )
        if await selected() != original or not proof.current():
            raise MissingPlayerAuthority()
        return _decode_response(raw, complete_json=True)

    async def _stored_device(self, stored, account, game, credential, *, initialize):
        models = _owner_models()
        if models is None:
            return None
        row = await stored.current_row(models.GsUser, account, game)
        expected = {
            "id": stored.row_id,
            stored.field: credential,
            "fp": account.fp,
            "device_info": account.device_info,
        }
        if row is None or any(getattr(row, k) != v for k, v in expected.items()):
            return None
        if stored.mode == "RANDOM":
            if row.status:
                return None
            expected["status"] = row.status
        if row.fp is None:
            raise NotImplementedError("account device fingerprint issuer unavailable")
        if row.device_id is not None:
            return row.device_id
        if not initialize:
            return None
        from plugin_account_devices import initialize_device

        return await initialize_device(
            models.GsUser, account.uid, game, self.get_device_id(), expected=expected
        )

    def _device_user_agent(self, device_info, current=""):
        if isinstance(current, str) and current.startswith(("okhttp/", "HYPContainer/")):
            return current
        _, model, version, build = self._parse_device_info(device_info)
        return (
            f"Mozilla/5.0 (Linux; Android {version}; {model} Build/{build}; wv) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 "
            f"Chrome/126.0.6478.133 Mobile Safari/537.36 miHoYoBBS/{self.mysVersion}"
        )

    async def _read_stored_role(self, account, game, url, params, header, stored, authorized, *, unsigned=False):
        from player_http import read_account
        from player_sources import (
            ACTIVITY_READS, FIXED_GETS, LEDGER_ROUTES, ORDERED_GETS, OVERSEAS_ENROLLED_RECORDS, REQUEST_ID_READS,
            resolve_route, role_parameters,
        )
        from port_errors import Unsupported

        is_os = self.check_os(account.uid, game)
        module = ROLE_MODULES.get(game)
        territory = "os" if is_os else "cn"
        route = resolve_route(module, url, unsigned=unsigned)
        if route is None or route[1][3] != "role" or route[1][2] not in (territory, "both"):
            raise NotImplementedError("account request authorization unavailable")
        enrolled_record = route[0] in OVERSEAS_ENROLLED_RECORDS.get(module, {})
        region = self.get_server_id(account.uid, game)
        uid_key, region_key = role_parameters(route[0])
        if params.get(uid_key) != account.uid or params.get(region_key) != region:
            return -51
        users = _owner_models().GsUser
        uid_field, region_field = ("uid", "region") if game == "gs" else ("sr_uid", "sr_region")
        credential_uid = stored.main_uid or account.uid
        credential_region = self.get_server_id(credential_uid, game)

        def matches(row):
            return (
                row is not None and row.id == stored.row_id and row.cookie == account.cookie
                and getattr(row, uid_field) == credential_uid
                and getattr(row, region_field) == credential_region
                and (stored.mode != "RANDOM" or not row.status)
            )

        row = await stored.current_row(users, account, game)
        if not matches(row) or not row.mys_id:
            return -51
        application_sha256 = None
        application = None
        request_id = REQUEST_ID_READS.get(route[0])
        activity = ACTIVITY_READS.get(route[0])
        fixed = FIXED_GETS.get(route[0])
        ordered = ORDERED_GETS.get(route[0])
        bundle = account.cookie
        if activity:
            if type(header) is not dict or header.get("Cookie") != row.cookie:
                raise Unsupported("activity cookie differs from selected role")
            if is_os:
                proof = header.get("DS")
                if type(proof) is not _IssuerProofIntent or proof.query is not None or not proof.current():
                    raise Unsupported("activity proof must belong to the current owner")
            elif header != {
                "Cookie": row.cookie, "x-rpc-signgame": activity.application,
                "Origin": "https://act.mihoyo.com", "Referer": "https://act.mihoyo.com/",
                "X-Requested-With": "com.mihoyo.hyperion", "User-Agent": self._HEADER["User-Agent"],
            }:
                raise Unsupported("invalid activity application")
        if ordered:
            from plugin_role_cookie import ordered_application

            bundle, application = ordered_application(ordered, params, header, row.cookie, self._HEADER)
        elif (module, route[0]) in LEDGER_ROUTES:
            application = dict(header or {})
            proof = application.pop("DS", None)
            expected = _IssuerProofIntent if is_os else _WebProofIntent
            if (
                type(proof) is not expected or proof.query is not None or not proof.current()
                or application.pop("Cookie", None) != row.cookie
                or any(type(k) is not str or k.lower() in ("cookie", "ds") for k in application)
            ):
                raise Unsupported("ledger proof differs from the enrolled role")
            if request_id:
                if type(application.pop(request_id, None)) is not _RequestIdentifier:
                    raise Unsupported("expected a host-issued request identifier")
            elif row.device_info is not None and stored.main_uid is None:
                application["User-Agent"] = self._device_user_agent(row.device_info, application.get("User-Agent"))
        elif activity and not activity.requires_device:
            application = {key: value for key, value in header.items() if key != "Cookie"}
        elif not is_os or fixed:
            # Native endpoint_request merges the caller's application profile
            # into the defaults, then fills device metadata from the role row.
            # The host supplies the credential and proof for the verified read.
            defaults = self._HEADER_OS if is_os and not unsigned else self._HEADER
            application = dict(header) if activity else {**defaults, **(header or {})}
            if "Cookie" in application and application.pop("Cookie") != row.cookie:
                raise Unsupported("role cookie differs from the selected session")
            if "DS" in application:
                proof = application.pop("DS")
                if (type(proof) is not _IssuerProofIntent or not proof.current()
                        or proof.query != "&".join(f"{k}={v}" for k, v in params.items())):
                    raise Unsupported("role arguments differ from the requested proof")
            if any(
                type(key) is not str or key.lower() in ("ds", "cookie")
                for key in application
            ):
                raise Unsupported("unsupported domestic application profile")
            if "x-rpc-device_id" not in application or "x-rpc-device_fp" not in application:
                if row.fp is None:
                    from player_http import read_target
                    from plugin_account_intake import initialize_user_fingerprint

                    # Like the native low-level request, initialize only when
                    # filling device headers. Validate the read before consuming
                    # a separate, profile-bound issuer grant.
                    read_target(url, params, row.mys_id, account.cookie, unsigned=unsigned)
                    _require_root_operation()
                    if stored.selection is not None or not authorized():
                        raise Unsupported("device initialization requires the selected owner")
                    async with asyncio.timeout(5):
                        fingerprint = await initialize_user_fingerprint(
                            users, row, credential_uid, game
                        )
                    current = await stored.current_row(users, account, game)
                    if (
                        not authorized() or not matches(current)
                        or current.fp != fingerprint
                        or any(getattr(current, key) != getattr(row, key)
                               for key in ("mys_id", "stoken", "device_id", "device_info"))
                    ):
                        raise Unsupported("role or device changed during initialization")
                    row = current
                application["x-rpc-device_id"] = row.device_id
                application["x-rpc-device_fp"] = row.fp
            if row.device_info is not None:
                application["User-Agent"] = self._device_user_agent(row.device_info, application.get("User-Agent"))
        elif header:
            proof = header.get("DS")
            if (type(proof) is not _IssuerProofIntent
                    or not proof.current() or header.get("Cookie") != row.cookie):
                raise Unsupported("the player source cannot deliver caller-supplied headers")
            application = {
                name: value for name, value in header.items() if name not in ("DS", "Cookie")
            }
            if proof.query is not None:
                if proof.query != "&".join(f"{key}={value}" for key, value in params.items()):
                    raise Unsupported("role arguments differ from the requested proof")
            if proof.query is not None or "role_id" in params:
                application.setdefault("x-rpc-device_id", row.device_id)
                application.setdefault("x-rpc-device_fp", row.fp)
        if application is not None:
            if not ordered and not request_id and (not activity or activity.requires_device) and (
                not row.device_id or not row.fp or application.get("x-rpc-device_id") != row.device_id
                or application.get("x-rpc-device_fp") != row.fp
            ):
                raise Unsupported("the player source requires the enrolled device")
            if (not all(type(k) is str and type(v) is str for k, v in application.items())
                    or len({key.lower() for key in application}) != len(application)):
                raise Unsupported("invalid application headers")
            # Only compare the request with the host's independently authorized
            # header profile. No caller-supplied headers go onto the wire.
            comparison = ["ds", sorted((k.lower(), v) for k, v in application.items())]
            if ordered:
                comparison.append(ordered.projection())
            if activity and not (activity.forward_role and activity.forward_proof):
                comparison.append(["role-get-v1", activity.forward_role, activity.forward_proof])
            if fixed:
                if not fixed.forward_proof:
                    comparison.append(["role-get-v1", True, False])
                comparison.append(["fixed-role-get-v1", fixed.flags])
            if request_id:
                comparison.append(["request-id-v1", request_id.lower()])
            encoded = json.dumps(comparison, ensure_ascii=True, separators=(",", ":")).encode("ascii")
            application_sha256 = hashlib.sha256(encoded).hexdigest()
        if enrolled_record and (
            row.device_info or row.device_id != self.get_overseas_device_id(row.mys_id)
            or row.fp != self.get_overseas_device_fp(row.mys_id)
        ):
            raise Unsupported("role record requires the enrolled overseas device profile")
        context = {} if application_sha256 is None else {"application_sha256": application_sha256}
        if fixed:
            context["unsigned"] = unsigned
        raw = await read_account(url, params, row.mys_id, bundle, **context)
        after = await stored.current_row(users, account, game)
        if not authorized() or not matches(after) or after.mys_id != row.mys_id:
            if stored.main_uid is not None:
                raise Unsupported("role mapping or account changed during read")
            return -51
        if (enrolled_record or application_sha256 is not None) and (
            after.device_info != row.device_info or after.device_id != row.device_id or after.fp != row.fp
        ):
            return -51
        return _decode_response(raw, complete_json=True)

    async def _send_owner(
        self,
        account,
        game,
        method,
        url,
        header,
        params,
        data,
        credential,
        ds_mode,
        ds_q,
        ds_body,
        timeout=300,
        *,
        stored=None,
        credential_field=None,
    ):
        requested_uid = account.uid
        field = credential_field or (
            "cookie" if credential == account.cookie else "stoken"
        )
        issuer = account.authorize

        def authorized():
            return (
                account is _account(requested_uid, game)
                and credential == getattr(account, field)
                and account.authorize is issuer
            )

        if not credential or not authorized():
            return -51
        if stored is not None:
            from player_http import has_player_lease, has_role_read_lease
            from player_sources import (
                APPLICATION_RECORDS, CALCULATOR_SOURCES, DIRECT_ROLE_GETS, DOMESTIC_RECORDS,
                FIXED_GETS, ORDERED_GETS, ROLE_JSON, resolve_route,
            )

            module = ROLE_MODULES.get(game)
            route = resolve_route(module, url, unsigned=ds_mode == "none")
            fixed = FIXED_GETS.get(route[0]) if route else None
            ordered = ORDERED_GETS.get(route[0]) if route else None
            json_read = route is not None and route[0] in ROLE_JSON
            application_read = route is not None and (
                (module, route[0]) in APPLICATION_RECORDS or (module, route[0]) in DIRECT_ROLE_GETS
            )
            domestic = route is not None and (module, route[0]) in DOMESTIC_RECORDS
            calculator = route is not None and route[0] in CALCULATOR_SOURCES
            if json_read or application_read or domestic or calculator:
                permitted = has_player_lease() if json_read else has_role_read_lease()
                unsigned = (fixed is not None and not fixed.forward_proof) or (
                    ordered is not None and not ordered.signed
                )
                if not permitted or stored.field != "cookie" or ds_mode != ("none" if unsigned else "auto"):
                    raise NotImplementedError("verified role read required")
                if json_read:
                    if (
                        method != ("GET" if fixed else "POST") or params or type(data) is not dict
                        or (not unsigned and header)
                        or (unsigned and (
                            header != {**self._HEADER, "Cookie": credential}
                            or ds_q is not None or ds_body is not None
                        ))
                        or ds_q not in (None, "")
                        or (ds_body is not None and json.dumps(ds_body, sort_keys=True) != json.dumps(data, sort_keys=True))
                    ):
                        raise NotImplementedError("unsupported role JSON request")
                elif (
                    method != "GET" or data is not None or type(params) is not dict
                    or (application_read and not header) or ds_q is not None or ds_body is not None
                ):
                    raise NotImplementedError("unsupported application record request")
                return await self._read_stored_role(
                    account, game, url, data if json_read else params, header, stored, authorized,
                    unsigned=unsigned,
                )
        if method != "GET" or data or url not in READ_ROUTES:
            raise NotImplementedError("unsupported account record endpoint")
        if url in SIGNED_RECORD_URLS and ds_mode == "none":
            raise NotImplementedError("this game record requires an authorized signed read")
        if READ_ROUTES[url] != (game, self.check_os(account.uid, game)):
            return -51
        params = dict(params or {})
        owner_ids = [params[k] for k in ("uid", "role_id") if k in params]
        if not owner_ids or any(uid != account.uid for uid in owner_ids):
            return -51
        if "server" in params and params["server"] != self.get_server_id(
            account.uid, game
        ):
            return -51
        headers = dict(
            self._HEADER_OS if self.check_os(account.uid, game) else self._HEADER
        )
        if account.device_id is not None:
            headers["x-rpc-device_id"] = account.device_id
        if account.fp is not None:
            headers["x-rpc-device_fp"] = account.fp
        if account.device_info is not None:
            headers["User-Agent"] = self._device_user_agent(account.device_info)
        if ds_mode != "none" or (header and any(key.lower() == "ds" for key in header)):
            if not account.authorize:
                from player_http import has_role_read_lease

                if has_role_read_lease() and stored and stored.field == "cookie":
                    if ds_mode == "auto" and ds_q is None and ds_body is None:
                        return await self._read_stored_role(
                            account, game, url, params, header, stored, authorized
                        )
                raise NotImplementedError("account request authorization unavailable")
            supplied = account.authorize(
                method, url, params.copy(), data, ds_mode, ds_q, ds_body
            )
            if not supplied or not any(
                k.lower() == "ds" and v for k, v in supplied.items()
            ):
                return -51
            headers.update({k: v for k, v in supplied.items() if k.lower() != "cookie"})
        # A plugin may repeat the trusted identity, but cannot substitute it.
        accepted = {k.lower(): v for k, v in headers.items()}
        accepted["cookie"] = credential
        for key, value in (header or {}).items():
            if key.lower() in ("accept", "content-type"):
                headers[key] = value
            elif key.lower() not in accepted or accepted[key.lower()] != value:
                return -51
        headers["Cookie"] = credential
        params = {
            k: str(v).lower() if isinstance(v, bool) else v for k, v in params.items()
        }
        for _ in range(2):
            if not authorized():
                return -51
            if stored is not None:
                device = await self._stored_device(
                    stored, account, game, credential, initialize=True
                )
                if device is None or any(
                    k.lower() == "x-rpc-device_id" and v != device
                    for k, v in (header or {}).items()
                ):
                    return -51
                headers["x-rpc-device_id"] = device
            try:
                complete_json, raw = await _read_response(
                    url, headers, params, timeout, owner=True
                )
            except _ConnectionNotEstablished:
                message = "[mys_request] 请求连接错误..."
                fields = {}
            else:
                if not authorized():
                    return -51
                if stored is not None and device != await self._stored_device(
                    stored, account, game, credential, initialize=False
                ):
                    return -51
                if not complete_json:
                    raise ValueError("unconfirmed account API response")
                try:
                    return _decode_response(raw, complete_json=True)
                except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                    # A completed body failed local JSON parsing. Only disclose
                    # parser coordinates and reviewed constant diagnostics.
                    detail = "invalid JSON response"
                    if isinstance(exc, json.JSONDecodeError) and exc.msg in (
                        "Expecting value",
                        "Expecting property name enclosed in double quotes",
                        "Expecting ':' delimiter",
                        "Expecting ',' delimiter",
                        "Extra data",
                        "Unterminated string starting at",
                    ):
                        detail = f"{exc.msg}: line {exc.lineno} column {exc.colno} (char {exc.pos})"
                    message = (
                        "[mys_request] 请求错误, 请联系Bot主人检查控制台! 错误信息: {e}"
                    )
                    fields = {"e": detail}
            if not authorized():
                return -51
            from gsuid_core.bot import call_bot

            bot = call_bot()
            await bot.send(await bot.t(message, **fields))
        return -999


class _ConnectionNotEstablished(Exception):
    """The transport could not resolve or connect before sending the GET."""


def _known_unconnected(exc):
    import errno
    import socket

    # Only a concrete pre-connect OS cause is sufficient. A bare client error,
    # policy rejection, TLS failure or timeout gives us no retry authority.
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, (ConnectionRefusedError, socket.gaierror)) or (
            type(exc) is OSError
            and exc.errno in (errno.EHOSTUNREACH, errno.ENETUNREACH)
        ):
            return True
        if isinstance(exc, (PermissionError, TimeoutError)):
            break
        exc = exc.__cause__
    return False


async def _read_response(url, headers, params, timeout=300, *, owner=False):
    from httpx2 import AsyncClient, ConnectError, TransportError

    async with AsyncClient(
        follow_redirects=False, trust_env=False, timeout=timeout
    ) as client:
        received_headers = False
        try:
            async with client.stream(
                "GET", url, headers=headers, params=params
            ) as response:
                received_headers = True
                media = (
                    response.headers.get("Content-Type", "")
                    .partition(";")[0]
                    .strip()
                    .lower()
                )
                complete_json = (
                    response.status_code == 200
                    and "Content-Range" not in response.headers
                    and (
                        media == "application/json"
                        or (
                            media.startswith("application/") and media.endswith("+json")
                        )
                    )
                    and (response.encoding or "utf-8").lower() in ("utf-8", "utf8")
                )
                raw = bytearray()
                async for part in response.aiter_bytes(chunk_size=65536):
                    if len(raw) + len(part) > 8 * 1024 * 1024:
                        raise ValueError("account API response exceeds size limit")
                    raw.extend(part)
        except TransportError as exc:
            if not owner:
                raise
            if (
                isinstance(exc, ConnectError)
                and not received_headers
                and _known_unconnected(exc)
            ):
                raise _ConnectionNotEstablished from None
            raise type(exc)("account transport unavailable") from None
        except (PermissionError, TimeoutError) as exc:
            if not owner:
                raise
            raise type(exc)("account transport unavailable") from None
    return (complete_json, raw) if owner else raw


def _decode_response(raw, *, complete_json=False):
    if complete_json:
        # ClientResponse.json decodes using the media charset and returns None
        # for a completed empty body. Native logs the result before inspecting it.
        body = raw.strip()
        result = json.loads(body.decode("utf-8")) if body else None
    else:
        result = json.loads(raw)
    plugin_logger.logger.debug(None if result is None else "account API response")
    if "retcode" in result:
        code = result["retcode"]
    elif "code" in result:
        code = result["code"]
    else:
        return result
    return result if code == 0 else code


async def _role_card_response(url, params, cookie):
    from player_http import MissingPlayerAuthority, read_account

    if _owner_models() is None:
        raise MissingPlayerAuthority()
    if not cookie:
        return None
    return await read_account(url, params, params["uid"], cookie)


class PassMysApi(BaseMysApi):
    """Native account verification surface with no implicit external transport."""

    async def _upass(self, header, is_bbs=False):
        from gsuid_core.utils.plugins_config.gs_config import pass_config
        from port_errors import Unsupported

        if not pass_config.get_config("_pass_API").data:
            return ""
        raise Unsupported("external verification requires a host login transport")

    async def _pass(self, gt, ch, header):
        from gsuid_core.utils.plugins_config.gs_config import pass_config
        from port_errors import Unsupported

        if not pass_config.get_config("_pass_API").data:
            return None, ch
        raise Unsupported("external verification requires a host login transport")


class AccountMysApi(AccountExchangeMethods, PassMysApi):
    """Account operations provided to public MysApi subclasses."""

    async def get_authkey_by_cookie(self, uid: str, game_biz="hk4e_cn", server_id="", game_name="gs"):
        from plugin_role_history import authorize

        return await authorize(self, uid, game_biz, server_id, game_name)

    async def get_hk4e_token(self, uid: str):
        from plugin_role_cookie import exchange_role_cookie

        return await exchange_role_cookie(self, uid)


class BBSMysApi(AccountMysApi):
    _authorize_public_bbs = None

    async def get_regtime_data(self, uid: str):
        badge = await self.get_hk4e_token(uid)
        cookie = await self.get_ck(uid, "OWNER", "gs")
        params = {
            "game_biz": "hk4e_cn", "lang": "zh-cn",
            "badge_uid": uid, "badge_region": self.RECOGNIZE_SERVER.get(uid[0]),
        }
        data = await self.simple_mys_req(
            endpoint_schema.REG_TIME, uid, params,
            {"Cookie": f"{badge};{cookie}" if int(uid[0]) <= 5 else {}}, game_name="gs",
        )
        return data["data"] if isinstance(data, dict) else data

    async def get_draw_calendar(self, uid: str):
        return await self._draw_record(uid, endpoint_schema.CALENDAR, year=2023)

    async def _draw_record(self, uid, endpoint, **extra):
        region = self.RECOGNIZE_SERVER.get(uid[0])
        cookie = await self.get_ck(uid, "OWNER", "gs")
        if cookie is None:
            return -51
        badge = await self.get_hk4e_token(uid)
        params = {
            "lang": "zh-cn", "badge_uid": uid, "badge_region": region,
            "game_biz": "hk4e_cn", "activity_id": 20220301153521, **extra,
        }
        data = await self._mys_request(
            endpoint.get(), "GET", {"Cookie": f"{cookie};{badge}"}, params, game_name="gs"
        )
        return data["data"] if isinstance(data, dict) else data

    async def _public_bbs(self, name, params):
        if not self._authorize_public_bbs:
            raise NotImplementedError("public BBS web signature issuer unavailable")
        url = PUBLIC_BBS_READ_ROUTES[name]
        signature = self._authorize_public_bbs("GET", url, dict(params))
        if not isinstance(signature, str) or not signature:
            raise PermissionError("public BBS signature unavailable")
        return _decode_response(await _read_response(url, {"DS": signature}, params))

    async def get_bbs_post_detail(self, post_id):
        result = await self._public_bbs("BBS_DETAIL", {"post_id": post_id})
        return result["data"] if isinstance(result, dict) else result

    async def get_bbs_collection(self, collection_id, gids="2"):
        result = await self._public_bbs(
            "BBS_COLLECTION",
            {"collection_id": collection_id, "gids": gids, "order_type": 1},
        )
        if isinstance(result, dict):
            if "data" in result and "posts" in result["data"]:
                return result["data"]["posts"]
            return -500
        return result


class MysApi(BBSMysApi):
    async def get_gacha_log_by_authkey(self, uid: str, gacha_type="301", page=1, end_id="0"):
        from plugin_role_history import history

        return await history(self, uid, gacha_type, page, end_id)

    async def get_bs_index(self, uid: str):
        return await self._draw_record(uid, endpoint_schema.BS_INDEX)

    async def _read_role_card(self, mys_id, cookie, is_os):
        from gsuid_core.utils.api.mys.api import MIHOYO_BBS_PLAYER_INFO
        if not cookie:
            cookie = await self.get_ck(mys_id, "OWNER")
        return await _role_card_response(MIHOYO_BBS_PLAYER_INFO.get(is_os), {"uid": mys_id}, cookie)

    async def get_mihoyo_bbs_info(self, mys_id, cookie=None, is_os=False):
        from gsuid_core.utils.api.mys.api import MIHOYO_BBS_PLAYER_INFO

        if not cookie:
            cookie = await self.get_ck(mys_id, "OWNER")
        result = await self.simple_mys_req_by_region(
            MIHOYO_BBS_PLAYER_INFO, is_os, {"uid": mys_id}, cookie=cookie, game_name="account"
        )
        return result["data"]["list"] if isinstance(result, dict) else result

    async def _record(self, name, uid, *args, **kwargs):
        result = await self.simple_mys_req(
            ENDPOINTS[name], uid, *args, game_name="gs", **kwargs
        )
        return result["data"] if isinstance(result, dict) else result

    async def _cached_record(self, name, uid, ck, params=None):
        account = _account(uid, "gs")
        args = () if params is None else (params,)
        if not account or (ck is not None and ck != account.cookie):
            # Only this lease may use its cached result. Dispatch cache misses
            # through the plugin override; endpoint_request checks transport access.
            return await self._record(name, uid, *args, cookie=ck)
        cache = _current_account.get().cache
        key = (name, ck is not None, tuple((params or {}).items()))
        cached = cache.get(key)
        if cached and time.monotonic() < cached[0]:
            return cached[1]
        result = await self._record(name, uid, *args, cookie=ck)
        if result is not None:
            cache[key] = (time.monotonic() + 360, result)
        return result

    async def get_info(self, uid, ck=None):
        return await self._cached_record("PLAYER_INFO", uid, ck)

    async def get_spiral_abyss_info(self, uid, schedule_type="1", ck=None):
        return await self._cached_record(
            "PLAYER_ABYSS_INFO",
            uid,
            ck,
            {
                "role_id": uid,
                "schedule_type": schedule_type,
                "server": self.get_server_id(uid, "gs"),
            },
        )

    async def get_daily_data(self, uid):
        return await self._record("DAILY_NOTE", uid)

    async def get_gcg_info(self, uid):
        return await self._record("GCG_INFO", uid)

    async def get_gcg_deck(self, uid):
        return await self._record("GCG_DECK", uid)


_comparison_role = ContextVar("comparison_role", default=None)


@contextmanager
def _compare_role(uid, game):
    token = _comparison_role.set((uid, game, asyncio.current_task()))
    try:
        yield
    finally:
        _comparison_role.reset(token)


class _RequestIdentifier(str):
    """Per-request identifier intent. Core creates the actual value for the issuer."""


def random_hex(length):
    result = format(random.randint(0, 16**length), "X")
    if len(result) < length:
        result = "0" * (length - len(result)) + result
    return result


def random_text(num: int) -> str:
    return "".join(random.sample(string.ascii_lowercase + string.digits, num))


def md5(text):
    return hashlib.md5(text.encode()).hexdigest()


def install_mys(package):
    regions = package("gsuid_core.utils.database.utils")
    regions.SERVER, regions.SR_SERVER, regions.ZZZ_SERVER = (
        SERVER,
        SR_SERVER,
        ZZZ_SERVER,
    )
    prefix = "gsuid_core.utils.api.mys"
    api = package(prefix)
    # This directory contains the pinned type and endpoint declarations.
    # Genshin-bots/gsuid_core 96cd7353, GPL-3.0 (licenses/gsuid_core-COPYING.txt).
    api.__path__.append(str(Path(__file__).parent / "plugin_mys_schema"))
    models = import_module(prefix + ".models")
    api.models = models
    for name in (
        "AbyssData",
        "IndexData",
        "MihoyoRole",
        "MihoyoAvatar",
        "MihoyoWeapon",
        "DailyNoteData",
        "MihoyoReliquary",
        "MihoyoConstellation",
    ):
        setattr(api, name, getattr(models, name))
    api.__all__ = ["models", "request"]
    # Publishing an endpoint describes its URL. Request admission stays in
    # _send_owner and does not use this public namespace as an allowlist.
    endpoints = import_module(prefix + ".api")
    api.api = endpoints
    ENDPOINTS.update({name: getattr(endpoints, name) for name in ENDPOINTS})
    api.base_request = base = import_module(prefix + ".base_request")
    BaseMysApi.__module__ = base.__name__
    signing = package(prefix + ".tools")
    signing.mys_version = BaseMysApi.mysVersion
    signing.random_hex, signing.random_text, signing.md5 = random_hex, random_text, md5
    # Package modules import these eagerly, even for tasks that never sign.
    # Only a complete, owner-bound request can receive host authorization.
    signing.get_ds_token = _query_proof_intent
    signing.get_web_ds_token = _web_proof_intent
    signing.generate_os_ds = _overseas_proof_intent
    api.pass_request = verification = import_module(prefix + ".pass_request")
    PassMysApi.__module__ = verification.__name__
    api.account_request = account = import_module(prefix + ".account_request")
    AccountMysApi.__module__ = account.__name__
    api.bbs_request = bbs = import_module(prefix + ".bbs_request")
    BBSMysApi.__module__ = bbs.__name__
    api.sign_request = import_module(prefix + ".sign_request")
    api.request = request = import_module(prefix + ".request")
    api.MysApi = request.MysApi
    legacy = package("gsuid_core.utils.api.mys_api")
    from gsuid_core.utils.plugins_config.gs_config import core_plugins_config

    legacy.MysApi = request.MysApi
    request._MysApi.__module__ = legacy.__name__
    legacy._MysApi = request._MysApi
    legacy.gsconfig = legacy.core_plugins_config = core_plugins_config
    legacy.mys_api = legacy._MysApi()
    sys.modules["gsuid_core.utils.database.models"].GsUser = GsUser


def _unbound_signature(*args, **kwargs):
    raise NotImplementedError("standalone account signatures require a trusted issuer")


class _IssuerProofIntent:
    """Copyable intent used only to request a proof on an authorized full GET."""

    __slots__ = ("owner", "query", "task")

    def __init__(self, owner, query=None):
        self.owner = owner
        self.query = query
        try:
            self.task = asyncio.current_task()
        except RuntimeError:
            self.task = None

    def current(self):
        from player_http import has_player_lease, has_role_read_lease

        return (self.owner is plugin_bindings._current.get() and self.owner.active
                and self.owner.account_records and _owns_task(self)
                and (has_player_lease() if isinstance(self, _WebProofIntent) else has_role_read_lease()))

    def __deepcopy__(self, memo):
        return self

    def __str__(self):
        from port_errors import Unsupported

        raise Unsupported("standalone account signatures require a trusted issuer")

    def __reduce__(self):
        from port_errors import Unsupported

        raise Unsupported("standalone account signatures require a trusted issuer")


class _WebProofIntent(_IssuerProofIntent):
    __slots__ = ()


def _web_proof_intent(web=False):
    owner = plugin_bindings._current.get()
    if web is True and owner is not None:
        intent = _WebProofIntent(owner)
        if intent.current():
            return intent
    return _unbound_signature()


def _query_proof_intent(q="", b=None, salt_id="25"):
    if type(q) is not str or b is not None or salt_id != "25":
        return _unbound_signature()
    owner = plugin_bindings._current.get()
    if owner is not None:
        intent = _IssuerProofIntent(owner, q)
        if intent.current():
            return intent
    return _unbound_signature()


def _overseas_proof_intent():
    owner = plugin_bindings._current.get()
    if owner is not None:
        intent = _IssuerProofIntent(owner)
        if intent.current():
            return intent
    return _unbound_signature()
