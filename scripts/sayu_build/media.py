"""Build plugin-facing media operations from the same reference as message parsing."""

import ast

from current_reference import COMMIT, REFERENCE
from sayu_build.sign import verified_source


def _read(name, digest):
    return verified_source(REFERENCE, "gsuid_core/utils/" + name, digest, commit=COMMIT)


def _codec():
    source = _read("image/image_io.py", "8ca85984d66996b7cfe883d89bc8c73c3bc7bdc5af5621e6cb5994922384ba4b")
    names = set("""
MAX_INLINE_IMAGE_BYTES MAX_INLINE_IMAGE_EDGE VISION_MIMES _LOCAL_IMAGE_EXTS _BINARY_IMAGE_PROVIDERS
_has_multiple_frames reencode_image normalize_inline_image bytes_to_data_uri
_slice_along_axis slice_large_image_for_vision not_image_error_message
provider_prefers_binary_image image_bytes_to_provider_part to_provider_image_content
_adapt_single_media_item _adapt_tool_return_part _adapt_user_prompt_part adapt_messages_images_for_model
""".split())
    code = ["""from __future__ import annotations
import base64, io, math, warnings, dataclasses
from PIL import Image, ImageOps, UnidentifiedImageError
from plugin_image_io import sniff_image_mime, unwrap_image_url, decode_data_or_base64_uri, bytes_from_inline_image_ref
from plugin_image_tools import _pixels
from gsuid_core import _media_scope as scope
from port_errors import Unsupported as _Unsupported
"""]
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign):
            key = node.targets[0].id
        elif isinstance(node, ast.AnnAssign):
            key = node.target.id
        else:
            key = getattr(node, "name", None)
        if key not in names:
            continue
        names.remove(key)
        if key in {"normalize_inline_image", "slice_large_image_for_vision"}:
            node.body.insert(1, ast.parse("scope.size(data)").body[0])
            for block in ast.walk(node):
                if isinstance(block, ast.With):
                    for item in block.items:
                        if ast.unparse(item.context_expr).startswith("Image.open("):
                            block.body.insert(0, ast.parse(f"_pixels({item.optional_vars.id}.size)").body[0])
        elif key == "reencode_image":
            node.body.insert(1, ast.parse("_pixels(img.size)").body[0])
        elif key == "image_bytes_to_provider_part":
            node.body.insert(1, ast.parse("scope.size(data)").body[0])
        if isinstance(node, ast.FunctionDef):
            # The image helpers are usable without a model SDK. Keep lazy
            # imports on the original branches that require its message types.
            for block in ast.walk(node):
                if not isinstance(block, (ast.FunctionDef, ast.If)):
                    continue
                for pos, item in enumerate(block.body):
                    if isinstance(item, ast.ImportFrom) and item.module.startswith("pydantic_ai."):
                        block.body[pos] = ast.parse(
                            f"try:\n    {ast.unparse(item)}\nexcept ImportError as exc:\n"
                            "    raise _Unsupported('PydanticAI image messages require the optional SDK') from exc"
                        ).body[0]
        code.append(ast.unparse(node))
    if names:
        raise ValueError(f"missing image declarations: {sorted(names)}")
    return "\n\n".join(code).encode()


def _drawing():
    source = _read("image/image_tools.py", "9405871a158816e0873106508a6e3abeca192251b71d3a02f08eaf79a7a9158c")
    tree = ast.parse(source)
    prelude = """from __future__ import annotations
import asyncio
from PIL import Image, ImageFont
from plugin_image_tools import _pixels
from gsuid_core import _media_scope as scope
"""
    names = {"easy_paste": ("im", "im_paste"), "get_font_x": (),
             "_shift_image_hue_sync": ("img",), "shift_image_hue": ("img",)}
    parts = [prelude]
    for node in tree.body:
        if getattr(node, "name", None) in names:
            args = names.pop(node.name)
            index = int(ast.get_docstring(node) is not None)
            checks = ["scope.check()", *(f"_pixels({arg}.size)" for arg in args)]
            node.body[index:index] = ast.parse("\n".join(checks)).body
            if node.name == "shift_image_hue":
                node.body[-1:] = ast.parse(
                    "result = await asyncio.to_thread(_shift_image_hue_sync, img, angle)\n"
                    "scope.check()\nreturn result"
                ).body
            parts.append(ast.unparse(node))
    if names:
        raise ValueError("image drawing methods missing")
    return "\n\n".join(parts).encode()


