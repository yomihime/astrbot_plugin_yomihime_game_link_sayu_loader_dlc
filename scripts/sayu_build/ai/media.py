"""Build only the local AI media paths, with no model, HTTP or plan runtime."""

import ast

from current_reference import COMMIT, REFERENCE
from sayu_build.sign import verified_source

DIGESTS = {
    "html_render_tools": "36775945bf23012d6a6b99fc6f78a14da2ac37b7e668052d57ec72ab3b1ebe45",
    "render_kit": "bf3fab6525014fa37f20811f6fc54a787a87e25be225996f55641236161b76e7",
    "meme_tools": "9e732512f7dedfe5f11d04a1e7c186d52f2fa3c3f6fdd4139eee9c952720d942",
    "rag_search": "a0b92e9f868aaad5fb87cc854c6cf419fce925823eae2167140d3ae1ff60fc33",
    "message_sender": "4d85e14995d5db9760cd2e07b028a628b69d73c2f12678784bc60658f2cf21ad",
}
CSS = "5ce2f940805f61fa17a87dd910063f0ca148716504b986a49b8a136c80d8ea7a"
OBSERVER = "7939e37edda37a2f1b004d30bba486224c5db4d4573214ab013f9fa4c9a54562"
MEME_CONFIG = "29d9ed2d1ffb082074e7761a744900ae3696b48f96a9cb150efad05093520a46"
PRESENT = "e07137ab40d0facadb48a1e8167cc1035f1ad4dd62eb2d85a435cfb17c1aac4f"

PRELUDE = """from __future__ import annotations
from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.models import Event, Message
from gsuid_core.segment import MessageSegment
from gsuid_core.ai_core.models import ToolContext
from gsuid_core.ai_core.register import ai_tools
from gsuid_core.ai_core.buildin_tools.visibility import visible_to_capability_only
from gsuid_core.utils.resource_manager import RM, ResourceNotFoundError
from plugin_ai.media import require_tool_reply, require_local_image, require_inline_images
from typing import Literal, Dict, Tuple, Mapping, Optional, List, Sequence, Union
try:
    from pydantic_ai import RunContext
except ModuleNotFoundError:
    pass
"""


def _source(path, digest):
    return verified_source(REFERENCE, "gsuid_core/" + path, digest, commit=COMMIT).decode("utf8")


def _function(tree, name):
    return next(n for n in tree.body if getattr(n, "name", None) == name)


def _until(fn, prefix):
    end = next(i for i, n in enumerate(fn.body) if ast.unparse(n).startswith(prefix))
    return fn.body[:end]


