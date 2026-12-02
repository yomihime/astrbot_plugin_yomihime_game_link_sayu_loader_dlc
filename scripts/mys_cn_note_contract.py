"""Compare the pinned mainland Star Rail note handler with an enrolled real worker."""

import argparse
import asyncio
from hashlib import sha256
from http.cookies import SimpleCookie
import json
from pathlib import Path
import runpy
import shutil
import sqlite3
from contextlib import closing
import sys
import tempfile
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mys_package_session_fixture as session
from fixture_role_ids import PRIMARY_ROLE

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/player_fixture/cn_note_seed.py"
UID = PRIMARY_ROLE
REGION = "prod_gf_cn"
HOST = "api-takumi-record.mihoyo.com"
PATH = "/game_record/app/hkrpg/api/note"


def native_transport(method, url, headers, key, calls, *, params=None):
    remote = urlsplit(str(url))
    if remote.hostname != HOST or remote.path != PATH:
        return None
    lower = {k.lower(): v for k, v in headers.items()}
    cookies = SimpleCookie(lower["cookie"])
    assert method == "GET" and key == "starrail"
    assert cookies["cookie_token"].value == session.COOKIE
    assert cookies["account_id"].value == session.ACCOUNT and lower["ds"]
    assert params == {"role_id": UID, "server": REGION}
    assert lower["x-rpc-device_id"] == "fixture-existing-device"
    assert lower["x-rpc-device_fp"] == "fixture-existing-fp"
    assert lower["x-rpc-device_model"] == "Mi 10" and lower["x-rpc-sys_version"] == "13"
    calls.append(dict(host=HOST, path=PATH, query=params, authenticated=True,
                      stored_device_fields=True, static_device_fields=True))
    return session.account_response(PATH, key)


class Scenario:
    account = session.ACCOUNT
    token = session.COOKIE
    use_upstream = False
    overseas = False
    payload = session.account_response(PATH, "starrail")

    def __init__(self, receipt):
        rows = {case["case"]: case for case in receipt["cases"]}
        assert rows["status"]["http_details"] == [
            dict(host=HOST, path=PATH, query={"role_id": UID, "server": REGION},
                 authenticated=True, stored_device_fields=True, static_device_fields=True)
        ]
        self.text = "".join(p["text"] for p in rows["status"]["parts"])
        assert "开拓力:185/300" in self.text

    def test_plugin(self, generation):
        if self.use_upstream:
            source = generation / "source"
            assert (source / "StarRailUID/StarRailUID/starrailuid_note/__init__.py").is_file()
            return source
        source = generation / "fixture-source"
        package = source / "StarRailUID"
        package.mkdir(parents=True)
        shutil.copyfile(FIXTURE, package / "__init__.py")
        shutil.copyfile(Path(__file__).with_name("fixture_role_ids.py"), package / "fixture_role_ids.py")
        return source

    def confirm_stored_row(self, state):
        identity, = [event for key, event in state.identities.items() if key.endswith(":alice")]
        user, bot_id = identity["actor_id"], identity["adapter_id"]
        key = sha256(json.dumps([bot_id, user], ensure_ascii=True).encode()).hexdigest()
        db = self.profile / "orm" / (key + ".sqlite3")
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
            rows = conn.execute(
                "SELECT user_id,bot_id,sr_uid,sr_region,mys_id,cookie,device_id,fp FROM gsuser"
            ).fetchall()
        assert rows == [(
            user, bot_id, UID, REGION, self.account,
            f"account_id={self.account};cookie_token={self.token}",
            "fixture-existing-device", "fixture-existing-fp",
        )]
        return key

    async def observe(self, command, peer, binding, digest):
        def text(result):
            return "".join(b.text for b in result.document.ordered_blocks if b.kind == "text")

        state = sys.modules["sayu_player_fixture_state"]
        if not self.use_upstream:
            assert "synthetic record inserted" in text(await command("fixturemyswrite"))
            before = len(peer.receipts)
            headerless = await command("fixturecnnotedefault")
            assert headerless.status.value == "success" and "confirmed stamina 185" in text(headerless)
            right = peer.receipts[before:]
            assert len(right) == 2 and [r[0] for r in right] == ["material", "resource"]
            assert all(r[1] == PATH and dict(r[2]) == {"role_id": UID, "server": REGION} for r in right)
            self.owner = self.confirm_stored_row(state)
            assert (await command("fixture-revoke")).status.value == "success"
            before = len(peer.receipts)
            assert (await command("fixturecnnotedefault")).status.value == "error"
            assert len(peer.receipts) == before
            return
        assert (await command("sr绑定UID " + UID)).status.value == "success"
        assert self.owner == self.confirm_stored_row(state)
        before = len(peer.receipts)
        result = await command("sr当前状态")
        assert result.status.value == "error" and result.error.code.value == "unsupported"
        assert "还没有绑定过uid" in text(await command("sr当前状态", "bob"))
        assert len(peer.receipts) == before
        return dict(package=digest, worker=binding[2], snapshot=binding[4],
                    original_note="explicitly_unsupported", original_tls_reads=0,
                    generations=["independent_seed_plugin", "original_unmodified_package"],
                    owner_persisted=True, fresh_login_both_generations=True,
                    path=PATH, territory=REGION, role=UID, headerless_api_reads=1, other_actor_reads=0,
                    revoked_reads=0, note_sha256=sha256(self.text.encode()).hexdigest())


def main():
    session.UID = UID
    if "--mode" in sys.argv or "--child" in sys.argv:
        import upstream_account_contract as contract

        contract.__file__ = __file__
        session.install_test_issuer = lambda key: runpy.run_path(str(FIXTURE))
        session.reply = native_transport
        contract.main()
        return
    from player_delivery_contract import check

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", type=Path, required=True)
    parser.add_argument("--package", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--native", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.profile, args.source = "starrail", "sayu_player_cn"
    with tempfile.TemporaryDirectory(dir=ROOT) as folder:
        work = Path(folder)
        scenario = Scenario(json.loads(args.native.read_bytes()))
        scenario.profile = work / "shared-profile"
        for phase in ("seed", "upstream"):
            directory = work / phase
            directory.mkdir()
            scenario.use_upstream = phase == "upstream"
            report = asyncio.run(check(args, directory, scenario))
    args.output.write_text(json.dumps(report, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
