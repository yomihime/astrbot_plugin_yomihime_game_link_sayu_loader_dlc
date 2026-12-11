"""Public declarations used by GsCore's account exchange methods."""

from plugin_mys import AccountMysApi
from .api import (
    HK4E_LOGIN, GET_AUTHKEY, CHECK_QRCODE, CREATE_QRCODE, CHECK_QRCODE_HYP,
    GET_COOKIE_TOKEN, CREATE_QRCODE_HYP, GET_ALL_TOKEN_BY_STOKEN,
    GET_STOKEN_BY_GAME_TOKEN, GET_STOKEN_BY_LOGIN_TICKET, GET_COOKIE_TOKEN_BY_GAME_TOKEN,
)
from .models import (
    AuthKeyInfo, QrCodeStatus, GameTokenInfo, CookieTokenInfo, HypQrCodeStatus, LoginTicketInfo,
)
