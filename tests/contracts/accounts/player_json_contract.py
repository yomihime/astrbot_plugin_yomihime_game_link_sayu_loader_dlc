"""Run a common record caller on GsCore SQLite and the packaged, authorized Core channel."""

import asyncio
import json
import subprocess
import sys
import tempfile
from datetime import date, timedelta
from hashlib import sha256
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

from contracts.cli import current_command
from contracts.delivery.player_delivery_contract import ROOT, add_paired_options, check
from contracts.mys.fixture_role_ids import PRIMARY_ROLE
from contracts.mys.mys_package_session_fixture import UID
from contracts.mys.mys_role_card_contract import account_test_device, application_constants
from contracts.mys.player import install_probe
from contracts.support.host_fixture import private_text
from contracts.support.native_contract import offline
from contracts.support.reference import COMMIT, select_reference

PLUGIN = ROOT / "tests/player_fixture/game_records.py"
ACCOUNT = "700000007"
BASE = "/game_record/genshin/"
PATHS = {
    "detail": BASE + "api/character/detail",
    "denied": BASE + "api/character/detail",
    "normalized": BASE + "api/character/list",
    "list": BASE + "api/character/list",
    "calendar": BASE + "api/act_calendar",
    "achievement": BASE + "api/achievement",
    "season": BASE + "wapi/query_tool",
}
CALC = "/event/e20200928calculate/"
for territory in ("os", "cn"):
    PATHS["calculate-" + territory] = CALC + "v1/sync/avatar/detail"
    for operation in ("compute", "compute_ids"):
        PATHS[operation + "-" + territory] = CALC + "v3/batch_compute"
PAYLOAD = {
    "detail": {"list": [{"base": {"id": 42}}, {"base": {"id": 7}}]},
    "normalized": {"list": [{"base": {"id": 42, "image": "portrait"}, "relics": [7]}]},
    "list": {"list": [{"base": {"id": 42}}]},
    "calendar": {"events": [3, 5]},
    "achievement": {"list": [{"id": 31}]},
    "season": {"days": 90},
}


def host(case):
    if case.endswith("-cn"):
        return "api-takumi.mihoyo.com"
    if case.endswith("-os"):
        return "sg-public-api.hoyolab.com"
    return "bbs-api-os.hoyolab.com"


def parameters(case, body):
    if case.startswith("calculate-"):
        return {"avatar_id": 42}
    if case.startswith("compute_ids-"):
        return {"items": ["007", 3, 3]}
    if case.startswith("compute-"):
        items = body["items"]
        assert len(items) == 64 and [item["avatar_id"] for item in items] == list(range(64))
        assert "weapon" not in items[0] and items[1]["weapon"]["is_recommend"] is False
        assert [skill["id"] for skill in items[0]["skill_list"]] == ["1", "2", "9"]
        assert len(json.dumps(items)) > 16384
        return {"items": items}
    if case == "denied":
        return {"character_ids": [7]}
    if case == "season":
        then = date.today() - timedelta(days=90)
        return {"year": str(then.year), "month": str(then.month), "day": str(then.day)}
    return {"character_ids": [42, 7, 42]} if case == "detail" else {}


def service_response(case):
    if case == "denied" or case.startswith("compute_ids-"):
        return {"retcode": 10102, "message": "private profile"}
    if case.startswith("calculate-"):
        return {"retcode": 0, "data": {"avatar_id": 42, "level": 30}}
    if case.startswith("compute-"):
        return {"retcode": 0, "data": {"overall_consume": [{"id": 8, "num": 12}]}}
    return {"retcode": 0, "data": PAYLOAD[case]}


def check_native_value(case, value):
    if case == "denied" or case.startswith("compute_ids-"):
        assert type(value) is int and value == 10102
    elif case == "normalized":
        (character,) = value["list"]
        assert character["id"] == 42 and character["card_image"] == "portrait"
        assert character["reliquaries"] == [7] and "base" not in character
    else:
        expected = service_response(case)["data"]
        assert value == (
            expected["list"] if case in {"detail", "achievement"} else expected
        )


