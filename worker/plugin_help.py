"""Generation-local registry and bounded public ports for the pinned help renderers."""

from dataclasses import dataclass
from functools import cache, lru_cache
from hashlib import sha256
from importlib import import_module
from io import BytesIO
from pathlib import Path, PureWindowsPath
import pkgutil
import sys
from tempfile import TemporaryDirectory
from threading import RLock
from typing import Dict, List, Optional, Tuple, TypedDict
from zipfile import ZipFile

from PIL import Image, ImageFont

from plugin_data_store import storage_lifetime
from port_errors import Unsupported


class PluginSV(TypedDict):
    name: str
    desc: str
    eg: str
    highlight: int
    need_ck: bool
    need_sk: bool
    need_admin: bool


class PluginHelp(TypedDict):
    desc: str
    data: List[PluginSV]


@dataclass(frozen=True)
class _SubHelpEntry:
    help_data: Dict[str, PluginHelp]
    prefix: Optional[str]


class _Assets:
    def __init__(self, data, source):
        self.data = Path(data).resolve()
        self.source = Path(source).resolve() if source else self.data
        self.directory = None
        self.font_hashes = {}
        self.lock = RLock()

    def root(self):
        with self.lock:
            if self.directory is None:
                raw = pkgutil.get_data(__name__, "plugin_help_assets.zip")
                if raw is None:
                    raise Unsupported("verified help assets are unavailable")
                self.data.mkdir(parents=True, exist_ok=True)
                temp = TemporaryDirectory(prefix="help-assets-", dir=self.data)
                try:
                    with ZipFile(BytesIO(raw)) as archive:
                        # This archive is created from immutable, checksum-verified files.
                        archive.extractall(temp.name)
                        root = Path(temp.name)
                        self.font_hashes = {
                            root / name: sha256(archive.read(name)).digest()
                            for name in archive.namelist() if name.startswith("fonts/")
                        }
                    # Mirror the packaged module for callers resolving sibling
                    # resources via __file__. Imports stay on the sealed zip.
                    renderer = pkgutil.get_data(__name__, "plugin_utils/html_render/__init__.py")
                    if renderer is None:
                        raise Unsupported("verified HTML renderer is unavailable")
                    (root / "html_render").mkdir()
                    (root / "html_render/__init__.py").write_bytes(renderer)
                except BaseException:
                    temp.cleanup()
                    raise
                self.directory = temp
            return Path(self.directory.name)


_assets = None


def asset_root():
    return _assets.root()


def bundled_font(path):
    digest = _assets.font_hashes.get(path)
    if digest is None or path.resolve() != path or path.stat().st_nlink != 1:
        raise Unsupported("unverified renderer font")
    data = path.read_bytes()
    if sha256(data).digest() != digest:
        raise Unsupported("modified renderer font")
    return data


@lru_cache(maxsize=1)
def _font_path(path):
    if sys.platform != "win32" or path.isascii():
        return path
    import ctypes

    # Avoid Pillow reading the whole font into memory on non-ASCII paths.
    short = ctypes.WinDLL("kernel32").GetShortPathNameW
    short.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32]
    short.restype = ctypes.c_uint32
    length = short(path, None, 0)
    if length <= 0:
        return path
    buffer = ctypes.create_unicode_buffer(length)
    used = short(path, buffer, length)
    return buffer.value if 0 < used < length and buffer.value.isascii() else path


def core_font(size: int, weight: float = 630.0) -> ImageFont.FreeTypeFont:
    weight = min(700.0, max(150.0, float(weight)))
    font = ImageFont.truetype(_font_path(str(asset_root() / "fonts/MiSansVF.ttf")), size=size)
    font.set_variation_by_axes([weight])
    return font


def _filename(name):
    if (
        not isinstance(name, str)
        or not name
        or len(name) > 160
        or name in {".", ".."}
        or name[-1] in " ."
        or any(ord(ch) < 32 or ch in '<>:"/\\|?*[]' for ch in name)
        or Path(name).is_reserved()
    ):
        raise Unsupported("invalid help cache name")


def _classic_label(name):
    # Labels can be empty or contain brackets. Only a single icon filename
    # is used by the classic renderer, never an interpolated glob pattern.
    if (
        not isinstance(name, str)
        or any(c in name for c in "\0:/\\")
        or PureWindowsPath(f"{name}.png").is_reserved()
    ):
        raise Unsupported("invalid help icon name")


def _safe_image(path):
    root = _assets
    if PureWindowsPath(path).drive.startswith("\\\\"):
        raise Unsupported("network help paths are unavailable")
    file = Path(path).absolute()
    if not any(file.is_relative_to(p) for p in (root.source, root.data)):
        raise Unsupported("help image outside profile")
    file = file.resolve()
    if not any(file.is_relative_to(p) for p in (root.source, root.data)):
        raise Unsupported("help image outside profile")
    if file.is_file() and file.stat().st_nlink != 1:
        raise Unsupported("linked help image outside profile")
    return file


