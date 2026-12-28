"""Compare activity and fixed GET readers in an isolated player store.

Use --mode native with --mys-stored (CN) or --mys-session (OS).
For activity select --operation info or home. For fixed GET use one --case
per process and pass --current to both sides when comparing 0.13.0.
"""

import json
import sys
from dataclasses import replace
from hashlib import sha256
from urllib.parse import urlsplit

from contracts.delivery.player_delivery_contract import ROOT
from contracts.mys.mys_ledger_contract import GAMES, REFUSAL, Ledger
from contracts.mys.mys_role_card_contract import application_constants
from contracts.mys.player import check_role_read, compare_player, native_probe, native_text, restart
from contracts.support.reference import COMMIT, verified_cases, verified_receipt

STAGES = ("success", "refusal", "malformed", "reopened")
RESOURCES = {
    ("genshin", False): ("api-takumi.mihoyo.com", "luna/hk4e", "e202311201442471"),
    ("genshin", True): ("sg-hk4e-api.hoyolab.com", "sol", "e202102251931481"),
    ("starrail", False): ("api-takumi.mihoyo.com", "luna", "e202304121516551"),
    ("starrail", True): ("sg-public-api.hoyolab.com", "luna/os", "e202303301540311"),
}


class RestartedRead(Ledger):
    async def authorize_owner(self, command, login):
        assert (await command(self.command)).status.value == "error"
        assert not self.peer.receipts
        assert (await command("fixture-revoke")).status.value == "success"
        self.wrong_role = False
        await login()

    def check_reads(self, index):
        assert self.reads == index
        assert [r[0] for r in self.peer.receipts] == ["material", "resource"] * index

    async def revoke(self, command, count, *, check_other=True):
        # Even global UID lookups must stay in the caller's partition.
        if check_other:
            assert await self.command_text(command, self.command, "bob") == "-51"
        assert (await command("fixture-revoke")).status.value == "success"
        assert (await command(self.command)).status.value == "error"
        assert len(self.peer.receipts) == count * 2


class Activity(RestartedRead):
    native_reference = COMMIT

    def __init__(self, key, overseas, operation):
        super().__init__(key, overseas)
        self.operation = operation
        self.forward_role = operation == "info"
        self.forward_proof = overseas
        self.device = overseas or self.forward_role
        self.request_id = False
        self.host, base, activity = RESOURCES[key, overseas]
        self.role_path = f"/event/{base}/{operation}"
        self.role_keys = ("uid", "region") if self.forward_role else ()
        self.role_arguments = (("act_id", activity), ("lang", "zh-cn"))
        self.query = dict(self.role_arguments)
        if self.forward_role:
            self.query.update(uid=self.test_uid, region=self.region)
        self.constants = application_constants(True) if overseas else {
            "x-rpc-signgame": "hk4e" if key == "genshin" else "hkrpg",
            "Origin": "https://act.mihoyo.com",
            "Referer": "https://act.mihoyo.com/",
            "X-Requested-With": "com.mihoyo.hyperion",
            "User-Agent": application_constants(False)["User-Agent"],
        }
        self.source = f"sayu_{self.prefix}_{operation}_{'os' if overseas else 'cn'}"
        self.command = f"fixtureactivity {operation} {self.prefix} {self.test_uid}"

    def response(self):
        stage = STAGES[self.reads]
        self.reads += 1
        if stage == "refusal":
            return {"retcode": -777, "data": None}
        if stage == "malformed":
            return {"retcode": 0}
        return {"retcode": 0, "data": {"reader": self.operation, "index": self.reads}}

    async def check_restart(self, command, enable, login, binding, digest):
        async def compare(label):
            assert await self.command_text(command, self.command) == self.expected[label], label

        await compare("missing")
        assert (await command(self.seed)).status.value == "success"
        await self.authorize_owner(command, login)
        for index, stage in enumerate(STAGES, 1):
            if stage == "reopened":
                await restart(enable)
            await compare(stage)
            self.check_reads(index)
        await self.revoke(command, len(STAGES))
        return dict(package=digest, worker=binding[2], snapshot=binding[4],
                    profile=self.key, source=self.source, reads=self.reads, compared=list(self.expected),
                    role_on_wire=self.forward_role, proof_on_wire=self.forward_proof,
                    device_on_wire=self.device, wrong_role_reads=0, other_reads=0, revoked_reads=0)


def native_main():
    if "--current" not in sys.argv:
        sys.argv.append("--current")

    def scenarios(key, stored):
        cases = [Activity(key, not stored, operation) for operation in ("info", "home")]

        def provider(method, url, *args, **kwargs):
            (probe,) = [case for case in cases if case.role_path == urlsplit(str(url)).path]
            return probe.native(method, url, *args, **kwargs)

        return provider, [
            *((case.operation + "-missing", "A", case.command) for case in cases),
            ("seed", "A", cases[0].seed),
            *((case.operation + "-" + stage, "A", case.command) for case in cases for stage in STAGES),
        ]

    native_probe(scenarios, ("read_activity",), isolated=False)


def prepare_player(args, raw, folder):
    rows = {r["case"]: r for r in verified_cases(raw, args.profile)}
    overseas = rows[args.operation + "-success"]["http_details"][0]["overseas"]
    case = Activity(args.profile, overseas, args.operation)
    case.expected = {}
    for index, stage in enumerate(("missing", *STAGES)):
        row = rows[args.operation + "-" + stage]
        assert row["input"] == case.command and not row["external_http"]
        assert row["executed_handlers"] == ["<run_path>.read_activity"]
        check_role_read(row, case, index or None)
        (part,) = row["parts"]
        case.expected[stage] = part["text"]
    assert [json.loads(value) for value in case.expected.values()] == [
        -51, {"index": 1, "reader": args.operation}, -777,
        {"missing": "data"}, {"index": 4, "reader": args.operation},
    ]
    return case, case.source


