"""Compare public account-request imports and one plugin record query in separate runtimes."""

import argparse
import ast
import asyncio
from contextlib import ExitStack
import hashlib
from importlib import import_module
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from mys_account_contract import Capture, COOKIE, DEVICE, FP, UID
from native_contract import REFERENCE_COMMIT, copy_reference, offline


PREFIX = "gsuid_core.utils.api.mys."
MODULES = ("base_request", "account_request", "request")


def declared_imports(reference):
    imports = {}
    for module in MODULES:
        source = reference / "gsuid_core/utils/api/mys" / (module + ".py")
        imports[module] = {
            alias.asname or alias.name: [node.module, alias.name]
            for node in ast.parse(source.read_bytes()).body
            if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module in ("api", "models")
            for alias in node.names
        }
    return imports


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


async def child(mode, reference, worker):
    sys.addaudithook(offline)
    imports = declared_imports(reference)
    capture = Capture()
    with ExitStack() as stack:
        if mode == "native":
            sys.path.insert(0, str(Path.cwd()))
            from gsuid_core.utils.database import base_models as db

            await db.init_database()
            from gsuid_core.utils.database.startup import create_core_tables

            await create_core_tables()
            stack.enter_context(capture.native_transport())
        else:
            sys.path.insert(0, str(worker))
            from sayu_compat import install
            from plugin_runtime import PluginRuntime
            from plugin_bindings import binding_scope
            from plugin_mys import Account, account_scope
            from service_settings import management_scope
            import httpx2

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
            client = httpx2.AsyncClient
            stack.enter_context(patch.object(httpx2, "AsyncClient", lambda **kw: client(
                transport=httpx2.MockTransport(capture.worker_http), **kw
            )))
        try:
            for name, names in imports.items():
                module = import_module(PREFIX + name)
                for alias, (source, original) in names.items():
                    assert getattr(module, alias) is getattr(import_module(PREFIX + source), original), (name, alias)
            if mode == "native":
                local_calls = await plugin_local_record()
            return {"imports": imports, "local_record": local_calls, **await plugin_query(capture)}
        finally:
            if mode == "native":
                await db.engine.dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", type=Path, required=True)
    parser.add_argument("--worker", type=Path, required=True)
    parser.add_argument("--loader-python", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--child", choices=("native", "loader"))
    args = parser.parse_args()
    reference, worker = args.reference.resolve(), args.worker.resolve()
    if args.child:
        report = asyncio.run(child(args.child, reference, worker))
    else:
        if not args.loader_python:
            parser.error("--loader-python is required for the paired comparison")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            native = root / "native"
            copy_reference(reference, native)
            (root / "loader").mkdir()
            reports = {}
            for mode, exe in (("native", sys.executable), ("loader", args.loader_python.resolve())):
                output = root / (mode + ".json")
                subprocess.run([exe, "-IB", "-X", "utf8", __file__, "--child", mode, "--reference", native,
                                "--worker", worker, "--output", output], cwd=root / mode, check=True, timeout=90)
                reports[mode] = json.loads(output.read_bytes())
            assert reports["native"] == reports["loader"]
            report = {"reference": REFERENCE_COMMIT, "worker": hashlib.sha256(worker.read_bytes()).hexdigest(),
                      **reports}
    args.output.write_text(json.dumps(report, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