def _render(data):
    css = _source("utils/html_render/markdown_dark.css", CSS).replace("\r\n", "\n")
    # Cover markup normalization, card templates, PII handling and inline
    # compression. Drop the URL/Iconify clients and the planning store entirely.
    tree = ast.parse(PRELUDE + """
import re, json, base64, datetime
from gsuid_core.ai_core.control.lines import MAX_RENDERS_PER_TASK
from gsuid_core.ai_core.buildin_tools.chart_svg import resolve_chart_placeholders
from gsuid_core.ai_core.buildin_tools.render_kit import PHOTO_LAYOUTS, page_layout, inject_render_kit
from plugin_ai.media import render_markdown
""" + f"_MD_CSS = {css!r}")
    for n in ast.parse(data).body:
        if isinstance(n, (ast.Assign, ast.AnnAssign)):
            key = ast.unparse(n.target if isinstance(n, ast.AnnAssign) else n.targets[0])
            if not key.startswith(("_ICON", "_EMBED_HTTP", "_EMBED_USER", "_TRANSPARENT", "_CacheV",
                                   "_MD_CSS_PATH", "_RENDER_OK_HANDLE", "_AUTO_EMBED_CONCURRENCY")):
                tree.body.append(n)
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name not in {
            "_summary_for_render", "_register_image_artifact", "_put_bounded", "_download_url_bytes",
            "_iconify_url", "_normalize_icon_name", "_render_iconify_svg", "_fallback_icon_svg",
            "_prefetch_iconify_batch", "_resolve_embed_source_bytes",
        }:
            tree.body.append(n)
    send = _function(tree, "_try_send_image")
    # The native fallback to a Kanban artifact is unavailable. Do not turn a
    # rejected send into a rendered byte response as if it had no bot.
    send.body = _until(send, "try:") + ast.parse("require_tool_reply(ctx)").body + send.body[-1].body
    finish = _function(tree, "_finish_image")
    quota = next(n for n in finish.body if ast.unparse(n).startswith("emit_key ="))
    finish.body = (
        ast.parse("""
if not image_bytes:
    raise _Unsupported('renderer produced no image')
from gsuid_core.ai_core.planning.runtime import get_plan_context
if get_plan_context() is not None:
    raise _Unsupported('planned render delivery requires a host artifact store')
image_bytes = _ensure_opaque_image_bytes(image_bytes)
task_id = ""
""").body
        + _until(finish, "if not ctx.deps.allow_user_outbound")[finish.body.index(quota):]
        + ast.parse("""
if await _try_send_image(ctx, image_bytes):
    _mark_render_emitted(emit_key)
    return _RENDER_OK_SENT.format(kb=len(image_bytes) // 1024)
return image_bytes
""").body
    )
    uri = _function(tree, "_source_to_data_uri")
    uri.args.kwonlyargs.pop()
    uri.args.kw_defaults.pop()
    uri.body = ast.parse("""
require_local_image(RM, source)
data = await RM.get(source)
from gsuid_core import _media_scope
_media_scope.check_image(data)
mime = _sniff_image_mime(data)
""").body + uri.body[3:]
    embed = _function(tree, "_auto_embed_html_images")
    idx = next(i for i, n in enumerate(embed.body) if getattr(n, "name", None) == "_repl_img")
    embed.body = ast.parse("""
resolved = {}
for src in _collect_auto_embed_sources(html):
    uri, error = await _source_to_data_uri(src)
    if not uri:
        raise _Unsupported(error or "image could not be embedded")
    resolved[src] = uri
""").body + embed.body[idx:]
    for n in ast.walk(tree):
        if isinstance(n, ast.Try):
            for i, statement in enumerate(n.body):
                if ast.unparse(statement).startswith("image_bytes = await render_html_to_bytes("):
                    n.body.insert(i, ast.parse("require_inline_images(html)").body[0])
                    break
    md = _function(tree, "render_markdown_to_image")
    block = next(n for n in md.body if isinstance(n, ast.Try))
    block.body = [n for n in block.body if not (
        isinstance(n, ast.ImportFrom) and n.module == "gsuid_core.utils.html_render"
    )]
    call = next(n for n in ast.walk(block) if isinstance(n, ast.Call) and ast.unparse(n.func) == "render_md_to_bytes")
    call.func.id = "render_markdown"
    style = next(k for k in call.keywords if k.arg == "css_path")
    style.arg, style.value.id = "css", "_MD_CSS"
    return tree


def _meme(data, declarations):
    config = _source("ai_core/meme/config.py", MEME_CONFIG)
    observer = _source("ai_core/meme/observer.py", OBSERVER)
    prelude = declarations(config, PRELUDE, "MEME_MAX_FILE_KB").decode()
    prelude = declarations(observer, prelude + """
from gsuid_core.utils.image.image_io import sniff_image_mime, decode_data_or_base64_uri
""", "_MAX_BASE64_SOURCE_CHARS _extract_image_urls _materialize_image_source").decode()
    tree = ast.parse(declarations(data, prelude, """
_collect_event_image_payloads collect_meme _get_persona_for_event search_meme record_meme
"""))
    materialize = _function(tree, "_materialize_image_source")
    materialize.body = _until(materialize, "if raw.startswith(('http://") + ast.parse("""
raise _Unsupported("remote meme collection requires a host transport")
""").body
    payloads = _function(tree, "_collect_event_image_payloads")
    payloads.body = [n for n in payloads.body if not (
        isinstance(n, ast.ImportFrom) and n.module.endswith("meme.observer")
    )]
    read = next(n for n in _function(payloads, "_append_rm_id").body if isinstance(n, ast.Try))
    read.body.insert(0, ast.parse("require_local_image(RM, rid)").body[0])
    collect = _function(tree, "collect_meme")
    collect.body = [n for n in _until(collect, "collected_pack =") if not isinstance(n, ast.ImportFrom)]
    collect.body += ast.parse('raise _Unsupported("meme collection requires an authorized tagger")').body
    search = _function(tree, "search_meme")
    start = next(i for i, n in enumerate(search.body) if ast.unparse(n).startswith("pack_ids:"))
    search.body[start:start] = ast.parse("""
from plugin_ai.meme_files import check_message
check_message(ev)
from gsuid_core.ai_core.meme.config import meme_config
from gsuid_core.ai_core.meme.library import MemeLibrary
""").body
    record = _function(tree, "record_meme")
    index = next(i for i, n in enumerate(record.body) if ast.unparse(n).startswith("scope_key ="))
    record.body[index:index] = ast.parse("""
from plugin_ai.meme_files import check_message
check_message(ev, write=True)
""").body
    return tree


