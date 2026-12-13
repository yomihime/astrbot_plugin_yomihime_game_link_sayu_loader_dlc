"""Compare the public two-stage device API using a private synthetic owner.

Collect --mode native --mys-stored --profile genshin, then pass --native and
the frozen Core/DLC archive options to the loopback runner.
"""

import argparse
import asyncio
from contextlib import asynccontextmanager, closing
from functools import partial
from hashlib import sha256
import json
from pathlib import Path
import re
import runpy
import sqlite3
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fixture_role_ids import NOTE_DEVICE, NOTE_FP, NOTE_PROFILE
import mys_package_session_fixture as session
from mys_cookie_application_fixture import account_cookie_application, account_device
from mys_ledger_contract import Ledger, SEED
from current_reference import COMMIT, verified_cases
from player_delivery_contract import ROOT, add_core_archive_options, check


def digest(value):
    return sha256(value.encode("utf8")).hexdigest()


ACCOUNT = session.ACCOUNT
TOKEN = "fixture-device-session"
REF = "yglc1_" + digest("synthetic device exchange")
COOKIE = f"account_id={ACCOUNT};cookie_token={REF}"
POSTS = ["https://bbs-api.miyoushe.com/apihub/api/" + name for name in ("deviceLogin", "saveDevice")]
HEADERS = {
    "x-rpc-client_type": "2", "x-rpc-app_version": "2.102.1", "x-rpc-sys_version": "14",
    "x-rpc-device_id": NOTE_DEVICE, "x-rpc-device_fp": NOTE_FP, "x-rpc-channel": "miyousheluodi",
    "x-rpc-h265_supported": "1", "x-rpc-verify_key": "bll8iq97cem8", "User-Agent": "okhttp/4.9.3",
    "x-rpc-device_name": "Fixture ExampleModel", "x-rpc-device_model": "ExampleModel",
    "x-rpc-csm_source": "myself", "Referer": "https://app.mihoyo.com", "Host": "bbs-api.miyoushe.com",
}
BODY = {
    "app_version": "2.102.1", "device_id": NOTE_DEVICE,
    "device_name": "FixtureExampleModel", "os_version": "34", "platform": "Android",
}
STAGES = ("prepare", "malformed", "accepted", "reopened", "renew", "refused")
EXPECTED = {
    "prepare": "session confirmed", "renew": "session confirmed",
    "malformed": json.dumps(["bad", "PHK110", "14", "SKQ1.221119.001"]),
    "accepted": json.dumps([{"retcode": 0}, True]),
    "reopened": json.dumps([{"retcode": 0}, True]),
    "refused": json.dumps([-777, True]),
}


def message(stage):
    return "fixturedirect " + ("prepare" if stage == "renew" else stage) + " " + ACCOUNT


def native_main(*, script=__file__, cases=None, callbacks=()):
    import upstream_account_contract as runner

    def scenarios(key, stored):
        assert key in ("genshin", "starrail") and stored
        runpy.run_path(str(SEED))
        pairs = []
        grants = []

        def reply(method, url, headers, key, calls, *, params=None, body=None):
            if method == "GET":
                assert str(url) == "https://passport-api.mihoyo.com/account/auth/api/getCookieAccountInfoBySToken"
                assert params == {"uid": ACCOUNT, "stoken": TOKEN}
                assert headers["Cookie"] == f"stuid={ACCOUNT};stoken={TOKEN}"
                from mys_role_card_contract import application_constants

                device, fp = account_device(ACCOUNT)
                assert dict(headers) == {
                    **application_constants(False), "Cookie": f"stuid={ACCOUNT};stoken={TOKEN}",
                    "x-rpc-device_id": device, "x-rpc-device_fp": fp,
                }
                grants.append(True)
                calls.append("cookie")
                return {"retcode": 0, "data": {"uid": ACCOUNT, "cookie_token": REF}}
            index = POSTS.index(str(url))
            assert method == "POST" and str(url) == POSTS[index] and params is None
            observed = dict(headers)
            proof = observed.pop("DS")
            credential = f"stuid={ACCOUNT};stoken={TOKEN}" if cases is not None else COOKIE
            assert observed == {**HEADERS, "Cookie": credential} and proof
            registration = body["registration_id"]
            assert re.fullmatch("[a-f0-9]{19}", registration)
            assert list(body.items()) == [*BODY.items(), ("registration_id", registration)]
            pairs.append((proof, registration))
            if index:
                assert pairs[-1] == pairs[-2]
            code = -777 if len(grants) == 2 else 0
            calls.append(["device_save" if index else "device_login", code])
            return {"retcode": code}

        session.reply = reply
        session.handler_trace = partial(session.handler_trace, extra=("direct_device", *callbacks))
        if cases is not None:
            return cases
        return [
            ("seed", "A", "fixtureledgerrole " + ACCOUNT),
            *((stage, "A", message(stage)) for stage in STAGES),
        ]

    if "--current" not in sys.argv:
        raise ValueError("device comparisons require --current")
    session.scenarios = scenarios
    runner.__file__ = script
    runner.main(inherit_path=False, primary_adapter="test-platform-1")


