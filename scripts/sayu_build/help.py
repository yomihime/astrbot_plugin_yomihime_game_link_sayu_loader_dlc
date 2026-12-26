"""Build standalone Pillow renderers from verified GsCore help and status sources."""

import ast
import hashlib
import io
import json
from pathlib import Path
from textwrap import indent
from urllib.parse import quote
from urllib.request import urlopen
import zipfile

from sayu_build.image import BASE
from current_reference import COMMIT, REFERENCE
from snapshot import zip_entry

HELP = "gsuid_core/help/"
MODERN = HELP + "draw_new_plugin_help.py"
CLASSIC = HELP + "draw_plugin_help.py"
IMAGE_TOOLS = "gsuid_core/utils/image/image_tools.py"
FONT = "gsuid_core/utils/fonts/MiSansVF.ttf"
HASHES = {
    MODERN: "a7799c5a785bf89f03f559e0b1a213dae763058433a0e80c76e979e6d8377944",
    CLASSIC: "60eb70ddf45141408e1f05a26fd849c9b962e6878ad9141c4c97b77e07e346ee",
    FONT: "0ddef90648998900175cfdca9a6f087a2544c182f130b0ad4f7e94a03a115e79",
    "ICON.png": "f23a4ece770d0af22d7493ba04e0fd40d7a8ddb848596a4944c54e7094d6f871",
    IMAGE_TOOLS: "9405871a158816e0873106508a6e3abeca192251b71d3a02f08eaf79a7a9158c",
}
# Git tree IDs from gsuid_core at the same commit as the renderer source.
TREES = {
    "icon": "6a9ee2be1337b80badbbfefd50436a6d32340423",
    "new_icon": "a2ce225240e07cb7d04798e197ff01006a0a13dd",
    "texture2d": "8cd6011e03f15a16b85335e7007ff67eac0fb828",
}
CURRENT_NOTICE = f"# Genshin-bots/gsuid_core {COMMIT}, GPL-3.0, see licenses/gsuid_core-COPYING.txt\n"
STATUS_IMAGES = {
    "bg.jpg": "562265140c960bcbd63023b96aafd2c7c5b4b520b04aaca5f039eb6f89f920d9",
    "down.png": "606ce9adffb614a3fad9a630f863bb0cdd8366236b7354b8977e7321509228da",
    "fg.png": "0e8b6f97a85b43148fb128b5536f8004f1e846448c6e20697b8e17cdac0df542",
    "footer.png": "f0d745c0de85f1ac6ae8a0b3ddf4791090fb6cb4d97cb60f52bd3237f91d60a7",
    "line.png": "1182933a40e70ad9c53b17e4deb5050ca0f126aad068f747223697e59b6b1364",
    "mask.png": "0f49be48a404933852df21a5bcd0300991ce341abb3d2dce64ab1d71216cae7e",
    "ring.webp": "80cb4cfc9a4f89509c9d155edbbd530700a7b1cf8f1cd91d3ca027c810a0fb0a",
    "up.png": "02c8dd8cd0107ca9801ca11743cc297a6d50afaa7824107129d83d84f9021e87",
}


def _blob(reference, name, limit, *, base=BASE):
    if reference is not None and Path(reference).is_dir():
        stream = (Path(reference) / name).open("rb")
    else:
        stream = urlopen(base + quote(name), timeout=30)
    with stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("oversized help asset")
    return data


def _tree_files(reference, kind, tree):
    directory = HELP + kind + "/"
    if reference is not None and Path(reference).is_dir():
        names = [p.name for p in (Path(reference) / directory).iterdir()]
    else:
        url = "https://api.github.com/repos/Genshin-bots/gsuid_core/git/trees/" + tree
        with urlopen(url, timeout=30) as response:
            names = [f["path"] for f in json.loads(response.read(100_000))["tree"]]
    listing = bytearray()
    files = {}
    for name in sorted(names, key=str.encode):
        if Path(name).name != name or Path(name).suffix not in {".png", ".jpg"}:
            raise ValueError("unexpected help asset")
        data = _blob(reference, directory + name, 2_000_000)
        digest = hashlib.sha1(f"blob {len(data)}\0".encode() + data).digest()
        listing.extend(b"100644 " + name.encode() + b"\0" + digest)
        files[kind + "/" + name] = data
    if hashlib.sha1(f"tree {len(listing)}\0".encode() + listing).hexdigest() != tree:
        raise ValueError("native help texture tree checksum mismatch")
    return files


