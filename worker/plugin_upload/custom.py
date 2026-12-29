"""GsCore dc76579f custom image response contract, GPL-3.0."""

from io import BytesIO
import json

from gsuid_core.i18n import t
from gsuid_core.logger import logger
from gsuid_core.utils.plugins_config.gs_config import pic_upload_config

from . import _scope
from .utils import is_auto_delete

URL: str = pic_upload_config.get_config("custom_url").data
_header: str = pic_upload_config.get_config("custom_header").data


class CUSTOM:
    def __init__(self, _header: str = _header) -> None:
        self.header = json.loads(_header) if isinstance(_header, str) else _header

    async def delete(self):
        _scope.active()
        logger.warning(t("log.upload.custom_upload_delete_implemented"))

    async def upload(self, file_name: str, files: BytesIO):
        raw = await _scope.require().http("custom", URL, self.header, files)
        _scope.require()
        if raw and "image_info_array" in raw[0]:
            data = raw[0]["image_info_array"]
            if is_auto_delete:
                _scope.schedule(self.delete())
            return data["url"]
