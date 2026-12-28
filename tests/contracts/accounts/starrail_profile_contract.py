"""Compare the original mainland profile handler with three reads on one grant.

Run --mode native --profile starrail --mys-stored before the packaged comparison.
"""

from pathlib import Path
import sys

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.mys.mys_daily_card_contract import PrivateCard, main
from contracts.accounts.starrail_roster_contract import prepare


def avatar():
    return dict(id=1001, level=68, name="Sample", element="ice", is_chosen=True,
                icon="https://images.example.test/sample.png", rarity=4, rank=2)


class Record(PrivateCard):
    def __init__(self, suffix):
        super().__init__("starrail", False)
        self.initial_login_source = self.source = "sayu_player_cn"
        self.host = "api-takumi-record.mihoyo.com"
        self.role_path = "/game_record/app/hkrpg/api/" + suffix
        self.role_keys = ("role_id", "server")
        self.role_arguments = (("need_wiki", "false"),) if suffix == "avatar/info" else ()
        self.query = dict(self.role_arguments, role_id=self.test_uid, server=self.region)


class Basic(Record):
    def response(self):
        self.reads += 1
        return {"retcode": 0, "data": dict(avatar="sample", nickname="Fixture",
                                          region=self.region, level=60 + self.reads)}


class Equipment(Record):
    def response(self):
        self.reads += 1
        if self.reads == 3:
            return {"retcode": 10102, "data": None}
        return {"retcode": 0, "data": {"avatar_list": [avatar()]}}


class Profile(Record):
    callback = "send_role_info"
    handler = "starrailuid_roleinfo"
    stages = ("first", "changed", "refused")
    text_stages = ("refused",)
    size = [800, 1080]

    def __init__(self, key, stored):
        assert key == "starrail" and stored
        super().__init__("index")
        self.command = "sr查询"
        self.routes = (self, Basic("role/basicInfo"), Equipment("avatar/info"))

    def response(self):
        self.reads += 1
        stats = dict(active_days=31, avatar_num=1, achievement_num=12,
                     chest_num=25, abyss_process="1")
        return {"retcode": 0, "data": {"stats": stats, "avatar_list": [avatar()]}}


if __name__ == "__main__":
    main(Profile, prepare, "test-platform-1")
