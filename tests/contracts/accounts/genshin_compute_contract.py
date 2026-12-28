"""Compare the original inventory handler with a controlled calculator refusal."""

import argparse
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from functools import partial
from hashlib import sha256
import json
from pathlib import Path
import secrets
import sys
import tempfile
from urllib.parse import urlsplit

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.mys import mys_package_session_fixture as session
from contracts.accounts.genshin_role_records_contract import CARD, TEST_ACCOUNT, text
from contracts.mys.mys_role_card_contract import account_test_device, application_constants
from contracts.delivery.player_delivery_contract import ROOT, add_core_archive_options, check
from contracts.accounts.player_json_contract import Calculation, PATHS, host, service_response

CASE = "compute-os"
COMMAND = "gs我的背包"
SOURCE = "sayu_calc_os"


def scenarios(key, stored=False):
    assert key == "genshin" and not stored
    return [
        ("bind", "A", "gs绑定UID " + session.UID),
        ("cookie", "A", f"core添加 account_id={TEST_ACCOUNT};cookie_token={session.COOKIE}"),
        ("compute", "A", COMMAND),
        ("other", "B", COMMAND),
    ]


def native_main():
    from contracts.accounts import upstream_account_contract as contract

    ordinary = session.reply

    def reply(method, url, headers, key, calls, *, params=None, body=None):
        response = ordinary(method, url, headers, key, calls, params=params, body=body)
        if urlsplit(str(url)).path != PATHS[CASE]:
            return response
        request = calls[-1]
        assert method == "POST" and request["host"] == host(CASE) and not request["query"]
        assert request["synthetic_cookie"] and request["account_matched"] and request["proof_present"]
        assert set(body) == {"items", "region", "uid"}
        assert body["uid"] == session.UID and body["region"] == "os_usa" and body["items"]
        device = account_test_device(TEST_ACCOUNT)
        expected = application_constants(True)
        expected.update({"x-rpc-device_id": device["id"], "x-rpc-device_fp": device["fp"]})
        assert all(headers[name] == value for name, value in expected.items())
        request["items"] = body["items"]
        return service_response("compute_ids-os")

    session.reply = reply
    session.handler_trace = partial(session.handler_trace, extra=("my_bag",))
    session.scenarios = scenarios
    contract.__file__ = __file__
    contract.main()


class Inventory:
    initial_login_source = "sayu_player_os"
    account, token = TEST_ACCOUNT, session.COOKIE

    def __init__(self, oracle):
        rows = {r["case"]: r for r in oracle["cases"]}
        for name in ("compute", "other"):
            assert rows[name]["executed_handlers"] == [
                "plugins.GenshinUID.GenshinUID.genshinuid_compute.my_bag"
            ]
            assert not rows[name]["external_http"]
        (read,) = rows["compute"]["http_details"]
        assert read["path"] == PATHS[CASE] and not rows["other"]["http_details"]
        self.items = read["items"]
        self.owner, self.other = (
            "".join(b["text"] for b in rows[name]["parts"] if "text" in b)
            for name in ("compute", "other")
        )
        assert self.owner and self.other and self.owner != self.other

    @asynccontextmanager
    async def external_peer(self, policy):
        from tests.fixtures.player_delivery import player_peer

        def material(target):
            assert target["account"] == self.account
            return {"account_id": self.account, "cookie_token": self.token}, secrets.token_urlsafe(32)

        def card(path, query):
            assert path == CARD and query == {"uid": self.account}
            return session.account_response(path, "genshin")

        def compute(path, query):
            assert path == PATHS[CASE] and not query
            return service_response("compute_ids-os")

        data = {"path": PATHS[CASE], "method": "POST", "extra": {"items": self.items}}
        calculation = Calculation(CASE, {"records": {CASE: data}})
        routes = {}
        async with AsyncExitStack() as stack:
            for source, reply, name in (
                (policy, card, "card"),
                (calculation.player_policy(policy.module_id), compute, "calc"),
            ):
                peer = await stack.enter_async_context(player_peer(
                    source, reply=reply, material=material, local_routes=routes,
                    issuer_host=name + "-identity.example.test",
                ))
                peer.device_for_account = account_test_device
                setattr(self, name, peer)
            self.calc.role_json = {"items": self.items}
            self.approved_peers = self.card, self.calc
            yield self.card

    async def check_restart(self, command, enable, login, binding, digest):
        assert (await command("gs绑定UID " + session.UID)).status.value == "success"
        cookie = f"account_id={self.account};cookie_token={self.token}"
        assert (await command("core添加 " + cookie)).status.value == "success"
        assert len(self.card.receipts) == 2
        assert (await command(COMMAND)).status.value == "error" and not self.calc.receipts
        await login(SOURCE)
        result = await command(COMMAND)
        assert result.status.value == "success" and text(result) == self.owner
        assert text(await command(COMMAND, "bob")) == self.other
        assert len(self.card.receipts) == 2
        assert [r[:2] for r in self.calc.receipts] == [
            ("material", PATHS[CASE]), ("resource", PATHS[CASE]),
        ]
        assert len(self.calc.application_receipts) == 1
        return {
            "package": digest, "worker": binding[2], "snapshot": binding[4],
            "matched": True, "records": len(self.items), "provider_code": 10102,
            "owner_reads": 1, "other_reads": 0, "card_only_reads": 0,
        }


def main():
    session.ACCOUNT = TEST_ACCOUNT
    if "--mode" in sys.argv:
        return native_main()
    parser = argparse.ArgumentParser(description=__doc__)
    add_core_archive_options(parser)
    parser.add_argument("--core", type=Path, required=True)
    parser.add_argument("--core-commit", required=True)
    parser.add_argument("--package", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--native", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.profile, args.source = "genshin", "sayu_player_os"
    raw = args.native.read_bytes()
    with tempfile.TemporaryDirectory(dir=ROOT) as folder:
        report = asyncio.run(check(args, Path(folder), Inventory(json.loads(raw))))
    report.update(core=args.core_commit, core_archive=args.core_archive_sha256,
                  native_sha256=sha256(raw).hexdigest())
    args.output.write_text(json.dumps(report, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
