"""Pinned local AI replies, persisted output handles and media readers."""

import ast

from sayu_build.ai.media import PRELUDE, _function, _guard, _source, _until
from sayu_build.reference import COMMIT

DIGESTS = {
    "planning/tool_output_tools.py": "88d933d96fca083662755e5d5f3ced84f4875244a57e1ecd2562366714a2923f",
    "planning/tool_output_store.py": "13eef9420755b61c810fa3004e58bba96a00713dfd1c1ebdb36cef1eda514e9a",
    "planning/tool_output_helper.py": "7d7407a64d84478148f543436a1cd653ca8a52d1fa0b5d48ff4143a0b10b92ee",
    "planning/handle_resolver.py": "f76db78d6c8a4d95cecf8721483548dbb3289a458b6d7d58643227f5efec9df0",
    "buildin_tools/cognition_write.py": "01e6950ba78dab4666e6209aa71e879b764d0db058e2a95bb215f326e5e83f55",
    "cognition/hub.py": "4797dd9565ffacc9435931b91dbffb7b66fcbd0e803f11ab4fa7469e8c30847a",
    "buildin_tools/avatar_tools.py": "3121455e10df7fc23967b37b72fc910250e2fc82e478f4900334d9f1bb70415a",
    "buildin_tools/image_finder.py": "11a188e3d02ad4e404034f3bb1bd8993e4753ea923357a6ff26484c4f8ab646b",
    "buildin_tools/image_reader.py": "d552205846d7b68dc8d6679116edac7d1a0e0eb612194a36a135ada016db0ffa",
    "buildin_tools/video_reader.py": "9bd740067dad20bc8e7cd33aa662c4d5df3e79cff9f40bbcdbfeb7a0db483e2b",
}


def _utils(data, declarations):
    tree = ast.parse(declarations(data, """
import re, json
from .delivery import send_chat_result
from .multimodal.payload import prepare_media_payload
from .agent_errors import sanitize_error_for_user
from .protocol_text import _find_json_span
""", "extract_json_from_text"))
    fn = _function(tree, "extract_json_from_text")
    repair = [node for node in fn.body if isinstance(node, ast.For)][1]
    index = fn.body.index(repair)
    fn.body[index:index] = ast.parse("""
try:
    from json_repair import repair_json
except ImportError as exc:
    raise _Unsupported("repairing malformed JSON requires json_repair") from exc
""").body
    tree.body.extend(n for n in ast.parse(data).body if ast.unparse(n).startswith("__all__ ="))
    return tree


def add_content_api(files, digests, declarations):
    for name, builder in (
        ("utils.py", _utils),
        ("planning/tool_output_store.py", _output_store),
        ("planning/tool_output_helper.py", _output_decisions),
        ("planning/handle_resolver.py", _resolver),
        ("planning/tool_output_tools.py", _output_tools),
        ("cognition/hub.py", _hub),
        ("buildin_tools/cognition_write.py", _article),
        ("buildin_tools/avatar_tools.py", _avatar),
        ("buildin_tools/image_finder.py", _finder),
        ("buildin_tools/image_reader.py", _image),
        ("buildin_tools/video_reader.py", _video),
    ):
        data = _source("ai_core/" + name, DIGESTS.get(name) or digests[name])
        source = _guard(builder(data, declarations))
        key = "plugin_ai_resources/" + name
        notice = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt.\n"
        files[key] = files.get(key, notice.encode()) + b"\n" + source.encode()
        compile(files[key], name, "exec")



