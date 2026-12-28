"""Pinned publisher routes and the owner claims each operation requires."""

import json
import re
from dataclasses import dataclass
from datetime import date


MAX_BODY = 8 * 1024 * 1024
MODULES = {"genshin": "sayugs", "starrail": "sayusr"}
HOSTS = {"cn": "api-takumi-record.mihoyo.com", "os": "bbs-api-os.hoyolab.com"}
SOURCES = {"cn": "sayu_player_cn", "os": "sayu_player_os"}
ROLE_DEVICE = "sayu_role_device"
ROLE_COOKIES = {"cn": "sayu_gs_badge_cn", "os": "sayu_gs_badge_os"}
CALCULATOR_HOSTS = {"cn": "api-takumi.mihoyo.com", "os": "sg-public-api.hoyolab.com"}
CALCULATOR_PATHS = {
    "calculate": "/event/e20200928calculate/v1/sync/avatar/detail",
    "compute": "/event/e20200928calculate/v3/batch_compute",
}
CALCULATOR_SOURCES = {
    f"sayu_gs_{name}_{region}": f"sayu_calc_{region}"
    for region in CALCULATOR_HOSTS for name in CALCULATOR_PATHS
}
# Some publisher APIs share a resource origin across territories. The role
# region still comes from a matching owner grant, independently of the host.
LEDGER_ROUTES = {
    ("sayugs", "sayu_gs_ledger_cn"): (
        "hk4e-api.mihoyo.com", "/event/ys_ledger/monthInfo", "cn", "role",
    ),
    ("sayugs", "sayu_gs_ledger_os"): (
        "sg-hk4e-api.hoyolab.com", "/event/ysledgeros/month_info", "os", "role",
    ),
    ("sayusr", "sayu_sr_ledger"): (
        "api-takumi.mihoyo.com", "/event/srledger/month_info", "both", "role",
    ),
}
REQUEST_ID_READS = {"sayu_gs_ledger_cn": "x-rpc-device_id"}
LEDGER_ARGUMENTS = {
    "sayu_gs_ledger_cn": (
        ("act_id", "e202009291139501"), ("month", "0"),
        ("bbs_presentation_style", "fullscreen"), ("bbs_auth_required", "true"),
        ("utm_source", "bbs"), ("utm_medium", "mys"), ("utm_campaign", "icon"),
    ),
    "sayu_gs_ledger_os": (("act_id", "e202009291139501"), ("month", "0")),
}

@dataclass(frozen=True)
class ActivityRead:
    forward_role: bool
    forward_proof: bool
    application: str
    activity: str

    @property
    def requires_device(self):
        # Native GET adds device metadata for a uid query or an overseas DS.
        return self.forward_role or self.forward_proof


ACTIVITY_READS = {}
DIRECT_ROLE_GETS = dict(LEDGER_ROUTES)
DIRECT_ROLE_GETS["sayusr", "sayu_sr_calc_cn"] = (
    "api-takumi.mihoyo.com", "/event/rpgcalc/avatar/detail", "cn", "role",
)
for game, application, region, host, path, activity in (
    ("gs", "hk4e", "cn", "api-takumi.mihoyo.com", "/event/luna/hk4e", "e202311201442471"),
    ("gs", "hk4e", "os", "sg-hk4e-api.hoyolab.com", "/event/sol", "e202102251931481"),
    ("sr", "hkrpg", "cn", "api-takumi.mihoyo.com", "/event/luna", "e202304121516551"),
    ("sr", "hkrpg", "os", "sg-public-api.hoyolab.com", "/event/luna/os", "e202303301540311"),
):
    for operation in ("info", "home"):
        resource = f"sayu_{game}_{operation}_{region}"
        ACTIVITY_READS[resource] = ActivityRead(operation == "info", region == "os", application, activity)
        DIRECT_ROLE_GETS["sayu" + game, resource] = (host, f"{path}/{operation}", region, "role")