def _sender(data, declarations):
    """Retain the native input, speech, throttle, safety, and settlement gates."""
    from sayu_build.ai.package import DIGESTS as ai_digests
    from sayu_build.ai.planning import DIGESTS as planning_digests

    prelude = declarations(_source("ai_core/delivery.py", ai_digests["delivery.py"]), PRELUDE + """
import re
from gsuid_core.bot import Bot
from gsuid_core.ai_core.control.lines import CODE_SPAN_RE, CODE_FENCE_RE
from gsuid_core.ai_core.inbox.turn import current_turn
from plugin_ai.media import plain_speech
""", "_ERROR_OUTPUT_RE")
    prelude = declarations(_source("ai_core/delivery_present.py", PRESENT), prelude.decode(), """
_looks_like_tool_table _strip_persona_markdown _MARKDOWN_IMAGE_DEFAULT_CEILING _code_fence_ratio
_should_render_markdown_image _HTML_BR_RE _normalize_html_linebreaks
""")
    policy = "agent_run/speech_policy.py"
    prelude = declarations(_source("ai_core/" + policy, planning_digests[policy]), prelude.decode(), "non_master_title")
    tree = ast.parse(declarations(data, prelude.decode(), """
PER_TURN_SEND_MESSAGE_LIMIT _PER_TURN_SEND_MESSAGE_COUNT _get_send_throttle_key clear_turn_send_throttle
_IMAGE_LIKE_PREFIXES _normalize_image_ids filter_outbound_media_safety _load_image_segments _send_media_with_label
_settle_delivery_image_ids _build_tool_delivery_metadata _refuse_outbound send_message_by_ai
"""))
    # All inputs are local handles or inline image bytes. No Kanban claims,
    # URL retrieval, artifact copies or uploads are involved.
    load = _function(tree, "_load_image_segments")
    loop = next(n for n in load.body if isinstance(n, ast.For))
    loop.body = [ast.parse("require_local_image(RM, img_id)").body[0], loop.body[0], loop.body[-1]]
    label = _function(tree, "_send_media_with_label")
    imports = next(n for n in label.body if isinstance(n, ast.ImportFrom))
    imports.names = [n for n in imports.names if n.name != "ensure_outbound_topic_from_artifact"]
    label.body = [n for n in label.body if not isinstance(n, ast.For)]
    fn = _function(tree, "send_message_by_ai")
    original_try = next(n for n in fn.body if isinstance(n, ast.Try))
    fn.body = _until(fn, "occupied_res_ids:")
    speech = next(n for n in fn.body if ast.unparse(n).startswith("if text:"))
    for n in ast.walk(speech):
        if isinstance(n, ast.ImportFrom) and n.module.endswith("speech_policy"):
            n.names = [a for a in n.names if a.name != "non_master_title"]
        if isinstance(n, ast.If):
            # There is no model session logger to store rejected speech.
            n.body = [s for s in n.body if not ast.unparse(s).startswith("_note_send_block(")]
    fn.body.extend(ast.parse("""
turn = current_turn()
if turn and turn.superseded:
    return "用户已重跑命令并成功，本次补充发送已取消，请直接输出 <SILENCE>。"
require_tool_reply(ctx, target_id)
if video_id or audio_id or target_file_ids:
    raise _Unsupported("AI audio, video and files require a host attachment grant")
if extra.get("mention_names") or any(str(item.user_id) != target_id for item in tool_ctx.events_by_seq.values()):
    raise _Unsupported("multi-speaker delivery requires a host inbox")
failed_notes = []
settled_ids = []
media_parts, loaded = await _load_image_segments(
    target_image_ids, ev=ev, extra=extra, occupied_res_ids=[], settled_ids=settled_ids,
    failed_notes=failed_notes, allow_direct_url=True, register_kanban_copy=False,
)
before = list(loaded)
media_parts, success_img_ids = await filter_outbound_media_safety(ev, media_parts, loaded)
settled_ids.extend(i for i in before if i not in success_img_ids)
_settle_delivery_image_ids(extra, settled_ids)
at_uid = extra.get("at_user_id") or None
meta = _build_tool_delivery_metadata(ev, at_uid)
registry = extra.get("run_sent_texts")
if text and isinstance(registry, set) and text.strip() in registry:
    text = ""
if not media_parts and not text:
    if failed_notes:
        return ";\\n".join(failed_notes)
    raise _Unsupported("AI delivery suppressed by duplicate or media safety checks")
if text:
    from gsuid_core.ai_core.agent_run.speech_policy import note_user_replied
    source = _normalize_html_linebreaks(plain_speech(text, _ERROR_OUTPUT_RE))
    if _should_render_markdown_image(source):
        raise _Unsupported("long AI text requires the host presentation pipeline")
    bubble = re.sub(r"[ \\t]{2,}", " ", _strip_persona_markdown(source))
    bubble = re.sub(r"^[，。！？\\s]+|[，。！？\\s]+$", "", bubble)
    if not bubble:
        raise _Unsupported("AI speech contains no user-visible text")
    message = [MessageSegment.text(bubble)]
    if at_uid:
        message.insert(0, MessageSegment.at(at_uid))
    await require_tool_reply(ctx, target_id).send(message, extra_metadata=meta)
    if isinstance(registry, set):
        registry.add(text.strip())
    order = extra.get("run_sent_order")
    if isinstance(order, list) and text.strip() not in order:
        order.append(text.strip())
    note_user_replied(extra, target_id)
    extra["direct_user_sent"] = True
    at_uid = None
if media_parts:
    from gsuid_core.ai_core.history_format import note_thread_handle
    await _send_media_with_label(require_tool_reply(ctx, target_id), extra, media_parts, success_img_ids,
                                 at_uid=at_uid, meta=meta)
    if success_img_ids:
        extra["image_sent_this_run"] = True
    _settle_delivery_image_ids(extra, success_img_ids)
    for image in success_img_ids:
        note_thread_handle(tool_ctx, image)
if turn:
    turn.tool_delivered = True
sent = True
success_file_names = []
file_failed_notes = []
""").body)
    fn.body.append(next(n for n in original_try.body if ast.unparse(n).startswith("if throttle_key is not None:")))
    result = next(n for n in original_try.body if ast.unparse(n).startswith("res_msg ="))
    fn.body.extend(original_try.body[original_try.body.index(result):])
    return tree


