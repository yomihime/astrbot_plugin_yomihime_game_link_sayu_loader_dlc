"""Exercise native and built local AI media tools in separate offline processes."""

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[3]
if not __package__:
    sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "scripts")]

from contracts.support.paired_worker import compare  # noqa: E402
from contracts.support.native_contract import offline  # noqa: E402


def check_history():
    from importlib.util import find_spec
    from gsuid_core.ai_core.agent_run.support import prune_stale_chat_images as prune

    if find_spec("pydantic_ai") is None:
        from port_errors import Unsupported

        try:
            prune([])
        except Unsupported:
            return
        raise AssertionError("missing history SDK was not reported")

    from pydantic_ai.messages import BinaryContent, ImageUrl, ModelRequest, UserPromptPart

    image = BinaryContent(data=b"test", media_type="image/png")
    audio = BinaryContent(data=b"sound", media_type="audio/wav")
    older = UserPromptPart(content=[image, audio, ImageUrl(url="data:image/png;base64,AA==")])
    recent = UserPromptPart(content=[image, image])
    notice = UserPromptPart(content="[框架·任务完成] done")
    history = [ModelRequest(parts=[part]) for part in (older, recent, notice)]
    initial = older.content
    assert prune(history) == 0 and older.content is initial
    recent.content.append(image)
    assert prune(history) == 2 and older.content == ["[前轮图片已省略，如需复查请调 read_image]", audio]
    assert recent.content == [image] * 3
    assert prune(history, max_inline_images=0, immediate_prune_image_threshold=2) == 3
    assert prune(history) == 0


async def exercise(side, worker):
    sys.addaudithook(offline)
    from contracts.ai.ai_media_cases import check_media

    if side == "native":
        sys.path.insert(0, str(Path.cwd()))
        check_history()
        return await check_media(None)
    sys.path.insert(0, str(worker))
    import sayu_compat
    from plugin_runtime import PluginRuntime

    data, source = Path.cwd() / "data", Path.cwd() / "plugins"
    (source / "MediaProbe").mkdir(parents=True)
    (source / "MediaProbe/__init__.py").touch()
    sayu_compat.install("MediaProbe", "", data, source_root=source)
    runtime = PluginRuntime(data)
    runtime.install(source, "MediaProbe")
    check_history()
    return await check_media(runtime)


if __name__ == "__main__":
    compare(__file__, exercise, __doc__)
