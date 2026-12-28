"""Public helper contracts shared by the isolated native and Loader runs."""

from hashlib import sha256
from inspect import iscoroutinefunction, signature
from pathlib import Path


def _public_names(module, exclude=()):
    names = sorted(n for n in dir(module) if not n.startswith("_") and n not in exclude)
    for name in names:
        getattr(module, name)
    if hasattr(module, "__all__"):
        assert set(module.__all__) == set(names)
    return names


def _color_text():
    from gsuid_core.utils.colortext import ColorText as text, color

    assert text.Color is color.Color and text.check_if_color is color.check_if_color
    assert not hasattr(color, "red") and not hasattr(text, "test_ctg")
    values = ["#22ccff", "tomato", (65, 3, 22, 112), (0, 0, 0), (77, 77, 77)]
    colors = [color.Color(item) for item in values]
    sample = text.ColorText("甲乙34567", "red")
    red = sample[:2]
    sample << "navy"
    group = text.ColorTextGroup([red])
    group & sample
    buffer = text.TextBuffer(group, 5)
    errors = []
    for action in (lambda: group.append(12), lambda: colors[0].to("hex"), lambda: color.ConvertableColor(()).rgb):
        try:
            action()
        except (TypeError, ValueError) as exc:
            errors.append([type(exc).__name__, str(exc)])
        else:
            raise AssertionError("invalid color or group argument accepted")
    return {
        "names": [_public_names(text), _public_names(color)],
        "declarations": _declarations(text, "ColorText ColorTextGroup TextBuffer split_ep split_ctg"),
        "color": _declarations(color, "Color ConvertableColor check_if_color"),
        "spaces": [[repr(c), str(c), *(c.to(code) for code in color.ColorCodes)] for c in colors],
        "checks": [color.check_if_color(v) for v in (*values, "invalid", (2, -1, 0))],
        "text": [str(sample), format(sample), repr(red), len(sample), repr(text.BaseTextContainer(group))],
        "buffer": [group.len, buffer.free_size, repr(text.split_ep(sample, 3, 1)), repr(text.split_ctg(group, 3))],
        "errors": errors,
    }


async def _sub_help(utils, modern, classic, data_store, sample):
    from PIL import Image

    icon = Image.new("RGBA", (16, 16), "red")

    def group(name):
        return {"desc": name, "data": [dict(sample, name=name, eg="query")]}

    base = {"parent": group("绑定")}
    child = {"parent": group("ignored"), "child": group("查询")}
    assert modern.merge_sub_help is utils.merge_sub_help
    assert utils.merge_sub_help("Parent", base)[0] is base
    paths = [data_store.get_res_path("help") / name for name in ("Parent_6.jpg", "Parent.jpg")]
    for path in paths:
        path.write_bytes(b"old")
    modern.cache["Parent"] = classic.cache["Parent"] = 1
    utils.register_help("First", "help", icon, parent=" Parent ", sub_help=child, prefix="child!")
    assert all(not path.exists() for path in paths)
    assert all("Parent" not in port.cache for port in (modern, classic))
    child["late"] = group("omitted")
    utils.register_help("Second", "help", icon, parent="Parent", sub_help={"child": group("shadow"), "blank": group("状态")}, prefix="")
    utils.register_help("First", "help", icon, parent="Other", sub_help=base)
    merged, overrides = utils.merge_sub_help("Parent", base)
    assert merged["parent"] is base["parent"] and merged["child"] is child["child"]
    assert list(base) == ["parent"] and list(merged) == ["parent", "child", "blank"]
    assert overrides == {"child": "child!", "blank": ""}
    raw = await modern.get_new_help("Parent", {}, icon, base, plugin_prefix="base!", column=2)
    assert paths[0].is_file()
    try:
        utils.register_help("Self", "help", icon, parent="Self", sub_help=base)
    except ValueError as exc:
        error = str(exc)
    else:
        raise AssertionError("self registration accepted")
    one = utils.unregister_sub_help(name="Second", parent="Parent")
    assert not paths[0].exists()
    many = utils.unregister_sub_help("First")
    assert not utils.sub_helps and one == ["Parent"] and many == ["Parent", "Other"]
    utils.register_help("First", "help", icon, parent="Parent", sub_help=child)
    for name in ("First", "Second", "Self"):
        utils.clean_plugin_help(name)
    assert not utils.sub_helps
    return [sha256(raw).hexdigest(), overrides, one, many, error]


