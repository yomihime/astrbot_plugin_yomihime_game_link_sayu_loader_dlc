"""Compare the pinned public readers with frozen SDK / worker catalog requests.

All publisher responses are synthetic. MiniGG needs the catalog-enabled Genshin
worker. Hakush checks all three packaged routes against one native observation.
"""

import asyncio
import hashlib
import importlib
import json
import sys
import tempfile
from contextlib import nullcontext
from pathlib import Path
from queue import Queue
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

from contracts.cli import observe_child
from contracts.support.native_contract import REFERENCE_COMMIT, copy_reference, offline
from contracts.support.runtime_fixture import worker_bindings
from contracts.support.worker_cases import raises

ROUTES = {"starrail": "sayusr", "genshin": "sayugs", "waves": "sayuww"}
HAKUSH_CASES = (
    ("get_hakush_char_list", (), b'{"10000002":{"name":"sample"}}'),
    ("get_hakush_weapon_list", (), b'{"11101":{"rank":1}}'),
    ("get_hakush_char_data", (10000002,), b'{"Name":"sample","Info":{"VA":{}}}'),
    ("get_hakush_weapon_data", ("11101",), b'{"Materials":{"20":{"Cost":1}}}'),
    ("get_hakush_char_data", ("10000002",), b"[]"),
    ("get_hakush_weapon_data", (11101,), b"null"),
    ("get_hakush_char_list", (), b"{"),
)
MINIGG_CASES = (
    ("get_weapon_info", ("天空之刃",)),
    ("get_weapon_costs", ("天空之刃",)),
    ("get_weapon_stats", ("天空之刃", 90)),
    ("get_character_info", ("迪奥娜",)),
    ("get_character_costs", ("迪奥娜",)),
    ("get_character_stats", ("迪奥娜", 70)),
    ("get_talent_info", ("迪奥娜",)),
    ("get_constellation_info", ("迪奥娜", 3)),
    ("get_others_info", ("artifacts", "翠绿之影")),
    ("get_others_info", ("enemies", "火史莱姆")),
)


