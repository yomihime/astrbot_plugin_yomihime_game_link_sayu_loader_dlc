"""Exercise automatic ticket-region selection with isolated TLS publishers and a frozen SDK.

The native API and its HTTP retry loop are taken from verified reference blobs.
The native transport forwards the synthetic ticket query to a test origin;
its device and proof headers stay inside the fixture.
Use --expect-single-issuer for the historical Core that accepts one issuer per
module. In default mode each source requires its own successful login.
"""

import argparse
import ast
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
from types import MethodType, SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.mys.mys_exchange_arguments_contract import Arguments
from contracts.mys.mys_package_session_fixture import ACCOUNT, UID
from contracts.mys.mys_reference_contract import sha
from contracts.mys.mys_reference_oracle import fingerprint, TICKET, TICKET_CN
from contracts.delivery.player_delivery_contract import add_core_archive_options, check, offline_worker, private_text

BASE_BLOB = "040b26008d0c1b57797a4d9770baa2bef8d05db8"
BUSINESS_CODES = {
    "cn_ok": (0, 0),
    "os_ok": (-101, 0),
    "missing_os": (-101, 0),
    "both_refuse": (-101, -102),
    "unconfirmed": (None, 0),
}


def native_transport(project, reference, peers, notifications):
    """Install the pinned _mys_request body; route transport exclusively to the two peers."""
    code = (reference / "gsuid_core/utils/api/mys/base_request.py").read_bytes()
    assert (
        hashlib.sha1(b"blob " + str(len(code)).encode() + b"\0" + code).hexdigest()
        == BASE_BLOB
    )
    tree = ast.parse(code)
    base = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "BaseMysApi"
    )
    operation = next(n for n in base.body if getattr(n, "name", "") == "_mys_request")
    approved = {TICKET_CN: peers["cn"].config, TICKET: peers["os"].config}

    class LocalSession:
        def __init__(self, *, connector, base_url):
            assert base_url is None
            self.real = aiohttp.ClientSession(
                connector=connector,
                trust_env=False,
                cookie_jar=aiohttp.DummyCookieJar(),
            )

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            await self.real.close()

        def request(self, method, url, **kwargs):
            policy = approved[url]
            assert method == "GET" and not kwargs["json"]
            # Device fields are irrelevant to region selection and are never forwarded.
            headers = kwargs.pop("headers")
            assert ("DS" in headers) == (url == TICKET)
            return self.real.request(
                method,
                policy.issuer + url,
                ssl=policy.tls,
                allow_redirects=False,
                **kwargs,
            )

    class ErrorSink:
        async def t(self, text, **kwargs):
            return "request_error"

        async def send(self, label):
            notifications.append(label)

    defs = [
        n
        for n in tree.body
        if isinstance(n, ast.Assign)
        and isinstance(n.targets[0], ast.Name)
        and n.targets[0].id in {"_DEAD_CODE", "_NON_GAME_UID_NAMES"}
    ]
    assert len(defs) == 2
    env = dict(
        aiohttp=SimpleNamespace(
            ClientSession=LocalSession,
            ClientTimeout=aiohttp.ClientTimeout,
            ClientConnectionError=aiohttp.ClientConnectionError,
        ),
        asyncio=asyncio,
        TCPConnector=aiohttp.TCPConnector,
        ssl_context=None,
        call_bot=ErrorSink,
        logger=SimpleNamespace(debug=lambda *_: None),
        t=lambda *args, **kwargs: None,
    )
    exec(
        compile(
            ast.Module(
                [
                    ast.parse("from __future__ import annotations").body[0],
                    *defs,
                    operation,
                ],
                [],
            ),
            "verified_base_request.py",
            "exec",
        ),
        env,
    )
    project._mys_request = MethodType(env["_mys_request"], project)


