"""Compare a signed account profile and session with native game-token POST results."""

import argparse
import asyncio
from functools import partial
from hashlib import sha256
import json
from pathlib import Path
import re
import runpy
import secrets
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mys_package_session_fixture as session
from mys_passport_contract import URL as PASSPORT_URL
import mys_game_cookie_contract as direct
from mys_game_cookie_contract import ACCOUNT, PLUGIN, GameCookie, command_text, digest
from mys_reference_contract import registered_fixture_device
from mys_role_card_contract import application_constants
from player_delivery_contract import ROOT, add_core_archive_options, check

ENDPOINT = "https://passport-api.mihoyo.com/account/ma-cn-session/app/getTokenByGameToken"
CASES = (("first", "start"), ("reopen", "start"), ("rejected", "expired"), ("next", "again"))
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
    ("direct", "A", "game", direct.result("again")),
    ("repeated", "A", "game_explicit", direct.result("again")),
    ("unchanged", "A", "read_session", [STORED, FULL]),
    ("other", "B", "read_session", [None, None]),
)


def result(value):
    if value == "expired":
        return -100
    return {"token": dict(TOKEN, token=reference(value)), "user_info": USER}


def native():
    import upstream_account_contract as runner

    def scenarios(key, stored):
        assert key in ("genshin", "starrail") and not stored
        runpy.run_path(str(PLUGIN))
        pending = iter((*CASES, ("exchange", "again")))
        devices = []

        def provider(method, url, headers, profile, calls, *, params=None, body=None):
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
                if str(url) == direct.ENDPOINT:
                    assert params == {"game_token": "again", "account_id": ACCOUNT}
                    assert dict(headers) == application_constants(False)
                    calls.append({"checked_get": "direct"})
                    return {"retcode": 0, "data": direct.result("again")}
                assert str(url) == "https://api-takumi-record.mihoyo.com" + CARD
                assert headers["Cookie"] == STORED and params == {"uid": ACCOUNT}
                device = registered_fixture_device(ACCOUNT)
                assert headers["x-rpc-device_fp"] == device["fp"] and headers["x-rpc-device_id"] == device["id"]
                assert all(headers.get(k) == v for k, v in application_constants(False).items())
                calls.append({"checked_get": "roles"})
                return {"retcode": 0, "data": {"list": ROLES}}
            label, value = next(pending)
            assert key == profile and method == "POST" and str(url) == ENDPOINT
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
            data = result(value)
            return {"retcode": data} if type(data) is int else {"retcode": 0, "data": data}

        session.reply = provider
        session.handler_trace = partial(session.handler_trace, extra=("exchange",))
        return [(label, "A", command_text("game_session", value)) for label, value in CASES] + [
            (label, actor, command_text(method, "again")) for label, actor, method, _ in CHAIN
        ]

    session.scenarios = scenarios
    runner.__file__ = __file__
    runner.main(inherit_path=False, primary_adapter="test-platform-1")


