"""Thin AstrBot lifecycle shell for the versioned YGL JSON control endpoint."""

import asyncio
import hashlib
import json
import re
import uuid
from pathlib import Path

from astrbot.api import logger
from astrbot.api.event import filter
from astrbot.api.star import Context, Star, register

PLUGIN_NAME = "astrbot_plugin_yomihime_game_link_sayu_loader_dlc"
CORE_NAME = "astrbot_plugin_yomihime_game_link"
PROTOCOL = "ygl.control/1"
RETIRE_FEATURE = "control.retire/1"
ROOT = Path(__file__).resolve().parent


@register(PLUGIN_NAME, "yomihime", "如月怜的游戏连结：Sayu Loader DLC", "0.1.1")
class SayuLoaderDLC(Star):
    REQUEST_TIMEOUT = 3.0
    RETRY_INTERVAL = 2.0
    POLL_INTERVAL = 0.1

    def __init__(self, context: Context, config=None):
        super().__init__(context)
        self._context = context
        self._config = config
        self._owner = uuid.uuid4().hex
        self._data = None
        self._initialized = False
        self._closed = False
        self._task = None
        self._wake = asyncio.Event()
        self._core_instance = None
        self._endpoint = None
        self._supports_retire = None
        self._lease = None
        self._core_epoch = None
        self._package_epoch = None
        self._request_id = None
        self._operation_id = None
        self._retiring = None
        self.connection_state = "waiting_core"

    async def initialize(self):
        self._initialized = True
        self._schedule()

    def _schedule(self):
        if self._closed or not self._initialized or self.connection_state == "setup_failed":
            return
        self._wake.set()
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())

    def _core(self):
        # Resolve current activated instances each time; cached metadata is not authority.
        metadata = self._context.get_registered_star(CORE_NAME)
        if getattr(metadata, "activated", False):
            instance = metadata.star_cls
            if callable(getattr(instance, "get_ygl_endpoint_v1", None)):
                return instance
        return None

    def _forget(self):
        self._core_instance = self._endpoint = self._lease = None
        self._supports_retire = None
        self._core_epoch = self._package_epoch = None
        self._request_id = self._operation_id = None

    async def _request(self, endpoint, op, **fields):
        message = {"protocol": PROTOCOL, "op": op, **fields}
        reply = await asyncio.wait_for(
            endpoint.request(self, message), self.REQUEST_TIMEOUT
        )
        # Keep the boundary JSON-only even when an endpoint misbehaves.
        encoded = json.dumps(reply, allow_nan=False).encode("utf-8")
        if len(encoded) > 65536:
            raise ValueError("oversized control reply")
        reply = json.loads(encoded)
        if (
            type(reply) is not dict
            or reply.get("protocol") != PROTOCOL
            or type(reply.get("ok")) is not bool
            or type(reply.get("state")) is not str
        ):
            raise ValueError("malformed control reply")
        return reply

    @staticmethod
    def _state(reply):
        if reply["ok"]:
            return reply["state"]
        error = reply.get("error", {})
        if type(error) is not dict or type(error.get("code")) is not str:
            raise ValueError("malformed control error")
        return error["code"]

    async def _disconnect(self, endpoint, lease):
        if endpoint is not None and lease is not None:
            self._retiring = (endpoint, lease)
            try:
                await self._request(endpoint, "disconnect", lease=lease)
            except Exception:
                # Exact opaque lease only: never fall back to a package-wide removal.
                logger.warning("Sayu Loader DLC lease disconnect did not complete.")
            finally:
                self._retiring = None

    async def _reconcile(self):
        core = self._core()
        if core is not self._core_instance:
            old_endpoint, old_lease = self._endpoint, self._lease
            self._forget()
            await self._disconnect(old_endpoint, old_lease)
        if self._closed:
            return self.RETRY_INTERVAL
        if core is None:
            self.connection_state = "waiting_core"
            return self.RETRY_INTERVAL
        endpoint = core.get_ygl_endpoint_v1()
        if endpoint is None:
            self.connection_state = "waiting_core"
            return self.RETRY_INTERVAL
        if self._endpoint is not endpoint:
            old_endpoint, old_lease = self._endpoint, self._lease
            self._forget()
            await self._disconnect(old_endpoint, old_lease)
            if self._closed:
                return self.RETRY_INTERVAL
            self._core_instance, self._endpoint = core, endpoint
        described = await self._request(endpoint, "describe")
        if self._closed:
            return self.RETRY_INTERVAL
        state = self._state(described)
        if state != "ready":
            self.connection_state = state
            return self.RETRY_INTERVAL
        epoch = described.get("core_epoch")
        if type(epoch) is not int or not 0 <= epoch <= 2**53 - 1:
            raise ValueError("invalid Core epoch")
        contract = described.get("module_contract")
        features = described.get("features")
        if type(features) is list:
            self._supports_retire = RETIRE_FEATURE in features
        manifest = json.loads(
            (ROOT / "packages/sayu_loader/yomihime.manifest.json").read_bytes()
        )
        if (
            type(contract) is not dict
            or type(contract.get("major")) is not int
            or contract["major"] != 2
            or type(contract.get("minor")) is not int
            or contract["minor"] < manifest["module_contract"]["minimum_minor"]
            or type(features) is not list
            or any(type(item) is not str for item in features)
        ):
            self.connection_state = "incompatible_core"
            return self.RETRY_INTERVAL
        if not set(manifest["required_features"]) <= set(features):
            self.connection_state = "missing_feature"
            return self.RETRY_INTERVAL
        if self._core_epoch is not None and epoch != self._core_epoch:
            old_lease = self._lease
            self._lease = self._package_epoch = self._operation_id = None
            self._request_id = None
            await self._disconnect(endpoint, old_lease)
            if self._closed:
                return self.RETRY_INTERVAL
        self._core_epoch = epoch
        if self._lease is not None:
            reply = await self._request(endpoint, "status", lease=self._lease)
        else:
            if self._request_id is None:
                self._request_id = str(uuid.uuid4())
            if self._operation_id is None:
                reply = await self._request(
                    endpoint,
                    "connect",
                    request_id=self._request_id,
                    descriptor_digest=hashlib.sha256(
                        (ROOT / "ygl-plugin.json").read_bytes()
                    ).hexdigest(),
                )
                operation_id = reply.get("operation_id")
                if not self._closed and reply["ok"] and reply["state"] == "queued":
                    if (
                        type(operation_id) is not str
                        or not 0 < len(operation_id) <= 128
                    ):
                        raise ValueError("invalid operation identifier")
                    self._operation_id = operation_id
            else:
                reply = await self._request(
                    endpoint, "status", operation_id=self._operation_id
                )
        state = self._state(reply)
        if self._closed:
            if state == "active":
                lease = reply.get("lease")
                if type(lease) is str and re.fullmatch(r"[0-9a-f]{64}", lease):
                    await self._disconnect(endpoint, lease)
            return self.RETRY_INTERVAL
        if state == "active":
            lease = reply.get("lease")
            package_epoch = reply.get("package_epoch")
            if type(reply.get("core_epoch")) is int and reply["core_epoch"] != epoch:
                # A completed operation from an old Core generation is never adopted.
                self._lease = self._package_epoch = self._operation_id = None
                self._request_id = None
                self.connection_state = "environment_changed"
                if type(lease) is str and re.fullmatch(r"[0-9a-f]{64}", lease):
                    await self._disconnect(endpoint, lease)
                return self.POLL_INTERVAL
            if (
                type(lease) is not str
                or not re.fullmatch(r"[0-9a-f]{64}", lease)
                or type(reply.get("core_epoch")) is not int
                or reply["core_epoch"] != epoch
                or type(package_epoch) is not int
                or not 0 <= package_epoch <= 2**53 - 1
            ):
                raise ValueError("invalid active lease")
            if self._core() is not core:
                await self._disconnect(endpoint, lease)
                self._forget()
                return self.POLL_INTERVAL
            self._lease, self._package_epoch = lease, package_epoch
            self.connection_state = "connected"
            return self.RETRY_INTERVAL
        self.connection_state = state
        if state not in {"queued", "preparing", "cleanup_pending"}:
            self._lease = self._package_epoch = self._operation_id = None
            self._request_id = None
            return self.RETRY_INTERVAL
        return self.POLL_INTERVAL

    async def _run(self):
        if self._closed:
            return
        try:
            manifest = json.loads((ROOT / "packages/sayu_loader/yomihime.manifest.json").read_bytes())
            if any(m["factory_entry"] == "sayu.managed:ManagedFactory" for m in manifest["modules"]):
                from .installer import MESSAGES, SetupError, prepare

                self.connection_state = "preparing_workers"
                logger.info("Sayu Loader 正在准备独立环境，首次下载可能需要几分钟。")
                try:
                    self._data = await prepare(ROOT, self._config, self._owner)
                except SetupError as exc:
                    self.connection_state = "setup_failed"
                    logger.error(f"Sayu Loader 准备失败。{MESSAGES[exc.args[0]]}修复后请重载插件。")
                    return
                logger.info("Sayu Loader 独立环境已就绪，正在连接 YGL。")
        except Exception as exc:
            self.connection_state = "setup_failed"
            logger.error(f"Sayu Loader 初始化失败（{type(exc).__name__}），请检查安装包和数据目录后重载。")
            return
        while not self._closed:
            self._wake.clear()
            delay = self.RETRY_INTERVAL
            try:
                delay = await self._reconcile()
            except asyncio.CancelledError:
                raise
            except Exception:
                if self._closed:
                    return
                self.connection_state = "endpoint_unavailable"
                logger.warning(
                    "Sayu Loader DLC control endpoint unavailable; retrying."
                )
            try:
                await asyncio.wait_for(self._wake.wait(), delay)
            except TimeoutError:
                pass

    @filter.on_plugin_loaded()
    async def plugin_loaded(self, metadata):
        self._schedule()

    @filter.on_plugin_unloaded()
    async def plugin_unloaded(self, metadata):
        self._schedule()

    async def _retire(self, endpoint, supports_retire):
        if endpoint is None:
            return False
        try:
            if supports_retire is None:
                described = await self._request(endpoint, "describe")
                features = described.get("features")
                supports_retire = type(features) is list and RETIRE_FEATURE in features
            if supports_retire:
                reply = await self._request(endpoint, "retire")
                return reply["ok"] and reply["state"] in {"queued", "already_detached"}
        except Exception:
            logger.warning("Sayu Loader DLC retirement acknowledgment was unavailable.")
        return False

    async def terminate(self):
        if self._closed:
            return
        # Close synchronously before the first await; lifecycle never waits for prepare.
        self._closed = True
        self._wake.set()
        task, self._task = self._task, None
        if task is not None and self.connection_state == "preparing_workers":
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            task = None
        if self._data is not None:
            from .packages.sayu_loader.sayu.activation import retire

            try:
                retire(self._data, self._owner)
            except (OSError, ValueError, KeyError, TypeError):
                logger.warning("Sayu Loader 无法清除当前环境记录，将继续断开连接。")
            self._data = None
        endpoint, lease = self._endpoint, self._lease
        supports_retire = self._supports_retire
        retiring = self._retiring
        self._forget()
        self.connection_state = "unloaded"
        try:
            # Core can discover an exact instance before its first local poll,
            # including while it is switching from a previous Core generation.
            try:
                core = self._core()
                current = core.get_ygl_endpoint_v1() if core is not None else None
            except Exception:
                current = None
                logger.warning(
                    "Sayu Loader DLC could not find the current Core endpoint during unload."
                )
            if current is not None and current is not endpoint:
                await self._retire(current, None)
            if not await self._retire(endpoint, supports_retire):
                await self._disconnect(endpoint, lease)
            if retiring is not None and retiring != (endpoint, lease):
                await self._disconnect(*retiring)
        finally:
            if task is not None:
                task.cancel()
                try:
                    await asyncio.wait_for(task, self.REQUEST_TIMEOUT)
                except (TimeoutError, asyncio.CancelledError):
                    pass
