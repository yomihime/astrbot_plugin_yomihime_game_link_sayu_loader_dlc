"""Exercise the opt-in worker with an in-memory OS vault and no network access."""

import argparse
import asyncio
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import ModuleType
from unittest.mock import patch
from zipimport import zipimporter

ROOT = Path(__file__).resolve().parents[3]
if not __package__:
    sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "scripts")]

from build_local import digest, worker_archive  # noqa: E402
from contracts.support.native_contract import offline  # noqa: E402
from contracts.support.paired_worker import isolated_env  # noqa: E402
from sayu_build.plugin_profiles import enable_mcp_vaults, local_module  # noqa: E402


def archive():
    lock = dict(package="VaultFixture", prefix="", module_id="garden", local_plugin=True, account=True, public=False)
    module = local_module(lock, 0, "1.0.0")
    enable_mcp_vaults({"garden": lock}, {"modules": [module]}, ["garden"])
    return worker_archive(lock, offline=True, module=module)


async def exercise(root, path):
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
            event=dict(actor_id=actor, adapter_id="test", bot_self_id="fixture", message_id="local",
                       conversation_kind="direct", group_id=""),
            private_image=True, owner_action=authorized, capability_id=capability, text=action, ordered_reply=True,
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
                    await send("bind", "saved")
                    await send("read", "own")
                    await send("read", "missing", "two")
                    await send("bind", "saved", "two")
                    old, key = key, None
                    await send("read")
                    await send("bind")
                    key = old
                else:
                    await send("read", "own")
                    await send("forget", "removed")
                    await send("read", "missing")
                    await send("read", "own", "two")
                    await send("forget", "removed", "two")
            finally:
                await worker.plugin.stop()
    assert reads and key.encode() not in path.read_bytes()
    assert not any(key.encode() in file.read_bytes() for file in data.rglob("*") if file.is_file())
    return outputs


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--worker-sha256", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker_sha256:
        path = Path.cwd() / "worker.pyz"
        if digest(path.read_bytes()) != args.worker_sha256:
            parser.error("worker fingerprint mismatch")
        replies = asyncio.run(exercise(Path.cwd(), path))
        args.output.write_text(json.dumps(dict(worker_sha256=args.worker_sha256, replies=replies)), encoding="utf8")
        return
    with TemporaryDirectory(prefix="sayu-vault-") as tmp:
        root = Path(tmp)
        payload = archive()
        path = root / "worker.pyz"
        path.write_bytes(payload)
        subprocess.run(
            [sys.executable, "-IB", "-X", "utf8", str(Path(__file__).resolve()),
             "--output", args.output.resolve(), "--worker-sha256", digest(payload)],
            cwd=root, env=isolated_env(root), check=True, timeout=120,
        )


if __name__ == "__main__":
    main()
