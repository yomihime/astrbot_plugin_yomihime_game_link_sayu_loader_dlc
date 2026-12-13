"""Compare a secondary role Cookie and the three GET clients that consume it.

Generate --mode native --profile genshin with --mys-stored (domestic)
or --mys-session (overseas). Use --resource exchange for both receipts and
--resource regtime, calendar or index with the domestic one.
"""

import argparse
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from functools import partial
from hashlib import sha256
from http.cookies import SimpleCookie
import json
from pathlib import Path
import runpy
import secrets
import sys
import tempfile
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fixture_role_ids import NOTE_DEVICE, NOTE_FP
import mys_package_session_fixture as session
from mys_ledger_contract import Ledger, SEED
from mys_role_card_contract import application_constants
from player_delivery_contract import ROOT, add_core_archive_options, check

HOST = "hk4e-api.mihoyo.com"
PATHS = {
    "regtime": "/event/e20220928anniversary/game_data",
    "index": "/event/birthdaystar/account/index",
    "calendar": "/event/birthdaystar/account/calendar",
}
REF = "yglc1_" + sha256(b"test signed role cookie").hexdigest()
BASE = {"account_id": session.ACCOUNT, "cookie_token": session.COOKIE}
BADGE = {"e_hk4e_token": REF}
STAGES = {
    "exchange": ("rejected", "issued", "reopened"),
    "regtime": ("valid", "reopened", "malformed"),
    "index": ("valid", "reopened", "refusal", "malformed"),
    "calendar": ("valid", "reopened", "refusal", "malformed"),
}


def bundle(values):
    return ";".join(f"{k}={v}" for k, v in values.items())


def digest(value):
    return sha256(value.encode("utf8")).hexdigest()