def _finder(data, declarations):
    tree = ast.parse(declarations(data, PRELUDE + """
import asyncio, hashlib, html, json, re, httpx2
from pathlib import Path
from typing import TypedDict
from io import BytesIO
from dataclasses import dataclass
from PIL import Image, ImageOps, UnidentifiedImageError
from gsuid_core.pool import to_thread
from ..configs.ai_config import ai_config
from .html_render_tools import has_transparency
from plugin_ai.planning import checked_payload
from plugin_image_tools import _pixels
""", """
SOURCE_PLUGIN SOURCE_TAVILY SOURCE_FIRECRAWL SOURCE_SO360 IMAGE_SOURCES _MAX_QUERIES _MAX_PER_QUERY
_MAX_SIDE _MIN_SHORT_SIDE _MIN_LONG_SIDE _MIN_ASPECT _MAX_ASPECT _MAX_DOWNLOAD_BYTES _DOWNLOAD_CONCURRENCY
_PLUGIN_MIN_SCORE _TAG_RE _QUERY_SPLIT_RE ImageCandidate FoundImage _NormalizedImage _clean_title _int_field
_str_field remote_image_candidate size_acceptable parse_so360_payload normalize_image _read_local
_normalize_in_thread plugin_image_matches _payload_text _plugin_candidates _Verifier _configured_sources
_orientation format_found format_found_for_chat search_and_verify_images find_images search_web_images
"""))
    block = next(n for n in _function(tree, "normalize_image").body if isinstance(n, ast.Try))
    block.body[1:1] = ast.parse("_pixels(im.size)").body
    read = _function(tree, "_read_local")
    read.decorator_list = []
    read.body[0] = ast.parse("p = checked_payload(path)").body[0]
    verify = _function(_function(tree, "_Verifier"), "verify")
    branch = verify.body[0].body[0]
    branch.body = ast.parse("norm = await self._accept(_read_local(cand.path))").body
    branch.orelse = _unavailable("online image search requires a network provider")
    search = _function(tree, "search_and_verify_images")
    # Do not share the native URL cache between actors. The plugin catalogue
    # can only provide files checked inside the active task's own workspace.
    search.body = _until(search, "async with") + ast.parse("""
if any(source != SOURCE_PLUGIN for source in sources):
    raise _Unsupported("online image search requires an authorized image provider")
verifier = _Verifier(None)
results = []
for q in cleaned:
    found = []
    candidates = await _plugin_candidates(q, need)
    for candidate in candidates:
        match = await verifier.verify(candidate)
        if match is not None:
            found.append(match)
        if len(found) >= need:
            break
    results.append((q, found))
return results, ""
""").body
    return tree


