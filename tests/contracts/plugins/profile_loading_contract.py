"""Verify local-plugin capability profiles and grants in packaged offline workers."""

import argparse
import asyncio
import json
import subprocess
import sys
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import ModuleType
from unittest.mock import patch
from zipimport import zipimporter

from sayu_build.plugin_profiles import check_route, enable_mcp_vaults, local_module, registry

from build_local import ROOT, digest, worker_archive
from contracts.cli import current_command
from contracts.paired import isolated_env
from contracts.support.native_contract import offline

PACKAGE = "OrbitProbe"


ROUTE = "orbit.probe"


PROJECT = """[project]
name = "orbit-probe"
version = "1.0.0"
dependencies = ["orbit-test-absent==9", "orbit-test-absent==9", "Pillow>=1", "not a requirement"]
gscore_auto_update_dep = ["Pillow>=99999"]
[project.optional-dependencies]
extra = ["not-selected"]
"""


PLUGIN = """
from gsuid_core import server
from gsuid_core.gss import gss
from gsuid_core.server import on_core_start
from gsuid_core.sv import Plugins, SV

Plugins(name="OrbitProbe", force_prefix=["zz"], allow_empty_prefix=False)
plain = SV("ordinary")
staff = SV("staff", pm=1)

@plain.on_fullmatch("check")
async def check(bot, event):
    before = list(server._pending_install)
    assert gss.load_plugin("OrbitProbe")
    assert before == server._pending_install
    await bot.send("pending" if server.has_pending_installs() else "ready")

@plain.on_fullmatch("user")
async def user(bot, event):
    from gsuid_core.utils.database.models import GsUser
    try:
        await GsUser.get_user_all_data_by_user_id(event.user_id)
    except ValueError as exc:
        assert type(exc).__name__ == "Unsupported"
        await bot.send("denied")
    else:
        await bot.send("permitted")

@staff.on_fullmatch("restricted")
async def restricted(bot, event):
    await bot.send("restricted")

@on_core_start
async def start():
    late = SV("dynamic")
    @late.on_fullmatch("late")
    async def callback(bot, event):
        await bot.send("started")
"""


def profile_worker(root, package, route, version, *, public, vault=False):
    check_route(route)
    spec = dict(
        package=package, prefix="", module_id=route, local_plugin=True, account=True, public=public
    )
    module = local_module(spec, 0, version)
    manifest = {"modules": [module]}
    if vault:
        enable_mcp_vaults({route: spec}, manifest, [route])
    definitions = registry({route: spec}, manifest)
    expected = {"account": "owner", "direct": "owner"}
    if public:
        expected["query"] = "public"
    assert definitions[route][1] == expected
    path = root / "worker.pyz"
    blob = worker_archive(spec, offline=True, module=module)
    path.write_bytes(blob)
    return path, digest(blob)


def command(text, capability="direct"):
    return {
        "text": text,
        "capability_id": capability,
        "private_image": capability != "query",
        "owner_action": capability != "query",
        "public_command": capability == "query",
        "event": {"actor_id": "synthetic", "adapter_id": "test", "conversation_kind": "direct"},
    }


def verify(work, worker, exe, pending):
    source = work / "plugins"
    outer = source / PACKAGE
    package = outer / PACKAGE
    package.mkdir(parents=True)
    (outer / "__nest__.py").touch()
    (outer / "__init__.py").touch()
    (outer / "pyproject.toml").write_text(
        PROJECT if pending else '[project]\ndependencies = ["Pillow>=1"]\n'
    )
    (package / "__init__.py").write_text(PLUGIN, encoding="utf8")
    requests = [
        {"op": "inventory"},
        command("zzcheck"),
        command("check"),
        command("zzlate"),
        command("zzrestricted"),
        *(command("zzuser", cap) for cap in ("direct", "account", "query")),
        {"op": "inventory"},
    ]
    result = subprocess.run(
        [exe, "-IB", "-X", "utf8", worker, source, work / "data"],
        input=b"".join(json.dumps(r).encode() + b"\n" for r in requests),
        cwd=work,
        capture_output=True,
        timeout=90,
        check=True,
    )
    stream = BytesIO(result.stdout)

    def receive():
        length = int.from_bytes(stream.read(4), "big")
        assert 0 < length <= 6 * 1024 * 1024
        return json.loads(stream.read(length))

    assert receive() == {"ready": True, "mode": "package", "failed_modules": 0}
    inventory = receive()
    assert inventory["modules"] == {"plugins.OrbitProbe.OrbitProbe": None}
    assert not inventory["failed_hook_phases"]
    if pending:
        assert inventory["dependency_changes"] == {
            "install": 1,
            "update": 1,
            "action": "rebuild_private_environment",
        }
    else:
        assert "dependency_changes" not in inventory
    assert "orbit-test-absent" not in json.dumps(inventory)
    outputs = [receive() for _ in requests[1:-1]]
    expected = [
        "pending" if pending else "ready",
        None,
        "started",
        None,
        "denied",
        "permitted",
        "denied",
    ]
    assert outputs == [
        {"error": "no_match"} if s is None else {"parts": [{"text": s}]} for s in expected
    ], outputs
    assert receive().get("dependency_changes") == inventory.get("dependency_changes")
    assert stream.read() == b""
    return {"dependency_changes": inventory.get("dependency_changes"), "outputs": outputs}


