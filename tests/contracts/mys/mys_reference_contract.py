"""Check issuer-private references with both unmodified game packages on loopback."""

import ast
import asyncio
import hashlib
import json
import secrets
import subprocess
import sys
import tempfile
import uuid
from copy import deepcopy
from http.cookies import SimpleCookie
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Optional, Union, cast

from contracts.cli import case_command
from contracts.delivery.player_delivery_contract import add_core_archive_options, check
from contracts.support.host_fixture import check_private_image, document_lines, private_text
from contracts.mys.mys_package_session_fixture import ACCOUNT, UID, account_response
from contracts.mys.mys_role_card_contract import application_constants
from contracts.mys.player import digest as sha, restart, saved_roles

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
        from aiohttp import web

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
        from aiohttp import ClientSession, DummyCookieJar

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


def registered_fixture_device(account, rejected=False):
    """Existing loopback issuer's sole pre-enrolled synthetic identity."""
    assert account == ACCOUNT
    device = str(uuid.uuid3(uuid.NAMESPACE_URL, account))
    fp = hashlib.md5(device.encode("ascii"), usedforsecurity=False).hexdigest()[:13]
    return {"id": device, "fp": "0" * 13 if rejected else fp}


class Scenario:
    worker_command = case_command("mys", "reference")

    def __init__(self, args, root):
        self.game = args.profile
        self.input_kind = args.kind
        self.expect_exchange_denied = getattr(args, "expect_exchange_denied", False)
        self.profile = root / "profile"
        self.prefix, self.region, self.path = (
            ("gs", "os_usa", "/game_record/genshin/api/dailyNote") if self.game == "genshin"
            else ("sr", "prod_official_usa", "/game_record/hkrpg/api/note")
        )
        self.card = "/game_record/card/wapi/getGameRecordCard"
        self.ticket, self.session_input = secrets.token_hex(20), secrets.token_hex(20)
        self.session = "ygls1_" + secrets.token_hex(32)
        self.cookie = "yglc1_" + secrets.token_hex(32)
        self.stored_session = self.session if args.kind == "ticket" else self.session_input
        self.cookies = {"account_id": ACCOUNT}
        if args.kind == "session":
            self.cookies["stoken"] = self.session_input
        self.cookies.update(stuid=ACCOUNT, stoken=self.stored_session, cookie_token=self.cookie)
        self.serialized = ";".join(f"{k}={v}" for k, v in self.cookies.items())
        self.rejected_device = False
        self.native_exchange = NativeExchange(args.reference_source, self)
        (self.original,) = [
            c for c in json.loads(args.native.read_bytes())["cases"] if c["case"] == "status"
        ]

    def player_policy(self, owner):
        from ygl_test_subject.services.player_delivery import PlayerDelivery, PlayerApplicationHeaders
        from ygl_test_subject.services.player_source import PlayerReadPolicy, PlayerRoleQuery

        static = application_constants(True)
        if self.game == "starrail":
            static.update({"x-rpc-device_model": "Mi 10", "x-rpc-sys_version": "13"})
        return PlayerReadPolicy(
            owner, "sayu_player_os", "bbs-api-os.hoyolab.com", self.path, "account",
            PlayerRoleQuery("role_id", "server", (self.region,)),
            PlayerDelivery(
                self.card, cookie_names=tuple(self.cookies), proof_header="DS",
                role_headers=PlayerApplicationHeaders(tuple(static.items()), issuer_device=True),
                issuer_references=True,
            ),
        )

    def external_peer(self, policy):
        from tests.fixtures.player_delivery import player_peer

        def authorize(target):
            assert target["account"] == ACCOUNT and target["credential_sha256"] == sha(self.serialized)
            return self.cookies.copy(), secrets.token_urlsafe(32)

        def data(path, query):
            expected = {"uid": ACCOUNT} if path == self.card else {"role_id": UID, "server": self.region}
            assert path in (self.card, self.path) and query == expected
            return account_response(path, self.game)

        return player_peer(policy, reply=data, material=authorize, configure_app=self.native_exchange.configure)

    def confirm(self, peer, session):
        self.peer = peer
        peer.device_for_account = lambda account: registered_fixture_device(account, self.rejected_device)
        code = peer.confirm(session, ACCOUNT, self.serialized.encode(), role=UID, region=self.region)
        peer.codes[code][1]["private_references"] = dict(
            ticket_sha256=sha(self.ticket), session_sha256=sha(self.session_input),
            session=self.session, cookie=self.cookie,
        )
        return code

    async def check_restart(self, command, enable, login, binding, digest):
        async def reopen():
            await restart(enable)
        self.reopen = reopen
        return await self.observe(command, self.peer, binding, digest)

    def rows(self, who):
        owner, adapter, rows = saved_roles(self.profile, who, self.game)
        for row in rows:
            assert row == (owner, adapter, UID, ACCOUNT, self.serialized,
                           f"stuid={ACCOUNT};stoken={self.stored_session}")
        return [True for _ in rows]

    async def observe(self, command, peer, binding, digest):
        name = "login_ticket" if self.input_kind == "ticket" else "stoken"
        value = self.ticket if self.input_kind == "ticket" else self.session_input
        def intake(account, submitted):
            return "core添加 " + f"account_id={account};{name}={submitted}"

        async def call(text, who="alice"):
            result = await command(text, who)
            assert all(v not in repr(result) for v in (self.ticket, self.session_input, self.session, self.cookie))
            return result

        for who in ("alice", "bob"):
            assert (await call(self.prefix + "绑定UID " + UID, who)).status.value == "success"
        for who, account, submitted in (("bob", ACCOUNT, value), ("alice", ACCOUNT, value + "x"),
                                         ("alice", str(int(ACCOUNT) + 1), value)):
            denied = await call(intake(account, submitted), who)
            assert denied.status.value == "error" and not self.rows(who) and not peer.receipts
        native_projection = await self.native_exchange.run(peer)
        result = await call(intake(ACCOUNT, value))
        if self.expect_exchange_denied:
            assert result.status.value == "error" and result.error.code.value == "unsupported"
            assert not peer.receipts and not self.rows("alice") and not self.rows("bob")
            return dict(
                package=digest, worker=binding[2], snapshot=binding[4],
                exchange_input=self.input_kind, old_grant_denied=True,
                resource_reads=0, owner_rows=0, other_rows=0,
            )
        assert result.status.value == "success", ("intake", result.status.value, getattr(result.error, "code", None))
        check_private_image(result)
        assert self.rows("alice") == [True] and not self.rows("bob")
        projections = self.profile / "exchange-projections.jsonl"
        observed = [json.loads(row) for row in projections.read_text().splitlines()]
        assert observed == [[key, value] for key, value in native_projection.items()]
        assert peer.receipts == [(stage, self.card, (("uid", ACCOUNT),)) for stage in ("material", "resource")]
        await self.reopen()
        assert self.rows("alice") == [True]
        reply = await call(self.prefix + "当前状态")
        assert reply.status.value == "success", ("daily", reply.status.value, getattr(reply.error, "code", None))
        if hasattr(reply, "command_reply"):
            text = private_text(reply)
            (native,) = self.original["parts"]
            assert text == native["text"]
        else:
            text = "".join(document_lines(reply.document))
            native = "".join(part.get("text", "") for part in self.original["parts"]).replace("\n", "").strip()
            assert text.strip() == native
        assert peer.receipts[-1] == ("resource", self.path, (("role_id", UID), ("server", self.region)))
        if self.game == "starrail":
            intent = json.loads((self.profile / "signature-boundary.json").read_bytes())
            assert self.native_exchange.controlled_proof_type == "str"
            assert intent == {"worker_type": "_IssuerProofIntent", "str": "Unsupported", "serialize": "Unsupported"}
            self.rejected_device = True
            mark = len(peer.receipts)
            assert (await call(self.prefix + "当前状态")).status.value == "error"
            assert [r[0] for r in peer.receipts[mark:]] == ["material"]
        before = len(peer.receipts)
        assert (await call("fixture-revoke")).status.value == "success"
        assert (await call(intake(ACCOUNT, value))).status.value == "error"
        assert (await call(self.prefix + "当前状态")).status.value == "error"
        assert len(peer.receipts) == before
        return dict(
            package=digest, worker=binding[2], snapshot=binding[4], game=self.game,
            exchange_input=self.input_kind, role_card_get=1, original_daily_get=1,
            original_daily_text=text, owner_rows=len(self.rows("alice")), other_rows=len(self.rows("bob")),
            invalid_input_reads=0, other_account_reads=0, revoked_reads=0,
            issuer_device_mismatch_blocked=self.game == "starrail", credential_fields=list(self.cookies),
            same_issuer_private_references_persisted_and_delivered=True, upstream_account_service=False,
            same_input_original_api_returns=list(native_projection),
            native_comparison_transport="loopback TLS issuer", native_public_signature_equivalent=False,
            module_disabled_reopened_with_retained_grant=True,
        )


