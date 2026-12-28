"""Offline index, nested download, update and failure probes for the public mirror port."""

import argparse
import asyncio
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
if not __package__:
    sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "scripts")]

from contracts.support.reference import COMMIT, REFERENCE, copy_reference  # noqa: E402
from contracts.support.native_contract import offline  # noqa: E402


def index(entries):
    rows = [
        '<html>\n<head><title>Index of /</title></head>\n<body>\n<h1>Index of /</h1><hr><pre><a href="../">../</a>\n'
    ]
    for name, size in entries:
        rows.append(
            f'<a href="{name}">{name}</a>  21-Nov-2026 17:28                   {size}\n'
        )
    return ("".join(rows) + "</pre><hr></body>\n</html>").encode()


async def observe(mode, worker):
    import httpx
    import httpx2

    work = Path.cwd()
    sys.addaudithook(offline)
    base = "https://mirror.example.test"
    plugin = "DatabaseFixture"
    prefix = f"/{plugin}/assets/"
    calls = []
    files = {"item.json": b'{"test":1}', "sub/entry.json": b"[1,2]"}
    missing = False

    def sender(request):
        path = request.url.path.removeprefix(prefix)
        calls.append(path)
        if phase == "connection_failed":
            raise httpx2.ConnectError("fixture disconnected", request=request)
        if phase == "index_missing":
            return httpx2.Response(404)
        if phase == "mapped_missing" and path == "sub/":
            return httpx2.Response(404)
        if phase == "non_index":
            return httpx2.Response(
                200, content=b"<html>missing directory listing</html>"
            )
        if phase == "json":
            return httpx2.Response(200, content=content_json)
        if path == "":
            content = index([("item.json", len(files["item.json"])), ("sub/", "-")])
        elif path == "sub/":
            content = index([("entry.json", len(files["sub/entry.json"]))])
        elif missing:
            return httpx2.Response(404)
        else:
            content = files[path]
        return httpx2.Response(200, content=content)

    transport = httpx2.MockTransport(sender)
    if mode == "native":
        sys.path.insert(0, str(work))

        class Client(httpx2.AsyncClient):
            def __init__(self, *a, **kw):
                super().__init__(*a, transport=transport, **kw)

        httpx2.AsyncClient = Client
    else:
        sys.path.insert(0, str(worker))
        import game_profile
        from plugin_downloads import install_downloads
        from sayu_compat import package

        assert game_profile.PACKAGE == plugin
        game_profile.PUBLIC_BULK_MIRRORS = (base,)
        game_profile.STATIC_RESOURCE_DIRECTORIES = ("assets",)
        package("gsuid_core")
        package("gsuid_core.utils")
        port = install_downloads(package, work, transport=transport)
    from gsuid_core.utils.download_resource.download_core import (
        download_all_file, download_atag_file, parse_autoindex_names,
    )
    from gsuid_core.utils.download_resource.download_file import get_data_from_url
    cache = work / "private"
    report = {}

    def digest():
        return {
            f.relative_to(cache).as_posix(): hashlib.sha256(f.read_bytes()).hexdigest()
            for f in cache.rglob("*")
            if f.is_file()
        }

    for phase in (
        "first",
        "same_size",
        "changed",
        "missing",
        "connection_failed",
        "index_missing",
        "non_index",
    ):
        calls.clear()
        if phase == "same_size":
            files["item.json"] = b'{"test":2}'
        if phase == "changed":
            files["sub/entry.json"] = b"[1,2,3]"
        if phase == "missing":
            missing = True
            files["item.json"] = b'{"test":123}'
        error = None
        try:
            assert (
                await download_all_file(plugin, {"assets": cache}, URL=base) is None
            )
        except Exception as exc:
            error = type(exc).__name__
        report[phase] = {"calls": sorted(calls), "files": digest(), "error": error}
    if mode == "loader":
        evidence = port.mirror.diagnostics()
        assert evidence["counts"]["downloaded"] == 3
        assert {e["reason"] for e in evidence["failures"]} == {
            "http_error",
            "unreachable",
            "no_index",
        }
        assert all(len(e["item_sha256"]) == 64 for e in evidence["failures"])

    # The single-index form can be called directly with the parent mapping.
    # Its client remains caller-owned. The worker uses its own approved reader.
    def forbidden(request):
        raise AssertionError("used caller-supplied transport")

    options = {} if mode == "native" else {"transport": httpx2.MockTransport(forbidden)}
    missing = False
    cache = work / "single"
    async with httpx2.AsyncClient(**options) as client:
        for phase, endpoint in (
            ("single_child", "assets/sub/"),
            ("single_root", "assets"),
            ("single_hit", "assets/sub/"),
        ):
            calls.clear()
            assert (
                await download_atag_file(
                    PLUGIN_RES=f"{base}/{plugin}",
                    endpoint=endpoint,
                    EPATH_MAP={"assets": cache, "unrelated": work / "unused"},
                    client=client,
                    TAG="[test]",
                    plugin_name=plugin,
                )
                is None
            )
            assert not client.is_closed and not (work / "unused").exists()
            report[phase] = dict(calls=sorted(calls), files=digest(), error=None)
        assert calls == ["sub/"] and len(digest()) == 2

    # Exercise the older HTTPX client accepted by native download_atag_file.
    # Run the worker with its public static client and a bounded in-memory wire.
    def wire_response(request):
        assert request.method == "GET" and "authorization" not in request.headers
        result = sender(request)
        return httpx.Response(result.status_code, content=result.content)

    with ExitStack() as stack:
        wire = httpx.MockTransport(wire_response)
        if mode == "loader":
            import resource_broker
            from resource_httpx import static_httpx

            reader_client = stack.enter_context(
                httpx.Client(transport=wire, trust_env=False)
            )

            def read(url, limit):
                _, ceiling = resource_broker.allowed(url, game_profile)
                reply = reader_client.get(url)
                assert len(reply.content) <= min(limit, ceiling)
                return reply.status_code, [], reply.content

            reader = SimpleNamespace(budget=None, read=read)
            stack.enter_context(patch.object(port, "transport", None))
            stack.enter_context(patch.object(resource_broker, "CLIENT", reader))
            stack.enter_context(static_httpx(game_profile, reader))
            client = httpx.AsyncClient()
        else:
            client = httpx.AsyncClient(transport=wire, trust_env=False)
        async with client:
            cache = work / "mapped"
            mapping = {"assets": cache / "root", "assets/sub/": cache / "other"}
            for phase in (
                "mapped_missing",
                "mapped_resume",
                "mapped_hit",
                "mapped_bulk",
                "mapped_zero",
            ):
                if phase == "mapped_bulk":
                    cache = work / "batch"
                    mapping = {"assets": cache / "root", "assets/sub/": cache / "other"}
                if phase == "mapped_zero":
                    (cache / "other/entry.json").write_bytes(b"")
                calls.clear()
                if phase in ("mapped_bulk", "mapped_zero"):
                    await download_all_file(plugin, mapping, URL=base)
                else:
                    await download_atag_file(
                        f"{base}/{plugin}", "assets", mapping, client, "", plugin
                    )
                assert not client.is_closed and (cache / "other").is_dir()
                assert not (cache / "root/sub").exists()
                report[phase] = dict(calls=sorted(calls), files=digest(), error=None)
        assert report["mapped_resume"]["calls"] == ["", "sub/", "sub/entry.json"]
        assert report["mapped_hit"]["calls"] == ["", "sub/"]
        assert report["mapped_bulk"]["calls"] == [
            "",
            "item.json",
            "sub/",
            "sub/",
            "sub/entry.json",
        ]
        assert report["mapped_zero"]["calls"] == ["", "sub/", "sub/", "sub/entry.json"]
        assert report["mapped_zero"]["files"] == report["mapped_hit"]["files"]
    phase = "json"
    names = parse_autoindex_names(
        index(
            [
                ("child/", "-"),
                ("path/foo%20bar.json?key=1", 1),
                ("a.json#fragment", 2),
                ("%2e%2e", 4),
                ("a.json", 2),
            ]
        )
    )
    assert names == ["foo bar.json", "a.json", "a.json"]
    assert parse_autoindex_names(b"<a href='ignore'>skip</a>") == []
    target = work / "resources" / plugin / "catalog.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    url = base + prefix + "catalog.json"
    calls.clear()
    content_json = '{"name":"初始"}'.encode()
    assert await get_data_from_url(url, target) == {"name": "初始"}
    content_json = b"[1,2]"
    assert await get_data_from_url(url, target) == {"name": "初始"}
    assert await get_data_from_url(url, target, 3600) == {"name": "初始"}
    assert await get_data_from_url(url, target, 0) == [1, 2]
    content_json = b"{malformed"
    try:
        await get_data_from_url(url, target, -1)
    except json.JSONDecodeError:
        assert await get_data_from_url(url, target) == [1, 2]
    else:
        raise AssertionError("invalid refresh accepted")
    assert calls == ["catalog.json"] * 3
    report[phase] = dict(names=names, calls=calls, cache=target.read_text("utf8"), error=None)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("loader", "native"))
    parser.add_argument(
        "--reference", type=Path, default=REFERENCE
    )
    parser.add_argument("--worker", type=Path, required=True)
    parser.add_argument("--loader-python", type=Path, default=Path(sys.executable))
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if hashlib.sha256(args.worker.read_bytes()).hexdigest() != args.sha256:
        parser.error("worker hash mismatch")
    if args.mode:
        report = asyncio.run(observe(args.mode, args.worker.resolve()))
    else:
        report = {"reference": COMMIT, "worker_sha256": args.sha256}
        with tempfile.TemporaryDirectory(prefix="sayu-resources-") as temp:
            for mode in ("native", "loader"):
                work = Path(temp) / mode
                work.mkdir()
                if mode == "native":
                    report.update(copy_reference(args.reference, work))
                output = work / "observed.json"
                subprocess.run(
                    [
                        sys.executable if mode == "native" else str(args.loader_python.resolve()),
                        "-IB",
                        "-X",
                        "utf8",
                        __file__,
                        "--mode",
                        mode,
                        "--worker",
                        str(args.worker.resolve()),
                        "--sha256",
                        args.sha256,
                        "--output",
                        str(output),
                    ],
                    cwd=work,
                    check=True,
                    timeout=60,
                )
                report[mode] = json.loads(output.read_bytes())
        reference = report["native"]
        candidate = report["loader"]
        for phase in reference:
            assert (
                reference[phase] == candidate[phase]
                and candidate[phase]["error"] is None
            ), phase
        assert reference["first"]["calls"] == [
            "",
            "item.json",
            "sub/",
            "sub/entry.json",
        ]
        assert reference["same_size"]["calls"] == ["", "sub/"]
        assert reference["changed"]["calls"] == ["", "sub/", "sub/entry.json"]
        assert (
            reference["missing"]["files"]
            == candidate["missing"]["files"]
            == reference["changed"]["files"]
        )
        for phase in ("connection_failed", "index_missing", "non_index"):
            assert (
                reference[phase]["calls"] == [""] and reference[phase]["error"] is None
            )
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")


if __name__ == "__main__":
    main()
