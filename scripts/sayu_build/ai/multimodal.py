"""Offline media conversion and URL checks from the reviewed GsCore sources."""

import ast

from current_reference import COMMIT, REFERENCE
from sayu_build.sign import verified_source


_SOURCES = {
    "multimodal/animated_frames.py": "68abda438403ff0dd3ae8e3f4ca7fd445c6d91fb54976625e2a5546e56dca411",
    "multimodal/payload.py": "a1218723b05dd34b0e4c5a7cc0f3af6419f9618aa7d7b1de2f05c6e37f9513f2",
    "multimodal/inbound_prepare.py": "409a533234121bb86723a0343950ce1b47bdd861eb48650217bb41f48c9b75c3",
    "multimodal/asr.py": "4c305b5133f673cba9798d928684f6ccff46b5251fa2d1f02dae94db95361207",
    "multimodal/video.py": "4ff1ab40f0319181d90792a0eaa370256cc9a6ea84abf4d6e2cc9c041aee16dc",
    "multimodal/document.py": "69a97e59835a63e8fffee38d1fdb2073731588bf504dbaea12b653e68764ded7",
    "multimodal/frame_extract.py": "ad1ccc591a1526f96d458968616ac4d91cca89c54f7a149b020a6e2a36cab643",
    "web_fetch/url_safety.py": "f11a8e4feba25ab83ce3bfccb5fd4b1f798e3416c9cb4818d803951bf2021601",
    "web_fetch/__init__.py": "7503f0bcd15a6fdafd8dee82b6be595cf2c15720b6555435d7a21ecade07adf2",
}


def _body(code):
    return ast.parse(code).body


def _at(fn, prefix):
    return next(i for i, stmt in enumerate(fn.body) if ast.unparse(stmt).startswith(prefix))


def _deny(fn, message):
    fn.body[int(ast.get_docstring(fn) is not None):] = _body(f"raise _Unsupported({message!r})")


def _video_model(tree, raw):
    """Bind the actual SDK subclass without requiring the SDK for pure codecs."""
    imports = [
        node for node in ast.parse(raw).body
        if isinstance(node, ast.ImportFrom)
        and node.module.split(".", 1)[0] in {"typing_extensions", "openai", "pydantic_ai"}
    ]
    model = next(node for node in tree.body if getattr(node, "name", "") == "OpenAIChatModelWithVideo")
    tree.body.remove(model)
    branches = _body("""
from importlib.util import find_spec as _find_spec
if _find_spec('pydantic_ai') is not None and _find_spec('openai') is not None:
    pass
else:
    def __getattr__(name):
        if name == 'OpenAIChatModelWithVideo':
            raise _Unsupported('the OpenAI video model requires PydanticAI and its OpenAI support')
        raise AttributeError(name)
""")
    # The native class maps video to typed SDK parts. The caller supplies its
    # own provider. No host account or default credential is passed to it.
    branches[-1].body = [*imports, model]
    for method in model.body:
        if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)):
            method.body.insert(int(ast.get_docstring(method) is not None), _body("_check_active()")[0])
    tree.body.extend(branches)


