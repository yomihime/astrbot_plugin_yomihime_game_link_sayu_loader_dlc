"""Plugin status callbacks and native broadcast message types; generation-local state."""

import asyncio
import sys
from collections.abc import Awaitable, Callable
from typing import NamedTuple, TypedDict

from PIL import Image


class PluginStatus(TypedDict):
    icon: Image.Image
    status: dict[str, Callable[..., Awaitable[str | int | float]]]


class PluginRow(NamedTuple):
    name: str
    icon: Image.Image
    badges: list[tuple[str, str | int | float]]


async def collect_status(runtime, models):
    """Mirror the ordered three-badge collection in status.draw_status at 96cd7353."""
    from plugin_status_inventory import status_inventory
    from port_errors import Unsupported

    rows = []
    async with status_inventory(runtime, models) as view:
        for name, entry in runtime.status.plugins_status.items():
            badges = []
            for key, callback in entry["status"].items():
                view.check()
                try:
                    async with asyncio.timeout(35):
                        value = await callback()
                except (Unsupported, NotImplementedError, ImportError):
                    # Report unavailable host capabilities to the adapter.
                    raise
                except TimeoutError:
                    value = "超时"
                except Exception:
                    value = "未知"
                view.check()
                if view.refused:
                    raise Unsupported("invalid status query")
                badges.append((key, value))
                if len(badges) == 3:
                    break
            rows.append(PluginRow(name, entry["icon"], badges))
    return rows


def install_status(package):
    from gsuid_core.models import Message

    class BoardCastMsg(TypedDict):
        bot_id: str
        messages: list[Message]

    class BoardCastMsgDict(TypedDict):
        private_msg_dict: dict[str, list[BoardCastMsg]]
        group_msg_dict: dict[str, BoardCastMsg]

    status = {}

    def register_status(ICON, plugin_name, plugin_status):
        if sys.modules.get(module.__name__) is not module or module.retired:
            from port_errors import Unsupported

            raise Unsupported("status registry is retired")
        status[plugin_name] = {"icon": ICON, "status": plugin_status}

    package("gsuid_core.status")
    package("gsuid_core.status.models").PluginStatus = PluginStatus
    module = package("gsuid_core.status.plugin_status")
    module.PluginStatus = PluginStatus
    module.retired = False
    module.plugins_status = status
    module.register_status = register_status
    package("gsuid_core.utils.boardcast")
    types = package("gsuid_core.utils.boardcast.models")
    types.BoardCastMsg = BoardCastMsg
    types.BoardCastMsgDict = BoardCastMsgDict
