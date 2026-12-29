"""Owner-scoped, read-only game record queries for Sayu package plugins."""

import asyncio
from abc import abstractmethod
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field
import hashlib
from importlib import import_module
import json
from pathlib import Path
import random
import string
import sys
import time
from typing import Callable, Literal
import uuid

import plugin_bindings
import plugin_logger
from plugin_account_intake import AccountExchangeMethods, DeviceExchangeMethods
from player_cache import cache_player_calls
from plugin_mys_records import _RandomSelection, _StoredRecordMethods, _StoredSession
from plugin_mys_schema import api as endpoint_schema
from plugin_mys_schema.api import ApiEndpoint
from plugin_mys_transport import _ConnectionNotEstablished, _read_response, _response_error_detail
from port_errors import MissingPort, Unsupported


RECORD_BASE = "https://api-takumi-record.mihoyo.com"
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
    endpoint.name: endpoint.get().partition("?")[0]
    for endpoint in (endpoint_schema.BBS_DETAIL, endpoint_schema.BBS_COLLECTION)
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


class BaseMysApi(DeviceExchangeMethods, _StoredRecordMethods):
    chs = {}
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

    @abstractmethod
    async def _upass(self, header):
        raise Unsupported("external verification requires a host login transport")

    @abstractmethod
    async def _pass(self, gt, ch, header):
        raise Unsupported("external verification requires a host login transport")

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

    async def generate_fake_fp(self, device_id: str, seed_id: str, seed_time: str):
        # Only get_user_fp can resolve an approved fingerprint for the current
        # role. A standalone call has neither a role nor an enrollment grant.
        raise Unsupported("standalone device fingerprints require a host identity issuer")

    async def generate_fp(
        self, device_id: str, model_name: str, device: str, device_type: str,
        board: str, oaid: str, device_info: str, seed_id: str, seed_time: str,
    ) -> str:
        raise Unsupported("standalone device fingerprints require a host identity issuer")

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
        target = uid
        uid, users = await _account_reader(self, uid, game_name)
        if mode != "RANDOM":
            credential = await users.get_user_cookie_by_uid(uid, game_name=game_name)
            if users is not GsUser and credential:
                from player_cache import guard_selection

                async def current():
                    models = _owner_models()
                    return (
                        models is not None and models.GsUser is users
                        and await models.GsUID.get_main_uid(target, game_name) == uid
                        and await users.get_user_cookie_by_uid(uid, game_name=game_name) == credential
                        and await models.GsUID.get_main_uid(target, game_name) == uid
                    )

                guard_selection(current)
            return credential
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
        if row is not None and row.fp is not None and not (
            self.is_legacy_shared_fp(row.fp) and not row.device_info
        ):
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

    # The public API distinguishes an omitted mapping from an explicit None.
    # Never mutate either default or pass its contents back to a writer.
    async def simple_mys_req(
        self, endpoint, uid, params={}, header={}, cookie=None, game_name=None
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
                    raise MissingPort("mapped role requires a verified same-territory read")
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
                raise MissingPort("unsupported session request")
            application = {**self._HEADER, "Cookie": credential, **(header or {})}
            if "DS" in application or application["Cookie"] != credential:
                raise MissingPort("unverified session material")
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
        self, endpoint, is_os, params={}, header={}, cookie=None, game_name=None
    ):
        # Domestic requests enumerate query pairs and both regions merge
        # headers before looking up the endpoint. Preserve those input errors.
        query = params if is_os else dict(params.items())
        headers = dict(header)
        url = endpoint.get(is_os)
        if url == endpoint_schema.MIHOYO_BBS_PLAYER_INFO.get(is_os):
            from player_http import MissingPlayerAuthority

            if type(params) is not dict or set(params) != {"uid"}:
                raise MissingPlayerAuthority()
            if set(header or ()) - {"Cookie"}:
                raise MissingPlayerAuthority()
            credential = cookie if cookie is not None else headers.get("Cookie")
            query = dict(params)
            if game_name != "account":
                return await self._read_card_for_device(url, query, credential, game_name, is_os)

            async def read_card(retrying):
                return await _role_card_response(url, query, credential)

            return await _read_player_get(read_card)
        uid = (query or {}).get("role_id") or (query or {}).get("uid")
        if not self._matches_role_region(uid, is_os, game_name):
            return -51
        credential = cookie if cookie is not None else headers.get("Cookie")
        if not credential:
            return -51
        if cookie is not None:
            # An explicit cookie takes precedence over the header. The
            # endpoint still compares it with the current owner's session.
            headers.pop("Cookie", None)
        return await self.endpoint_request(
            endpoint,
            uid,
            params=query,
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
        if target in {
            endpoint_schema.CREATE_ORDER.get(), endpoint_schema.CHECK_ORDER.get(),
            endpoint_schema.FETCH_GOODS.get(),
        }:
            raise Unsupported("shop operations require a separate host payment grant")
        if target == endpoint_schema.RECEIVE.get():
            raise Unsupported("collecting a drawing requires a host activity write grant")
        if target == endpoint_schema.GET_FP.get():
            raise Unsupported("standalone device fingerprints require a host identity issuer")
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
            raise Unsupported("interactive account requests require a host login transport")
        route = resolve_route(module, target, unsigned=True)
        if route and route[0] in ORDERED_GETS:
            role = params.get(role_parameters(route[0])[0]) if type(params) is dict else None
            if (
                ORDERED_GETS[route[0]].signed or type(role) is not str
                or not role.isascii() or not role.isdigit()
                or method != "GET" or data is not None or use_proxy or time_out != 300
            ):
                raise MissingPort("expected an ordered cookie GET")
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
                raise MissingPort("invalid fixed GET application or target")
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
                raise MissingPort("invalid authorized role request")
            uid_key, region_key = role_parameters(resource)
            if profile and not profile.forward_role:
                scope = _comparison_role.get()
                if (
                    scope is None or scope[1] != game or scope[2] is not asyncio.current_task()
                    or uid_key in params or region_key in params
                ):
                    raise MissingPort("fixed read requires a role for comparison")
                role = scope[0]
                # These two values are routed only to Core's role verifier.
                params = {**params, uid_key: role, region_key: self.get_server_id(role, game)}
            else:
                role = params.get(uid_key)
            if (
                type(role) is not str or not role.isascii() or not role.isdigit()
                or use_proxy is not (profile is None and self.check_os(role, game))
            ):
                raise MissingPort("invalid role or transport")
            return await self.endpoint_request(
                ApiEndpoint(target, target), role, params=params, header=header,
                cookie=header["Cookie"], game_name=game,
            )
        if type(proof) is _WebProofIntent or type(proof) is _IssuerProofIntent and proof.query == "":
            if method != "GET" or data is not None or use_proxy:
                raise MissingPort("session proof requires an approved GET")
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
                raise MissingPort("player proof requires a matching authorized GET")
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
                    raise MissingPort("verified role read required")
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
                        raise MissingPort("unsupported role JSON request")
                elif (
                    method != "GET" or data is not None or type(params) is not dict
                    or (application_read and not header) or ds_q is not None or ds_body is not None
                ):
                    raise MissingPort("unsupported application record request")
                return await self._read_stored_role(
                    account, game, url, data if json_read else params, header, stored, authorized,
                    unsigned=unsigned,
                )
        if method != "GET" or data or url not in READ_ROUTES:
            raise MissingPort("unsupported account record endpoint")
        if url in SIGNED_RECORD_URLS and ds_mode == "none":
            raise MissingPort("this game record requires an authorized signed read")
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
                raise MissingPort("account request authorization unavailable")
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
                    message = _JSON_ERROR
                    fields = {"e": _response_error_detail(exc)}
            if not authorized():
                return -51
            await _send_read_error(message, **fields)
        return -999


_JSON_ERROR = "[mys_request] 请求错误, 请联系Bot主人检查控制台! 错误信息: {e}"


async def _send_read_error(message, **fields):
    from gsuid_core.bot import call_bot

    bot = call_bot()
    await bot.send(await bot.t(message, **fields))


async def _read_player_get(read):
    """Only a complete GET body can trigger a second, independently authorized read."""
    for retrying in (False, True):
        raw = await read(retrying)
        if raw is None:
            return -51
        try:
            return _decode_response(raw, complete_json=True)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            from player_cache import discard_body

            discard_body()
            detail = _response_error_detail(exc)
        await _send_read_error(_JSON_ERROR, e=detail)
    return -999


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

    async def current():
        return _owner_models() is not None

    return await read_account(url, params, params["uid"], cookie, guard=current)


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

    async def _exchange_token_cn(
        self, stoken: str, mid: str, dst_token_type: int, device_id: str, device_fp: str,
    ):
        # The authorized high-level exchange binds to an account and operation.
        # This low-level helper lacks that binding.
        raise Unsupported("standalone passport token exchanges require a host login issuer")

    async def get_authkey_by_cookie(self, uid: str, game_biz="hk4e_cn", server_id="", game_name="gs"):
        from plugin_role_history import authorize

        return await authorize(self, uid, game_biz, server_id, game_name)

    async def get_hk4e_token(self, uid: str):
        from plugin_role_cookie import exchange_role_cookie

        return await exchange_role_cookie(self, uid)


class TopupMysApi(AccountMysApi):
    """GsCore dc76579f shop request builders. Account reads never grant payments."""

    async def get_fetchgoods(self):
        from gsuid_core.utils.api.mys.topup_request import FETCH_GOODS

        result = await self._mys_request(
            url=FETCH_GOODS.get(), method="POST", game_name="gs",
            data={"released_flag": True, "game": "hk4e_cn", "region": "cn_gf01", "uid": "1", "account": "1"},
        )
        return result if isinstance(result, int) else result["data"]["goods_list"]

    async def topup(self, uid: str, goods, method: Literal["weixin", "alipay"] = "alipay"):
        from gsuid_core.utils.api.mys.topup_request import gen_payment_sign

        device = str(uuid.uuid4())
        cookie = await self.get_ck(uid, "OWNER", "gs")
        if cookie is None:
            return -51
        account = cookie.split("account_id=")[1].split(";")[0]
        order = {
            "account": account, "region": "cn_gf01", "uid": uid, "delivery_url": "",
            "device": device, "channel_id": 1, "client_ip": "", "client_type": 4,
            "game": "hk4e_cn", "amount": goods["price"], "goods_num": 1,
            "goods_id": goods["goods_id"],
            "goods_title": (f"{goods['goods_name']}×{goods['goods_unit']}"
                            if int(goods["goods_unit"]) > 0 else goods["goods_name"]),
            "price_tier": goods["tier_id"], "currency": "CNY", "pay_plat": method,
        }
        # Stop at the issuer boundary even if a plugin replaces the helper.
        # A value returned by a caller is not permission to place an order.
        gen_payment_sign(order)
        raise Unsupported("payment order creation is not authorized")

    async def check_order(self, order, uid: str):
        from gsuid_core.utils.api.mys.topup_request import CHECK_ORDER

        header = deepcopy(self._HEADER)
        cookie = await self.get_ck(uid, "OWNER", "gs")
        if cookie is None:
            return -51
        header["Cookie"] = cookie
        result = await self._mys_request(
            url=CHECK_ORDER.get(), method="GET", header=header, game_name="gs",
            params={"order_no": order["order_no"], "game": "hk4e_cn", "region": "cn_gf01", "uid": uid},
        )
        return result if isinstance(result, int) else result["data"]


class BBSMysApi(TopupMysApi):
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

    async def post_draw(self, uid: str, role_id: int):
        from gsuid_core.utils.api.mys.bbs_request import RECEIVE

        region = self.RECOGNIZE_SERVER.get(uid[0])
        cookie = await self.get_ck(uid, "OWNER", "gs")
        if cookie is None:
            return -51
        badge = await self.get_hk4e_token(uid)
        result = await self._mys_request(
            RECEIVE.get(), "POST", {"Cookie": f"{cookie};{badge}"},
            {"lang": "zh-cn", "badge_uid": uid, "badge_region": region,
             "game_biz": "hk4e_cn", "activity_id": 20220301153521},
            {"role_id": role_id}, game_name="gs",
        )
        if isinstance(result, dict):
            return result
        if result == -512009:
            return {"data": None, "message": "这张画片已经被收录啦~", "retcode": -512009}
        return -999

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
            raise MissingPort("public BBS web signature issuer unavailable")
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

    @cache_player_calls(360)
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
        from player_http import has_player_lease, has_role_read_lease

        account = _account(uid, "gs")
        args = () if params is None else (params,)
        if has_player_lease() or has_role_read_lease() or not account or (ck is not None and ck != account.cookie):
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

    @cache_player_calls(360)
    async def get_info(self, uid, ck=None):
        return await self._cached_record("PLAYER_INFO", uid, ck)

    @cache_player_calls(360)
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
    import ssl

    import certifi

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
    api.tools = import_module(prefix + ".tools")
    api.base_request = base = import_module(prefix + ".base_request")
    BaseMysApi.__module__ = base.__name__
    api.pass_request = verification = import_module(prefix + ".pass_request")
    PassMysApi.__module__ = verification.__name__
    # The public contexts are independent of each other and of the host
    # transports. Mutating either one cannot change issuer verification.
    for module in (base, verification):
        module.ssl_context = ssl.create_default_context(cafile=certifi.where())
    api.account_request = account = import_module(prefix + ".account_request")
    AccountMysApi.__module__ = account.__name__
    api.topup_request = shop = import_module(prefix + ".topup_request")
    TopupMysApi.__module__ = shop.__name__
    api.bbs_request = bbs = import_module(prefix + ".bbs_request")
    BBSMysApi.__module__ = bbs.__name__
    api.sign_request = import_module(prefix + ".sign_request")
    api.request = request = import_module(prefix + ".request")
    api.MysApi = request.MysApi
    # Keep the pinned lazy resolver. A loaded provider takes precedence over
    # the legacy singleton and can change during a plugin generation.
    sys.modules.pop("gsuid_core.utils.api.mys_api", None)
    vars(sys.modules["gsuid_core.utils.api"]).pop("mys_api", None)
    sys.modules["gsuid_core.utils.database.models"].GsUser = GsUser


def _unbound_signature(*args, **kwargs):
    raise MissingPort("standalone account signatures require a trusted issuer")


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


def _overseas_proof_intent(salt: str = ""):
    if salt != "":
        return _unbound_signature()
    owner = plugin_bindings._current.get()
    if owner is not None:
        intent = _IssuerProofIntent(owner)
        if intent.current():
            return intent
    return _unbound_signature()
