"""GsCore dc76579f object uploads, GPL-3.0. Raw SDK clients stay private."""

from io import BytesIO

from gsuid_core.utils.plugins_config.gs_config import pic_upload_config

from . import _scope
from .utils import is_auto_delete

SERVER = pic_upload_config.get_config("PicUploader").data
END_POINT = pic_upload_config.get_config("s3_endpoint").data
ACCESS_KEY = pic_upload_config.get_config("s3_access_key").data
SECRET_KEY = pic_upload_config.get_config("s3_secret_key").data
REGION = pic_upload_config.get_config("s3_region").data
DEFAULT_BUCKET = pic_upload_config.get_config("s3_bucket").data


class S3:
    def __init__(self, bucket_id: str = DEFAULT_BUCKET):
        self.bucket_id = bucket_id
        self.temp = "TEMP"
        self._credentials = (ACCESS_KEY, SECRET_KEY, REGION)

    async def upload(self, file_name: str, files: BytesIO):
        key = f"{file_name}"
        url = await _scope.require().s3(
            END_POINT, self._credentials, self.bucket_id, key, files, auto=is_auto_delete
        )
        service = _scope.require()
        if is_auto_delete:
            _scope.schedule(service.delete("s3", END_POINT, self._credentials, key, self.bucket_id))
        return url

    async def delete(self, file_key: str):
        await _scope.require().delete("s3", END_POINT, self._credentials, file_key, self.bucket_id)
