"""Public endpoint and result types used by GsCore's game record queries."""

from plugin_mys import MysApi
from .api import (
    ACHI, COMPUTE, BS_INDEX, GCG_DECK, GCG_INFO, DAILY_NOTE, CHAR_DETAIL, PLAYER_INFO,
    SEASON_POST, ACT_CALENDAR, POETRY_ABYSS, WIDGET_RESIN, GET_GACHA_LOG, CALCULATE_INFO,
    HARD_CHALLENGE, PLAYER_ABYSS_INFO, PLAYER_DETAIL_INFO, PLAYER_CHARACTER_LIST, MIHOYO_BBS_PLAYER_INFO,
)
from .models import (
    BsIndex, GcgInfo, MysGame, GachaLog, AbyssData, Character, IndexData, ComputeData,
    GcgDeckInfo, WidgetResin, CalendarData, CalculateInfo, DailyNoteData, CharDetailData,
    SeasonPostData, AchievementData, PoetryAbyssDatas, HardChallengeData,
)
