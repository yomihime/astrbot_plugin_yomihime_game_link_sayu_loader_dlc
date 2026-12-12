"""Compare the original daily cards and their ordered, authorized reads.

Run with --mode native --profile genshin/starrail --mys-session first. Supply --native
and the sealed Core and Loader arguments to the packaged run.
"""

import argparse
import asyncio
import base64
from contextlib import AsyncExitStack, asynccontextmanager
from functools import partial
from hashlib import sha256
import json
from pathlib import Path
import runpy
import secrets
import sys
import tempfile
from urllib.parse import urlsplit
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from image_contract_fixture import pixel_signature, set_image_quality
from mys_activity_contract import Activity
from mys_ledger_contract import Ledger, SEED
import mys_package_session_fixture as session
from player_delivery_contract import ROOT, add_core_archive_options, check


STATES = ("unsigned", "signed", "refused")


def prepare(resources, key):
    set_image_quality(resources, 37)
    if key == "starrail":
        # One original background in the public custom directory makes the
        # plugin's random choice reproducible without replacing its renderer.
        spec = json.loads((ROOT / "profiles/lock.json").read_bytes())[key]
        digest = spec["snapshot_sha256"]
        archive = ROOT / ".sayu-local/runtime" / f"StarRailUID-{digest}.zip"
        folder = resources / "StarRailUID/bg"
        folder.mkdir(parents=True, exist_ok=True)
        with archive.open("rb") as stream:
            assert sha256(stream.read()).hexdigest() == digest
            stream.seek(0)
            with ZipFile(stream) as snapshot:
                blob = snapshot.read("StarRailUID/StarRailUID/utils/image/bg/nm_bg/Abg1.png")
        (folder / "sample.png").write_bytes(blob)
        return
    folder = resources / "GenshinUID" / "players" / session.UID
    folder.mkdir(parents=True, exist_ok=True)
    profile = {"playerInfo": {"nickname": "Fixture", "level": 42}}
    (folder / "rawData.json").write_text(json.dumps(profile), encoding="utf8")


class Status(Activity):
    def response(self):
        stage = STATES[self.reads]
        self.reads += 1
        if stage == "refused":
            return {"retcode": -777, "data": None}
        return {"retcode": 0, "data": {"is_sign": stage == "signed"}}


class DailyCard(Ledger):
    command_images = True

    def __init__(self, key):
        super().__init__(key, True)
        self.command = self.prefix + "每日"
        if key == "genshin":
            self.routes = (self, Status(key, True, "info"))
            self.role_path = "/game_record/genshin/api/dailyNote"
            self.stages = STATES
            self.size = [700, 1300]
            self.handler = "genshinuid_resin"
        else:
            self.routes = (self,)
            self.role_path = "/game_record/hkrpg/api/note"
            self.stages = ("normal", "refused", "recovered")
            self.size = [700, 1200]
            self.handler = "starrailuid_stamina"
        self.initial_login_source = self.source = "sayu_player_os"
        self.host = "bbs-api-os.hoyolab.com"
        self.role_keys = ("role_id", "server")
        self.role_arguments = ()
        self.query = dict(zip(self.role_keys, (self.test_uid, self.region)))
        for route in self.routes:
            route.wrong_role = False
        self.images = {}
        self.order = []

    def response(self):
        stage = self.stages[self.reads]
        self.reads += 1
        response = session.account_response(self.role_path, self.key)
        if self.key == "starrail":
            if stage == "refused":
                return {"retcode": -100, "data": None}
            if stage == "recovered":
                response["data"].update(current_stamina=260, stamina_recover_time=14400)
            return response
        response["data"]["transformer"]["recovery_time"].update(Day=0, Hour=0)
        response["data"].update(
            resin_recovery_time="12480", archon_quest_progress={"wiki_url": "False"},
        )
        return response

    @asynccontextmanager
    async def external_peer(self, policy):
        from tests.fixtures.player_delivery import player_peer

        def material(target):
            assert target["account"] == self.account
            cookie = f"account_id={self.account};cookie_token={self.token}"
            assert target["credential_sha256"] == sha256(cookie.encode()).hexdigest()
            return {"account_id": self.account, "cookie_token": self.token}, secrets.token_urlsafe(32)

        def reply(case, path, query):
            assert path == case.role_path and query == case.query
            self.order.append(path)
            return case.response()

        routes = {}
        async with AsyncExitStack() as stack:
            for case in self.routes:
                route = policy if case is self else case.player_policy(policy.module_id)
                case.peer = await stack.enter_async_context(player_peer(
                    route, reply=partial(reply, case), material=material, local_routes=routes,
                    issuer_host=case.source.replace("_", "-") + ".example.test", configure_app=case.configure_app,
                ))
            self.approved_peers = tuple(case.peer for case in self.routes)
            yield self.peer

    def confirm(self, peer, session_id):
        (case,) = [item for item in self.routes if item.peer is peer]
        return Ledger.confirm(case, peer, session_id)

    async def observe_result(self, services, context, result):
        from yomihime_game_link_sdk import CacheVisibility

        if result.document is not None:
            for block in result.document.ordered_blocks:
                if block.kind == "image":
                    assert block.visibility.value == "private"
                    scope = await services.scopes.bind(context)
                    content = await scope.resources.read(block.asset_id, visibility=CacheVisibility.USER)
                    self.images[block.asset_id] = pixel_signature(content)

    async def check_restart(self, command, enable, login, binding, digest):
        assert (await command(self.seed)).status.value == "success"
        await enable(False)
        self.seeding = False
        await enable(True)
        assert (await command(self.bind)).status.value == "success"
        for route in self.routes[1:]:
            await login(route.source)
        for index, stage in enumerate(self.stages, 1):
            if index == 2:
                await enable(False)
                await enable(True)
            before = len(self.deliveries)
            result = await command(self.command)
            assert result.status.value == "success", (stage, result.status.value)
            assert self.order == [r.role_path for r in self.routes] * index
            assert self.route.status.value == "sent" and self.route.receipt is not None
            assert result.document.privacy.value == "private"
            ((target, message),) = self.deliveries[before:]
            assert target.endswith(":FriendMessage:alice")
            (content,) = message.chain
            (block,) = (b for b in result.document.ordered_blocks if b.kind == "image")
            assert pixel_signature(content) == self.images[block.asset_id] == self.expected[stage]
        before = len(self.deliveries)
        other = await command(self.command, "bob")
        assert other.status.value == "success"
        ((target, message),) = self.deliveries[before:]
        assert target.endswith(":FriendMessage:bob")
        (text,) = message.chain
        assert text == f"Sayu Loader\n{self.key}\n{self.other}"
        for peer in self.approved_peers:
            assert [r[0] for r in peer.receipts] == ["material", "resource"] * len(self.stages)
        return dict(package=digest, worker=binding[2], snapshot=binding[4], order=self.order,
                    images=self.expected, reopened=True, other_reads=0)