def _declarations(module, names):
    result = {}
    for name in names.split():
        assert name in dir(module), (module.__name__, name)
        function = getattr(module, name)
        assert function.__module__ == module.__name__ and function.__qualname__ == name
        params = signature(function)
        # Only the native and worker directories differ.
        params = params.replace(parameters=[
            p.replace(default=p.default.name) if isinstance(p.default, Path) else p
            for p in params.parameters.values()
        ])
        result[name] = [iscoroutinefunction(function), str(params)]
    return result


async def observe_public_help():
    from PIL import Image, ImageFont
    from gsuid_core import data_store, pool
    from gsuid_core.help import (
        draw_core_help as core, draw_new_plugin_help as modern, draw_plugin_help as classic, model, utils,
    )
    from gsuid_core.tools import gen_help
    from gsuid_core.utils.fonts import fonts
    from gsuid_core.utils.fonts.fonts import core_font
    from gsuid_core.utils.image import convert, image_tools
    from gsuid_core.utils.plugins_config.gs_config import pic_gen_config

    for renderer in (modern, classic):
        assert renderer.get_res_path is data_store.get_res_path
        assert renderer.pic_gen_config is pic_gen_config
        assert renderer.crop_center_img is image_tools.crop_center_img
        assert renderer.PluginHelp is model.PluginHelp
        assert renderer.Image is Image and renderer.Path is Path
    for name in ("tint_image", "draw_color_badge", "CustomizeImage"):
        assert getattr(modern, name) is getattr(image_tools, name)
    assert modern.to_thread is pool.to_thread
    assert modern.core_font is core_font
    assert modern.convert_img_sync is convert.convert_img_sync
    assert classic.convert_img is convert.convert_img
    assert core.Image is utils.Image is Image
    assert core.Path is utils.Path is Path
    assert core.get_new_help is modern.get_new_help
    assert fonts.ImageFont is ImageFont and fonts.Path is Path
    assert fonts.FONT_ORIGIN_PATH.is_relative_to(Path.cwd())

    report = dict(
        names=[_public_names(m) for m in (modern, classic, model, utils)],
        font=[_public_names(fonts, {"ctypes", "sys"}), fonts.FONT_ORIGIN_PATH.name,
              sha256(fonts.FONT_ORIGIN_PATH.read_bytes()).hexdigest()],
        color_text=_color_text(),
        modern=_declarations(modern, "find_icon calculate_string_length get_new_help"),
        classic=_declarations(classic, "cx get_icon get_help"),
        registry=_declarations(utils, "register_help clean_plugin_help merge_sub_help unregister_sub_help"),
        core=_declarations(core, "get_help_data get_master_help_data draw_core_help"),
        schema=[(t.__module__, t.__name__, str(t.__annotations__)) for t in (model.PluginSV, model.PluginHelp)],
        sub_help_type=str(utils.__annotations__["sub_helps"]),
        generator=[gen_help.sample, gen_help.result, str(gen_help.__annotations__)],
    )
    errors = []
    for renderer in (modern.get_new_help, classic.get_help):
        for kwargs in ({}, {"unknown": 1}):
            try:
                pending = renderer(**kwargs)
            except TypeError as exc:
                errors.append(str(exc))
            else:
                pending.close()
                raise AssertionError("invalid arguments accepted before awaiting")
    report["errors"] = errors

    previous = utils.plugins_help
    category = {"data": [], "desc": ""}
    utils.plugins_help = {"插件帮助一览": category}
    try:
        sample = Image.new("P", (20, 20))
        utils.register_help(name="Fixture", help="query", icon=sample)
        utils.register_help("Fixture", "query", sample.copy())
        item, = category["data"]
        report["registration"] = [item["name"], item["icon"].mode, item["eg"]]
        help_dir = data_store.get_res_path("help")
        keep = help_dir / "Fixture_folder.jpg"
        keep.mkdir()
        files = [help_dir / name for name in ("Fixture.jpg", "Fixture_4.jpg", "GsCore_2.jpg", "GsCore.jpg")]
        for path in files:
            path.write_bytes(b"old")
        utils.clean_plugin_help("Fixture")
        assert not category["data"] and keep.is_dir() and not any(path.exists() for path in files)
        keep.rmdir()
    finally:
        utils.plugins_help = previous

    icon = Image.new("RGBA", (16, 16), "red")
    group = {"local": {"desc": "example", "data": [dict(gen_help.sample, name="绑定")]}}
    raw = await modern.get_new_help(
        plugin_name="Minimum", plugin_info={}, plugin_icon=icon,
        plugin_help=group, plugin_icon_size=0, column=1, enable_cache=False,
    )
    report["minimum_icon"] = sha256(raw).hexdigest()
    utils.clean_plugin_help("Minimum")
    report["sub_help"] = await _sub_help(utils, modern, classic, data_store, gen_help.sample)
    return report
