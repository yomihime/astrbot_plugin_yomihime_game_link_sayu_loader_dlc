"""Compare mainland status reads using the original handlers and a stored device."""

import argparse
import asyncio
import json
import runpy
import shutil
import sqlite3
import sys
import tempfile
from contextlib import closing
from dataclasses import dataclass
from datetime import date, timedelta
from functools import partial
from hashlib import sha256
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[3]
if not __package__:
    sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "scripts")]

from contracts.accounts.genshin_role_records_contract import COMMANDS, business_body
from contracts.delivery.player_delivery_contract import private_text
from contracts.mys import mys_package_session_fixture as session
from contracts.mys.fixture_role_ids import (
    NOTE_DEVICE,
    NOTE_FP,
    NOTE_PROFILE,
    PRIMARY_ROLE,
)
from contracts.mys.mys_multi_exchange_contract import document_lines
from contracts.mys.mys_role_card_contract import application_constants

FIXTURE = ROOT / "tests/player_fixture/cn_note_seed.py"
UID = PRIMARY_ROLE
HOST = "api-takumi-record.mihoyo.com"
GAMES = {
    "starrail": ("sr", "StarRailUID", "prod_gf_cn", "/game_record/app/hkrpg/api/note"),
    "genshin": ("gs", "GenshinUID", "cn_gf01", "/game_record/app/genshin/api/dailyNote"),
}


@dataclass(frozen=True)
class Record:
    name: str
    command: str
    handler: str
    role_path: str
    response: dict
    role_arguments: tuple = ()
    role_json: dict | None = None
    followups: tuple = ()

    def role_query(self, region):
        from ygl_test_subject.services.player_source import (
            PlayerQueryField,
            PlayerRoleQuery,
        )

        limits = {"year": 9999, "month": 12, "day": 31}
        fields = tuple(
            PlayerQueryField(key, maximum=limits[key])
            if key in limits else PlayerQueryField(key, choices=(value,))
            for key, value in self.role_arguments
        )
        return PlayerRoleQuery("role_id", "server", (region,), fields)

    def resource_body(self, path):
        assert path == self.role_path
        return self.response

    def observation(self, region):
        role = {"role_id": PRIMARY_ROLE, "server": region}
        return dict(
            path=self.role_path, method="POST" if self.role_json is not None else "GET",
            query={} if self.role_json is not None else {**role, **dict(self.role_arguments)},
            body=None if self.role_json is None else {**role, **self.role_json},
        )

    def expected_text(self, row, region):
        expected = [r.observation(region) for r in (self, *self.followups)]
        assert not row["external_http"] and row["http_details"] == expected, self.name
        handler, = row["executed_handlers"]
        assert handler.endswith("." + self.handler)
        text = "".join(part["text"] for part in row["parts"] if "text" in part)
        if self.handler == "read_record":
            value = self.response["data"]
            if self.name in ("detail", "achievement"):
                value = value["list"]
            assert text.startswith("value=") and json.loads(text[6:]) == value
        elif self.response["retcode"] == 10102:
            assert "隐私" in text
        else:
            assert {
                "challenge": "没有挑战本期深渊",
                "rogue_tourn": "还没有挑战常规演算",
                "role_combat": "还没有解锁该模式",
                "gcg/basicInfo": "还没有开启七圣召唤玩法",
                "gcg/deckList": "没有第3套卡组",
            }[self.name] in text
        return text


def original_records(key):
    if key == "genshin":
        root = "/game_record/app/genshin/api/"
        names = ("index", "gcg/basicInfo", "gcg/deckList", "role_combat")
    else:
        root = "/game_record/app/hkrpg/api/"
        names = ("sr_index", "challenge", "rogue_tourn")
    challenge = (("isPrev", "true"), ("need_all", "true"), ("schedule_type", "2"))
    detail = (("need_detail", "true"),)
    arguments = {"role_combat": detail + (("active", "2"),), "challenge": challenge}
    for name in names:
        followups = ()
        if name == "sr_index":
            basic = {"avatar": "sample", "nickname": "fixture", "region": "prod_gf_cn", "level": 10}
            followups = (Record("basic", "", "", root + "role/basicInfo", {"retcode": 0, "data": basic}),)
        yield Record(
            name, *COMMANDS[name][:2], root + name.removeprefix("sr_"),
            business_body(name), arguments.get(name, ()), followups=followups,
        )
    if key == "starrail":
        for name, command, fields in (
            ("challenge_story", "sr上期虚构", challenge),
            ("challenge_boss", "sr上期末日", challenge),
            ("challenge_peak", "sr上期仲裁", challenge[:2] + (("schedule_type", "3"),)),
            ("rogue", "sr查询模拟宇宙", detail + (("schedule_type", "3"),)),
            ("rogue_locust", "sr寰宇蝗灾", detail),
            ("grid_fight", "sr货币战争", ()),
        ):
            handler = "send_srabyss_locust_info" if name == "rogue_locust" else "send_srabyss_info"
            yield Record(name, command, handler, root + name, business_body("sr_index"), fields)


