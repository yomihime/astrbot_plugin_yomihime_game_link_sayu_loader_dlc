"""Game record queries from GsCore 96cd7353, utils/api/mys/request.py.

GPL-3.0, see licenses/gsuid_core-COPYING.txt.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Dict, List, Literal, Optional, Union, cast

from plugin_mys import MysApi as _RecordBase
from plugin_mys_cache import cache_decorator as gs_cache
from .sign_request import SignMysApi
from .tools import generate_os_ds as generate_os_ds
from .api import (  # noqa: F401 - upstream also exposes these names to plugins
    ACHI, COMPUTE, BS_INDEX, GCG_DECK, GCG_INFO, DAILY_NOTE, CHAR_DETAIL, PLAYER_INFO,
    SEASON_POST, ACT_CALENDAR, POETRY_ABYSS, WIDGET_RESIN, GET_GACHA_LOG, CALCULATE_INFO,
    HARD_CHALLENGE, PLAYER_ABYSS_INFO, PLAYER_DETAIL_INFO, PLAYER_CHARACTER_LIST, MIHOYO_BBS_PLAYER_INFO,
)
from .models import (  # noqa: F401 - upstream also exposes these names to plugins
    BsIndex, GcgInfo, MysGame, GachaLog, AbyssData, Character, IndexData, ComputeData,
    GcgDeckInfo, WidgetResin, CalendarData, CalculateInfo, DailyNoteData, CharDetailData,
    SeasonPostData, AchievementData, PoetryAbyssDatas, HardChallengeData,
)


class MysApi(SignMysApi, _RecordBase):
    @gs_cache(3600)
    async def get_achievement_info(self, uid: str) -> Union[List[AchievementData], int]:
        server_id = self.get_server_id(uid, "gs")
        data = await self.endpoint_request(
            ACHI,
            uid,
            method="POST",
            data={"role_id": uid, "server": server_id},
            ds_q="",
            ds_body={"role_id": uid, "server": server_id},
            game_name="gs",
        )
        if isinstance(data, Dict):
            if "retcode" in data:
                if data["retcode"] == 0:
                    data = cast(List[AchievementData], data["data"]["list"])
                else:
                    data = cast(int, data["retcode"])
            else:
                data = -999
        return data

    @gs_cache(360)
    async def get_poetry_abyss_data(
        self,
        uid: str,
        active: Optional[int] = None,
    ) -> Union[PoetryAbyssDatas, int]:
        server_id = self.get_server_id(uid, "gs")
        params: Dict = {
            "server": server_id,
            "role_id": uid,
            "need_detail": True,
        }
        if active:
            params["active"] = active
        data = await self.endpoint_request(POETRY_ABYSS, uid, params=params, game_name="gs")
        if isinstance(data, Dict):
            data = cast(PoetryAbyssDatas, data["data"])
        return data

    async def _request_character_list(
        self,
        uid: str,
        ck: str,
    ) -> Union[Dict, int]:
        """国际服 character/list（可能直接返回嵌套 detail 结构）。"""
        server_id = self.get_server_id(uid, "gs")
        data = await self.endpoint_request(
            PLAYER_CHARACTER_LIST,
            uid,
            method="POST",
            data={"role_id": uid, "server": server_id},
            cookie=ck,
            ds_mode="auto",
            ds_q="",
            ds_body={"role_id": uid, "server": server_id},
            game_name="gs",
        )
        # endpoint_request 对 OS 才有 PLAYER_CHARACTER_LIST；国服 has_cn=False
        # 调用方应仅在 is_os 时使用。若误调国服会 ValueError。
        if isinstance(data, Dict):
            data = cast(Dict, data["data"])
        return data

    @gs_cache(360)
    async def get_character_list(
        self,
        uid: str,
        mode: Literal["OWNER", "RANDOM"] = "RANDOM",
    ) -> Union[Dict, int]:
        """获取国际服 character/list 原始 data（list 项可能是嵌套 detail）。"""
        ck = await self.get_ck(uid, mode, "gs")
        if ck is None:
            return -51
        return await self._request_character_list(uid, ck)

    @staticmethod
    def _normalize_character_list(data: Dict) -> CharDetailData:
        """将国际服嵌套角色详情转换为国服扁平 list 结构。"""
        characters = []
        for raw_character in data.get("list", []):
            base = raw_character.get("base")
            if not isinstance(base, Dict):
                characters.append(raw_character)
                continue

            character = dict(base)
            character["weapon"] = raw_character.get("weapon") or base.get("weapon", {})
            character["reliquaries"] = raw_character.get("relics", [])
            character["constellations"] = raw_character.get("constellations", [])
            character["costumes"] = raw_character.get("costumes", [])
            character["card_image"] = base.get("image", "")
            characters.append(character)
        return {"list": characters}

    @gs_cache(360)
    async def get_character(
        self, uid: str, character_ids: List[int], ck: Union[str, None] = None
    ) -> Union[CharDetailData, int]:
        """扁平角色详情列表（国服 character/list；国际服用 list 归一化）。

        供角色面板等需要国服风格扁平结构的场景。
        """
        server_id = self.get_server_id(uid, "gs")

        if ck is None:
            ck = await self.get_ck(uid, "RANDOM", "gs")
            if ck is None:
                return -51

        if not self.check_os(uid, "gs"):
            body = {
                "character_ids": character_ids,
                "role_id": uid,
                "server": server_id,
            }
            data = await self.endpoint_request(
                PLAYER_DETAIL_INFO,
                uid,
                method="POST",
                data=body,
                cookie=ck,
                ds_q="",
                ds_body=body,
                game_name="gs",
            )
            if isinstance(data, Dict):
                data = cast(CharDetailData, data["data"])
            return data

        # 国际服：list 归一化为扁平结构
        data = await self._request_character_list(uid, ck)
        if isinstance(data, Dict):
            return self._normalize_character_list(data)
        return data

    @gs_cache(360)
    async def get_character_detail(
        self,
        uid: str,
        char_id_list: List[int],
    ) -> Union[List[Character], int]:
        """character/detail 嵌套角色详情列表（含 base/weapon/relics/skills）。"""
        server_id = self.get_server_id(uid, "gs")
        body = {
            "role_id": uid,
            "server": server_id,
            "character_ids": char_id_list,
        }
        data = await self.endpoint_request(
            CHAR_DETAIL,
            uid,
            method="POST",
            data=body,
            ds_q="",
            ds_body=body,
            game_name="gs",
        )
        if isinstance(data, Dict):
            data = cast(List[Character], data["data"]["list"])
        return data

    @gs_cache(360)
    async def get_calculate_info(self, uid, char_id: int) -> Union[CalculateInfo, int]:
        server_id = self.get_server_id(uid, "gs")
        data = await self.simple_mys_req(
            CALCULATE_INFO,
            uid,
            {"avatar_id": char_id, "uid": uid, "region": server_id},
            game_name="gs",
        )
        if isinstance(data, Dict):
            data = cast(CalculateInfo, data["data"])
        return data

    @gs_cache(3600)
    async def get_batch_compute_info(
        self, uid: str, items: Union[List[Dict], List[str], List[int]]
    ) -> Union[ComputeData, int]:
        if not items:
            return -200

        server_id = self.get_server_id(uid, "gs")
        body = {
            "items": items,
            "region": server_id,
            "uid": uid,
        }
        raw_data = await self.endpoint_request(
            COMPUTE,
            uid,
            method="POST",
            data=body,
            ds_q="",
            ds_body=body,
            game_name="gs",
        )
        if isinstance(raw_data, Dict):
            raw_data = cast(ComputeData, raw_data["data"])
        return raw_data

    @gs_cache(3600)
    async def get_season_post_data(self, uid: str) -> Union[SeasonPostData, int]:
        server_id = self.get_server_id(uid, "gs")
        now = datetime.now()
        now_90 = now - timedelta(days=90)
        data = await self.endpoint_request(
            SEASON_POST,
            uid,
            params={
                "role_id": uid,
                "server": server_id,
                "year": str(now_90.year),
                "month": str(now_90.month),
                "day": str(now_90.day),
            },
            game_name="gs",
        )
        if isinstance(data, Dict):
            data = cast(SeasonPostData, data["data"])
        return data

    @gs_cache(360)
    async def get_hard_challenge_data(self, uid: str) -> Union[HardChallengeData, int]:
        server_id = self.get_server_id(uid, "gs")
        body = {
            "role_id": uid,
            "server": server_id,
            "need_detail": True,
        }
        data = await self.endpoint_request(
            HARD_CHALLENGE,
            uid,
            method="GET",
            data=body,
            ds_q="",
            ds_body=body,
            game_name="gs",
        )
        if isinstance(data, Dict):
            data = cast(HardChallengeData, data["data"])
        return data

    @gs_cache(300)
    async def get_calendar_data(self, uid: str) -> Union[CalendarData, int]:
        server_id = self.get_server_id(uid, "gs")
        body = {"role_id": uid, "server": server_id}
        data = await self.endpoint_request(
            ACT_CALENDAR,
            uid,
            method="POST",
            data=body,
            ds_q="",
            ds_body=body,
            game_name="gs",
        )
        if isinstance(data, Dict):
            data = cast(CalendarData, data["data"])
        return data

    @gs_cache(300)
    async def get_widget_resin_data(self, uid: str) -> Union[WidgetResin, int]:
        data = await self.endpoint_request(
            WIDGET_RESIN,
            uid,
            params={"game_id": 2},
            cookie_type="stoken",
            ds_mode="web",
            header={"x-rpc-channel": "miyousheluodi"},
            game_name="gs",
        )
        if isinstance(data, Dict):
            data = cast(WidgetResin, data["data"])
        return data


class _MysApi(MysApi):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