def _image(data, declarations):
    from sayu_build.ai.media import DIGESTS as media

    sender = _source("ai_core/buildin_tools/message_sender.py", media["message_sender"])
    helpers = declarations(sender, PRELUDE + """
import asyncio, re
from ..content_guard import wrap_untrusted
from .visibility import VisibilityScanCtx, context_has_image
from ..multimodal.animated_frames import render_animation_sheets
from plugin_ai.planning import checked_payload
from plugin_ai.content import check_reader
try:
    from pydantic_ai import ImageUrl, BinaryContent, ToolReturn
except ImportError:
    pass
from gsuid_core.utils.image.image_io import (
    sniff_image_mime, unwrap_image_url, bytes_to_data_uri, not_image_error_message,
    decode_data_or_base64_uri as _decode_data_or_base64_uri,
    to_provider_image_content, image_bytes_to_provider_part, slice_large_image_for_vision,
)
""", "_looks_like_image_bytes _is_textish_mime _resolve_kanban_artifact")
    tree = ast.parse(declarations(data, helpers.decode(), """
_NON_IMAGE_SUFFIXES _not_image_error _bytes_to_data_uri _resolve_raw_image_bytes _resolve_image_to_url
_current_task_route _current_model_supports_image _current_provider _current_persona_name _SELF_LOOK_RE
wants_self_visual _self_visual_note visible_when_read_image _mark_image_id_read _schedule_digest_backfill
_IMAGE_MEME_NOTE _build_direct_image_return read_image
"""))
    art = _function(tree, "_resolve_kanban_artifact")
    path = next(n for n in art.body if ast.unparse(n).startswith("if art.payload_path:"))
    path.body[0] = ast.parse("p = checked_payload(art.payload_path)").body[0]
    path.body[2] = ast.parse("data = await asyncio.to_thread(checked_payload(p).read_bytes)").body[0]
    raw = _function(tree, "_resolve_raw_image_bytes")
    next(n for n in raw.body if ast.unparse(n).startswith("if raw.startswith('res_')")).body.pop(0)
    get = next(n for n in raw.body if isinstance(n, ast.Try))
    get.body[:0] = ast.parse("if RM.has(raw): require_local_image(RM, raw)").body
    digest = _function(tree, "_schedule_digest_backfill")
    digest.body = _until(digest, "from gsuid_core.ai_core.memory.ingestion") + ast.parse("""
from ..gate import is_ai_enabled
if is_ai_enabled() and image_id.strip().startswith("img_"):
    raise _Unsupported("background image memory requires host authorization")
""").body
    visual = _function(tree, "_self_visual_note")
    visual.body = _until(visual, "from gsuid_core.ai_core.persona.appearance") + _unavailable(
        "visual persona matching requires a private appearance index")
    direct = _function(tree, "_build_direct_image_return")
    # A refused optional backfill or appearance lookup must not mark the
    # image as seen. The image_io conversions already checked for the SDK.
    mark = direct.body.pop(1)
    direct.body.insert(-1, mark)
    fn = _function(tree, "read_image")
    fn.body[1:1] = ast.parse("if unwrap_image_url(image_id).startswith('res_'): check_reader(ctx)").body
    fn.body = _until(fn, "from gsuid_core.ai_core.history_compact") + _unavailable(
        "image understanding requires an authorized model")
    branch = next(n for n in fn.body if ast.unparse(n).startswith("if not disable_direct"))
    branch.body[-1].orelse = []
    fn.body[fn.body.index(branch):fn.body.index(branch)] = ast.parse("""
if http_url is not None:
    raise _Unsupported("external image injection requires an authorized media source")
""").body
    return tree


def _video(data, declarations):
    tree = ast.parse(declarations(data, PRELUDE + """
from typing import TYPE_CHECKING
from .visibility import context_has_video
from ..multimodal.payload import VIDEO_MAX_MB, fetch_video_bytes
if TYPE_CHECKING:
    from ..gs_agent import GsCoreAIAgent
try:
    from pydantic_ai import ToolReturn
    from pydantic_ai.messages import UserContent
except ImportError:
    pass
""", "sniff_video_mime resolve_video_bytes _agent_for_session load_video_for_agent read_video"))
    fetch = _function(tree, "resolve_video_bytes")
    get = next(n for n in fetch.body if isinstance(n, ast.Try))
    get.body[:0] = ast.parse("if RM.has(raw): require_local_image(RM, raw)").body
    load = _function(tree, "load_video_for_agent")
    # A local video may be parsed, but never pass a URL or binary on to a
    # caller-provided inference agent.
    local = _until(load, "video = BinaryContent")
    load.body = [load.body[0], *local[len(_until(load, "data, err =")):]] + _unavailable(
        "video injection requires an authorized model")
    return tree


def _output_store(data, declarations):
    from sayu_build.ai.tool_output import output_store

    return output_store(data, declarations)


def _output_decisions(data, declarations):
    from sayu_build.ai.tool_output import output_helper

    return output_helper(data, declarations)


def _unavailable(reason):
    return ast.parse(f"raise _Unsupported({reason!r})").body