@dataclass(frozen=True)
class FixedRoleGet:
    forward_proof: bool
    flags: tuple


# The public endpoint client and low-level callers can share a URL but
# require distinct issuer policies. Never infer proof forwarding from the URL.
FIXED_GETS = {}
for territory, host in HOSTS.items():
    for signed in (True, False):
        profile = "hard" if signed else "app_hard"
        resource = f"sayu_gs_{profile}_{territory}"
        prefix = "/game_record/" if signed and territory == "os" else "/game_record/app/"
        DIRECT_ROLE_GETS["sayugs", resource] = (
            host, prefix + "genshin/api/hard_challenge", territory, "role",
        )
        FIXED_GETS[resource] = FixedRoleGet(signed, (("need_detail", True),))


@dataclass(frozen=True)
class OrderedRoleGet:
    path: str
    prefix: tuple
    suffix: tuple
    signed: bool
    extra_cookie_first: bool

    def projection(self):
        return ["ordered-role-get-v1", [name for name, _ in self.prefix], self.signed]


_DRAW_FIELDS = (("game_biz", "hk4e_cn"), ("activity_id", 20220301153521))
ORDERED_GETS = {
    "sayu_gs_regtime_cn": OrderedRoleGet(
        "/event/e20220928anniversary/game_data",
        (("game_biz", "hk4e_cn"), ("lang", "zh-cn")), (), True, True,
    ),
    "sayu_gs_draw_index_cn": OrderedRoleGet(
        "/event/birthdaystar/account/index", (("lang", "zh-cn"),), _DRAW_FIELDS, False, False,
    ),
    "sayu_gs_draw_calendar_cn": OrderedRoleGet(
        "/event/birthdaystar/account/calendar",
        (("lang", "zh-cn"),), (*_DRAW_FIELDS, ("year", 2023)), False, False,
    ),
}
for resource, profile in ORDERED_GETS.items():
    DIRECT_ROLE_GETS["sayugs", resource] = ("hk4e-api.mihoyo.com", profile.path, "cn", "role")

ROLE_PROFILE = "role_session_v1"
ROLE_SESSIONS = {region: f"sayu_gs_key_{region}" for region in ("cn", "os")}
PRIVATE_HISTORY = {
    "sayu_gs_history_cn": ("public-operation-hk4e.mihoyo.com", "cn"),
    "sayu_gs_history_os": ("public-operation-hk4e-sg.hoyoverse.com", "os"),
}
HISTORY_LAYOUT = (
    ("authkey_ver", "1"), ("sign_type", "2"), ("auth_appid", "webview_gacha"),
    ("init_type", "@gacha_type"), ("gacha_id", "fecafa7b6560db5f3182222395d88aaa6aaac1bc"),
    ("timestamp", "@timestamp"), ("lang", "zh-cn"), ("device_type", "mobile"),
    ("plat_type", "ios"), ("region", "@region"), ("authkey", "@credential"),
    ("game_biz", None), ("gacha_type", "@gacha_type"), ("page", "@page"),
    ("size", "20"), ("end_id", "@end_id"),
)


def history_projection(overseas):
    business = "hk4e_global" if overseas else "hk4e_cn"
    return ["private-query-v1", [(key, value or business) for key, value in HISTORY_LAYOUT], overseas]


def valid_role_session(data):
    return (
        type(data) is dict and set(data) == {"authkey", "sign_type", "authkey_ver"}
        and issued_reference("session", data["authkey"]) and data["authkey"].startswith("ygls1_")
        and _uint(data["sign_type"]) and _uint(data["authkey_ver"])
    )


for resource, (host, territory) in PRIVATE_HISTORY.items():
    DIRECT_ROLE_GETS["sayugs", resource] = (host, "/gacha_info/api/getGachaLog", territory, "role")