def provider_files(raw, name, declarations):
    """Keep wire formats and inline SDK content, with no implicit upload fallback."""
    prelude = """from __future__ import annotations
from collections.abc import Mapping
from typing import Literal, Protocol, TypedDict
from pydantic import JsonValue, TypeAdapter
from gsuid_core.i18n import t
from gsuid_core.logger import logger
"""
    if name.endswith("gemini_files.py"):
        tree = ast.parse(declarations(raw, prelude, """
GEMINI_FILE_URI_PREFIX is_gemini_file_uri upload_media_for_task upload_media_to_gemini __all__
"""))
    else:
        tree = ast.parse(declarations(raw, prelude, """
INLINE_VIDEO_MAX_BYTES _VIDEO_EXT VideoDeliveryMode OpenAIVideoInputFormat OpenAIVideoHow
OpenAIChatVideoFileBody OpenAIChatVideoFilePart OpenAIChatVideoUrlPart _EXTRA_ADAPTER
parse_video_part_extra openai_chat_video_url_part OpenAIFileCreated OpenAIFilesResource
OpenAIFilesClient video_delivery_mode video_filename openai_chat_inline_video_part
openai_chat_uploaded_video_part upload_openai_video_file video_bytes_to_openai_content
openai_files_client_from_model _as_chat_file_part OpenAIChatModelWithVideo __all__
"""))
        _video_model(tree, raw)
    for fn in tree.body:
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if fn.name in ("upload_media_to_gemini", "upload_openai_video_file"):
            _deny(fn, "external media uploads require a host transport")
        elif fn.name == "upload_media_for_task":
            # Preserve the upstream route check without resolving provider secrets.
            fn.body = [fn.body[0]] + _body("""
from gsuid_core.ai_core.configs.models import get_config_name_for_task, parse_provider_config_name
""") + fn.body[_at(fn, "full_name ="):_at(fn, "base_url,")] + _body("""
raise _Unsupported("Gemini file uploads require a host transport")
""")
        elif fn.name == "video_bytes_to_openai_content":
            inline = fn.body[_at(fn, "if allow_inline")]
            inline.body[:0] = _body("""
try:
    from pydantic_ai.messages import BinaryContent
except ImportError as exc:
    raise _Unsupported("inline video requires the optional PydanticAI SDK") from exc
""")
            fn.body[_at(fn, "file_id ="):] = _body("""
raise _Unsupported("video file uploads require a host transport")
""")
        elif fn.name == "openai_files_client_from_model":
            fn.body[1:1] = _body("""
if model is None:
    return None
try:
    from openai import AsyncOpenAI
    from pydantic_ai.models.openai import OpenAIChatModel, OpenAIResponsesModel
except ImportError:
    return None
""")
    return ast.unparse(tree).encode()


def _mcp(utils, client, declarations):
    prelude = """import base64
from gsuid_core.logger import logger
from plugin_ai.multimodal import TemporaryMedia, resolve_image as _resolve_image_to_url
_media_files = TemporaryMedia()
"""
    tree = ast.parse(declarations(client, prelude, "_RESOURCE_HANDLE_RE _materialize_resource_handle"))
    tree.body.extend(_body(declarations(utils, "", """
save_binary_to_tempfile cleanup_tempfile parse_binary_result _MIME_TO_SUFFIX
save_data_uri_to_tempfile prepare_source_for_mcp
""")))
    for fn in tree.body:
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if fn.name == "_materialize_resource_handle":
            del fn.body[_at(fn, "from gsuid_core.ai_core.buildin_tools.image_reader")]
        elif fn.name == "save_binary_to_tempfile":
            fn.body[1:_at(fn, "if log_prefix")] = _body("temp_path = await _media_files.save(data, suffix)")
        elif fn.name == "cleanup_tempfile":
            fn.body[1] = _body("if not path: return")[0]
            fn.body[2].body[0] = _body("_media_files.cleanup(path)")[0]
        elif fn.name == "parse_binary_result":
            pos = _at(fn, "if await asyncio.to_thread")
            fn.body[pos:pos + 1] = _body("""
payload = await _media_files.read(stripped)
if payload is not None:
    return payload
""")
        elif fn.name == "prepare_source_for_mcp":
            fn.body[_at(fn, "if len(source)")].test = ast.parse("_media_files.path(source) is not None", mode="eval").body
    return ast.unparse(tree).encode()


def _propagate_denials(tree):
    # A missing capability is not a malformed photo or a failed frame.
    for node in ast.walk(tree):
        if isinstance(node, ast.Try) and any(ast.unparse(h.type) == "Exception" for h in node.handlers):
            node.handlers.insert(0, ast.ExceptHandler(type=ast.Name(id="_Unsupported"), body=[ast.Raise()]))


