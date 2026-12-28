"""Pre-session role fingerprint on the same native and packaged plugin.

Use --mode native --profile genshin (or starrail) --mys-stored to capture
the isolated baseline. Pass it as --native with the two frozen archives.
"""

import argparse
import asyncio
from contextlib import asynccontextmanager, closing
from functools import partial
from hashlib import sha256
import json
from pathlib import Path
import runpy
import sqlite3
import sys
import tempfile
from uuid import UUID

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.mys.fixture_role_ids import NOTE_DEVICE, NOTE_FP
from contracts.mys import mys_package_session_fixture as session
from contracts.mys.mys_ledger_contract import GAMES, Ledger, SEED
from contracts.mys.mys_role_card_contract import application_constants
from contracts.delivery.player_delivery_contract import ROOT, add_paired_options, check


def digest(value):
    return sha256(value.encode("utf8")).hexdigest()


ENDPOINT = "https://public-data-api.mihoyo.com/device-fp/api/getFp"
FP = digest(NOTE_FP)
COLD = [None, True, True, True]
EXPECTED = {
    "absent": [FP, None],
    "authorize": [-51, None],
    "seed": "role only",
    "inspect": [None, COLD],
    "fresh": [FP, [FP, True, True, True]],
    "stored": [FP, [FP, True, True, True]],
}
EXTERNAL = ("absent", "authorize", "fresh", "migrated")


def expectations(current):
    if not current:
        return EXPECTED
    initialized = [FP, [FP, False, True, True]]
    legacy = digest("38d7f191c78a0")
    return {
        **EXPECTED,
        "fresh": initialized,
        "stored": initialized,
        "shared": "shared",
        "retained": [legacy, [legacy, False, True, True]],
        "legacy": "legacy",
        "migrated": initialized,
    }


def message(stage, game):
    return f"fixtureinitial {stage} {game} {session.UID}"


def native_main():
    from contracts.accounts import upstream_account_contract as runner

    def scenarios(key, stored):
        assert stored
        runpy.run_path(str(SEED))
        devices = set()

        def reply(method, url, headers, key, calls, *, params=None, body=None):
            assert method == "POST" and str(url) == ENDPOINT and params is None
            assert dict(headers) == application_constants(False)
            assert body["app_name"] == "bbs_cn" and body["platform"] == "2"
            assert UUID(body["seed_id"]).version == UUID(body["bbs_device_id"]).version == 4
            assert body["seed_id"] != body["bbs_device_id"] and body["seed_time"].isdecimal()
            assert body["bbs_device_id"] not in devices and len(body["device_id"]) == 16
            devices.add(body["bbs_device_id"])
            assert json.loads(body["ext_fields"])["model"] == "PHK110"
            calls.append("initialization")
            return {"retcode": 0, "data": {"code": 200, "device_fp": NOTE_FP}}

        session.reply = reply
        session.handler_trace = partial(session.handler_trace, extra=("initial_fingerprint",))
        return [(stage, "A", message(stage, GAMES[key][0])) for stage in expectations("--current" in sys.argv)]

    session.scenarios = scenarios
    runner.__file__ = __file__
    runner.main(inherit_path=False, primary_adapter="test-platform-1")


