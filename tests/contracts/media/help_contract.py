"""Compare standalone legacy/new help renderers and registry with pinned native functions."""

import argparse
import asyncio
import json
import random
import subprocess
import sys
import tempfile
from hashlib import sha256
from io import BytesIO
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if not __package__:
    sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "scripts")]

from build_local import worker_archive  # noqa: E402
from sayu_build.help import HASHES  # noqa: E402

from contracts.media.image_contract_fixture import set_image_quality  # noqa: E402
from contracts.support import reference as current_reference  # noqa: E402
from contracts.support.native_contract import (  # noqa: E402
    REFERENCE_COMMIT,
    copy_reference,
    offline,
)


def observe_icons(work, mode):
    from gsuid_core.help import (
        draw_new_plugin_help as modern,
    )
    from gsuid_core.help import (
        draw_plugin_help as classic,
    )
    from gsuid_core.help.utils import (
        ICON,
        clean_plugin_help,
        plugins_help,
        register_help,
    )
    from PIL import Image

    def pixels(image):
        with image:
            return [image.mode, image.size, sha256(image.tobytes()).hexdigest()]

    directories = (modern.ICON_PATH, modern.TEXT_PATH, classic.MICON_PATH)
    assert all(d.is_relative_to(work) and d.is_dir() for d in directories)
    assert (
        ICON.is_relative_to(work) and classic.DEFAULT_ICON.parent == classic.MICON_PATH
    )
    result = {
        "assets": {
            d.name: {
                p.name: sha256(p.read_bytes()).hexdigest() for p in sorted(d.iterdir())
            }
            for d in directories
        },
        "icon": sha256(ICON.read_bytes()).hexdigest(),
        "default": classic.DEFAULT_ICON.name,
        "quality": [modern.pic_quality, classic.pic_quality],
        "length": [
            modern.calculate_string_length(s)
            for s in (
                "",
                "一二三四五六七八九",
                "0123456789abcdefgh",
                "甲_乙 ♥abc 中文!hello😁",
                "x." * 16,
            )
        ],
        "center": [classic.cx(5, 12), classic.cx(21, 14)],
    }
    register_help("Default", "example")
    item = plugins_help["插件帮助一览"]["data"][-1]
    result["registered"] = pixels(item["icon"].copy())
    clean_plugin_help("Default")
    custom = work / "icons"
    custom.mkdir()
    Image.new("RGB", (12, 19), "navy").save(custom / "借阅.png")
    result["random_single"] = pixels(modern.find_icon("missing", icon_path=custom))
    Image.new("RGBA", (17, 11), "pink").save(custom / "通用.png")
    Image.new("L", (7, 8), 70).save(custom / "借阅记录.png")
    result["modern"] = [
        pixels(modern.find_icon(name))
        for name in ("绑定", "绑定设备", "绑定xyz", "missing")
    ]
    result["classic"] = [
        pixels(classic.get_icon(name, ICON_PATH=None))
        for name in ("绑定", "绑定xyz", "missing")
    ]
    result["custom"] = [
        [pixels(fn(name, custom)) for fn in (modern.find_icon, classic.get_icon)]
        for name in ("借阅记录", "我的借阅", "绑定", "missing", "借阅[书籍]", "")
    ]
    if mode == "loader":
        from port_errors import Unsupported

        for fn, name, path in (
            (classic.get_icon, "../outside", custom),
            (classic.get_icon, "outside", work.parent),
            (modern.find_icon, "outside", work.parent),
        ):
            try:
                fn(name, path)
            except Unsupported:
                continue
            raise AssertionError("help icon lookup escaped the profile")
    return result


