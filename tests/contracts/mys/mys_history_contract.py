"""Compare role session issuance and paged private GETs on a sealed pair.

Run once per region with --mode native --profile genshin and --mys-stored
or --mys-session. Use the resulting --native file in the paired run.
"""

import argparse
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from functools import partial
import json
from pathlib import Path
import re
import runpy
import sys
import tempfile
import time
from urllib.parse import urlsplit

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.mys.fixture_role_ids import NOTE_DEVICE, NOTE_FP
from contracts.mys import mys_package_session_fixture as session
from contracts.mys.mys_ledger_contract import Ledger, SEED
from contracts.mys.mys_role_card_contract import application_constants
from contracts.mys.mys_role_cookie_contract import digest
from contracts.delivery.player_delivery_contract import ROOT, add_core_archive_options, check

STORED = "fixture-history-session"
MATERIAL = digest("test query material") + "+/="
REFERENCE = "ygls1_" + digest(MATERIAL)
CURSOR = "12345678901234567890"
STAGES = ("rejected", "issued", "page", "reopen", "refusal", "malformed", "refresh")
POOLS = ("100", "200", "301", "400", "302", "500")


def encode(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"))


class History(Ledger):
    def __init__(self, overseas, root=None):
        super().__init__("genshin", overseas)
        self.root = root
        territory = "os" if overseas else "cn"
        self.initial_login_source = "sayu_gs_key_" + territory
        self.source = "sayu_gs_history_" + territory
        self.prepare = self.seed
        self.seed = "fixtureseedhistory " + self.test_uid
        self.stage = None
        self.history = []
        self.issued = self.resource_requests = 0
        self.endpoint = ("https://sg-public-api.hoyoverse.com" if overseas else "https://api-takumi.mihoyo.com")
        self.endpoint += "/binding/api/genAuthKey"
        self.resource = ("public-operation-hk4e-sg.hoyoverse.com" if overseas else "public-operation-hk4e.mihoyo.com")
        self.path = "/gacha_info/api/getGachaLog"
        self.business = "hk4e_global" if overseas else "hk4e_cn"
        self.login_body = dict(auth_appid="webview_gacha", game_biz=self.business, game_uid=self.test_uid, region=self.region)
        self.login_headers = application_constants(overseas)
        if overseas:
            self.login_headers.update({"x-rpc-device_id": NOTE_DEVICE, "x-rpc-device_fp": NOTE_FP})
        else:
            self.login_headers.update({
                "User-Agent": "okhttp/4.8.0", "x-rpc-sys_version": "12", "x-rpc-channel": "mihoyo",
                "x-rpc-device_model": "Mi 10", "Referer": "https://app.mihoyo.com", "Host": "api-takumi.mihoyo.com",
            })
        self.info = dict(subject=self.account, role=self.test_uid, authkey_ver=1, sign_type=2)

    def selector(self):
        dynamic = ["os-ds"] if self.overseas else ["web-ds", "upper-hex-32", "distinct-lower-alnum-1-10"]
        return digest(encode([
            "role-session-v1", self.account, digest(STORED), "POST", self.endpoint,
            list(self.login_body.items()), sorted((k.lower(), v) for k, v in self.login_headers.items()), dynamic,
        ]))

    def text(self, stage):
        if stage == "refresh":
            return f"fixturehistory pools {self.test_uid}"
        action = "key" if stage in ("missing", "rejected", "issued") else "read"
        return f"fixturehistory {action} {self.test_uid}"

    def get_response(self, pairs):
        grouped = dict(pairs)
        pool, page, end = ("400", "3", CURSOR)
        if self.stage == "refresh":
            pool, page, end = POOLS[len(self.history)], "1", "0"
        stamp = grouped["timestamp"]
        assert abs(int(stamp) - time.time()) < 60
        assert list(pairs) == [
            ("authkey_ver", "1"), ("sign_type", "2"), ("auth_appid", "webview_gacha"),
            ("init_type", pool), ("gacha_id", "fecafa7b6560db5f3182222395d88aaa6aaac1bc"),
            ("timestamp", stamp), ("lang", "zh-cn"), ("device_type", "mobile"), ("plat_type", "ios"),
            ("region", self.region), ("authkey", MATERIAL), ("game_biz", self.business),
            ("gacha_type", pool), ("page", page), ("size", "20"), ("end_id", end),
        ]
        self.history.append(pool)
        if self.stage == "refusal":
            return {"retcode": -777}
        if self.stage == "malformed":
            return {"retcode": 0}
        if self.stage == "echo":
            return {"retcode": 0, "data": {"leaked": MATERIAL}}
        return {"retcode": 0, "data": {"list": [] if self.stage == "refresh" else [{"id": end}], "page": page}}

    def native(self, method, url, headers, key, calls, *, params=None, body=None):
        assert key == "genshin"
        actual = dict(headers)
        if method == "POST":
            assert str(url) == self.endpoint and params is None
            assert list(body.items()) == list(self.login_body.items())
            assert actual.pop("Cookie") == STORED and actual.pop("DS")
            if not self.overseas:
                assert re.fullmatch("[A-F0-9]{32}", actual.pop("x-rpc-device_id"))
                name = actual.pop("x-rpc-device_name")
                assert re.fullmatch("[a-z0-9]{1,10}", name) and len(set(name)) == len(name)
            assert actual == self.login_headers
            calls.append({"method": "POST", "overseas": self.overseas})
            if self.stage == "rejected":
                return {"retcode": -100}
            return {"retcode": 0, "data": {"authkey": MATERIAL, "sign_type": 2, "authkey_ver": 1}}
        assert method == "GET" and not body and str(url) == "https://" + self.resource + self.path
        assert bool(actual.pop("DS", None)) == self.overseas and actual == application_constants(self.overseas)
        assert type(params["page"]) is int
        result = self.get_response([(k, str(v)) for k, v in params.items()])
        calls.append({"method": "GET", "pool": self.history[-1]})
        return result

    def player_policy(self, owner):
        from ygl_test_subject.services.player_delivery import PlayerDelivery
        from ygl_test_subject.services.player_profile import PlayerExchangeProfile
        from ygl_test_subject.services.player_source import PlayerReadPolicy, PlayerRoleQuery

        target = urlsplit(self.endpoint)
        policy = PlayerExchangeProfile(
            "role_session_v1", "os" if self.overseas else "cn", "subject", "role", ("sign_type", "authkey_ver")
        )
        return PlayerReadPolicy(
            owner, self.initial_login_source, target.hostname, target.path, "account",
            PlayerRoleQuery("game_uid", "region", (self.region,)),
            PlayerDelivery(None, exchange_path="/exchange", role_exchange="session", exchange_profile=policy),
        )

    def history_policy(self, owner):
        from ygl_test_subject.services.player_delivery import PlayerApplicationHeaders, PlayerDelivery, PlayerPrivateQuery
        from ygl_test_subject.services.player_source import PlayerQueryField, PlayerReadPolicy, PlayerRoleQuery

        query = PlayerPrivateQuery((
            ("authkey_ver", "1"), ("sign_type", "2"), ("auth_appid", "webview_gacha"),
            ("init_type", "@gacha_type"), ("gacha_id", "fecafa7b6560db5f3182222395d88aaa6aaac1bc"),
            ("timestamp", "@timestamp"), ("lang", "zh-cn"), ("device_type", "mobile"), ("plat_type", "ios"),
            ("region", "@region"), ("authkey", "@credential"), ("game_biz", self.business),
            ("gacha_type", "@gacha_type"), ("page", "@page"), ("size", "20"), ("end_id", "@end_id"),
        ))
        fields = (
            PlayerQueryField("gacha_type", POOLS), PlayerQueryField("timestamp", maximum=2**31 - 1),
            PlayerQueryField("page", maximum=999), PlayerQueryField("end_id", maximum=2**64 - 1, wide=True),
        )
        return PlayerReadPolicy(
            owner, self.source, self.resource, self.path, "account",
            PlayerRoleQuery("uid", "region", (self.region,), fields),
            PlayerDelivery(None, proof_header="DS", forward_proof=self.overseas, private_query=query,
                           role_headers=PlayerApplicationHeaders(tuple(application_constants(self.overseas).items()))),
        )

    @asynccontextmanager
    async def external_peer(self, policy):
        from aiohttp import web
        from tests.fixtures.player_delivery import player_peer
        from tests.fixtures.player_exchange import LiveIssuer

        def issue(kind, selector, claims):
            assert kind == "session" and selector == self.selector()
            assert (claims["sub"], claims["role_id"], claims["region"]) == (self.account, self.test_uid, self.region)
            assert claims["credential_sha256"] == digest(STORED)
            self.issued += 1
            if self.stage == "rejected":
                code, fields = -100, dict(fields=[], account_alias=None, profile=None)
            else:
                field = dict(purpose="session", version=1, reference=REFERENCE)
                code, fields = 0, dict(fields=[field], account_alias=self.test_uid, profile=self.info)
            return code, fields, claims["exchange_inputs"], claims["credential_sha256"]

        def configure(app, peer):
            def material(body):
                del body["cookies"]
                body["query_value"] = MATERIAL + "x" if self.stage == "changed" else MATERIAL
                if self.stage == "changed":
                    # The negative control issues a different credential. Never
                    # accept that permit as the subsequent unsigned GET's proof.
                    peer.pending.pop(body["proof"])

            peer.mutate_material = material

            @web.middleware
            async def verify(request, handler):
                if request.path == "/delivery":
                    target = await request.json()
                    assert MATERIAL not in encode(target) and REFERENCE not in encode(target)
                    assert target["query"][:2] == [["uid", self.test_uid], ["region", self.region]]
                    peer.role_arguments = tuple(tuple(pair) for pair in target["query"][2:])
                if request.path != self.path:
                    return await handler(request)
                self.resource_requests += 1
                assert request.method == "GET" and not request.can_read_body
                assert not request.cookies and "Authorization" not in request.headers
                assert all(request.headers.get(k) == v for k, v in application_constants(self.overseas).items())
                assert "x-rpc-device_id" not in request.headers and "x-rpc-device_fp" not in request.headers
                proof = request.headers.get("DS")
                assert bool(proof) == self.overseas
                if not proof:
                    (proof,) = peer.pending
                _, target, expiry, _, _ = peer.pending.pop(proof)
                assert expiry > time.time() and target["path"] == self.path
                assert target["credential_sha256"] == digest(REFERENCE)
                assert all(request.query[k] == v for k, v in target["query"][1:])
                return web.json_response(self.get_response(list(request.query.items())))

            app.middlewares.append(verify)

        routes = {}
        self.live = LiveIssuer(self.root / "issuer.sqlite", issue)
        async with AsyncExitStack() as stack:
            self.primary = await stack.enter_async_context(
                player_peer(policy, configure_app=self.live.configure, local_routes=routes)
            )
            self.reader = await stack.enter_async_context(player_peer(
                self.history_policy(policy.module_id), local_routes=routes, configure_app=configure,
                issuer_host="records.example.test",
            ))
            self.approved_peers = self.primary, self.reader
            yield self.primary

    def confirm(self, peer, sid):
        if peer is self.primary:
            role = self.test_uid + "0" if self.wrong_role else self.test_uid
            code = peer.confirm(sid, self.account, STORED.encode(), role=role, region=self.region)
            claims = peer.codes[code][1]
            claims["exchange_inputs"] = {"cookie": [], "session": []}
            claims["profile_consent"] = dict(inputs=[self.selector()], sha256=digest(encode(self.info)), alias=role)
            return code
        return peer.confirm(sid, self.account, REFERENCE.encode(), role=self.test_uid, region=self.region)

    async def check_restart(self, command, enable, login, binding, package):
        async def compare(stage):
            self.stage = stage
            self.history = []
            assert [await self.command_text(command, self.text(stage))] == self.texts[stage], stage
            assert self.history == self.pools[stage], stage

        assert (await command(self.prepare)).status.value == "success"
        await compare("missing")
        assert (await command(self.seed)).status.value == "success"
        assert (await command(self.text("issued"))).status.value == "error"
        assert not self.live.actions
        self.wrong_role = False
        for stage in STAGES:
            if stage in ("rejected", "issued"):
                assert (await command("fixture-revoke " + self.initial_login_source)).status.value == "success"
                await login(self.initial_login_source)
            if stage == "page":
                await login(self.source)
                assert (await command(self.prepare, "bob")).status.value == "success"
                assert await self.command_text(command, self.text(stage), "bob") == "-51"
                assert not self.reader.receipts
            if stage == "reopen":
                await enable(False)
                await enable(True)
            await compare(stage)
            if stage == "malformed":
                for invalid in ("changed", "echo"):
                    previous = self.resource_requests
                    self.stage = invalid
                    refused = await command(self.text(invalid))
                    assert refused.status.value == "error", invalid
                    if hasattr(self, "deliveries"):
                        # Check actual adapter data, including secrets split across parts.
                        sent = b"".join(
                            part.encode() if isinstance(part, str) else part
                            for _, message in self.deliveries for part in message.chain
                        )
                        assert sent and MATERIAL.encode() not in sent and REFERENCE.encode() not in sent
                    else:
                        assert all(MATERIAL not in m.text and REFERENCE not in m.text for m in self.messages)
                    assert self.resource_requests - previous == int(invalid == "echo")
                    assert len(self.history) == (1 if invalid == "changed" else 2)
        assert self.issued == 2 and self.live.actions == [("status", "session"), ("exchange", "session")] * 2
        assert (await command("fixture-revoke " + self.source)).status.value == "success"
        assert (await command(self.text("page"))).status.value == "error"
        await enable(False)
        self.seeding = False
        await enable(True)
        assert (await command(self.bind)).status.value == "success"
        prior = len(self.reader.receipts)
        result = await command("gs刷新抽卡记录")
        assert result.status.value == "error" and len(self.reader.receipts) == prior
        assert result.error.code.value == "not_found", result.error.code.value
        return dict(
            package=package, worker=binding[2], snapshot=binding[4], matched=list(self.texts),
            overseas=self.overseas, issued=self.issued, reads=sum(map(len, self.pools.values())),
            original_command_available=False, fixture_pools=self.history, rejected_material=True, rejected_echo=True,
            output={k: digest(encode(v)) for k, v in self.texts.items()},
        )


def native_main():
    from contracts.accounts import upstream_account_contract as runner

    def scenarios(key, stored):
        assert key == "genshin"
        runpy.run_path(str(SEED))
        case = History(not stored)
        stages = iter(STAGES)

        def provider(method, url, *args, **kwargs):
            if method == "POST" and case.stage != "refresh":
                case.stage = next(stages)
                case.history = []
            return case.native(method, url, *args, **kwargs)

        session.reply = provider
        session.handler_trace = partial(session.handler_trace, extra=("read_history", "send_refresh_gacha_info"))
        return [
            ("prepare", "A", case.prepare), ("missing", "A", case.text("missing")), ("seed", "A", case.seed), ("bind", "A", case.bind),
            *((stage, "A", case.text(stage)) for stage in STAGES),
            ("unregistered", "A", "gs刷新抽卡记录"),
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
    args = parser.parse_args()
    raw = args.native.read_bytes()
    native = json.loads(raw)
    assert native["verified_blobs"] == native["manifest_blobs"] and native["reference"].startswith("96cd7353")
    lock = json.loads((ROOT / "profiles/lock.json").read_bytes())["genshin"]
    assert native["snapshot"] == lock["snapshot_sha256"] and native["commit"] == lock["commit"]
    rows = {r["case"]: r for r in native["cases"]}
    overseas = rows["issued"]["http_details"][0]["overseas"]
    with tempfile.TemporaryDirectory(dir=ROOT / ".sayu-local") as folder:
        case = History(overseas, Path(folder))
        case.texts, case.pools = {}, {}
        for stage in ("missing", *STAGES):
            row = rows[stage]
            assert row["input"] == case.text(stage) and row["adapter"] == "test-platform-1" and not row["external_http"]
            assert row["executed_handlers"] == ["<run_path>.read_history"]
            case.pools[stage] = list(POOLS) if stage == "refresh" else [] if stage in (
                "missing", "issued", "rejected"
            ) else ["400"]
            post = {"method": "POST", "overseas": overseas}
            calls = [item for pool in case.pools[stage] for item in (post, {"method": "GET", "pool": pool})]
            if stage in ("rejected", "issued"):
                calls.append(post)
            assert row["http_details"] == calls, stage
            case.texts[stage] = [part["text"] for part in row["parts"]]
        assert case.texts["missing"] == ["-51"] and case.texts["rejected"] == ["-100"]
        assert case.texts["issued"] == [encode({"authkey": digest(REFERENCE), "sign_type": 2, "authkey_ver": 1})]
        assert case.texts["refusal"] == ["-777"] and case.texts["malformed"] == [encode({"missing": "data"})]
        assert case.texts["page"] == case.texts["reopen"] == [encode({"list": [{"id": CURSOR}], "page": "3"})]
        assert case.texts["refresh"] == [encode([{"page": "1", "list": []}] * len(POOLS))]
        missing = rows["unregistered"]
        assert not missing["executed_handlers"] and not missing["parts"] and not missing["http_details"]
        assert any(
            error["type"] == "ImportError" and "GET_GACHA_LOG_URL" == error["symbol"]
            and any(name.endswith(".genshinuid_gachalog.lelaer_tools") for name in error["modules"])
            for error in native["lifecycle"]["import_errors"]
        )
        args.source = case.initial_login_source
        report = asyncio.run(check(args, Path(folder), case))
    report.update(native_sha256=digest(raw.decode("utf8")), core=args.core_commit, core_archive=args.core_archive_sha256)
    args.output.write_text(json.dumps(report, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
