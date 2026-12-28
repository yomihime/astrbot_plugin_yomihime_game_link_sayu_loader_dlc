"""Verify protected role GETs through original Genshin and Star Rail handlers and Core TLS."""

import argparse
import asyncio
from contextlib import contextmanager
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.mys import mys_package_session_fixture as session
from contracts.mys.mys_role_card_contract import account_test_device, application_constants
from contracts.mys.mys_multi_exchange_contract import result_text
from contracts.delivery.player_delivery_contract import ROOT, add_paired_options, check, observe_read_reuse

TEST_ACCOUNT = "700000007"
PREFIX = "/game_record/genshin/api/"
SR_PREFIX = "/game_record/hkrpg/api/"
CARD = "/game_record/card/wapi/getGameRecordCard"
SR_COMMANDS = {
    "challenge": ("sr上期深渊", "send_srabyss_info", {
        "schedule_id": 42,
        "begin_time": {"year": 2026, "month": 1, "day": 1, "hour": 4, "minute": 0},
        "end_time": {"year": 2026, "month": 1, "day": 15, "hour": 4, "minute": 0},
        "star_num": 0, "max_floor": "", "battle_num": 0, "has_data": False,
        "all_floor_detail": [],
    }),
    "rogue_tourn": ("sr常规演算", "send_srrogue_tourn_info", {
        "basic": {}, "normal_detail": {"records": []},
    }),
    "sr_index": ("sr查询", "send_role_info", None),
}
COMMANDS = {
    **SR_COMMANDS,
    "role_combat": ("gs上期剧诗", "send_poetry_abyss_info", {"is_unlock": False, "data": []}),
    "gcg/basicInfo": ("gs七圣数据总览", "send_gcg_pic", {"covers": []}),
    "gcg/deckList": (
        "gs我的卡组3",
        "send_deck_pic",
        {"deck_list": [{"name": "test deck"}]},
    ),
    "index": ("gs查询", "send_role_info", None),
}
HOST = "bbs-api-os.hoyolab.com"
ARGUMENTS = {
    "role_combat": (("need_detail", "true"), ("active", "2")),
    "challenge": (("need_all", "true"), ("schedule_type", "2")),
}


def profile(name):
    return "starrail" if name in SR_COMMANDS else "genshin"


def record_headers(name):
    headers = application_constants(name != "role_combat")
    if name in SR_COMMANDS:
        headers.update({"x-rpc-device_model": "Mi 10", "x-rpc-sys_version": "13"})
    return headers


def role_params(name):
    region = "prod_official_usa" if name in SR_COMMANDS else "os_usa"
    return {"role_id": session.UID, "server": region, **dict(ARGUMENTS.get(name, ()))}


def role_path(name):
    if name in SR_COMMANDS:
        return SR_PREFIX + name.removeprefix("sr_")
    prefix = "/game_record/app/genshin/api/" if name == "role_combat" else PREFIX
    return prefix + name


def business_body(name):
    if COMMANDS[name][2] is None:
        return {"retcode": 10102, "message": "private profile"}
    return {"retcode": 0, "data": COMMANDS[name][2]}


def native_cases(key, stored=False):
    assert key in ("genshin", "starrail") and not stored
    commands = [(label, row[0]) for label, row in COMMANDS.items() if profile(label) == key]
    prefix = "sr" if key == "starrail" else "gs"
    return [
        ("bind", "A", f"{prefix}绑定UID {session.UID}"),
        (
            "cookie",
            "A",
            f"core添加 account_id={session.ACCOUNT};cookie_token={session.COOKIE}",
        ),
        *[(label, "A", text) for label, text in commands],
        *([("index_repeat", "A", COMMANDS["index"][0])] if key == "genshin" else []),
        *[("other_" + label, "B", text) for label, text in commands],
    ]


@contextmanager
def trace(calls):
    previous = sys.getprofile()
    names = {row[1] for row in COMMANDS.values()} | {
        "send_link_uid_msg",
        "send_add_ck_msg",
    }

    def observe(frame, event, arg):
        if event == "call" and frame.f_code.co_name in names:
            name = frame.f_globals["__name__"] + "." + frame.f_code.co_name
            if name not in calls:
                calls.append(name)

    sys.setprofile(observe)
    try:
        yield
    finally:
        sys.setprofile(previous)


