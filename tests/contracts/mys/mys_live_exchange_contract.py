"""Replay the account handler through the issuer's live exchange and recovery protocol."""

import argparse
import asyncio
from dataclasses import replace
from http.cookies import SimpleCookie
import json
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.mys.mys_package_session_fixture import ACCOUNT, UID, account_response
from contracts.mys.mys_reference_contract import Scenario as ProjectionScenario, sha
from contracts.delivery.player_delivery_contract import check


class Scenario(ProjectionScenario):
    def __init__(self, args, root):
        super().__init__(args, root)
        self.rotation = secrets.token_hex(21)
        self.rejected = secrets.token_hex(22)
        self.lost = secrets.token_hex(23)
        self.pending = secrets.token_hex(24)
        self.initial_read = sha(secrets.token_hex(32))
        self.issued = []
        self.recorded = {}
        self.desired_root = root
        self.native_python = args.native_python
        self.reference_root = args.reference_source
        self.native_requests = []

    def record_response(self, path, query):
        assert path in (self.card, self.path)
        expected = (
            {"uid": ACCOUNT}
            if path == self.card
            else {"role_id": UID, "server": self.region}
        )
        assert query == expected
        return account_response(path, self.game)

    async def native_wire(self, request):
        """Accept only the pinned OS operations, forwarded from the offline child."""
        from aiohttp import ClientSession, DummyCookieJar
        from contracts.mys.mys_reference_oracle import TICKET, COOKIE

        assert set(request) == {
            "method",
            "host",
            "path",
            "params",
            "json",
            "headers",
            "proof_present",
        }
        method, host, path = request["method"], request["host"], request["path"]
        params, body, headers = request["params"], request["json"], request["headers"]
        assert request["proof_present"] is True
        assert type(params) is dict and type(headers) is dict
        assert set(headers) <= {"cookie", "x-rpc-device_id", "x-rpc-device_fp"}
        cookies = SimpleCookie(headers.get("cookie", ""))
        values = {key: item.value for key, item in cookies.items()}
        device = self.peer.device_for_account(ACCOUNT)
        for key, value in (
            ("x-rpc-device_id", device["id"]),
            ("x-rpc-device_fp", device["fp"]),
        ):
            if key in headers:
                assert headers[key] == value
        if host == "bbs-api-os.hoyolab.com" and path in (self.card, self.path):
            assert method == "GET" and body is None and values == self.cookies
            result = self.record_response(path, params)
        else:
            if (method, host, path) == (
                "GET",
                "api-os-takumi.mihoyo.com",
                "/auth/api/getMultiTokenByLoginTicket",
            ):
                assert self.input_kind == "ticket" and not values and body is None
                assert params == {
                    "login_ticket": self.ticket,
                    "token_types": "3",
                    "uid": ACCOUNT,
                }
                target = TICKET
            elif (method, host, path) == (
                "POST",
                "sg-public-api.hoyoverse.com",
                "/account/ma-passport/token/getBySToken",
            ):
                assert not params and body == {"dst_token_types": [1, 2, 4]}
                assert values == {"stuid": ACCOUNT, "stoken": self.stored_session}
                assert {"x-rpc-device_id", "x-rpc-device_fp"} <= set(headers)
                target = COOKIE
            else:
                raise ValueError("unapproved native account request")
            # The child retains its generated proof. The cooperating test origin
            # validates a fresh loopback-only proof and the original synthetic input.
            proof = secrets.token_hex(32)
            self.native_exchange.proofs.add(proof)
            async with ClientSession(
                trust_env=False, cookie_jar=DummyCookieJar()
            ) as client:
                async with client.request(
                    method,
                    self.peer.config.issuer + target,
                    ssl=self.peer.config.tls,
                    headers={**headers, "DS": proof},
                    allow_redirects=False,
                    params=params,
                    json=body,
                ) as response:
                    assert response.status == 200
                    result = await response.json()
        self.native_requests.append({"method": method, "host": host, "path": path})
        return result

    def player_policy(self, owner):
        base = super().player_policy(owner)
        return replace(
            base,
            delivery=replace(
                base.delivery,
                issuer_references=False,
                exchange_path="/private-exchange",
            ),
        )

    def external_peer(self, policy):
        from tests.fixtures.player_delivery import player_peer
        from tests.fixtures.player_exchange import LiveIssuer

        self.live = LiveIssuer(self.desired_root / "partner.sqlite", self.issue)

        def configure(app, peer):
            from aiohttp import web
            from contracts.mys.mys_reference_oracle import COOKIE

            @web.middleware
            async def original_failure(request, handler):
                if (
                    request.path == COOKIE
                    and request.cookies.get("stoken") == self.rejected
                ):
                    assert request.method == "POST" and dict(request.cookies) == {
                        "stuid": ACCOUNT,
                        "stoken": self.rejected,
                    }
                    assert await request.json() == {"dst_token_types": [1, 2, 4]}
                    proof = request.headers["DS"]
                    assert proof in self.native_exchange.proofs
                    self.native_exchange.proofs.remove(proof)
                    self.negative_requests += 1
                    return web.json_response(
                        {"retcode": -100, "message": "fixture expired"}
                    )
                return await handler(request)

            self.negative_requests = 0
            app.middlewares.append(original_failure)
            self.live.configure(app, peer)
            self.native_exchange.configure(app, peer)

        def authorize(target):
            assert target["account"] == ACCOUNT
            assert target["credential_sha256"] == sha(self.serialized)
            return self.cookies.copy(), secrets.token_urlsafe(32)

        return player_peer(
            policy,
            configure_app=configure,
            material=authorize,
            reply=self.record_response,
        )

    async def original_failure(self):
        import aiohttp
        from contracts.mys.mys_reference_oracle import COOKIE

        native = self.native_exchange.project
        async with aiohttp.ClientSession(
            trust_env=False, cookie_jar=aiohttp.DummyCookieJar()
        ) as client:

            async def request(url, method, header, use_proxy, game_name, data):
                assert (
                    url == COOKIE
                    and method == "POST"
                    and use_proxy
                    and game_name == "account"
                )
                async with client.post(
                    self.peer.config.issuer + url,
                    ssl=self.peer.config.tls,
                    headers=header,
                    json=data,
                    allow_redirects=False,
                ) as response:
                    assert response.status == 200
                    result = await response.json()
                    return result["retcode"]

            native._mys_request = request
            return await native.get_cookie_token_by_stoken(
                self.rejected,
                ACCOUNT,
                f"stuid={ACCOUNT};stoken={self.rejected}",
                is_os=True,
            )

    def confirm(self, peer, sid):
        code = super().confirm(peer, sid)
        claims = peer.codes[code][1]
        del claims["private_references"]
        claims["exchange_inputs"] = {
            "session": [sha(self.ticket)],
            "cookie": [
                sha(v)
                for v in (
                    self.session_input,
                    self.rotation,
                    self.rejected,
                    self.lost,
                    self.pending,
                )
            ],
        }
        claims["credential_sha256"] = self.initial_read
        return code

    def next_record(self, value, cookie):
        cookies = {
            "account_id": ACCOUNT,
            "stoken": value,
            "stuid": ACCOUNT,
            "cookie_token": cookie,
        }
        return cookies, ";".join(f"{k}={v}" for k, v in cookies.items())

    def issue(self, kind, selector, claims):
        self.issued.append((kind, selector))
        granted = {k: list(values) for k, values in claims["exchange_inputs"].items()}
        if selector == sha(self.rejected):
            return -100, None, granted, claims["credential_sha256"]
        if kind == "session":
            assert selector == sha(self.ticket)
            granted["cookie"].append(sha(self.session))
            return 0, self.session, granted, claims["credential_sha256"]
        if selector in (sha(self.session_input), sha(self.session)):
            return 0, self.cookie, granted, sha(self.serialized)
        (value,) = [
            v for v in (self.rotation, self.lost, self.pending) if selector == sha(v)
        ]
        reference = "yglc1_" + secrets.token_hex(32)
        cookies, wire = self.next_record(value, reference)
        self.recorded[value] = cookies, wire
        return 0, reference, granted, sha(wire)

    async def check_restart(self, command, enable, login, binding, digest):
        async def reopen_and_rotate():
            assert len(self.issued) == (2 if self.input_kind == "ticket" else 1)
            self.first_exchange_count = len(self.issued)
            if self.native_python is not None:
                from contracts.mys.mys_native_enrollment import run_native

                self.native_enrollment = await run_native(
                    self, self.native_python, self.reference_root, binding
                )
                assert [r["path"] for r in self.native_requests] == (
                    (
                        ["/auth/api/getMultiTokenByLoginTicket"]
                        if self.input_kind == "ticket"
                        else []
                    )
                    + ["/account/ma-passport/token/getBySToken", self.card, self.path]
                )

            def enrollment(value):
                return f"core添加 account_id={ACCOUNT};stoken={value}"

            record = self.profile / "exchange-negative.jsonl"
            mark = len(self.peer.receipts)
            rejected = await command(enrollment(self.rejected))
            assert rejected.status.value == "success" and self.rows("alice") == [True]
            assert (
                self.peer.receipts[mark:] == []
                and json.loads(record.read_text().splitlines()[-1])
                == await self.original_failure()
                == -100
            )
            assert self.negative_requests == 1
            for _ in range(2):
                self.live.unconfirmed = True
                denied = await command(enrollment(self.pending))
                assert denied.status.value == "error" and self.rows("alice") == [True]
            assert self.issued.count(("cookie", sha(self.pending))) == 1
            self.live.unconfirmed = False
            for value, lose_response in ((self.rotation, False), (self.lost, True)):
                self.live.disconnect = lose_response
                if lose_response:
                    denied = await command(enrollment(value))
                    assert denied.status.value == "error" and self.rows("alice") == [
                        True
                    ]
                    self.live.disconnect = False
                    await enable(False)
                    await enable(True)
                previous = self.serialized
                # Only publish this record to the resource endpoint after the
                # issuer has actually issued it. Business input is never logged.
                original = self.live.issue

                def publish(kind, selector, grant):
                    outcome = original(kind, selector, grant)
                    self.cookies, self.serialized = self.recorded[value]
                    self.stored_session = value
                    return outcome

                self.live.issue = publish
                if lose_response:
                    self.cookies, self.serialized = self.recorded[value]
                    self.stored_session = value
                try:
                    result = await command(enrollment(value))
                finally:
                    self.live.issue = original
                assert result.status.value == "success", (
                    "rotation",
                    lose_response,
                    getattr(result.error, "code", None),
                )
                assert self.serialized != previous and self.rows("alice") == [True]
                assert self.issued.count(("cookie", sha(value))) == 1
            await enable(False)
            await enable(True)

        self.reopen = reopen_and_rotate
        report = await self.observe(command, self.peer, binding, digest)
        if self.native_python is not None:
            receipt = self.native_enrollment
            assert (
                receipt["daily_text"]
                == report["original_daily_text"].replace("\n", "").strip()
            )
            assert (
                receipt["owner_rows"] == report["owner_rows"]
                and receipt["other_rows"] == report["other_rows"]
            )
            encoded = json.dumps(receipt, ensure_ascii=False)
            assert all(
                v not in encoded
                for v in (self.ticket, self.session_input, self.session, self.cookie)
            )
            report["native_enrollment"] = receipt
            report["native_enrollment_requests"] = self.native_requests
        report.update(
            live_first_exchange_count=self.first_exchange_count,
            actual_business_error=-100,
            confirmed_rotations=2,
            unknown_submit_count=1,
            recovered_submit_count=1,
            issuer_accepted_inputs=len(self.issued),
            actual_role_card_reads=sum(
                r[0:2] == ("resource", self.card) for r in self.peer.receipts
            ),
            second_rotation_recovered_after_reopen=True,
            no_preissued_outputs=True,
        )
        if not self.development:
            names = set(
                (self.profile / "exchange-public-methods.txt").read_text().splitlines()
            )
            expected = {"get_cookie_token_by_stoken"}
            if self.input_kind == "ticket":
                expected.add("get_stoken_by_login_ticket")
            assert names == expected
            report["public_singleton_and_account_class_shared_active_methods"] = sorted(
                names
            )
        return report


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("package", "core", "native", "output", "reference-source"):
        p.add_argument("--" + name, type=Path, required=True)
    p.add_argument("--sha256", required=True)
    p.add_argument("--profile", choices=("genshin", "starrail"), required=True)
    p.add_argument("--kind", choices=("ticket", "session"), required=True)
    p.add_argument("--core-commit", required=True)
    p.add_argument(
        "--native-python",
        type=Path,
        help="Run the original enrollment and daily handlers in a fresh native database",
    )
    p.add_argument(
        "--development",
        action="store_true",
        help="Exercise an uncommitted private Core checkout",
    )
    args = p.parse_args()
    args.source = "sayu_player_os"
    head = subprocess.check_output(
        ["git", "-C", str(args.core), "rev-parse", "HEAD"], text=True
    ).strip()
    assert head == args.core_commit
    if not args.development:
        assert (
            subprocess.run(
                ["git", "-C", str(args.core), "diff", "--quiet", "HEAD"]
            ).returncode
            == 0
        )
    with tempfile.TemporaryDirectory(dir=Path.cwd()) as folder:
        root = Path(folder)
        scenario = Scenario(args, root)
        scenario.development = args.development
        scenario.worker_script = __file__
        report = asyncio.run(check(args, root, scenario))
    report["core_commit"], report["development_checkout"] = head, args.development
    args.output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8"
    )


