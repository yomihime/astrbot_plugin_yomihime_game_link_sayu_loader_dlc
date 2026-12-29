"""Read public game-catalog JSON through the active host invocation."""

import re

from anonymous_http import get_dataset
from anonymous_sources import HAKUSH_SOURCE
from plugin_public_api import HEADER
from port_errors import Unsupported


async def read_json(url, method, header, params, data):
    from httpx2 import Response
    from gsuid_core.utils.api.hakush.api import HAKUSH_BASE

    if method != "GET" or header != HEADER or params or data is not None:
        raise Unsupported("Hakush supports anonymous public catalog GET requests")
    if type(url) is not str or not url.startswith(HAKUSH_BASE + "/"):
        raise Unsupported("unknown Hakush origin")
    path = url[len(HAKUSH_BASE) + 1:]
    if path in ("character.json", "weapon.json"):
        selector = path.removesuffix(".json")
    else:
        detail = re.fullmatch(r"zh/(character|weapon)/([0-9]{1,16})\.json", path)
        if detail is None:
            raise Unsupported("unknown Hakush resource")
        selector = ":".join(detail.groups())
    status, body = await get_dataset(selector, HAKUSH_SOURCE, {"total": 4})
    return Response(status, content=body).json()