class Initial(Ledger):
    def __init__(self, key, root):
        super().__init__(key, True)
        self.source = "sayu_role_device"
        self.root = root
        self.mode = "wrong"
        self.calls = []
        self.selector = digest(json.dumps([
            "role-fingerprint-v1", self.prefix, "POST", ENDPOINT,
            sorted((k.lower(), v) for k, v in application_constants(False).items()),
            "native-default", "fresh-device-and-seed",
        ], separators=(",", ":")))

    def player_policy(self, owner):
        from ygl_test_subject.services.player_delivery import PlayerDelivery
        from ygl_test_subject.services.player_source import PlayerReadPolicy, PlayerRoleQuery

        return PlayerReadPolicy(
            owner, self.source, "public-data-api.mihoyo.com", "/device-fp/api/getFp", "account",
            PlayerRoleQuery("uid", "region", (self.region,)),
            PlayerDelivery(None, exchange_path="/exchange", role_exchange="device_initialize"),
        )

    @asynccontextmanager
    async def external_peer(self, policy):
        from tests.fixtures.player_delivery import player_peer
        from tests.fixtures.player_exchange import LiveIssuer

        def issue(kind, selector, claims):
            assert kind == "device_initialize" and selector == self.selector
            assert claims["role_id"] == claims["sub"] == self.test_uid and claims["region"] == self.region
            assert claims["exchange_inputs"] == {"cookie": [], "session": []}
            self.calls.append(self.mode)
            return (-777 if self.mode == "refuse" else 0, {
                "device_id": str(UUID(int=1, version=4)) if self.mode == "mismatch" else NOTE_DEVICE,
                "fingerprint": NOTE_FP,
                "seed_id": "fixture-seed", "seed_time": "1700000000000",
            }, claims["exchange_inputs"], claims["credential_sha256"])

        async def concurrent_change():
            if self.mode != "race":
                return
            identities = sys.modules["sayu_player_fixture_state"].identities
            (identity,) = [v for k, v in identities.items() if k.endswith(":alice")]
            key = digest(json.dumps([identity["adapter_id"], identity["actor_id"]], ensure_ascii=True))
            path = self.root / "profile" / "orm" / (key + ".sqlite3")
            with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as db, db:
                changed = db.execute("UPDATE gsuser SET device_info=? WHERE fp IS NULL", ("changed",))
                assert changed.rowcount == 1
                self.changed = True

        issuer = LiveIssuer(self.root / "issuer.sqlite", issue)
        issuer.before_response = concurrent_change
        async with player_peer(policy, configure_app=issuer.configure) as peer:
            yield peer

    def confirm(self, peer, sid):
        role = self.test_uid + "0" if self.mode == "wrong" else self.test_uid
        code = peer.confirm(sid, self.test_uid, b"role only", role=role, region=self.region)
        claims = peer.codes[code][1]
        claims.update(exchange_inputs={"cookie": [], "session": []}, device_input_sha256=self.selector)
        return code

    async def check_restart(self, command, enable, login, binding, package):
        async def compare(name):
            assert await self.command_text(command, message(name, self.prefix)) == self.texts[name], name

        async def authorize(mode):
            assert (await command("fixture-revoke")).status.value == "success"
            self.mode = mode
            await login()

        cold = message("absent", self.prefix)
        assert (await command(cold)).status.value == "error"
        await authorize("absent")
        assert (await command(cold, "bob")).status.value == "error"
        assert not self.calls
        await compare("absent")
        await compare("absent")
        assert self.calls == ["absent"]
        await authorize("authorize")
        await compare("authorize")
        await compare("seed")
        await compare("inspect")
        self.changed = False
        for mode in ("refuse", "race"):
            await authorize(mode)
            assert (await command(message("fresh", self.prefix))).status.value == "error"
            await compare("inspect")
        assert self.changed
        await authorize("fresh")
        await compare("fresh")
        assert (await command("fixture-revoke")).status.value == "success"
        await enable(False)
        await enable(True)
        await compare("stored")
        assert (await command(cold, "bob")).status.value == "error"
        calls = ["absent", "authorize", "refuse", "race", "fresh"]
        if "migrated" in self.texts:
            await compare("shared")
            await compare("retained")
            await compare("legacy")
            # The previous grant was revoked before the restart.
            self.mode = "mismatch"
            await login()
            assert (await command(message("migrated", self.prefix))).status.value == "error"
            await authorize("migrated")
            await compare("migrated")
            calls.extend(("mismatch", "migrated"))
        assert self.calls == calls
        return dict(package=package, worker=binding[2], snapshot=binding[4],
                    matched=list(self.texts), initialized=self.calls, confirmed_replay=True,
                    stored_after_revoke_and_restart=True, owner_isolation=True, stale_rejected=True)


def main():
    if "--mode" in sys.argv:
        return native_main()
    parser = argparse.ArgumentParser(description=__doc__)
    add_paired_options(parser, require_commit=True)
    for name in ("core", "package", "native", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--profile", choices=GAMES, required=True)
    args = parser.parse_args()
    raw = args.native.read_bytes()
    observed = json.loads(raw)
    lock = json.loads((ROOT / "profiles/lock.json").read_bytes())[args.profile]
    assert observed["commit"] == lock["commit"] and observed["snapshot"] == lock["snapshot_sha256"]
    rows = {row["case"]: row for row in observed["cases"]}
    with tempfile.TemporaryDirectory(dir=ROOT / ".sayu-local") as folder:
        case = Initial(args.profile, Path(folder))
        case.texts = {}
        for stage, expected in expectations(args.current).items():
            row = rows[stage]
            assert row["input"] == message(stage, case.prefix) and row["adapter"] == "test-platform-1"
            assert not row["external_http"] and row["executed_handlers"] == ["<run_path>.initial_fingerprint"]
            assert row["http_details"] == (["initialization"] if stage in EXTERNAL else [])
            (part,) = row["parts"]
            assert part["text"] == (expected if isinstance(expected, str) else json.dumps(expected)), stage
            case.texts[stage] = part["text"]
        args.source = case.source
        report = asyncio.run(check(args, Path(folder), case))
    report.update(native_sha256=sha256(raw).hexdigest(), core=args.core_commit,
                  core_archive=args.core_archive_sha256)
    args.output.write_text(json.dumps(report, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
