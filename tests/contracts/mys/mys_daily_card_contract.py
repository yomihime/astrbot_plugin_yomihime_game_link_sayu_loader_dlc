"""Compare the original daily cards and their ordered, authorized reads.

Run with --mode native --profile genshin/starrail --mys-session first. Supply --native
and the sealed Core and Loader arguments to the packaged run.
"""

import argparse
import asyncio
import base64
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace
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

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.media.image_contract_fixture import pixel_signature, set_image_quality
from contracts.support.reference import COMMIT, verified_cases
from contracts.mys.mys_activity_contract import Activity
from contracts.mys.mys_ledger_contract import Ledger, SEED
from contracts.mys import mys_package_session_fixture as session
from contracts.support.native_contract import REFERENCE_COMMIT
from contracts.delivery.player_delivery_contract import ROOT, add_core_archive_options, check, private_text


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


class PrivateCard(Ledger):
    command_images = True
    text_stages = ()
    error_stages = ()

    def __init__(self, key, overseas):
        super().__init__(key, overseas)
        self.wrong_role = False
        self.images = {}
        self.order = []

    @asynccontextmanager
    async def external_peer(self, policy):
        from tests.fixtures.player_delivery import player_peer
        from ygl_test_subject.services.player_source import PlayerRoleResource

        def material(target):
            assert target["account"] == self.account
            cookie = f"account_id={self.account};cookie_token={self.token}"
            assert target["credential_sha256"] == sha256(cookie.encode()).hexdigest()
            return {"account_id": self.account, "cookie_token": self.token}, secrets.token_urlsafe(32)

        def reply(group, path, query):
            case = self.routes[len(self.order) % len(self.routes)]
            assert case in group
            assert path == case.role_path and query == case.query
            self.order.append(path)
            # The controlled issuer expects the next request's independently
            # declared arguments, never the values supplied by the worker.
            case.peer.role_arguments = group[(group.index(case) + 1) % len(group)].role_arguments
            return case.response()

        routes = {}
        groups = {}
        for case in self.routes:
            groups.setdefault(case.source, []).append(case)
        self.grants = [group[0] for group in groups.values()]
        async with AsyncExitStack() as stack:
            for case, group in zip(self.grants, groups.values(), strict=True):
                route = policy if case is self else case.player_policy(policy.module_id)
                additional = []
                for member in group[1:]:
                    sibling = member.player_policy(policy.module_id)
                    assert sibling.host == route.host and sibling.delivery == route.delivery
                    additional.append(PlayerRoleResource(sibling.path, sibling.role_query))
                if additional:
                    route = replace(route, additional_roles=tuple(additional))

                def configure(app, peer, members=group):
                    for item in members:
                        item.configure_app(app, peer)

                peer = await stack.enter_async_context(player_peer(
                    route, reply=partial(reply, group), material=material, local_routes=routes,
                    issuer_host=case.source.replace("_", "-") + ".example.test", configure_app=configure,
                ))
                for item in group:
                    item.peer = peer
            self.approved_peers = tuple(case.peer for case in self.grants)
            yield self.peer

    def confirm(self, peer, session_id):
        (case,) = [item for item in self.grants if item.peer is peer]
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
        for route in self.grants[1:]:
            await login(route.source)
        for index, stage in enumerate(self.stages, 1):
            if index == 2:
                await enable(False)
                await enable(True)
            before = len(self.deliveries)
            result = await command(self.command)
            assert self.order == [r.role_path for r in self.routes] * index
            assert self.route.status.value == "sent" and self.route.receipt is not None
            ((target, message),) = self.deliveries[before:]
            assert target.endswith(":FriendMessage:alice")
            (content,) = message.chain
            if stage in self.error_stages:
                assert result.status.value == "error" and result.error.code.value == "upstream_error"
                assert getattr(result, "command_reply", None) is None
                assert result.document is None and content == "上游服务暂时不可用。"
                continue
            assert result.status.value == "success", (stage, result.status.value)
            if hasattr(result, "command_reply"):
                if isinstance(self.expected[stage], str):
                    assert private_text(result) == content == self.expected[stage]
                else:
                    assert result.privacy.value == "private" and result.document is None
                    ((part,),) = result.command_reply.frames
                    assert part.kind == "image" and isinstance(part.data, bytes)
                    assert content == part.data and pixel_signature(content) == self.expected[stage]
                continue
            assert result.document.privacy.value == "private"
            if isinstance(self.expected[stage], str):
                assert content == f"Sayu Loader\n{self.key}\n{self.expected[stage]}"
                continue
            (block,) = (b for b in result.document.ordered_blocks if b.kind == "image")
            assert pixel_signature(content) == self.images[block.asset_id] == self.expected[stage]
        before = len(self.deliveries)
        other = await command(self.command, "bob")
        assert other.status.value == "success"
        ((target, message),) = self.deliveries[before:]
        assert target.endswith(":FriendMessage:bob")
        (text,) = message.chain
        if hasattr(other, "command_reply"):
            assert private_text(other) == text == self.other
        else:
            assert text == f"Sayu Loader\n{self.key}\n{self.other}"
        for peer in self.approved_peers:
            expected = [(step, item.role_path) for item in self.routes if item.peer is peer
                        for step in ("material", "resource")]
            assert [(r[0], r[1]) for r in peer.receipts] == expected * len(self.stages)
        return dict(package=digest, worker=binding[2], snapshot=binding[4], order=self.order,
                    images=self.expected, reopened=True, other_reads=0)


