"""Compare account method arguments through a frozen worker and loopback issuer."""

import asyncio
import json
import subprocess
import sys
import tempfile
from contextlib import asynccontextmanager
from dataclasses import replace
from hashlib import md5, sha256
from pathlib import Path
from uuid import NAMESPACE_URL, uuid3

from contracts.cli import case_command
from contracts.delivery.player_delivery_contract import add_core_archive_options, check, offline_worker
from contracts.support.host_fixture import private_text
from contracts.mys.fixture_role_ids import NOTE_DEVICE
from contracts.mys.mys_live_exchange_contract import Scenario as LiveExchange
from contracts.mys.mys_package_session_fixture import ACCOUNT
from contracts.mys.mys_reference_contract import COOKIE, COOKIE_CN, TICKET, TICKET_CN, fingerprint
from contracts.mys.mys_role_card_contract import application_constants
from contracts.mys.player import EXCHANGE, digest as sha, install_probe


def template(values):
    return sha256(json.dumps(values, separators=(",", ":")).encode("ascii")).hexdigest()


def account_device(account):
    # Calculated from the synthetic publisher ID, independent of the role seed.
    device = str(uuid3(NAMESPACE_URL, str(account)))
    return device, md5(device.encode(), usedforsecurity=False).hexdigest()[:13]


def account_cookie_application(account):
    device, fingerprint = account_device(account)
    static = sorted((k.lower(), v) for k, v in application_constants(False).items())
    return template([
        "session-cookie-cn-account-v1", "GET",
        "https://passport-api.mihoyo.com/account/auth/api/getCookieAccountInfoBySToken",
        static, device, fingerprint, "stoken-uid",
    ])


class CookieDevice:
    source = "sayu_role_device"

    def __init__(self, fingerprint):
        self.fp = fingerprint
        self.events = []
        self.approved = template([
            "role-fingerprint-v1", "gs", "POST",
            "https://public-data-api.mihoyo.com/device-fp/api/getFp",
            sorted((k.lower(), v) for k, v in application_constants(False).items()),
            "native-default", "fresh-device-and-seed",
        ])

    @asynccontextmanager
    async def servers(self, case, policy, root, **options):
        from tests.fixtures.player_delivery import player_peer
        from tests.fixtures.player_exchange import LiveIssuer
        from ygl_test_subject.services.player_delivery import PlayerDelivery
        from ygl_test_subject.services.player_source import PlayerReadPolicy, PlayerRoleQuery

        def issue(kind, selector, claims):
            assert kind == "device_initialize" and selector == self.approved
            assert claims["role_id"] == claims["sub"] == ACCOUNT
            assert claims["region"] == "os_euro"
            self.events.append("device")
            return 0, {
                "device_id": NOTE_DEVICE, "fingerprint": self.fp,
                "seed_id": "sample-seed", "seed_time": "1700000000000",
            }, claims["exchange_inputs"], claims["credential_sha256"]

        init = PlayerReadPolicy(
            policy.module_id, self.source, "public-data-api.mihoyo.com", "/device-fp/api/getFp",
            "account", PlayerRoleQuery("uid", "region", ("os_euro",)),
            PlayerDelivery(None, exchange_path="/exchange", role_exchange="device_initialize"),
        )
        issuer = LiveIssuer(root / "preparation.sqlite", issue)
        routes = {}
        async with player_peer(policy, local_routes=routes, **options) as primary, player_peer(
            init, configure_app=issuer.configure, local_routes=routes, issuer_host="prepare.example.test",
        ) as self.peer:
            case.approved_peers = (primary, self.peer)
            yield primary

    def confirm(self, sid):
        code = self.peer.confirm(sid, ACCOUNT, b"preparation", role=ACCOUNT, region="os_euro")
        self.peer.codes[code][1].update(
            exchange_inputs={"cookie": [], "session": []}, device_input_sha256=self.approved,
        )
        return code

    def observe_cookie(self, claims, *, selector=None, enroll=False):
        if selector is None:
            assert claims["cookie_application_sha256"] == account_cookie_application(ACCOUNT)
        else:
            assert claims["cookie_applications"][selector] == {
                "sha256": account_cookie_application(ACCOUNT), "device_enrollment": enroll,
            }
        assert self.events and self.events[-1] == "device", "legacy cookie exchange expects a role device first"
        self.events.append("cookie")

    async def authorize(self, login, command, *, renew=False):
        if renew:
            assert (await command("fixture-revoke " + self.source)).status.value == "success"
        await login(self.source)


