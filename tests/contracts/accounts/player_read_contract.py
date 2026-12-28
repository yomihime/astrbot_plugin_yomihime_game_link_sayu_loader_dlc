"""Check private GET and form POST requests across the offline worker and SDK."""

import asyncio
from dataclasses import replace
from hashlib import sha256
import importlib
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

from contracts.support.native_contract import offline
from contracts.support.runtime_fixture import install_sample_runtime, player_channel
from build_local import MANIFEST, ROOT, archive, digest, worker_archive
from sayu_build.plugin_profiles import enable_account_apis, local_module, registry


def check_player_request(sdk, request, expected, method):
    assert type(request) is sdk.HttpRequest
    assert type(expected) is sdk.PlayerReadExpectation
    assert request.method == method
    assert not request.headers and not request.query and request.body is None


class Services:
    def __init__(self, sdk, route):
        self.scopes = self
        self.http = self
        self.sdk = sdk
        self.route = route
        self.mode = "normal"
        self.entered = asyncio.Event()
        self.requests = []

    async def bind(self, context):
        return SimpleNamespace(invocation=context, http=self.http, message=self)

    async def command_input(self):
        return self.sdk.CommandInput()

    async def fetch(self, *args, **kwargs):
        raise AssertionError("protected request reached ordinary HTTP service")

    async def fetch_player(self, request, *, expected):
        check_player_request(self.sdk, request, expected, "GET")
        assert expected.account_id == "42" and expected.credential_sha256 == digest(
            b"fixture-only-cookie"
        )
        territory = {"sayu_player_cn": "cn", "sayu_player_os": "os"}[request.source_id]
        host = {"cn": "api-takumi-record.mihoyo.com", "os": "bbs-api-os.hoyolab.com"}[
            territory
        ]
        if request.path == "/game_record/card/wapi/getGameRecordCard":
            assert expected.role_id is None and expected.region is None
            assert expected.application_sha256 is None
        else:
            application = digest(b"synthetic-application") if territory == "cn" else None
            assert expected.application_sha256 == application
            note = {"sayugs": "genshin/api/dailyNote", "sayusr": "hkrpg/api/note"}[
                self.route
            ]
            prefix = "/game_record/app/" if territory == "cn" else "/game_record/"
            assert request.path == prefix + note and expected.role_id == "1000123"
            regions = {
                "sayugs": ("cn_gf01", "os_asia"),
                "sayusr": ("prod_gf_cn", "prod_official_asia"),
            }
            assert expected.region == regions[self.route][territory == "os"]
        self.requests.append((request.source_id, request.path))
        if self.mode == "block":
            self.entered.set()
            await asyncio.Future()
        if self.mode in {"credentials_unavailable", "upstream_error"}:
            raise self.sdk.SourceHttpError(self.mode)
        url = (
            f"https://{host}{request.path}"
            if self.mode != "redirect"
            else "https://example.invalid/"
        )
        headers = {"Content-Type": "application/json; charset=UTF-8"}
        if self.mode == "range":
            headers["Content-Range"] = "bytes 0-3/100"
        if self.mode == "media":
            headers["Content-Type"] = "text/html"
        body = b"" if self.mode == "empty" else b'{"complete":true}'
        return self.sdk.HttpResponse(200, headers, body, url)


def local_probe(route, families):
    catalog = json.loads((ROOT / MANIFEST).read_bytes())
    lock = dict(
        module_id=route, package="probe", prefix="pr", public=False, account=True, local_plugin=True
    )
    module = local_module(lock, 0, catalog["package_version"])
    manifest = {"modules": [module], "module_order": [route]}
    locks = {route: lock}
    enable_account_apis(locks, manifest, catalog, [f"{route}={name}" for name in families])
    return lock, module, registry(locks, manifest)


