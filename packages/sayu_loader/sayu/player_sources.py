"""Pinned publisher routes and the owner claims each operation requires."""

import json
import re
from dataclasses import dataclass
from datetime import date


MAX_BODY = 8 * 1024 * 1024
MODULES = {"genshin": "sayugs", "starrail": "sayusr"}
HOSTS = {"cn": "api-takumi-record.mihoyo.com", "os": "bbs-api-os.hoyolab.com"}
SOURCES = {"cn": "sayu_player_cn", "os": "sayu_player_os"}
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
for game, application, region, host, path, activity in (
    ("gs", "hk4e", "cn", "api-takumi.mihoyo.com", "/event/luna", "e202311201442471"),
    ("gs", "hk4e", "os", "sg-hk4e-api.hoyolab.com", "/event/sol", "e202102251931481"),
    ("sr", "hkrpg", "cn", "api-takumi.mihoyo.com", "/event/luna", "e202304121516551"),
    ("sr", "hkrpg", "os", "sg-public-api.hoyolab.com", "/event/luna/os", "e202303301540311"),
):
    for operation in ("info", "home"):
        resource = f"sayu_{game}_{operation}_{region}"
        ACTIVITY_READS[resource] = ActivityRead(operation == "info", region == "os", application, activity)
        DIRECT_ROLE_GETS["sayu" + game, resource] = (host, f"{path}/{operation}", region, "role")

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
    if resource == "sayu_gs_ledger_cn":
        return "bind_uid", "bind_region"
    if resource in ACTIVITY_READS or resource in CALCULATOR_SOURCES or resource in ("sayu_gs_ledger_os", "sayu_sr_ledger"):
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


def resolve_route(module, url):
    for (owner, resource), spec in ROUTES.items():
        host, path, _, _ = spec
        if owner == module and url == f"https://{host}{path}":
            return resource, spec
    return None


def role_arguments(resource, fields):
    """Normalize extra GET arguments at both ends of the worker channel."""
    if type(fields) is not dict:
        raise ValueError("invalid role query")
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


def valid_account_tokens(fields):
    """The private worker only accepts issuer references in their declared roles."""
    if type(fields) is not dict or "cookie_token" not in fields:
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
ROLE_SESSION_WRITEBACK = {
    "plugin": "XutheringWavesUID",
    "model_module": "plugins.XutheringWavesUID.XutheringWavesUID.utils.database.models",
    "model": "WavesUser",
    "table": "wavesuser",
    "role": "uid",
    "partition": ("game_id", 3),
    "user": "user_id",
    "adapter": "bot_id",
    "token": "cookie",
    "device": "did",
    "value": "bat",
}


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