class Arguments(LiveExchange):
    def __init__(self, args, root):
        super().__init__(args, root)
        self.overseas = args.territory == "os"
        if not self.overseas:
            self.preparation = CookieDevice("a" * 13)
            self.initial_login_source = "sayu_player_cn"
            self.region = "cn_gf01" if self.game == "genshin" else "prod_gf_cn"
        self.worker_command = case_command("mys", "exchange_arguments")
        self.native_calls = []
        self.v2 = args.v2
        self.fields = {"stuid": ACCOUNT, "stoken": self.session_input}
        if self.v2:
            self.fields = {"stuid": ACCOUNT, "stoken_v2": self.session_input, "mid": "fixture"}
        self.header = ";".join(f"{k}={v}" for k, v in self.fields.items())

    def confirm(self, peer, sid):
        if not self.overseas and peer is self.preparation.peer:
            return self.preparation.confirm(sid)
        code = super().confirm(peer, sid)
        if not self.overseas:
            peer.codes[code][1]["cookie_application_sha256"] = account_cookie_application(ACCOUNT)
        if self.v2:
            peer.codes[code][1]["exchange_inputs"]["cookie"] = [sha(self.header)]
        return code

    def issue(self, kind, selector, claims):
        if not self.overseas and kind == "cookie":
            self.preparation.observe_cookie(claims)
        if self.v2 and kind == "cookie":
            assert selector == sha(self.header)
            self.issued.append((kind, selector))
            return 0, self.cookie, claims["exchange_inputs"], sha(self.serialized)
        return super().issue(kind, selector, claims)

    def test_plugin(self, generation):
        source = generation / "fixture-arguments"
        name = "GenshinUID" if self.game == "genshin" else "StarRailUID"
        package = source / name
        return str(install_probe(EXCHANGE, package))

    def player_policy(self, owner):
        policy = super().player_policy(owner)
        if self.overseas:
            return policy
        return replace(
            policy,
            source_id="sayu_player_cn",
            # The dual-region scenario only exchanges login tickets.
            delivery=replace(policy.delivery, bind_cookie_application=self.input_kind == "session"),
            host="api-takumi-record.mihoyo.com",
            path=self.path.replace("/game_record/", "/game_record/app/"),
        )

    def external_peer(self, policy):
        from aiohttp import web
        from tests.fixtures.player_delivery import player_peer
        from tests.fixtures.player_exchange import LiveIssuer

        self.live = LiveIssuer(self.desired_root / "issuer.sqlite", self.issue)

        async def original(request):
            path = request.path
            if path in (TICKET_CN, TICKET):
                assert request.method == "GET" and not request.cookies
                assert dict(request.query) == {
                    "login_ticket": self.ticket,
                    "token_types": "3",
                    "uid": ACCOUNT,
                }
                result = {"list": [{"name": "stoken", "token": self.session}]}
            else:
                assert request.headers["Cookie"] == self.header
                assert dict(request.cookies) == self.fields
                if path == COOKIE_CN:
                    assert request.method == "GET" and dict(request.query) == {
                        "stoken": self.session_input,
                        "uid": ACCOUNT,
                        **({"mid": "fixture"} if self.v2 else {}),
                    }
                    result = {"uid": ACCOUNT, "cookie_token": self.cookie}
                else:
                    assert (
                        path == COOKIE
                        and request.method == "POST"
                        and not request.query
                    )
                    assert await request.json() == {"dst_token_types": [1, 2, 4]}
                    result = {"tokens": [{"token_type": 4, "token": self.cookie}]}
            if path in (TICKET, COOKIE):
                self.native_exchange.proofs.remove(request.headers["DS"])
            self.native_calls.append(path)
            return web.json_response({"retcode": 0, "data": result})

        def configure(app, peer):
            self.live.configure(app, peer)
            for path in (TICKET, TICKET_CN, COOKIE_CN):
                app.router.add_get(path, original)
            app.router.add_post(COOKIE, original)

        if not self.overseas:
            return self.preparation.servers(self, policy, self.desired_root, configure_app=configure)
        return player_peer(policy, configure_app=configure)

    async def check_restart(self, command, enable, login, binding, digest):
        from aiohttp import ClientSession, DummyCookieJar

        if not self.overseas:
            await self.preparation.authorize(login, command)
        native = self.native_exchange.project
        zone = "os" if self.overseas else "cn"
        ticket_zone = "os" if self.overseas else "auto"
        async with ClientSession(
            trust_env=False, cookie_jar=DummyCookieJar()
        ) as client:

            async def request(url, method, header, **kw):
                assert url in (TICKET, TICKET_CN, COOKIE, COOKIE_CN)
                async with client.request(
                    method,
                    self.peer.config.issuer + url,
                    ssl=self.peer.config.tls,
                    headers=header,
                    params=kw.get("params"),
                    json=kw.get("data"),
                    allow_redirects=False,
                ) as reply:
                    assert reply.status == 200
                    return await reply.json()

            native._mys_request = request
            session = await native.get_stoken_by_login_ticket(
                self.ticket, ACCOUNT, **({"is_os": True} if self.overseas else {})
            )
            cookie = await native.get_cookie_token_by_stoken(
                "",
                ACCOUNT,
                self.header,
                is_os=self.overseas,
            )
        assert self.native_calls == (
            [TICKET, COOKIE] if self.overseas else [TICKET_CN, COOKIE_CN]
        )
        case_name = "versioned" if self.v2 else "cookie"
        for case, territory, value, result in (
            ("ticket", ticket_zone, self.ticket, session),
            (case_name, zone, self.session_input, cookie),
        ):
            reply = await command(
                f"exchangefixture {case} {territory} {ACCOUNT} {value}"
            )
            assert reply.status.value == "success", (
                case,
                zone,
                getattr(reply.error, "code", None),
            )
            assert private_text(reply) == "projection " + fingerprint(result)
        assert [kind for kind, _ in self.issued] == ["session", "cookie"]
        for who, case, region in (
            ("alice", "extra", zone),
            ("bob", case_name, zone),
            ("alice", "cookie" if self.v2 else "versioned", zone),
            ("alice", "ticket", "auto" if self.overseas else "os"),
        ):
            value = self.ticket if case == "ticket" else self.session_input
            reply = await command(
                f"exchangefixture {case} {region} {ACCOUNT} {value}", who
            )
            assert reply.status.value == "error"
        assert [kind for kind, _ in self.issued] == ["session", "cookie"]
        return dict(
            package=digest,
            worker=binding[2],
            territory=zone,
            pre_cookie_events=[] if self.overseas else self.preparation.events,
            native_requests=self.native_calls,
            live_exchanges=2,
            equal_method_returns=2,
            denied_without_extra_exchange=4,
            versioned_input=self.v2,
        )


