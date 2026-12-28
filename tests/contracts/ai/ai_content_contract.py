"""Exercise native and built local AI content adapters in separate offline processes."""

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[3]
if not __package__:
    sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "scripts")]

from contracts.support.paired_worker import compare  # noqa: E402
from contracts.support.native_contract import offline  # noqa: E402


def probes(script="tests/contracts/ai/ai_content_contract.py"):
    return (
        ("ai_core.utils", script, (
            "SILENCE_MARKERS extract_json_from_text send_chat_result prepare_media_payload sanitize_error_for_user"
        )),
        ("ai_core.delivery", script, (
            "send_chat_result bubble_pause _parse_at_segments _strip_redundant_bare_at _ensure_at_trailing_space"
        )),
        ("ai_core.delivery_present", script, (
            "_normalize_html_linebreaks _strip_persona_markdown _split_speech_and_artifacts"
        )),
        ("ai_core.control.policy_ring", script, "SettleRingInput SettleRingOutcome run_settle_policy_ring"),
        ("ai_core.planning.handle_resolver", script, (
            "ResolvedHandle handle_kind_of resolve_handle format_resolved joined_kbdoc"
        )),
        ("ai_core.planning.tool_output_store", script, (
            "AIToolOutputRecord AIToolOutputRecord.get_by_id AIToolOutputRecord.get_by_hash "
            "AIToolOutputRecord.list_recent AIToolOutputRecord.search"
        )),
        ("ai_core.planning.tool_output_tools", script, "read_handle list_persisted_outputs grep_persisted_outputs"),
        ("ai_core.cognition.hub", script, "attach_article_to_hub"),
        ("ai_core.buildin_tools.cognition_write", script, "attach_article"),
        ("ai_core.buildin_tools.avatar_tools", script, "get_user_avatar"),
        ("ai_core.buildin_tools.image_finder", script, (
            "ImageCandidate FoundImage remote_image_candidate size_acceptable parse_so360_payload "
            "normalize_image plugin_image_matches format_found format_found_for_chat "
            "search_and_verify_images find_images search_web_images"
        )),
        ("ai_core.buildin_tools.image_reader", script, "wants_self_visual visible_when_read_image read_image"),
        ("ai_core.buildin_tools.video_reader", script, "sniff_video_mime resolve_video_bytes read_video"),
    )


async def exercise(side, worker):
    sys.addaudithook(offline)
    from contracts.ai.ai_content_cases import check_content

    if side == "native":
        sys.path.insert(0, str(Path.cwd()))
        return await check_content(None)
    sys.path.insert(0, str(worker))
    import sayu_compat
    from plugin_runtime import PluginRuntime

    data, source = Path.cwd() / "data", Path.cwd() / "plugins"
    (source / "ContentProbe").mkdir(parents=True)
    (source / "ContentProbe/__init__.py").touch()
    sayu_compat.install("ContentProbe", "", data, source_root=source)
    runtime = PluginRuntime(data)
    runtime.install(source, "ContentProbe")
    try:
        return await check_content(runtime)
    finally:
        await runtime.stop()


if __name__ == "__main__":
    compare(__file__, exercise, __doc__, optional={
        "direct": ("pydantic_ai", "sdk unavailable"),
        "repair": ("json_repair", "sdk unavailable"),
    })
