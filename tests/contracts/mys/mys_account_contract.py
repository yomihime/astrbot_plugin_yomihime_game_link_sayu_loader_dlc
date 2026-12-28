"""Compare private record queries against a temporary native database and fake HTTP."""

import argparse
import asyncio
from dataclasses import replace
import hashlib
from http.client import parse_headers
from io import BytesIO
import json
import logging
from pathlib import Path
import random
import sys
import tempfile
import time
import uuid
from unittest.mock import patch

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.reference import COMMIT as REFERENCE_COMMIT, REFERENCE, copy_reference
from contracts.support.native_contract import offline


UID = "100000001"
OTHER = "100000002"
COOKIE = "fixture-session"
DEVICE = "fixture-device"
FP = "fixture-fp"
SR_UID = "700000001"


def local_helpers(api):
    # Compare outputs and random state with the same private RNG state.
    # No generated strings or identifiers are written to evidence.
    before = random.getstate()
    try:
        random.seed(17)
        cases = []
        for method, defaults in (
            (api.generate_random_fp, [()]), (api.generate_seed, []),
            (api.generate_ID, [()]), (api.generate_model_name, [()]),
        ):
            lengths = [] if method.__name__ == "generate_model_name" else [
                (0,), (1,), (29,), (-1,), (None,), ("4",),
            ]
            for args in defaults + lengths:
                try:
                    cases.append((method.__name__, method(*args)))
                except TypeError as exc:
                    cases.append((method.__name__, type(exc), str(exc)))
        cases.append(random.getstate())
        for role in ("", "a", *"123456789", "10" + "0" * 8, "17" + "0" * 8):
            for game in ("gs", "sr", "zzz", "unknown", None):
                for lookup in (api.get_server_id, api.check_os):
                    try:
                        cases.append(lookup(role, game))
                    except (IndexError, ValueError) as exc:
                        cases.append(type(exc))
        first = api.get_device_id()
        start = int(time.time() * 1000)
        second, stamp = api.get_seed()
        assert start <= int(stamp) <= int(time.time() * 1000)
        assert type(stamp) is str and first != second
        assert all(str(uuid.UUID(v)) == v and uuid.UUID(v).version == 4 for v in (first, second))

        class Extension(type(api)):
            def get_device_id(self):
                return "local-id"

            def generate_ID(self, length=64):
                return length

        extension = Extension()
        cases.extend((extension.get_seed()[0], extension.generate_model_name()))
        return cases
    finally:
        random.setstate(before)


async def plugin_role_reads(api_type, role, *, cookie, stoken, fp, device):
    calls = []

    class PluginApi(api_type):
        async def get_uid(self, uid, game_name=None):
            await asyncio.sleep(0)
            calls.append(("uid", uid, game_name))
            if uid == "reject":
                raise LookupError("unresolved plugin role")
            return role

        def get_server_id(self, uid, game_name=None):
            calls.append(("region", uid, game_name))
            return super().get_server_id(uid, game_name)

    api = PluginApi()
    outcomes = {}
    for name, method, extra, expected in (
        ("owner", api.get_ck, ("OWNER",), cookie),
        ("random", api.get_ck, ("RANDOM",), cookie),
        ("other_mode", api.get_ck, ("custom",), cookie),
        ("unset_mode", api.get_ck, (None,), cookie),
        ("session", api.get_stoken, (), stoken),
        ("fp", api.get_user_fp, (), fp),
        ("device", api.get_user_device_id, (), device),
    ):
        calls.clear()
        assert await method("alias", *extra, game_name="gs") == expected, name
        assert calls == [("uid", "alias", "gs")] + ([("region", role, "gs")] if name == "random" else [])
        outcomes[name] = [call[0] for call in calls]
        calls.clear()
        try:
            await method("reject", *extra, game_name="gs")
        except LookupError as exc:
            assert str(exc) == "unresolved plugin role"
        else:
            raise AssertionError(f"{name} lost the plugin resolver error")
        assert calls == [("uid", "reject", "gs")]
    return outcomes