def compare_exchange(parser, scenario, *, regional=False):
    if sys.argv[1:2] == ["--worker-child"]:
        return offline_worker(*sys.argv[2:])
    parser.paths("core", "package", "native", "reference-source", "output")
    parser.add_argument("--core-commit", required=True)
    add_core_archive_options(parser)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--profile", choices=("genshin", "starrail"), required=True)
    if regional:
        parser.set_defaults(v2=False, territory="cn", kind="ticket")
    else:
        parser.add_argument("--v2", action="store_true")
        parser.add_argument("--territory", choices=("cn", "os"), required=True)
        parser.set_defaults(kind="session")
    args = parser.parse_args()
    args.source, args.native_python = "sayu_player_" + args.territory, None
    head = subprocess.check_output(
        ["git", "-C", str(args.core), "rev-parse", "HEAD"], text=True
    ).strip()
    assert head == args.core_commit
    subprocess.run(["git", "-C", str(args.core), "diff", "--quiet", "HEAD"], check=True)
    with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp:
        report = asyncio.run(check(args, Path(tmp), scenario(args, Path(tmp))))
    report["core_commit"] = head
    report["core_archive_sha256"] = args.core_archive_sha256
    args.output.write_text(json.dumps(report, indent=2), encoding="utf8")


def run_case(parser):
    compare_exchange(parser, Arguments)
