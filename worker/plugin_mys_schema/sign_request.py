"""Monthly ledger reader adapted from GsCore 96cd7353, utils/api/mys/sign_request.py.

GPL-3.0, see licenses/gsuid_core-COPYING.txt.
"""

from copy import deepcopy
from typing import Dict, Union, cast

from plugin_mys import _RequestIdentifier
from .api import (  # noqa: F401 - public exports
    SIGN, GS_BASE, SIGN_SR, SIGN_INFO, SIGN_LIST, SIGN_BASE_OS, SIGN_INFO_SR,
    SIGN_LIST_SR, MONTHLY_AWARD, SIGN_INFO_ZZZ, SIGN_SR_BASE_OS, ApiEndpoint,
)
from .bbs_request import BBSMysApi
from .models import MysSign, SignInfo, SignList, MonthlyAward  # noqa: F401 - public exports
from .tools import random_hex, generate_os_ds, get_web_ds_token


class SignMysApi(BBSMysApi):
    async def get_award(self, uid) -> Union[MonthlyAward, int]:
        server_id = self.RECOGNIZE_SERVER.get(str(uid)[0])
        ck = await self.get_ck(uid, "OWNER", "gs")
        if ck is None:
            return -51
        if int(str(uid)[0]) < 6:
            HEADER = deepcopy(self._HEADER)
            HEADER["Cookie"] = ck
            HEADER["DS"] = get_web_ds_token(True)
            HEADER["x-rpc-device_id"] = _RequestIdentifier(random_hex(32))
            data = await self._mys_request(
                url=MONTHLY_AWARD.get(),
                method="GET",
                header=HEADER,
                params={
                    "act_id": "e202009291139501",
                    "bind_region": server_id,
                    "bind_uid": uid,
                    "month": "0",
                    "bbs_presentation_style": "fullscreen",
                    "bbs_auth_required": "true",
                    "utm_source": "bbs",
                    "utm_medium": "mys",
                    "utm_campaign": "icon",
                },
                game_name="gs",
            )
        else:
            HEADER = deepcopy(self._HEADER_OS)
            HEADER["Cookie"] = ck
            HEADER["x-rpc-device_id"] = await self.get_user_device_id(uid, "gs")
            HEADER["x-rpc-device_fp"] = await self.get_user_fp(uid, "gs")
            HEADER["DS"] = generate_os_ds()
            data = await self._mys_request(
                url=MONTHLY_AWARD.get(True),
                method="GET",
                header=HEADER,
                params={
                    "act_id": "e202009291139501",
                    "region": server_id,
                    "uid": uid,
                    "month": "0",
                },
                use_proxy=True,
                game_name="gs",
            )
        if isinstance(data, Dict):
            data = cast(MonthlyAward, data["data"])
        return data
