"""Compare the native Waves role-discovery handler with a protected loopback publisher.

Run --profile waves --mode native --output NATIVE.json with the pinned reference
interpreter. Then run --core CORE --native NATIVE.json --package FILE --sha256 SHA
--output REPORT.json using the isolated Core test interpreter. CORE must provide
the fixed-form integration fixture. No live publisher authorization is used.
"""

import argparse
import ast
import asyncio
from contextlib import closing
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from urllib.parse import urlsplit
from zipfile import ZipFile

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.accounts import upstream_account_contract as original
from contracts.support.runtime_fixture import worker_bindings
from contracts.mys.fixture_role_ids import OTHER_ROLE, PRIMARY_ROLE
from contracts.delivery.player_delivery_contract import add_paired_options, check, offline_worker

PATH = "/gamer/role/list"
NEXT = "/aki/roleBox/requestToken"
# Public HTTP profile from the locked plugin, verified against the original
# handler's observed headers. The generic Core fixture has its own test defaults.
PUBLISHER_AGENT = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_6 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko)  KuroGameBox/3.5.0"
)


def snapshot_region(package, digest):
    """Use the publisher region declared by the sealed Waves source."""
    with package.open("rb") as stream:
        if file_digest(stream, "sha256").hexdigest() != digest:
            raise ValueError("package digest mismatch")
        stream.seek(0)
        with ZipFile(stream) as archive:
            binding = worker_bindings(archive)["waves"]
    with Path(binding[3]).open("rb") as stream:
        if file_digest(stream, "sha256").hexdigest() != binding[4]:
            raise ValueError("Waves snapshot digest mismatch")
        stream.seek(0)
        with ZipFile(stream) as game:
            tree = ast.parse(game.read("XutheringWavesUID/XutheringWavesUID/utils/api/api.py"))
    (region,) = (
        ast.literal_eval(node.value)
        for node in tree.body
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "SERVER_ID"
    )
    return region


def native():
    cases = original.scenarios
    original.scenarios = lambda key: [
        row for row in cases(key) if row[0] == "credential_add"
    ]
    original.__file__ = __file__
    if "--child" in sys.argv:
        # The actual upstream debug logger can include the input; the JSON
        # contract result is published separately by the existing oracle.
        with open(os.devnull, "wb") as sink:
            os.dup2(sink.fileno(), 1)
            os.dup2(sink.fileno(), 2)
    original.main()


def observed_worker(archive, source, data):
    facts = Path(data) / "form-trace.jsonl"

    def watch(frame, event, arg):
        if event != "call":
            return
        name = frame.f_code.co_name
        module = frame.f_globals.get("__name__")
        if module == "__main__" and name == "error_code":
            error = frame.f_locals["exc"]
            item = {
                "exception": type(error).__name__,
                "retry_exhausted": type(error) is TypeError
                and error.args == ("请求服务器失败，已达最大重试次数",),
            }
        elif module == "player_form_client" and name == "request":
            path = urlsplit(str(frame.f_locals["str_or_url"])).path
            if path not in (PATH, NEXT):
                return
            callers = []
            while frame is not None:
                if frame.f_code.co_name in {
                    "send_waves_add_ck_msg",
                    "_fetch_roles_by_game",
                    "get_kuro_role_list",
                    "add_cookie",
                    "get_request_token",
                    "do_request",
                }:
                    callers.append(frame.f_code.co_name)
                frame = frame.f_back
            if "do_request" not in callers:
                return
            item = {"path": path, "callers": callers}
        else:
            return
        with facts.open("a", encoding="utf8") as stream:
            stream.write(json.dumps(item) + "\n")

    sys.setprofile(watch)
    try:
        offline_worker(archive, source, data)
    finally:
        sys.setprofile(None)