def open_help_image(path):
    from sayu_compat import MAX_INPUT_IMAGE_BYTES, MAX_INPUT_PIXELS

    source = _safe_image(path)
    if source.stat().st_size > MAX_INPUT_IMAGE_BYTES:
        raise Unsupported("help image exceeds the worker byte limit")
    image = Image.open(source)
    if image.width * image.height > MAX_INPUT_PIXELS:
        image.close()
        raise Unsupported("help image exceeds the worker pixel limit")
    return image


def _cache_file(name):
    from gsuid_core.data_store import get_res_path

    _filename(name)
    path = get_res_path("help") / name
    if path.resolve() != path or (path.is_file() and path.stat().st_nlink != 1):
        raise Unsupported("help cache outside profile")
    return path


@cache
def _renderer(modern):
    suffix = "draw_new_plugin_help" if modern else "draw_plugin_help"
    owner = import_module("plugin_help_native." + suffix)
    owner.cache = sys.modules["gsuid_core.help." + suffix].cache
    return owner


def _publish(module, callback):
    name = callback.__name__
    callback.__module__, callback.__qualname__ = module.__name__, name
    setattr(module, name, callback)
    return callback


def _port(port, modern, member, check):
    owner = _renderer(modern)
    target = getattr(owner, member)

    async def render(**params):
        check()
        name = params["plugin_name" if modern else "name"]
        _filename(name)
        pm = params.get("pm", 6)
        if type(pm) is not int:
            raise Unsupported("invalid help permission")
        _cache_file(f"{name}_{pm}.jpg" if modern else f"{name}.jpg")
        column = params["column"]
        if type(column) is not int or not 1 <= column <= 16:
            raise Unsupported("invalid help column count")
        # The pinned renderer clamps nonpositive icon sizes to one pixel.
        if modern and params["plugin_icon_size"] > 2048:
            raise Unsupported("invalid help icon dimensions")
        from sayu_compat import MAX_INPUT_PIXELS

        if modern:
            # The modern renderer converts every supplied decoration to RGBA
            # together. Keep those external inputs within one source budget.
            decorations = [
                params[k]
                for k in (
                    "plugin_icon",
                    "banner_bg",
                    "help_bg",
                    "item_bg",
                    "footer",
                    "highlight_bg",
                )
            ]
            groups = owner._unwrap_cag_bg(params["cag_bg"])
            decorations.extend(
                groups if isinstance(groups, (tuple, list)) else (groups,)
            )
            if (
                sum(
                    im.width * im.height
                    for im in decorations
                    if isinstance(im, Image.Image)
                )
                > MAX_INPUT_PIXELS
            ):
                raise Unsupported("help decorations exceed the source pixel limit")
        icon_path = params["icon_path" if modern else "ICON_PATH"]
        if icon_path is not None:
            _safe_image(icon_path)
        help_data = params["plugin_help" if modern else "help_data"]
        if modern:
            help_data, _ = owner.merge_sub_help(name, help_data)
        for group in help_data.values():
            for entry in group["data"]:
                if "icon" in entry:
                    icon = entry["icon"]
                    if isinstance(icon, Image.Image):
                        if icon.width * icon.height > MAX_INPUT_PIXELS:
                            raise Unsupported(
                                "help icon exceeds the source pixel limit"
                            )
                    else:
                        _safe_image(icon)
                if not modern:
                    _classic_label(entry["name"])
        if not modern:
            # The classic renderer allocates one transparent canvas per group
            # before calling the common bounded crop helper.
            width = 50 + 260 * column
            height = 630 + (100 if params["extra_message"] else 0)
            for group in help_data.values():
                height += 100 + ((len(group["data"]) + column - 1) // column) * 103
            if width * height > MAX_INPUT_PIXELS:
                raise Unsupported("help image exceeds the worker limit")
        result = await target(**params)
        check()
        return result

    return _publish(port, owner._bind_public(render))


def install_help(package, data_root, *, source_root=None):
    from rendered_images import clear_generated

    global _assets
    check = storage_lifetime()
    clear_generated()
    _assets = _Assets(data_root, source_root)
    _renderer.cache_clear()
    for suffix in ("draw_new_plugin_help", "draw_plugin_help", "image_helpers"):
        sys.modules.pop("plugin_help_native." + suffix, None)
    ports = Path(__file__).parent
    for module in (
        "help.draw_core_help",
        "tools.gen_help",
        "status.draw_status",
        "status.utils",
        "status.get_hw",
    ):
        sys.modules.pop("gsuid_core." + module, None)
    package("gsuid_core.help", ports / "help_ports")
    package("gsuid_core.tools", ports / "plugin_help_tools")
    sys.modules["gsuid_core.status"].__path__.append(str(ports / "status_ports"))
    model = package("gsuid_core.help.model")
    model.TypedDict, model.List = TypedDict, List
    model.PluginSV, model.PluginHelp = PluginSV, PluginHelp
    PluginSV.__module__ = PluginHelp.__module__ = model.__name__
    utils = package("gsuid_core.help.utils")
    utils.Optional, utils.Path, utils.Image = Optional, Path, Image
    utils.Dict, utils.List, utils.Tuple = Dict, List, Tuple
    utils.PluginHelp, utils.dataclass = PluginHelp, dataclass
    utils._SubHelpEntry = _SubHelpEntry
    _SubHelpEntry.__module__ = utils.__name__
    utils.sub_helps = {}
    utils.__annotations__ = {"sub_helps": Dict[str, Dict[str, _SubHelpEntry]]}
    category = {"desc": "这里可以看到注册过的插件帮助。", "data": []}
    utils.plugins_help = {"插件帮助一览": category}

    def utils_attr(key):
        if key == "ICON":
            check()
            return asset_root() / "ICON.png"
        raise AttributeError(key)

    utils.__getattr__ = utils_attr
    utils.__all__ = (
        "ICON", "plugins_help", "register_help", "clean_plugin_help", "Optional", "Path", "Image",
        "sub_helps", "merge_sub_help", "unregister_sub_help", "PluginHelp", "Dict", "List", "Tuple", "dataclass",
    )
    utils.__dir__ = lambda: sorted(set(vars(utils)).union(utils.__all__))

    def register_help(
        name: str, help: str, icon: Optional[Image.Image] = None, *,
        parent: Optional[str] = None, sub_help: Optional[Dict[str, PluginHelp]] = None,
        prefix: Optional[str] = None,
    ) -> None:
        check()
        from sayu_compat import MAX_INPUT_PIXELS

        if isinstance(icon, Image.Image) and icon.width * icon.height > MAX_INPUT_PIXELS:
            raise Unsupported("help icon exceeds the source pixel limit")
        if icon is None:
            with open_help_image(utils.ICON) as default:
                icon = default.convert("RGBA")
        elif icon.mode != "RGBA":
            icon = icon.convert("RGBA")
        item = {
            "name": name,
            "desc": f"{name}插件帮助功能",
            "eg": f"发送 {help} 获得帮助",
            "icon": icon,
            "need_ck": False,
            "need_sk": False,
            "need_admin": False,
        }
        entries = utils.plugins_help["插件帮助一览"]["data"]
        if item not in entries:
            entries.append(item)
        if parent is not None and sub_help and (parent_name := parent.strip()):
            if parent_name == name:
                raise ValueError(f"Plugin '{name}' cannot register sub_help under itself")
            _filename(parent_name)
            children = utils.sub_helps.setdefault(parent_name, {})
            children[name] = _SubHelpEntry(dict(sub_help), prefix)
            _invalidate_help_cache(parent_name)

    def _invalidate_help_cache(*plugin_names: str) -> None:
        check()
        from gsuid_core.data_store import get_res_path

        for name in dict.fromkeys(plugin_names):
            _filename(name)
            for store in (modern.cache, classic.cache):
                store.pop(name, None)
            for pattern in (f"{name}_*.jpg", f"{name}.jpg"):
                for candidate in get_res_path("help").glob(pattern):
                    path = _cache_file(candidate.name)
                    if path.is_file():
                        path.unlink(missing_ok=True)

    def unregister_sub_help(name: str, parent: Optional[str] = None) -> List[str]:
        check()
        affected = []
        for target in ([parent] if parent is not None else list(utils.sub_helps)):
            children = utils.sub_helps.get(target)
            if children is None:
                continue
            if children.pop(name, None) is not None:
                affected.append(target)
            if not children:
                utils.sub_helps.pop(target, None)
        if affected:
            _invalidate_help_cache(*affected)
        return affected

    def merge_sub_help(
        plugin_name: str, plugin_help: Dict[str, PluginHelp],
    ) -> Tuple[Dict[str, PluginHelp], Dict[str, str]]:
        check()
        if plugin_name not in utils.sub_helps:
            return plugin_help, {}
        merged, prefixes = dict(plugin_help), {}
        for entry in utils.sub_helps[plugin_name].values():
            for group, value in entry.help_data.items():
                if group not in merged:
                    merged[group] = value
                    if entry.prefix is not None:
                        prefixes[group] = entry.prefix
        return merged, prefixes

    def clean_plugin_help(plugin_name: str) -> None:
        check()
        _filename(plugin_name)
        current = utils.plugins_help.get("插件帮助一览")
        if current is not None:
            current["data"] = [
                item for item in current["data"] if item["name"] != plugin_name
            ]
        unregister_sub_help(plugin_name)
        _invalidate_help_cache(plugin_name, "GsCore")

    _publish(utils, _invalidate_help_cache)
    _publish(utils, unregister_sub_help)
    _publish(utils, merge_sub_help)
    _publish(utils, register_help)
    _publish(utils, clean_plugin_help)
    modern = package("gsuid_core.help.draw_new_plugin_help")
    classic = package("gsuid_core.help.draw_plugin_help")
    modern.cache, classic.cache = {}, {}
    modern.merge_sub_help = merge_sub_help
    fonts = package("gsuid_core.utils.fonts")
    font_module = package("gsuid_core.utils.fonts.fonts")
    fonts.core_font = font_module.core_font = core_font
    font_module.ImageFont, font_module.Path = ImageFont, Path
    font_module._windows_short_path = _font_path
    font_module._resolve_font_open_path = lambda path: _font_path(str(path))

    def font_attr(key):
        if key == "FONT_ORIGIN_PATH":
            check()
            return asset_root() / "fonts/MiSansVF.ttf"
        raise AttributeError(key)

    font_module.__getattr__ = font_attr
    font_module.__all__ = ("FONT_ORIGIN_PATH", "core_font", "ImageFont", "Path")
    font_module.__dir__ = lambda: sorted(set(vars(font_module)).union(font_module.__all__))
    tools = sys.modules["gsuid_core.utils.image.image_tools"]

    def tint_image(*args, **kwargs):
        return import_module("plugin_help_native.image_helpers").tint_image(
            *args, **kwargs
        )

    def draw_color_badge(*args, **kwargs):
        return import_module("plugin_help_native.image_helpers").draw_color_badge(
            *args, **kwargs
        )

    tools.tint_image, tools.draw_color_badge = tint_image, draw_color_badge
    _public_renderer(modern, True, check)
    _public_renderer(classic, False, check)


def _public_renderer(port, modern, check):
    from gsuid_core import data_store, pool
    from gsuid_core.utils.image import convert, image_tools
    from gsuid_core.utils.plugins_config import gs_config

    # Use plugin-facing helpers, never the renderer-only canvas privileges
    # substituted by the packaging step. Some aliases are bound later.
    aliases = {
        "get_res_path": data_store,
        "pic_gen_config": gs_config,
        "crop_center_img": image_tools,
        ("convert_img_sync" if modern else "convert_img"): convert,
    }
    port.PluginHelp = PluginHelp
    public = {"cache", "pic_quality", "Image", "ImageDraw", "Path", "deepcopy", "Dict", "List", "Optional", "Tuple"}
    if modern:
        public.add("merge_sub_help")
        aliases.update(to_thread=pool, core_font=image_tools, CustomizeImage=image_tools,
                       tint_image=image_tools, draw_color_badge=image_tools)
        public.update(
            ("ICON_PATH", "TEXT_PATH", "calculate_string_length", "CagBgInput",
             "Literal", "Protocol", "Union", "runtime_checkable", "re", "random")
        )
    else:
        public.update(("MICON_PATH", "DEFAULT_ICON", "cx", "ImageFont", "ImageFilter", "Callable"))
    functions = ("find_icon", "get_new_help") if modern else ("get_icon", "get_help")
    port.__all__ = (*sorted(public), *functions, *aliases, "PluginHelp")
    port.__dir__ = lambda: sorted(set(vars(port)).union(port.__all__))

    def get(name):
        if name in aliases:
            check()
            return getattr(aliases[name], name)
        if name == functions[1]:
            check()
            return _port(port, modern, name, check)
        if name in public:
            check()
            value = getattr(_renderer(modern), name)
            return _publish(port, value) if name in {"cx", "calculate_string_length"} else value
        # Validate the directory before native glob/exists, not only at image
        # decode time. Resolve the default lazily to avoid unpacking on startup.
        if modern and name == "find_icon":
            check()
            owner = _renderer(True)

            def find_icon(name: str, icon_path: Path = owner.ICON_PATH):
                check()
                return owner.find_icon(name, _safe_image(icon_path))

            return _publish(port, find_icon)
        if not modern and name == "get_icon":
            check()
            owner = _renderer(False)

            def get_icon(name: str, ICON_PATH: Optional[Path]) -> Image.Image:
                check()
                _classic_label(name)
                path = None if ICON_PATH is None else _safe_image(ICON_PATH)
                return owner.get_icon(name, path)

            return _publish(port, get_icon)
        raise AttributeError(name)

    port.__getattr__ = get