def _guard(tree):
    idx = int(ast.get_docstring(tree) is not None)
    while isinstance(tree.body[idx], ast.ImportFrom) and tree.body[idx].module == "__future__":
        idx += 1
    tree.body[idx:idx] = ast.parse("""
from gsuid_core.ai_core import check_active as _check_active, resume as _resume
from port_errors import Unsupported as _Unsupported
""").body
    for node in ast.walk(tree):
        if isinstance(node, ast.Await):
            node.value = ast.Call(func=ast.Name(id="_resume"), args=[node.value], keywords=[])
        if isinstance(node, ast.Try) and any(
            isinstance(n, ast.Name) and n.id in ("Exception", "ValueError")
            for h in node.handlers if h.type for n in ast.walk(h.type)
        ):
            node.handlers.insert(0, ast.ExceptHandler(type=ast.Name(id="_Unsupported"), body=[ast.Raise()]))
        if (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node in tree.body
                and (not node.name.startswith("_") or isinstance(node, ast.AsyncFunctionDef))):
            node.body.insert(int(ast.get_docstring(node) is not None), ast.parse("_check_active()").body[0])
    return ast.unparse(tree)


def add_media_api(files):
    from sayu_build.ai.package import _declarations

    for name, digest in DIGESTS.items():
        data = _source("ai_core/buildin_tools/" + name + ".py", digest)
        if name == "html_render_tools":
            tree = _render(data)
        elif name == "meme_tools":
            tree = _meme(data, _declarations)
        elif name == "rag_search":
            tree = ast.parse(_declarations(data, PRELUDE + "from gsuid_core.ai_core.rag import search_images",
                                           "search_image"))
        elif name == "message_sender":
            tree = _sender(data, _declarations)
        else:
            tree = ast.parse(data)
        source = _guard(tree)
        compile(source, name, "exec")
        notice = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt.\n"
        files[f"plugin_ai_resources/buildin_tools/{name}.py"] = (notice + source).encode()
