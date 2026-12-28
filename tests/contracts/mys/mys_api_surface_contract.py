"""Compare MysApi plugin request builders, local helpers and ORM aliases offline."""

import argparse
import asyncio
from contextlib import AsyncExitStack
from hashlib import sha256
import inspect
import json
from pathlib import Path
import signal
import ssl
import subprocess
import sys
import tempfile
from types import ModuleType
from unittest.mock import patch
import uuid

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.reference import COMMIT, REFERENCE, copy_reference
from contracts.support.native_contract import offline


UID = "100000001"
COOKIE = "account_id=999;fixture=example"


def declarations():
    from gsuid_core.utils.api.mys import (
        MysApi, account_request, api, base_request, bbs_request, models, request, tools, topup_request,
    )
    from gsuid_core.utils.api.mys_api import mys_api
    from gsuid_core.utils.database import _legacy_mihoyo_models as legacy, base_models, models as db

    assert isinstance(mys_api, topup_request.TopupMysApi)
    assert bbs_request.BBSMysApi.__bases__ == (topup_request.TopupMysApi,)
    assert topup_request.TopupMysApi.__bases__ == (account_request.AccountMysApi,)
    for module, source, names in (
        (db, base_models, "BaseModel BaseIDModel BaseBotIDModel with_session with_read_session"),
        (legacy, base_models, "Bind Push User Cache BaseIDModel with_session"),
        (base_request, tools, "random_hex mys_version get_ds_token generate_os_ds get_web_ds_token"),
        (account_request, tools, "random_hex mys_version random_text generate_os_ds get_web_ds_token generate_passport_ds"),
        (bbs_request, tools, "get_web_ds_token"),
        (request, tools, "generate_os_ds"),
        (topup_request, tools, "gen_payment_sign"),
        (topup_request, models, "MysGoods MysOrder MysOrderCheck"),
        (topup_request, api, "CHECK_ORDER FETCH_GOODS CREATE_ORDER"),
        (bbs_request, topup_request, "TopupMysApi"),
    ):
        for name in names.split():
            assert getattr(module, name) is getattr(source, name), (module.__name__, name)
    signatures = {}
    for obj, names in (
        (MysApi, "get_fetchgoods check_order topup post_draw generate_fake_fp generate_fp _exchange_token_cn"),
        (tools, "generate_os_ds generate_passport_ds HMCASHA256 gen_payment_sign"),
    ):
        for name in names.split():
            signatures[name] = [
                [p.name, p.kind.name, repr(p.default)]
                for p in inspect.signature(getattr(obj, name)).parameters.values()
            ]
    return signatures


def plugin_aliases(*, loader):
    from gsuid_core import message_models, pool, server, supervisor
    from gsuid_core.utils.api import utils
    from gsuid_core.utils.api.mys import base_request, pass_request
    from gsuid_core.utils.cookie_manager import add_ck, qrlogin

    assert message_models.T.__bound__ is message_models.Button
    context = base_request.ssl_context
    assert isinstance(context, ssl.SSLContext) and context is not pass_request.ssl_context
    assert all(c.check_hostname and c.verify_mode == ssl.CERT_REQUIRED
               for c in (context, pass_request.ssl_context))
    result = {
        "vars": [v.__name__ for v in (pool.P, pool.T, server.F, utils.T, message_models.T)],
        "qr": {name: list(inspect.signature(getattr(qrlogin, name)).parameters)
               for name in ("refresh", "qrcode_login", "get_qrcode_base64")},
        "image": sha256((add_ck.pic_path / "ck_fg.png").read_bytes()).hexdigest(),
    }
    # A separately loaded meta-plugin owns these public names. No external
    # service or login is started when checking the native precedence rule.
    api = ModuleType("core_mihoyo.api")
    api.refresh, api.qrcode_login = object(), object()
    with patch.dict(sys.modules, {api.__name__: api}):
        assert qrlogin.refresh is api.refresh and qrlogin.qrcode_login is api.qrcode_login
    assert qrlogin.refresh is not api.refresh
    state = supervisor.Supervisor(["fixture"], {"PATH": ""}, ["plan"])
    result["signal"] = [state.stopping, state.command, state.sync_command, state.env]
    state.handle_signal(signal.SIGINT, None)
    result["signal"].append(state.stopping)
    assert state.stopping and state.child is None
    if loader:
        from port_errors import Unsupported

        for attempt in (state.run, lambda: supervisor.run_supervisor([])):
            try:
                attempt()
            except Unsupported:
                continue
            raise AssertionError("nested supervision accepted")
    return result


def local_helpers():
    from gsuid_core.utils.api.mys import base_request, tools

    sample = {
        "headers": [{"CoOkie": "account_id=1; stoken_v2=example; LToken=test"}],
        "Token": "example", "mobile": "test", "nested": [{"email": "fixture"}],
        "empty": {"token": ""}, "number": {"ticket": 1},
    }
    redacted = base_request._redact_debug_value(sample)
    assert sample["Token"] == "example" and redacted["Token"] == "***"
    assert redacted["headers"][0]["CoOkie"] == "account_id=1; stoken_v2=***; LToken=***"
    return dict(redacted=redacted, digest=tools.HMCASHA256("插件示例", "only-a-test"))