def native_main():
    from contracts.accounts import upstream_account_contract as contract

    ordinary = session.reply

    def reply(method, url, headers, key, calls, *, params=None, body=None):
        assert body is None
        response = ordinary(method, url, headers, key, calls, params=params)
        parsed = urlsplit(str(url))
        name = next((key for key in COMMANDS if parsed.path == role_path(key)), None)
        if parsed.hostname == HOST and name is not None:
            request = calls[-1]
            assert method == "GET" and {k: str(v) for k, v in request["query"].items()} == role_params(name)
            assert (
                request["synthetic_cookie"]
                and request["account_matched"]
                and request["proof_present"]
            )
            request["application_header_names"] = sorted(
                k.lower()
                for k in headers
                if k.lower()
                not in {
                    "host",
                    "connection",
                    "accept",
                    "accept-encoding",
                    "content-length",
                }
            )
            assert profile(name) == key
            expected = {k.lower(): v for k, v in record_headers(name).items()}
            device = account_test_device(TEST_ACCOUNT)
            expected.update(
                {"x-rpc-device_id": device["id"], "x-rpc-device_fp": device["fp"]}
            )
            actual = {k.lower(): v for k, v in headers.items()}
            assert set(request["application_header_names"]) == set(expected) | {
                "ds",
                "cookie",
            }
            assert all(actual[k] == v for k, v in expected.items())
            request["static_headers_and_registered_device_match"] = True
            return business_body(name)
        return response

    session.scenarios, session.reply, session.handler_trace = native_cases, reply, trace
    contract.__file__ = __file__
    contract.main()