class Device(Ledger):
    native_reference = COMMIT

    def __init__(self, root, profile="genshin", *, credential=COOKIE):
        super().__init__(profile, False)
        self.root = root
        self.source = "sayu_player_cn"
        self.calls = []
        self.test_uid = ACCOUNT
        self.seed = "fixtureledgerrole " + ACCOUNT
        self.mode = "wrong_application"
        profile = [
            "device-login-v1", NOTE_PROFILE, digest(credential), "POST", *POSTS, list(BODY.items()),
            sorted((k.lower(), v) for k, v in HEADERS.items()), ["shared-hex-19", "shared-passport-ds"],
        ]
        self.approval = {
            "session_sha256": digest(TOKEN), "fingerprint_sha256": digest(NOTE_FP),
            "profile_sha256": digest(json.dumps(profile, separators=(",", ":"))),
        }

    def player_policy(self, owner):
        from ygl_test_subject.services.player_delivery import PlayerDelivery
        from ygl_test_subject.services.player_source import PlayerReadPolicy, PlayerRoleQuery

        return PlayerReadPolicy(
            owner, self.source, "api-takumi-record.mihoyo.com",
            "/game_record/app/genshin/api/dailyNote", "account",
            PlayerRoleQuery("role_id", "server", (self.region,)),
            PlayerDelivery(
                "/game_record/card/wapi/getGameRecordCard", cookie_names=("account_id", "cookie_token"),
                proof_header="DS", exchange_path="/exchange", bind_cookie_application=True, device_enrollment=True, stored_device_profiles=True,
            ),
        )

    @asynccontextmanager
    async def external_peer(self, policy):
        from tests.fixtures.player_delivery import player_peer
        from tests.fixtures.player_exchange import LiveIssuer

        def issue(kind, selector, claims):
            assert claims["sub"] == ACCOUNT and claims["device_profile"] == self.approval
            grants = claims["exchange_inputs"]
            assert grants["cookie"] == [digest(TOKEN)]
            if kind == "cookie":
                assert selector == digest(TOKEN)
                self.calls.append(kind)
                return 0, REF, grants, digest(COOKIE)
            assert claims["credential_sha256"] == digest(COOKIE)
            assert selector == digest("device-profile-v1:" + digest(TOKEN) + ":" + self.approval["profile_sha256"])
            code = -777 if self.mode == "refused" else 0
            self.calls.append([kind, code])
            if self.mode == "unknown":
                issuer.unconfirmed = True
            return code, {
                "device_id": NOTE_DEVICE + ("x" if self.mode == "mismatch" else ""),
                "fingerprint": NOTE_FP, "seed_id": NOTE_DEVICE, "seed_time": "1700000000000",
            }, grants, digest(COOKIE)

        issuer = LiveIssuer(self.root / "issuer.sqlite", issue)
        async def interleave():
            if self.mode != "race" or self.calls[-1] != ["device_login", 0]:
                return
            state = sys.modules["sayu_player_fixture_state"]
            (owner,) = [v for k, v in state.identities.items() if k.endswith(":alice")]
            key = digest(json.dumps([owner["adapter_id"], owner["actor_id"]], ensure_ascii=True))
            db = self.root / "profile" / "orm" / (key + ".sqlite3")
            with closing(sqlite3.connect(db.as_uri() + "?mode=rw", uri=True)) as conn, conn:
                changed = conn.execute(
                    "UPDATE gsuser SET device_info=? WHERE mys_id=? AND device_info IS NULL",
                    (NOTE_PROFILE, ACCOUNT),
                )
                assert changed.rowcount == 1

        issuer.before_response = interleave
        async with player_peer(policy, configure_app=issuer.configure) as peer:
            yield peer

    def confirm(self, peer, sid):
        code = peer.confirm(sid, ACCOUNT, COOKIE.encode(), role=ACCOUNT, region=self.region)
        claims = peer.codes[code][1]
        claims["exchange_inputs"] = {"session": [], "cookie": [digest(TOKEN)]}
        claims["device_profile"] = self.approval
        account = ACCOUNT + "1" if self.mode == "wrong_application" else ACCOUNT
        claims["cookie_application_sha256"] = account_cookie_application(account)
        return code

    async def check_restart(self, command, enable, login, binding, package):
        async def compare(stage):
            before = len(self.messages)
            result = await command(message(stage))
            assert result.status.value == "success" and result.document.privacy.value == "private", stage
            assert self.route.status.value == "sent" and self.route.receipt is not None
            (rendered,) = self.messages[before:]
            assert rendered.text == "Sayu Loader\ngenshin\n" + EXPECTED[stage], stage

        async def renew():
            assert (await command("fixture-revoke")).status.value == "success"
            await login()
            await compare("renew")

        assert (await command(self.seed)).status.value == "success"
        assert (await command(message("prepare"))).status.value == "error"
        assert not self.calls
        assert (await command("fixture-revoke")).status.value == "success"
        self.mode = "accepted"
        await login()
        await compare("prepare")
        await compare("malformed")
        for altered in ("cookie", "device", "profile", "fp"):
            assert (await command(message(altered))).status.value == "error"
        assert (await command(message("accepted"), "bob")).status.value == "success"
        assert self.messages[-1].text.endswith("\nno private row")
        assert self.calls == ["cookie"]
        await compare("accepted")
        await enable(False)
        await enable(True)
        await compare("reopened")
        self.mode = "refused"
        await renew()
        await compare("refused")
        assert self.calls == [
            "cookie", ["device_login", 0], ["device_save", 0],
            "cookie", ["device_login", -777],
        ]
        self.mode = "race"
        await renew()
        before = len(self.calls)
        assert (await command(message("accepted"))).status.value == "error"
        assert self.calls[before:] == [["device_login", 0]]
        assert (await command(message("inspect"))).status.value == "success"
        assert self.messages[-1].text.endswith("\nchanged")
        for mode in ("mismatch", "unknown"):
            self.mode = mode
            await renew()
            before = len(self.calls)
            for _ in range(2):
                assert (await command(message("accepted"))).status.value == "error"
            assert self.calls[before:] == [["device_login", 0]]
        return dict(package=package, worker=binding[2], snapshot=binding[4], matched=list(STAGES),
                    owner_isolated=True, wrong_account_device_before_cookie=True, rejected_changes=4, stopped_before_save=["race", "mismatch", "unknown"],
                    calls=self.calls)


