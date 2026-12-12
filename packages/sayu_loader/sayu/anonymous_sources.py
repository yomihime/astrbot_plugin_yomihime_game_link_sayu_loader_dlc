"""Exact public GET resources, shared by the sealed worker and its module."""

import ipaddress
import json
from typing import NamedTuple
from urllib.parse import urlencode

# Each key selects one complete request. No input from a chat or from the
# worker is interpolated into a host, path, query, header or body.
# Older fixed-IP reads apply wherever that module already holds a bound scope.
# Catalog reads are restricted to top-level public-data commands.
READ_POLICIES = {
    "starrail": ("sayusr", frozenset({"query", "direct"}), True),
    "waves": ("sayuww", None, False),
    "genshin": ("sayugs", frozenset({"query", "direct"}), True),
}
PROFILE_MODULES = {key: policy[0] for key, policy in READ_POLICIES.items()}


def route_for_read(profile, context):
    if context is None or profile not in READ_POLICIES:
        return None
    route, capabilities, root_command = READ_POLICIES[profile]
    if capabilities is not None and context.capability_id not in capabilities:
        return None
    if root_command and (
        getattr(context, "origin", None) != "command"
        or getattr(context, "parent_id", None) is not None
    ):
        return None
    return route


SOURCES = {
    "sayuww": {
        "sayu_kuro_ip": ("event.kurobbs.com", "/event/ip", (), "ip_text"),
        "sayu_ipify": ("api.ipify.org", "/", (("format", "json"),), "ip_json"),
        "sayu_httpbin": ("httpbin.org", "/ip", (), "origin_json"),
    }
}
MAX_BODY = 4096


class Dataset(NamedTuple):
    route: str
    source: str
    host: str
    path: str
    query: tuple = ()
    headers: tuple = ()

    @property
    def url(self):
        suffix = "?" + urlencode(self.query) if self.query else ""
        return f"https://{self.host}{self.path}{suffix}"


# Paths, authentication-free queries and header values are constants from
# the pinned readers. No chat input, cookie or user ID is interpolated.
_WAVES = ("sayuww", "sayu_waves_stats", "wh.loping151.site")
_TEYVAT = ("sayugs", "sayu_teyvat", "api.lelaer.com")
_JSON = (("content-type", "application/json"),)
_TEYVAT_AGENT = (("user-agent", "GenshinUID & GsCore"),)
_ANN_HOST = "hk4e-api-static.mihoyo.com"
_ANN_PATH = "/common/hk4e_cn/announcement/api/"
# These are ann()'s fixed anonymous defaults. The request selector does not
# accept parameters from the caller, including a different UID or region.
_ANN_QUERY = (
    ("game", "hk4e"), ("game_biz", "hk4e_cn"), ("lang", "zh-cn"),
    ("bundle_id", "hk4e_cn"), ("level", "57"), ("platform", "pc"),
    ("region", "cn_gf01"), ("uid", "114514"),
)
DATASETS = {
    "tower": Dataset(*_WAVES, "/api/waves/abyss/appear_rate", headers=_JSON),
    "slash": Dataset(*_WAVES, "/api/waves/slash/appear_rate", headers=_JSON),
    "pool": Dataset(*_WAVES, "/api/waves/pool/list", headers=_JSON),
    "hold": Dataset(*_WAVES, "/api/waves/hold/rates"),
    "matrix": Dataset(*_WAVES, "/api/waves/matrix/appear_rate", (("char_id", "0"),), _JSON),
    "abyss": Dataset(
        *_TEYVAT, "/ys/getAbyssRank.php", (("star", "all"), ("role", "all")), _TEYVAT_AGENT
    ),
    **{
        selector: Dataset("sayugs", "sayu_ann_list", _ANN_HOST, _ANN_PATH + endpoint, _ANN_QUERY)
        for selector, endpoint in (
            ("announcement_list", "getAnnList"),
            ("announcement_content", "getAnnContent"),
        )
    },
    "rerun": Dataset(*_TEYVAT, "/ys/getRerunList.php", headers=_TEYVAT_AGENT),
}
HAKUSH_SOURCE = "sayu_hakush"
HAKUSH_HOST = "api.hakush.in"
HAKUSH_HEADER = (("user-agent", "gsuid-utils/0.12.2"),)
DATASET_SOURCES = frozenset(item.source for item in DATASETS.values()) | {HAKUSH_SOURCE}
DATASET_BODY_LIMIT = 1024 * 1024


def hakush_dataset(route, selector):
    from .public_ids import IDS

    if type(selector) is not str or route not in PROFILE_MODULES.values():
        return None
    kind, sep, role = selector.partition(":")
    if kind not in ("character", "weapon"):
        return None
    if sep:
        if role not in IDS.get(kind, ()):
            return None
        path = f"/gi/data/zh/{kind}/{role}.json"
    else:
        path = f"/gi/data/{kind}.json"
    return Dataset(route, HAKUSH_SOURCE, HAKUSH_HOST, path, headers=HAKUSH_HEADER)


def dataset_command(route, context):
    return (
        context is not None
        and context.module_id == f"sayu_loader/{route}"
        and context.capability_id in ("query", "direct")
        and context.origin == "command"
        and context.parent_id is None
    )


def target(spec):
    domain, path, query, _shape = spec
    return "https://" + domain + path + ("?" + urlencode(query) if query else "")


def valid_body(shape, body):
    """Validate the declared representation without rewriting upstream bytes."""
    try:
        text = body.decode("ascii")
        if shape == "ip_text":
            values = [text]
        elif shape in ("ip_json", "origin_json"):
            key = "ip" if shape == "ip_json" else "origin"
            pairs = json.loads(text, object_pairs_hook=tuple)
            if not isinstance(pairs, tuple) or len(pairs) != 1 or pairs[0][0] != key:
                return False
            value = pairs[0][1]
            if not isinstance(value, str):
                return False
            values = value.split(",") if shape == "origin_json" else [value]
        else:
            return False
        if len(values) > 8 or any("%" in value for value in values):
            return False
        for value in values:
            ipaddress.ip_address(value.strip(" \t\r\n"))
        return True
    except (ValueError, RecursionError):
        return False
