"""Run a common record caller on GsCore SQLite and the packaged, authorized Core channel."""

import argparse
import asyncio
from datetime import date, timedelta
from hashlib import sha256
from importlib.util import module_from_spec, spec_from_file_location
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from unittest.mock import patch
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from mys_package_session_fixture import UID
from mys_role_card_contract import account_test_device, application_constants
from native_contract import copy_reference, offline, REFERENCE_COMMIT
from player_delivery_contract import ROOT, add_core_archive_options, check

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
PAYLOAD = {
    "detail": {"list": [{"base": {"id": 42}}, {"base": {"id": 7}}]},
    "normalized": {"list": [{"base": {"id": 42, "image": "portrait"}, "relics": [7]}]},
    "list": {"list": [{"base": {"id": 42}}]},
    "calendar": {"events": [3, 5]},
    "achievement": {"list": [{"id": 31}]},
    "season": {"days": 90},
}


def parameters(case):
    if case == "denied":
        return {"character_ids": [7]}
    if case == "season":
        then = date.today() - timedelta(days=90)
        return {"year": str(then.year), "month": str(then.month), "day": str(then.day)}
    return {"character_ids": [42, 7, 42]} if case == "detail" else {}


def service_response(case):
    if case == "denied":
        return {"retcode": 10102, "message": "private profile"}
    return {"retcode": 0, "data": PAYLOAD[case]}


def check_native_value(case, value):
    if case == "denied":
        assert type(value) is int and value == 10102
    elif case == "normalized":
        (character,) = value["list"]
        assert character["id"] == 42 and character["card_image"] == "portrait"
        assert character["reliquaries"] == [7] and "base" not in character
    else:
        expected = PAYLOAD[case]
        assert value == (
            expected["list"] if case in {"detail", "achievement"} else expected
        )


async def native():
    sys.addaudithook(offline)
    sys.path.insert(0, str(Path.cwd()))
    import aiohttp
    from gsuid_core.utils.database import base_models

    await base_models.init_database()
    from gsuid_core.utils.database.startup import create_core_tables

    await create_core_tables()
    spec = spec_from_file_location("fixture", PLUGIN)
    plugin = module_from_spec(spec)
    spec.loader.exec_module(plugin)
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
            location.hostname == "bbs-api-os.hoyolab.com"
            and location.path == PATHS[case]
        )
        assert method == ("GET" if case == "season" else "POST")
        role = {"role_id": UID, "server": "os_usa"}
        extra = parameters(case)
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
            headers[key] == value for key, value in application_constants(True).items()
        )
        calls.append({"method": method, "path": location.path, "extra": extra})
        return Response()

    async def invoke(name):
        return await plugin.run_record("reader", "adapter", UID, ACCOUNT, name)

    results = {}
    try:
        assert await invoke("seed") == 0
        with patch.object(aiohttp.ClientSession, "_request", service):
            for case in PATHS:
                before = len(calls)
                value = await invoke(case)
                assert len(calls) == before + 1
                check_native_value(case, value)
                results[case] = dict(calls[-1], value=value)
    finally:
        await base_models.engine.dispose()
    return {
        "reference": REFERENCE_COMMIT,
        "plugin": sha256(PLUGIN.read_bytes()).hexdigest(),
        "records": results,
    }


class Scenario:
    overseas = True
    account = ACCOUNT
    token = "local-test-input"

    def __init__(self, case, oracle):
        self.case = case
        self.expected = oracle["records"][case]
        self.role_path = PATHS[case]
        assert self.expected["path"] == self.role_path
        extra = self.expected["extra"]
        self.role_json = extra if self.expected["method"] == "POST" else None
        self.role_arguments = tuple(extra.items()) if self.role_json is None else ()

    def test_plugin(self, root):
        source = root / "game-record-source"
        package = source / "GenshinUID"
        package.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(PLUGIN, package / "__init__.py")
        return str(source)

    def delivery_options(self):
        from ygl_test_subject.services.player_delivery import PlayerApplicationHeaders

        return {
            "role_headers": PlayerApplicationHeaders(
                constants=tuple(application_constants(True).items()),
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
            result = await command(f"recordfixture {UID} {ACCOUNT} {case}", who)
            assert result.status.value == "success", (
                case,
                result.status.value,
                getattr(result.error, "code", None),
            )
            texts = [b.text for b in result.document.ordered_blocks if b.kind == "text"]
            (record,) = [s for s in texts if "record-result=" in s]
            return json.loads(record.split("record-result=", 1)[1])

        assert await invoke("seed") == 0
        assert await invoke(self.case, "bob") == -51 and not peer.receipts
        assert await invoke(self.case) == self.expected["value"]
        assert [item[:2] for item in peer.receipts] == [
            ("material", self.role_path),
            ("resource", self.role_path),
        ]
        assert peer.receipts[0][2] == peer.receipts[1][2]
        assert len(peer.application_receipts) == 1
        assert (await command("fixture-revoke")).status.value == "success"
        denied = await command(f"recordfixture {UID} {ACCOUNT} {self.case}")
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", type=Path)
    parser.add_argument("--child", action="store_true")
    parser.add_argument("--native", type=Path)
    parser.add_argument("--oracle", type=Path)
    parser.add_argument("--core", type=Path)
    parser.add_argument("--core-commit")
    add_core_archive_options(parser)
    parser.add_argument("--package", type=Path)
    parser.add_argument("--sha256")
    parser.add_argument("--case", choices=PATHS)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.child:
        report = asyncio.run(native())
    elif args.reference:
        with tempfile.TemporaryDirectory() as directory:
            copy_reference(args.reference.resolve(), Path(directory))
            subprocess.run(
                [
                    sys.executable,
                    "-IB",
                    "-X",
                    "utf8",
                    __file__,
                    "--child",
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
            oracle["reference"] == REFERENCE_COMMIT
            and oracle["plugin"] == sha256(PLUGIN.read_bytes()).hexdigest()
        )
        args.profile, args.source = "genshin", "sayu_player_os"
        with tempfile.TemporaryDirectory(dir=ROOT) as directory:
            report = asyncio.run(
                check(args, Path(directory), Scenario(args.case, oracle))
            )
        report.update(
            core=args.core_commit,
            core_archive=args.core_archive_sha256,
            plugin=oracle["plugin"],
        )
    args.output.write_text(json.dumps(report, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
