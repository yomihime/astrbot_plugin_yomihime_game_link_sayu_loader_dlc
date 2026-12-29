"""Generation ownership and segment conversion for the plugin upload clients."""

import asyncio
from contextvars import Context
from importlib import import_module
from io import BytesIO
from pathlib import Path
import sys
import uuid

from plugin_data_store import storage_lifetime
from port_errors import Unsupported
from service_settings import check_service_mutation


class Uploads:
    def __init__(self):
        self.active = storage_lifetime()
        self.provider = None
        self.service = None
        self.tasks = set()

    def require(self):
        check_service_mutation()
        self.active()
        if self.service is None:
            raise Unsupported("image publication requires a host upload grant")
        return self.service

    def schedule(self, operation):
        # A delayed deletion must not inherit the current actor's delivery.
        task = asyncio.create_task(operation, context=Context())
        self.tasks.add(task)
        task.add_done_callback(self.finished, context=Context())

    def finished(self, task):
        self.tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            from gsuid_core.logger import logger

            logger.warning("Automatic image deletion failed")

    async def close(self):
        if self.service is not None:
            self.service.close()
        self.service = None
        pending = tuple(self.tasks)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)


def install_uploads(package, segment):
    name = "gsuid_core.utils.upload"
    for child in ("utils", "smms", "s3", "custom"):
        sys.modules.pop(name + "." + child, None)
    module = package(name, Path(__file__).parent / "plugin_upload")
    module._scope = Uploads()
    # Native segment imports the selected class at configuration time.
    # Publishing that name does not grant the instance a transport.
    names = {"smms": "SMMS", "custom": "CUSTOM", "s3": "S3"}
    if segment.IS_UPLOAD and segment.SERVER in names:
        key = names[segment.SERVER]
        client = getattr(import_module(name + "." + segment.SERVER), key)
        setattr(segment, key, client)
        module._scope.provider = client
    return module._scope.provider


def bind_uploads(service):
    from gsuid_core import segment
    from gsuid_core.utils.upload import _scope

    if service is not None and segment.IS_UPLOAD and _scope.provider is not None:
        segment.pclient = _scope.provider()
        service.bind(_scope.active)
        _scope.service = service
    return _scope


async def remote_image(image):
    from gsuid_core import segment
    from gsuid_core.utils.upload import _scope

    _scope.require()
    if segment.pclient is None:
        raise Unsupported("remote image publication is not configured")
    data, size = await asyncio.to_thread(segment._prepare_remote_image_sync, image)
    _scope.require()
    url = await segment.pclient.upload(f"{uuid.uuid4()}.jpg", BytesIO(data))
    _scope.require()
    # A response must never turn a remote string into a local filename.
    if url and (not isinstance(url, str) or not url.startswith(("https://", "http://"))):
        raise Unsupported("image service returned an invalid link")
    make = segment.MessageSegment
    if url:
        part = make.image(url)
    elif isinstance(image, str):
        part = segment.Message("image", image)
    else:
        encoded = await asyncio.to_thread(segment._encode_image_b64_sync, data)
        _scope.require()
        part = segment.Message("image", encoded)
    return [part, make.image_size(size)]
