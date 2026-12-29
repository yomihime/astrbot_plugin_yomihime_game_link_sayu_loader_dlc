"""GsCore dc76579f SM.MS image response contract, GPL-3.0."""

from io import BytesIO

from gsuid_core.utils.plugins_config.gs_config import pic_upload_config

from . import _scope
from .utils import is_auto_delete

SERVER = pic_upload_config.get_config("PicUploader").data
TOKEN = pic_upload_config.get_config("smms_token").data
API = "https://sm.ms/api/v2"


class SMMS:
    def __init__(self, token: str = TOKEN) -> None:
        self.token = token
        self.header = {"Authorization": self.token}

    async def delete(self, hash_key: str):
        await _scope.require().delete("smms", API, self.header, hash_key)

    async def upload(self, file_name: str, files: BytesIO):
        service = _scope.require()
        raw = await service.http("smms", API, self.header, files, auto=is_auto_delete)
        _scope.require()
        if raw["success"]:
            data = raw["data"]
            if is_auto_delete:
                _scope.schedule(service.delete("smms", API, self.header, data["hash"]))
            return data["url"]
        if "code" in raw and raw["code"] == "image_repeated":
            if "images" in raw:
                return raw["images"]
            if "url" in raw:
                return raw["url"]
