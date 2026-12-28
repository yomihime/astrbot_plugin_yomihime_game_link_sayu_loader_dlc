"""Compare pinned public readers through native HTTPX and the packaged SDK bridge.

Run once per profile, with its package SHA and a Core checkout. Extract the
readers from the pinned source and run them with fixture logging and type
annotations. Compare their HTTPX requests against the packaged bridge and the
Core source service using in-process IPC and a controlled HTTP transport.
The separate catalog_delivery_contract exercises original callbacks over TLS.
"""

import __future__
import argparse
import ast
import datetime
import functools
import asyncio
from dataclasses import replace
from functools import wraps
import hashlib
import importlib
import inspect
import json
import logging
from pathlib import Path
import secrets
import sys
import tempfile
import time
from types import SimpleNamespace
import typing
from unittest.mock import patch
from zipfile import ZipFile

import httpx

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.services.minigg_catalog_contract import ResponsePipe, digest  # noqa: E402
from contracts.support.native_contract import offline  # noqa: E402

WAVES = {
    "get_tower_appear_rate_data": (
        "wutheringwaves_query/draw_tower_appear_rate.py",
        "GET_TOWER_APPEAR_RATE",
    ),
    "get_slash_appear_rate_data": (
        "wutheringwaves_query/draw_slash_appear_rate.py",
        "GET_SLASH_APPEAR_RATE",
    ),
    "get_pool_data": ("wutheringwaves_up/pool.py", "GET_POOL_LIST"),
    "get_char_hold_rate_data": (
        "wutheringwaves_query/draw_char_hold_rate.py",
        "GET_HOLD_RATE_URL",
    ),
    "get_matrix_appear_rate_data": (
        "wutheringwaves_query/draw_matrix_appear_rate.py",
        "GET_MATRIX_APPEAR_RATE",
    ),
}
GENSHIN = ("get_abyss_rank", "get_return_list")
BODY = b'{"code":200,"data":[{"sample":42}]}'
NONCE = secrets.token_hex(16)


def definitions(snapshot, suffix, names, namespace):
    matches = [p for p in snapshot.namelist() if p.endswith("/" + suffix)]
    (filename,) = matches
    tree = ast.parse(snapshot.read(filename), filename)
    for node in tree.body[:]:
        declared = (
            [x.id for x in node.targets if isinstance(x, ast.Name)]
            if isinstance(node, ast.Assign)
            else [getattr(node, "name", None)]
        )
        if not set(declared).intersection(names):
            tree.body.remove(node)
    exec(
        compile(tree, filename, "exec", flags=__future__.annotations.compiler_flag),
        namespace,
    )


ANN_BODY = b'{"retcode":0,"data":{"list":[{"type_id":1,"list":[{"ann_id":44},{"ann_id":422}]}]}}'


async def run_readers(snapshot, profile, *, announcement_methods=()):
    # Extract the exact method, native URL declaration and cache decorator;
    # refreshing this namespace isolates each status from the previous cache.
    logger = logging.getLogger("fixture.public-stats")
    logger.disabled = True
    ns = dict(
        vars(typing),
        logger=logger,
        httpx=httpx,
        AsyncClient=httpx.AsyncClient,
        json=json,
        asyncio=asyncio,
        inspect=inspect,
        time=time,
        wraps=wraps,
        TeyvatAbyssRank=dict,
        TeyvatReturnList=dict,
    )
    if profile == "genshin":
        definitions(
            snapshot,
            "utils/api/teyvat/api.py",
            {"LELAER_API", "AbyssRank_API", "ReturnList_API"},
            ns,
        )
        definitions(snapshot, "utils/api/teyvat/request.py", {"_TeyvatAPI"}, ns)
        api = ns["_TeyvatAPI"]()
        rows = {method: await getattr(api, method)() for method in GENSHIN}
        if announcement_methods:
            ns.update(datetime=datetime, functools=functools)
            definitions(
                snapshot,
                "genshinuid_ann/util.py",
                {"_Dict", "_CacheData", "cache", "cache_request_json", "black_ids"},
                ns,
            )
            definitions(
                snapshot,
                "genshinuid_ann/main.py",
                {"api_url", "api_params", "ann_list_url", "ann_content_url", "ann"},
                ns,
            )
            for method in announcement_methods:
                try:
                    rows[method] = await getattr(ns["ann"](), "get_" + method)()
                except json.JSONDecodeError as exc:
                    rows[method] = type(exc).__name__
        return rows
    definitions(snapshot, "utils/util.py", {"timed_async_cache"}, ns)
    rows = {}
    for method, (file, constant) in WAVES.items():
        definitions(snapshot, "utils/api/wwapi.py", {"MAIN_URL", constant}, ns)
        definitions(snapshot, file, {method}, ns)
        rows[method] = await ns[method]()
    return rows


