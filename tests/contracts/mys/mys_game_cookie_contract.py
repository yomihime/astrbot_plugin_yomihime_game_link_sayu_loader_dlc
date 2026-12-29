"""Run one test plugin on native GsCore and a packaged private account channel.

Use --mode native --current --mys-session --profile genshin/starrail first, then supply
the resulting --native report and both sealed archives.
"""

import json
import re
import secrets
import sys
from functools import partial

from contracts.delivery.player_delivery_contract import ROOT
from contracts.mys import mys_package_session_fixture as session
from contracts.mys.mys_passport_contract import URL as PASSPORT_URL
from contracts.mys.mys_reference_contract import registered_fixture_device
from contracts.mys.mys_role_card_contract import application_constants
from contracts.mys.player import (
    EXCHANGE, ascii_digest as digest, compare_player, install_probe, native_probe, restart,
)
from contracts.support.host_fixture import private_text
from contracts.support.reference import COMMIT, verified_cases

ACCOUNT = session.ACCOUNT
GET_ENDPOINT = "https://api-takumi.mihoyo.com/auth/api/getCookieAccountInfoByGameToken"
GET_CASES = (
    ("short", "game", "first"),
    ("explicit", "game_explicit", "second"),
    ("rejected", "game_explicit", "expired"),
    ("recovered", "game", "last"),
)


def cookie_result(value):
    if value == "expired":
        return -100
    return {"uid": ACCOUNT, "cookie_token": "yglc1_" + digest("fixture:" + value)}


def command_text(method, value, account=ACCOUNT):
    return f"exchangefixture {method} cn {account} {value}"


def authorized_input(value):
    # Independently construct the issuer's grant from the two native GET fields.
    return digest(f'["game-cookie-v1","{ACCOUNT}","{digest(value)}"]')


def game_application():
    # Native get_cookie_token and get_cookie_token_by_game_token share a GET.
    return digest(json.dumps([
        "game-cookie-cn-v1", "GET", GET_ENDPOINT,
        sorted((key.lower(), value) for key, value in application_constants(False).items()),
        ["game_token", "account_id"],
    ], separators=(",", ":")))


def check_projection(row, label, method, value, actor="A"):
    assert row["input"] == command_text(method, value) and row["case"] == label
    assert row["actor"] == actor and row["adapter"] == "test-platform-1" and not row["external_http"]
    (handler,) = row["executed_handlers"]
    assert handler.endswith(".exchange")


async def verify_reply(command, row, expected):
    text = private_text(await command(row["input"], "alice" if row["actor"] == "A" else "bob"))
    assert row["parts"] == [{"text": text}] and text == "projection " + digest(encoded(expected))


