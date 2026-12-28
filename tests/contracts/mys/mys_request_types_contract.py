"""Compare public account-request imports and one plugin record query in separate runtimes."""

import ast
import asyncio
import hashlib
import json
import logging
import sys
import tempfile
from contextlib import ExitStack
from datetime import datetime
from importlib import import_module
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from contracts.mys.mys_account_contract import COOKIE, DEVICE, FP, UID, Capture
from contracts.mys.mys_models_contract import declared_imports
from contracts.support.native_contract import ROOT, offline
from contracts.support.reference import COMMIT as REFERENCE_COMMIT
from contracts.support.reference import REFERENCE, copy_reference
from contracts.support.worker_cases import observe_sides

PREFIX = "gsuid_core.utils.api.mys."


def check_record_methods(reference, worker):
    def methods(source):
        cls = next(node for node in ast.parse(source).body if isinstance(node, ast.ClassDef) and node.name == "MysApi")
        return {method.name: ast.dump(method) for method in cls.body if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef))}

    native = methods((reference / "gsuid_core/utils/api/mys/request.py").read_bytes())
    with ZipFile(worker) as archive:
        port = methods(archive.read("plugin_mys_schema/request.py"))
    assert port and all(native.get(name) == body for name, body in port.items())
    return sorted(port)


async def plugin_local_record():
    from gsuid_core.utils.api.mys.request import MysApi, PLAYER_ABYSS_INFO, PLAYER_INFO

    calls = []

    class LocalRecord(MysApi):
        async def simple_mys_req(self, endpoint, uid, *args, cookie=None, game_name=None):
            assert endpoint is PLAYER_INFO or endpoint is PLAYER_ABYSS_INFO
            calls.append([uid, list(args), cookie, game_name])
            return {"data": len(calls)}

    plugin = LocalRecord()
    assert await plugin.get_info(UID) == 1
    assert await plugin.get_spiral_abyss_info(UID, "2") == 2
    assert await plugin.get_character_list(UID, "OWNER") == -51
    assert await plugin.get_character(UID, [42]) == -51
    return calls


async def plugin_query(capture):
    from gsuid_core.utils.api.mys.account_request import CookieTokenInfo
    from gsuid_core.utils.api.mys.base_request import ApiEndpoint, GsUID, GsUser
    from gsuid_core.utils.api.mys.request import DAILY_NOTE, DailyNoteData, MysApi
    from gsuid_core.utils.database import models

    assert GsUID is models.GsUID and GsUser is models.GsUser
    await GsUID.full_insert_data(main_uid=UID, uid_1="100008000", game_name="gs")
    role = await GsUID.get_main_uid("100008000", "gs")
    await GsUser.full_insert_data(user_id="reader", bot_id="adapter", uid=role, region="cn_gf01",
                                  cookie=COOKIE, fp=FP, device_id=DEVICE)

    class PluginApi(MysApi):
        async def simple_mys_req(self, endpoint, *args, **kwargs):
            assert isinstance(endpoint, ApiEndpoint) and endpoint is DAILY_NOTE
            return await super().simple_mys_req(endpoint, *args, **kwargs)

    entry = CookieTokenInfo(uid=role, cookie_token=await GsUser.get_user_cookie_by_uid(role, "gs"))
    assert entry["uid"] == UID and entry["cookie_token"] == COOKIE
    capture.payload = {"retcode": 0, "data": {"current_resin": 123}}
    note = DailyNoteData(await PluginApi().get_daily_data(entry["uid"]))
    assert note == capture.payload["data"]
    [request] = capture.calls
    assert request["owner_cookie"] and request["method"] == "GET"
    assert request["query"] == {"role_id": UID, "server": "cn_gf01"}
    return {"record": note, "request": request}


