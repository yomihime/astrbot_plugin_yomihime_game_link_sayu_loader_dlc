"""Compare read-only activity APIs in the same test plugin and isolated player store.

Use the native flags from mys_ledger_contract.py for both readers in one run.
On Core select --operation info or home and provide the native report.
"""

import argparse
import asyncio
from functools import partial
from hashlib import sha256
import json
from pathlib import Path
import runpy
import sys
import tempfile
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from mys_ledger_contract import Ledger, SEED, GAMES
from current_reference import COMMIT, verified_cases
from mys_role_card_contract import application_constants
import mys_package_session_fixture as session
from player_delivery_contract import ROOT, add_core_archive_options, check


STAGES = ("success", "refusal", "malformed", "reopened")
RESOURCES = {
    ("genshin", False): ("api-takumi.mihoyo.com", "luna/hk4e", "e202311201442471"),
    ("genshin", True): ("sg-hk4e-api.hoyolab.com", "sol", "e202102251931481"),
    ("starrail", False): ("api-takumi.mihoyo.com", "luna", "e202304121516551"),
    ("starrail", True): ("sg-public-api.hoyolab.com", "luna/os", "e202303301540311"),
}


class Activity(Ledger):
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
            before = len(self.messages)
            result = await command(self.command)
            assert result.status.value == "success", (label, result.status.value)
            assert result.document.privacy.value == "private"
            assert self.route.status.value == "sent" and self.route.receipt is not None
            (payload,) = self.messages[before:]
            assert payload.text == f"Sayu Loader\n{self.key}\n{self.expected[label]}"
            assert not payload.resource_ids

        await compare("missing")
        assert (await command(self.seed)).status.value == "success"
        assert (await command(self.command)).status.value == "error"
        assert not self.peer.receipts
        assert (await command("fixture-revoke")).status.value == "success"
        self.wrong_role = False
        await login()
        for index, stage in enumerate(STAGES, 1):
            if stage == "reopened":
                await enable(False)
                await enable(True)
            await compare(stage)
            assert self.reads == index
            assert [r[0] for r in self.peer.receipts] == ["material", "resource"] * index
        # The native ORM looks up a supplied UID globally. The loader must
        # keep the same lookup inside the caller's own private partition.
        other = await command(self.command, "bob")
        assert other.status.value == "success"
        assert self.messages[-1].text == f"Sayu Loader\n{self.key}\n-51"
        assert (await command("fixture-revoke")).status.value == "success"
        assert (await command(self.command)).status.value == "error"
        assert len(self.peer.receipts) == len(STAGES) * 2
        return dict(package=digest, worker=binding[2], snapshot=binding[4],
                    profile=self.key, source=self.source, reads=self.reads, compared=list(self.expected),
                    role_on_wire=self.forward_role, proof_on_wire=self.forward_proof,
                    device_on_wire=self.device, wrong_role_reads=0, other_reads=0, revoked_reads=0)


def native_main():
    import upstream_account_contract as contract

    if "--current" not in sys.argv:
        sys.argv.append("--current")

    def scenarios(key, stored):
        runpy.run_path(str(SEED))
        cases = [Activity(key, not stored, operation) for operation in ("info", "home")]

        def provider(method, url, *args, **kwargs):
            (probe,) = [case for case in cases if case.role_path == urlsplit(str(url)).path]
            return probe.native(method, url, *args, **kwargs)

        session.reply = provider
        session.handler_trace = partial(session.handler_trace, extra=("read_activity",))
        return [
            *((case.operation + "-missing", "A", case.command) for case in cases),
            ("seed", "A", cases[0].seed),
            *((case.operation + "-" + stage, "A", case.command) for case in cases for stage in STAGES),
        ]

    session.scenarios = scenarios
    contract.__file__ = __file__
    contract.main()


def main():
    if "--mode" in sys.argv:
        return native_main()
    parser = argparse.ArgumentParser(description=__doc__)
    add_core_archive_options(parser)
    for name in ("core", "package", "native", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--core-commit", required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--profile", choices=GAMES, required=True)
    parser.add_argument("--operation", choices=("info", "home"), required=True)
    args = parser.parse_args()
    raw = args.native.read_bytes()
    rows = {r["case"]: r for r in verified_cases(raw, args.profile)}
    overseas = rows[args.operation + "-success"]["http_details"][0]["overseas"]
    case = Activity(args.profile, overseas, args.operation)
    case.expected = {}
    for index, stage in enumerate(("missing", *STAGES)):
        row = rows[args.operation + "-" + stage]
        assert row["input"] == case.command and not row["external_http"]
        assert row["executed_handlers"] == ["<run_path>.read_activity"]
        if index:
            (request,) = row["http_details"]
            assert request["checked_application"] and request["sequence"] == index
            assert request["path"] == case.role_path and request["query"] == case.query
        else:
            assert not row["http_details"]
        (part,) = row["parts"]
        case.expected[stage] = part["text"]
    assert [json.loads(value) for value in case.expected.values()] == [
        -51, {"index": 1, "reader": args.operation}, -777,
        {"missing": "data"}, {"index": 4, "reader": args.operation},
    ]
    args.source = case.source
    with tempfile.TemporaryDirectory(dir=ROOT) as folder:
        report = asyncio.run(check(args, Path(folder), case))
    report.update(reference=COMMIT, native_sha256=sha256(raw).hexdigest(), core=args.core_commit,
                  core_archive=args.core_archive_sha256)
    args.output.write_text(json.dumps(report, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