def _qrcode():
    source = _read("image/qrcode.py", "174c864a8270eb72329bb671db55a4c99724bcacc3f84a18996e1f7d2b4fef80")
    tree = ast.parse(source)
    function, = [node for node in tree.body if getattr(node, "name", None) == "make_qrcode"]
    function.body[1:1] = ast.parse("""
from plugin_image_tools import _pixels
from gsuid_core import _media_scope as scope
scope.check()
if size is not None:
    _pixels((size, size))
_pixels((border * 2, border * 2))
""").body
    position = next(i for i, node in enumerate(function.body)
                    if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "pixels")
    function.body.insert(position + 1, ast.parse("_pixels((pixels, pixels))").body[0])
    return ast.unparse(tree).encode()


def _manager():
    tree = ast.parse(_read("resource_manager.py", "ed453d08116e29112dd05a60f9bf1594250bb6a25bcf3212bc707f974e56d083"))
    tree.body[:0] = ast.parse("from gsuid_core import _media_scope as scope").body
    cls = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "ResourceManager")
    for method in cls.body:
        if not isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if method.name == "__init__":
            method.body[0].value = ast.parse("scope.store()", mode="eval").body
            method.body.append(ast.parse("scope.track(self)").body[0])
        elif method.name == "resource_count":
            method.body = ast.parse("return self._store.visible_count()").body
        elif method.name == "_put":
            # Native replacement pops the old value before inserting the new one.
            method.body[1:1] = ast.parse("self._store.check_write(resource_id)").body
        elif method.name == "unregister":
            # The eviction path can pop across partitions to enforce the byte
            # budget. A plugin may only remove an entry visible to its delivery.
            method.body[1:1] = ast.parse("if resource_id not in self._store: return").body
        elif method.name == "_group_image_path":
            method.body[-1] = ast.parse("return scope.group_path(gid, rid)").body[0]
        elif method.name == "count_pinned_groups":
            method.body = ast.parse("return scope.count_groups()").body
        elif method.name == "pin_group_image":
            method.body.insert(1, ast.parse("scope.check_image(data)").body[0])
        elif method.name == "ahas":
            # A delivery lease belongs to the calling task. Only the filesystem
            # probe may leave it, never the cache lookup or group authorization.
            method.body[-1:] = ast.parse("""
gid, rid = group_id.strip(), resource_id.strip()
if not _SAFE_GID_RE.match(gid) or not _IMG_ID_RE.match(rid):
    return False
return await scope.has_group_image(gid, rid)
""").body
        if method.name in {"aregister", "get", "pin_group_image"}:
            for node in ast.walk(method):
                if isinstance(node, ast.Call) and ast.unparse(node.func) == "asyncio.to_thread":
                    node.func = ast.parse("scope.run_io", mode="eval").body
        if not method.name.startswith("_"):
            method.body.insert(int(ast.get_docstring(method) is not None), ast.parse("scope.check()").body[0])
    return ast.unparse(tree).encode()


def verified_media():
    notice = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt.\n"
    files = {
        "resource_manager.py": _manager(),
        "_image_codec.py": _codec(),
        "_drawing.py": _drawing(),
        "image/qrcode.py": _qrcode(),
        "message.py": _read("message.py", "1afe9abd5a86a11d54be796a8a97058e264754c751595c5d4a598c27caed544d"),
        "cooldown.py": _read("cooldown.py", "b784e9858197eb21872154b4548787971c24b35aa17c815bfabd23ad3f3b6bd4"),
    }
    for name, data in files.items():
        compile(data, name, "exec")
    return {"plugin_utils/" + name: notice.encode() + data for name, data in files.items()}