class GameCookie:
    selector = staticmethod(authorized_input)
    steps = GET_CASES
    operation = "cookie"
    expected_result = staticmethod(cookie_result)
    denied_methods = ("cookie",)
    other_input = "session-only"

    native_reference = COMMIT
    overseas = False
    account, token = ACCOUNT, session.COOKIE
    initial_login_source = "sayu_player_cn"

    def __init__(self, args, root, raw):
        self.root = root
        self.package = json.loads((ROOT / "profiles/lock.json").read_bytes())[args.profile]["package"]
        self.region = "cn_gf01" if args.profile == "genshin" else "prod_gf_cn"
        self.native = verified_cases(raw, args.profile)
        self.issued = []
        self.allowed = {self.selector(v): v for _, _, v in self.steps}

    def test_plugin(self, generation):
        folder = generation / "fixture" / self.package
        return install_probe(EXCHANGE, folder)

    def delivery_options(self):
        return {"exchange_path": "/private-exchange", "bind_cookie_application": True}

    def external_peer(self, policy):
        from tests.fixtures.player_delivery import player_peer
        from tests.fixtures.player_exchange import LiveIssuer

        def issue(kind, selector, claims):
            assert kind == "cookie" and claims["sub"] == ACCOUNT
            assert claims["cookie_application_sha256"] == game_application()
            value = self.allowed[selector]
            self.issued.append(value)
            data = cookie_result(value)
            if type(data) is int:
                return data, None, claims["exchange_inputs"], claims["credential_sha256"]
            reference = data["cookie_token"]
            return 0, reference, claims["exchange_inputs"], digest(f"account_id={ACCOUNT};cookie_token={reference}")

        self.live = LiveIssuer(self.root / "issuer.sqlite", issue)
        return player_peer(policy, configure_app=self.live.configure)

    def confirm(self, peer, sid):
        code = peer.confirm(sid, ACCOUNT, b"fixture", role="100000001", region=self.region)
        peer.codes[code][1]["cookie_application_sha256"] = game_application()
        peer.codes[code][1]["exchange_inputs"] = {"session": [], "cookie": [*self.allowed, digest("session-only")]}
        return code

    async def replay(self, command, enable):
        requests = "checked_get" if self.operation == "cookie" else "checked_post"
        pair = [("status", self.operation), ("exchange", self.operation)]
        for index, (row, (label, method, value)) in enumerate(zip(self.native[:len(self.steps)], self.steps, strict=True)):
            check_projection(row, label, method, value)
            assert row["http_details"] == [{requests: label}]
            if index == 1:
                await restart(enable)
                # A grant applies only to the original owner, method, input and account.
                for text, actor in (
                    (row["input"], "bob"),
                    (command_text(method, value, ACCOUNT + "0"), "alice"),
                    *((command_text(other, value), "alice") for other in self.denied_methods),
                    (command_text(method, self.other_input), "alice"),
                ):
                    denied = await command(text, actor)
                    assert denied.status.value == "error" and denied.document is None
                assert self.live.actions == pair
                if self.operation == "session":
                    # The profile grant for "again" cannot authorize storing "start".
                    denied = await command(command_text("store_session", value))
                    assert denied.status.value == "error" and denied.document is None
                    assert self.role_reads == 0
                else:
                    assert self.issued == ["first"]
            await verify_reply(command, row, self.expected_result(value))
            if label == "reopen":
                assert self.live.actions == pair
        assert self.issued == list(dict.fromkeys(v for _, _, v in self.steps))
        assert self.live.actions == pair * len(self.issued)

    async def check_restart(self, command, enable, login, binding, package):
        assert len(self.native) == len(self.steps)
        await self.replay(command, enable)
        return dict(package=package, worker=binding[2], snapshot=binding[4],
                    matched=[label for label, _, _ in self.steps], denied=4, reopened=True)


POST_ENDPOINT = "https://passport-api.mihoyo.com/account/ma-cn-session/app/getTokenByGameToken"
POST_CASES = (("first", "start"), ("reopen", "start"), ("rejected", "expired"), ("next", "again"))
ALIAS = "fixture_owner"
USER = dict(
    aid=ACCOUNT, mid=ALIAS, account_name="合成资料", email="", is_email_verify=0, area_code="",
    mobile="", safe_area_code="", safe_mobile="", realname="", identity_code="",
    rebind_area_code="", rebind_mobile="", rebind_mobile_time="",
    links=[dict(thirdparty="sample", union_id="opaque", nickname="测试")],
)
TOKEN = {"name": "stoken", "token_type": 1}
PROFILE = dict(USER, token_type=TOKEN["token_type"], token_name=TOKEN["name"])


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def reference(value):
    return "v2_ygls1_" + digest("session-fixture:" + value)


FULL = f"stuid={ACCOUNT};stoken={reference('again')};mid={ALIAS}"
COOKIE = "yglc1_" + digest("approved downstream credential")
STORED = f"account_id={ACCOUNT};cookie_token={COOKIE}"
CARD = "/game_record/card/wapi/getGameRecordCard"
ROLES = [{"game_id": 2, "game_role_id": "100000001"}, {"game_id": 6, "game_role_id": "100000002"}]
CHAIN = (
    ("empty", "A", "read_session", [None, None]),
    ("exchange", "A", "store_session", ROLES),
    ("saved", "A", "read_session", [STORED, FULL]),
    ("direct", "A", "game", cookie_result("again")),
    ("repeated", "A", "game_explicit", cookie_result("again")),
    ("unchanged", "A", "read_session", [STORED, FULL]),
    ("other", "B", "read_session", [None, None]),
)


def session_result(value):
    if value == "expired":
        return -100
    return {"token": dict(TOKEN, token=reference(value)), "user_info": USER}