def _resolver(data, declarations):
    tree = ast.parse(data)
    tree.body = [n for n in tree.body if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                 or n.name in {"handle_kind_of", "_mime_for_tool_output", "_from_tool_output", "_from_artifact",
                               "_from_knowledge", "_plugin_article_text", "joined_kbdoc", "_kbdoc_pieces",
                               "_kbdoc_article_text", "kbdoc_char_offsets", "resolve_thread_handle", "resolve_episode_handle",
                               "_resolve_artifact_by_id", "resolve_handle", "format_resolved"}]
    # The low-level resolver is public as well as reachable via read_handle.
    # A caller-supplied viewer cannot extend a delivery's read grant.
    for kind, row in (("thread", "th"), ("episode", "ep")):
        resolve = _function(tree, f"resolve_{kind}_handle")
        lookup = next(i for i, stmt in enumerate(resolve.body)
                      if isinstance(stmt, ast.Assign) and ast.unparse(stmt.targets[0]) == row)
        resolve.body[lookup:lookup] = ast.parse("""
from plugin_ai.bulk import exact
from plugin_ai.store import owner
if viewer_user_id and viewer_user_id.strip() != owner().actor:
    raise _Unsupported("memory viewer belongs to another user")
""").body
        missing = next(i for i, stmt in enumerate(resolve.body)
                       if isinstance(stmt, ast.If) and ast.unparse(stmt.test) == f"{row} is None")
        resolve.body[missing+1:missing+1] = ast.parse(f"exact([{row}.scope_key])").body
    fn = _function(tree, "resolve_handle")
    for node in fn.body:
        if not isinstance(node, ast.If):
            continue
        test = ast.unparse(node.test)
        if test == "hid.startswith('note:')":
            node.body[2].body = _unavailable("private notes require an authorized note store")
    return tree


def _output_tools(data, declarations):
    tree = ast.parse(declarations(data, PRELUDE + """
from datetime import datetime, timedelta
from plugin_ai.content import check_reader
from ..control.delegation import load_delegation, format_delegation, is_delegation_handle
from .handle_resolver import ResolvedHandle, resolve_handle, format_resolved, resolve_thread_handle, resolve_episode_handle
from .tool_output_store import AIToolOutputRecord, load_payload_text
""", """
_owner_scope _require_owner _tool_output_access_allowed _handle_access_allowed _line
_SHORT_HANDLE_DIRECT_CHARS _extract_query_snippets _read_single_handle read_handle
list_persisted_outputs grep_persisted_outputs
"""))
    auth = _function(tree, "_handle_access_allowed")
    auth.body = [n for n in auth.body if not (isinstance(n, ast.If) and
                 ast.unparse(n.test) == "resolved.source == 'note'")]
    fn = _function(tree, "_read_single_handle")
    fn.body[:0] = ast.parse("check_reader(ctx)").body
    owner = _function(tree, "_require_owner")
    owner.body[-1:-1] = ast.parse("check_reader(ctx)").body
    return tree


def _hub(data, declarations):
    tree = ast.parse(declarations(data, "", "attach_article_to_hub"))
    fn = _function(tree, "attach_article_to_hub")
    fn.body = [n for n in _until(fn, "as_of =") if not isinstance(n, ast.ImportFrom)]
    fn.body += _unavailable("publishing a public knowledge article requires a host knowledge grant")
    return tree


def _article(data, declarations):
    return ast.parse(declarations(data, PRELUDE, "attach_article"))


def _avatar(data, declarations):
    tree = ast.parse(declarations(data, PRELUDE + """
import httpx2
from PIL import Image
from gsuid_core.utils.image.convert import convert_img
from gsuid_core.utils.image.image_tools import get_event_avatar
""", "_resolve_avatar_image get_user_avatar"))
    fn = _function(tree, "_resolve_avatar_image")
    fn.body = _until(fn, "if is_self:") + ast.parse("""
if is_self:
    if (ev.bot_id == "qqgroup" or ev.bot_id == "onebot" and (ev.at or not ev.sender)
            or str((ev.sender or {}).get("avatar") or "").startswith("http")):
        raise _Unsupported("external avatar retrieval requires an authorized source")
    return await get_event_avatar(ev)
if ev.bot_id in {"onebot", "qqgroup"} or str(target_user_id).isdigit():
    raise _Unsupported("external avatar retrieval requires an authorized source")
return None
""").body
    return tree
