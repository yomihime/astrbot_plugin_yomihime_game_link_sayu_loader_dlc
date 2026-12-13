"""Probe CN account token projection with native HTTP and an isolated SDK issuer."""

import argparse
import asyncio
from functools import partial
from hashlib import sha256
import json
from pathlib import Path
import re
import runpy
import shutil
import sys
import tempfile
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mys_package_session_fixture as session
from current_reference import COMMIT, verified_cases
from mys_ledger_contract import Ledger
from player_delivery_contract import ROOT, add_core_archive_options, check


PROBE = ROOT / "tests/player_fixture/cn_passport.py"
ACCOUNT = session.ACCOUNT
URL = "https://passport-api.mihoyo.com/account/ma-cn-session/app/exchange"
CASES = ("missing", "refused", "partial", "legacy", "complete")
HYP_CASES = ("hyp_missing", "hyp_refused", "hyp_invalid", "hyp_login", "hyp_automatic", "hyp_complete")
TICKET_URL = "https://passport-api.mihoyo.com/account/ma-cn-verifier/app/createAuthTicketByGameBiz"
LOGIN_URL = "https://passport-api.mihoyo.com/account/ma-cn-passport/app/loginByAuthTicket"


def digest(value):
    return sha256(value.encode("ascii")).hexdigest()


def request(case):
    return f"fixturepassport {case} {ACCOUNT}"


def reference(case, purpose):
    version = "" if case == "legacy" else "v2_"
    prefix = {"login": "ygll1_", "cookie": "yglc1_", "session": "ygls1_"}[purpose]
    return version + prefix + digest("test-only-" + case + purpose)


def hyp_reply(method, url, headers, key, calls, *, params=None, body=None):
    assert method == "POST" and not params and "Cookie" not in headers
    ticket = str(url) == TICKET_URL
    case = body["stoken"].removeprefix("v2_probe_") if ticket else body["ticket"].removeprefix("probe_")
    assert case in HYP_CASES
    device = headers["x-rpc-device_id"], headers["x-rpc-device_fp"]
    if case == "hyp_automatic":
        assert UUID(device[0]).version == 4 and re.fullmatch("[0-9a-f]{13}", device[1])
    else:
        assert device == ("test-device-id", "test-device-fp")
    if ticket:
        assert body == dict(game_biz="bbs_cn", stoken="v2_probe_" + case, uid=int(ACCOUNT), mid="probe_mid")
        assert headers["User-Agent"] == "HYPContainer/1.3.3.182"
        assert headers["x-rpc-app_id"] == "ddxf5dufpuyo" and headers["x-rpc-game_biz"] == "hyp_cn"
        hyp_reply.device = device
        calls.append("ticket")
        if case == "hyp_refused":
            return {"retcode": -777}
        return {"retcode": 0, "data": {} if case == "hyp_invalid" else {"ticket": "probe_" + case}}
    assert str(url) == LOGIN_URL and body == {"ticket": "probe_" + case}
    assert device == hyp_reply.device and headers["DS"] and UUID(headers["x-rpc-lifecycle_id"]).version == 4
    assert headers["User-Agent"] == "okhttp/4.9.3" and headers["x-rpc-app_id"] == "bll8iq97cem8"
    assert headers["x-rpc-device_name"] == ("OnePlus%20PHK110" if case == "hyp_automatic" else "Test%20Model")
    assert headers["x-rpc-sys_version"] == ("14" if case == "hyp_automatic" else "13")
    calls.append("login")
    if case == "hyp_login":
        return {"retcode": -778}
    return {"retcode": 0, "data": {
        "token": {"token": reference(case, "session")},
        "user_info": {} if case == "hyp_automatic" else {"aid": ACCOUNT, "mid": "issued_mid"},
    }}