def native(case):
    if "--current" not in sys.argv:
        raise ValueError("game token comparisons require --current")

    def scenarios(key, stored):
        assert key in ("genshin", "starrail") and not stored
        session_flow = case is GameSession
        pending = iter((*POST_CASES, ("exchange", "again")) if session_flow else GET_CASES)
        devices = []

        def provider(method, url, headers, profile, calls, *, params=None, body=None):
            if not session_flow or (method == "GET" and str(url) == GET_ENDPOINT):
                label, _, value = ("direct", None, "again") if session_flow else next(pending)
                assert key == profile and method == "GET" and str(url) == GET_ENDPOINT
                assert params == {"game_token": value, "account_id": ACCOUNT}
                assert body is None and dict(headers) == application_constants(False)
                calls.append({"checked_get": label})
                data = cookie_result(value)
                return {"retcode": data} if type(data) is int else {"retcode": 0, "data": data}
            if str(url) == PASSPORT_URL:
                assert key == profile and method == "POST" and not params
                purpose = body["dst_token_type"]
                assert purpose in (4, 2)
                assert body == {
                    "src_token": {"token": reference("again"), "token_type": 1},
                    "mid": ALIAS, "dst_token_type": purpose,
                }
                devices.append((headers["x-rpc-device_id"], headers["x-rpc-device_fp"]))
                assert devices[0] == devices[-1] and "Cookie" not in headers and headers["DS"]
                calls.append({"checked_post": purpose})
                if purpose == 2:
                    return {"retcode": -777}
                return {"retcode": 0, "data": {"token": {"token": COOKIE}}}
            if method == "GET":
                assert key == profile and body is None
                assert str(url) == "https://api-takumi-record.mihoyo.com" + CARD
                assert headers["Cookie"] == STORED and params == {"uid": ACCOUNT}
                device = registered_fixture_device(ACCOUNT)
                assert headers["x-rpc-device_fp"] == device["fp"] and headers["x-rpc-device_id"] == device["id"]
                assert all(headers.get(k) == v for k, v in application_constants(False).items())
                calls.append({"checked_get": "roles"})
                return {"retcode": 0, "data": {"list": ROLES}}
            label, value = next(pending)
            assert key == profile and method == "POST" and str(url) == POST_ENDPOINT
            assert not params and body == {"account_id": int(ACCOUNT), "game_token": value}
            assert type(body["account_id"]) is int
            assert headers["x-rpc-app_version"] == "2.41.0"
            assert headers["x-rpc-game_biz"] == "bbs_cn"
            assert headers["Content-Type"] == headers["Accept"] == "application/json"
            assert headers["x-rpc-client_type"] == "2"
            assert re.fullmatch("[0-9a-f]{32}", headers["x-rpc-device_id"])
            assert re.fullmatch("[a-zA-Z0-9]{13}", headers["x-rpc-device_fp"])
            assert re.fullmatch("[0-9]+,[a-zA-Z]{6},[0-9a-f]{32}", headers["DS"])
            calls.append({"checked_post": label})
            data = session_result(value)
            return {"retcode": data} if type(data) is int else {"retcode": 0, "data": data}

        commands = [(label, "A", command_text(method, value)) for label, method, value in case.steps]
        if session_flow:
            commands.extend((label, actor, command_text(method, "again")) for label, actor, method, _ in CHAIN)
        return provider, commands

    native_probe(scenarios, ("exchange",), plugin=EXCHANGE)