def main():
    if "--mode" in sys.argv:
        return native_main()
    parser = argparse.ArgumentParser(description=__doc__)
    add_core_archive_options(parser)
    for name in ("core", "package", "native", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--core-commit", required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--profile", choices=("genshin",), required=True)
    args = parser.parse_args()
    raw = args.native.read_bytes()
    rows = {row["case"]: row for row in verified_cases(raw, args.profile)}
    for stage in STAGES:
        row = rows[stage]
        assert row["input"] == message(stage) and row["adapter"] == "test-platform-1"
        assert not row["external_http"] and row["executed_handlers"] == ["<run_path>.direct_device"]
        code = -777 if stage == "refused" else 0
        calls = [["device_login", code]] if code else [["device_login", 0], ["device_save", 0]]
        if stage in ("prepare", "renew"):
            calls = ["cookie"]
        if stage == "malformed":
            calls = []
        assert row["http_details"] == calls
        (part,) = row["parts"]
        assert part["text"] == EXPECTED[stage]
    with tempfile.TemporaryDirectory(dir=ROOT / ".sayu-local") as folder:
        case = Device(Path(folder))
        args.source = case.source
        report = asyncio.run(check(args, Path(folder), case))
    report.update(native_sha256=sha256(raw).hexdigest(), core=args.core_commit,
                  core_archive=args.core_archive_sha256, reference=COMMIT)
    args.output.write_text(json.dumps(report, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