async def native(current):
    sys.addaudithook(offline)
    sys.path.insert(0, str(Path.cwd()))
    import aiohttp
    from gsuid_core.utils.database import base_models

    await base_models.init_database()
    from gsuid_core.utils.database.startup import create_core_tables

    spec = spec_from_file_location("fixture", PLUGIN)
    plugin = module_from_spec(spec)
    spec.loader.exec_module(plugin)
    # Register the fixture's GsUser model before Core creates its tables.
    await create_core_tables()
    calls = []

    class Response:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def json(self):
            return service_response(case)

    async def service(self, method, url, **kwargs):
        location = urlsplit(str(url))
        assert (
            location.hostname == host(case)
            and location.path == PATHS[case]
        )
        get = case == "season" or case.startswith("calculate-")
        assert method == ("GET" if get else "POST")
        role = {"role_id": UID, "server": "os_usa"}
        if "-" in case:
            role = {"uid": UID, "region": "os_usa"} if overseas else {"uid": PRIMARY_ROLE, "region": "cn_gf01"}
        extra = parameters(case, kwargs.get("json"))
        assert (kwargs.get("params") or {}) == (
            {**role, **extra} if method == "GET" else {}
        )
        assert kwargs.get("json") == ({**role, **extra} if method == "POST" else None)
        headers = kwargs["headers"]
        assert (
            headers["Cookie"] == f"account_id={ACCOUNT};cookie_token=local-test-input"
        )
        assert headers["DS"]
        device = account_test_device(ACCOUNT)
        assert (
            headers["x-rpc-device_id"] == device["id"]
            and headers["x-rpc-device_fp"] == device["fp"]
        )
        assert all(
            headers[key] == value for key, value in application_constants(overseas, current=current).items()
        )
        calls.append({"method": method, "path": location.path, "extra": extra})
        return Response()

    async def invoke(name):
        uid = UID if overseas else PRIMARY_ROLE
        return await plugin.run_record("reader", "adapter", uid, ACCOUNT, name)

    results = {}
    try:
        with patch.object(aiohttp.ClientSession, "_request", service):
            for overseas in (True, False):
                assert await invoke("seed") == 0
                for case in PATHS:
                    if case.endswith("-cn") == overseas:
                        continue
                    before = len(calls)
                    value = await invoke(case.split("-")[0])
                    assert len(calls) == before + 1
                    check_native_value(case, value)
                    results[case] = dict(calls[-1], value=value)
    finally:
        await base_models.engine.dispose()
    return {
        "reference": select_reference(current)[0],
        "plugin": sha256(PLUGIN.read_bytes()).hexdigest(),
        "records": results,
    }


class Scenario:
    overseas = True
    account = ACCOUNT
    token = "local-test-input"

    def __init__(self, case, oracle):
        self.case = case
        self.current = oracle["reference"] == COMMIT
        self.overseas = not case.endswith("-cn")
        self.test_uid = UID if self.overseas else PRIMARY_ROLE
        self.expected = oracle["records"][case]
        self.role_path = PATHS[case]
        assert self.expected["path"] == self.role_path
        extra = self.expected["extra"]
        self.role_json = extra if self.expected["method"] == "POST" else None
        self.role_arguments = tuple((k, str(v)) for k, v in extra.items()) if self.role_json is None else ()

    def test_plugin(self, root):
        source = root / "game-record-source"
        package = source / "GenshinUID"
        return str(install_probe(PLUGIN, package))

    def delivery_options(self):
        from ygl_test_subject.services.player_delivery import PlayerApplicationHeaders

        return {
            "role_headers": PlayerApplicationHeaders(
                constants=tuple(application_constants(self.overseas, current=self.current).items()),
                issuer_device=True,
            )
        }

    def role_query(self, region):
        from ygl_test_subject.services.player_source import (
            PlayerQueryField,
            PlayerRoleQuery,
        )

        fields = ()
        if self.case == "season":
            fields = tuple(
                PlayerQueryField(k, maximum=n)
                for k, n in (("year", 9999), ("month", 12), ("day", 31))
            )
        return PlayerRoleQuery("role_id", "server", (region,), fields)

    def resource_body(self, path):
        assert path == self.role_path
        return service_response(self.case)

    async def observe(self, command, peer, binding, digest):
        peer.device_for_account = account_test_device
        peer.role_json = self.role_json
        peer.role_arguments = self.role_arguments

        async def invoke(case, who="alice"):
            result = await command(f"recordfixture {self.test_uid} {ACCOUNT} {case}", who)
            assert result.status.value == "success", (
                case,
                result.status.value,
                getattr(result.error, "code", None),
            )
            if hasattr(result, "command_reply"):
                record = private_text(result)
                assert record.startswith("record-result=")
            else:
                texts = [b.text for b in result.document.ordered_blocks if b.kind == "text"]
                (record,) = [s for s in texts if "record-result=" in s]
            return json.loads(record.split("record-result=", 1)[1])

        assert await invoke("seed") == 0
        operation = self.case.split("-")[0]
        assert await invoke(operation, "bob") == -51 and not peer.receipts
        assert await invoke(operation) == self.expected["value"]
        assert [item[:2] for item in peer.receipts] == [
            ("material", self.role_path),
            ("resource", self.role_path),
        ]
        assert peer.receipts[0][2] == peer.receipts[1][2]
        assert len(peer.application_receipts) == 1
        assert (await command("fixture-revoke")).status.value == "success"
        denied = await command(f"recordfixture {self.test_uid} {ACCOUNT} {operation}")
        assert denied.status.value == "error" and len(peer.receipts) == 2
        return {
            "package": digest,
            "worker": binding[2],
            "case": self.case,
            "owner_reads": 1,
            "foreign_reads": 0,
            "revoked_reads": 0,
            "matched": True,
        }


