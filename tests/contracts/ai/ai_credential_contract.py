"""Exercise private MCP binding, revocation and masking in separate offline processes."""

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[3]
if not __package__:
    sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "scripts")]

from contracts.support.paired_worker import compare  # noqa: E402
from contracts.support.native_contract import offline  # noqa: E402


async def exercise(side, worker):
    sys.addaudithook(offline)
    from contracts.ai.ai_credential_cases import native, loader

    if side == "native":
        sys.path.insert(0, str(Path.cwd()))
        return await native()
    sys.path.insert(0, str(worker))
    return await loader()


if __name__ == "__main__":
    compare(__file__, exercise, __doc__, optional={
        "bindings": ("cryptography", "cryptography unavailable"),
    })
