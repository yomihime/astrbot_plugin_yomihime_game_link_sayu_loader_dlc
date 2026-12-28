"""Mount a sealed local plugin through Core discovery, activation and command ingress."""

import asyncio
from base64 import b64decode, b64encode
from hashlib import sha256
from contextlib import asynccontextmanager
import subprocess
from tempfile import TemporaryDirectory
import json
from pathlib import Path
import secrets
import sys
from types import SimpleNamespace
from zipfile import ZipFile

from build_local import MANIFEST, build
from contracts.support.host_fixture import module_switch, sha


def packaged_fixture(root, local, route, source, entry, *, public=False, check=None,
                     account=False, notifications=False):
    bundle = root / f"{route}.zip"
    workers = build(
        local=local, plugins=[route], offline=True, fresh_data=True, target=bundle,
        notifications=[route] if notifications else [],
    )
    assert list(workers) == [route]
    binding = workers[route]
    assert not Path(binding[-1]).exists()
    if check is not None:
        check(root, binding)
    with ZipFile(binding[3]) as plugin:
        assert plugin.namelist() == [entry]
        assert plugin.read(entry) == source.read_bytes()
    raw = verified_manifest(root, bundle, workers)
    spec, = json.loads(raw)["modules"]
    assert spec["route"] == route and spec["sources"] == []
    expected = ["direct"]
    if account:
        expected.append("account")
    if public:
        expected.append("query")
    if notifications:
        expected.append("notify")
        if public:
            expected.append("notify_group")
    assert [cap["capability_id"] for cap in spec["capabilities"]] == expected
    return raw


def verified_manifest(root, bundle, workers):
    from ygl_test_subject.extensions.hot_update_protocol import parse_release

    with ZipFile(bundle) as z:
        inventory = parse_release(z.read("release.json"))["files"]
        assert {item["path"] for item in inventory} == set(z.namelist()) - {"release.json"}
        for item in inventory:
            assert sha(z.read(item["path"])) == item["sha256"]
        z.extractall(root / "sealed")
        raw = z.read(MANIFEST)
    sys.path.insert(0, str(root / "sealed/packages"))
    from sayu_loader.sayu import module

    assert Path(module.__file__).resolve().is_relative_to(root / "sealed")
    assert module.WORKERS == workers
    return raw


@asynccontextmanager
async def mounted(root, checkout, route, setup, *, components=None, dependencies=()):
    sys.path.insert(0, str(checkout))
    import tests
    import yomihime_game_link_sdk as sdk
    from tests.host.test_astrbot_runtime import _Context, _Event, _MessageChain, _Plain
    from ygl_test_subject.adapters.astrbot.command_bridge import AstrBotCommandBridge
    from ygl_test_subject.adapters.astrbot.message_port import AstrBotMessagePort
    from ygl_test_subject.adapters.astrbot.runtime import AstrBotRuntime
    from ygl_test_subject.extensions.discovery import discover_packages
    from ygl_test_subject.extensions.hot_update_protocol import b05_manifest_bytes, parse_package_manifest
    from ygl_test_subject.infrastructure.secret_codec import AESGCMSecretCodec
    from ygl_test_subject.presentation.rendering import GenericDisplayRenderer, RenderingBounds
    from ygl_test_subject.services.core_runtime import CoreRuntime

    assert Path(tests.__file__).resolve().parent.parent == checkout
    assert Path(sdk.__file__).resolve().is_relative_to(checkout)
    sys.modules["sayu_loader._api_v2"] = sdk
    raw = setup()
    manifest = json.loads(b05_manifest_bytes(parse_package_manifest(raw, host_install=True)))
    selected = [*dependencies, route]
    modules = {m["module_id"]: m for m in manifest["modules"]}
    spec = modules[route]
    manifest["modules"] = [modules[key] for key in selected]
    manifest["module_order"] = selected
    factories = []
    for key in selected:
        name, symbol = modules[key]["factory_entry"].split(":")
        assert name == "sayu.module" and symbol.isidentifier()
        modules[key]["factory_entry"] = "factory:" + symbol
        factories.append(f"from sayu_loader.sayu.module import {symbol}\n")
    package = root / "extensions/sayu_loader"
    package.mkdir(parents=True)
    (package / "factory.py").write_text("".join(factories), encoding="utf8")
    (package / "yomihime.manifest.json").write_text(json.dumps(manifest), encoding="utf8")
    declaration, = discover_packages(package.parent)
    assert declaration.valid, declaration.diagnostic
    ctx = _Context()
    adapter = AstrBotRuntime(ctx, plugin_root=checkout, data_dir=root / "adapter")
    ingress = adapter._message_ingress
    port = AstrBotMessagePort(
        ctx, **(components or {}), plain_factory=_Plain, chain_factory=lambda parts: _MessageChain(list(parts)),
        command_current=lambda item: core.accepting and ingress.validate(sdk.InvocationOrigin.COMMAND, item),
    )
    key = secrets.token_bytes(32)
    owner = f"sayu_loader/{route}"

    async def offline(request):
        raise AssertionError("command fixture must not make remote requests")

    sources = {s["source_id"] for s in spec["sources"]}

    async def health(module_id, source):
        # External service availability is a fixture input. No game request is permitted.
        available = module_id == owner and source in sources
        return sdk.CapabilityHealth(sdk.HealthStatus.AVAILABLE if available else sdk.HealthStatus.UNAVAILABLE)

    core = CoreRuntime(
        database=root / "core.sqlite", extension_root=root / "extensions",
        file_root=root / "files", secret_root=root / "secrets",
        secret_codec=AESGCMSecretCodec(SimpleNamespace(get_key=lambda: key)),
        renderer=GenericDisplayRenderer(RenderingBounds(4000, 150, 64, 100, 1, 1, 1, 64, 16)),
        message_port=port, http_transport=offline, source_health=health,
        display_limits=sdk.DisplayLimits(4, 16384),
        admin_context_validator=lambda *_: False,
        host_ingress_validator=ingress.validate,
        host_message_current_validator=ingress.current,
        config_principal_id="fixture-config", identity_namespace="fixture",
        pump_interval=3600, command_timeout=25, cleanup_timeout=8,
        managed_module_owners={f"sayu_loader/{key}" for key in selected},
    )
    start = await core.start()
    try:
        assert not start.extension_failures, start.extension_failures
        change = module_switch(core, "command-fixture")

        async def enable(on, target=owner):
            status = await change(target, on)
            assert status.lifecycle.value == ("active" if on else "stopped"), status.lifecycle

        for key in selected:
            await enable(True, f"sayu_loader/{key}")
        adapter._core = core
        adapter._bridge = AstrBotCommandBridge(core.registry)
        adapter._ready = core.accepting
        yield SimpleNamespace(
            event=_Event, adapter=adapter, context=ctx, core=core, owner=owner, enable=enable,
        )
    finally:
        assert await core.close(timeout=10)


