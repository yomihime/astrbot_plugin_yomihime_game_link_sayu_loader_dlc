"""Independent expectations for mainland role requests in the account fixture."""

from dataclasses import dataclass
from datetime import date, timedelta
import json

from contracts.mys.fixture_role_ids import PRIMARY_ROLE
from contracts.accounts.genshin_role_records_contract import COMMANDS, business_body


@dataclass(frozen=True)
class Record:
    name: str
    command: str
    handler: str
    role_path: str
    response: dict
    role_arguments: tuple = ()
    role_json: dict | None = None
    followups: tuple = ()

    def role_query(self, region):
        from ygl_test_subject.services.player_source import PlayerQueryField, PlayerRoleQuery

        limits = {"year": 9999, "month": 12, "day": 31}
        fields = tuple(
            PlayerQueryField(key, maximum=limits[key])
            if key in limits else PlayerQueryField(key, choices=(value,))
            for key, value in self.role_arguments
        )
        return PlayerRoleQuery("role_id", "server", (region,), fields)

    def resource_body(self, path):
        assert path == self.role_path
        return self.response

    def observation(self, region):
        role = {"role_id": PRIMARY_ROLE, "server": region}
        return dict(
            path=self.role_path, method="POST" if self.role_json is not None else "GET",
            query={} if self.role_json is not None else {**role, **dict(self.role_arguments)},
            body=None if self.role_json is None else {**role, **self.role_json},
        )

    def expected_text(self, row, region):
        expected = [r.observation(region) for r in (self, *self.followups)]
        assert not row["external_http"] and row["http_details"] == expected, self.name
        handler, = row["executed_handlers"]
        assert handler.endswith("." + self.handler)
        text = "".join(part["text"] for part in row["parts"] if "text" in part)
        if self.handler == "read_record":
            value = self.response["data"]
            if self.name in ("detail", "achievement"):
                value = value["list"]
            assert text.startswith("value=") and json.loads(text[6:]) == value
        elif self.response["retcode"] == 10102:
            assert "隐私" in text
        else:
            assert {
                "challenge": "没有挑战本期深渊",
                "rogue_tourn": "还没有挑战常规演算",
                "role_combat": "还没有解锁该模式",
                "gcg/basicInfo": "还没有开启七圣召唤玩法",
                "gcg/deckList": "没有第3套卡组",
            }[self.name] in text
        return text


def original_records(key):
    if key == "genshin":
        root = "/game_record/app/genshin/api/"
        names = ("index", "gcg/basicInfo", "gcg/deckList", "role_combat")
    else:
        root = "/game_record/app/hkrpg/api/"
        names = ("sr_index", "challenge", "rogue_tourn")
    challenge = (("isPrev", "true"), ("need_all", "true"), ("schedule_type", "2"))
    detail = (("need_detail", "true"),)
    arguments = {"role_combat": detail + (("active", "2"),), "challenge": challenge}
    for name in names:
        followups = ()
        if name == "sr_index":
            basic = {"avatar": "sample", "nickname": "fixture", "region": "prod_gf_cn", "level": 10}
            followups = (Record("basic", "", "", root + "role/basicInfo", {"retcode": 0, "data": basic}),)
        yield Record(
            name, *COMMANDS[name][:2], root + name.removeprefix("sr_"),
            business_body(name), arguments.get(name, ()), followups=followups,
        )
    if key == "starrail":
        for name, command, fields in (
            ("challenge_story", "sr上期虚构", challenge),
            ("challenge_boss", "sr上期末日", challenge),
            ("challenge_peak", "sr上期仲裁", challenge[:2] + (("schedule_type", "3"),)),
            ("rogue", "sr查询模拟宇宙", detail + (("schedule_type", "3"),)),
            ("rogue_locust", "sr寰宇蝗灾", detail),
            ("grid_fight", "sr货币战争", ()),
        ):
            handler = "send_srabyss_locust_info" if name == "rogue_locust" else "send_srabyss_info"
            yield Record(name, command, handler, root + name, business_body("sr_index"), fields)


def public_records():
    root = "/game_record/app/genshin/api/"
    then = date.today() - timedelta(days=90)
    dates = tuple((key, str(getattr(then, key))) for key in ("year", "month", "day"))
    for name, path, data, arguments, body in (
        ("characters", root + "character/list", {"list": [{"id": 42}]}, (), {"character_ids": [42, 7]}),
        ("detail", root + "character/detail", {"list": [{"base": {"id": 7}}]}, (),
         {"character_ids": [42, 7, 42]}),
        ("calendar", root + "act_calendar", {"events": [3, 5]}, (), {}),
        ("achievement", root + "achievement", {"list": [{"id": 31}]}, (), {}),
        ("season", "/game_record/genshin/wapi/query_tool", {"days": 90}, dates, None),
        ("abyss", root + "spiralAbyss", {"floor": 12}, (("schedule_type", "2"),), None),
    ):
        yield Record(
            name, "fixturecnapi " + name, "read_record", path,
            {"retcode": 0, "data": data}, arguments, body,
        )