def application_headers(headers):
    headers = httpx.Headers(headers)
    assert not any(
        k in headers for k in ("authorization", "cookie", "proxy-authorization")
    )
    return {
        key: value
        for key, value in headers.items()
        if key == "content-type"
        or key == "user-agent"
        and not value.startswith("python-httpx/")
    }


async def check(args, temp):
    sys.addaudithook(offline)
    assert digest(args.package) == args.sha256
    with ZipFile(args.package) as z:
        files = json.loads(z.read("release.json"))["files"]
        assert all(
            hashlib.sha256(z.read(row["path"])).hexdigest() == row["sha256"]
            for row in files
        )
        for name in z.namelist():
            if name.startswith("packages/") and name.endswith(".py"):
                z.extract(name, temp)
        raw = z.read("packages/sayu_loader/yomihime.manifest.json")
        binding = ast.literal_eval(
            z.read("packages/sayu_loader/sayu/runtime.py").decode().split("=", 1)[1]
        )[args.profile]
    worker, snapshot = Path(binding[1]), Path(binding[3])
    lock = json.loads((Path(__file__).resolve().parents[3] / "profiles/lock.json").read_bytes())[args.profile]
    assert digest(worker) == binding[2]
    assert digest(snapshot) == binding[4] == lock["snapshot_sha256"]
    sys.path[:0] = [str(worker), str(temp / "packages"), str(args.core.parent)]

    def core(name):
        return importlib.import_module(args.core.name + "." + name)

    sdk = core("yomihime_game_link_sdk")
    sys.modules["sayu_loader._api_v2"] = sdk
    proto = core("extensions.hot_update_protocol")
    manifest = core("extensions.disk_manifest").parse_manifest(
        proto.b05_manifest_bytes(proto.parse_package_manifest(raw, host_install=True))
    )
    from anonymous_http import read_scope
    from anonymous_sources import DATASETS
    import game_profile
    from port_errors import Unsupported
    from resource_httpx import static_httpx
    from sayu_loader.sayu.anonymous_http import AnonymousReads

    route = lock["module_id"]
    assert game_profile.MODULE_ROUTE == route and game_profile.PUBLIC_RESOURCES_ONLY
    targets = {key: spec for key, spec in DATASETS.items() if spec.route == route}
    module = next(m for m in manifest.modules if m.module_id == route)
    for spec in targets.values():
        decl = next(s for s in module.sources if s.source_id == spec.source)
        assert (
            decl.host == spec.host
            and not decl.authorization_only
            and not decl.credential_ref
        )
        assert decl.max_redirects == 0 and all(
            spec.source not in c.required_sources for c in module.capabilities
        )
    with_ann = "announcement_list" in targets
    announcement_methods = [
        method for key, method in (
            ("announcement_list", "ann_list"),
            ("announcement_content", "ann_content"),
        ) if key in targets
    ]
    owner = manifest.global_module_id(route)
    ctx = sdk.InvocationView(
        "fixture",
        sdk.InvocationOrigin.COMMAND,
        "actor",
        "conversation",
        owner,
        1,
        1,
        capability_id="query",
    )
    original = httpx.AsyncClient
    native_wire, sdk_wire, comparisons = [], [], []
    active = True
    payload = BODY
    response_headers = {}

    def check_active():
        if not active:
            raise sdk.AccessDenied()

    async def check_authority():
        check_active()

    def native_origin(request):
        native_wire.append(
            (
                request.method,
                request.url.host,
                request.url.path,
                tuple(request.url.params.multi_items()),
                application_headers(request.headers),
            )
        )
        assert not request.content
        return httpx.Response(
            status,
            content=ANN_BODY
            if with_ann and request.url.host == targets["announcement_list"].host
            else BODY,
        )

    async def sdk_origin(request):
        sdk_wire.append(
            (
                request.method,
                request.host,
                request.path,
                request.query,
                application_headers(request.headers),
            )
        )
        assert (
            request.body is None
            and request.credential_ref is None
            and request.module_id == owner
        )
        body = (
            ANN_BODY
            if with_ann and request.host == targets["announcement_list"].host
            else payload
        )
        return sdk.HttpResponse(status, response_headers, body)

    def bound(declarations):
        service = core("infrastructure.http").SourceHttpService(
            declarations, sdk_origin, module_id=owner
        )
        return core("services.module_services")._BoundHttp(
            service, check_active, check_authority, read_only=True
        )

    with ZipFile(snapshot) as source:
        for status in (200, 503):
            native_wire.clear()
            sdk_wire.clear()
            with patch.object(
                httpx,
                "AsyncClient",
                lambda **kw: original(
                    transport=httpx.MockTransport(native_origin), **kw
                ),
            ):
                native = await run_readers(source, args.profile, announcement_methods=announcement_methods)
            current = ctx if status == 200 else replace(ctx, capability_id="direct")
            host = AnonymousReads(route, NONCE, bound(module.sources), current)
            pipe = ResponsePipe(host)
            with (
                patch.object(sys, "stdin", pipe),
                read_scope(NONCE, pipe.write),
                static_httpx(game_profile, SimpleNamespace()),
            ):
                actual = await run_readers(source, args.profile, announcement_methods=announcement_methods)
            assert len(native_wire) == len(sdk_wire) == len(targets) == len(pipe.frames)
            assert native_wire == sdk_wire
            stats_native, stats_actual = native.copy(), actual.copy()
            if with_ann:
                ann_native = stats_native.pop("ann_list")
                ann_actual = stats_actual.pop("ann_list")
                assert ann_native == [{"type_id": 1, "list": [{"ann_id": 44}]}]
                assert ann_actual == (
                    ann_native if status == 200 else "JSONDecodeError"
                )
                if "ann_content" in announcement_methods:
                    content = stats_native.pop("ann_content")
                    assert content == json.loads(ANN_BODY)["data"]["list"]
                    assert stats_actual.pop("ann_content") == (content if status == 200 else "JSONDecodeError")
            if status == 503 and args.profile == "genshin":
                assert all(r == -500 for r in stats_actual.values()) and all(
                    r == json.loads(BODY) for r in stats_native.values()
                )
            else:
                assert actual == native
                if status == 200:
                    expected = json.loads(BODY)
                    assert all(
                        r
                        == (expected if args.profile == "genshin" else expected["data"])
                        for r in stats_actual.values()
                    )
            comparisons.append(
                dict(status=status, native=native, packaged=actual, wire=list(sdk_wire))
            )

    first = next(iter(targets))
    frame = dict(
        get=targets[first].source,
        selector=first,
        invocation=NONCE,
        seq=1,
        timeout_ms=4000,
    )
    before = len(sdk_wire)
    foreign_selector = next(
        key for key, spec in DATASETS.items() if spec.route != route
    )
    try:
        await AnonymousReads(route, NONCE, bound(module.sources), ctx).reply(
            {**frame, "selector": foreign_selector}
        )
    except ValueError:
        pass
    else:
        raise AssertionError("foreign endpoint was accepted by this route")
    for other in (
        replace(ctx, capability_id="account"),
        replace(ctx, parent_id="parent"),
        replace(ctx, origin=sdk.InvocationOrigin.SCHEDULER),
        replace(ctx, module_id="sayu_loader/another"),
    ):
        answer = await AnonymousReads(route, NONCE, bound(module.sources), other).reply(
            frame
        )
        assert "error" in answer and "body" not in answer
    absent = await AnonymousReads(route, NONCE, bound(()), ctx).reply(frame)
    assert absent["error"] == "source_not_declared"
    active = False
    expired = await AnonymousReads(route, NONCE, bound(module.sources), ctx).reply(
        frame
    )
    assert expired["error"] == "request_rejected"
    assert len(sdk_wire) == before
    if with_ann:
        key = "announcement_list"
        ann_frame = dict(frame, get=targets[key].source, selector=key)
        expired_ann = await AnonymousReads(
            route, NONCE, bound(module.sources), ctx
        ).reply(ann_frame)
        assert expired_ann["error"] == "request_rejected"
        active = True
        missing_ann = await AnonymousReads(route, NONCE, bound(()), ctx).reply(
            ann_frame
        )
        assert missing_ann["error"] == "source_not_declared"
        assert len(sdk_wire) == before
    active = True
    host = AnonymousReads(route, NONCE, bound(module.sources), ctx)
    pipe = ResponsePipe(host)
    with (
        patch.object(sys, "stdin", pipe),
        read_scope(NONCE, pipe.write),
        static_httpx(game_profile, SimpleNamespace()),
    ):
        async with httpx.AsyncClient() as client:
            spec = targets[first]
            for args_, fields in (
                (("GET", spec.url + "#extra"), {}),
                (("POST", spec.url), {}),
                (("GET", spec.url), {"headers": {"Cookie": "fixture=unused"}}),
                (("GET", spec.url), {"params": {"unlisted": "1"}}),
            ):
                try:
                    headers = {**dict(spec.headers), **fields.pop("headers", {})}
                    await client.request(*args_, headers=headers, **fields)
                except Unsupported:
                    pass
                else:
                    raise AssertionError("unknown dataset call accepted")
            if with_ann:
                url = targets["announcement_list"].url
                for changed in (
                    url.replace("uid=114514", "uid=42"),
                    url.replace("getAnnList", "consumeRemind"),
                    *([] if "announcement_content" in targets else [url.replace("getAnnList", "getAnnContent")]),
                    url.replace("cn_gf01", "cn_qd01"),
                ):
                    try:
                        await client.get(changed)
                    except Unsupported:
                        pass
                    else:
                        raise AssertionError("unlisted announcement variant accepted")
            assert not pipe.frames and len(sdk_wire) == before
            status = 200
            response = await client.get(spec.url, headers=dict(spec.headers))
            assert response.status_code == 200 and response.content == BODY
            assert len(sdk_wire) == before + 1 and len(pipe.frames) == 1
            status = 404
            missing = await client.get(spec.url, headers=dict(spec.headers))
            assert missing.status_code == 404 and missing.content == b""
            status, response_headers = 302, {"Location": "/also-published"}
            try:
                await client.get(
                    spec.url, headers=dict(spec.headers), follow_redirects=True
                )
            except httpx.RequestError:
                pass
            else:
                raise AssertionError("redirect admitted")
            status, response_headers, payload = 200, {}, b"z" * (1024 * 1024 + 1)
            try:
                await client.get(spec.url, headers=dict(spec.headers))
            except httpx.RequestError:
                pass
            else:
                raise AssertionError("oversized body admitted")
            # Each source call reached the peer once, including errors.
            assert len(sdk_wire) == before + 4 and len(pipe.frames) == 4
            try:
                await host.reply(pipe.frames[0])
            except ValueError:
                pass
            else:
                raise AssertionError("old request sequence accepted")
    return dict(
        profile=args.profile,
        package=args.sha256,
        worker=binding[2],
        snapshot=binding[4],
        cases=comparisons,
        source_missing=absent["error"],
        authority_expired=expired["error"],
        denied_scope_count=4,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--core", type=Path, required=True)
    parser.add_argument("--profile", choices=("genshin", "waves"), required=True)
    parser.add_argument("--package", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--work-root", type=Path, help="Parent for disposable extracted package files"
    )
    args = parser.parse_args()
    args.core = args.core.resolve()
    with tempfile.TemporaryDirectory(dir=args.work_root) as temp:
        report = asyncio.run(check(args, Path(temp)))
    args.output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8"
    )


if __name__ == "__main__":
    main()