class Calculation(Scenario):
    role_keys = ("uid", "region")

    def player_policy(self, owner):
        from ygl_test_subject.services.player_delivery import PlayerDelivery
        from ygl_test_subject.services.player_source import (
            PlayerQueryField, PlayerReadPolicy, PlayerRecord, PlayerRoleBody, PlayerRoleQuery,
        )

        fields = ()
        body = None
        if self.role_json is None:
            fields = (PlayerQueryField("avatar_id", maximum=2**31 - 1),)
        else:
            levels = (
                ("id", "id"), ("name", "label"), ("max_level", "uint"),
                ("levelRange", (2, 2, "uint")), ("level_current", "uint"), ("level_target", "uint"),
            )
            skill = PlayerRecord((*levels, ("group_id", "id")))
            weapon = PlayerRecord((*levels, ("weapon_cat_id", "uint"), ("weapon_level", "uint"),
                                   ("is_recommend", "flag")))
            row = PlayerRecord((
                ("avatar_id", "uint"), ("avatar_level_current", "uint"), ("avatar_level_target", "uint"),
                ("element_attr_id", "uint"), ("level", "uint"), ("name", "label"),
                ("skill_list", (0, 32, skill)),
            ), (("weapon", weapon),))
            body = PlayerRoleBody("items", 256, row)
        region = "os_usa" if self.overseas else "cn_gf01"
        return PlayerReadPolicy(
            owner, "sayu_calc_" + self.case[-2:], host(self.case), self.role_path, "account",
            PlayerRoleQuery(*self.role_keys, (region,), fields),
            PlayerDelivery(None, cookie_names=("account_id", "cookie_token"),
                           proof_header="DS", **self.delivery_options()),
            role_body=body,
        )


def run_case(parser):
    parser.add_argument("--reference", type=Path)
    parser.add_argument("--child", action="store_true")
    parser.paths("native", "oracle", "core", required=False)
    add_paired_options(parser)
    parser.add_argument("--package", type=Path)
    parser.add_argument("--sha256")
    parser.add_argument("--case", choices=PATHS)
    parser.paths("output")
    args = parser.parse_args()
    commit, _, copy_reference = select_reference(args.current)
    if args.child:
        report = asyncio.run(native(args.current))
    elif args.reference:
        with tempfile.TemporaryDirectory() as directory:
            copy_reference(args.reference.resolve(), Path(directory))
            subprocess.run(
                [
                    sys.executable,
                    *current_command(),
                    "--child",
                    *(["--current"] if args.current else []),
                    "--output",
                    args.output.resolve(),
                ],
                cwd=directory,
                check=True,
                timeout=90,
            )
        return
    else:
        oracle = json.loads(args.oracle.read_bytes())
        assert (
            oracle["reference"] == commit
            and oracle["plugin"] == sha256(PLUGIN.read_bytes()).hexdigest()
        )
        args.profile, args.source = "genshin", "sayu_player_os"
        scenario = Scenario
        if "-" in args.case:
            scenario = Calculation
            args.source = "sayu_calc_" + args.case[-2:]
        with tempfile.TemporaryDirectory(dir=ROOT) as directory:
            report = asyncio.run(
                check(args, Path(directory), scenario(args.case, oracle))
            )
        report.update(
            core=args.core_commit,
            core_archive=args.core_archive_sha256,
            plugin=oracle["plugin"],
        )
    args.output.write_text(json.dumps(report, indent=2), encoding="utf8")
