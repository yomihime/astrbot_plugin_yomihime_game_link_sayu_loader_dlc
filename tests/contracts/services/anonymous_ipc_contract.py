"""Exercise a --public-resources-only Waves worker with an offline SDK source.

The broker is fenced and the issuer response is synthetic. The GET must go
through the SDK source and stop working when the invocation is revoked.
"""

import asyncio
from contextlib import contextmanager
from hashlib import sha256
from importlib import import_module
import json
import os
from pathlib import Path
import runpy
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

from contracts.cli import current_command
from contracts.support.runtime_fixture import (
    RevocableAccess, command_scope, offline_broker, reply_pipe, worker_bindings,
)


class OfflineReads:
    def __init__(self, core, root, hits, *, digest=None, worker_hash=None):
        manifest = "packages/sayu_loader/yomihime.manifest.json"
        if root.is_dir():
            data = (root / manifest).read_bytes()
        else:
            if sha256(root.read_bytes()).hexdigest() != digest:
                raise ValueError("frozen host package digest mismatch")
            with ZipFile(root) as z:
                data = z.read(manifest)
                bindings = worker_bindings(z)
                if bindings["waves"][2] != worker_hash:
                    raise ValueError(
                        "worker does not belong to the frozen host package"
                    )
        sys.path[:0] = [str(core.parent), str(root / "packages")]

        def load(path):
            return import_module(core.name + "." + path)

        self.sdk = load("yomihime_game_link_sdk")
        sys.modules["sayu_loader._api_v2"] = self.sdk
        self.bridge = import_module("sayu_loader.sayu.anonymous_http").AnonymousReads
        protocol = load("extensions.hot_update_protocol")
        envelope = protocol.parse_package_manifest(
            data,
            host_install=True,
        )
        manifest = load("extensions.disk_manifest").parse_manifest(
            protocol.b05_manifest_bytes(envelope)
        )
        module = next(m for m in manifest.modules if m.module_id == "sayuww")
        declarations = module.sources
        self.module_id = manifest.global_module_id("sayuww")
        rules = import_module("sayu_loader.sayu.anonymous_sources")
        expected = {key: rule[0] for key, rule in rules.SOURCES["sayuww"].items()}
        expected.update(
            (row.source, row.host) for row in rules.DATASETS.values()
            if row.route == "sayuww"
        )
        expected[rules.HAKUSH_SOURCE] = rules.HAKUSH_HOST
        public = {src.source_id: src.host for src in declarations if not src.authorization_only}
        protected = {src.source_id: src.host for src in declarations if src.authorization_only}
        assert public == expected
        roles = {c.capability_id for c in module.capabilities if "sayu_waves_roles" in c.required_sources}
        assert roles == {"account_remote"}
        assert protected == {"sayu_waves_roles": "api.kurobbs.com"}
        assert all(src.max_redirects == 0 and src.credential_ref is None for src in declarations)
        self.count = 0
        self.calls = []
        self.origin = {"sayu_kuro_ip": (200, b"192.0.2.1")}

        async def transport(request):
            assert (
                request.method == "GET" and not request.headers and request.body is None
            )
            assert request.credential_ref is None
            assert request.source_id in public
            hits.append([request.method, request.host, request.path])
            self.count += 1
            self.calls.append((request.source_id, request.path, request.query))
            response = self.origin.get(request.source_id, (503, b"fixture unavailable"))
            return self.sdk.HttpResponse(response[0], {}, response[1])

        self.http = load("infrastructure.http").SourceHttpService(
            declarations, transport, module_id=self.module_id
        )
        self.bound = load("services.module_services")._BoundHttp

    @contextmanager
    def invocation(self):
        from anonymous_http import read_scope

        nonce = os.urandom(16).hex()
        access = RevocableAccess(self.sdk)
        host = self.bridge("sayuww", nonce, self.bound(self.http, access.check, access.check_async))
        with reply_pipe(host, failure_frame=b"{}\n") as (submit, pending):
            try:
                with read_scope(nonce, submit):
                    yield
            finally:
                access.active = False
                for task in pending:
                    if task.done():
                        task.result()
                    else:
                        task.cancel()

    async def check_fallbacks(self):
        import httpx
        from plugins.XutheringWavesUID.XutheringWavesUID.utils.util import get_public_ip
        from port_errors import Unsupported

        kuro, ipify, httpbin = ("sayu_kuro_ip", "sayu_ipify", "sayu_httpbin")
        steps = (
            ({ipify: (200, b'{"ip":"192.0.2.2"}')}, "192.0.2.2", (kuro, ipify)),
            (
                {httpbin: (200, b'{"origin":"192.0.2.3"}')},
                "192.0.2.3",
                (kuro, ipify, httpbin),
            ),
            ({}, None, (kuro, ipify, httpbin)),
        )
        for index, (origins, expected, attempts) in enumerate(steps):
            self.calls.clear()
            self.origin = origins
            with self.invocation():
                # The unchanged function caches by argument for 24 hours.
                fallback = f"192.0.2.{90 + index}"
                actual = await get_public_ip(fallback)
                assert actual == (fallback if expected is None else expected), (actual, expected, self.calls)
            assert [c[0] for c in self.calls] == list(attempts)
            for source, path, query in self.calls:
                assert (path, query) == {
                    kuro: ("/event/ip", ()),
                    ipify: ("/", (("format", "json"),)),
                    httpbin: ("/ip", ()),
                }[source]
        self.origin = {
            kuro: (200, b"<html>error</html>"),
            ipify: (200, b'{"ip": false}'),
            httpbin: (200, b'{"origin":"192.0.2.3, 2001:db8::9"}'),
        }
        with self.invocation():
            assert await get_public_ip("192.0.2.93") == "192.0.2.3, 2001:db8::9"
        self.origin = {
            kuro: (200, b"x" * 5000),
            ipify: (200, b'{"ip":"192.0.2.1","ip":"192.0.2.2"}'),
        }
        with self.invocation():
            assert await get_public_ip("192.0.2.94") == "192.0.2.94"
        before = self.count
        url = "https://api.ipify.org/?format=json"
        async with httpx.AsyncClient() as client:
            with self.invocation():
                for method, address, kwargs in (
                    ("POST", url, {}),
                    ("GET", url + "&uid=private", {}),
                    ("GET", "https://api.ipify.org/other?format=json", {}),
                    ("GET", url, {"headers": {"Authorization": "fixture"}}),
                    ("GET", url, {"headers": {"Cookie": "fixture=1"}}),
                    ("GET", url, {"content": b"fixture"}),
                ):
                    try:
                        await client.request(method, address, **kwargs)
                    except (Unsupported, httpx.RequestError):
                        pass
                    else:
                        raise AssertionError(
                            "non-anonymous or undeclared request accepted"
                        )
                child = asyncio.create_task(client.get(url))
                try:
                    await child
                except Unsupported:
                    pass
                else:
                    raise AssertionError("copied task inherited anonymous read scope")
            try:
                await client.get(url)
            except Unsupported:
                pass
            else:
                raise AssertionError("request accepted after invocation")
        assert before == self.count
        return {
            "fixed_fallbacks": len(steps),
            "rejected_body_scenarios": 2,
            "denied_without_transport": 8,
        }