def run_case(parser):
    if sys.argv[1:2] == ["--worker-child"]:
        from contracts.delivery.player_delivery_contract import offline_worker

        archive, source, data = sys.argv[2:]
        def profile(frame, event, value):
            if (event == "return" and type(value) is dict
                    and frame.f_globals.get("__name__") == "plugin_account_intake"
                    and frame.f_code.co_name in {"get_stoken_by_login_ticket", "get_cookie_token_by_stoken"}):
                with (Path(data) / "exchange-projections.jsonl").open("a", encoding="ascii") as f:
                    f.write(json.dumps([frame.f_code.co_name, fingerprint(value)]) + "\n")
            if (event == "return" and frame.f_globals.get("__name__") == "plugin_mys"
                    and frame.f_code.co_name == "_overseas_proof_intent" and value is not None):
                import pickle

                receipt = {"worker_type": type(value).__name__}
                for key, operation in (("str", str), ("serialize", pickle.dumps)):
                    try:
                        operation(value)
                    except Exception as exc:
                        receipt[key] = type(exc).__name__
                (Path(data) / "signature-boundary.json").write_text(json.dumps(receipt), encoding="ascii")
        sys.setprofile(profile)
        try:
            offline_worker(archive, source, data)
        finally:
            sys.setprofile(None)
        return
    parser.paths("core", "package", "native", "output")
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--expect-exchange-denied", action="store_true",
                   help="Require the newer worker to reject a static-reference grant")
    parser.add_argument("--core-commit", required=True, help="Full Git commit of the clean Core checkout")
    add_core_archive_options(parser)
    parser.add_argument("--reference-source", type=Path, required=True, help="Pinned source used only for method comparison")
    parser.add_argument("--profile", choices=("genshin", "starrail"), required=True)
    parser.add_argument("--kind", choices=("ticket", "session"), required=True)
    args = parser.parse_args()
    args.source = "sayu_player_os"
    core_head = subprocess.check_output(["git", "-C", str(args.core), "rev-parse", "HEAD"], text=True).strip()
    assert args.core_commit == core_head and len(core_head) == 40
    assert subprocess.run(["git", "-C", str(args.core), "diff", "--quiet", "HEAD"]).returncode == 0
    with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
        root = Path(directory)
        result = asyncio.run(check(args, root, Scenario(args, root)))
    result["core_commit"] = core_head
    if args.core_archive_sha256:
        from zipfile import ZipFile

        with ZipFile(args.core_archive) as core:
            services = core.read("yomihime_game_link_sdk/services.py")
        result["core_archive_sha256"] = args.core_archive_sha256
    else:
        services = (args.core / "yomihime_game_link_sdk/services.py").read_bytes()
    result["sdk_services_sha256"] = hashlib.sha256(services).hexdigest()
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf8")
