"""Run one test plugin on native GsCore and a packaged private account channel.

Use --mode native --current --mys-session --profile genshin/starrail first, then supply
the resulting --native report and both sealed archives.
"""

import argparse
import asyncio
import json
import runpy
import shutil
import sys
import tempfile
from functools import partial
from hashlib import sha256
from pathlib import Path

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.delivery.player_delivery_contract import (
    ROOT,
    add_core_archive_options,
    check,
    private_text,
)
from contracts.mys import mys_package_session_fixture as session
from contracts.mys.mys_role_card_contract import application_constants
from contracts.support.reference import COMMIT, verified_cases

PLUGIN = ROOT / "tests/player_fixture/exchange_arguments.py"
ACCOUNT = session.ACCOUNT
ENDPOINT = "https://api-takumi.mihoyo.com/auth/api/getCookieAccountInfoByGameToken"
CASES = (
    ("short", "game", "first"),
    ("explicit", "game_explicit", "second"),
    ("rejected", "game_explicit", "expired"),
    ("recovered", "game", "last"),
)


def digest(value):
    return sha256(value.encode("ascii")).hexdigest()


def result(value):
    if value == "expired":
        return -100
    return {"uid": ACCOUNT, "cookie_token": "yglc1_" + digest("fixture:" + value)}


def command_text(method, value, account=ACCOUNT):
    return f"exchangefixture {method} cn {account} {value}"


def native():
    from contracts.accounts import upstream_account_contract as runner

    def scenarios(key, stored):
        assert key in ("genshin", "starrail") and not stored
        runpy.run_path(str(PLUGIN))
        pending = iter(CASES)

        def provider(method, url, headers, profile, calls, *, params=None, body=None):
            label, _, value = next(pending)
            assert key == profile and method == "GET" and str(url) == ENDPOINT
            assert params == {"game_token": value, "account_id": ACCOUNT}
            assert body is None and dict(headers) == application_constants(False)
            calls.append({"checked_get": label})
            data = result(value)
            return {"retcode": data} if type(data) is int else {"retcode": 0, "data": data}

        session.reply = provider
        session.handler_trace = partial(session.handler_trace, extra=("exchange",))
        return [(label, "A", command_text(method, value)) for label, method, value in CASES]

    session.scenarios = scenarios
    runner.__file__ = __file__
    runner.main(inherit_path=False, primary_adapter="test-platform-1")


def authorized_input(value):
    # Independently construct the issuer's grant from the two native GET fields.
    return digest(f'["game-cookie-v1","{ACCOUNT}","{digest(value)}"]')


def game_application():
    # Native get_cookie_token and get_cookie_token_by_game_token share a GET.
    return digest(json.dumps([
        "game-cookie-cn-v1", "GET", ENDPOINT,
        sorted((key.lower(), value) for key, value in application_constants(False).items()),
        ["game_token", "account_id"],
    ], separators=(",", ":")))


class GameCookie:
    native_reference = COMMIT
    overseas = False
    account, token = ACCOUNT, session.COOKIE
    initial_login_source = "sayu_player_cn"

    def __init__(self, args, root):
        self.root = root
        self.package = json.loads((ROOT / "profiles/lock.json").read_bytes())[args.profile]["package"]
        self.region = "cn_gf01" if args.profile == "genshin" else "prod_gf_cn"
        self.native = verified_cases(args.native.read_bytes(), args.profile)
        self.issued = []
        self.allowed = {authorized_input(v): v for _, _, v in CASES}

    def test_plugin(self, generation):
        folder = generation / "fixture" / self.package
        folder.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(PLUGIN, folder / "__init__.py")
        return folder.parent

    def delivery_options(self):
        return {"exchange_path": "/private-exchange", "bind_cookie_application": True}

    def external_peer(self, policy):
        from tests.fixtures.player_delivery import player_peer
        from tests.fixtures.player_exchange import LiveIssuer

        def issue(kind, selector, claims):
            assert kind == "cookie" and claims["sub"] == ACCOUNT
            assert claims["cookie_application_sha256"] == game_application()
            value = self.allowed[selector]
            self.issued.append(value)
            data = result(value)
            if type(data) is int:
                return data, None, claims["exchange_inputs"], claims["credential_sha256"]
            reference = data["cookie_token"]
            return 0, reference, claims["exchange_inputs"], digest(f"account_id={ACCOUNT};cookie_token={reference}")

        self.live = LiveIssuer(self.root / "issuer.sqlite", issue)
        return player_peer(policy, configure_app=self.live.configure)

    def confirm(self, peer, sid):
        code = peer.confirm(sid, ACCOUNT, b"fixture", role="100000001", region=self.region)
        peer.codes[code][1]["cookie_application_sha256"] = game_application()
        peer.codes[code][1]["exchange_inputs"] = {"session": [], "cookie": [*self.allowed, digest("session-only")]}
        return code

    async def check_restart(self, command, enable, login, binding, package):
        for index, (row, (label, method, value)) in enumerate(zip(self.native, CASES, strict=True)):
            assert row["input"] == command_text(method, value) and row["case"] == label
            assert row["adapter"] == "test-platform-1" and not row["external_http"]
            assert row["http_details"] == [{"checked_get": label}]
            assert len(row["executed_handlers"]) == 1 and row["executed_handlers"][0].endswith(".exchange")
            if index == 1:
                await enable(False)
                await enable(True)
                for text, actor in (
                    (command_text(method, value), "bob"),
                    (command_text(method, value, ACCOUNT + "0"), "alice"),
                    (command_text("cookie", value), "alice"),
                    (command_text(method, "session-only"), "alice"),
                ):
                    denied = await command(text, actor)
                    assert denied.status.value == "error" and denied.document is None
                assert self.issued == ["first"]
            reply = await command(row["input"])
            text = private_text(reply)
            expected = digest(json.dumps(result(value), sort_keys=True, separators=(",", ":")))
            assert row["parts"] == [{"text": text}] and text == "projection " + expected
        assert self.issued == [v for _, _, v in CASES]
        assert self.live.actions == [("status", "cookie"), ("exchange", "cookie")] * len(CASES)
        return dict(package=package, worker=binding[2], snapshot=binding[4],
                    matched=[label for label, _, _ in CASES], denied=4, reopened=True)


def compare_game_token(case, native_run, description):
    if "--mode" in sys.argv:
        if "--current" not in sys.argv:
            raise ValueError("game token comparisons require --current")
        return native_run()
    parser = argparse.ArgumentParser(description=description)
    add_core_archive_options(parser)
    for name in ("core", "native", "package", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--core-commit", required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--profile", choices=("genshin", "starrail"), required=True)
    args = parser.parse_args()
    args.source = case.initial_login_source
    with tempfile.TemporaryDirectory(dir=ROOT / ".sayu-local") as folder:
        root = Path(folder)
        report = asyncio.run(check(args, root, case(args, root)))
    report.update(reference=case.native_reference, core=args.core_commit, core_archive=args.core_archive_sha256,
                  native_sha256=sha256(args.native.read_bytes()).hexdigest())
    args.output.write_text(json.dumps(report, indent=2), encoding="utf8")


if __name__ == "__main__":
    compare_game_token(GameCookie, native, __doc__)