def digest(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


class ResponsePipe:
    def __init__(self, host):
        self.host = host
        self.buffer = self
        self.frames = []
        self.inbox = Queue()

    def write(self, frame):
        self.frames.append(frame)
        asyncio.create_task(self.reply(frame))

    async def reply(self, frame):
        response = await self.host.reply(frame)
        self.inbox.put(json.dumps(response).encode() + b"\n")

    def readline(self, limit):
        return self.inbox.get(timeout=4)[:limit]


def catalog(package, core, root, profile, source_id, host):
    with ZipFile(package) as archive:
        path, expected = worker_bindings(archive)[profile][1:3]
        assert digest(Path(path)) == expected
        manifest = json.loads(archive.read("packages/sayu_loader/yomihime.manifest.json"))
        module = next(m for m in manifest["modules"] if m["module_id"] == ROUTES[profile])
        source = next(s for s in module["sources"] if s["source_id"] == source_id)
        assert source["host"] == host and source["max_redirects"] == 0
        assert all(source_id not in c.get("required_sources", ()) for c in module["capabilities"])
        if source_id == "sayu_minigg":
            with ZipFile(path) as sealed:
                assert sealed.read("catalog_index.py") == archive.read(
                    "packages/sayu_loader/sayu/catalog_index.py"
                )
        for info in archive.infolist():
            if info.filename.startswith("packages/") and info.filename.endswith(".py"):
                archive.extract(info, root)
    sys.path[:0] = [path, str(root / "packages"), str(core.parent)]
    sdk = importlib.import_module(core.name + ".yomihime_game_link_sdk")
    sys.modules["sayu_loader._api_v2"] = sdk
    return sdk, path, expected


def arguments(parser, *, all_profiles):
    parser.paths("package", "reference", "core")
    parser.add_argument("--sha256", required=True)
    parser.paths("output", required=all_profiles)
    if all_profiles:
        parser.add_argument("--child", choices=("native", *ROUTES))
    else:
        parser.paths("work-root")
    args = parser.parse_args()
    if digest(args.package) != args.sha256:
        raise ValueError("candidate digest mismatch")
    return args


async def hakush(profile, root, package, core):
    import httpx2

    sys.addaudithook(offline)
    calls = []
    status = 200
    if profile == "native":
        sys.path.insert(0, str(root))
        api = importlib.import_module("gsuid_core.utils.api.hakush.request")

        def publisher(request):
            calls.append([request.method, str(request.url), request.headers["user-agent"]])
            return httpx2.Response(status, content=body)

        def client(**kwargs):
            return httpx2.AsyncClient(transport=httpx2.MockTransport(publisher), **kwargs)

        transport, invocation = patch.object(api, "AsyncClient", client), nullcontext()
    else:
        route = ROUTES[profile]
        sdk, path, _ = catalog(package, core, root, profile, "sayu_hakush", "api.hakush.in")
        from anonymous_http import read_scope
        from sayu_compat import install
        from sayu_loader.sayu.anonymous_http import AnonymousReads

        install("Fixture", "test", root / "private", source_root=root)
        api = importlib.import_module("gsuid_core.utils.api.hakush.request")
        assert str(api.__file__).startswith(path)
        context = SimpleNamespace(
            module_id="sayu_loader/" + route, capability_id="query", origin="command", parent_id=None
        )

        class Publisher:
            async def fetch(self, request):
                assert request.source_id == "sayu_hakush" and not request.query and request.body is None
                url = "https://api.hakush.in" + request.path
                calls.append([request.method, url, request.headers["user-agent"]])
                if status >= 400:
                    raise sdk.SourceHttpError("upstream_error", status_code=status)
                return sdk.HttpResponse(status, {}, body, url)

        nonce = "c" * 32
        reader = AnonymousReads(route, nonce, Publisher(), context)
        pipe = ResponsePipe(reader)
        transport, invocation = patch("sys.stdin", pipe), read_scope(nonce, pipe.write)
    models = importlib.import_module("gsuid_core.utils.api.hakush.models")
    from typing import get_type_hints, is_typeddict

    fields = {}
    for name, model in vars(models).items():
        if is_typeddict(model) and model.__module__ == models.__name__:
            hints = get_type_hints(model)
            instance = model(**dict.fromkeys(hints))
            assert type(instance) is dict and instance == dict.fromkeys(hints)
            fields[name] = {
                "types": {k: str(v) for k, v in hints.items()},
                "required": sorted(model.__required_keys__),
                "optional": sorted(model.__optional_keys__),
            }
    assert len(fields) == 25
    assert models.WeaponData(Name="sample") == {"Name": "sample"}
    results = []
    with transport, invocation:
        for method, args, body in HAKUSH_CASES:
            try:
                results.append(await getattr(api, method)(*args))
            except json.JSONDecodeError as exc:
                results.append({"error": type(exc).__name__, "offset": exc.pos})
        status, body = 404, b'{"error":"fixture unavailable"}'
        try:
            withheld = await api.get_hakush_char_list()
        except json.JSONDecodeError as exc:
            withheld = type(exc).__name__
        assert withheld == (
            {"error": "fixture unavailable"} if profile == "native" else "JSONDecodeError"
        )
        if profile != "native":
            from httpx import RequestError

            with raises(RequestError):
                await api.get_hakush_char_data("99999999")
            denied = AnonymousReads(route, nonce, Publisher(), None)
            response = await denied.reply({**pipe.frames[0], "seq": 1})
            assert response["error"] == "unavailable"
    assert len(calls) == len(HAKUSH_CASES) + 1
    return {"calls": calls, "results": results, "fields": fields, "http_error_body": withheld}


def run_hakush(parser):
    args = arguments(parser, all_profiles=True)
    if args.child:
        result = asyncio.run(hakush(args.child, Path.cwd(), args.package, args.core))
    else:
        result = {"candidate": args.sha256, "reference": REFERENCE_COMMIT, "profiles": {}}
        with tempfile.TemporaryDirectory() as tmp, ZipFile(args.package) as bundle:
            root = Path(tmp)
            bindings = worker_bindings(bundle)
            copy_reference(args.reference.resolve(), root / "native")
            for profile in ("native", *ROUTES):
                cwd = root / profile
                cwd.mkdir(exist_ok=True)
                report = cwd / "report.json"
                exe = sys.executable if profile == "native" else bindings[profile][0]
                result["profiles"][profile] = observe_child(
                    exe,
                    "--package",
                    args.package.resolve(),
                    "--sha256",
                    args.sha256,
                    "--reference",
                    args.reference.resolve(),
                    "--core",
                    args.core.resolve(),
                    "--child",
                    profile,
                    output=report,
                    cwd=cwd,
                    timeout=120,
                )
        result["http_error_body"] = {
            profile: report.pop("http_error_body") for profile, report in result["profiles"].items()
        }
    args.output.write_text(json.dumps(result, indent=2), encoding="utf8")
    if not args.child:
        assert all(report == result["profiles"]["native"] for report in result["profiles"].values())


def payload(query):
    return {"name": dict(query)["query"], "costs": {"fixture": 3}, "level": 8}


async def minigg_queries(api, cache):
    cached = {"get_weapon_info", "get_character_info", "get_character_costs", "get_talent_info"}
    results = []
    for method, args in MINIGG_CASES:
        options = {"cache_path": cache / method} if method in cached else {}
        results.append(await getattr(api, method)(*args, **options))
    return results


async def minigg_catalog(work, package, core):
    sys.addaudithook(offline)
    from gsuid_core.utils.api.minigg import request as native
    from httpx2 import AsyncClient, MockTransport, Response

    native_calls = []

    def origin(request):
        query = tuple(request.url.params.multi_items())
        native_calls.append((request.method, request.url.host, request.url.path, query))
        return Response(200, json=payload(query))

    with patch.object(
        native,
        "AsyncClient",
        lambda **kw: AsyncClient(transport=MockTransport(origin), **kw),
    ):
        oracle = await minigg_queries(native, work / "native-cache")

    sdk, _, expected = catalog(package, core, work, "genshin", "sayu_minigg", "info.minigg.cn")
    from anonymous_http import CatalogSourceError, read_scope
    from catalog_index import NAMES
    from catalog_sources import HOST, SOURCE
    from plugin_minigg import MiniGG
    from port_errors import Unsupported
    from sayu_loader.sayu.anonymous_http import AnonymousReads

    class Destination:
        error_status = None

        async def fetch(self, request):
            assert request.source_id == SOURCE and request.body is None and not request.headers
            if self.error_status:
                raise sdk.SourceHttpError("upstream_error", status_code=self.error_status)
            host_calls.append((request.method, HOST, request.path, request.query))
            return sdk.HttpResponse(
                200,
                {},
                json.dumps(payload(request.query)).encode(),
                f"https://{HOST}{request.path}",
            )

    dest = Destination()
    nonce = "b" * 32
    host_calls = []
    host = AnonymousReads("sayugs", nonce, dest)
    pipe = ResponsePipe(host)
    port = MiniGG(work / "worker-cache", catalog=True)
    with patch.object(sys, "stdin", pipe), read_scope(nonce, pipe.write):
        actual = await minigg_queries(port, work / "worker-cache")
        assert actual == oracle and native_calls == host_calls
        counter = len(pipe.frames)
        for method, args in (
            ("get_weapon_stats", ("non-catalog-name", 20)),
            ("get_constellation_info", ("迪奥娜", None)),
            ("get_others_info", ("not-published", "天空之刃")),
            ("get_map_data", ("天空之刃", "1")),
        ):
            with raises(Unsupported):
                await getattr(port, method)(*args)
        assert len(pipe.frames) == counter
        for status in (404, 429, 502):
            dest.error_status = status
            try:
                await port.get_weapon_stats("天空之刃", 1)
            except CatalogSourceError as exc:
                assert (exc.code, exc.status_code) == ("upstream_error", status)
            else:
                raise AssertionError("provider error appeared successful")
    with raises(Unsupported):
        await port.get_weapon_stats("天空之刃", 1)
    with raises(ValueError):
        await host.reply(pipe.frames[-1])
    # A stale frame, a changed profile and a forged index cannot start a fetch.
    # One valid status-only error already moved the host sequence forward.
    for profile, selector in [
        ("sayugs", ["weapons", len(NAMES["weapons"]), "CN", "plain", None]),
        ("sayugs", ["characters", 0, "CN", "stats", True]),
        ("sayugs", ["talents", 0, "CN", "costs", None]),
        ("sayuww", pipe.frames[0]["selector"]),
    ]:
        new_host = AnonymousReads(profile, nonce, dest)
        frame = {**pipe.frames[0], "selector": selector}
        with raises(ValueError):
            await new_host.reply(frame)
    assert all("天空之刃" not in str(frame) and "迪奥娜" not in str(frame) for frame in pipe.frames)
    return {
        "worker_sha256": expected,
        "matched_calls": len(native_calls),
        "routes": sorted({c[2] for c in host_calls}),
        "provider_error_status": [404, 429, 502],
        "name_counts": {key: len(value) for key, value in NAMES.items()},
    }


def run_minigg_catalog(parser):
    args = arguments(parser, all_profiles=False)
    with tempfile.TemporaryDirectory(dir=args.work_root) as directory:
        work = Path(directory).resolve()
        copy_reference(args.reference.resolve(), work)
        sys.path.insert(0, str(work))
        result = asyncio.run(minigg_catalog(work, args.package.resolve(), args.core.resolve()))
    result["package_sha256"] = args.sha256
    text = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output:
        args.output.write_text(text + "\n", "utf8")
    print(text)