ROUTES = dict(DIRECT_ROLE_GETS)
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
ROLE_RESOURCES = {
    "sayugs": {"sayu_gs_note": "genshin/api/dailyNote"},
    "sayusr": {"sayu_sr_note": "hkrpg/api/note"},
}
# These signed requests select an enrolled application/device profile in
# addition to the role and cookie. Other routes cannot submit this comparison.
APPLICATION_RECORDS = {
    ("sayusr", "sayu_sr_avatar_os"): "/game_record/hkrpg/api/avatar/info",
    ("sayusr", "sayu_sr_index_os"): "/game_record/hkrpg/api/index",
    ("sayusr", "sayu_sr_challenge_os"): "/game_record/hkrpg/api/challenge",
    ("sayusr", "sayu_sr_rogue_tourn_os"): "/game_record/hkrpg/api/rogue_tourn",
}
_CHALLENGE_NAMES = ("challenge", "challenge_story", "challenge_boss", "challenge_peak")
CN_CHALLENGES = frozenset(f"sayu_sr_{name}_cn" for name in _CHALLENGE_NAMES)
DOMESTIC_RECORDS = {
    ("sayugs", "sayu_gs_index_cn"): "/game_record/app/genshin/api/index",
    ("sayugs", "sayu_gs_gcg_info_cn"): "/game_record/app/genshin/api/gcg/basicInfo",
    ("sayugs", "sayu_gs_gcg_deck_cn"): "/game_record/app/genshin/api/gcg/deckList",
    ("sayugs", "sayu_gs_combat_cn"): "/game_record/app/genshin/api/role_combat",
    ("sayugs", "sayu_gs_abyss_cn"): "/game_record/app/genshin/api/spiralAbyss",
    ("sayugs", "sayu_gs_season_cn"): "/game_record/genshin/wapi/query_tool",
    ("sayugs", "sayu_gs_char_detail_cn"): "/game_record/app/genshin/api/character/detail",
    ("sayugs", "sayu_gs_char_list_cn"): "/game_record/app/genshin/api/character/list",
    ("sayugs", "sayu_gs_calendar_cn"): "/game_record/app/genshin/api/act_calendar",
    ("sayugs", "sayu_gs_achievement_cn"): "/game_record/app/genshin/api/achievement",
    ("sayusr", "sayu_sr_basic_cn"): "/game_record/app/hkrpg/api/role/basicInfo",
    ("sayusr", "sayu_sr_avatar_cn"): "/game_record/app/hkrpg/api/avatar/info",
    **{
        ("sayusr", f"sayu_sr_{name}_cn"): f"/game_record/app/hkrpg/api/{name}"
        for name in (
            "index", *_CHALLENGE_NAMES,
            "rogue", "rogue_locust", "rogue_tourn", "grid_fight",
        )
    },
}
SESSION_RECORDS = {
    ("sayusr", "sayu_sr_widget_cn"): "/game_record/app/hkrpg/aapi/widget",
    ("sayugs", "sayu_gs_widget_cn"): "/game_record/genshin/aapi/widget/v2",
}
WEB_SESSION_ARGUMENTS = {"sayu_gs_widget_cn": (("game_id", 2),)}
REQUIRED_APPLICATION_READS = frozenset({
    *DIRECT_ROLE_GETS,
    *SESSION_RECORDS,
    *APPLICATION_RECORDS,
    *DOMESTIC_RECORDS,
    ("sayusr", "sayu_sr_note_cn"),
    ("sayugs", "sayu_gs_note_cn"),
    *(("sayugs", f"sayu_gs_{name}_cn") for name in CALCULATOR_PATHS),
})
APPLICATION_READS = frozenset({
    *REQUIRED_APPLICATION_READS,
    *((module, f"sayu_record_card_{territory}") for module in MODULES.values() for territory in HOSTS),
    ("sayusr", "sayu_sr_note_os"),
    ("sayugs", "sayu_gs_app_combat_os"),
})
# Native overseas enrollment persists the account's published device identity
# on the game-role row. Domestic device enrollment uses a different contract.
OVERSEAS_ENROLLED_RECORDS = {
    "sayugs": {
        **{f"sayu_gs_{name}_os": path for name, path in CALCULATOR_PATHS.items()},
        "sayu_gs_index_os": "/game_record/genshin/api/index",
        "sayu_gs_gcg_info_os": "/game_record/genshin/api/gcg/basicInfo",
        "sayu_gs_gcg_deck_os": "/game_record/genshin/api/gcg/deckList",
        "sayu_gs_combat_os": "/game_record/genshin/api/role_combat",
        "sayu_gs_app_combat_os": "/game_record/app/genshin/api/role_combat",
        "sayu_gs_abyss_os": "/game_record/genshin/api/spiralAbyss",
        "sayu_gs_season_os": "/game_record/genshin/wapi/query_tool",
        "sayu_gs_char_detail_os": "/game_record/genshin/api/character/detail",
        "sayu_gs_char_list_os": "/game_record/genshin/api/character/list",
        "sayu_gs_calendar_os": "/game_record/genshin/api/act_calendar",
        "sayu_gs_achievement_os": "/game_record/genshin/api/achievement",
    }
}
ROLE_JSON = {
    **dict.fromkeys(FIXED_GETS),
    "sayu_gs_compute_cn": "items",
    "sayu_gs_compute_os": "items",
    "sayu_gs_char_detail_cn": "character_ids",
    "sayu_gs_char_list_cn": "character_ids",
    "sayu_gs_calendar_cn": None,
    "sayu_gs_achievement_cn": None,
    "sayu_gs_char_detail_os": "character_ids",
    "sayu_gs_char_list_os": None,
    "sayu_gs_calendar_os": None,
    "sayu_gs_achievement_os": None,
}