class Capture:
    def __init__(self):
        self.calls = []
        self.prepared = []
        self.payload = {}

    def record(self, method, url, headers, params):
        headers = {k.lower(): v for k, v in headers.items()}
        redacted = dict(headers)
        for key, marker in (
            ("cookie", "owner test cookie"),
            ("ds", "signature present"),
            ("x-rpc-device_id", "fixture device ID"),
            ("x-rpc-device_fp", "fixture device FP"),
        ):
            if key in redacted:
                redacted[key] = f"<{marker}>"
        self.prepared.append(redacted)
        self.calls.append(
            {
                "method": method,
                "url": str(url),
                "query": dict(params),
                "owner_cookie": headers.get("cookie") == COOKIE,
                "device_id": headers.get("x-rpc-device_id") == DEVICE,
                "device_fp": headers.get("x-rpc-device_fp") == FP,
                "signed": bool(headers.get("ds")),
            }
        )

    def native_transport(self):
        from aiohttp import TCPConnector
        from yarl import URL

        capture = self

        async def connect(connector, request, traces, timeout):
            loop = asyncio.get_running_loop()
            protocol = connector._factory()

            class Wire(asyncio.Transport):
                closed = False

                def is_closing(self):
                    return self.closed

                def close(self):
                    if not self.closed:
                        self.closed = True
                        loop.call_soon(protocol.connection_lost, None)

                abort = close

                def write(self, data):
                    buffer.extend(data)
                    if b"\r\n\r\n" not in buffer:
                        return
                    head, _, body = buffer.partition(b"\r\n\r\n")
                    if body:
                        raise AssertionError("unexpected body in record GET")
                    lines = BytesIO(head + b"\r\n\r\n")
                    method, target, _ = lines.readline().decode("ascii").split()
                    url = request.url.origin().join(URL(target, encoded=True))
                    capture.record(
                        method, url.with_query(None), parse_headers(lines), url.query
                    )
                    payload = json.dumps(capture.payload).encode()
                    reply = (
                        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\nContent-Length: "
                        + str(len(payload)).encode()
                        + b"\r\n\r\n"
                        + payload
                    )
                    loop.call_soon(protocol.data_received, reply)
                    buffer.clear()

            buffer = bytearray()
            protocol.connection_made(Wire())
            return protocol

        return patch.object(TCPConnector, "_create_connection", connect)

    def worker_http(self, req):
        from httpx2 import Response

        self.record(
            req.method, req.url.copy_with(query=None), req.headers, req.url.params
        )
        return Response(
            200,
            content=json.dumps(self.payload),
            headers={"Content-Type": "application/json"},
        )


async def exercise(api, endpoint, capture):
    result = []
    actions = [
        ("missing_owner", lambda: api.endpoint_request(endpoint, OTHER)),
        ("daily_data", lambda: api.get_daily_data(UID)),
        ("index", lambda: api.get_info(UID)),
        ("index_cached", lambda: api.get_info(UID)),
        ("index_explicit_cookie", lambda: api.get_info(UID, ck=COOKIE)),
        ("gcg", lambda: api.get_gcg_info(UID)),
        ("deck", lambda: api.get_gcg_deck(UID)),
        ("abyss_previous", lambda: api.get_spiral_abyss_info(UID, "2")),
        ("abyss_cached", lambda: api.get_spiral_abyss_info(UID, "2")),
        ("abyss_error_code", lambda: api.get_spiral_abyss_info(UID, "1")),
        ("abyss_cached_error", lambda: api.get_spiral_abyss_info(UID, "1")),
        ("error_code", lambda: api.get_daily_data(UID)),
        ("missing_data", lambda: api.get_daily_data(UID)),
        (
            "by_endpoint",
            lambda: api.endpoint_request(
                endpoint, UID, params={"role_id": UID, "sample": True}, ds_mode="none"
            ),
        ),
        (
            "by_region",
            lambda: api.simple_mys_req_by_region(
                endpoint, False, params={"role_id": UID}, cookie=COOKIE
            ),
        ),
        (
            "invalid_query",
            lambda: api.simple_mys_req_by_region(endpoint, False, params=None),
        ),
        (
            "invalid_header",
            lambda: api.simple_mys_req_by_region(endpoint, True, header=None),
        ),
        (
            "by_uid",
            lambda: api._mys_req_get(endpoint, False, {"uid": UID}),
        ),
    ]
    for label, action in actions:
        start = len(capture.calls)
        capture.payload = {"retcode": 0, "data": {"example": label}}
        if label in ("error_code", "abyss_error_code"):
            capture.payload = {"code": -42}
        elif label == "missing_data":
            capture.payload = {"retcode": 0}
        try:
            outcome = {"value": await action()}
        except Exception as exc:
            outcome = {"error": type(exc).__name__, "message": str(exc)}
        result.append({"case": label, **outcome, "requests": capture.calls[start:]})
    return result