async def calls():
    from gsuid_core.utils.api.mys import MysApi, api, topup_request
    from gsuid_core.utils.database.models import GsUser

    events = []

    class Local(MysApi):
        # Only replace the external services. GsUser lookup, region selection,
        # public argument binding, response decoding and error mapping stay live.
        async def get_hk4e_token(self, uid):
            assert uid == UID
            return "example-badge"

        async def _mys_request(self, url, method, header=None, params=None, data=None, game_name=None):
            assert game_name == "gs"
            if url == api.FETCH_GOODS.get():
                assert header is None
                name = "goods"
            elif url == api.CHECK_ORDER.get():
                assert header == {**self._HEADER, "Cookie": COOKIE}
                name = "check"
            elif url == api.RECEIVE.get():
                assert header == {"Cookie": COOKIE + ";example-badge"}
                name = "draw"
            else:
                raise AssertionError("unexpected request")
            events.append([name, method, params, data])
            return self.response

    client = Local()
    missing = [await client.topup(uid=UID, goods={}), await client.check_order(order={}, uid=UID),
               await client.post_draw(uid=UID, role_id=42)]
    assert missing == [-51] * 3 and not events
    await GsUser.full_insert_data(user_id="reader", bot_id="fixture", uid=UID, region="cn_gf01", cookie=COOKIE)
    assert await client.get_ck(UID, "OWNER", "gs") == COOKIE
    observed = []
    for client.response in ({"data": {"goods_list": ["example"]}}, -12):
        observed.append(await client.get_fetchgoods())
        observed.append(await client.check_order(order={"order_no": "fixture"}, uid=UID))
    for client.response in ({"data": "example"}, -512009, -44):
        observed.append(await client.post_draw(uid=UID, role_id=42))
    assert observed[-1] == -999 and observed[-2]["retcode"] == -512009

    class StopBeforeSigning(Exception):
        pass

    def stop(order):
        assert uuid.UUID(order["device"]).version == 4
        events.append(["unsigned", {**order, "device": "<uuid>"}])
        raise StopBeforeSigning

    goods = dict(goods_id="sample", goods_name="样例", price="100", tier_id="example")
    with patch.object(topup_request, "gen_payment_sign", stop):
        for units, opts in (("0", {}), ("3", {"method": "weixin"}), ("bad", {})):
            try:
                await client.topup(uid=UID, goods=dict(goods, goods_unit=units), **opts)
            except StopBeforeSigning:
                assert units != "bad"
            except ValueError:
                assert units == "bad"
            else:
                raise AssertionError("unexpected order processing")
    assert events[-1][1]["goods_title"] == "样例×3" and events[-2][1]["goods_title"] == "样例"
    return dict(missing=missing, observed=observed, events=events)


async def exercise(worker):
    sys.addaudithook(offline)
    root = Path.cwd()
    sys.path.insert(0, str(worker or root))
    async with AsyncExitStack() as stack:
        if worker:
            from plugin_runtime import PluginRuntime
            from sayu_compat import install
            from plugin_bindings import binding_scope
            from service_settings import management_scope

            data = root / "private"
            install("fixture", "", data, source_root=root)
            runtime = PluginRuntime(data)
            runtime.install(root, "fixture")
            stack.push_async_callback(runtime.stop)
            with management_scope(writable=True):
                async with runtime.orm.startup():
                    await runtime.orm.migrate()
            stack.enter_context(binding_scope("reader", "fixture", True, writable=True, account_records=True))
        else:
            from gsuid_core.utils.database import base_models as db

            await db.init_database()
            stack.push_async_callback(db.engine.dispose)
            from gsuid_core.utils._mihoyo_compat import ensure_legacy_mihoyo_tables
            from gsuid_core.utils.database.startup import create_core_tables

            await create_core_tables()
            await ensure_legacy_mihoyo_tables()
        return dict(signatures=declarations(), helpers=local_helpers(),
                    aliases=plugin_aliases(loader=worker is not None), **await calls())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", type=Path, default=REFERENCE)
    parser.add_argument("--worker", type=Path, required=True)
    parser.add_argument("--worker-sha256", required=True)
    parser.add_argument("--loader-python", type=Path, default=Path(sys.executable))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--side", choices=("native", "loader"), help=argparse.SUPPRESS)
    args = parser.parse_args()
    worker = args.worker.resolve()
    digest = sha256(worker.read_bytes()).hexdigest()
    if digest != args.worker_sha256:
        parser.error("worker hash mismatch")
    if args.side:
        report = asyncio.run(exercise(worker if args.side == "loader" else None))
    else:
        report = dict(reference=COMMIT, worker_sha256=digest)
        with tempfile.TemporaryDirectory() as parent:
            for side, executable in (("native", sys.executable), ("loader", args.loader_python.resolve())):
                root = Path(parent) / side
                root.mkdir()
                if side == "native":
                    report.update(copy_reference(args.reference.resolve(), root))
                output = root / "report.json"
                subprocess.run([
                    executable, "-IB", "-X", "utf8", str(Path(__file__).resolve()), "--side", side,
                    "--worker", str(worker), "--worker-sha256", digest, "--output", str(output),
                ], cwd=root, check=True, timeout=120)
                report[side] = json.loads(output.read_bytes())
        for key, expected in report["native"].items():
            assert report["loader"][key] == expected, key
        assert report["native"] == report["loader"]
    args.output.write_text(json.dumps(report, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
