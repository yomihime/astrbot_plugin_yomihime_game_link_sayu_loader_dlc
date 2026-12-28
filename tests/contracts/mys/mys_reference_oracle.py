"""Exercise only the pinned account API projections against the test TLS issuer."""

import ast
from copy import deepcopy
import hashlib
from http.cookies import SimpleCookie
import json
import secrets
from types import SimpleNamespace
from typing import Any, Dict, Optional, Union, cast
import uuid

from aiohttp import ClientSession, DummyCookieJar, web


GIT_BLOB = "0d2e6bced22d6afa2c4645977043af1d041f0fb9"
TICKET = "/fixture-native/ticket"
COOKIE = "/fixture-native/cookie"
TICKET_CN = "/fixture-native/domestic-ticket"
COOKIE_CN = "/fixture-native/domestic-cookie"


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode("ascii")).hexdigest()


class NativeExchange:
    def __init__(self, source, account):
        data = (source / "gsuid_core/utils/api/mys/account_request.py").read_bytes()
        assert hashlib.sha1(b"blob " + str(len(data)).encode() + bytes(1) + data).hexdigest() == GIT_BLOB
        cls, = [item for item in ast.parse(data).body if isinstance(item, ast.ClassDef) and item.name == "AccountMysApi"]
        names = {"get_cookie_token_by_stoken", "get_cookie_token_by_stoken_cn",
                 "get_all_token_by_stoken_os", "get_stoken_by_login_ticket"}
        methods = [m for m in cls.body if isinstance(m, ast.AsyncFunctionDef) and m.name in names]
        assert len(methods) == len(names)
        self.account = account
        self.proofs = set()
        self.received = []
        def proof():
            value = secrets.token_hex(32)
            self.controlled_proof_type = type(value).__name__
            self.proofs.add(value)
            return value
        env = dict(
            deepcopy=deepcopy, Dict=Dict, Optional=Optional, Union=Union, Any=Any, cast=cast,
            CookieTokenInfo=dict, LoginTicketInfo=dict, SimpleCookie=SimpleCookie, generate_os_ds=proof,
            GET_ALL_TOKEN_BY_STOKEN=SimpleNamespace(get=lambda overseas: COOKIE if overseas is True else None),
            GET_COOKIE_TOKEN=SimpleNamespace(get=lambda: COOKIE_CN),
            GET_STOKEN_BY_LOGIN_TICKET=SimpleNamespace(get=lambda overseas: TICKET if overseas else TICKET_CN),
        )
        exec(compile(ast.Module(methods, []), str(source / "gsuid_core/utils/api/mys/account_request.py"), "exec"), env)
        self.project = type("PinnedAccountMethods", (), {name: env[name] for name in names})()
        self.project._HEADER_OS = {"x-rpc-language": "zh-cn"}
        self.project._HEADER = {}
        self.project.get_overseas_device_id = lambda account_id: str(uuid.uuid3(uuid.NAMESPACE_URL, account_id))
        self.project.get_overseas_device_fp = lambda account_id: hashlib.md5(
            self.project.get_overseas_device_id(account_id).encode("ascii"), usedforsecurity=False
        ).hexdigest()[:13]

    def configure(self, app, peer):
        from contracts.mys.mys_package_session_fixture import ACCOUNT

        async def receive(request):
            proof = request.headers.get("DS")
            if proof not in self.proofs:
                raise web.HTTPForbidden()
            self.proofs.remove(proof)
            if request.path == TICKET:
                assert request.method == "GET" and not request.cookies
                assert dict(request.query) == {
                    "login_ticket": self.account.ticket, "token_types": "3", "uid": ACCOUNT,
                }
                result = {"list": [{"name": "stoken", "token": self.account.session}]}
            else:
                assert request.method == "POST" and not request.query
                assert dict(request.cookies) == {"stuid": ACCOUNT, "stoken": self.account.stored_session}
                assert await request.json() == {"dst_token_types": [1, 2, 4]}
                assert request.headers["x-rpc-device_id"] == self.project.get_overseas_device_id(ACCOUNT)
                assert request.headers["x-rpc-device_fp"] == self.project.get_overseas_device_fp(ACCOUNT)
                result = {"tokens": [{"token_type": 4, "token": self.account.cookie}]}
            self.received.append(request.path)
            return web.json_response({"retcode": 0, "data": result})

        app.router.add_get(TICKET, receive)
        app.router.add_post(COOKIE, receive)

    async def run(self, peer):
        from contracts.mys.mys_package_session_fixture import ACCOUNT

        async with ClientSession(trust_env=False, cookie_jar=DummyCookieJar()) as client:
            async def request(url, method, header, use_proxy, game_name, **kw):
                assert use_proxy is True and game_name == "account" and url in {TICKET, COOKIE}
                async with client.request(
                    method, peer.config.issuer + url, ssl=peer.config.tls, headers=header,
                    allow_redirects=False, params=kw.get("params"), json=kw.get("data"),
                ) as response:
                    assert response.status == 200
                    return await response.json()
            self.project._mys_request = request
            values = {}
            current = self.account.session_input
            if self.account.input_kind == "ticket":
                ticket = await self.project.get_stoken_by_login_ticket(self.account.ticket, ACCOUNT, is_os=True)
                values["get_stoken_by_login_ticket"] = fingerprint(ticket)
                current = ticket["list"][0]["token"]
            cookie = await self.project.get_cookie_token_by_stoken(
                current, ACCOUNT, f"stuid={ACCOUNT};stoken={current}", is_os=True,
            )
            values["get_cookie_token_by_stoken"] = fingerprint(cookie)
            assert self.received == ([TICKET, COOKIE] if self.account.input_kind == "ticket" else [COOKIE])
            return values
