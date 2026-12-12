"""Compare mainland status reads using the original handlers and a stored device."""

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
from fixture_role_ids import NOTE_DEVICE, NOTE_FP, PRIMARY_ROLE
from mys_role_card_contract import application_constants
from mys_multi_exchange_contract import document_lines

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/player_fixture/cn_note_seed.py"
UID = PRIMARY_ROLE
HOST = "api-takumi-record.mihoyo.com"
GAMES = {
    "starrail": ("sr", "StarRailUID", "prod_gf_cn", "/game_record/app/hkrpg/api/note"),
    "genshin": ("gs", "GenshinUID", "cn_gf01", "/game_record/app/genshin/api/dailyNote"),
}


def application(key):
    headers = application_constants(False)
    if key == "starrail":
        headers.update({"x-rpc-device_model": "Mi 10", "x-rpc-sys_version": "13"})
    return headers


def check_headers(headers, key):
    expected = {k.lower(): v for k, v in application(key).items()}
    expected.update({"x-rpc-device_id": NOTE_DEVICE, "x-rpc-device_fp": NOTE_FP})
    transport = {"accept", "host", "connection", "accept-encoding", "content-length"}
    lower = {k.lower(): v for k, v in headers.items()}
    assert set(lower) - transport == set(expected) | {"ds", "cookie"}
    assert all(lower[name] == value for name, value in expected.items())
    assert lower["ds"]
    cookies = SimpleCookie(lower["cookie"])
    assert set(cookies) == {"cookie_token", "account_id"}
    assert cookies["cookie_token"].value == session.COOKIE
    assert cookies["account_id"].value == session.ACCOUNT


def native_transport(method, url, headers, key, calls, *, params=None):
    remote = urlsplit(str(url))
    _, _, region, path = GAMES[key]
    if remote.hostname != HOST or remote.path != path:
        return None
    check_headers(headers, key)
    assert method == "GET" and params == {"role_id": UID, "server": region}
    calls.append(dict(host=HOST, path=path, query=params, authenticated=True,
                      stored_device_fields=True, static_device_fields=True))
    return session.account_response(path, key)