class Scenario:
    account, token, overseas = TEST_ACCOUNT, session.COOKIE, True

    def __init__(self, name, allowed, native, together=False):
        self.name = name
        self.allowed = allowed
        self.additional = (
            tuple(Scenario(key, allowed, native) for key in SR_COMMANDS if key != name)
            if together else ()
        )
        note = SR_PREFIX + "note" if name in SR_COMMANDS else PREFIX + "dailyNote"
        self.role_path = role_path(name) if allowed else note
        entries = {row["case"]: row for row in native["cases"]}
        row = entries[name]
        package = "StarRailUID" if name in SR_COMMANDS else "GenshinUID"
        component = {
            "index": "genshinuid_roleinfo",
            "role_combat": "genshinuid_poetry_abyss",
            "challenge": "starrailuid_abyss",
            "rogue_tourn": "starrailuid_rogue",
            "sr_index": "starrailuid_roleinfo",
        }.get(name, "genshinuid_gcg")
        assert row["executed_handlers"] == [
            f"plugins.{package}.{package}.{component}." + COMMANDS[name][1]
        ]
        assert (
            len(row["http_details"]) == 1
            and row["http_details"][0]["path"] == role_path(name)
        )
        request = row["http_details"][0]
        assert {k: str(v) for k, v in request["query"].items()} == role_params(name) and not row["external_http"]
        assert request["method"] == "GET" and request["host"] == HOST
        assert all(
            request[field] is True
            for field in (
                "synthetic_cookie",
                "account_matched",
                "proof_present",
                "static_headers_and_registered_device_match",
            )
        )
        self.native_text = "".join(b["text"] for b in row["parts"] if "text" in b)
        other = entries["other_" + name]
        assert other["executed_handlers"] == row["executed_handlers"]
        assert not other["http_details"] and not other["external_http"]
        self.unbound = "".join(b["text"] for b in other["parts"] if "text" in b)
        assert "还没有绑定过uid" in self.unbound
        expected = {
            "role_combat": "[幻想真境剧诗] 你还没有解锁该模式！",
            "gcg/basicInfo": f"UID{session.UID}还没有开启七圣召唤玩法 或 未去米游社激活数据！",
            "gcg/deckList": "你没有第3套卡组！",
            "index": "已经设置了隐私",
            "sr_index": "已经设置了隐私",
            "challenge": "你还没有挑战本期深渊",
            "rogue_tourn": "你还没有挑战常规演算",
        }[name]
        assert expected in self.native_text
        if name == "index":
            second = entries["index_repeat"]
            assert second["executed_handlers"] == row["executed_handlers"]
            assert not second["http_details"] and not second["external_http"]
            assert second["parts"] == row["parts"]

    def watch_peer(self, stack, core):
        self.reuse = observe_read_reuse(stack)

    def test_plugin(self, generation):
        return generation / "source"

    def role_query(self, region):
        from ygl_test_subject.services.player_source import PlayerQueryField, PlayerRoleQuery

        fields = ()
        if self.name == "role_combat" and self.allowed:
            fields = (
                PlayerQueryField("need_detail", choices=("true",)),
                PlayerQueryField("active", choices=("1", "2"), optional=True),
            )
        elif self.name == "challenge" and self.allowed:
            fields = (
                PlayerQueryField("need_all", choices=("true",)),
                PlayerQueryField("schedule_type", choices=("1", "2")),
            )
        return PlayerRoleQuery("role_id", "server", (region,), fields)

    @property
    def role_arguments(self):
        return ARGUMENTS.get(self.name, ()) if self.allowed else ()

    def delivery_options(self):
        from ygl_test_subject.services.player_delivery import PlayerApplicationHeaders

        headers = PlayerApplicationHeaders(
            constants=tuple(application_constants(True).items()),
            issuer_device=True,
        )
        role_headers = PlayerApplicationHeaders(
            constants=tuple(record_headers(self.name).items()),
            issuer_device=True,
        )
        return {"account_headers": headers, "role_headers": role_headers}

    def resource_body(self, path):
        if path == CARD:
            return session.account_response(path, profile(self.name))
        assert self.allowed and path == self.role_path
        return business_body(self.name)

    def configure_app(self, app, peer):
        # The common peer receipt projects only a subset of application headers.
        # Compare all native fields at the TLS destination, including model and OS.
        from aiohttp import web

        device = account_test_device(self.account)
        expected = {k.lower(): v for k, v in record_headers(self.name).items()}
        expected.update({"x-rpc-device_id": device["id"], "x-rpc-device_fp": device["fp"]})
        self.verified_requests = 0
        role_paths = {case.role_path for case in (self, *self.additional)}

        @web.middleware
        async def inspect_request(request, handler):
            if request.path in role_paths:
                assert self.allowed and request.method == "GET"
                transport = {"host", "connection", "accept", "accept-encoding", "content-length"}
                names = {key.lower() for key in request.headers} - transport
                assert names == set(expected) | {"ds", "cookie"}
                assert all(request.headers.getall(k) == [v] for k, v in expected.items())
                assert all(len(request.headers.getall(k)) == 1 for k in ("ds", "cookie"))
                self.verified_requests += 1
            return await handler(request)

        app.middlewares.append(inspect_request)

    async def read(self, command, peer):
        peer.role_arguments = self.role_arguments
        before = len(peer.receipts)
        result = await command(COMMANDS[self.name][0])
        assert self.token not in repr(result)
        sent = peer.receipts[before:]
        if self.allowed:
            assert result.status.value == "success" and self.native_text == text(result)
            assert [r[:2] for r in sent] == [
                ("material", self.role_path),
                ("resource", self.role_path),
            ]
            assert all(dict(r[2]) == role_params(self.name) for r in sent)
            account, path, _ = peer.application_receipts[-1]
            assert (account, path) == (self.account, self.role_path)
        else:
            assert result.status.value == "error" and not sent
        return len(sent) // 2

    async def observe(self, command, peer, binding, digest):
        def device_for_account(subject):
            assert subject == self.account
            return account_test_device(subject)

        peer.device_for_account = device_for_account
        prefix = "sr" if self.name in SR_COMMANDS else "gs"
        assert (await command(f"{prefix}绑定UID {session.UID}")).status.value == "success"
        cookie = f"account_id={self.account};cookie_token={self.token}"
        before = len(peer.receipts)
        enrollment = await command("core添加 " + cookie)
        assert enrollment.status.value == "success" and self.token not in repr(
            enrollment
        )
        assert [r[:2] for r in peer.receipts[before:]] == [
            ("material", CARD),
            ("resource", CARD),
        ]
        cases = (self, *self.additional)
        reads = [await case.read(command, peer) for case in cases]
        repeat = None
        if self.allowed and self.name == "index":
            before = len(peer.receipts)
            approvals = len(self.reuse)
            repeated = await command(COMMANDS[self.name][0])
            assert repeated.status.value == "success" and self.native_text in text(
                repeated
            )
            assert not peer.receipts[before:]
            assert self.reuse[approvals:] == [True]
            repeat = {"native_repeat_reads": 0, "loader_repeat_reads": 0, "authorization_checks": 1}
        before = len(peer.receipts)
        for case in cases:
            other = await command(COMMANDS[case.name][0], "bob")
            assert other.status.value == "success" and case.unbound == text(other)
        assert (await command("fixture-revoke")).status.value == "success"
        for case in cases:
            assert (await command(COMMANDS[case.name][0])).status.value == "error"
        assert len(peer.receipts) == before
        assert self.verified_requests == sum(reads)
        return {
            "package": digest,
            "snapshot": binding[4],
            "worker": binding[2],
            "native_handler": COMMANDS[self.name][1],
            "resource": self.role_path,
            "region": role_params(self.name)["server"],
            "owner_matched_native_text": self.allowed,
            "role_grant": "matching" if self.allowed else "note_only",
            "enrollment_reads": 1,
            "owner_role_reads": sum(reads),
            "per_record_reads": {case.name: count for case, count in zip(cases, reads)},
            "other_owner_reads": 0,
            "revoked_reads": 0,
            "verified_reader_application_profile": self.allowed,
            "native_get_matched_role_and_application_headers": True,
            "repeat": repeat,
        }