class Scenario:
    capability = "account_remote"
    worker_script = __file__

    def __init__(self, root, native):
        self.profile = root / "profile"
        row = next(row for row in native["cases"] if row["case"] == "credential_add")
        remote = [r for r in row["http_details"] if r.get("client") == "aiohttp"]
        assert [r["endpoint"] for r in remote[:3]] == [
            ["POST", PATH],
            ["POST", PATH],
            ["POST", NEXT],
        ]
        assert row["state"]["credential_rows"] == [["A", original.UID_A, True, True]]
        self.native_headers = []
        for r in remote[:2]:
            assert set(r["form"]) == {"gameId"}
            assert set(r["headers"]) == {
                "content-type",
                "token",
                "devcode",
                "source",
                "user-agent",
            }
            self.native_headers.append(r["headers"])
            assert (
                r["headers"]["token"] == "<fixture-accepted-token>"
                and r["headers"]["devcode"] == "<fixture-device>"
            )
        self.native_roles = [
            r[3]
            for r in row["external_http"]
            if r[:3] == ["POST", "api.kurobbs.com", PATH]
        ]
        assert self.native_roles == [3, 2]

    def player_policy(self, owner):
        from ygl_test_subject.services.player_form import PlayerAccountForm
        from ygl_test_subject.services.player_source import PlayerReadPolicy

        public = {
            "user-agent": PUBLISHER_AGENT,
            "content-type": "application/x-www-form-urlencoded; charset=utf-8",
            "source": "ios",
        }
        for headers in self.native_headers:
            assert all(
                headers[key] == sha256(value.encode("ascii")).hexdigest()
                for key, value in public.items()
            )
        return PlayerReadPolicy(
            owner,
            "sayu_waves_roles",
            "api.kurobbs.com",
            PATH,
            self.capability,
            delivery=PlayerAccountForm(PATH, "gameId", ("3", "2"), PUBLISHER_AGENT, "ios"),
        )

    def external_peer(self, policy):
        from tests.fixtures.player_delivery import player_peer
        from tests.fixtures.player_form import FormPeer

        class Publisher(FormPeer):
            expected_user_agent = PUBLISHER_AGENT
            expected_host = "api.kurobbs.com"

            def __init__(self, *args):
                super().__init__(*args)
                self.roles.update({"91": PRIMARY_ROLE, "92": OTHER_ROLE})
                self.known["91"] = (original.SYNTHETIC, original.DEVICE, ("3", "2"))

        return player_peer(policy, peer_class=Publisher)

    def confirm(self, peer, sid):
        return peer.confirmation(sid, "91")

    def count_credentials(self):
        rows = 0
        for db in self.profile.rglob("*.sqlite3"):
            with closing(
                sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
            ) as c:
                if c.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='wavesuser'"
                ).fetchone():
                    rows += c.execute("SELECT count(*) FROM wavesuser").fetchone()[0]
        return rows

    async def observe(self, command, peer, binding, digest):
        text = next(
            t for k, _, t in original.scenarios("waves") if k == "credential_add"
        )
        assert (
            await command("ww绑定 " + OTHER_ROLE, "bob", capability="account")
        ).status.value == "success"
        assert not peer.receipts

        # The first enrollment reaches the publisher. The remaining three cannot.
        async def rejected(value, actor="alice"):
            result = await command(value, actor)
            assert original.SYNTHETIC not in repr(
                result
            ) and original.DEVICE not in repr(result)
            assert (
                result.status.value == "error"
                and result.error.code.value == "upstream_error"
            )

        await rejected(text)
        assert [r["form"] for r in peer.requests] == [
            f"gameId={x}" for x in self.native_roles
        ]
        assert all(
            row["account"] == "91"
            and row["path"] == PATH
            and row["query"] is False
            and all(
                row[key] is True
                for key in ("device_match", "token_match", "static_headers_match")
            )
            for row in peer.requests
        )
        assert [r[2] for r in peer.receipts] == [
            "3",
            "2",
        ] and not self.count_credentials()
        await rejected(text, "bob")
        other_device = text.replace(original.DEVICE, "f" * len(original.DEVICE))
        assert other_device != text
        await rejected(other_device)
        assert (await command("fixture-revoke")).status.value == "success"
        await rejected(text)
        assert (
            len(peer.receipts) == len(peer.requests) == 2
            and not self.count_credentials()
        )
        facts = [
            json.loads(s)
            for s in (self.profile / "form-trace.jsonl").read_text("utf8").splitlines()
        ]
        assert sum(f.get("retry_exhausted", False) for f in facts) == 4
        retries = [f for f in facts if f.get("path") == NEXT]
        assert len(retries) == 3 and all(
            "get_request_token" in f["callers"]
            and "send_waves_add_ck_msg" in f["callers"]
            for f in retries
        )
        return dict(
            package=digest,
            worker=binding[2],
            snapshot=binding[4],
            publisher_game_choices=self.native_roles,
            publisher_owner_and_headers_matched=True,
            role_list_requests=2,
            token_request_attempts=len(retries),
            token_request_sends=0,
            native_enrollment="succeeded with all external operations stubbed",
            loader_enrollment="TypeError: original request retries exhausted",
            other_owner_requests=0,
            changed_device_requests=0,
            revoked_requests=0,
            credential_rows=0,
            local_bind_succeeded=True,
        )


def main():
    if "--mode" in sys.argv:
        return native()
    if sys.argv[1:2] == ["--worker-child"]:
        return observed_worker(*sys.argv[2:])
    parser = argparse.ArgumentParser(description=__doc__)
    add_paired_options(parser)
    for key in ("core", "native", "package", "output"):
        parser.add_argument("--" + key, type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    args = parser.parse_args()
    args.profile = "waves"
    args.source = "sayu_waves_roles"
    with tempfile.TemporaryDirectory(prefix="sayu-core-test-", dir=Path.cwd()) as tmp:
        work = Path(tmp)
        scenario = Scenario(work, json.loads(args.native.read_bytes()))
        report = asyncio.run(check(args, work, scenario))
    report["native_sha256"] = sha256(args.native.read_bytes()).hexdigest()
    report.update(core=args.core_commit, core_archive_sha256=args.core_archive_sha256)
    args.output.write_text(json.dumps(report, indent=2), "utf8")


if __name__ == "__main__":
    main()