class Badge(Ledger):
    def __init__(self, overseas, resource, root=None):
        super().__init__("genshin", overseas)
        assert not overseas or resource == "exchange"
        self.root = root
        self.action = resource
        self.initial_login_source = "sayu_gs_badge_os" if overseas else "sayu_gs_badge_cn"
        self.account_source = "sayu_player_os" if overseas else "sayu_player_cn"
        self.signed = resource == "regtime"
        self.command = "gs注册时间" if self.signed else f"fixturebadge {resource} {self.test_uid}"
        self.login_url = ("https://sg-public-api.hoyoverse.com" if overseas else "https://api-takumi.mihoyo.com")
        self.login_url += "/common/badge/v1/login/account"
        self.login_headers = {
            "Content-Type": "application/json;charset=UTF-8",
            "Referer": "https://webstatic.mihoyo.com/", "Origin": "https://webstatic.mihoyo.com",
        }
        if overseas:
            self.login_headers.update(application_constants(True))
            self.login_headers.update({"x-rpc-device_id": NOTE_DEVICE, "x-rpc-device_fp": NOTE_FP})
        self.login_body = {
            "game_biz": "hk4e_global" if overseas else "hk4e_cn",
            "lang": "zh-cn", "uid": self.test_uid, "region": self.region,
        }
        self.issuances = 0
        if resource == "exchange":
            return
        self.source = "sayu_gs_regtime_cn" if self.signed else f"sayu_gs_draw_{resource}_cn"
        self.role_path = PATHS[resource]
        self.cookies = {**BADGE, **BASE} if self.signed else {**BASE, **BADGE}
        self.leading = {"game_biz": "hk4e_cn", "lang": "zh-cn"} if self.signed else {"lang": "zh-cn"}
        self.trailing = {} if self.signed else {"game_biz": "hk4e_cn", "activity_id": 20220301153521}
        if resource == "calendar":
            self.trailing["year"] = 2023
        self.params = dict(**self.leading, badge_uid=self.test_uid, badge_region=self.region, **self.trailing)

    def selector(self):
        request = [
            "role-cookie-v1", self.account, digest(bundle(BASE)), "POST", self.login_url,
            list(self.login_body.items()), sorted((k.lower(), v) for k, v in self.login_headers.items()),
            self.overseas,
        ]
        return digest(json.dumps(request, separators=(",", ":")))

    def response(self):
        stage = STAGES[self.action][self.reads]
        self.reads += 1
        if stage == "refusal":
            return {"retcode": -777}
        if stage == "malformed":
            return {"retcode": 0}
        if self.signed:
            return {"retcode": 0, "data": {"data": '{"1":1609459200}'}}
        return {"retcode": 0, "data": {"operation": self.action, "count": self.reads, "role": []}}

    def native(self, method, url, headers, key, calls, *, params=None, body=None):
        assert key == "genshin"
        actual = dict(headers)
        if method == "POST":
            assert str(url) == self.login_url and params is None
            assert list(body.items()) == list(self.login_body.items())
            assert bool(actual.pop("DS", None)) == self.overseas
            assert actual == {**self.login_headers, "Cookie": bundle(BASE)}
            calls.append({"post": True, "overseas": self.overseas, "checked_cookie": True})
            self.issuances += 1
            denied = self.action == "exchange" and self.issuances == 1
            return session.CookieReply({"retcode": -100 if denied else 0}, SimpleCookie({} if denied else BADGE))
        address = urlsplit(str(url))
        assert method == "GET" and body is None and address.hostname == HOST
        assert address.path == self.role_path and not address.query
        assert list(params.items()) == list(self.params.items())
        assert actual.pop("Cookie") == bundle(self.cookies)
        assert bool(actual.pop("DS", None)) == self.signed
        assert actual == (application_constants(False) if self.signed else {})
        calls.append({"get": self.action, "ordered": True, "signed": self.signed})
        return self.response()

    def player_policy(self, owner):
        from ygl_test_subject.services.player_delivery import PlayerDelivery
        from ygl_test_subject.services.player_source import PlayerReadPolicy, PlayerRoleQuery

        target = urlsplit(self.login_url)
        return PlayerReadPolicy(
            owner, self.initial_login_source, target.hostname, target.path, "account",
            PlayerRoleQuery("uid", "region", (self.region,)),
            PlayerDelivery(None, exchange_path="/exchange", role_exchange="cookie"),
        )

    def account_policy(self, owner):
        from ygl_test_subject.services.player_delivery import PlayerDelivery, PlayerExchangeSchema
        from ygl_test_subject.services.player_source import PlayerReadPolicy, PlayerRoleQuery

        path = "/game_record/card/wapi/getGameRecordCard"
        prefix = "/game_record/" if self.overseas else "/game_record/app/"
        return PlayerReadPolicy(
            owner, self.account_source,
            "bbs-api-os.hoyolab.com" if self.overseas else "api-takumi-record.mihoyo.com",
            prefix + "genshin/api/dailyNote", "account",
            PlayerRoleQuery("role_id", "server", (self.region,)),
            PlayerDelivery(
                path, cookie_names=tuple(BASE), proof_header="DS", exchange_path="/exchange",
                device_enrollment=not self.overseas,
                exchange_fields=PlayerExchangeSchema(
                    "os", "cookie", ("cookie",), optional=("session", "login"), account_alias=True,
                ) if self.overseas else None,
            ),
        )

    def resource_policy(self, owner):
        from ygl_test_subject.services.player_delivery import PlayerApplicationHeaders, PlayerDelivery
        from ygl_test_subject.services.player_source import PlayerQueryField, PlayerReadPolicy, PlayerRoleQuery

        fields = tuple(PlayerQueryField(k, (str(v),)) for k, v in {**self.leading, **self.trailing}.items())
        application = PlayerApplicationHeaders(tuple(application_constants(False).items())) if self.signed else None
        return PlayerReadPolicy(
            owner, self.source, HOST, self.role_path, "account",
            PlayerRoleQuery("badge_uid", "badge_region", (self.region,), fields),
            PlayerDelivery(None, cookie_names=tuple(self.cookies), proof_header="DS",
                           role_headers=application, forward_proof=self.signed, role_prefix=tuple(self.leading)),
        )

    @asynccontextmanager
    async def external_peer(self, policy):
        from aiohttp import web
        from tests.fixtures.player_delivery import player_peer
        from tests.fixtures.player_exchange import LiveIssuer

        def issue(kind, selector, claims):
            assert kind == "cookie" and claims["sub"] == self.account
            assert (claims["role_id"], claims["region"]) == (self.test_uid, self.region)
            assert selector == self.selector() and claims["credential_sha256"] == digest(bundle(BASE))
            self.issuances += 1
            denied = self.action == "exchange" and self.issuances == 1
            return (-100 if denied else 0, None if denied else REF, claims["exchange_inputs"],
                    claims["credential_sha256"])

        def material(target):
            assert target["credential_sha256"] == digest(bundle(self.cookies))
            return self.cookies, secrets.token_urlsafe(32)

        def reply(path, query):
            assert path == self.role_path
            assert list(query.items()) == [(k, str(v)) for k, v in self.params.items()]
            return self.response()

        def configure(app, peer):
            peer.role_prefix = tuple(self.leading.items())
            peer.role_arguments = tuple((k, str(v)) for k, v in self.trailing.items())

            @web.middleware
            async def verify(request, handler):
                if request.path == self.role_path:
                    assert request.method == "GET" and not request.can_read_body
                    assert list(request.cookies.items()) == list(self.cookies.items())
                    assert bool(request.headers.get("DS")) == self.signed
                    assert not any(k in request.headers for k in ("x-rpc-device_id", "x-rpc-device_fp"))
                    assert ("x-rpc-app_version" in request.headers) == self.signed
                return await handler(request)

            app.middlewares.append(verify)

        routes = {}
        self.live = LiveIssuer(self.root / "issuer.sqlite", issue)
        async with AsyncExitStack() as stack:
            self.primary = await stack.enter_async_context(
                player_peer(policy, configure_app=self.live.configure, local_routes=routes)
            )
            self.account_peer = await stack.enter_async_context(player_peer(
                self.account_policy(policy.module_id), local_routes=routes, issuer_host="main.example.test",
            ))
            self.approved_peers = [self.primary, self.account_peer]
            if self.action != "exchange":
                self.reader = await stack.enter_async_context(player_peer(
                    self.resource_policy(policy.module_id), reply=reply, material=material, local_routes=routes,
                    issuer_host="role.example.test", configure_app=configure,
                ))
                self.approved_peers.append(self.reader)
            yield self.primary

    def confirm(self, peer, sid):
        if peer is self.account_peer:
            code = peer.confirm(sid, self.account, bundle(BASE).encode(), role=self.test_uid, region=self.region)
            peer.codes[code][1]["exchange_inputs"] = {"session": [], "cookie": [digest("main-only")]}
            return code
        if peer is self.primary:
            code = peer.confirm(sid, self.account, bundle(BASE).encode(), role=self.test_uid, region=self.region)
            peer.codes[code][1]["exchange_inputs"] = {"session": [], "cookie": [self.selector()]}
            return code
        role = self.test_uid + "0" if self.wrong_role else self.test_uid
        return peer.confirm(sid, self.account, bundle(self.cookies).encode(), role=role, region=self.region)

    async def check_restart(self, command, enable, login, binding, package):
        await login(self.account_source)
        assert (await command(self.seed)).status.value == "success"
        if self.signed:
            await enable(False)
            self.seeding = False
            await enable(True)
            assert (await command(self.bind)).status.value == "success"
        if self.action != "exchange":
            await login(self.source)
            denied = await command(self.command)
            # The original registration handler catches transport errors itself.
            if self.signed:
                assert denied.status.value == "success" and "数据获取错误" in self.messages[-1].text
            else:
                assert denied.status.value == "error"
            assert not self.reader.receipts and self.reads == 0
            assert (await command("fixture-revoke " + self.source)).status.value == "success"
            self.wrong_role = False
            await login(self.source)
        for stage in STAGES[self.action]:
            if stage == "issued":
                assert (await command("fixture-revoke " + self.initial_login_source)).status.value == "success"
                await login(self.initial_login_source)
            if stage == "reopened":
                await enable(False)
                await enable(True)
            before = len(self.messages)
            result = await command(self.command)
            assert result.status.value == "success" and result.document.privacy.value == "private", stage
            assert self.route.status.value == "sent" and self.route.receipt is not None
            (rendered,) = self.messages[before:]
            assert rendered.text == f"Sayu Loader\ngenshin\n{self.texts[stage]}" and not rendered.resource_ids, stage
        count = 2 if self.action == "exchange" else 1
        assert self.issuances == count
        assert self.live.actions == [("status", "cookie"), ("exchange", "cookie")] * count
        if self.action == "exchange":
            assert (await command(self.command, "bob")).status.value == "error"
            assert (await command("fixture-revoke " + self.initial_login_source)).status.value == "success"
            assert (await command(self.command)).status.value == "error"
            assert self.issuances == count
        else:
            assert self.reads == len(self.texts)
            assert [r[0] for r in self.reader.receipts] == ["material", "resource"] * self.reads
        # Only the dedicated grant was consumed. The original source must
        # still have an active, independently revocable grant after restart.
        assert not self.account_peer.receipts
        assert (await command("fixture-revoke " + self.account_source)).status.value == "success"
        return dict(package=package, main_grant_retained=True, worker=binding[2], snapshot=binding[4], action=self.action,
                    overseas=self.overseas, matched=list(self.texts), reads=self.reads,
                    issuances=self.issuances, reopened=True, output=[digest(t) for t in self.texts.values()])