class GameSession(GameCookie):
    @staticmethod
    def selector(value):
        return digest(encoded(["game-session-v1", int(ACCOUNT), digest(value)]))

    steps = tuple((label, "game_session", value) for label, value in POST_CASES)
    operation = "session"
    expected_result = staticmethod(session_result)
    denied_methods = ("ticket", "game")
    other_input = "ticket-only"

    def __init__(self, args, root, raw):
        super().__init__(args, root, raw)
        self.role_reads = 0
        self.application = digest(encoded([
            "passport-cn-v1", "POST", PASSPORT_URL, "2.102.1", digest(reference("again")), ALIAS, [4, 2],
        ]))

    def delivery_options(self):
        from ygl_test_subject.services.player_delivery import PlayerApplicationHeaders
        from ygl_test_subject.services.player_profile import PlayerExchangeProfile

        profile = PlayerExchangeProfile(
            "game_session_cn_v1", "cn", "aid", "mid",
            tuple(sorted(PROFILE.keys() - {"aid", "mid", "links"})),
            "links", ("thirdparty", "union_id", "nickname"),
        )
        application = PlayerApplicationHeaders(constants=tuple(application_constants(False).items()), issuer_device=True)
        return dict(exchange_path="/private-exchange", bind_cookie_application=True, exchange_profile=profile, account_headers=application)

    def external_peer(self, policy):
        from tests.fixtures.player_delivery import player_peer
        from tests.fixtures.player_exchange import LiveIssuer

        def issue(kind, selector, claims):
            if kind == "cookie":
                if selector == authorized_input("again"):
                    assert claims["sub"] == ACCOUNT and self.role_reads == 1
                    assert claims["cookie_applications"][selector] == {
                        "sha256": game_application(), "device_enrollment": False,
                    }
                    token = cookie_result("again")["cookie_token"]
                    return 0, token, claims["exchange_inputs"], digest(f"account_id={ACCOUNT};cookie_token={token}")
                assert claims["cookie_applications"][selector] == {
                    "sha256": self.application, "device_enrollment": False,
                }
                assert claims["sub"] == ACCOUNT and selector == digest(FULL)
                return 0, COOKIE, claims["exchange_inputs"], digest(STORED)
            assert kind == "session" and claims["sub"] == ACCOUNT
            value = self.allowed[selector]
            self.issued.append(value)
            if value == "expired":
                code, fields = -100, dict(fields=[], account_alias=None, profile=None)
            else:
                field = dict(purpose="session", version=2, reference=reference(value))
                code, fields = 0, dict(fields=[field], account_alias=ALIAS, profile=PROFILE)
            return code, fields, claims["exchange_inputs"], claims["credential_sha256"]

        def material(target):
            assert target["account"] == ACCOUNT and target["credential_sha256"] == digest(STORED)
            assert target["method"] == "GET" and target["path"] == CARD
            return {"account_id": ACCOUNT, "cookie_token": COOKIE}, secrets.token_urlsafe(32)

        def reply(path, query):
            assert path == CARD and query == {"uid": ACCOUNT}
            self.role_reads += 1
            return {"retcode": 0, "data": {"list": ROLES}}

        self.live = LiveIssuer(self.root / "issuer.sqlite", issue)
        return player_peer(policy, material=material, reply=reply, configure_app=self.live.configure)

    def confirm(self, peer, sid):
        self.peer = peer
        peer.device_for_account = registered_fixture_device
        code = peer.confirm(sid, ACCOUNT, b"fixture", role="100000001", region=self.region)
        claims = peer.codes[code][1]
        claims["cookie_applications"] = {
            digest(FULL): dict(sha256=self.application, device_enrollment=False),
            authorized_input("again"): dict(sha256=game_application(), device_enrollment=False),
        }
        claims["exchange_inputs"] = dict(
            session=[digest("ticket-only")], cookie=list(claims["cookie_applications"]),
        )
        claims["profile_consent"] = dict(inputs=list(self.allowed), sha256=digest(encoded(PROFILE)), alias=ALIAS)
        return code

    async def check_restart(self, command, enable, login, binding, package):
        await self.replay(command, enable)
        for row, (label, actor, method, expected) in zip(self.native[len(POST_CASES):], CHAIN, strict=True):
            check_projection(row, label, method, "again", actor)
            if label == "exchange":
                assert row["http_details"] == [
                    {"checked_post": "exchange"}, {"checked_post": 4},
                    {"checked_post": 2}, {"checked_get": "roles"},
                ]
            elif label in ("direct", "repeated"):
                assert row["http_details"] == [{"checked_get": "direct"}]
            else:
                assert not row["http_details"]
            if label == "repeated":
                await restart(enable)
            await verify_reply(command, row, expected)
        assert self.role_reads == len(self.peer.application_receipts) == 1
        assert self.live.actions == (
            [("status", "session"), ("exchange", "session")] * 3
            + [("status", "cookie"), ("exchange", "cookie")] * 2
        )
        return dict(package=package, worker=binding[2], snapshot=binding[4],
                    unapproved_session_denied=True, passport_application_bound=True,
                    matched=[label for label, _ in POST_CASES], denied=6, issued=len(self.issued),
                    chain=[item[0] for item in CHAIN], role_reads=self.role_reads,
                    shared_cookie_grant=True, direct_reopened_without_resubmission=True)


def compare_game_token(parser, case):
    def prepare(args, raw, root):
        return case(args, root, raw), case.initial_login_source

    compare_player(parser, partial(native, case), prepare, reference=case.native_reference)


def run_case(parser):
    compare_game_token(parser, GameCookie)


def run_game_session(parser):
    compare_game_token(parser, GameSession)
