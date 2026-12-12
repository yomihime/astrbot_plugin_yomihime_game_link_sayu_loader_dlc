"""Verify protected role-record GETs through the original Genshin handlers and Core TLS."""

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

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mys_package_session_fixture as session
from mys_role_card_contract import account_test_device, application_constants
from player_delivery_contract import ROOT, add_core_archive_options, check

TEST_ACCOUNT = "700000007"
PREFIX = "/game_record/genshin/api/"
CARD = "/game_record/card/wapi/getGameRecordCard"
COMMANDS = {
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
ROLE = {"role_id": session.UID, "server": "os_usa"}
COMBAT_ARGUMENTS = (("need_detail", "true"), ("active", "2"))


def role_params(name):
    return dict(ROLE, **dict(COMBAT_ARGUMENTS)) if name == "role_combat" else ROLE


def role_path(name):
    prefix = "/game_record/app/genshin/api/" if name == "role_combat" else PREFIX
    return prefix + name


def business_body(name):
    if name == "index":
        return {"retcode": 10102, "message": "private profile"}
    return {"retcode": 0, "data": COMMANDS[name][2]}


def native_cases(key, stored=False):
    assert key == "genshin" and not stored
    return [
        ("bind", "A", f"gs绑定UID {session.UID}"),
        (
            "cookie",
            "A",
            f"core添加 account_id={session.ACCOUNT};cookie_token={session.COOKIE}",
        ),
        *[(label, "A", row[0]) for label, row in COMMANDS.items()],
        ("index_repeat", "A", COMMANDS["index"][0]),
        ("other", "B", COMMANDS["gcg/basicInfo"][0]),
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
    import upstream_account_contract as contract

    ordinary = session.reply

    def reply(method, url, headers, key, calls, *, params=None):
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
            expected = {k.lower(): v for k, v in application_constants(name != "role_combat").items()}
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

    def __init__(self, name, allowed, native):
        self.name = name
        self.allowed = allowed
        self.role_path = role_path(name if allowed else "dailyNote")
        entries = {row["case"]: row for row in native["cases"]}
        row = entries[name]
        component = "genshinuid_roleinfo" if name == "index" else "genshinuid_gcg"
        if name == "role_combat":
            component = "genshinuid_poetry_abyss"
        assert row["executed_handlers"] == [
            f"plugins.GenshinUID.GenshinUID.{component}." + COMMANDS[name][1]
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
        expected = {
            "role_combat": "[幻想真境剧诗] 你还没有解锁该模式！",
            "gcg/basicInfo": f"UID{session.UID}还没有开启七圣召唤玩法 或 未去米游社激活数据！",
            "gcg/deckList": "你没有第3套卡组！",
            "index": "已经设置了隐私",
        }[name]
        assert expected in self.native_text
        if name == "index":
            second = entries["index_repeat"]
            assert second["executed_handlers"] == row["executed_handlers"]
            assert not second["http_details"] and not second["external_http"]
            assert second["parts"] == row["parts"]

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
        return PlayerRoleQuery("role_id", "server", (region,), fields)

    @property
    def role_arguments(self):
        return COMBAT_ARGUMENTS if self.name == "role_combat" and self.allowed else ()

    def delivery_options(self):
        from ygl_test_subject.services.player_delivery import PlayerApplicationHeaders

        headers = PlayerApplicationHeaders(
            constants=tuple(application_constants(True).items()),
            issuer_device=True,
        )
        role_headers = PlayerApplicationHeaders(
            constants=tuple(application_constants(self.name != "role_combat").items()),
            issuer_device=True,
        )
        return {"account_headers": headers, "role_headers": role_headers}

    def resource_body(self, path):
        if path == CARD:
            return session.account_response(path, "genshin")
        assert self.allowed and path == self.role_path
        return business_body(self.name)

    async def observe(self, command, peer, binding, digest):
        def text(result):
            return "".join(
                b.text for b in result.document.ordered_blocks if b.kind == "text"
            )

        def device_for_account(subject):
            assert subject == self.account
            return account_test_device(subject)

        peer.device_for_account = device_for_account
        peer.role_arguments = self.role_arguments
        assert (await command(f"gs绑定UID {session.UID}")).status.value == "success"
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
        before = len(peer.receipts)
        result = await command(COMMANDS[self.name][0])
        assert self.token not in repr(result)
        sent = peer.receipts[before:]
        if self.allowed:
            assert result.status.value == "success" and self.native_text in text(result)
            assert [r[:2] for r in sent] == [
                ("material", self.role_path),
                ("resource", self.role_path),
            ]
            assert all(dict(r[2]) == role_params(self.name) for r in sent)
            account, path, headers = peer.application_receipts[-1]
            assert (account, path) == (self.account, self.role_path)
            device = account_test_device(self.account)
            assert headers == {
                **application_constants(self.name != "role_combat"),
                "x-rpc-device_id": device["id"],
                "x-rpc-device_fp": device["fp"],
            }
        else:
            assert result.status.value == "error" and not sent
        repeat = None
        if self.allowed and self.name == "index":
            before = len(peer.receipts)
            repeated = await command(COMMANDS[self.name][0])
            assert repeated.status.value == "success" and self.native_text in text(
                repeated
            )
            assert [r[:2] for r in peer.receipts[before:]] == [
                ("material", self.role_path),
                ("resource", self.role_path),
            ]
            repeat = {
                "native_repeat_reads": 0,
                "loader_repeat_reads": 1,
                "reason": "A new private invocation revalidates current publisher authorization.",
            }
        before = len(peer.receipts)
        assert "还没有绑定过uid" in text(await command(COMMANDS[self.name][0], "bob"))
        assert (await command("fixture-revoke")).status.value == "success"
        assert (await command(COMMANDS[self.name][0])).status.value == "error"
        assert len(peer.receipts) == before
        return {
            "package": digest,
            "snapshot": binding[4],
            "worker": binding[2],
            "native_handler": COMMANDS[self.name][1],
            "resource": self.role_path,
            "region": ROLE["server"],
            "owner_matched_native_text": self.allowed,
            "role_grant": "matching" if self.allowed else "note_only",
            "enrollment_reads": 1,
            "owner_role_reads": len(sent) // 2,
            "other_owner_reads": 0,
            "revoked_reads": 0,
            "verified_reader_application_profile": self.allowed,
            "native_get_matched_role_and_application_headers": True,
            "repeat": repeat,
        }


def main():
    session.ACCOUNT = TEST_ACCOUNT
    if "--mode" in sys.argv:
        return native_main()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", type=Path, required=True)
    parser.add_argument("--core-commit")
    add_core_archive_options(parser)
    parser.add_argument("--record", choices=COMMANDS)
    parser.add_argument("--grant", choices=("matching", "note_only"))
    parser.add_argument("--package", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--native", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.profile, args.source = "genshin", "sayu_player_os"
    raw = args.native.read_bytes()
    native = json.loads(raw)
    records = []
    if args.core_archive and not args.grant:
        # Each extracted Core has its own SDK and module registry. Keep a fresh
        # interpreter per policy so no import can refer to a removed checkout.
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "case.json"
            for name in ([args.record] if args.record else COMMANDS):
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
    for name in ([args.record] if args.record else COMMANDS):
        for allowed in ([args.grant == "matching"] if args.grant else (False, True)):
            with tempfile.TemporaryDirectory(dir=ROOT) as folder:
                records.append(
                    asyncio.run(
                        check(args, Path(folder), Scenario(name, allowed, native))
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
