"""BBS request declarations shared with the public monthly award API."""

from plugin_mys import BBSMysApi as BBSMysApi
from .tools import get_web_ds_token as get_web_ds_token
from .topup_request import TopupMysApi as TopupMysApi
from .api import RECEIVE, CALENDAR, REG_TIME, BBS_DETAIL, BBS_COLLECTION  # noqa: F401 - public exports
from .models import RegTime, PostDraw, PostDetail, RolesCalendar  # noqa: F401 - public exports