def native_reference(python, entries, *, environment=None, timeout=90):
    """Stage the unchanged plugin files, preserving package and single-file layouts."""
    from contracts.cli import current_command
    from contracts.support.reference import REFERENCE, copy_reference

    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        proof = copy_reference(REFERENCE, root)
        for entry, body in entries.items():
            target = root / "gsuid_core/plugins" / entry
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(body)
        subprocess.run(
            [python.resolve(), *current_command(), "--native-child"],
            cwd=root, env=environment(root) if environment else None, check=True, timeout=timeout,
        )
        return proof, json.loads((root / "results.json").read_bytes())


def command_arguments(parser, native, *, dialogue=False, output=False):
    from contracts.integration.paired_dispatch_contract import loopback

    if sys.argv[1:] == ["--native-child"]:
        Path("results.json").write_text(json.dumps(asyncio.run(native())), encoding="utf8")
        return None
    parser.paths("core", "native")
    if dialogue:
        fixture = parser.add_mutually_exclusive_group(required=True)
        fixture.add_argument("--python", type=Path)
        fixture.add_argument("--local", type=Path, help="private root with the prepared dialogue fixture")
    else:
        parser.paths("local")
    if output:
        parser.paths("output")
    args = parser.parse_args()
    sys.addaudithook(loopback)
    return args


@asynccontextmanager
async def process_messages(bot, *, connected=False):
    """Cancel and join both native bot tasks even when a comparison times out."""
    if not connected:
        bot.start_send_worker()
    processing = asyncio.create_task(bot._process())
    try:
        yield
    finally:
        processing.cancel()
        bot._send_task.cancel()
        await asyncio.gather(processing, bot._send_task, return_exceptions=True)


async def drain(bot):
    await bot.queue.join()
    await bot._send_queue.join()


INPUT = b64encode(bytes(range(256)) * 130).decode()


IMAGE = (
    "base64://iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC"
    "0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def component(kind, value):
    if kind == "node":
        return [kind, [component(entry["type"], entry["data"]) for entry in value]]
    if kind == "file":
        name, payload = value.split("|", 1)
        return [kind, name, sha256(b64decode(payload.removeprefix("base64://"), validate=True)).hexdigest()]
    if kind in ("image", "record", "video"):
        assert value.startswith("base64://")
        return [kind, sha256(b64decode(value[9:], validate=True)).hexdigest()]
    assert kind in ("text", "reply", "at")
    return [kind, value]


class Image:
    path = ""
    file = IMAGE


class Video:
    path = ""
    file = "base64://" + INPUT


class File:
    name = "sample.bin"
    file_ = "base64://" + INPUT

    @property
    def file(self):
        raise AssertionError("file getter may initiate a download")


class Group:
    group_id = "room"
    group_owner = "other"
    group_admins = ["alice"]


class At:
    def __init__(self, actor):
        self.qq = actor


class Reply:
    id = "older"


class Plain:
    def __init__(self, text):
        self.text = text


def image_frame(data):
    return "image", "base64://" + b64encode(data).decode()