async def overseas_record(api, endpoint_cls, capture):
    endpoint = endpoint_cls(
        cn="https://api-takumi-record.mihoyo.com/game_record/app/hkrpg/api/note",
        os="https://bbs-api-os.hoyolab.com/game_record/hkrpg/api/note",
        name="STAR_RAIL_NOTE",
    )
    capture.payload = {"retcode": 0, "data": {"current_stamina": 160}}
    start = len(capture.calls)
    value = await api.simple_mys_req(endpoint, SR_UID, game_name="sr")
    return {"case": "starrail_os", "value": value, "requests": capture.calls[start:]}


async def response_shapes(api, endpoint, capture):
    observations = []
    for payload in (
        ["notice"],
        "unavailable",
        None,
        {"retcode": None, "code": -42},
        {"code": ""},
        {"retcode": 0, "code": -42},
    ):
        capture.payload = payload
        before = len(capture.calls)
        try:
            value = await api.endpoint_request(
                endpoint, UID, params={"role_id": UID}, ds_mode="none"
            )
            outcome = {"value": value}
        except (TypeError, KeyError) as exc:
            outcome = {"error": type(exc).__name__, "message": str(exc)}
        observations.append({**outcome, "requests": len(capture.calls) - before})
    return observations


async def main_async(work, worker):
    sys.addaudithook(offline)
    from gsuid_core.utils.database import base_models as db

    await db.init_database()
    from gsuid_core.utils._mihoyo_compat import ensure_legacy_mihoyo_tables
    from gsuid_core.utils.database.startup import ensure_core_database_tables
    from gsuid_core.utils.database.models import GsUser
    from gsuid_core.utils.api.mys_api import _MysApi
    from gsuid_core.utils.api.mys import api as native_endpoints
    from gsuid_core.utils.api.mys.api import ApiEndpoint, DAILY_NOTE

    await ensure_core_database_tables()
    await ensure_legacy_mihoyo_tables()
    async with db.async_maker() as session:
        session.add(
            GsUser(
                user_id="actor",
                bot_id="adapter",
                uid=UID,
                cookie=COOKIE,
                stoken="fixture-role-session",
                fp=FP,
                device_id=DEVICE,
                region="cn_gf01",
                sr_uid=SR_UID,
                sr_region="prod_official_euro",
            )
        )
        await session.commit()
    native_capture = Capture()

    with native_capture.native_transport():
        native_api = _MysApi()
        helpers = local_helpers(native_api)
        native_reads = await plugin_role_reads(
            _MysApi, UID, cookie=COOKIE, stoken="fixture-role-session", fp=FP, device=DEVICE
        )
        native = await exercise(native_api, DAILY_NOTE, native_capture)
        native.append(await overseas_record(native_api, ApiEndpoint, native_capture))
        native_shapes = await response_shapes(native_api, DAILY_NOTE, native_capture)
    await db.engine.dispose()

    sys.path.insert(0, str(worker))
    import plugin_mys as mys
    import httpx2
    from plugin_bindings import binding_scope

    for name, url in mys.PUBLIC_BBS_READ_ROUTES.items():
        assert url == getattr(native_endpoints, name).get().partition("?")[0]

    session = mys.Account(
        UID,
        COOKIE,
        lambda *args: {"DS": "test-authorization"},
        stoken="fixture-role-session",
        device_id=DEVICE,
        fp=FP,
    )
    loader_capture = Capture()
    client = httpx2.AsyncClient
    with (
        binding_scope("actor", "adapter", True, writable=True),
        mys.account_scope("gs", session),
        patch.object(
            httpx2,
            "AsyncClient",
            lambda **kw: client(
                transport=httpx2.MockTransport(loader_capture.worker_http), **kw
            ),
        ),
    ):
        api = mys.MysApi()
        assert local_helpers(api) == helpers
        reads = await plugin_role_reads(
            type(api), UID, cookie=COOKIE, stoken=session.stoken, fp=FP, device=DEVICE
        )
        assert reads == native_reads
        result = await exercise(api, mys.ENDPOINTS["DAILY_NOTE"], loader_capture)
        with mys.account_scope("sr", replace(session, uid=SR_UID)):
            result.append(await overseas_record(api, mys.ApiEndpoint, loader_capture))
        for original, actual in zip(native, result, strict=True):
            if original != actual:
                raise ValueError((original, actual))
        expected = [
            -51,
            {"example": "daily_data"},
            {"example": "index"},
            {"example": "index"},
            {"example": "index_explicit_cookie"},
            {"example": "gcg"},
            {"example": "deck"},
            {"example": "abyss_previous"},
            {"example": "abyss_previous"},
            -42,
            -42,
            -42,
            "KeyError",
            {"retcode": 0, "data": {"example": "by_endpoint"}},
            {"retcode": 0, "data": {"example": "by_region"}},
            "AttributeError",
            "TypeError",
            {"retcode": 0, "data": {"example": "by_uid"}},
            {"retcode": 0, "data": {"current_stamina": 160}},
        ]
        if [r.get("value", r.get("error")) for r in result] != expected:
            raise ValueError(result)
        trace = len(loader_capture.calls)
        with binding_scope("other", "adapter", True):
            if await api.get_info(UID) != -51:
                raise AssertionError("credential crossed owner boundary")
        if len(loader_capture.calls) != trace:
            raise AssertionError("denied request reached HTTP")
        headers = []
        for case in native:
            for _ in case["requests"]:
                index = len(headers)
                original = native_capture.prepared[index]
                actual = loader_capture.prepared[index]
                headers.append(
                    {
                        "case": case["case"],
                        "native": original,
                        "loader": actual,
                        "unequal_header_names": sorted(
                            key
                            for key in original.keys() | actual.keys()
                            if original.get(key) != actual.get(key)
                        ),
                        "signature": "native generated; loader synthetic issuer, digest unverified"
                        if "ds" in original
                        else "unsigned; no issuer called",
                    }
                )
        loader_capture.payload = {"retcode": 1034}
        challenge = await api.get_daily_data(UID)
        if challenge != 1034 or len(loader_capture.calls) != trace + 1:
            raise AssertionError(
                "an account challenge must terminate after the first HTTP reply"
            )
        shapes = await response_shapes(api, mys.ENDPOINTS["DAILY_NOTE"], loader_capture)
        # With the reference's default logging configuration, logging a JSON
        # null fails before the membership test.
        assert native_shapes[2] == {
            "error": "KeyError",
            "message": "'event'",
            "requests": 1,
        }
        assert shapes == native_shapes
        assert [r.get("value", r.get("error")) for r in shapes] == [
            ["notice"],
            "unavailable",
            "KeyError",
            None,
            "",
            {"retcode": 0, "code": -42},
        ]
        assert all(r["requests"] == 1 for r in shapes)
    return result, headers, {"native": native_shapes, "loader": shapes}, reads


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--reference", type=Path, default=REFERENCE
    )
    parser.add_argument("--worker", type=Path, default=Path(__file__).resolve().parents[3] / "worker")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="mys-reference-") as tmp:
        work = Path(tmp)
        copy_reference(args.reference, work)
        sys.path.insert(0, str(work))
        try:
            result, headers, shapes, reads = asyncio.run(
                main_async(work, args.worker.resolve())
            )
        finally:
            # The native core installs a Windows file logger in the temporary tree.
            logging.shutdown()
            sys.excepthook = sys.__excepthook__
    if args.output:
        args.output.write_text(
            json.dumps(
                {
                    "reference": REFERENCE_COMMIT,
                    "worker_sha256": hashlib.sha256(
                        (args.worker if args.worker.is_file() else args.worker / "plugin_mys.py").read_bytes()
                    ).hexdigest(),
                    "role_lookup": reads,
                    "local_helpers": {"random_state": True, "uuid_and_time": True,
                                      "subclass_dispatch": True, "server_and_region": True},
                    "cases": result,
                    "response_shapes": shapes,
                    "headers": headers,
                    "scope": {
                        "native_boundary": "aiohttp built and serialized the request. An in-memory asyncio.Transport recorded its actual wire request line and headers and supplied an HTTP/1.1 JSON reply to the original aiohttp response parser.",
                        "loader_boundary": "httpx2 MockTransport received a prepared request; no live endpoint contacted",
                        "identity": "native read the synthetic cookie, device ID and device FP from a temporary database; loader read identical test values from an active owner lease",
                        "signature": "native generated its digest from the fixture; the signed loader cases used an explicitly synthetic issuer. No digest equality or online authorization was tested",
                        "unsigned": "ds_mode=none and _mys_req_get use the normal loader path without an issuer. Standard transport and upstream app headers may differ (listed per request)",
                        "returns": "matched the reported responses, missing-data exception, ordinary numeric errors and number of requests for the simulated inputs",
                        "differences": "cross-owner credential fallback is denied and a challenge stops on its first reply. See mys_read_error_contract.py for confirmed connection and response failures.",
                    },
                    "loader_only": {
                        "second_actor": {"value": -51, "http_calls": 0},
                        "challenge": {"value": 1034, "http_calls": 1},
                    },
                },
                indent=2,
            ),
            "utf8",
        )
    print(
        f"Matched {len(result)} native account query cases and denied a second actor."
    )


if __name__ == "__main__":
    main()