async def exercise(sdk, loader, runtime, root, interpreter, key, route, *, custom=None):
    family = {"sayusr": "hkrpg", "sayugs": "hk4e"}[route]
    services = Services(sdk, route)
    source = archive(
        {
            "probe/__init__.py": (
                ROOT / "tests/player_fixture/probe/__init__.py"
            ).read_bytes()
        }
    )
    lock = {"package": "probe", "prefix": "pr", "module_id": route}
    declaration = None
    policies = ()
    if custom:
        lock, declaration = custom
        route = key
        policies = lock["player_policies"]
    worker = worker_archive(lock, offline=True, module=declaration)
    source_path, worker_path = root / "source.zip", root / "worker.pyz"
    source_path.write_bytes(source)
    worker_path.write_bytes(worker)
    runtime.WORKERS[key] = (
        str(interpreter),
        str(worker_path),
        digest(worker),
        str(source_path),
        digest(source),
        str(root / "data"),
    )
    module = loader.Module(key, services)
    context = sdk.InvocationView(
        "test",
        sdk.InvocationOrigin.COMMAND,
        "owner",
        "dm",
        f"sayu_loader/{route}",
        1,
        1,
        adapter_id="fixture",
        capability_id="account",
        conversation_kind=sdk.InvocationConversationKind.DIRECT,
    )
    frames = []
    read_frame = loader.read_frame

    async def observe(process):
        frame = await read_frame(process)
        if "player_get" in frame:
            required = {
                "player_get",
                "invocation",
                "seq",
                "account_id",
                "role_id",
                "region",
                "credential_sha256",
            }
            if frame["player_get"].endswith("_note_cn"):
                required.add("application_sha256")
            assert set(frame) == required
            assert b"fixture-only-cookie" not in json.dumps(frame).encode()
            frames.append(frame)
        return frame

    async def send(command, *, owner=context, event_context=context):
        return await module.exchange(
            {
                "text": f"prread {family} {command}",
                "capability_id": "account",
                "private_image": True,
                "event": module.event(event_context, True),
                "player_invocation": "0" * 32,
            },
            owner_context=owner,
        )

    def success(reply):
        assert reply == {"frames": [[{"text": '{"complete":true}'}]]}, reply

    await module.start()
    try:
        with patch.object(loader, "read_frame", observe):
            for name in ("note-cn", "card-cn", "note-os", "card-os"):
                success(await send(name))
            assert len({f["invocation"] for f in frames}) == 4
            assert all(f["seq"] == 1 and f["invocation"] != "0" * 32 for f in frames)
            for name in (
                "other-game",
                "wrong-region",
                "other-host",
                "extra-query",
                "other-account",
                "missing-application",
                "child-task",
            ):
                assert (await send(name)).get("error") == "player_read_unavailable", (
                    name
                )
            assert (await send("note-cn", owner=None)).get(
                "error"
            ) == "player_read_unavailable"
            group = replace(
                context, conversation_kind=sdk.InvocationConversationKind.GROUP
            )
            for bound, event in (
                (group, group),
                (context, replace(context, actor_id="other-owner")),
                (context, replace(context, adapter_id="other-adapter")),
                (replace(context, module_id="sayu_loader/other"), context),
            ):
                try:
                    await send("note-cn", owner=bound, event_context=event)
                except sdk.AccessDenied:
                    pass
                else:
                    raise AssertionError(
                        "unbound private identity entered the player port"
                    )
            assert len(frames) == len(services.requests) == 4
            assert await send("thread") == {"frames": [[{"text": "False"}]]}

            for mode, expected in (
                ("credentials_unavailable", "player_read_unavailable"),
                ("upstream_error", "upstream_error"),
                ("redirect", "upstream_error"),
                ("range", "upstream_error"),
                ("media", "upstream_error"),
            ):
                services.mode = mode
                assert (await send("note-cn")).get("error") == expected
            services.mode = "empty"
            assert await send("note-cn") == {"frames": [[{"text": "empty complete body"}]]}
            services.http = SimpleNamespace(fetch=services.fetch)
            assert (await send("note-cn")).get("error") == "player_read_unavailable"

            async def old_fetch_player(request):
                raise AssertionError(
                    "legacy player method used without expected identity"
                )

            services.http.fetch_player = old_fetch_player
            assert (await send("note-cn")).get("error") == "player_read_unavailable"
            services.http = services
            with patch.object(sdk, "PlayerReadExpectation", None):
                assert (await send("note-cn")).get("error") == "player_read_unavailable"
            services.mode = "block"
            pending = asyncio.create_task(send("note-cn"))
            await asyncio.wait_for(services.entered.wait(), 10)
            pending.cancel()
            try:
                await pending
            except asyncio.CancelledError:
                pass
            else:
                raise AssertionError("cancelled player request completed")
            count = len(services.requests)
            services.mode = "normal"
            success(await send("card-cn"))
            assert len(services.requests) == count + 1

            # The host must independently reject forged, repeated and stale callback frames.
            owner = loader.PlayerReads(route, frames[-1]["invocation"], services, policies=policies)
            sample = frames[-1]
            for delta in (
                {"invocation": "0" * 32},
                {"seq": True},
                {"seq": 2},
                {"extra": "x"},
                {"player_get": "unknown"},
                {"role_id": "123"},
            ):
                try:
                    await owner.reply({**sample, **delta})
                except ValueError:
                    pass
                else:
                    raise AssertionError("unapproved callback frame")
            assert "body" in await owner.reply(sample)
            try:
                await owner.reply(sample)
            except ValueError:
                pass
            else:
                raise AssertionError("replayed callback accepted")
    finally:
        await module.stop()
    return {
        "worker_sha256": digest(worker),
        "profile": route,
        "family": family,
        "approved_routes": sorted(set(services.requests)),
        "unapproved_inputs": 12,
        "old_sdk_rejected": True,
        "cancelled_read_replayed": False,
    }