def role_parameters(resource):
    if resource in PRIVATE_HISTORY:
        return "uid", "region"
    if resource in ORDERED_GETS:
        return "badge_uid", "badge_region"
    if resource == "sayu_gs_ledger_cn":
        return "bind_uid", "bind_region"
    if resource in ACTIVITY_READS or resource in CALCULATOR_SOURCES or resource in (
        "sayu_gs_ledger_os", "sayu_sr_ledger", "sayu_sr_calc_cn",
    ):
        return "uid", "region"
    return "role_id", "server"


def _uint(value):
    return type(value) is int and 0 <= value <= 2**31 - 1


def _label(value):
    return type(value) is str and 0 < len(value) <= 128 and value.isprintable()


def _levels(value, *, weapon):
    fields = {"id", "name", "max_level", "levelRange", "level_current", "level_target"}
    fields.update(("weapon_cat_id", "weapon_level", "is_recommend") if weapon else ("group_id",))
    if type(value) is not dict or set(value) != fields or not _label(value["name"]):
        return False
    levels = value["levelRange"]
    if type(levels) is not list or len(levels) != 2 or not all(map(_uint, levels)):
        return False
    if weapon:
        if type(value["is_recommend"]) is not bool:
            return False
    elif not (_uint(value["group_id"]) or digits(value["group_id"])):
        return False
    return (_uint(value["id"]) or digits(value["id"])) and all(
        _uint(value[k]) for k in fields - {"id", "group_id", "name", "levelRange", "is_recommend"}
    )


def _compute_item(value):
    numbers = {"avatar_id", "avatar_level_current", "avatar_level_target", "element_attr_id", "level"}
    fields = numbers | {"name", "skill_list"}
    if type(value) is not dict or set(value) not in (fields, fields | {"weapon"}):
        return False
    skills = value["skill_list"]
    return (
        all(_uint(value[key]) for key in numbers) and _label(value["name"])
        and type(skills) is list and len(skills) <= 32
        and all(_levels(skill, weapon=False) for skill in skills)
        and ("weapon" not in value or _levels(value["weapon"], weapon=True))
    )