def _current(name, digest):
    base = f"https://raw.githubusercontent.com/Genshin-bots/gsuid_core/{COMMIT}/"
    raw = _blob(REFERENCE, "gsuid_core/" + name, 510_000, base=base)
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError(f"native drawing input checksum mismatch: {name}")
    return raw


def _bind_help(source, name):
    # Let Python bind the original public signature (including its Path
    # default and annotations) before invoking the worker's guarded renderer.
    method, = (
        node for node in ast.parse(source).body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == name
    )
    args = method.args
    if args.posonlyargs or args.vararg or args.kwarg or method.decorator_list:
        raise ValueError("unexpected help renderer declaration")
    params = ", ".join(f"{arg.arg}={arg.arg}" for arg in (*args.args, *args.kwonlyargs))
    method.body = ast.parse(f"return await guarded({params})").body
    return "\n\ndef _bind_public(guarded):\n" + indent(ast.unparse(method), "    ") + f"\n    return {name}\n"


def _status_renderer():
    source = _current(
        "status/draw_status.py",
        "03e16a6f825faf59448d8aa30e880419c3198b6aad4554af7f6e41f2efdbd5f1",
    ).decode()
    # Keep the public drawing functions. No cache, telemetry collection,
    # unscoped database queries or exception-to-empty-data fallback is bundled.
    statements = []
    for node in ast.parse(source).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name == "draw_status":
                node.body = ast.parse(
                    'raise Unsupported("full status requires host telemetry")'
                ).body
            elif not node.name.startswith("draw_") and node.name != "_change_time":
                continue
            node.body.insert(
                1 if ast.get_docstring(node) else 0, ast.parse("_check()").body[0]
            )
        elif isinstance(node, ast.Import):
            if node.names[0].name not in {"asyncio", "gsuid_core.global_val"}:
                continue
        elif isinstance(node, ast.Assign):
            if node.targets[0].id not in {
                "TEXT_PATH",
                "HINT_COLOR",
                "BLACK",
                "GREY",
                "SE_COLOR",
                "T",
            }:
                continue
        elif not isinstance(node, (ast.Import, ast.ImportFrom, ast.AnnAssign)):
            continue
        statements.append(ast.unparse(node))
    src = "\n".join(statements)
    src = src.replace("Path(__file__).parent", "asset_root() / 'status'")
    src = src.replace("Path(status_config.", "_safe_image(status_config.")
    src = src.replace("Image.open(", "open_help_image(")
    # The lifecycle grant belongs to the calling task. Preserve each model's
    # own checks by awaiting both counts there, without spawning child tasks.
    src = src.replace(
        "await asyncio.gather(CoreGroup.get_distinct_group_count(), CoreUser.get_distinct_user_count())",
        "(await CoreGroup.get_distinct_group_count(), await CoreUser.get_distinct_user_count())",
    )
    if src.count("_safe_image(") != 2 or "asyncio.gather(" in src:
        raise ValueError("unadapted status path or lifecycle query")
    return (
        CURRENT_NOTICE
        + "from plugin_data_store import storage_lifetime\n"
        + "from plugin_help import asset_root, open_help_image, _safe_image\n"
        + "from port_errors import Unsupported\n_check = storage_lifetime()\n"
        + src
        + "\n"
    ).encode()


