"""Exercise a non-sample package through the sealed worker's framed protocol."""

import argparse
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from build_local import worker_archive  # noqa: E402
from sayu_build.plugin_profiles import check_route, local_module, registry  # noqa: E402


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


def command(text, capability="direct"):
    return {
        "text": text, "capability_id": capability, "private_image": capability != "query",
        "owner_action": capability != "query", "public_command": capability == "query",
        "event": {"actor_id": "synthetic", "adapter_id": "test", "conversation_kind": "direct"},
    }


def verify(work, worker, exe, pending):
    source = work / "plugins"
    outer = source / PACKAGE
    package = outer / PACKAGE
    package.mkdir(parents=True)
    (outer / "__nest__.py").touch()
    (outer / "__init__.py").touch()
    (outer / "pyproject.toml").write_text(PROJECT if pending else '[project]\ndependencies = ["Pillow>=1"]\n')
    (package / "__init__.py").write_text(PLUGIN, encoding="utf8")
    requests = [
        {"op": "inventory"}, command("zzcheck"), command("check"), command("zzlate"), command("zzrestricted"),
        *(command("zzuser", cap) for cap in ("direct", "account", "query")), {"op": "inventory"},
    ]
    result = subprocess.run(
        [exe, "-IB", "-X", "utf8", worker, source, work / "data"],
        input=b"".join(json.dumps(r).encode() + b"\n" for r in requests), cwd=work,
        capture_output=True, timeout=90, check=True,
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
            "install": 1, "update": 1, "action": "rebuild_private_environment",
        }
    else:
        assert "dependency_changes" not in inventory
    assert "orbit-test-absent" not in json.dumps(inventory)
    outputs = [receive() for _ in requests[1:-1]]
    expected = ["pending" if pending else "ready", None, "started", None, "denied", "permitted", "denied"]
    assert outputs == [
        {"error": "no_match"} if s is None else {"parts": [{"text": s}]} for s in expected
    ], outputs
    assert receive().get("dependency_changes") == inventory.get("dependency_changes")
    assert stream.read() == b""
    return {"dependency_changes": inventory.get("dependency_changes"), "outputs": outputs}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--loader-python", type=Path, default=Path(sys.executable))
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    check_route(ROUTE)
    spec = dict(package=PACKAGE, prefix="", module_id=ROUTE, local_plugin=True, account=True, public=True)
    module = local_module(spec, 0, "0.1.0")
    definitions = registry({ROUTE: spec}, {"modules": [module]})
    assert definitions[ROUTE][1] == {"account": "owner", "query": "public", "direct": "owner"}
    with TemporaryDirectory(prefix="sayu-local-profile-") as tmp:
        work = Path(tmp).resolve()
        worker = work / "probe.pyz"
        worker.write_bytes(worker_archive(spec, offline=True, module=module))
        report = {"worker_sha256": sha256(worker.read_bytes()).hexdigest()}
        for pending, key in ((True, "pending"), (False, "satisfied")):
            report[key] = verify(work / key, worker, args.loader_python.resolve(), pending)
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")


if __name__ == "__main__":
    main()