class Scenario:
    account = session.ACCOUNT
    token = session.COOKIE
    use_upstream = False
    overseas = False
    def __init__(self, receipt, key):
        self.key = key
        self.prefix, self.package, self.region, self.role_path = GAMES[key]
        self.payload = session.account_response(self.role_path, key)
        self.query = {"role_id": UID, "server": self.region}
        rows = {case["case"]: case for case in receipt["cases"]}
        assert len(rows["status"]["executed_handlers"]) == 1
        assert rows["status"]["executed_handlers"][0].endswith(".send_daily_info")
        assert not rows["status"]["external_http"] and not rows["other_status"]["http_details"]
        assert rows["status"]["http_details"] == [
            dict(host=HOST, path=self.role_path, query=self.query,
                 authenticated=True, stored_device_fields=True, static_device_fields=True)
        ]
        self.text = "".join(p["text"] for p in rows["status"]["parts"])
        self.unbound = "".join(p["text"] for p in rows["other_status"]["parts"])
        assert ("185/300" if key == "starrail" else "174/200") in self.text
        assert "还没有绑定过uid" in self.unbound

    def delivery_options(self):
        from ygl_test_subject.services.player_delivery import PlayerApplicationHeaders

        headers = application(self.key) if self.use_upstream else application_constants(False)
        return {"role_headers": PlayerApplicationHeaders(tuple(headers.items()), issuer_device=True)}

    def configure_app(self, app, peer):
        from aiohttp import web

        self.verified = 0

        @web.middleware
        async def inspect(request, handler):
            if request.path == self.role_path and self.use_upstream:
                assert request.method == "GET" and dict(request.query) == self.query
                check_headers(request.headers, self.key)
                self.verified += 1
            return await handler(request)

        app.middlewares.append(inspect)

    def test_plugin(self, generation):
        if self.use_upstream:
            source = generation / "source"
            assert (source / self.package / self.package / "__init__.py").is_file()
            return source
        source = generation / "fixture-source"
        package = source / self.package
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
                "SELECT user_id,bot_id,uid,region,sr_uid,sr_region,mys_id,cookie,device_id,fp FROM gsuser"
            ).fetchall()
        assert rows == [(
            user, bot_id, UID, "cn_gf01", UID, "prod_gf_cn", self.account,
            f"account_id={self.account};cookie_token={self.token}",
            NOTE_DEVICE, NOTE_FP,
        )]
        return key

    async def observe(self, command, peer, binding, digest):
        def text(result):
            return "\n".join(document_lines(result.document, require_text=True))

        def device(account):
            assert account == self.account
            return {"id": NOTE_DEVICE, "fp": NOTE_FP}

        peer.device_for_account = device
        state = sys.modules["sayu_player_fixture_state"]
        if not self.use_upstream:
            assert "synthetic record inserted" in text(await command("fixturemyswrite"))
            before = len(peer.receipts)
            headerless = await command("fixturecnnotedefault")
            expected = "confirmed stamina 185" if self.key == "starrail" else "confirmed resin 174"
            assert headerless.status.value == "success" and expected == text(headerless)
            right = peer.receipts[before:]
            assert len(right) == 2 and [r[0] for r in right] == ["material", "resource"]
            assert all(r[1] == self.role_path and dict(r[2]) == self.query for r in right)
            self.owner = self.confirm_stored_row(state)
            assert (await command("fixture-revoke")).status.value == "success"
            before = len(peer.receipts)
            assert (await command("fixturecnnotedefault")).status.value == "error"
            assert len(peer.receipts) == before
            return
        assert (await command(self.prefix + "绑定UID " + UID)).status.value == "success"
        assert self.owner == self.confirm_stored_row(state)
        before = len(peer.receipts)
        query = self.prefix + "当前状态"
        peer.device_for_account = lambda account: {**device(account), "fp": "a" * 13}
        denied = await command(query)
        assert denied.status.value == "error" and self.verified == 0
        assert [r[0] for r in peer.receipts[before:]] == ["material"]
        peer.device_for_account = device
        before = len(peer.receipts)
        result = await command(query)
        assert result.status.value == "success" and text(result) == self.text
        assert self.verified == 1 and [r[0] for r in peer.receipts[before:]] == ["material", "resource"]
        before = len(peer.receipts)
        assert text(await command(query, "bob")) == self.unbound
        assert (await command("fixture-revoke")).status.value == "success"
        assert (await command(query)).status.value == "error"
        assert self.owner == self.confirm_stored_row(state)
        assert len(peer.receipts) == before
        return dict(package=digest, worker=binding[2], snapshot=binding[4],
                    original_note="matched", original_tls_reads=1, wrong_device_reads=0,
                    generations=["independent_seed_plugin", "original_unmodified_package"],
                    owner_persisted=True, fresh_login_both_generations=True,
                    path=self.role_path, territory=self.region, headerless_api_reads=1, other_actor_reads=0,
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
    from player_delivery_contract import add_core_archive_options, check, core_test_root

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", type=Path, required=True)
    parser.add_argument("--core-commit")
    add_core_archive_options(parser)
    parser.add_argument("--profile", choices=GAMES, default="starrail")
    parser.add_argument("--package", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--native", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.source = "sayu_player_cn"
    with tempfile.TemporaryDirectory(dir=ROOT) as folder:
        work = Path(folder)
        scenario = Scenario(json.loads(args.native.read_bytes()), args.profile)
        # Import both generations from a single verified extraction.
        core_digest = args.core_archive_sha256
        args.core = core_test_root(args, work)
        args.core_archive = args.core_archive_sha256 = None
        scenario.profile = work / "shared-profile"
        for phase in ("seed", "upstream"):
            directory = work / phase
            directory.mkdir()
            scenario.use_upstream = phase == "upstream"
            report = asyncio.run(check(args, directory, scenario))
        report.update(core=args.core_commit, core_archive_sha256=core_digest)
    args.output.write_text(json.dumps(report, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
