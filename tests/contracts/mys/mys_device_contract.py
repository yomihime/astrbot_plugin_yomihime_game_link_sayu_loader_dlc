"""Compare the public two-stage device API using a private synthetic owner.

Collect --mode native --mys-stored --profile genshin, then pass --native and
the frozen Core/DLC archive options to the loopback runner.
"""

import json
import re
import sqlite3
import sys
from contextlib import asynccontextmanager, closing

from contracts.support.host_fixture import private_text
from contracts.mys import mys_package_session_fixture as session
from contracts.mys.fixture_role_ids import NOTE_DEVICE, NOTE_FP, NOTE_PROFILE
from contracts.mys.mys_exchange_arguments_contract import account_cookie_application, account_device
from contracts.mys.mys_ledger_contract import Ledger
from contracts.mys.player import actor_database, compare_player, digest, native_probe, native_text, restart
from contracts.support.reference import COMMIT, verified_cases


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


def native_main(*, cases=None, callbacks=()):
    def scenarios(key, stored):
        assert key in ("genshin", "starrail") and stored
        pairs = []
        grants = []

        def reply(method, url, headers, key, calls, *, params=None, body=None):
            if method == "GET":
                assert str(url) == "https://passport-api.mihoyo.com/account/auth/api/getCookieAccountInfoBySToken"
                assert params == {"uid": ACCOUNT, "stoken": TOKEN}
                assert headers["Cookie"] == f"stuid={ACCOUNT};stoken={TOKEN}"
                from contracts.mys.mys_role_card_contract import application_constants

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

        if cases is not None:
            return reply, cases
        return reply, [
            ("seed", "A", "fixtureledgerrole " + ACCOUNT),
            *((stage, "A", message(stage)) for stage in STAGES),
        ]

    if "--current" not in sys.argv:
        raise ValueError("device comparisons require --current")
    native_probe(scenarios, ("direct_device", *callbacks))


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
            db, _, _ = actor_database(self.root / "profile")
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
            assert await self.command_text(command, message(stage)) == EXPECTED[stage], stage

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
        assert await self.command_text(command, message("accepted"), "bob") == "no private row"
        assert self.calls == ["cookie"]
        await compare("accepted")
        await restart(enable)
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
        assert await self.command_text(command, message("inspect")) == "changed"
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


def device_requests(stage, *, binding=False):
    if stage in ("prepare", "renew", "again"):
        return ["cookie"]
    if stage in ("accepted", "shared") or (stage == "reopened" and not binding):
        return [["device_login", 0], ["device_save", 0]]
    if stage == "refused":
        return [["device_login", -777]]
    return []


def prepare_player(args, raw, folder):
    rows = {row["case"]: row for row in verified_cases(raw, args.profile)}
    for stage in STAGES:
        text = native_text(rows[stage], message(stage), "<run_path>.direct_device", device_requests(stage))
        assert text == EXPECTED[stage], stage
    case = Device(folder)
    return case, case.source


def run_case(parser):
    compare_player(parser, native_main, prepare_player, profiles=("genshin",), reference=COMMIT)


def device_command(prefix, camel=False):
    data = {"fp": NOTE_FP, "deviceId" if camel else "device_id": NOTE_DEVICE,
            "deviceInfo" if camel else "device_info": NOTE_PROFILE}
    return prefix + " " + json.dumps(data, separators=(",", ":"))


CASES = [
    ("profile_empty", "A", "fixtureprofile read"),
    ("profile_create", "A", "fixtureprofile First"),
    ("profile_update", "A", "fixtureprofile Second"),
    ("profile_check", "A", "fixtureprofile read"),
    ("profile_other", "B", "fixtureprofile read"),
    ("aliases", "A", message("aliases")),
    ("invalid", "A", "core设备登录 {"),
    ("empty", "B", device_command("mys设备登陆", True)),
    ("empty_read", "B", message("stored")),
    ("seed", "A", "fixtureledgerrole " + ACCOUNT),
    ("prepare", "A", message("prepare")),
    ("rotate", "A", message("rotate")),
    ("accepted", "A", device_command("core绑定设备")),
    ("saved", "A", message("stored")),
    ("renew", "A", message("renew")),
    ("replace", "A", message("rotate")),
    ("refused", "A", device_command("mys绑定设备", True)),
    ("reopened", "A", message("stored")),
    ("other", "B", message("stored")),
    ("share", "A", message("share")),
    ("again", "A", message("renew")),
    ("old", "A", message("rotate")),
    ("shared", "A", device_command("core设备登录", True)),
    ("both", "A", message("both")),
    ("isolated", "B", message("both")),
]
HANDLER = "gsuid_core.buildin_plugins.core_command.user_login.send_add_device_msg"


