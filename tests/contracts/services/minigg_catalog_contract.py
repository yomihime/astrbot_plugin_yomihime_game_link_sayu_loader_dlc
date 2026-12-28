"""Compare pinned native MiniGG HTTP shapes with a sealed catalog IPC round trip.

Use the reference interpreter for its library dependencies. HTTP replies are synthetic:
this comparison checks both API surfaces, not availability of the publisher.
"""

import argparse
import ast
import asyncio
import hashlib
import importlib
import json
from pathlib import Path
from queue import Queue
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.support.native_contract import copy_reference, offline


CASES = (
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


def payload(query):
    return {"name": dict(query)["query"], "costs": {"fixture": 3}, "level": 8}


async def exercise(api, cache):
    results = []
    for method, args in CASES:
        options = (
            {"cache_path": cache / method}
            if method
            in {
                "get_weapon_info",
                "get_character_info",
                "get_character_costs",
                "get_talent_info",
            }
            else {}
        )
        results.append(await getattr(api, method)(*args, **options))
    return results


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


async def check(work, package, core):
    sys.addaudithook(offline)
    from httpx2 import AsyncClient, MockTransport, Response
    from gsuid_core.utils.api.minigg import request as native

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
        oracle = await exercise(native, work / "native-cache")

    with ZipFile(package) as archive:
        runtime = ast.literal_eval(
            archive.read("packages/sayu_loader/sayu/runtime.py")
            .decode()
            .split("=", 1)[1]
        )
        path, expected = runtime["genshin"][1:3]
        worker = Path(path)
        assert digest(worker) == expected
        for info in archive.infolist():
            if info.filename.startswith("packages/") and info.filename.endswith(".py"):
                archive.extract(info, work)
        manifest = json.loads(
            archive.read("packages/sayu_loader/yomihime.manifest.json")
        )
        module = next(m for m in manifest["modules"] if m["module_id"] == "sayugs")
        source = next(s for s in module["sources"] if s["source_id"] == "sayu_minigg")
        assert source["host"] == "info.minigg.cn" and source["max_redirects"] == 0
        assert all(
            "sayu_minigg" not in c.get("required_sources", ())
            for c in module["capabilities"]
        )
        with ZipFile(worker) as sealed:
            assert sealed.read("catalog_index.py") == archive.read(
                "packages/sayu_loader/sayu/catalog_index.py"
            )
    sys.path[:0] = [str(worker), str(work / "packages"), str(core.parent)]
    sdk = importlib.import_module(core.name + ".yomihime_game_link_sdk")
    sys.modules["sayu_loader._api_v2"] = sdk
    from sayu_loader.sayu.anonymous_http import AnonymousReads
    from anonymous_http import CatalogSourceError, read_scope
    from plugin_minigg import MiniGG
    from port_errors import Unsupported
    from catalog_sources import HOST, SOURCE
    from catalog_index import NAMES

    class Destination:
        error_status = None

        async def fetch(self, request):
            assert (
                request.source_id == SOURCE
                and request.body is None
                and not request.headers
            )
            if self.error_status:
                raise sdk.SourceHttpError(
                    "upstream_error", status_code=self.error_status
                )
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
        actual = await exercise(port, work / "worker-cache")
        assert actual == oracle and native_calls == host_calls
        counter = len(pipe.frames)
        for method, args in (
            ("get_weapon_stats", ("non-catalog-name", 20)),
            ("get_constellation_info", ("迪奥娜", None)),
            ("get_others_info", ("not-published", "天空之刃")),
            ("get_map_data", ("天空之刃", "1")),
        ):
            try:
                await getattr(port, method)(*args)
            except Unsupported:
                pass
            else:
                raise AssertionError(f"undeclared query accepted by {method}")
        assert len(pipe.frames) == counter
        for status in (404, 429, 502):
            dest.error_status = status
            try:
                await port.get_weapon_stats("天空之刃", 1)
            except CatalogSourceError as exc:
                assert (exc.code, exc.status_code) == ("upstream_error", status)
            else:
                raise AssertionError("provider error appeared successful")
    try:
        await port.get_weapon_stats("天空之刃", 1)
    except Unsupported:
        pass
    else:
        raise AssertionError("expired catalog scope reused")
    try:
        await host.reply(pipe.frames[-1])
    except ValueError:
        pass
    else:
        raise AssertionError("stale frame accepted")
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
        try:
            await new_host.reply(frame)
        except ValueError:
            pass
        else:
            raise AssertionError("invalid public descriptor accepted")
    assert all(
        "天空之刃" not in str(frame) and "迪奥娜" not in str(frame)
        for frame in pipe.frames
    )
    return {
        "worker_sha256": expected,
        "matched_calls": len(native_calls),
        "routes": sorted({c[2] for c in host_calls}),
        "provider_error_status": [404, 429, 502],
        "name_counts": {key: len(value) for key, value in NAMES.items()},
    }


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--package", type=Path, required=True)
    cli.add_argument("--sha256", required=True)
    cli.add_argument("--core", type=Path, required=True)
    cli.add_argument("--reference", type=Path, required=True)
    cli.add_argument("--work-root", type=Path, required=True)
    cli.add_argument("--output", type=Path)
    args = cli.parse_args()
    assert digest(args.package) == args.sha256
    with TemporaryDirectory(dir=args.work_root) as directory:
        work = Path(directory).resolve()
        copy_reference(args.reference.resolve(), work)
        sys.path.insert(0, str(work))
        result = asyncio.run(check(work, args.package.resolve(), args.core.resolve()))
    result["package_sha256"] = args.sha256
    text = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output:
        args.output.write_text(text + "\n", "utf8")
    print(text)


if __name__ == "__main__":
    main()
