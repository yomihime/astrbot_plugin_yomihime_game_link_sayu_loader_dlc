"""Run identical, offline record-GET failures through the original and packaged Bot."""

import argparse
import asyncio
from contextlib import ExitStack
import errno
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_local import worker_archive  # noqa: E402
from mys_account_contract import COOKIE, UID  # noqa: E402
from native_contract import ROOT, REFERENCE_COMMIT, copy_reference, offline  # noqa: E402


BAD = b"private-upstream-body-not-for-chat"
OK = b'{"retcode":0,"data":{"ok":true}}'
ACCOUNT_REPLIES = {
    "invalid": BAD,
    "blank": b" \t ",
    "ok": OK,
    "expired": b'{"retcode":-100,"message":"fixture session expired"}',
    "code_only": b'{"code":10102,"data":null}',
    "retcode_first": b'{"retcode":-100,"code":0}',
    "zero_first": b'{"retcode":0,"code":-100,"data":{"uid":"fixture"}}',
    "bare_data": b'{"data":{"uid":"fixture"}}',
    "string_code": b'{"code":"-100"}',
}
CONNECT = "[mys_request] 请求连接错误..."
INVALID = "[mys_request] 请求错误, 请联系Bot主人检查控制台! 错误信息: Expecting value: line 1 column 1 (char 0)"


class Exchange:
    def reset(self, faults):
        self.faults = list(faults)
        self.order = []
        self.requests = []

    def record(self, path, query, headers):
        self.requests.append(
            {
                "path": path,
                "query": list(query.items()),
                "owner_cookie": headers.get("Cookie") == COOKIE,
                "device": headers.get("x-rpc-device_id"),
                "fp": headers.get("x-rpc-device_fp"),
                "signed": "DS" in headers,
            }
        )

    def attempt(self):
        action = self.faults.pop(0)
        self.order.append("GET")
        return action

    def native_transport(self):
        from aiohttp import ClientConnectorError, TCPConnector

        async def open_connection(connector, req, traces, timeout):
            action = self.attempt()
            assert req.method == "GET" and req.headers["Cookie"] == COOKIE
            self.record(req.url.path, req.url.query, req.headers)
            if action == "refused":
                raise ClientConnectorError(req.connection_key, ConnectionRefusedError())
            payload = ACCOUNT_REPLIES[action]
            reply = (
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\nContent-Length: "
                + str(len(payload)).encode()
                + b"\r\n\r\n"
                + payload
            )
            loop = asyncio.get_running_loop()
            proto = connector._factory()

            class Wire(asyncio.Transport):
                closed = False

                def is_closing(self):
                    return self.closed

                def write(self, data):
                    if b"\r\n\r\n" in data:
                        loop.call_soon(proto.data_received, reply)

                def close(self):
                    if not self.closed:
                        self.closed = True
                        loop.call_soon(proto.connection_lost, None)

                abort = close

            proto.connection_made(Wire())
            return proto

        return patch.object(TCPConnector, "_create_connection", open_connection)

    def loader_transport(self):
        import httpx2

        class BrokenBody(httpx2.AsyncByteStream):
            async def __aiter__(self):
                yield b"{"
                raise httpx2.ReadError(COOKIE)

        async def reply(req):
            action = self.attempt()
            assert req.method == "GET" and req.headers["Cookie"] == COOKIE
            self.record(req.url.path, req.url.params, req.headers)
            if action == "rotate_while_reading":
                from gsuid_core.utils.database.models import GsUser

                await GsUser.update_data_by_uid_without_bot_id(
                    UID, "gs", cookie="fixture-replacement"
                )
                action = "ok"
            if action == "refused":
                raise httpx2.ConnectError(COOKIE) from ConnectionRefusedError()
            if action == "connect_unknown":
                raise httpx2.ConnectError(COOKIE)
            if action == "permission":
                raise PermissionError(COOKIE)
            if action == "wrapped_permission":
                raise httpx2.ConnectError(COOKIE) from PermissionError(
                    errno.EACCES, COOKIE
                )
            if action == "timeout":
                raise httpx2.ConnectTimeout(COOKIE)
            if action == "cancel":
                raise asyncio.CancelledError()
            if action == "partial":
                return httpx2.Response(200, stream=BrokenBody())
            if action == "large":
                return httpx2.Response(200, content=b"a" * (8 * 1024 * 1024 + 1))
            headers = {"Content-Type": "application/json"}
            if action in ("206", "403", "429"):
                return httpx2.Response(int(action), content=OK, headers=headers)
            if action == "range":
                return httpx2.Response(
                    200,
                    content=OK,
                    headers={
                        **headers,
                        "Content-Range": "bytes 0-10/30",
                    },
                )
            if action == "html":
                return httpx2.Response(
                    200, content=OK, headers={"Content-Type": "text/html"}
                )
            return httpx2.Response(
                200,
                content=ACCOUNT_REPLIES[action],
                headers=headers,
            )

        original = httpx2.AsyncClient
        return patch.object(
            httpx2,
            "AsyncClient",
            lambda **kw: original(transport=httpx2.MockTransport(reply), **kw),
        )

    async def target_send(self, text, kind, target, *args, **kwargs):
        assert (kind, target) == ("direct", "actor")
        self.order.append(text)