async def game_records(capture):
    from gsuid_core.utils.api.mys import MysApi
    from gsuid_core.utils.api.mys import request
    from gsuid_core.utils.api.mys.bbs_request import BBSMysApi
    from gsuid_core.utils.api.mys.sign_request import SignMysApi, MONTHLY_AWARD, MonthlyAward
    from gsuid_core.utils.api.mys import api, models
    from gsuid_core.utils.api.mys_api import mys_api

    assert MysApi is request.MysApi and isinstance(mys_api, MysApi)
    assert issubclass(MysApi, SignMysApi) and issubclass(SignMysApi, BBSMysApi)
    assert request.SignMysApi is SignMysApi and SignMysApi.get_award is MysApi.get_award
    assert MONTHLY_AWARD is api.MONTHLY_AWARD and MonthlyAward is models.MonthlyAward
    calls_before = len(capture.calls)
    raw = {"list": [{"base": {"id": 1, "image": "card"}, "relics": [2]}, {"id": 3}]}
    flat = mys_api._normalize_character_list(raw)
    assert flat["list"][0]["card_image"] == "card" and flat["list"][1] == {"id": 3}
    assert await mys_api.get_batch_compute_info(UID, []) == -200
    capture.payload = {"retcode": 0, "data": {"rounds": [1, 2]}}
    result = await mys_api.get_poetry_abyss_data(UID, 2)
    assert result == capture.payload["data"]
    assert await mys_api.get_poetry_abyss_data(UID, 2) == result
    capture.payload = {"retcode": 0, "data": {"days": 90}}
    with patch.object(request, "datetime", wraps=datetime) as clock:
        clock.now.return_value = datetime(2024, 5, 1, 12)
        season = await mys_api.get_season_post_data(UID)
    assert season == capture.payload["data"]
    wire = capture.calls[calls_before:]
    assert len(wire) == 2 and all(r["method"] == "GET" and r["owner_cookie"] for r in wire)
    assert {k: wire[1]["query"][k] for k in ("year", "month", "day")} == {
        "year": "2024", "month": "2", "day": "1",
    }
    return {"character": flat, "combat": result, "season": season, "requests": wire}


async def check_unavailable_transport(capture):
    from gsuid_core.utils.api.mys import MysApi, request
    from plugin_mys import Account, account_scope

    client = MysApi()
    before = len(capture.calls)
    with account_scope("gs", Account(UID, COOKIE)):
        for operation in (
            client.get_poetry_abyss_data(UID),
            client.endpoint_request(request.SEASON_POST, UID, ds_mode="none"),
            client.get_character_detail(UID, [42]),
        ):
            try:
                await operation
            except NotImplementedError:
                continue
            raise AssertionError("unavailable record transport reported a result")
    assert len(capture.calls) == before


async def child(mode, reference, worker):
    sys.addaudithook(offline)
    imports = declared_imports(reference / "gsuid_core/utils/api/mys")
    capture = Capture()
    with ExitStack() as stack:
        if mode == "native":
            sys.path.insert(0, str(Path.cwd()))
            from gsuid_core.utils.database import base_models as db

            await db.init_database()
            from gsuid_core.utils._mihoyo_compat import ensure_legacy_mihoyo_tables
            from gsuid_core.utils.database.startup import create_core_tables

            await create_core_tables()
            await ensure_legacy_mihoyo_tables()
            stack.enter_context(capture.native_transport())
        else:
            sys.path.insert(0, str(worker))
            from sayu_compat import install
            from plugin_runtime import PluginRuntime
            from plugin_bindings import binding_scope
            from plugin_mys import Account, account_scope
            from service_settings import management_scope

            work = Path.cwd()
            data = work / "private"
            install("type_probe", "", data, source_root=work)
            runtime = PluginRuntime(data)
            runtime.install(work, "type_probe")
            with management_scope(writable=True):
                async with runtime.orm.startup():
                    await runtime.orm.migrate()
            local_calls = await plugin_local_record()
            stack.enter_context(binding_scope("reader", "adapter", True, writable=True, account_records=True))
            account = Account(UID, COOKIE, lambda *args: {"DS": "fixture"}, device_id=DEVICE, fp=FP)
            stack.enter_context(account_scope("gs", account))
            stack.enter_context(capture.worker_transport())
        try:
            for name, names in imports.items():
                module = import_module(PREFIX + name)
                for alias, (source, original) in names.items():
                    assert getattr(module, alias) is getattr(import_module(PREFIX + source), original), (name, alias)
            if mode == "native":
                local_calls = await plugin_local_record()
            report = {"imports": imports, "local_record": local_calls, **await plugin_query(capture),
                      "game_records": await game_records(capture)}
            if mode == "loader":
                await check_unavailable_transport(capture)
            return report
        finally:
            if mode == "native":
                await db.engine.dispose()