def native_main():
    import upstream_account_contract as runner

    def scenarios(key, stored):
        assert key == "genshin"
        runpy.run_path(str(SEED))
        cases = [Badge(not stored, action) for action in STAGES if stored or action == "exchange"]
        active = iter(case for case in cases for _ in STAGES[case.action])
        current = None

        def provider(method, url, *args, **kwargs):
            nonlocal current
            if method == "POST":
                current = next(active)
            return current.native(method, url, *args, **kwargs)

        session.reply = provider
        session.handler_trace = partial(session.handler_trace, extra=("badge_record", "regtime"))
        return [
            ("seed", "A", cases[0].seed), ("bind", "A", cases[0].bind),
            *((case.action + "-" + name, "A", case.command) for case in cases for name in STAGES[case.action]),
        ]

    session.scenarios = scenarios
    runner.__file__ = __file__
    runner.main(inherit_path=False, primary_adapter="test-platform-1")


def main():
    if "--mode" in sys.argv:
        return native_main()
    parser = argparse.ArgumentParser(description=__doc__)
    add_core_archive_options(parser)
    for name in ("core", "package", "native", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--core-commit", required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--profile", choices=("genshin",), required=True)
    parser.add_argument("--resource", choices=tuple(STAGES), required=True)
    args = parser.parse_args()
    raw = args.native.read_bytes()
    rows = {r["case"]: r for r in json.loads(raw)["cases"]}
    overseas = rows["exchange-issued"]["http_details"][0]["overseas"]
    with tempfile.TemporaryDirectory(dir=ROOT / ".sayu-local") as folder:
        case = Badge(overseas, args.resource, Path(folder))
        case.texts = {}
        for stage in STAGES[args.resource]:
            row = rows[args.resource + "-" + stage]
            assert row["input"] == case.command and row["adapter"] == "test-platform-1" and not row["external_http"]
            assert row["executed_handlers"] == [
                "plugins.GenshinUID.GenshinUID.genshinuid_roleinfo.regtime" if case.signed
                else "<run_path>.badge_record"
            ]
            calls = [{"post": True, "overseas": overseas, "checked_cookie": True}]
            if args.resource != "exchange":
                calls.append({"get": args.resource, "ordered": True, "signed": case.signed})
            assert row["http_details"] == calls
            (part,) = row["parts"]
            case.texts[stage] = part["text"]
        if case.signed:
            assert "注册时间为" in case.texts["valid"] and "数据获取错误" in case.texts["malformed"]
        elif args.resource == "exchange":
            assert [json.loads(t) for t in case.texts.values()] == [None, digest(bundle(BADGE)), digest(bundle(BADGE))]
        else:
            assert [json.loads(t) for t in case.texts.values()] == [
                {"operation": args.resource, "count": n, "role": []} for n in (1, 2)
            ] + [-777, {"missing": "data"}]
        args.source = case.initial_login_source
        report = asyncio.run(check(args, Path(folder), case))
    report.update(native_sha256=sha256(raw).hexdigest(), core=args.core_commit,
                  core_archive=args.core_archive_sha256)
    args.output.write_text(json.dumps(report, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