def native_main():
    import upstream_account_contract as contract

    if "--child" in sys.argv:
        if Path.cwd().parent != contract.LOCAL.resolve() or not Path.cwd().name.startswith("upstream-account-"):
            raise ValueError("isolated native directory required")
        prepare(Path.cwd() / "data", sys.argv[sys.argv.index("--profile") + 1])
    compact = contract.compact

    def observe(kind, data):
        part = compact(kind, data)
        if kind == "image":
            part["pixels"] = pixel_signature(base64.b64decode(data.removeprefix("base64://"), validate=True))
        return part

    def scenarios(key, stored):
        assert key in ("genshin", "starrail") and not stored
        runpy.run_path(str(SEED))
        case = DailyCard(key)
        routes = {item.role_path: item for item in case.routes}

        def provider(method, url, *args, **kwargs):
            return routes[urlsplit(str(url)).path].native(method, url, *args, **kwargs)

        session.reply = provider
        session.handler_trace = partial(session.handler_trace, extra=("send_daily_info_pic",))
        return [
            ("seed", "A", case.seed), ("bind", "A", case.bind),
            *((stage, "A", case.command) for stage in case.stages), ("other", "B", case.command),
        ]

    contract.compact = observe
    session.scenarios = scenarios
    contract.__file__ = __file__
    # Match the worker's Windows font search path. A system FriBidi DLL
    # otherwise changes glyph advances even with the same bundled font.
    contract.main(inherit_path=False)


def main():
    if "--mode" in sys.argv:
        return native_main()
    parser = argparse.ArgumentParser(description=__doc__)
    add_core_archive_options(parser)
    for name in ("core", "package", "native", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--core-commit", required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--profile", choices=("genshin", "starrail"), required=True)
    args = parser.parse_args()
    raw = args.native.read_bytes()
    rows = {r["case"]: r for r in json.loads(raw)["cases"]}
    case = DailyCard(args.profile)
    case.expected = {}
    for index, stage in enumerate((*case.stages, "other"), 1):
        row = rows[stage]
        assert row["input"] == case.command and not row["external_http"]
        assert row["executed_handlers"] == [
            f"plugins.{case.package}.{case.package}.{case.handler}.send_daily_info_pic"
        ]
        (part,) = row["parts"]
        if stage == "other":
            assert not row["http_details"]
            case.other = part["text"]
            continue
        for request, route in zip(row["http_details"], case.routes, strict=True):
            assert request["checked_application"] and request["sequence"] == index
            assert request["path"] == route.role_path and request["query"] == route.query
        assert part["pixels"]["size"] == case.size
        case.expected[stage] = part["pixels"]
    assert len({item["rgb_sha256"] for item in case.expected.values()}) == len(case.stages)
    args.source = case.source
    with tempfile.TemporaryDirectory(dir=ROOT) as folder:
        case.profile = Path(folder) / "profile"
        prepare(case.profile / "resources", case.key)
        report = asyncio.run(check(args, Path(folder), case))
    report.update(native_sha256=sha256(raw).hexdigest(), core=args.core_commit,
                  core_archive=args.core_archive_sha256)
    args.output.write_text(json.dumps(report, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
