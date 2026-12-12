"""Compare the original daily card and its two ordered, authorized reads.

Run with --mode native --profile genshin --mys-session first. Supply --native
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

sys.path.insert(0, str(Path(__file__).resolve().parent))
from image_contract_fixture import pixel_signature, set_image_quality
from mys_activity_contract import Activity
from mys_ledger_contract import Ledger, SEED
import mys_package_session_fixture as session
from player_delivery_contract import ROOT, add_core_archive_options, check


COMMAND = "gs每日"
STATES = ("unsigned", "signed", "refused")


def prepare(resources):
    set_image_quality(resources, 37)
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


class Resin(Ledger):
    command_images = True

    def __init__(self):
        super().__init__("genshin", True)
        self.status = Status(self.key, True, "info")
        self.initial_login_source = self.source = "sayu_player_os"
        self.role_path = "/game_record/genshin/api/dailyNote"
        self.host = "bbs-api-os.hoyolab.com"
        self.role_keys = ("role_id", "server")
        self.role_arguments = ()
        self.query = dict(zip(self.role_keys, (self.test_uid, self.region)))
        self.status.wrong_role = self.wrong_role = False
        self.images = {}
        self.order = []

    def response(self):
        self.reads += 1
        response = session.account_response(self.role_path, self.key)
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
            for case, route, name in (
                (self, policy, "note"),
                (self.status, self.status.player_policy(policy.module_id), "activity"),
            ):
                case.peer = await stack.enter_async_context(player_peer(
                    route, reply=partial(reply, case), material=material, local_routes=routes,
                    issuer_host=name + "-identity.example.test", configure_app=case.configure_app,
                ))
            self.approved_peers = self.peer, self.status.peer
            yield self.peer

    def confirm(self, peer, session_id):
        if peer is self.status.peer:
            return self.status.confirm(peer, session_id)
        assert peer is self.peer
        return super().confirm(peer, session_id)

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
        await login(self.status.source)
        for index, stage in enumerate(STATES, 1):
            if index == 2:
                await enable(False)
                await enable(True)
            before = len(self.deliveries)
            result = await command(COMMAND)
            assert result.status.value == "success", (stage, result.status.value)
            assert self.order == [self.role_path, self.status.role_path] * index
            assert self.route.status.value == "sent" and self.route.receipt is not None
            assert result.document.privacy.value == "private"
            ((target, message),) = self.deliveries[before:]
            assert target.endswith(":FriendMessage:alice")
            (content,) = message.chain
            (block,) = (b for b in result.document.ordered_blocks if b.kind == "image")
            assert pixel_signature(content) == self.images[block.asset_id] == self.expected[stage]
        before = len(self.deliveries)
        other = await command(COMMAND, "bob")
        assert other.status.value == "success"
        ((target, message),) = self.deliveries[before:]
        assert target.endswith(":FriendMessage:bob")
        (text,) = message.chain
        assert text == f"Sayu Loader\n{self.key}\n{self.other}"
        for peer in self.approved_peers:
            assert [r[0] for r in peer.receipts] == ["material", "resource"] * len(STATES)
        return dict(package=digest, worker=binding[2], snapshot=binding[4], order=self.order,
                    images=self.expected, reopened=True, other_reads=0)


def native_main():
    import upstream_account_contract as contract

    if "--child" in sys.argv:
        if Path.cwd().parent != contract.LOCAL.resolve() or not Path.cwd().name.startswith("upstream-account-"):
            raise ValueError("isolated native directory required")
        prepare(Path.cwd() / "data")
    compact = contract.compact

    def observe(kind, data):
        part = compact(kind, data)
        if kind == "image":
            part["pixels"] = pixel_signature(base64.b64decode(data.removeprefix("base64://"), validate=True))
        return part

    def scenarios(key, stored):
        assert key == "genshin" and not stored
        runpy.run_path(str(SEED))
        case = Resin()
        routes = {item.role_path: item for item in (case, case.status)}

        def provider(method, url, *args, **kwargs):
            return routes[urlsplit(str(url)).path].native(method, url, *args, **kwargs)

        session.reply = provider
        session.handler_trace = partial(session.handler_trace, extra=("send_daily_info_pic",))
        return [
            ("seed", "A", case.seed), ("bind", "A", case.bind),
            *((stage, "A", COMMAND) for stage in STATES), ("other", "B", COMMAND),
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
    parser.add_argument("--profile", choices=("genshin",), required=True)
    args = parser.parse_args()
    raw = args.native.read_bytes()
    rows = {r["case"]: r for r in json.loads(raw)["cases"]}
    case = Resin()
    case.expected = {}
    for index, stage in enumerate((*STATES, "other"), 1):
        row = rows[stage]
        assert row["input"] == COMMAND and not row["external_http"]
        assert row["executed_handlers"] == ["plugins.GenshinUID.GenshinUID.genshinuid_resin.send_daily_info_pic"]
        (part,) = row["parts"]
        if stage == "other":
            assert not row["http_details"]
            case.other = part["text"]
            continue
        for request, route in zip(row["http_details"], (case, case.status), strict=True):
            assert request["checked_application"] and request["sequence"] == index
            assert request["path"] == route.role_path and request["query"] == route.query
        assert part["pixels"]["size"] == [700, 1300]
        case.expected[stage] = part["pixels"]
    assert len({item["rgb_sha256"] for item in case.expected.values()}) == len(STATES)
    args.source = case.source
    with tempfile.TemporaryDirectory(dir=ROOT) as folder:
        case.profile = Path(folder) / "profile"
        prepare(case.profile / "resources")
        report = asyncio.run(check(args, Path(folder), case))
    report.update(native_sha256=sha256(raw).hexdigest(), core=args.core_commit,
                  core_archive=args.core_archive_sha256)
    args.output.write_text(json.dumps(report, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