def worker_main(archive, source, data):
    """Run the sealed worker unchanged. Fence its broker and replace the remote Kuro POST."""
    import aiohttp

    sys.path.insert(0, str(archive))

    class Rejected:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def json(self):
            return {"code": 220, "msg": "fixture token rejected"}

    async def reject(self, method, url, **kwargs):
        if method != "POST" or not str(url).startswith("https://api.kurobbs.com/"):
            raise AssertionError("unexpected operation in test issuer")
        return Rejected()

    sys.argv = [str(archive), str(source), str(data)]
    with (
        offline_broker(archive),
        patch.object(aiohttp.ClientSession, "_request", reject),
    ):
        runpy.run_path(str(archive), run_name="__main__")


async def check(package, digest, core):
    if sha256(package.read_bytes()).hexdigest() != digest:
        raise ValueError("package digest mismatch")
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        with ZipFile(package) as z:
            rows = json.loads(z.read("release.json"))["files"]
            for row in rows:
                path = root / row["path"]
                assert path.resolve().is_relative_to(root) and not path.exists()
                data = z.read(row["path"])
                assert (
                    sha256(data).hexdigest() == row["sha256"]
                    and len(data) == row["size"]
                )
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
        hits = []
        fixture = OfflineReads(core, root, hits)
        adapter = import_module("sayu_loader.sayu.module")
        original = adapter.WORKERS["waves"]
        adapter.WORKERS["waves"] = (*original[:-1], str(root / "data"))
        sdk = fixture.sdk
        deadline = asyncio.get_running_loop().time() + 60
        context = sdk.InvocationView(
            "anonymous-ipc-contract",
            "command",
            "fixture-owner",
            "fixture-private",
            fixture.module_id,
            1,
            1,
            deadline=deadline,
            adapter_id="fixture-adapter",
            capability_id="account",
            conversation_kind="direct",
        )
        access = RevocableAccess(sdk)
        bound = command_scope(
            sdk, context, http=fixture.bound(fixture.http, access.check, access.check_async),
        )

        async def bind(value):
            access.check()
            assert value is context
            return bound

        module = adapter.Module(
            "waves", SimpleNamespace(scopes=SimpleNamespace(bind=bind))
        )
        spawn = asyncio.create_subprocess_exec

        async def offline_child(exe, isolated, no_pyc, archive, source, data, **kwargs):
            assert [isolated, no_pyc] == ["-I", "-B"] and Path(
                archive
            ).name == "worker.pyz"
            return await spawn(
                exe,
                *current_command(),
                "--child",
                archive,
                source,
                data,
                **kwargs,
            )

        with patch.object(asyncio, "create_subprocess_exec", offline_child):
            await module.start()
            try:
                request = {
                    "text": "ww添加token TEST-REJECTED",
                    "event": module.event(context, True),
                    "capability_id": "account",
                    "private_image": True,
                }
                response = await module.exchange(request, owner_context=context)
                assert response == {"frames": [[{"text": "fixture token rejected"}]]}, (
                    response.get("error"), hits
                )
                assert hits == [["GET", "event.kurobbs.com", "/event/ip"]]
                access.active = False
                try:
                    await module.exchange(request, owner_context=context)
                except sdk.AccessDenied:
                    pass
                else:
                    raise AssertionError("revoked invocation started another exchange")
                assert len(hits) == 1
            finally:
                access.active = False
                await module.stop()
        return {
            "package": digest,
            "worker": original[2],
            "snapshot": original[4],
            "sdk_attempts": hits,
            "revocation_denied": True,
            "account_result": "fixture rejected token",
        }


def run_case(parser):
    if sys.argv[1:2] == ["--child"]:
        worker_main(*(Path(arg).resolve() for arg in sys.argv[2:]))
        return
    parser.paths("package")
    parser.add_argument("--package-sha256", required=True)
    parser.paths("core", "output")
    args = parser.parse_args()
    result = asyncio.run(
        check(args.package.resolve(), args.package_sha256, args.core.resolve())
    )
    args.output.write_text(json.dumps(result, indent=2), encoding="utf-8")