def _payload(tree):
    tree.body = [stmt for stmt in tree.body if ast.unparse(stmt) != "import httpx2"]
    tree.body.extend(_body("from gsuid_core.ai_core.mcp.utils import _media_files"))
    for fn in tree.body:
        if isinstance(fn, ast.Assign) and ast.unparse(fn.targets[0]) == "VIDEO_MAX_MB":
            fn.value.args[0] = fn.value.args[0].args[1]
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if fn.name == "_file_to_data_uri":
            fn.body[:1] = _body("""
from sayu_compat import MAX_INPUT_IMAGE_BYTES
from gsuid_core import _media_scope
file = _media_files.path(path)
if file is None:
    raise _Unsupported("image path is not a local plugin input")
with file.open("rb") as fh:
    data = _media_scope.size(fh.read(MAX_INPUT_IMAGE_BYTES + 1))
""")
        elif fn.name == "_normalize_image_url":
            branch = fn.body[_at(fn, "if len(unwrapped)")]
            branch.test.values[-1] = ast.parse("_media_files.path(unwrapped) is not None", mode="eval").body
        elif fn.name == "materialize_image_url":
            fn.body[-1:] = _body("raise _Unsupported('remote image materialization requires a media transport')")
        elif fn.name == "fetch_video_bytes":
            fn.body[_at(fn, "limit ="):] = _body("raise _Unsupported('video download requires a media transport')")
        elif fn.name == "prepare_media_payload":
            del fn.body[_at(fn, "from gsuid_core.ai_core.session_registry")]
            loop = fn.body[_at(fn, "for _seq, ev in events")]
            routing = loop.body[_at(loop, "try:")]
            # This worker runs no model sessions. Keep the native no-session
            # branch, which chooses a wire format from the local task settings.
            routing.body = routing.body[_at(routing, "if sess is not None")].orelse
    _propagate_denials(tree)


def _inbound(tree):
    tree.body = [stmt for stmt in tree.body if not (
        isinstance(stmt, ast.ImportFrom) and stmt.module in ("pydantic_ai.messages", "gsuid_core.ai_core.configs.models")
    )]
    for fn in tree.body:
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if fn.name == "_prepare_direct_images":
            for target in ("from gsuid_core.ai_core.persona.appearance", "from gsuid_core.ai_core.buildin_tools.image_reader",
                           "ask_self =", "notes:", "seen_notes:", "if notes:"):
                del fn.body[_at(fn, target)]
            loop = fn.body[_at(fn, "for item in content_list")]
            loop.body[_at(loop, "if ctx.persona_name")].body = _body(
                "raise _Unsupported('visual persona matching requires a private appearance index')"
            )
        elif fn.name == "prepare_user_message":
            fn.body[_at(fn, "if image_urls")].body = _body(
                "raise _Unsupported('image descriptions require an authorized model')"
            )
        sdk_names = {"ImageUrl", "VideoUrl", "BinaryContent", "UploadedFile"}
        required = sorted({n.id for n in ast.walk(fn) if isinstance(n, ast.Name)} & sdk_names)
        imports = [n for n in fn.body if isinstance(n, ast.ImportFrom) and n.module == "pydantic_ai.models.openai"]
        if required or imports:
            fn.body = [n for n in fn.body if n not in imports]
            statements = [ast.unparse(n) for n in imports]
            if required:
                statements.append("from pydantic_ai.messages import " + ", ".join(required))
            pos = int(ast.get_docstring(fn) is not None)
            fn.body[pos:pos] = _body(
                "try:\n    " + "\n    ".join(statements) + "\nexcept ImportError as exc:\n"
                "    raise _Unsupported('media preparation requires the optional PydanticAI SDK') from exc"
            )
    _propagate_denials(tree)