def public_records():
    root = "/game_record/app/genshin/api/"
    then = date.today() - timedelta(days=90)
    dates = tuple((key, str(getattr(then, key))) for key in ("year", "month", "day"))
    for name, path, data, arguments, body in (
        ("characters", root + "character/list", {"list": [{"id": 42}]}, (), {"character_ids": [42, 7]}),
        ("detail", root + "character/detail", {"list": [{"base": {"id": 7}}]}, (),
         {"character_ids": [42, 7, 42]}),
        ("calendar", root + "act_calendar", {"events": [3, 5]}, (), {}),
        ("achievement", root + "achievement", {"list": [{"id": 31}]}, (), {}),
        ("season", "/game_record/genshin/wapi/query_tool", {"days": 90}, dates, None),
        ("abyss", root + "spiralAbyss", {"floor": 12}, (("schedule_type", "2"),), None),
    ):
        yield Record(
            name, "fixturecnapi " + name, "read_record", path,
            {"retcode": 0, "data": data}, arguments, body,
        )


def note_text(result):
    if hasattr(result, "command_reply"):
        return private_text(result)
    return "\n".join(document_lines(result.document, require_text=True))


def application(key, custom=False):
    headers = application_constants(False)
    if key == "starrail":
        headers.update({
            "x-rpc-device_model": "ExampleModel" if custom else "Mi 10",
            "x-rpc-sys_version": "13",
        })
    if custom:
        headers["User-Agent"] = (
            "Mozilla/5.0 (Linux; Android 14; ExampleModel Build/Build.Sample; wv) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 "
            "Chrome/126.0.6478.133 Mobile Safari/537.36 miHoYoBBS/2.102.1"
        )
    return headers


def check_headers(headers, key, custom, *, post=False):
    expected = {k.lower(): v for k, v in application(key, custom).items()}
    expected.update({"x-rpc-device_id": NOTE_DEVICE, "x-rpc-device_fp": NOTE_FP})
    transport = {"accept", "host", "connection", "accept-encoding", "content-length"}
    if post:
        transport.add("content-type")
    lower = {k.lower(): v for k, v in headers.items()}
    assert set(lower) - transport == set(expected) | {"ds", "cookie"}
    assert all(lower[name] == value for name, value in expected.items())
    assert lower["ds"]
    cookies = SimpleCookie(lower["cookie"])
    assert set(cookies) == {"cookie_token", "account_id"}
    assert cookies["cookie_token"].value == session.COOKIE
    assert cookies["account_id"].value == session.ACCOUNT


def records(key):
    if key == "genshin":
        yield from public_records()
    yield from original_records(key)


def native_transport(method, url, headers, key, calls, *, params=None, body=None):
    remote = urlsplit(str(url))
    _, _, region, path = GAMES[key]
    if remote.hostname != HOST:
        calls.append({"unexpected_origin": True})
        return None
    if remote.path != path:
        record = next(
            (r for case in records(key) for r in (case, *case.followups) if r.role_path == remote.path),
            None,
        )
        if record is None:
            calls.append({"unexpected_resource": True})
            return None
        query = {k: str(v) for k, v in (params or {}).items()}
        observed = dict(method=method, path=remote.path, query=query, body=body)
        assert observed == record.observation(region)
        check_headers(headers, key, False, post=method == "POST")
        calls.append(observed)
        return record.response
    custom = "ExampleModel" in headers.get("User-Agent", "")
    check_headers(headers, key, custom)
    assert method == "GET" and params == {"role_id": UID, "server": region}
    calls.append(dict(host=HOST, path=path, query=params, authenticated=True,
                      stored_device_fields=True, static_device_fields=True, custom_profile=custom))
    return session.account_response(path, key)