def text(result):
    return result_text(result)


def main():
    session.ACCOUNT = TEST_ACCOUNT
    if "--mode" in sys.argv:
        return native_main()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", type=Path, required=True)
    add_paired_options(parser)
    parser.set_defaults(current=True)
    parser.add_argument("--record", choices=COMMANDS)
    parser.add_argument("--together", action="store_true", help="Use one enrollment for all Star Rail records")
    parser.add_argument("--grant", choices=("matching", "note_only"))
    parser.add_argument("--package", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--native", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.together and args.record not in SR_COMMANDS:
        parser.error("--together requires a Star Rail --record as the primary path")
    args.profile, args.source = profile(args.record), "sayu_player_os"
    selected = [args.record] if args.record else [n for n in COMMANDS if profile(n) == args.profile]
    raw = args.native.read_bytes()
    native = json.loads(raw)
    records = []
    if args.core_archive and not args.grant:
        # Each extracted Core has its own SDK and module registry. Keep a fresh
        # interpreter per policy so no import can refer to a removed checkout.
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "case.json"
            for name in selected:
                for grant in ("note_only", "matching"):
                    subprocess.run([
                        sys.executable, "-IB", "-X", "utf8", __file__, *sys.argv[1:],
                        "--record", name, "--grant", grant, "--output", output,
                    ], check=True, timeout=180)
                    case = json.loads(output.read_bytes())
                    assert case["native_sha256"] == sha256(raw).hexdigest()
                    records.extend(case["cases"])
        args.output.write_text(json.dumps({
            "native_sha256": sha256(raw).hexdigest(), "cases": records,
            "core_commit": args.core_commit, "core_archive_sha256": args.core_archive_sha256,
        }, indent=2), encoding="utf8")
        return
    for name in selected:
        for allowed in ([args.grant == "matching"] if args.grant else (False, True)):
            with tempfile.TemporaryDirectory(dir=ROOT) as folder:
                records.append(
                    asyncio.run(
                        check(args, Path(folder), Scenario(name, allowed, native, args.together))
                    )
                )
    args.output.write_text(
        json.dumps(
            {"native_sha256": sha256(raw).hexdigest(), "cases": records},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf8",
    )


if __name__ == "__main__":
    main()
