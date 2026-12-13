"""Compare cold role reads in GsCore and the sealed worker through Core TLS.

Use --mode native --profile genshin, --mys-stored (CN) or --mys-session
(OS), and one --case per process. Separate runs keep native gs_cache from
sharing the two clients' same-named methods or caching an earlier error.
"""

import argparse
import asyncio
from dataclasses import replace
from functools import partial
from hashlib import sha256
import json
from pathlib import Path
import runpy
import sys
import tempfile
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mys_package_session_fixture as session
from mys_ledger_contract import Ledger, REFUSAL, SEED
from mys_role_card_contract import application_constants
from player_delivery_contract import ROOT, add_core_archive_options, check


class FixedGet(Ledger):
    role_json = {"need_detail": True}
    schedule = {"start_time": "1767225600", "end_time": "1767312000"}
    empty_record = {"data": [{"schedule": schedule, "single": {"best": None}}]}

    def __init__(self, overseas, case):
        super().__init__("genshin", overseas)
        self.forward_proof = case.startswith("signed")
        self.refusal = case.endswith("error")
        self.request_id = False
        self.host = "bbs-api-os.hoyolab.com" if overseas else "api-takumi-record.mihoyo.com"
        self.constants = application_constants(overseas and self.forward_proof)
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
        assert (await command(self.command)).status.value == "error"
        assert not self.peer.receipts
        assert (await command("fixture-revoke")).status.value == "success"
        self.wrong_role = False
        await login()
        for index in (1, 2):
            if index == 2:
                await enable(False)
                await enable(True)
            before = len(self.messages)
            result = await command(self.command)
            assert result.status.value == "success", result.status.value
            assert result.document.privacy.value == "private"
            assert self.route.status.value == "sent" and self.route.receipt is not None
            (rendered,) = self.messages[before:]
            assert rendered.text == f"Sayu Loader\n{self.key}\n{self.text}" and not rendered.resource_ids
            assert self.reads == index
            assert [r[0] for r in self.peer.receipts] == ["material", "resource"] * index
        if self.forward_proof:
            assert (await command(self.command, "bob")).status.value == "success"
            assert self.messages[-1].text == "Sayu Loader\ngenshin\n-51"
        assert (await command("fixture-revoke")).status.value == "success"
        assert (await command(self.command)).status.value == "error"
        assert len(self.peer.receipts) == 4
        return dict(package=digest, worker=binding[2], snapshot=binding[4], source=self.source,
                    signed=self.forward_proof, refusal=self.refusal, matched=True, reads=self.reads,
                    wrong_role_reads=0, revoked_reads=0, reopened=True,
                    output_sha256=sha256(self.text.encode()).hexdigest())


def native_main(variant):
    import upstream_account_contract as contract

    def scenarios(key, stored):
        assert key == "genshin"
        runpy.run_path(str(SEED))
        case = FixedGet(not stored, variant)
        session.reply = case.native
        session.handler_trace = partial(session.handler_trace, extra=("send_hard_abyss_info", "read_fixed_json"))
        return [("bind", "A", case.bind), ("seed", "A", case.seed), (variant, "A", case.command)]

    session.scenarios = scenarios
    contract.__file__ = __file__
    contract.main(inherit_path=False, primary_adapter="test-platform-1", child_args=("--case", variant))


def main():
    parser = argparse.ArgumentParser(description=__doc__, add_help=False)
    parser.add_argument("--case", choices=("direct", "direct-error", "signed", "signed-error"), required=True)
    if "--mode" in sys.argv:
        args, sys.argv[1:] = parser.parse_known_args()
        return native_main(args.case)
    add_core_archive_options(parser)
    for name in ("core", "package", "native", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--core-commit", required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--profile", choices=("genshin",), required=True)
    args = parser.parse_args()
    raw = args.native.read_bytes()
    observed = json.loads(raw)
    assert not observed["lifecycle"]["logged_errors"]
    (row,) = [row for row in observed["cases"] if row["case"] == args.case]
    assert row["adapter"] == "test-platform-1"
    (request,) = row["http_details"]
    case = FixedGet(request["overseas"], args.case)
    assert row["input"] == case.command and not row["external_http"]
    assert request["checked_application"] and request["method"] == "GET"
    assert request["signed"] is case.forward_proof and request["path"] == case.role_path
    assert request["json"] == case.body and request["json"]["need_detail"] is True
    assert row["executed_handlers"] == [
        "<run_path>.read_fixed_json" if case.forward_proof
        else "plugins.GenshinUID.GenshinUID.genshinuid_hard_challenge.send_hard_abyss_info"
    ]
    (part,) = row["parts"]
    case.text = part["text"]
    if case.forward_proof:
        assert json.loads(case.text) == (REFUSAL if case.refusal else case.empty_record)
    else:
        assert (str(REFUSAL) if case.refusal else "你还没有挑战过") in case.text
    args.source = case.source
    with tempfile.TemporaryDirectory(dir=ROOT) as folder:
        report = asyncio.run(check(args, Path(folder), case))
    report.update(native_sha256=sha256(raw).hexdigest(), core=args.core_commit,
                  core_archive=args.core_archive_sha256)
    args.output.write_text(json.dumps(report, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
