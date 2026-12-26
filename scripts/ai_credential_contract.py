"""Exercise private MCP binding, revocation and masking in separate offline processes."""

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "tests")]
from paired_worker import compare  # noqa: E402
from native_contract import offline  # noqa: E402


async def exercise(side, worker):
    sys.addaudithook(offline)
    from ai_credential_cases import native, loader

    if side == "native":
        sys.path.insert(0, str(Path.cwd()))
        return await native()
    sys.path.insert(0, str(worker))
    return await loader()


if __name__ == "__main__":
    compare(__file__, exercise, __doc__, optional={
        "bindings": ("cryptography", "cryptography unavailable"),
    })