def run_case(parser):
    parser.paths("reference", "worker")
    parser.add_argument("--loader-python", type=Path)
    parser.paths("output")
    parser.add_argument("--child", choices=("native", "loader"))
    args = parser.parse_args()
    reference, worker = args.reference.resolve(), args.worker.resolve()
    if args.child:
        report = asyncio.run(child(args.child, reference, worker))
    else:
        if not args.loader_python:
            parser.error("--loader-python is required for the paired comparison")
        record_methods = check_record_methods(reference, worker)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            flags = ["--reference", root / "native", "--worker", worker]
            _, reports = observe_sides(args, root, "--child", flags, timeout=90)
            assert reports["native"] == reports["loader"]
            report = {"reference": REFERENCE_COMMIT, "worker": hashlib.sha256(worker.read_bytes()).hexdigest(),
                      "native_record_methods": record_methods,
                      **reports}
    args.output.write_text(json.dumps(report, indent=2), encoding="utf8")


async def bbs_reads(api, capture):
    results = {}
    for name, method, args, payload in (
        (
            "public_post",
            "get_bbs_post_detail",
            ("10001",),
            {"retcode": 0, "data": {"post": {"subject": "Fixture"}}},
        ),
        ("missing_post", "get_bbs_post_detail", ("10002",), {"code": -42}),
        ("missing_data", "get_bbs_post_detail", ("10003",), {"retcode": 0}),
        (
            "collection",
            "get_bbs_collection",
            ("50001",),
            {"retcode": 0, "data": {"posts": ["p"]}},
        ),
        (
            "empty_collection",
            "get_bbs_collection",
            ("50002", "6"),
            {"retcode": 0, "data": {}},
        ),
    ):
        capture.payload = payload
        try:
            value = {"value": await getattr(api, method)(*args)}
        except Exception as exc:
            value = {"exception": type(exc).__name__, "detail": str(exc)}
        results[name] = value
    return results


async def compare_bbs(worker):
    sys.addaudithook(offline)
    from gsuid_core.utils.api.mys_api import _MysApi
    from plugin_bindings import binding_scope
    from plugin_mys import Account, MysApi, account_scope

    native, product = Capture(), Capture()

    with native.native_transport():
        reference = await bbs_reads(_MysApi(), native)
    api = MysApi()
    with product.worker_transport():
        try:
            await api.get_bbs_post_detail("10001")
        except NotImplementedError as exc:
            unavailable = str(exc)
        else:
            raise AssertionError("missing issuer must stop before HTTP")
        assert not product.calls
        api._authorize_public_bbs = (
            lambda method, url, params: "fixture-public-signature"
        )
        actual = await bbs_reads(api, product)
        assert (
            reference == actual
            and native.calls == product.calls
            and len(product.calls) == 5
        )
        with (
            binding_scope("actor", "adapter", True, writable=True),
            account_scope("gs", Account("10001", COOKIE)),
        ):
            product.payload = {"retcode": 0, "data": {"post": "same public read"}}
            assert (await api.get_bbs_post_detail("10001"))["post"]
    assert all(
        "cookie" not in h and "x-rpc-device_id" not in h and "x-rpc-device_fp" not in h
        for h in native.prepared + product.prepared
    )
    assert actual["public_post"] == {"value": {"post": {"subject": "Fixture"}}}
    assert (
        actual["missing_post"] == {"value": -42}
        and actual["missing_data"]["exception"] == "KeyError"
    )
    assert actual["collection"] == {"value": ["p"]} and actual["empty_collection"] == {
        "value": -500
    }
    return {
        "reference": REFERENCE_COMMIT,
        "worker_sha256": hashlib.sha256(
            (worker if worker.is_file() else worker / "plugin_mys.py").read_bytes()
        ).hexdigest(),
        "cases": actual,
        "requests": native.calls,
        "headers": {"native": native.prepared, "loader": product.prepared},
        "without_issuer": {"exception": unavailable, "http_calls": 0},
        "scope": "Native generated the web signature. Loader used an explicitly injected test issuer and omitted the original mobile client headers. Neither sent owner credentials or device identifiers. No live signature, profile session, or endpoint acceptance was verified.",
    }


def run_bbs(parser):
    sys.stdout.reconfigure(encoding="utf8")
    sys.stderr.reconfigure(encoding="utf8")
    parser.add_argument("--reference", type=Path, default=REFERENCE)
    parser.add_argument("--worker", type=Path, default=ROOT / "worker")
    parser.paths("output")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="sayu-bbs-") as tmp:
        work = Path(tmp)
        copy_reference(args.reference, work)
        sys.path[:0] = [str(work), str(args.worker.resolve())]
        try:
            report = asyncio.run(compare_bbs(args.worker.resolve()))
        finally:
            logging.shutdown()
            sys.excepthook = sys.__excepthook__
    args.output.write_text(json.dumps(report, indent=2), encoding="utf8")
    print("Matched five original public BBS outcomes with an injected web issuer.")