def _multimodal(raw, name):
    tree = ast.parse(raw)
    if name.endswith("animated_frames.py"):
        fn = next(n for n in tree.body if getattr(n, "name", "") == "render_animation_sheets")
        fn.body[1:1] = _body("""
from gsuid_core import _media_scope
from plugin_image_io import _check_frames
_media_scope.size(data)
""")
        block = fn.body[_at(fn, "try:")]
        block.body[1:1] = _body("_check_frames(image)")
        block.handlers.insert(0, ast.ExceptHandler(type=ast.Name(id="_Unsupported"), body=[ast.Raise()]))
    elif name.endswith("payload.py"):
        _payload(tree)
    elif name.endswith("inbound_prepare.py"):
        _inbound(tree)
    elif name.endswith("frame_extract.py"):
        # Take the upstream default only. Do not inherit the host process's env.
        out = []
        for node in tree.body:
            if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "DEFAULT_MAX_FRAMES":
                node.value.args[0] = node.value.args[0].args[1]
            elif isinstance(node, ast.AsyncFunctionDef) and node.name == "extract_frames_ffmpeg":
                _deny(node, "video frame extraction requires an authorized ffmpeg process")
            elif not (isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "__all__"):
                continue
            out.append(node)
        tree.body = out
    elif name.endswith("video.py"):
        tree.body = [node for node in tree.body if ast.unparse(node) not in {
            "import aiofiles", "import os", "import asyncio",
        }]
        tree.body.extend(_body("from gsuid_core.ai_core.mcp.utils import _media_files"))
        for fn in tree.body:
            if not isinstance(fn, ast.AsyncFunctionDef):
                continue
            if fn.name == "_parse_frames_result":
                loop = fn.body[_at(fn, "for line in lines")]
                loop.body[1:] = _body("""
if path:
    payload = await _media_files.read(path)
    if payload is not None:
        result.append(payload)
""")
            elif fn.name == "understand_video":
                mcp = fn.body[_at(fn, "if is_mcp_provider")]
                mcp.body[_at(mcp, "if not frames"):] = _body("""
raise _Unsupported("video frame analysis requires an authorized image model")
""")
    return ast.unparse(tree).encode()


def _url_safety(raw):
    tree = ast.parse(raw)
    tree.body.extend(_body("from plugin_ai.multimodal import require_dns as _require_dns"))
    for item in tree.body:
        if getattr(item, "name", "") == "validate_public_url_dns":
            pos = _at(item, "loop =")
            item.body[pos:pos] = _body("_require_dns()")
        if getattr(item, "name", "") == "PublicOnlyResolver":
            for fn in item.body:
                if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                if fn.name == "__init__":
                    fn.body = _body("self._inner = inner")
                elif fn.name == "resolve":
                    pos = _at(fn, "results =")
                    fn.body[pos:pos] = _body("""
if self._inner is None:
    _require_dns()
    self._inner = aiohttp.resolver.DefaultResolver()
""")
                elif fn.name == "close":
                    fn.body[:0] = _body("if self._inner is None: return")
                fn.body[:0] = _body("_check_active()")
    return ast.unparse(tree).encode()


def _web_helpers(raw, declarations):
    tree = ast.parse(declarations(raw, """import json
from gsuid_core.logger import logger
from gsuid_core.i18n import t
from .url_safety import PublicOnlyResolver, validate_public_url_dns, validate_public_url_syntax
""", """
DEFAULT_TIMEOUT MAX_CONTENT_LENGTH MAX_DOWNLOAD_BYTES _normalize_fetch_provider
_html_to_markdown _looks_like_json_body
"""))
    for node in ast.parse(raw).body:
        if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "__all__":
            tree.body.append(node)
    for fn in tree.body:
        if getattr(fn, "name", "") == "_html_to_markdown":
            fn.body[1:1] = _body("""
_check_active()
try:
    from bs4 import Comment, BeautifulSoup
    import lxml
    from markdownify import markdownify as md
except ImportError as exc:
    raise _Unsupported("HTML conversion requires BeautifulSoup, lxml and markdownify") from exc
""")
    return ast.unparse(tree).encode()


def add_multimodal_api(files, digests, declarations, guarded):
    def read(name):
        digest = _SOURCES.get(name) or digests[name]
        return verified_source(REFERENCE, "gsuid_core/ai_core/" + name, digest, commit=COMMIT)

    prefix = "plugin_ai_resources/"
    notice = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt.\n"
    mcp = "mcp/utils.py"
    code = _mcp(read(mcp), read("mcp/client.py"), declarations)
    files[prefix + mcp] += b"\n" + guarded(code, mcp)
    for name in _SOURCES:
        raw = read(name)
        if name == "web_fetch/__init__.py":
            files[prefix + name] += b"\n" + _web_helpers(raw, declarations)
            continue
        code = _url_safety(raw) if name == "web_fetch/url_safety.py" else _multimodal(raw, name)
        files[prefix + name] = notice.encode() + guarded(code, name)
    for name in (*_SOURCES, mcp):
        compile(files[prefix + name], name, "exec")
