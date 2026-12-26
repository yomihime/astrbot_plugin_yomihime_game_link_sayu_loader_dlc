"""Core help uses this generation's registered prefix, help catalog and artwork."""

import asyncio
from contextlib import ExitStack
import json
from pathlib import Path as Path
from typing import Dict, Literal

from PIL import Image as Image

from gsuid_core.help.draw_new_plugin_help import TEXT_PATH, get_new_help
from gsuid_core.help.model import PluginHelp
from gsuid_core.help.utils import ICON
from gsuid_core.sv import get_plugin_available_prefix
from gsuid_core.utils.plugins_config.gs_config import sp_config
from gsuid_core.version import __version__
from plugin_data_store import storage_lifetime
from plugin_help import _safe_image, asset_root, open_help_image
from port_errors import Unsupported

_check = storage_lifetime()
HELP_DATA = asset_root() / "help.json"
help_mode: Literal["light", "dark"] = sp_config.get_config("HelpMode").data


def _read_catalog():
    _check()
    with _safe_image(HELP_DATA).open("rb") as stream:
        data = stream.read(1024 * 1024 + 1)
    if len(data) > 1024 * 1024:
        raise Unsupported("oversized help catalog")
    return json.loads(data)


async def get_help_data() -> Dict[str, PluginHelp]:
    data = await asyncio.to_thread(_read_catalog)
    _check()
    return data


async def get_master_help_data() -> Dict[str, PluginHelp]:
    return await get_help_data()


async def draw_core_help(pm: int):
    from gsuid_core.help.utils import plugins_help

    data = await get_help_data()
    data.update(plugins_help)
    prefix = get_plugin_available_prefix("core_command")
    light = help_mode == "light"
    with ExitStack() as files:
        item = (
            files.enter_context(open_help_image(TEXT_PATH / "item_bg_light.png"))
            if light
            else None
        )
        return await get_new_help(
            plugin_name="GsCore",
            plugin_info={f"v{__version__}": ""},
            plugin_icon=files.enter_context(open_help_image(ICON)),
            plugin_help=data,
            plugin_prefix=prefix,
            item_bg=item,
            need_cover=light,
            help_mode=help_mode,
            pm=pm,
        )