def native(hyp):
    import upstream_account_contract as runner

    def scenarios(profile, stored):
        assert profile in ("genshin", "starrail") and stored
        runpy.run_path(str(PROBE))
        first = {}

        def reply(method, url, headers, key, calls, *, params=None, body=None):
            assert method == "POST" and str(url) == URL and not params
            token = body["src_token"]["token"]
            case = token.removeprefix("v2_probe_")
            assert case in CASES and token == "v2_probe_" + case
            kind = body["dst_token_type"]
            assert kind in (4, 2)
            assert body == {
                "src_token": {"token": token, "token_type": 1},
                "mid": "probe_mid" if kind == 4 else "issued_mid",
                "dst_token_type": kind,
            }
            device = headers["x-rpc-device_id"], headers["x-rpc-device_fp"]
            assert re.fullmatch("[a-f0-9]{16}", device[0])
            assert re.fullmatch("[a-f0-9]{13}", device[1])
            assert headers["x-rpc-app_version"] == "2.102.1" and headers["DS"]
            assert headers["User-Agent"] == "okhttp/4.9.3" and "Cookie" not in headers
            lifecycle = UUID(headers["x-rpc-lifecycle_id"])
            assert lifecycle.version == 4
            if kind == 4:
                first[case] = device, lifecycle
            else:
                assert first[case][0] == device and first[case][1] != lifecycle
            calls.append(kind)
            if case == "refused" or (case == "partial" and kind == 2):
                return {"retcode": -777}
            value = reference(case, "cookie" if kind == 4 else "login")
            return {"retcode": 0, "data": {
                "token": {"token": value}, "user_info": {"aid": ACCOUNT, "mid": "issued_mid"},
            }}

        session.reply = hyp_reply if hyp else reply
        session.handler_trace = partial(session.handler_trace, extra=("passport_probe",))
        return [(case, "A", request(case)) for case in (HYP_CASES if hyp else CASES)]

    if "--current" not in sys.argv:
        raise ValueError("passport comparison requires --current")
    session.scenarios = scenarios
    runner.__file__ = __file__
    runner.main(inherit_path=False, primary_adapter="test-platform-1", child_args=("--hyp",) if hyp else ())


def consent(case):
    """Build the approved application independently from the worker."""
    token = "v2_probe_" + case
    raw = f"stuid={ACCOUNT};stoken={token};mid=probe_mid"
    application = ["passport-cn-v1", "POST", URL, "2.102.1", digest(token), "probe_mid", [4, 2]]
    if case.startswith("hyp_"):
        device = ([None, None, "OnePlus", "PHK110", "14"] if case == "hyp_automatic"
                  else ["test-device-id", "test-device-fp", "Test", "Model", "13"])
        application = [
            "hyp-bbs-cn-v1", "POST", TICKET_URL, LOGIN_URL, "1.3.3.182",
            "2.102.1", digest(token), "probe_mid", *device,
        ]
    binding = [
        "cookie-application-v1", ACCOUNT, digest(raw),
        digest(json.dumps(application, separators=(",", ":"))),
    ]
    return digest(json.dumps(binding, separators=(",", ":")))


