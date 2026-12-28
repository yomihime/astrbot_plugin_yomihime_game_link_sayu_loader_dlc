"""Exercise native and built local AI media adapters in separate offline processes."""

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[3]
if not __package__:
    sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "scripts")]

from contracts.support.paired_worker import compare  # noqa: E402
from contracts.support.native_contract import offline  # noqa: E402


async def exercise(side, worker):
    sys.addaudithook(offline)
    from contracts.ai.ai_multimodal_cases import check_multimodal

    if side == "native":
        sys.path.insert(0, str(Path.cwd()))
        return await check_multimodal(None)
    sys.path.insert(0, str(worker))
    import sayu_compat
    from plugin_runtime import PluginRuntime

    data, source = Path.cwd() / "data", Path.cwd() / "plugins"
    (source / "MultimodalProbe").mkdir(parents=True)
    (source / "MultimodalProbe/__init__.py").touch()
    sayu_compat.install("MultimodalProbe", "", data, source_root=source)
    runtime = PluginRuntime(data)
    runtime.install(source, "MultimodalProbe")
    try:
        return await check_multimodal(runtime)
    finally:
        await runtime.stop()


if __name__ == "__main__":
    compare(__file__, exercise, __doc__, optional={
        "messages": ("pydantic_ai", "sdk unavailable"),
        "markdown": ("markdownify", "sdk unavailable"),
    })