class DailyCard(PrivateCard):
    callback = "send_daily_info_pic"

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


def native_main(factory, setup, adapter):
    from contracts.accounts import upstream_account_contract as contract

    if "--child" in sys.argv:
        local = Path(sys.argv[sys.argv.index("--local") + 1]) if "--local" in sys.argv else contract.LOCAL
        if Path.cwd().parent != local.resolve(strict=True) or not Path.cwd().name.startswith("upstream-account-"):
            raise ValueError("isolated native directory required")
        setup(Path.cwd() / "data", sys.argv[sys.argv.index("--profile") + 1])
    compact = contract.compact

    def observe(kind, data):
        part = compact(kind, data)
        if kind == "image":
            part["pixels"] = pixel_signature(base64.b64decode(data.removeprefix("base64://"), validate=True))
        return part

    def scenarios(key, stored):
        assert key in ("genshin", "starrail")
        runpy.run_path(str(SEED))
        case = factory(key, stored)
        routes = {item.role_path: item for item in case.routes}

        def provider(method, url, *args, **kwargs):
            return routes[urlsplit(str(url)).path].native(method, url, *args, **kwargs)

        session.reply = provider
        session.handler_trace = partial(session.handler_trace, extra=(case.callback,))
        return [
            ("seed", "A", case.seed), ("bind", "A", case.bind),
            *((stage, "A", case.command) for stage in case.stages), ("other", "B", case.command),
        ]

    contract.compact = observe
    session.scenarios = scenarios
    contract.__file__ = sys.argv[0]
    # Match the worker's Windows font search path. A system FriBidi DLL
    # otherwise changes glyph advances even with the same bundled font.
    contract.main(inherit_path=False, primary_adapter=adapter)


def daily(key, stored):
    assert not stored
    return DailyCard(key)


def main(factory=daily, setup=prepare, adapter="onebot"):
    if any(arg == "--mode" or arg.startswith("--mode=") for arg in sys.argv[1:]):
        return native_main(factory, setup, adapter)
    parser = argparse.ArgumentParser(description=__doc__)
    add_core_archive_options(parser)
    for name in ("core", "package", "native", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--core-commit", required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--profile", choices=("genshin", "starrail"), required=True)
    parser.add_argument("--current", action="store_true", help="Require the current pinned native receipt")
    args = parser.parse_args()
    raw = args.native.read_bytes()
    native = json.loads(raw)
    cases = verified_cases(raw, args.profile) if args.current else native["cases"]
    rows = {r["case"]: r for r in cases}
    first = next(r["http_details"][0] for r in rows.values() if r["http_details"])
    case = factory(args.profile, not first["overseas"])
    lock = json.loads((ROOT / "profiles/lock.json").read_bytes())[args.profile]
    case.native_reference = COMMIT if args.current else REFERENCE_COMMIT
    assert native["reference"] == case.native_reference
    assert native["snapshot"] == lock["snapshot_sha256"] and native["commit"] == lock["commit"]
    errors = [name for phase, name in native["lifecycle"]["logged_errors"] if phase == "dispatch"]
    assert set(errors) == ({"ValueError"} if case.error_stages else set())
    case.expected = {}
    for index, stage in enumerate((*case.stages, "other"), 1):
        row = rows[stage]
        assert row["input"] == case.command and not row["external_http"] and row["adapter"] == adapter
        assert row["executed_handlers"] == [
            f"plugins.{case.package}.{case.package}.{case.handler}.{case.callback}"
        ]
        if stage == "other":
            (part,) = row["parts"]
            assert not row["http_details"]
            case.other = part["text"]
            continue
        for request, route in zip(row["http_details"], case.routes, strict=True):
            assert request["checked_application"] and request["sequence"] == index
            assert request["path"] == route.role_path and request["query"] == route.query
        if stage in case.error_stages:
            assert not row["parts"]
            continue
        (part,) = row["parts"]
        if stage in case.text_stages:
            assert "隐私" in part["text"]
            case.expected[stage] = part["text"]
        else:
            assert part["pixels"]["size"] == case.size
            case.expected[stage] = part["pixels"]
    images = [item["rgb_sha256"] for item in case.expected.values() if isinstance(item, dict)]
    assert images and len(set(images)) == len(images)
    args.source = case.source
    with tempfile.TemporaryDirectory(dir=ROOT / ".sayu-local") as folder:
        case.profile = Path(folder) / "profile"
        setup(case.profile / "resources", case.key)
        report = asyncio.run(check(args, Path(folder), case))
    report.update(native_sha256=sha256(raw).hexdigest(), core=args.core_commit,
                  core_archive=args.core_archive_sha256)
    args.output.write_text(json.dumps(report, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