class Scenario:
    account = session.ACCOUNT
    token = session.COOKIE
    use_upstream = False
    overseas = False
    custom = False
    allowed = True

    def __init__(self, receipt, key):
        self.key = key
        self.prefix, self.package, self.region, self.role_path = GAMES[key]
        self.payload = session.account_response(self.role_path, key)
        self.query = {"role_id": UID, "server": self.region}
        rows = {case["case"]: case for case in receipt["cases"]}
        self.records = tuple(records(key))
        self.expected = {
            record.name: record.expected_text(rows[record.name], self.region)
            for record in self.records
        }
        self.matched = []
        assert rows["update_profile"]["parts"] == [{"text": "synthetic profile updated"}]
        assert not rows["other_status"]["http_details"]
        for name in ("status", "custom_status"):
            row = rows[name]
            assert len(row["executed_handlers"]) == 1
            assert row["executed_handlers"][0].endswith(".send_daily_info")
            assert not row["external_http"]
            assert row["http_details"] == [
                dict(host=HOST, path=self.role_path, query=self.query,
                     authenticated=True, stored_device_fields=True, static_device_fields=True,
                     custom_profile=name == "custom_status")
            ]
        assert rows["status"]["parts"] == rows["custom_status"]["parts"]
        self.text = "".join(p["text"] for p in rows["status"]["parts"])
        self.unbound = "".join(p["text"] for p in rows["other_status"]["parts"])
        assert ("185/300" if key == "starrail" else "174/200") in self.text
        assert "还没有绑定过uid" in self.unbound
        for record in original_records(key):
            other = rows["other_" + record.name]
            assert other["executed_handlers"] == rows[record.name]["executed_handlers"]
            assert not other["external_http"] and not other["http_details"]
            assert "".join(p.get("text", "") for p in other["parts"]) == self.unbound

    @property
    def current_records(self):
        if self.custom:
            return ()
        return tuple(
            record for record in self.records
            if (record.handler != "read_record") == self.use_upstream
        )

    @property
    def additional(self):
        return tuple(r for case in self.current_records for r in (case, *case.followups))

    def delivery_options(self):
        from ygl_test_subject.services.player_delivery import PlayerApplicationHeaders

        headers = application(self.key, self.custom) if self.use_upstream else application_constants(False)
        return {"role_headers": PlayerApplicationHeaders(tuple(headers.items()), issuer_device=True)}

    def configure_app(self, app, peer):
        from aiohttp import web

        self.verified = 0
        self.resource_paths = []
        extra = {r.role_path: r for r in self.additional}

        @web.middleware
        async def inspect(request, handler):
            if request.path == self.role_path and self.use_upstream:
                assert request.method == "GET" and dict(request.query) == self.query
                check_headers(request.headers, self.key, self.custom)
                self.verified += 1
            elif request.path in extra:
                record = extra[request.path]
                observed = dict(
                    method=request.method, path=request.path, query=dict(request.query),
                    body=await request.json() if request.method == "POST" else None,
                )
                assert observed == record.observation(self.region)
                check_headers(request.headers, self.key, False, post=request.method == "POST")
                self.resource_paths.append(request.path)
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
                "SELECT user_id,bot_id,uid,region,sr_uid,sr_region,mys_id,cookie,device_id,fp,device_info FROM gsuser"
            ).fetchall()
        assert rows == [(
            user, bot_id, UID, "cn_gf01", UID, "prod_gf_cn", self.account,
            f"account_id={self.account};cookie_token={self.token}",
            NOTE_DEVICE, NOTE_FP, NOTE_PROFILE if self.custom else None,
        )]
        return key

    async def compare_records(self, command, peer):
        for record in self.current_records:
            peer.role_arguments = record.role_arguments
            peer.role_json = record.role_json
            before = len(peer.receipts)
            result = await command(record.command)
            assert result.status.value == "success", (record.name, result.status.value)
            assert note_text(result) == self.expected[record.name], record.name
            assert [r[:2] for r in peer.receipts[before:]] == [
                (stage, r.role_path)
                for r in (record, *record.followups) for stage in ("material", "resource")
            ], record.name
            self.matched.append(record.name)
        assert self.resource_paths == [r.role_path for r in self.additional]
        peer.role_arguments, peer.role_json = (), None

    async def observe(self, command, peer, binding, digest):
        def device(account):
            assert account == self.account
            return {"id": NOTE_DEVICE, "fp": NOTE_FP}

        peer.device_for_account = device
        state = sys.modules["sayu_player_fixture_state"]
        if not self.use_upstream:
            if self.custom:
                assert "synthetic profile updated" in note_text(await command("fixturemysprofile"))
                assert self.confirm_stored_row(state) == self.owner
                # The original host policy still pins the default profile.
                before = len(peer.receipts)
                assert (await command("fixturecnnotedefault")).status.value == "error"
                calls = [r[0] for r in peer.receipts[before:]]
                assert calls == ["material"]
                self.headerless_reads = calls.count("resource")
                return
            assert "synthetic record inserted" in note_text(await command("fixturemyswrite"))
            before = len(peer.receipts)
            headerless = await command("fixturecnnotedefault")
            expected = "confirmed stamina 185" if self.key == "starrail" else "confirmed resin 174"
            assert headerless.status.value == "success" and expected == note_text(headerless)
            right = peer.receipts[before:]
            assert len(right) == 2 and [r[0] for r in right] == ["material", "resource"]
            self.headerless_reads = sum(r[0] == "resource" for r in right)
            assert all(r[1] == self.role_path and dict(r[2]) == self.query for r in right)
            self.owner = self.confirm_stored_row(state)
            await self.compare_records(command, peer)
            assert (await command("fixture-revoke")).status.value == "success"
            before = len(peer.receipts)
            assert (await command("fixturecnnotedefault")).status.value == "error"
            assert len(peer.receipts) == before
            return
        if not self.custom:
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
        assert result.status.value == "success" and note_text(result) == self.text
        assert self.verified == 1 and [r[0] for r in peer.receipts[before:]] == ["material", "resource"]
        await self.compare_records(command, peer)
        before = len(peer.receipts)
        assert note_text(await command(query, "bob")) == self.unbound
        for record in self.current_records:
            assert note_text(await command(record.command, "bob")) == self.unbound, record.name
        assert (await command("fixture-revoke")).status.value == "success"
        assert (await command(query)).status.value == "error"
        for record in self.current_records:
            assert (await command(record.command)).status.value == "error", record.name
        assert self.owner == self.confirm_stored_row(state)
        assert len(peer.receipts) == before
        assert self.matched == [r.name for r in self.records]
        return dict(package=digest, worker=binding[2], snapshot=binding[4], custom_profile=self.custom,
                    matched_default_records=list(self.matched) if not self.custom else [],
                    original_record_paths=list(self.resource_paths),
                    original_note="matched", original_tls_reads=self.verified, wrong_device_reads=0,
                    generations=["independent_seed_plugin", "original_unmodified_package"],
                    owner_persisted=True, fresh_login_both_generations=True,
                    path=self.role_path, territory=self.region,
                    headerless_api_reads=self.headerless_reads, other_actor_reads=0,
                    revoked_reads=0, note_sha256=sha256(self.text.encode()).hexdigest())