def verified_help(reference=None):
    inputs = {}
    for name, expected in HASHES.items():
        if name in (MODERN, CLASSIC, IMAGE_TOOLS):
            inputs[name] = _current(name.removeprefix("gsuid_core/"), expected)
            continue
        data = _blob(reference, name, 21_000_000 if name == FONT else 200_000)
        if hashlib.sha256(data).hexdigest() != expected:
            raise ValueError(f"native help input checksum mismatch: {name}")
        inputs[name] = data

    # Preserve the original rendering bodies, including cache semantics,
    # permission filters, defaults and Pillow draw order. Only their host
    # dependencies and the location of immutable images change.
    result = {"plugin_help_native/__init__.py": b""}
    for filename in (MODERN, CLASSIC):
        src = inputs[filename].decode()
        src += _bind_help(src, "get_new_help" if filename == MODERN else "get_help")
        src = src.replace("from .model import", "from gsuid_core.help.model import")
        src = src.replace(
            "from gsuid_core.utils.plugins_config.gs_config import pic_gen_config",
            "from gsuid_core.utils.plugins_config.gs_config import pic_gen_config\n"
            "from plugin_help import asset_root, open_help_image",
        )
        src = src.replace("Path(__file__).parent", "asset_root()")
        if filename == MODERN:
            # Only the fixed renderer can issue canvas outputs; untrusted asset
            # inputs and all other SDK callers retain the ordinary image limit.
            src = src.replace(
                "from gsuid_core.utils.image.convert import convert_img_sync",
                "from rendered_images import (crop_canvas as crop_center_img, "
                "encode_canvas as convert_img_sync, serialized_render, open_cached_canvas, "
                "save_canvas, resize_decoration, canvas_color)",
            ).replace("    crop_center_img,\n", "")
            src = src.replace("CustomizeImage.get_bg_color(", "canvas_color(")
            src = src.replace(
                "@to_thread\ndef _get_new_help(",
                "@to_thread\n@serialized_render\ndef _get_new_help(",
            )
            src = src.replace("Image.open(help_path)", "open_cached_canvas(help_path)")
            src = src.replace(
                "img.save(\n        help_path,", "save_canvas(img,\n        help_path,"
            )
            for surface in ("banner_bg", "cag_bar"):
                src = src.replace(
                    f"{surface}.resize((w,", f"resize_decoration({surface}, (w,"
                )
        src = src.replace("Image.open(", "open_help_image(")
        result["plugin_help_native/" + Path(filename).name] = (CURRENT_NOTICE + src).encode()
    # The current deprecated tool only declares sample/result. It does not
    # install packages, run commands, or open a workbook.
    result["plugin_help_tools/gen_help.py"] = CURRENT_NOTICE.encode() + _current(
        "tools/gen_help.py", "630bd2fa23677d656e64a3ad0f4c4a51edaca4d3ade961fe022e0883c09c4739",
    )
    src = inputs[IMAGE_TOOLS].decode()
    helpers = [
        ast.get_source_segment(src, fn)
        for fn in ast.parse(src).body
        if isinstance(fn, ast.FunctionDef)
        and fn.name in {"tint_image", "draw_color_badge"}
    ]
    prelude = "from typing import Optional, Tuple, Union\nfrom PIL import Image, ImageDraw, ImageFont\nfrom plugin_help import core_font\n"
    result["plugin_help_native/image_helpers.py"] = (
        CURRENT_NOTICE + prelude + "\n\n".join(helpers) + "\n"
    ).encode()
    result["status_ports/utils.py"] = CURRENT_NOTICE.encode() + _current(
        "status/utils.py",
        "fac2263d804b5474a79875565a1f5c65401a971e5840acaf15c44ae91ba9e89f",
    )
    result["status_ports/draw_status.py"] = _status_renderer()
    files = {
        "fonts/MiSansVF.ttf": inputs[FONT],
        "ICON.png": inputs["ICON.png"],
        "help.json": _current(
            "help/help.json",
            "3d900b28982c4ca6bc060cda13197bf91f48f3fdf70f5fac89c9ca0c3f6fed70",
        ),
        "fonts/TwemojiMozilla-colr.woff2": _current(
            "utils/fonts/TwemojiMozilla-colr.woff2",
            "0a02a4a678af6af30b7d4ea3a745a0ec68390596ba178eade0432d15a42aa69c",
        ),
    }
    for name, digest in STATUS_IMAGES.items():
        path = "status/texture2d/" + name
        files[path] = _current(path, digest)
    for kind, tree in TREES.items():
        files.update(_tree_files(reference, kind, tree))
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        for path, data in sorted(files.items()):
            archive.writestr(zip_entry(path), data)
    result["plugin_help_assets.zip"] = stream.getvalue()
    return result