def role_body(resource, fields):
    """Return only the input fields permitted alongside the issuer's role."""
    if resource in FIXED_GETS:
        fixed = FIXED_GETS[resource].flags
        if type(fields) is not dict or len(fields) != len(fixed) or any(
            fields.get(name) is not value for name, value in fixed
        ):
            raise ValueError("invalid fixed role JSON")
        return dict(fixed)
    key = ROLE_JSON[resource]
    if type(fields) is not dict or set(fields) != ({key} if key else set()):
        raise ValueError("unexpected player JSON fields")
    if key is None:
        return {}
    ids = fields[key]
    batch = resource in CALCULATOR_SOURCES
    if type(ids) is not list or len(ids) > (256 if batch else 128) or not all(
        (type(value) is int and 0 <= value <= 2**53 - 1) or digits(value)
        or (batch and _compute_item(value))
        for value in ids
    ):
        raise ValueError("invalid role identifier list")
    if batch and (not ids or len(json.dumps(fields, separators=(",", ":"))) > 524288):
        raise ValueError("invalid role batch size")
    return {key: list(ids)}


for module, resources in ROLE_RESOURCES.items():
    for territory, host in HOSTS.items():
        prefix = "/game_record/app/" if territory == "cn" else "/game_record/"
        for resource, path in resources.items():
            ROUTES[module, f"{resource}_{territory}"] = (
                host, prefix + path, territory, "role",
            )
        ROUTES[module, f"sayu_record_card_{territory}"] = (
            host,
            "/game_record/card/wapi/getGameRecordCard",
            territory,
            "account",
        )
for module, resources in OVERSEAS_ENROLLED_RECORDS.items():
    for resource, path in resources.items():
        host = CALCULATOR_HOSTS["os"] if resource in CALCULATOR_SOURCES else HOSTS["os"]
        ROUTES[module, resource] = (host, path, "os", "role")

for key, path in APPLICATION_RECORDS.items():
    ROUTES[key] = (HOSTS["os"], path, "os", "role")
for key, path in DOMESTIC_RECORDS.items():
    ROUTES[key] = (HOSTS["cn"], path, "cn", "role")
for key, path in SESSION_RECORDS.items():
    ROUTES[key] = (HOSTS["cn"], path, "cn", "session")
for name, path in CALCULATOR_PATHS.items():
    ROUTES["sayugs", f"sayu_gs_{name}_cn"] = (CALCULATOR_HOSTS["cn"], path, "cn", "role")


def player_policies(module, declared):
    """Resolve approved issuer families without replacing the live module ID."""
    if not declared:
        return (module,) if module in MODULES.values() else ()
    if (
        module in (*MODULES.values(), FORM_MODULE)
        or not module or type(declared) is not tuple
        or any(name not in MODULES.values() for name in declared)
        or len(set(declared)) != len(declared)
    ):
        raise ValueError("invalid player API binding")
    return declared


def resource_policy(policies, source):
    """The only shared resources are identical publisher account lookups."""
    names = [name for name in policies if (name, source) in ROUTES]
    if not names:
        return None
    spec = ROUTES[names[0], source]
    if len(names) > 1 and (
        spec[3] != "account" or any(ROUTES[name, source] != spec for name in names)
    ):
        raise ValueError("ambiguous player API binding")
    return names[0]


def resolve_route(module, url, *, unsigned=False):
    for (owner, resource), spec in ROUTES.items():
        host, path, _, _ = spec
        target = f"https://{host}{path}"
        if owner == module and (url == target or (resource in ORDERED_GETS and url == target + "?")):
            if resource in FIXED_GETS and FIXED_GETS[resource].forward_proof == unsigned:
                continue
            return resource, spec
    return None