def check_composition(root, peers):
    from tests.services.test_admin_operations import _Renderer, _MessagePort
    from ygl_test_subject.infrastructure.http_transport import AioHttpTransport
    from ygl_test_subject.services.core_runtime import CoreRuntime
    from yomihime_game_link_sdk import DisplayLimits

    issuers = tuple(p.config for p in peers.values())
    assert (
        len({i.policy.source_id for i in issuers})
        == len({i.public_key for i in issuers})
        == 2
    )
    assert (
        len({i.policy.module_id for i in issuers}) == 1
        and len({i.issuer for i in issuers}) == 2
    )
    try:
        CoreRuntime(
            database=root / "dual.sqlite",
            extension_root=root / "extensions",
            file_root=root / "dual-files",
            secret_root=root / "dual-secrets",
            secret_codec=None,
            renderer=_Renderer(),
            display_limits=DisplayLimits(2, 4096),
            message_port=_MessagePort(),
            http_transport=AioHttpTransport(),
            host_ingress_validator=lambda *_: False,
            admin_context_validator=lambda *_: False,
            config_principal_id="fixture",
            identity_namespace="fixture",
            player_issuers=issuers,
            player_read_policies=tuple(i.policy for i in issuers),
        )
    except ValueError as exc:
        if str(exc) == "player issuer needs one approved module policy":
            return str(exc)
        raise
    raise AssertionError(
        "Core accepted both issuers; exercise the newly available authorization flow"
    )