async def run(mode, worker):
    sys.addaudithook(offline)
    native = mode == "native"
    exchange = Exchange()
    with ExitStack() as stack:
        if native:
            sys.path.insert(0, str(Path.cwd()))
            from gsuid_core.utils.database import base_models as db

            await db.init_database()
            from gsuid_core.utils.database.startup import ensure_core_database_tables
            from gsuid_core.utils.api.mys.api import DAILY_NOTE
            from gsuid_core.utils.api.mys_api import _MysApi

            await ensure_core_database_tables()
            api, endpoint = _MysApi(), DAILY_NOTE
            stack.enter_context(exchange.native_transport())
        else:
            sys.path.insert(0, str(worker))
            import plugin_mys as mys
            from plugin_bindings import binding_scope
            from plugin_runtime import PluginRuntime
            from sayu_compat import install
            from service_settings import management_scope

            data = Path.cwd() / "private"
            install("probe", "", data, source_root=Path.cwd())
            runtime = PluginRuntime(data)
            runtime.install(Path.cwd(), "probe")
            with management_scope(writable=True):
                async with runtime.orm.startup():
                    await runtime.orm.migrate()
            stack.enter_context(
                binding_scope("actor", "adapter", True, account_records=True)
            )
            stack.enter_context(exchange.loader_transport())
            api, endpoint = mys.MysApi(), mys.ENDPOINTS["DAILY_NOTE"]
        from gsuid_core.bot import Bot
        from gsuid_core.models import Event
        from gsuid_core.utils.database.models import GsUser

        await GsUser.insert_data(
            user_id="actor",
            bot_id="adapter",
            mys_id="700000077",
            uid=UID,
            region="cn_gf01",
            cookie=COOKIE,
            device_id="fixture",
            fp="fixture",
        )

        async def read():
            return await api.endpoint_request(
                endpoint, UID, params={"role_id": UID}, ds_mode="none"
            )

        async def plugin_callback(bot, ev):
            return await read()

        class Outbox(list):
            def extend(self, frame):
                for part in frame:
                    self.append(part)

            def append(self, part):
                super().append(part)
                exchange.order.append(part["text"])

        event = Event(user_id="actor", bot_id="adapter", user_type="direct")
        target = Bot(exchange if native else None, event)
        if not native:
            target.messages = Outbox()
        shared = {}
        for name, params, header in (
            ("implicit_by_uid", {"uid": UID}, None),
            ("explicit_by_role", {"role_id": UID}, {"Cookie": COOKIE}),
        ):
            exchange.reset(["ok"])
            result = await api._mys_req_get(endpoint, False, params, header, "gs")
            assert result == json.loads(OK) and exchange.order == ["GET"]
            assert exchange.requests == [
                {
                    "path": "/game_record/app/genshin/api/dailyNote",
                    "query": list(params.items()),
                    "owner_cookie": True,
                    "device": "fixture",
                    "fp": "fixture",
                    "signed": False,
                }
            ]
            shared[name] = {
                "result": result,
                "order": exchange.order,
                "requests": exchange.requests,
            }
        for name, faults, expected_result, order in (
            (
                "reconnect",
                ["refused", "ok"],
                {"retcode": 0, "data": {"ok": True}},
                ["GET", CONNECT, "GET"],
            ),
            (
                "invalid_then_ok",
                ["invalid", "ok"],
                {"retcode": 0, "data": {"ok": True}},
                ["GET", INVALID, "GET"],
            ),
            ("exhaust", ["refused", "invalid"], -999, ["GET", CONNECT, "GET", INVALID]),
            ("next_invocation", ["ok"], {"retcode": 0, "data": {"ok": True}}, ["GET"]),
            ("expired", ["expired"], -100, ["GET"]),
            ("code_only", ["code_only"], 10102, ["GET"]),
            ("retcode_first", ["retcode_first"], -100, ["GET"]),
            (
                "zero_first",
                ["zero_first"],
                {"retcode": 0, "code": -100, "data": {"uid": "fixture"}},
                ["GET"],
            ),
            ("bare_data", ["bare_data"], {"data": {"uid": "fixture"}}, ["GET"]),
            ("string_code", ["string_code"], "-100", ["GET"]),
        ):
            exchange.reset(faults)
            value = await plugin_callback(target, event)
            assert value == expected_result and exchange.order == order, (
                name,
                value,
                exchange.order,
            )
            shared[name] = {"result": value, "order": exchange.order}
        row = await GsUser.select_data_by_uid(UID, "gs")
        assert row is not None and row.cookie == COOKIE and row.status is None
        shared["account_after_service_errors"] = {
            "cookie_preserved": True,
            "status": None,
        }
        for fault in ("refused", "invalid"):
            exchange.reset([fault])
            try:
                await read()
            except ValueError as exc:
                assert exchange.order == ["GET"] and "Bot" in str(exc)
                shared[f"no_bot_{fault}"] = {"error": str(exc), "order": exchange.order}
            else:
                raise AssertionError("missing Bot was silently accepted")
        # With default logging a missing event raises before result inspection.
        exchange.reset(["blank"])
        try:
            await plugin_callback(target, event)
        except KeyError as exc:
            assert exchange.order == ["GET"] and exc.args == ("event",)
            shared["blank"] = {"error": str(exc), "order": exchange.order}
        else:
            raise AssertionError("unexpected success for whitespace-only JSON")
        denied = {}
        if native:
            await db.engine.dispose()
        else:
            for fault in (
                "403",
                "429",
                "206",
                "range",
                "html",
                "permission",
                "wrapped_permission",
                "connect_unknown",
                "timeout",
                "cancel",
                "partial",
                "large",
            ):
                exchange.reset([fault])
                try:
                    await plugin_callback(target, event)
                except (Exception, asyncio.CancelledError) as exc:
                    assert (
                        exchange.order == ["GET"]
                        and COOKIE not in str(exc)
                        and "https://" not in str(exc)
                    )
                    denied[fault] = type(exc).__name__
                else:
                    raise AssertionError("unconfirmed response treated as success")
            exchange.reset([])
            with binding_scope("other", "adapter", True, account_records=True):
                assert (
                    await plugin_callback(target, event) == -51 and not exchange.order
                )
            denied["other_actor"] = "zero HTTP"
            for name, is_os, params, header in (
                ("wrong_region", True, {"uid": UID}, None),
                ("wrong_cookie", False, {"uid": UID}, {"Cookie": "foreign"}),
                ("no_lookup_for_role_only", False, {"role_id": UID}, None),
                ("unknown_role", False, {"uid": "100000099"}, None),
                ("invalid_role", False, {"uid": "fixture-actor"}, None),
            ):
                exchange.reset([])
                assert (
                    await api._mys_req_get(endpoint, is_os, params, header, "gs") == -51
                )
                assert not exchange.order
                denied[name] = "zero HTTP"
            for role in ("fixture-actor", None):
                assert (
                    await api.simple_mys_req_by_region(
                        endpoint, False, {"role_id": role}, cookie=COOKIE
                    )
                    == -51
                )
                with binding_scope("actor", "adapter", True):
                    assert await api._mys_req_get(endpoint, False, {"uid": role}) == -51
            assert not exchange.order
            denied["invalid_region_input"] = "zero HTTP"
            exchange.reset(["rotate_while_reading"])
            assert (
                await api._mys_req_get(endpoint, False, {"uid": UID}, game_name="gs")
                == -51
            )
            assert exchange.order == ["GET"]
            row = await GsUser.select_data_by_uid(UID, "gs")
            assert row.cookie == "fixture-replacement"
            denied["rotated_before_delivery"] = "one GET; reply withheld"
        return {"common": shared, "guards": denied}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--child", choices=("loader", "native"))
    parser.add_argument("--worker", type=Path)
    args = parser.parse_args()
    if args.child:
        report = asyncio.run(run(args.child, args.worker))
    else:
        with tempfile.TemporaryDirectory(prefix="mys-read-") as temp:
            work = Path(temp)
            checked = copy_reference(ROOT / ".sayu-local/reference", work / "native")
            (work / "loader").mkdir()
            worker = args.worker.resolve() if args.worker else work / "worker.pyz"
            if args.worker is None:
                worker.write_bytes(
                    worker_archive(
                        json.loads((ROOT / "profiles/lock.json").read_bytes())[
                            "genshin"
                        ]
                    )
                )
            report = {
                "reference": REFERENCE_COMMIT,
                "verified": checked,
                "worker_sha256": hashlib.sha256(worker.read_bytes()).hexdigest(),
            }
            for mode in ("native", "loader"):
                output = work / f"{mode}.json"
                subprocess.run(
                    [
                        sys.executable,
                        "-IB",
                        "-X",
                        "utf8",
                        __file__,
                        "--child",
                        mode,
                        "--worker",
                        str(worker),
                        "--output",
                        str(output),
                    ],
                    cwd=work / mode,
                    check=True,
                    timeout=60,
                )
                report[mode] = json.loads(output.read_bytes())
            assert report["native"]["common"] == report["loader"]["common"]
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), "utf8")


if __name__ == "__main__":
    main()