def role_arguments(resource, fields):
    """Normalize extra GET arguments at both ends of the worker channel."""
    if type(fields) is not dict:
        raise ValueError("invalid role query")
    if resource in PRIVATE_HISTORY:
        names = ("gacha_type", "timestamp", "page", "end_id")
        if (
            set(fields) != set(names)
            or type(fields["gacha_type"]) is not str
            or not re.fullmatch("[1-9][0-9]{0,4}", fields["gacha_type"])
            or not _uint(fields["timestamp"]) or not _uint(fields["page"]) or fields["page"] == 0
            or type(fields["end_id"]) is not str
            or not re.fullmatch("0|[1-9][0-9]{0,19}", fields["end_id"])
            or int(fields["end_id"]) >= 2**64
        ):
            raise ValueError("invalid private history cursor")
        return tuple((key, str(fields[key])) for key in names)
    if resource in ORDERED_GETS:
        spec = ORDERED_GETS[resource]
        required = spec.prefix + spec.suffix
        if len(fields) != len(required) or any(
            type(fields.get(k)) is not type(v) or fields[k] != v for k, v in required
        ):
            raise ValueError("unapproved ordered role parameters")
        return tuple((k, str(v)) for k, v in required)
    if resource in ("sayu_sr_avatar_cn", "sayu_sr_avatar_os"):
        flag = fields.get("need_wiki")
        if set(fields) != {"need_wiki"} or type(flag) is not str or flag not in ("true", "false"):
            raise ValueError("invalid role detail option")
        return (("need_wiki", flag),)
    if resource == "sayu_sr_calc_cn":
        item = fields.get("item_id")
        if type(item) is not str or not re.fullmatch("[1-9][0-9]{0,9}", item) or not _uint(int(item)):
            raise ValueError("invalid item identifier")
        expected = {
            "game": "hkrpg", "lang": "zh-cn", "item_id": item,
            "tab_from": "TabOwned", "change_target_level": "0",
        }
        if fields != expected or any(type(v) is not str for v in fields.values()):
            raise ValueError("invalid character detail arguments")
        return tuple(expected.items())
    if resource in ACTIVITY_READS:
        expected = {"act_id": ACTIVITY_READS[resource].activity, "lang": "zh-cn"}
        if fields != expected or not all(type(v) is str for v in fields.values()):
            raise ValueError("unregistered activity query")
        return tuple(expected.items())
    if resource == "sayu_sr_ledger":
        month = fields.get("month")
        if set(fields) != {"month"} or type(month) is not int or not 1 <= month <= 12:
            raise ValueError("invalid ledger month")
        return (("month", str(month)),)
    if resource in WEB_SESSION_ARGUMENTS or resource in LEDGER_ARGUMENTS:
        required = WEB_SESSION_ARGUMENTS.get(resource) or LEDGER_ARGUMENTS[resource]
        if len(fields) != len(required) or any(
            type(fields.get(k)) is not type(v) or fields[k] != v for k, v in required
        ):
            raise ValueError("unregistered resource arguments")
        return tuple((k, str(v)) for k, v in required)
    if resource in ("sayu_gs_calculate_cn", "sayu_gs_calculate_os"):
        if set(fields) == {"avatar_id"} and _uint(fields["avatar_id"]):
            return (("avatar_id", str(fields["avatar_id"])),)
    elif resource in ("sayu_gs_combat_os", "sayu_gs_app_combat_os", "sayu_gs_combat_cn"):
        if set(fields) <= {"need_detail", "active"} and fields.get("need_detail") is True:
            pairs = (("need_detail", "true"),)
            if "active" not in fields:
                return pairs
            if type(fields["active"]) is int and fields["active"] in (1, 2):
                return pairs + (("active", str(fields["active"])),)
    elif resource == "sayu_sr_rogue_locust_cn":
        if fields == {"need_detail": "true"}:
            return (("need_detail", "true"),)
    elif resource in CN_CHALLENGES or resource in (
        "sayu_gs_abyss_os", "sayu_gs_abyss_cn", "sayu_sr_challenge_os", "sayu_sr_rogue_cn",
    ):
        required = {}
        if resource in CN_CHALLENGES:
            required = {"isPrev": "true", "need_all": "true"}
        elif resource == "sayu_sr_challenge_os":
            required = {"need_all": "true"}
        elif resource == "sayu_sr_rogue_cn":
            required = {"need_detail": "true"}
        periods = ("1", "2")
        if resource == "sayu_sr_rogue_cn":
            periods = ("3",)
        elif resource == "sayu_sr_challenge_peak_cn":
            periods = ("1", "3")
        if fields.get("schedule_type") in periods:
            expected = {**required, "schedule_type": fields["schedule_type"]}
            if fields == expected:
                return tuple(expected.items())
    elif resource in ("sayu_gs_season_os", "sayu_gs_season_cn"):
        keys = ("year", "month", "day")
        if set(fields) == set(keys) and all(
            type(v) is str and re.fullmatch("[1-9][0-9]{0,3}", v) for v in fields.values()
        ):
            date(*(int(fields[key]) for key in keys))
            return tuple((key, fields[key]) for key in keys)
    elif not fields:
        return ()
    raise ValueError("unapproved role arguments")


