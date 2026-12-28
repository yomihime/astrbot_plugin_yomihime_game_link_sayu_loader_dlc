"""Compare the pinned public reader with its frozen SDK/worker request path."""

import argparse
import ast
import asyncio
from contextlib import nullcontext
import importlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.services.minigg_catalog_contract import ResponsePipe, digest
from contracts.support.native_contract import REFERENCE_COMMIT, copy_reference, offline


ROUTES = {"starrail": "sayusr", "genshin": "sayugs", "waves": "sayuww"}
CASES = (
    ("get_hakush_char_list", (), b'{"10000002":{"name":"sample"}}'),
    ("get_hakush_weapon_list", (), b'{"11101":{"rank":1}}'),
    ("get_hakush_char_data", (10000002,), b'{"Name":"sample","Info":{"VA":{}}}'),
    ("get_hakush_weapon_data", ("11101",), b'{"Materials":{"20":{"Cost":1}}}'),
    ("get_hakush_char_data", ("10000002",), b'[]'),
    ("get_hakush_weapon_data", (11101,), b'null'),
    ("get_hakush_char_list", (), b'{'),
)


def worker_bindings(archive):
    source = archive.read("packages/sayu_loader/sayu/runtime.py").decode("utf8")
    return ast.literal_eval(source.split("=", 1)[1].strip())


async def exercise(profile, root, package, core):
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
        with ZipFile(package) as archive:
            bindings = worker_bindings(archive)
            path, expected = bindings[profile][1:3]
            assert digest(Path(path)) == expected
            route = ROUTES[profile]
            manifest = json.loads(archive.read("packages/sayu_loader/yomihime.manifest.json"))
            module = next(m for m in manifest["modules"] if m["module_id"] == route)
            source = next(s for s in module["sources"] if s["source_id"] == "sayu_hakush")
            assert source["host"] == "api.hakush.in" and source["max_redirects"] == 0
            assert all(source["source_id"] not in c.get("required_sources", ()) for c in module["capabilities"])
            for name in archive.namelist():
                if name.startswith("packages/") and name.endswith(".py"):
                    archive.extract(name, root)
        sys.path[:0] = [path, str(root / "packages"), str(core.parent)]
        sdk = importlib.import_module(core.name + ".yomihime_game_link_sdk")
        sys.modules["sayu_loader._api_v2"] = sdk
        from sayu_loader.sayu.anonymous_http import AnonymousReads
        from anonymous_http import read_scope
        from sayu_compat import install

        install("Fixture", "test", root / "private", source_root=root)
        api = importlib.import_module("gsuid_core.utils.api.hakush.request")
        assert str(api.__file__).startswith(path)
        context = SimpleNamespace(module_id="sayu_loader/" + route, capability_id="query", origin="command", parent_id=None)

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
            fields[name] = {"types": {k: str(v) for k, v in hints.items()},
                            "required": sorted(model.__required_keys__), "optional": sorted(model.__optional_keys__)}
    assert len(fields) == 25
    assert models.WeaponData(Name="sample") == {"Name": "sample"}
    results = []
    with transport, invocation:
        for method, args, body in CASES:
            try:
                results.append(await getattr(api, method)(*args))
            except json.JSONDecodeError as exc:
                results.append({"error": type(exc).__name__, "offset": exc.pos})
        status, body = 404, b'{"error":"fixture unavailable"}'
        try:
            withheld = await api.get_hakush_char_list()
        except json.JSONDecodeError as exc:
            withheld = type(exc).__name__
        assert withheld == ({"error": "fixture unavailable"} if profile == "native" else "JSONDecodeError")
        if profile != "native":
            from httpx import RequestError
            try:
                await api.get_hakush_char_data("99999999")
            except RequestError:
                pass
            else:
                raise AssertionError("unpublished ID accepted")
            denied = AnonymousReads(route, nonce, Publisher(), None)
            response = await denied.reply({**pipe.frames[0], "seq": 1})
            assert response["error"] == "unavailable"
    assert len(calls) == len(CASES) + 1
    return {"calls": calls, "results": results, "fields": fields, "http_error_body": withheld}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--reference", type=Path, required=True)
    parser.add_argument("--core", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--child", choices=("native", *ROUTES))
    args = parser.parse_args()
    if digest(args.package) != args.sha256:
        raise ValueError("candidate digest mismatch")
    if args.child:
        result = asyncio.run(exercise(args.child, Path.cwd(), args.package, args.core))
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
                subprocess.run([exe, "-IB", "-X", "utf8", str(Path(__file__).resolve()),
                                "--package", str(args.package.resolve()), "--sha256", args.sha256,
                                "--reference", str(args.reference.resolve()), "--core", str(args.core.resolve()),
                                "--child", profile, "--output", str(report)], cwd=cwd, check=True, timeout=120)
                result["profiles"][profile] = json.loads(report.read_bytes())
        result["http_error_body"] = {
            profile: report.pop("http_error_body") for profile, report in result["profiles"].items()
        }
    args.output.write_text(json.dumps(result, indent=2), encoding="utf8")
    if not args.child:
        assert all(report == result["profiles"]["native"] for report in result["profiles"].values())


if __name__ == "__main__":
    main()