async def run(core, interpreter):
    sys.path.insert(0, str(core.parent))
    sdk = importlib.import_module(f"{core.name}.yomihime_game_link_sdk")
    sys.path.insert(0, str(ROOT / "packages"))
    runtime = install_sample_runtime(sdk)
    custom = "independent"
    lock, declaration, capabilities = local_probe(custom, ("hk4e", "hkrpg"))
    runtime.PLUGINS.update(capabilities)
    runtime.PLAYER_POLICIES = {custom: lock["player_policies"]}
    loader = importlib.import_module("sayu_loader.sayu.module")
    results = []
    for key, route in (("genshin", "sayugs"), ("starrail", "sayusr")):
        with tempfile.TemporaryDirectory(prefix="sayu-test-player-") as work:
            results.append(
                await exercise(
                    sdk, loader, runtime, Path(work), interpreter, key, route
                )
            )
        with tempfile.TemporaryDirectory(prefix="sayu-custom-player-") as work:
            results.append(
                await exercise(
                    sdk, loader, runtime, Path(work), interpreter, custom, route,
                    custom=(lock, declaration),
                )
            )
    return results


def run_case(parser):
    parser.paths("core")
    parser.add_argument("--python", type=Path, default=Path(sys.executable))
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    rows = asyncio.run(run(args.core.resolve(), args.python.resolve()))
    report = json.dumps(rows, indent=2) + "\n"
    if args.output:
        args.output.write_text(report, encoding="utf8")
    else:
        print(report)


async def exercise_form(worker, sdk):
    sys.addaudithook(offline)
    sys.path[:0] = [str(worker), str(sdk), str(ROOT / "packages")]
    import aiohttp
    import yomihime_game_link_sdk as api
    from player_form_client import form_client
    from player_http import MissingPlayerAuthority
    from player_sources import FORM_AGENT, FORM_TYPE
    from plugin_bindings import binding_scope
    from port_errors import Unsupported

    sys.modules["sayu_loader._api_v2"] = api

    host = "https://api.kurobbs.com"
    path = "/gamer/role/list"
    actor, adapter = "owner", "fixture"
    token, device = "fixture-session-only", "d" * 32
    headers = {"token": token, "devCode": device, "Content-Type": FORM_TYPE,
               "User-Agent": FORM_AGENT, "source": "ios"}
    credential = sha256(json.dumps(["player-form-v1", token, device], separators=(",", ":")).encode()).hexdigest()
    mime = "application/json; charset=utf-8"
    choices = []

    class Service:
        async def fetch_player(self, request, *, expected):
            check_player_request(api, request, expected, "POST")
            assert request == api.HttpRequest("sayu_waves_roles", path, "POST")
            assert expected == api.PlayerReadExpectation(None, credential, form_choice=expected.form_choice)
            choices.append(expected.form_choice)
            body = b'{"code":200,"data":[]}' if expected.form_choice == "3" else b"invalid"
            return api.HttpResponse(200, {"Content-Type": mime}, body, host + path)

    original = aiohttp.ClientSession._request
    async with player_channel("sayuww", Service(), actor, adapter) as pending:
        with form_client():
            async with aiohttp.ClientSession() as client:
                def post(game):
                    return client.post(host + path, headers=headers, data={"gameId": game},
                                       timeout=aiohttp.ClientTimeout(total=10))

                for user, game, failure in (("other", 3, Unsupported), (actor, 7, MissingPlayerAuthority)):
                    with binding_scope(user, adapter, True, account_records=True):
                        try:
                            await post(game)
                        except Unsupported as exc:
                            assert type(exc) is failure
                            continue
                        raise AssertionError("invalid form reached the issuer")
                assert not pending
                with binding_scope(actor, adapter, True, account_records=True):
                    async with post(3) as response:
                        assert type(response) is aiohttp.ClientResponse
                        assert response.status == 200 and response.method == "POST"
                        assert str(response.url) == host + path and response.headers["Content-Type"] == mime
                        assert await response.json() == {"code": 200, "data": []}
                        assert (await response.text()).encode() == await response.read()
                    assert response.closed
                    async with post("2") as response:
                        try:
                            await response.json()
                        except json.JSONDecodeError:
                            assert await response.read() == b"invalid"
                        else:
                            raise AssertionError("invalid JSON decoded")
                    async with post("3") as response:
                        assert b"".join([part async for part in response.content.iter_chunked(4)]) == (
                            b'{"code":200,"data":[]}'
                        )
    assert aiohttp.ClientSession._request is original
    assert choices == ["3", "2", "3"]
    return {"aiohttp": aiohttp.__version__, "choices": choices, "denied": 2}


def run_role_form_http(parser):
    parser.paths("worker", "sdk", "output")
    parser.add_argument("--sha256", required=True)
    args = parser.parse_args()
    if sha256(args.worker.read_bytes()).hexdigest() != args.sha256:
        parser.error("worker hash mismatch")
    result = asyncio.run(exercise_form(args.worker.resolve(), args.sdk.resolve()))
    result.update(worker_sha256=args.sha256, sdk_sha256=sha256(args.sdk.read_bytes()).hexdigest())
    args.output.write_text(json.dumps(result), encoding="utf8")