def digits(value):
    return type(value) is str and re.fullmatch(r"[0-9]{1,32}", value) is not None


REFERENCE_KINDS = {"session": "ygls1_", "cookie": "yglc1_"}
DEVICE_STAGES = ("device_register", "device_login", "device_save")
DEVICE_OPERATIONS = (*DEVICE_STAGES, "device_initialize")


def valid_device_result(code, metadata):
    if type(code) is not int or not -(2**31) <= code < 2**31:
        return False
    if type(metadata) is not list or len(metadata) != 4:
        return False
    return all(
        type(value) is str and re.fullmatch(pattern, value)
        for value, pattern in zip(metadata, (
            "[a-zA-Z0-9_-]{8,64}", "[a-zA-Z0-9_-]{8,64}",
            "[a-zA-Z0-9_-]{8,64}", "[0-9]{13}",
        ), strict=True)
    )


def issued_reference(kind, value):
    prefix = REFERENCE_KINDS.get(kind)
    if kind == "session" and type(value) is str:
        value = value.removeprefix("v2_")
    return (
        prefix is not None
        and type(value) is str
        and value.startswith(prefix)
        and re.fullmatch("[0-9a-f]{64}", value[len(prefix):]) is not None
    )


def valid_exchange_result(kind, code, reference):
    if type(code) is not int:
        return False
    if code == 0:
        return issued_reference(kind, reference)
    return -(2**31) <= code < 0 and reference is None


def valid_account_tokens(fields, source, kind, projection):
    """The private worker only accepts issuer references in their declared roles."""
    if type(fields) is not dict or not any(
        source == SOURCES[territory] and operation == kind and name == projection
        for (territory, operation), name in ACCOUNT_PROJECTIONS.items()
    ):
        return False
    if kind == "session":
        if "session" not in fields or set(fields) - {"session", "mid"}:
            return False
    elif "cookie_token" not in fields or (source == SOURCES["cn"] and "session" in fields):
        return False
    prefixes = {"session": "ygls1_", "ltoken": "ygll1_", "cookie_token": "yglc1_"}
    for name, value in fields.items():
        if type(value) is not str:
            return False
        if name == "mid":
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value):
                return False
        elif name not in prefixes or not re.fullmatch(
            r"(?:v2_)?" + prefixes[name] + "[0-9a-f]{64}", value
        ):
            return False
    return True


ACCOUNT_PROJECTIONS = {
    ("cn", "cookie"): "account_tokens_cn_v1",
    ("os", "cookie"): "account_tokens",
    ("cn", "session"): "app_session_cn_v1",
}
GAME_SESSION = "game_session_cn_v1"
PROFILE_TEXT = frozenset((
    "account_name", "email", "area_code", "mobile", "safe_area_code", "safe_mobile",
    "realname", "identity_code", "rebind_area_code", "rebind_mobile", "rebind_mobile_time",
))
PROFILE_LINK = frozenset(("thirdparty", "union_id", "nickname"))