def main():
    session.UID = UID
    if "--mode" in sys.argv or "--child" in sys.argv:
        from contracts.accounts import upstream_account_contract as contract

        contract.__file__ = __file__
        session.install_test_issuer = lambda key: runpy.run_path(str(FIXTURE))
        session.reply = native_transport
        standard = session.scenarios

        def scenarios(key, stored):
            cases = standard(key, stored)
            additional = tuple(records(key))
            session.handler_trace = partial(
                session.handler_trace, extra={r.handler for r in additional}
            )
            return cases + [
                *((r.name, "A", r.command) for r in additional),
                *(("other_" + r.name, "B", r.command) for r in original_records(key)),
                ("update_profile", "A", "fixturemysprofile"),
                ("custom_status", "A", GAMES[key][0] + "当前状态"),
            ]

        session.scenarios = scenarios
        contract.main()
        return
    from contracts.delivery.player_delivery_contract import (
        add_paired_options,
        check,
        core_test_root,
    )

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", type=Path, required=True)
    add_paired_options(parser)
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
        # Run every generation from a single verified extraction.
        core_digest = args.core_archive_sha256
        args.core = core_test_root(args, work)
        args.core_archive = args.core_archive_sha256 = None
        scenario.profile = work / "shared-profile"
        report = {}
        for label in ("default", "custom"):
            scenario.custom = label == "custom"
            for phase in ("seed", "upstream"):
                directory = work / label / phase
                directory.mkdir(parents=True)
                scenario.use_upstream = phase == "upstream"
                result = asyncio.run(check(args, directory, scenario))
                if scenario.use_upstream:
                    report[label] = result
        report.update(core=args.core_commit, core_archive_sha256=core_digest)
    args.output.write_text(json.dumps(report, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