async def observe(mode, archive, image_quality=False, current=False):
    from PIL import Image

    work = Path.cwd()
    if image_quality:
        set_image_quality(work / ("data" if mode == "native" else "resources"), 37)
    if mode == "native":
        sys.path.insert(0, str(work))
        runtime = None
    else:
        sys.path.insert(0, str(archive))
        import sayu_compat
        from plugin_runtime import PluginRuntime

        plugin = "core_command" if current else "Fixture"
        sayu_compat.install(plugin, "fx", work, source_root=work)
        runtime = PluginRuntime(work)
        runtime.install(work, plugin)
    sys.addaudithook(offline)
    random.seed(41)
    from gsuid_core.data_store import get_res_path
    from gsuid_core.help.draw_new_plugin_help import get_new_help
    from gsuid_core.help.draw_plugin_help import get_help
    from gsuid_core.help.model import PluginHelp, PluginSV
    from gsuid_core.help.utils import clean_plugin_help, plugins_help, register_help
    from gsuid_core.utils.fonts.fonts import core_font

    result = {"models": [sorted(t.__required_keys__) for t in (PluginHelp, PluginSV)]}
    if current:
        from contracts.media.help_fixture import observe_public_help

        result["public"] = await observe_public_help()
        result["icons"] = observe_icons(work, mode)
    sample = Image.new("RGB", (64, 64), "#273871")
    register_help("Fixture", "fxhelp", sample)
    register_help("Fixture", "fxhelp", sample.copy())
    group = plugins_help["插件帮助一览"]["data"]
    assert len(group) == 1
    result["registry"] = {
        k: (v.mode if k == "icon" else v) for k, v in group[0].items()
    }
    data = {
        "常用": {
            "desc": "示例",
            "data": [{"name": "绑定", "desc": "说明", "eg": "fx示例", "highlight": 1}],
        },
        "管理": {
            "desc": "特权",
            "pm": 1,
            "data": [{"name": "状态", "desc": "检查", "eg": "fx状态"}],
        },
    }

    def save(label, raw):
        with Image.open(BytesIO(raw)) as image:
            result[label] = [
                image.format,
                image.size,
                sha256(image.convert("RGB").tobytes()).hexdigest(),
                sha256(raw).hexdigest(),
            ]

    for pm, theme in ((6, "dark"), (1, "light")):
        args = ("Fixture", {"Public": "any"}, sample, data)
        opts = {
            "plugin_prefix": "fx",
            "help_mode": theme,
            "column": 2,
            "pm": pm,
            "need_cover": True,
        }
        save(f"modern-{pm}", await get_new_help(*args, **opts))
        save(f"cached-{pm}", await get_new_help(*args, **opts))

    def rgba(size):
        return Image.new("RGBA", size, (34, 50, 70, 255))

    old = (
        "Fixture",
        "旧版帮助",
        data,
        rgba((1000, 1000)),
        sample,
        rgba((900, 90)),
        rgba((1340, 85)),
        rgba((260, 96)),
        core_font,
    )
    save("classic", await get_help(*old, column=3))
    save("classic-cached", await get_help(*old, column=3))
    if image_quality:
        from gsuid_core.utils.image.convert import pic_quality

        assert pic_quality == 37
    if current:
        from contracts.media.help_fixture import observe_status

        result["status"] = await observe_status(runtime, work)
        clean_plugin_help("Fixture")
        assert not plugins_help["插件帮助一览"]["data"]
        help_dir = get_res_path("help")
        assert not list(help_dir.glob("Fixture*.jpg"))
        if mode == "loader":
            from gsuid_core.help.draw_core_help import get_help_data
            from gsuid_core.help.draw_new_plugin_help import find_icon
            from gsuid_core.help.draw_plugin_help import get_icon
            from gsuid_core.status.draw_status import draw_ring
            from gsuid_core.utils.fonts import fonts
            from port_errors import Unsupported

            from contracts.media.help_fixture import denied

            await runtime.stop()
            await denied(get_help_data())
            await denied(get_new_help(*args, **opts))
            await denied(get_help(*old, column=3))
            assert not list(help_dir.glob("Fixture*.jpg"))
            for callback in (
                lambda: find_icon("unknown"),
                lambda: get_icon("unknown", None),
                lambda: register_help("Fixture", "stale", sample),
                lambda: clean_plugin_help("Fixture"),
                lambda: fonts.FONT_ORIGIN_PATH,
                lambda: draw_ring(10),
            ):
                try:
                    callback()
                except Unsupported:
                    continue
                raise AssertionError("retired help or drawing callback allowed")
    if image_quality or current:
        return result
    from bs4 import BeautifulSoup
    from gsuid_core.utils import error_reply
    from gsuid_core.utils.api.hhw.request import get_abyss_review
    from gsuid_core.utils.error_reply import (
        draw_error_img,
        get_error,
        get_error_img,
        get_error_type,
    )
    from gsuid_core.utils.image import convert
    from gsuid_core.utils.image.mys.bbs import soup_to_img

    result["hints"] = {key: getattr(error_reply, key) for key in (
        "UID_HINT", "MYS_HINT", "CHAR_HINT", "VERIFY_HINT", "CK_HINT", "SK_HINT", "UPDATE_HINT",
        "command_start", "ERROR_CODE", "error_dict",
    )}
    result["textures"] = {
        path.name: sha256(path.read_bytes()).hexdigest()
        for path in sorted(error_reply.TEXT_PATH.iterdir()) if path.is_file()
    }
    assert len(result["textures"]) == 9
    result["messages"] = []
    for code in (*error_reply.error_dict, "-100", "00205", "bad", None):
        for detail in (None, "detail", {}, {"msg": "a"}, {"message": "b", "msg": "a"}):
            try:
                direct = get_error(code, detail)
            except (TypeError, ValueError) as exc:
                result["messages"].append(type(exc).__name__)
            else:
                assert await get_error_img(code, message=detail) == direct
                result["messages"].append(direct)
    for code in (-51, 10104, -400, 400, 999):
        result[f"error-{code}"] = [get_error_type(code), await get_error_img(code)]
    try:
        save("binding-error-artwork", await get_error_img(-51, force_image=True))
    except RuntimeError as exc:
        result["binding-error-artwork"] = [type(exc).__name__, str(exc)]
    save("error-artwork", await draw_error_img(400, "合成错误", "数据错误"))
    paragraph = "合成样本。\nCompatibility 12.5% / 1000!"
    result["line-layout"] = [
        await convert.str_lenth(paragraph, 16, 40),
        convert.get_str_size(paragraph, core_font(18), 60),
        convert.get_height(paragraph, 24),
        [convert.number_to_chinese(n) for n in (12, 12.5, 1234, 13456, 345678901)],
    ]
    save("text-image", await convert.text2pic("合成样本。图文", 360, 16))
    markup = '<h2>合成标题</h2><p>内容</p><div class="ql-divider"><img src="https://mihoyo-community-web.invalid/fixture"></div>'
    save("post-body", await soup_to_img(BeautifulSoup(markup, "lxml")))
    # The same parser is needed outside the image renderer on all profiles.
    cells = "".join(f"<td>Monsters</td><td><a>enemy-{i}</a></td>" for i in range(6))
    section = f'<section id="Variant #1"><table><tr>{cells}</tr></table></section>'.encode()
    result["abyss"] = await get_abyss_review(section, 1, 12)
    assert result["abyss"]["12-3下"] == ["enemy-5"]
    result["absent-variant"] = await get_abyss_review(section, "2", "12")
    assert result["absent-variant"] is None
    help_dir = get_res_path("help")
    result["cache_files"] = sorted(p.name for p in help_dir.glob("*.jpg"))
    clean_plugin_help("Fixture")
    result["cleared"] = [
        len(plugins_help["插件帮助一览"]["data"]),
        sorted(p.name for p in help_dir.glob("*.jpg")),
    ]
    if mode == "loader":
        from port_errors import Unsupported

        try:
            clean_plugin_help("../Fixture")
        except Unsupported:
            pass
        else:
            raise AssertionError("unsafe help path accepted")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("loader", "native"))
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--loader-python", type=Path, default=Path(sys.executable))
    parser.add_argument(
        "--image-quality",
        action="store_true",
        help="compare both help styles at JPEG quality 37",
    )
    parser.add_argument(
        "--current",
        action="store_true",
        help="check help renderers and icon APIs at the current pin",
    )
    parser.add_argument("--reference", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.mode:
        result = asyncio.run(
            observe(args.mode, args.archive, args.image_quality, args.current)
        )
    else:
        result = {
            "reference": current_reference.COMMIT if args.current else REFERENCE_COMMIT
        }
        with tempfile.TemporaryDirectory(prefix="sayu-help-") as tmp:
            root = Path(tmp)
            archive = args.archive.resolve() if args.archive else root / "worker.pyz"
            if not args.archive:
                archive.write_bytes(
                    worker_archive({"package": "Fixture", "prefix": "fx"})
                )
            result["worker_sha256"] = sha256(archive.read_bytes()).hexdigest()
            for mode in ("loader", "native"):
                work = root / mode
                work.mkdir()
                if mode == "native":
                    if args.current:
                        reference = args.reference or current_reference.REFERENCE
                        result.update(current_reference.copy_reference(reference, work))
                        icon = (reference / "ICON.png").read_bytes()
                        if sha256(icon).hexdigest() != HASHES["ICON.png"]:
                            raise ValueError("native project icon checksum mismatch")
                        (work / "ICON.png").write_bytes(icon)
                    else:
                        copy_reference(
                            args.reference or ROOT / ".sayu-local/reference", work
                        )
                output = work / "observed.json"
                subprocess.run(
                    [
                        str(args.loader_python.resolve())
                        if mode == "loader"
                        else sys.executable,
                        "-IB",
                        "-X",
                        "utf8",
                        __file__,
                        "--mode",
                        mode,
                        "--archive",
                        str(archive),
                        "--output",
                        str(output),
                        *(["--current"] if args.current else []),
                        *(["--image-quality"] if args.image_quality else []),
                    ],
                    cwd=work,
                    timeout=90,
                    check=True,
                )
                result[mode] = json.loads(output.read_bytes())
        result["differences"] = [
            k
            for k in result["loader"]
            if result["native"].get(k) != result["loader"][k]
        ]
    args.output.write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf8"
    )
    if result.get("differences"):
        raise SystemExit(str(result["differences"]))


if __name__ == "__main__":
    main()