if __name__ == "__main__":
    if sys.argv[1:2] == ["--worker-child"]:
        from contracts.mys.mys_reference_contract import main as base_main

        # Reuse the frozen50 hash-only dictionary-return trace. Capture the
        # original package's explicit integer business result as well.
        original_profile = sys.setprofile

        def install(observer):
            if observer is None:
                original_profile(None)
                return

            def traced(frame, event, result):
                observer(frame, event, result)
                if (
                    event == "call"
                    and frame.f_globals.get("__name__") == "plugin_account_intake"
                    and frame.f_code.co_name
                    in {"get_stoken_by_login_ticket", "get_cookie_token_by_stoken"}
                ):
                    account = sys.modules.get(
                        "gsuid_core.utils.api.mys.account_request"
                    )
                    api = sys.modules["gsuid_core.utils.api.mys_api"].mys_api
                    if account is not None and all(
                        getattr(
                            getattr(obj, frame.f_code.co_name, None), "__code__", None
                        )
                        is frame.f_code
                        for obj in (account.AccountMysApi, api)
                    ):
                        with (Path(sys.argv[-1]) / "exchange-public-methods.txt").open(
                            "a"
                        ) as out:
                            out.write(frame.f_code.co_name + "\n")
                if (
                    event == "return"
                    and type(result) is int
                    and result < 0
                    and frame.f_globals.get("__name__") == "plugin_account_intake"
                    and frame.f_code.co_name == "get_cookie_token_by_stoken"
                ):
                    with (Path(sys.argv[-1]) / "exchange-negative.jsonl").open(
                        "a"
                    ) as out:
                        out.write(json.dumps(result) + "\n")

            original_profile(traced)

        sys.setprofile = install
        base_main()
    else:
        main()