class GameSession(GameCookie):
    def __init__(self, args, root):
        super().__init__(args, root)
        self.allowed = {
            digest(encoded(["game-session-v1", int(ACCOUNT), digest(value)])): value
            for _, value in CASES
        }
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
        from tests.fixtures.player_exchange import LiveIssuer
        from tests.fixtures.player_delivery import player_peer

        def issue(kind, selector, claims):
            if kind == "cookie":
                if selector == direct.authorized_input("again"):
                    assert claims["sub"] == ACCOUNT and self.role_reads == 1
                    assert claims["cookie_applications"][selector] == {
                        "sha256": direct.game_application(), "device_enrollment": False,
                    }
                    token = direct.result("again")["cookie_token"]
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
            direct.authorized_input("again"): dict(sha256=direct.game_application(), device_enrollment=False),
        }
        claims["exchange_inputs"] = dict(
            session=[digest("ticket-only")], cookie=list(claims["cookie_applications"]),
        )
        claims["profile_consent"] = dict(inputs=list(self.allowed), sha256=digest(encoded(PROFILE)), alias=ALIAS)
        return code

    async def check_restart(self, command, enable, login, binding, package):
        for row, (label, value) in zip(self.native[:len(CASES)], CASES, strict=True):
            assert row["input"] == command_text("game_session", value) and row["case"] == label
            assert row["adapter"] == "test-platform-1" and not row["external_http"]
            assert row["http_details"] == [{"checked_post": label}]
            assert len(row["executed_handlers"]) == 1 and row["executed_handlers"][0].endswith(".exchange")
            if label == "reopen":
                await enable(False)
                await enable(True)
                for text, actor in (
                    (row["input"], "bob"),
                    (command_text("game_session", value, ACCOUNT + "0"), "alice"),
                    (command_text("ticket", value), "alice"),
                    (command_text("game", value), "alice"),
                    (command_text("game_session", "ticket-only"), "alice"),
                ):
                    denied = await command(text, actor)
                    assert denied.status.value == "error" and denied.document is None
                assert self.live.actions == [("status", "session"), ("exchange", "session")]
                # This session was approved for profile retrieval only.
                # The grant for "again" cannot authorize the "start" profile.
                denied = await command(command_text("store_session", value))
                assert denied.status.value == "error" and denied.document is None
                assert self.role_reads == 0
            reply = await command(row["input"])
            assert reply.status.value == "success" and reply.document.privacy.value == "private"
            (block,) = reply.document.ordered_blocks
            assert row["parts"] == [{"text": block.text}] and block.text == "projection " + digest(encoded(result(value)))
            if label == "reopen":
                assert self.live.actions == [("status", "session"), ("exchange", "session")]
        assert self.issued == ["start", "expired", "again"]
        assert self.live.actions == [("status", "session"), ("exchange", "session")] * 3
        for row, (label, actor, method, expected) in zip(self.native[len(CASES):], CHAIN, strict=True):
            assert row["input"] == command_text(method, "again") and row["case"] == label
            assert row["actor"] == actor and row["adapter"] == "test-platform-1" and not row["external_http"]
            assert len(row["executed_handlers"]) == 1 and row["executed_handlers"][0].endswith(".exchange")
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
                await enable(False)
                await enable(True)
            reply = await command(row["input"], "alice" if actor == "A" else "bob")
            assert reply.status.value == "success" and reply.document.privacy.value == "private"
            (block,) = reply.document.ordered_blocks
            assert row["parts"] == [{"text": block.text}] and block.text == "projection " + digest(encoded(expected))
        assert self.role_reads == len(self.peer.application_receipts) == 1
        assert self.live.actions == (
            [("status", "session"), ("exchange", "session")] * 3
            + [("status", "cookie"), ("exchange", "cookie")] * 2
        )
        return dict(package=package, worker=binding[2], snapshot=binding[4],
                    unapproved_session_denied=True, passport_application_bound=True,
                    matched=[label for label, _ in CASES], denied=6, issued=len(self.issued),
                    chain=[item[0] for item in CHAIN], role_reads=self.role_reads,
                    shared_cookie_grant=True, direct_reopened_without_resubmission=True)


def main():
    if "--mode" in sys.argv:
        if "--current" not in sys.argv:
            raise ValueError("game token comparisons require --current")
        return native()
    parser = argparse.ArgumentParser(description=__doc__)
    add_core_archive_options(parser)
    for name in ("core", "native", "package", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--core-commit", required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--profile", choices=("genshin", "starrail"), required=True)
    args = parser.parse_args()
    args.source = GameSession.initial_login_source
    with tempfile.TemporaryDirectory(dir=ROOT / ".sayu-local") as folder:
        root = Path(folder)
        report = asyncio.run(check(args, root, GameSession(args, root)))
    report.update(reference=GameCookie.native_reference, core=args.core_commit, core_archive=args.core_archive_sha256,
                  native_sha256=sha256(args.native.read_bytes()).hexdigest())
    args.output.write_text(json.dumps(report, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