def run_case(parser):
    parser.add_argument("--operation", choices=("info", "home"), required=True)
    compare_player(
        parser, native_main, prepare_player, profiles=GAMES,
        reference=COMMIT, directory=ROOT,
    )


class FixedGet(RestartedRead):
    role_json = {"need_detail": True}
    schedule = {"start_time": "1767225600", "end_time": "1767312000"}
    empty_record = {"data": [{"schedule": schedule, "single": {"best": None}}]}

    def __init__(self, overseas, case, *, current):
        super().__init__("genshin", overseas, current=current)
        self.forward_proof = case.startswith("signed")
        self.refusal = case.endswith("error")
        self.request_id = False
        self.host = "bbs-api-os.hoyolab.com" if overseas else "api-takumi-record.mihoyo.com"
        self.constants = application_constants(overseas and self.forward_proof, current=current)
        self.role_keys = ("role_id", "server")
        self.role_arguments = ()
        self.body = dict(role_id=self.test_uid, server=self.region, need_detail=True)
        prefix = "/game_record/" if overseas and self.forward_proof else "/game_record/app/"
        self.role_path = prefix + "genshin/api/hard_challenge"
        client = "hard" if self.forward_proof else "app_hard"
        self.source = f"sayu_gs_{client}_{'os' if overseas else 'cn'}"
        self.command = "fixturehard " + self.test_uid if self.forward_proof else "gs幽境危战"

    def response(self):
        self.reads += 1
        if self.refusal:
            return {"retcode": REFUSAL, "data": None}
        return {"retcode": 0, "data": self.empty_record}

    def headers(self, headers):
        # The native probe observes kwargs before aiohttp encodes JSON.
        if "Content-Type" in headers:
            assert headers["Content-Type"] == "application/json"
            assert headers["Cache-Control"] == "no-store"
        super().headers({k: v for k, v in headers.items() if k.lower() not in ("cache-control", "content-type")})

    def native(self, method, url, headers, key, calls, *, params=None, body=None):
        location = urlsplit(str(url))
        assert key == self.key and method == "GET" and params is None
        assert location.hostname == self.host and location.path == self.role_path and not location.query
        assert body == self.body and body["need_detail"] is True
        self.headers(headers)
        calls.append(dict(path=self.role_path, overseas=self.overseas, json=body, method=method,
                          signed=self.forward_proof, checked_application=True))
        return self.response()

    def player_policy(self, owner):
        from ygl_test_subject.services.player_source import PlayerRoleBody

        return replace(super().player_policy(owner), role_body=PlayerRoleBody(get_flags=(("need_detail", True),)))

    def confirm(self, peer, session_id):
        peer.role_json = self.role_json
        peer.role_json_method = "GET"
        return super().confirm(peer, session_id)

    async def check_restart(self, command, enable, login, binding, digest):
        assert (await command(self.seed)).status.value == "success"
        await enable(False)
        self.seeding = self.forward_proof
        await enable(True)
        if not self.forward_proof:
            assert (await command(self.bind)).status.value == "success"
        await self.authorize_owner(command, login)
        for index in (1, 2):
            if index == 2:
                await restart(enable)
            assert await self.command_text(command, self.command) == self.text
            self.check_reads(index)
        await self.revoke(command, 2, check_other=self.forward_proof)
        return dict(package=digest, worker=binding[2], snapshot=binding[4], source=self.source,
                    signed=self.forward_proof, refusal=self.refusal, matched=True, reads=self.reads,
                    wrong_role_reads=0, revoked_reads=0, reopened=True,
                    output_sha256=sha256(self.text.encode()).hexdigest())


def fixed_native(variant):
    def scenarios(key, stored):
        assert key == "genshin"
        case = FixedGet(not stored, variant, current="--current" in sys.argv)
        return case.native, [("bind", "A", case.bind), ("seed", "A", case.seed), (variant, "A", case.command)]

    native_probe(scenarios, ("send_hard_abyss_info", "read_fixed_json"), child_args=("--case", variant))


def run_fixed_get(parser):
    parser.add_argument("--case", choices=("direct", "direct-error", "signed", "signed-error"), required=True)
    if any(arg == "--mode" or arg.startswith("--mode=") for arg in sys.argv[1:]):
        args, sys.argv[1:] = parser.parse_known_args()
        return fixed_native(args.case)
    compare_player(parser, fixed_native, prepare_fixed, profiles=("genshin",), current=True, directory=ROOT)


def prepare_fixed(args, raw, folder):
    observed = verified_receipt(raw, args.profile, current=args.current)
    assert not observed["lifecycle"]["logged_errors"]
    (row,) = [row for row in observed["cases"] if row["case"] == args.case]
    (request,) = row["http_details"]
    case = FixedGet(request["overseas"], args.case, current=args.current)
    assert request["signed"] is case.forward_proof and request["json"]["need_detail"] is True
    expected = dict(
        path=case.role_path, overseas=case.overseas, json=case.body,
        method="GET", signed=case.forward_proof, checked_application=True,
    )
    handler = (
        "<run_path>.read_fixed_json" if case.forward_proof
        else "plugins.GenshinUID.GenshinUID.genshinuid_hard_challenge.send_hard_abyss_info"
    )
    case.text = native_text(row, case.command, handler, [expected])
    if case.forward_proof:
        assert json.loads(case.text) == (REFUSAL if case.refusal else case.empty_record)
    else:
        assert (str(REFUSAL) if case.refusal else "你还没有挑战过") in case.text
    return case, case.source
