"""Pinned GsCore owner GET routes and the claims each upstream request selects."""

import re


MAX_BODY = 8 * 1024 * 1024
MODULES = {"genshin": "sayugs", "starrail": "sayusr"}
HOSTS = {"cn": "api-takumi-record.mihoyo.com", "os": "bbs-api-os.hoyolab.com"}
SOURCES = {"cn": "sayu_player_cn", "os": "sayu_player_os"}
ROUTES = {}
REGIONS = {
    ("sayugs", "cn"): {"cn_gf01", "cn_qd01"},
    ("sayugs", "os"): {"os_usa", "os_euro", "os_asia", "os_cht"},
    ("sayusr", "cn"): {"prod_gf_cn", "prod_qd_cn"},
    ("sayusr", "os"): {
        "prod_official_usa",
        "prod_official_euro",
        "prod_official_asia",
        "prod_official_cht",
    },
}
for module, short, note in (
    ("sayugs", "gs", "genshin/api/dailyNote"),
    ("sayusr", "sr", "hkrpg/api/note"),
):
    for territory, host in HOSTS.items():
        prefix = "/game_record/app/" if territory == "cn" else "/game_record/"
        ROUTES[module, f"sayu_{short}_note_{territory}"] = (
            host,
            prefix + note,
            territory,
            "role",
        )
        ROUTES[module, f"sayu_record_card_{territory}"] = (
            host,
            "/game_record/card/wapi/getGameRecordCard",
            territory,
            "account",
        )


def digits(value):
    return type(value) is str and re.fullmatch(r"[0-9]{1,32}", value) is not None


def matches(module, source, account_id, role_id, region):
    spec = ROUTES.get((module, source))
    if spec is None or not digits(account_id):
        return False
    if spec[3] == "account":
        return role_id is None and region is None
    return (
        digits(role_id) and type(region) is str and region in REGIONS[module, spec[2]]
    )
