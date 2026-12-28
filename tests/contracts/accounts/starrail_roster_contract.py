"""Run the original Star Rail roster with an isolated adapter and controlled services.

Pass --mode native --profile starrail with --mys-stored for mainland or
--mys-session for overseas. Use each native report with the paired archive flags.
"""

from hashlib import sha256
import json
from pathlib import Path
import sys
from zipfile import ZipFile

if not __package__:
    _root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(_root / "tests"), str(_root / "scripts")]

from contracts.media.image_contract_fixture import set_image_quality
from contracts.mys.mys_daily_card_contract import PrivateCard, main
from contracts.mys.mys_ledger_contract import Ledger, ROOT
from contracts.mys.mys_role_card_contract import application_constants


def prepare(resources, key):
    assert key == "starrail"
    set_image_quality(resources, 37)
    spec = json.loads((ROOT / "profiles/lock.json").read_bytes())[key]
    digest = spec["snapshot_sha256"]
    archive = ROOT / ".sayu-local/runtime" / f"StarRailUID-{digest}.zip"
    with archive.open("rb") as stream:
        assert sha256(stream.read()).hexdigest() == digest
        stream.seek(0)
        with ZipFile(stream) as snapshot:
            icon = snapshot.read("StarRailUID/StarRailUID/utils/image/icon_nature/IconNatureColorIce.png")
    for name in ("roleinfo", "resource/character"):
        folder = resources / "StarRailUID" / name
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "sample.png").write_bytes(icon)


class Detail(Ledger):
    def __init__(self):
        super().__init__("starrail", False)
        self.source = "sayu_sr_calc_cn"
        self.role_path = "/event/rpgcalc/avatar/detail"
        fields = dict(game="hkrpg", lang="zh-cn", item_id="1001", tab_from="TabOwned", change_target_level="0")
        self.role_arguments = tuple(fields.items())
        self.query = dict(fields, uid=self.test_uid, region=self.region)
        self.wrong_role = False

    def response(self):
        self.reads += 1
        if self.reads == 3:
            return {"retcode": 10102, "data": None}
        avatar = dict(
            item_id="1001", item_name="Sample", icon_url="", damage_type="ice", rarity="4",
            avatar_base_type="", max_level=80, cur_level=68, target_level=70, vertical_icon_url="",
        )
        skills = [
            dict(point_id=str(i), pre_point="", point_type=1, anchor="", item_url="", max_level=10,
                 cur_level=i + self.reads, target_level=10, progress="", min_level_limit=1)
            for i in range(4)
        ]
        return {"retcode": 0, "data": dict(
            avatar=avatar, skills=skills, skills_other=[], equipment=None, is_login=True,
        )}


class Roster(PrivateCard):
    callback = "send_detail_info"
    handler = "starrailuid_roleinfo"
    text_stages = ("refused",)
    worker_script = str(Path(__file__).resolve())

    def __init__(self, key, stored):
        assert key == "starrail"
        super().__init__(key, not stored)
        self.command = "sr角色列表"
        self.routes = (self, Detail()) if stored else (self,)
        self.size = [1050, 725 if stored else 663]
        self.stages = ("first", "changed", "refused") if stored else ("empty", "missing_url", "refused")
        self.error_stages = () if stored else ("missing_url",)
        self.initial_login_source = self.source = "sayu_player_cn" if stored else "sayu_player_os"
        self.host = "api-takumi-record.mihoyo.com" if stored else "bbs-api-os.hoyolab.com"
        prefix = "/game_record/app" if stored else "/game_record"
        self.role_path = prefix + "/hkrpg/api/avatar/info"
        self.role_keys = ("role_id", "server")
        self.role_arguments = (("need_wiki", "false"),)
        self.query = dict(need_wiki="false", role_id=self.test_uid, server=self.region)
        if not stored:
            self.constants = application_constants(True)

    async def check_restart(self, *args):
        result = await super().check_restart(*args)
        marker = self.profile / "missing-endpoint.count"
        if self.overseas:
            assert marker.read_bytes() == b"1"
            result["missing_endpoint"] = "ValueError"
        else:
            assert not marker.exists()
        return result

    def response(self):
        stage = self.stages[self.reads]
        self.reads += 1
        if self.overseas and stage == "refused":
            return {"retcode": 10102, "data": None}
        rows = [] if stage == "empty" else [
            dict(id=1001, level=68, name="Sample", element="ice",
                 icon="https://images.example.test/sample.png", rarity=4, rank=2),
        ]
        return {"retcode": 0, "data": {"avatar_list": rows}}


def run():
    # Observe the exact exception before either host translates it. Keep the
    # original handler, endpoint and error handling in both runtimes.
    worker = sys.argv[1:2] == ["--worker-child"]
    native = "--child" in sys.argv
    if not (worker or native):
        return main(Roster, prepare, "test-platform-1")
    monitor = sys.monitoring
    tool = monitor.PROFILER_ID
    hits = []

    def raised(code, offset, error):
        if (code.co_qualname == "ApiEndpoint.get" and type(error) is ValueError
                and str(error) == "endpoint STAR_RAIL_AVATAR_DETAIL has no os URL"):
            hits.append(True)
            if worker:
                with marker.open("ab") as stream:
                    stream.write(b"1")

    monitor.use_tool_id(tool, "roster endpoint observation")
    try:
        monitor.register_callback(tool, monitor.events.RAISE, raised)
        monitor.set_events(tool, monitor.events.RAISE)
        if worker:
            from contracts.delivery.player_delivery_contract import offline_worker

            marker = Path(sys.argv[-1]) / "missing-endpoint.count"
            offline_worker(*sys.argv[2:])
        else:
            main(Roster, prepare, "test-platform-1")
            assert len(hits) == int("--mys-stored" not in sys.argv)
    finally:
        monitor.set_events(tool, 0)
        monitor.register_callback(tool, monitor.events.RAISE, None)
        monitor.free_tool_id(tool)


if __name__ == "__main__":
    run()