class Passport(Ledger):
    native_reference = COMMIT

    def __init__(self, root, profile, expected):
        super().__init__(profile, False)
        self.source = "sayu_player_cn"
        self.root = root
        self.expected = expected
        self.calls = []
        self.cases = list(expected)
        self.kind = "session" if self.cases[0] == "hyp_missing" else "cookie"
        self.selectors = {consent(k): k for k in self.cases[1:]}

    def test_plugin(self, generation):
        folder = generation / "fixture" / self.package
        folder.mkdir(parents=True)
        shutil.copyfile(PROBE, folder / "__init__.py")
        return folder.parent

    def player_policy(self, owner):
        from ygl_test_subject.services.player_delivery import PlayerDelivery, PlayerExchangeSchema
        from ygl_test_subject.services.player_source import PlayerReadPolicy, PlayerRoleQuery

        return PlayerReadPolicy(
            owner, self.source, "api-takumi-record.mihoyo.com",
            "/game_record/app/genshin/api/dailyNote", "account",
            PlayerRoleQuery("role_id", "server", (self.region,)),
            PlayerDelivery(
                "/game_record/card/wapi/getGameRecordCard", cookie_names=("account_id", "cookie_token"),
                proof_header="DS", exchange_path="/exchange",
                exchange_fields=PlayerExchangeSchema(
                    territory="cn", kind=self.kind, required=(self.kind,),
                    optional=("login",) if self.kind == "cookie" else (), account_alias=True,
                ),
            ),
        )

    def confirm(self, peer, sid):
        code = peer.confirm(sid, ACCOUNT, b"isolated-test-only", role=ACCOUNT, region=self.region)
        peer.codes[code][1].update(
            exchange_account_alias="issued_mid",
            exchange_inputs={"session": [], "cookie": [], **{self.kind: list(self.selectors)}},
        )
        return code

    def issue(self, kind, selector, claims):
        assert kind == self.kind and claims["sub"] == ACCOUNT
        case = self.selectors[selector]
        self.calls.append(case)
        if kind == "session":
            code = {"hyp_refused": -777, "hyp_invalid": -999, "hyp_login": -778}.get(case, 0)
            rows = [] if code else [dict(purpose=kind, reference=reference(case, kind), version=2)]
            alias = "issued_mid" if case == "hyp_complete" else None
            return (code, {"fields": rows, "account_alias": alias},
                    claims["exchange_inputs"], claims["credential_sha256"])
        if case == "refused":
            return -777, {"fields": [], "account_alias": None}, claims["exchange_inputs"], claims["credential_sha256"]
        purposes = ("cookie",) if case == "partial" else ("cookie", "login")
        rows = [
            dict(purpose=p, reference=reference(case, p), version=1 if case == "legacy" else 2)
            for p in purposes
        ]
        return (
            0, {"fields": rows, "account_alias": "issued_mid"}, claims["exchange_inputs"],
            digest(f"account_id={ACCOUNT};cookie_token={reference(case, 'cookie')}"),
        )

    def external_peer(self, policy):
        from tests.fixtures.player_delivery import player_peer
        from tests.fixtures.player_exchange import LiveIssuer

        self.issuer = LiveIssuer(self.root / "issuer.sqlite", self.issue)
        return player_peer(policy, configure_app=self.issuer.configure)

    async def check_restart(self, command, enable, login, binding, package):
        for case in self.cases:
            if case in ("legacy", "hyp_automatic"):
                await enable(False)
                await enable(True)
            count = len(self.messages)
            result = await command(request(case))
            assert result.status.value == "success" and result.document.privacy.value == "private", case
            assert self.route.status.value == "sent" and self.route.receipt is not None
            (rendered,) = self.messages[count:]
            assert rendered.text == f"Sayu Loader\n{self.key}\n" + self.expected[case], case
        assert self.calls == self.cases[1:]
        assert (await command(request(self.cases[-1]), "bob")).status.value == "error"
        assert (await command(request("hyp_unapproved" if self.kind == "session" else "unapproved"))).status.value == "error"
        assert self.calls == self.cases[1:]
        return dict(package=package, worker=binding[2], snapshot=binding[4],
                    matched=self.cases, issuer_calls=self.calls, isolated=True)


def main():
    hyp = "--hyp" in sys.argv
    if hyp:
        sys.argv.remove("--hyp")
    if "--mode" in sys.argv:
        return native(hyp)
    parser = argparse.ArgumentParser(description=__doc__)
    add_core_archive_options(parser)
    for name in ("core", "package", "native", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--core-commit", required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--profile", choices=("genshin", "starrail"), required=True)
    args = parser.parse_args()
    raw = args.native.read_bytes()
    rows = verified_cases(raw, args.profile)
    expected = {}
    cases = HYP_CASES if hyp else CASES
    for case, row in zip(cases, rows, strict=True):
        assert row["case"] == case and row["input"] == request(case)
        assert row["actor"] == "A" and row["adapter"] == "test-platform-1"
        assert row["executed_handlers"] == ["<run_path>.passport_probe"] and not row["external_http"]
        calls = ({"hyp_missing": [], "hyp_refused": ["ticket"], "hyp_invalid": ["ticket"]}
                 .get(case, ["ticket", "login"]) if hyp else {"missing": [], "refused": [4]}.get(case, [4, 2]))
        assert row["http_details"] == calls, case
        (part,) = row["parts"]
        expected[case] = part["text"]
    assert expected[cases[0]] == "-100" and expected[cases[1]] == "-777"
    if hyp:
        assert expected["hyp_invalid"] == "-999" and expected["hyp_login"] == "-778"
    assert len(set(expected.values())) == len(cases)
    with tempfile.TemporaryDirectory(dir=ROOT / ".sayu-local") as folder:
        scenario = Passport(Path(folder), args.profile, expected)
        args.source = scenario.source
        report = asyncio.run(check(args, Path(folder), scenario))
    report.update(native_sha256=sha256(raw).hexdigest(), core=args.core_commit,
                  core_archive=args.core_archive_sha256, reference=COMMIT)
    args.output.write_text(json.dumps(report, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