def baseline(raw, profile):
    rows = verified_cases(raw, profile)
    expected = {}
    for (label, actor, text), row in zip(CASES, rows, strict=True):
        assert row["case"] == label and row["actor"] == actor
        assert row["input"] == text and row["adapter"] == "test-platform-1"
        assert not row["external_http"]
        if label in ("share", "again", "old", "shared", "both", "isolated"):
            credentials = row["state"]["credential_rows"]
            assert len(credentials) == 2 and all(r[0] == "A" for r in credentials)
            assert sum(r[1] is None for r in credentials) == int(profile == "starrail")
        if label in ("accepted", "refused", "invalid", "empty", "shared"):
            assert row["executed_handlers"] == [HANDLER], label
        elif label.startswith("profile_"):
            assert row["executed_handlers"] == ["<run_path>.profile_settings"], label
        elif label != "seed":
            assert row["executed_handlers"] == ["<run_path>.direct_device"], label
        requests = device_requests(label, binding=True)
        # Native submits one pair per row. Core reuses confirmed receipts
        # for the second identical operation within a single grant.
        assert row["http_details"] == requests * (2 if label == "shared" else 1), label
        (part,) = row["parts"]
        expected[label] = (part["text"], requests)
    assert expected["invalid"][0] == "绑定格式错误..."
    assert all(expected[k][0] == "设备绑定成功!" for k in ("accepted", "shared"))
    assert "还没有绑定Cookie/Stoken" in expected["empty"][0]
    assert "retcode=-777" in expected["refused"][0]
    assert expected["saved"][0] == expected["reopened"][0] == "stored device matched"
    assert expected["empty_read"][0] == expected["other"][0] == "no private row"
    assert expected["aliases"][0] == "device fields matched"
    assert expected["share"][0] == "second role added"
    assert expected["both"][0] == "two roles matched"
    assert expected["isolated"][0] == "no private row"
    assert expected["profile_empty"][0] == expected["profile_other"][0] == "no profile"
    assert expected["profile_create"][0] == "profile First ja"
    assert expected["profile_update"][0] == expected["profile_check"][0] == "profile Second ja"
    return expected


class Binding(Device):
    def __init__(self, root, profile, expected):
        super().__init__(root, profile, credential=f"stuid={ACCOUNT};stoken={TOKEN}")
        self.mode = "accepted"
        self.expected = expected

    async def check_restart(self, command, enable, login, binding, package):
        async def authorize(mode):
            self.mode = mode
            assert (await command("fixture-revoke")).status.value == "success"
            await login()

        for label, actor, text in CASES:
            if label == "renew":
                await authorize("refused")
            if label == "again":
                await authorize("shared")
            if label in ("saved", "reopened", "both", "profile_check"):
                await restart(enable)
            before = len(self.calls)
            count = len(getattr(self, "deliveries", self.messages))
            result = await command(text, "alice" if actor == "A" else "bob")
            assert self.route.status.value == "sent" and self.route.receipt is not None
            reply, requests = self.expected[label]
            if hasattr(result, "command_reply"):
                assert len(self.deliveries) == count + 1
                assert private_text(result) == reply, label
            else:
                assert result.status.value == "success" and result.document.privacy.value == "private", label
                (rendered,) = self.messages[count:]
                assert rendered.text == f"Sayu Loader\n{self.key}\n" + reply, label
            assert self.calls[before:] == requests, label

        # Prove this exact session can reuse the confirmed result before
        # changing any sibling. A denied Cookie selector proves nothing here.
        before = len(self.calls)
        assert private_text(await command(message("session"))).endswith(json.dumps([{"retcode": 0}, True]))
        assert len(self.calls) == before
        for action in ("subject", "different", "missing"):
            assert (await command(message(action))).status.value == "success", action
            assert (await command(message("session"))).status.value == "error", action
            assert (await command(message("restore"))).status.value == "success"
        assert len(self.calls) == before

        # Race the other role, never the one used for the direct API call.
        await authorize("race")
        assert (await command(message("prepare"))).status.value == "success"
        assert (await command(message("secondary"))).status.value == "success"
        before = len(self.calls)
        assert (await command(message("session"))).status.value == "error"
        assert self.calls[before:] == [["device_login", 0]]
        assert private_text(await command(message("both"))) == "two roles matched"

        # A lost confirmation must not become an upstream success message.
        # The upstream implementation has already written the local row by then.
        await authorize("unknown")
        assert (await command(message("prepare"))).status.value == "success"
        assert (await command(message("rotate"))).status.value == "success"
        start = len(self.calls)
        for attempt in range(2):
            if attempt:
                await restart(enable)
            reply = await command(device_command("core设备登陆"))
            assert reply.status.value == "error"
            assert len(self.calls) == start + 1 and self.calls[-1] == ["device_login", 0]
            assert private_text(await command(message("both"))) == "two roles matched"
        return dict(
            package=package, worker=binding[2], snapshot=binding[4],
            matched=[step[0] for step in CASES], profile=self.key,
            empty_and_refused_match=True, owner_isolated=True,
            confirmed_pairs=2, refused_before_save=True, unknown_login_attempts=1, unknown_saves=0,
            shared_native_pairs=2, shared_issuer_pairs=1, denied_conflicts=3,
            secondary_change_stopped_save=True,
            written_before_exchange=True,
        )


def prepare_binding(args, raw, folder):
    case = Binding(folder, args.profile, baseline(raw, args.profile))
    return case, case.source


def run_device_binding(parser):
    def collect():
        return native_main(cases=CASES, callbacks=("send_add_device_msg", "profile_settings"))

    compare_player(parser, collect, prepare_binding, reference=COMMIT)