def valid_game_session(data, account):
    """Accept only the pinned token and user-info schema, including linked identities."""
    if type(data) is not dict or set(data) != {"token", "user_info"}:
        return False
    token, info = data["token"], data["user_info"]
    if (
        type(token) is not dict or set(token) - {"token", "token_type", "name"}
        or not issued_reference("session", token.get("token"))
        or ("token_type" in token and type(token["token_type"]) is not int)
        or ("name" in token and type(token["name"]) is not str)
        or type(info) is not dict or set(info) != PROFILE_TEXT | {"aid", "mid", "links", "is_email_verify"}
        or info["aid"] != account or type(info["mid"]) is not str
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", info["mid"])
        or type(info["is_email_verify"]) is not int
        or any(type(info[key]) is not str for key in PROFILE_TEXT)
        or type(info["links"]) is not list or len(info["links"]) > 8
    ):
        return False
    return all(
        type(link) is dict and set(link) == PROFILE_LINK and all(type(v) is str for v in link.values())
        for link in info["links"]
    )


def matches(module, source, account_id, role_id, region):
    spec = ROUTES.get((module, source))
    if spec is None or not digits(account_id):
        return False
    if spec[3] == "account":
        return role_id is None and region is None
    territories = ("cn", "os") if spec[2] == "both" else (spec[2],)
    return digits(role_id) and type(region) is str and any(
        region in REGIONS[module, territory] for territory in territories
    )
# Publisher-approved account role discovery, available only through the host's
# separate, credential-aware fixed-form capability.
FORM_SOURCE = "sayu_waves_roles"
FORM_MODULE = "sayuww"
FORM_CAPABILITY = "account_remote"
FORM_HOST = "api.kurobbs.com"
FORM_PATH = "/gamer/role/list"
ROLE_SESSION_PATH = "/aki/roleBox/requestToken"


def role_session_target(role, region):
    return (digits(role) and type(region) is str
            and re.fullmatch("[0-9a-f]{32}", region) is not None)


FORM_PARAMETER = "gameId"
FORM_CHOICES = ("3", "2")
FORM_AGENT = ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_6 like Mac OS X) "
              "AppleWebKit/605.1.15 (KHTML, like Gecko)  KuroGameBox/3.5.0")
FORM_TYPE = "application/x-www-form-urlencoded; charset=utf-8"


@dataclass(frozen=True)
class OwnerForm:
    path: str
    headers: tuple[str, ...]
    constants: tuple[tuple[str, str], ...]
    role_scoped: bool = True


# Original private operations have different audiences and different wire
# credentials, even though all four requests use the same publisher origin.
OWNER_FORMS = {
    "session_status": OwnerForm(
        "/user/login/log", ("token", "devCode", "version"), (), role_scoped=False,
    ),
    "refresh_record": OwnerForm(
        "/aki/roleBox/akiBox/refreshData", ("did", "b-at", "devCode"), (("gameId", "3"),),
    ),
    "role_summary": OwnerForm(
        "/aki/roleBox/akiBox/baseData", ("did", "b-at", "devCode"), (("gameId", "3"),),
    ),
    "daily_record": OwnerForm(
        "/gamer/widget/game3/getData", ("token", "did", "b-at", "devCode"),
        (("type", "2"), ("sizeType", "1"), ("gameId", "3")),
    ),
}
OWNER_FORM_URLS = {"https://" + FORM_HOST + spec.path: key for key, spec in OWNER_FORMS.items()}


# Keys are the declared profile and private capability. Dispatchers consume the
# registered port, leaving protocol/host details in this source declaration.
FORM_BINDINGS = {("waves", FORM_CAPABILITY): FORM_MODULE}
REMOTE_FORM_PORTS = {(module, cap) for (_, cap), module in FORM_BINDINGS.items()}
PLAYER_BINDINGS = {(profile, "account"): module for profile, module in MODULES.items()}
PLAYER_BINDINGS.update(FORM_BINDINGS)