def run_case(parser):
    parser.loader_python()
    parser.paths("output")
    args = parser.parse_args()
    with TemporaryDirectory(prefix="sayu-local-profile-") as tmp:
        work = Path(tmp).resolve()
        worker, fingerprint = profile_worker(work, PACKAGE, ROUTE, "0.1.0", public=True)
        report = {"worker_sha256": fingerprint}
        for pending, key in ((True, "pending"), (False, "satisfied")):
            report[key] = verify(work / key, worker, args.loader_python.resolve(), pending)
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")


async def vault_actions(root, path):
    sys.addaudithook(offline)
    from cryptography.fernet import Fernet

    sys.path.insert(0, str(path))
    from plugin_ai.vault import _NATIVE_BACKENDS
    from port_errors import Unsupported

    external, cls = _NATIVE_BACKENDS[sys.platform]
    provider = ModuleType(external)
    reads = []
    key = Fernet.generate_key().decode("ascii")

    class Keyring:
        def get_password(self, service, username):
            assert (service, username) == ("Yomihime.SayuLoader.MCP.garden", "v1")
            reads.append(service)
            return key

    setattr(provider, cls, Keyring)
    entry = ModuleType("vault_probe")
    exec(zipimporter(str(path)).get_code("__main__"), vars(entry))
    source, data = root / "plugins", root / "data"
    folder = source / "VaultFixture"
    folder.mkdir(parents=True)
    (folder / "__init__.py").write_bytes((ROOT / "tests/vault_fixture.py").read_bytes())
    outputs = []

    async def send(action, expected=None, actor="one", *, capability="account", authorized=True):
        request = dict(
            event=dict(
                actor_id=actor,
                adapter_id="test",
                bot_self_id="fixture",
                message_id="local",
                conversation_kind="direct",
                group_id="",
            ),
            private_image=True,
            owner_action=authorized,
            capability_id=capability,
            text=action,
            ordered_reply=True,
        )
        try:
            result = await worker.handle(request)
        except Unsupported:
            assert expected is None
            outputs.append("denied")
        else:
            assert expected and result == {"frames": [[{"text": expected}]]}, list(result)
            outputs.append(expected)

    with patch.dict(sys.modules, {external: provider}):
        for generation in range(2):
            worker = entry.Worker(source, data)
            await worker.start()
            try:
                if generation == 0:
                    await send("bind", capability="direct")
                    await send("read", authorized=False)
                    assert not reads
                    cases = [
                        ("bind", "saved", "one"),
                        ("read", "own", "one"),
                        ("read", "missing", "two"),
                        ("bind", "saved", "two"),
                    ]
                else:
                    cases = [
                        ("read", "own", "one"),
                        ("forget", "removed", "one"),
                        ("read", "missing", "one"),
                        ("read", "own", "two"),
                        ("forget", "removed", "two"),
                    ]
                for action, expected, actor in cases:
                    await send(action, expected, actor)
                if generation == 0:
                    old, key = key, None
                    for action in ("read", "bind"):
                        await send(action)
                    key = old
            finally:
                await worker.plugin.stop()
    assert reads and key.encode() not in path.read_bytes()
    assert not any(key.encode() in file.read_bytes() for file in data.rglob("*") if file.is_file())
    return outputs


def run_vault(parser):
    parser.paths("output")
    parser.add_argument("--worker-sha256", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker_sha256:
        path = Path.cwd() / "worker.pyz"
        if digest(path.read_bytes()) != args.worker_sha256:
            parser.error("worker fingerprint mismatch")
        replies = asyncio.run(vault_actions(Path.cwd(), path))
        args.output.write_text(
            json.dumps(dict(worker_sha256=args.worker_sha256, replies=replies)), encoding="utf8"
        )
        return
    with TemporaryDirectory(prefix="sayu-vault-") as tmp:
        root = Path(tmp)
        _, fingerprint = profile_worker(
            root, "VaultFixture", "garden", "1.0.0", public=False, vault=True
        )
        subprocess.run(
            [
                sys.executable,
                *current_command(),
                "--output",
                args.output.resolve(),
                "--worker-sha256",
                fingerprint,
            ],
            cwd=root,
            env=isolated_env(root),
            check=True,
            timeout=120,
        )