class Regions(Arguments):
    def __init__(self, args, root):
        super().__init__(args, root)
        self.worker_script = __file__
        self.inputs = {key: secrets.token_hex(24) for key in BUSINESS_CODES}
        self.by_digest = {sha(value): key for key, value in self.inputs.items()}
        self.native_visits = []
        self.legacy = args.expect_single_issuer
        self.initial_login_source = None if self.legacy else "sayu_player_cn"
        self.sessions = {"cn": self.session, "os": "ygls1_" + secrets.token_hex(32)}

    def confirm(self, peer, session):
        code = peer.confirm(
            session,
            ACCOUNT,
            self.serialized.encode(),
            role=UID,
            region=peer.policy.role_query.regions[0],
        )
        claims = peer.codes[code][1]
        claims["exchange_inputs"] = {"session": list(self.by_digest), "cookie": []}
        claims["credential_sha256"] = self.initial_read
        return code

    def issue_at(self, zone, kind, selector, claims):
        case = self.by_digest[selector]
        assert kind == "session" and claims["sub"] == ACCOUNT
        self.issued.append((zone, case))
        code = BUSINESS_CODES[case][zone == "os"]
        return (
            code or 0,
            None if code else self.sessions[zone],
            claims["exchange_inputs"],
            claims["credential_sha256"],
        )

    def configure(self, zone):
        def setup(app, peer):
            self.live_origins[zone].configure(app, peer)

            async def native(request):
                q = dict(request.query)
                case = self.by_digest[sha(q["login_ticket"])]
                assert q == {
                    "login_ticket": self.inputs[case],
                    "token_types": "3",
                    "uid": ACCOUNT,
                }
                self.native_visits.append(zone)
                result = BUSINESS_CODES[case][zone == "os"]
                if result is None:
                    return web.Response(text="no confirmed receipt")
                return web.json_response(
                    {
                        "retcode": result,
                        "data": {
                            "list": [{"name": "stoken", "token": self.sessions[zone]}]
                        }
                        if result == 0
                        else {},
                    }
                )

            app.router.add_get(TICKET_CN if zone == "cn" else TICKET, native)

        return setup

    @asynccontextmanager
    async def external_peer(self, policy):
        from tests.fixtures.player_delivery import player_peer
        from tests.fixtures.player_exchange import LiveIssuer

        from functools import partial
        from ygl_test_subject.services.player_source import PlayerRoleQuery

        self.live_origins = {
            zone: LiveIssuer(
                self.desired_root / (zone + "-issuer.sqlite"),
                partial(self.issue_at, zone),
            )
            for zone in ("cn", "os")
        }
        region = "os_usa" if self.game == "genshin" else "prod_official_usa"
        os_policy = replace(
            policy,
            source_id="sayu_player_os",
            host="bbs-api-os.hoyolab.com",
            path=self.path,
            role_query=PlayerRoleQuery("role_id", "server", (region,)),
        )
        async with AsyncExitStack() as stack:
            self.peers = {}
            for zone, declaration in (("cn", policy), ("os", os_policy)):
                self.peers[zone] = await stack.enter_async_context(
                    player_peer(
                        declaration,
                        issuer_host=zone + "-identity.example.test",
                        configure_app=self.configure(zone),
                    )
                )
            self.approved_peers = (
                (self.peers["cn"],) if self.legacy else tuple(self.peers.values())
            )
            origins = {
                (urlsplit(p.config.issuer).hostname, urlsplit(p.config.issuer).port)
                for p in self.peers.values()
            }

            async def resolve(connector, host, port, traces=None):
                if (host, port) not in origins:
                    raise AssertionError("unregistered test destination")
                return [
                    dict(
                        hostname=host,
                        host="127.0.0.1",
                        port=port,
                        family=socket.AF_INET,
                        proto=0,
                        flags=0,
                    )
                ]

            stack.enter_context(
                patch.object(aiohttp.TCPConnector, "_resolve_host", resolve)
            )
            yield self.peers["cn"]

    async def check_restart(self, command, enable, login, binding, digest):
        from sayu_loader.sayu.player_http import PlayerReads

        native_results = {}
        native_projections = {}
        boundary = (
            check_composition(self.desired_root, self.peers) if self.legacy else None
        )
        notices = []
        project = self.native_exchange.project
        native_transport(project, self.reference_root, self.peers, notices)
        for case, ticket in self.inputs.items():
            self.native_visits.clear()
            notices.clear()
            result = await project.get_stoken_by_login_ticket(ticket, ACCOUNT)
            expected = (
                {
                    "cn_ok": ["cn"],
                    "os_ok": ["cn", "os"],
                    "missing_os": ["cn", "os"],
                    "both_refuse": ["cn", "os"],
                    "unconfirmed": ["cn", "cn", "os"],
                }
            )[case]
            assert self.native_visits == expected and len(notices) == (
                2 if case == "unconfirmed" else 0
            )
            assert result == (
                -102
                if case == "both_refuse"
                else {
                    "list": [{"name": "stoken", "token": self.sessions[expected[-1]]}]
                }
            )
            native_projections[case] = "projection " + fingerprint(result)
            native_results[case] = dict(
                origins=expected,
                request_error_notifications=len(notices),
                returned=result if isinstance(result, int) else "confirmed_session",
            )

        frames = []
        original = PlayerReads._exchange_reference

        async def observe(scope, frame, source, selector, seq):
            reply = await original(scope, frame, source, selector, seq)
            frames.append([source, reply.get("error", reply.get("code"))])
            return reply

        observed = {}

        async def run(case, who="alice", account=ACCOUNT):
            frames.clear()
            mark = len(self.issued)
            marks = {z: len(live.actions) for z, live in self.live_origins.items()}
            response = await command(
                f"exchangefixture ticket auto {account} {self.inputs[case]}", who
            )
            return response, dict(
                status=response.status.value,
                calls=list(frames),
                issues=[zone for zone, _ in self.issued[mark:]],
                partner_actions={
                    z: [a for a, _ in live.actions[marks[z] :]]
                    for z, live in self.live_origins.items()
                },
            )

        cn_id, os_id = "sayu_player_cn", "sayu_player_os"
        with patch.object(PlayerReads, "_exchange_reference", observe):
            _, missing = await run("missing_os")
            assert (
                missing["status"] == "error"
                and missing["calls"]
                == [[cn_id, -101], [os_id, "player_read_unavailable"]]
                and missing["issues"] == ["cn"]
                and not missing["partner_actions"]["os"]
            )
            observed["missing_os"] = missing
            if not self.legacy:
                await login(os_id)
            # Expected origin sequence, independently observed remote submissions,
            # and whether the original method's complete return should be delivered.
            denied_os = (
                [[cn_id, -101], [os_id, "player_read_unavailable"]],
                ["cn"],
                False,
            )
            checks = {
                "cn_ok": ([[cn_id, 0]], ["cn"], True),
                "unconfirmed": ([[cn_id, "player_exchange_unknown"]], ["cn"], False),
            }
            for case in ("os_ok", "both_refuse"):
                checks[case] = (
                    denied_os
                    if self.legacy
                    else (
                        [[cn_id, -101], [os_id, BUSINESS_CODES[case][1]]],
                        ["cn", "os"],
                        True,
                    )
                )
            for case, (calls, submissions, delivered) in checks.items():
                self.live_origins["cn"].unconfirmed = case == "unconfirmed"
                result, record = await run(case)
                assert record["calls"] == calls and record["issues"] == submissions, (
                    record
                )
                assert result.status.value == ("success" if delivered else "error"), (
                    record
                )
                for zone, actions in record["partner_actions"].items():
                    assert actions == (
                        ["status", "exchange"] if zone in submissions else []
                    ), record
                if delivered:
                    assert private_text(result) == native_projections[case]
                observed[case] = record
            self.live_origins["cn"].unconfirmed = True
            _, repeat = await run("unconfirmed")
            assert (
                repeat["status"] == "error"
                and repeat["calls"] == [[cn_id, "player_exchange_unknown"]]
                and repeat["issues"] == []
                and repeat["partner_actions"] == {"cn": ["status"], "os": []}
            )
            observed["repeat_unconfirmed"] = repeat
            for case, who, account in (
                ("other_actor", "bob", ACCOUNT),
                ("other_account", "alice", str(int(ACCOUNT) + 1)),
            ):
                _, denied = await run("cn_ok", who, account)
                assert (
                    denied["status"] == "error"
                    and denied["calls"] == [[cn_id, "player_read_unavailable"]]
                    and not denied["issues"]
                    and not any(denied["partner_actions"].values())
                )
                observed[case] = denied
        return dict(
            package=digest,
            worker=binding[2],
            snapshot=binding[4],
            profile=self.game,
            pinned_native=native_results,
            sdk_results=observed,
            dual_issuer_composition_error=boundary,
            dual_issuer_business_comparison="unavailable"
            if self.legacy
            else "confirmed",
        )


def main():
    if sys.argv[1:2] == ["--worker-child"]:
        return offline_worker(*sys.argv[2:])
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("package", "core", "native", "reference-source", "output"):
        parser.add_argument("--" + field, required=True, type=Path)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--core-commit", required=True)
    parser.add_argument("--profile", required=True, choices=("genshin", "starrail"))
    parser.add_argument(
        "--expect-single-issuer",
        action="store_true",
        help="Assert the historical Core composition refusal",
    )
    add_core_archive_options(parser)
    args = parser.parse_args()
    args.v2 = False
    args.native_python, args.kind, args.territory, args.source = (
        None,
        "ticket",
        "cn",
        "sayu_player_cn",
    )
    head = subprocess.check_output(
        ["git", "-C", str(args.core), "rev-parse", "HEAD"], text=True
    ).strip()
    assert head == args.core_commit
    subprocess.run(["git", "-C", str(args.core), "diff", "--quiet", "HEAD"], check=True)
    with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp:
        root = Path(tmp)
        report = asyncio.run(check(args, root, Regions(args, root)))
    report["core_commit"] = head
    report["core_archive_sha256"] = args.core_archive_sha256
    args.output.write_text(json.dumps(report, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
