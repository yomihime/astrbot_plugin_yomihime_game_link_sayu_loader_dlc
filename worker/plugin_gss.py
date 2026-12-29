"""GsCore's per-process server registry for host-owned adapter connections."""

import asyncio
import importlib.util
import inspect
from pathlib import Path
import re
import sys
import time
from types import MappingProxyType, ModuleType
from typing import Callable, Literal, Mapping

from starlette.websockets import WebSocket

from plugin_messages import Message, MessageReceive
from port_errors import Unsupported
from sayu_api.adapter_tasks import AdapterTasks

BOT_RETAIN_TIMEOUT = 300.0
_TargetType = Literal["group", "direct", "channel", "sub_channel"]


def normalize_name(name):
    return re.sub(r"[-_.]+", "-", name).lower()


class _Bot(AdapterTasks):
    """Connection identity retained across short host adapter outages."""

    __module__ = "gsuid_core.bot"

    def __init__(self, _id: str, ws: WebSocket | None = None):
        super().__init__()
        self.bot_id = _id
        self.bg_tasks = set()
        self._bind(ws)

    def _bind(self, transport):
        from plugin_adapter_log import GsLogger
        from plugin_interaction import Waiters

        self.bot = transport
        # A standalone adapter can coordinate local callbacks, but never
        # shares their waiters with a host connection or a retained socket.
        self._local_waiters = Waiters() if transport is None else None
        self.logger = GsLogger(self.bot_id, transport)
        self._disconnected_at = None

    def _unbind(self):
        self.bot = self.logger.bot = None
        self._disconnected_at = time.time()

    def get_connection_state(
        self, now: float | None = None, timeout: float = BOT_RETAIN_TIMEOUT
    ):
        from plugin_bot_hooks import BotConnectionState

        if self.bot is not None:
            return BotConnectionState.CONNECTED
        if (
            self._disconnected_at is None
            or (time.time() if now is None else now) - self._disconnected_at > timeout
        ):
            return BotConnectionState.EXPIRED
        return BotConnectionState.RETAINED

    connection_state = property(get_connection_state)

    @property
    def recall_capability_state(self):
        from plugin_bot_hooks import RecallCapabilityState
        from sayu_api.connection import CommandChannel

        if type(self.bot) is CommandChannel:
            return RecallCapabilityState.UNSUPPORTED
        if self._supports_recall is True:
            return RecallCapabilityState.SUPPORTED
        if self._supports_recall is False:
            return RecallCapabilityState.UNSUPPORTED
        # Registration alone does not establish support for platform receipts.
        return RecallCapabilityState.PROBING

    def resolve_recall(self, msg: MessageReceive) -> bool:
        if not msg.content or len(msg.content) != 1 or msg.content[0].type != "recall_message_id":
            return False
        data = msg.content[0].data
        if isinstance(data, dict) and data.get("echo") is not None:
            key = str(data["echo"])
            record = self._echo_records.pop(key, None)
            ids = data.get("id")
            if record is not None and record.metadata is not None and ids is not None:
                from gsuid_core.message_history import get_history_manager

                get_history_manager().attach_msg_id(record, str(ids[0] if isinstance(ids, list) else ids))
            waiter = self._recall_waiters.pop(key, None)
            if waiter is not None and not waiter.done():
                waiter.set_result([str(v) for v in ids] if isinstance(ids, list) else None if ids is None else str(ids))
        return True

    def set_shutdown_event(self, event: asyncio.Event):
        self._shutdown_event = event

    def _add_bg_task(self, task: asyncio.Task) -> None:
        if self.bot is None:
            raise Unsupported("background task requires a live adapter")
        self.bg_tasks.add(task)
        task.add_done_callback(self.bg_tasks.discard)

    def _cancel_background(self):
        pending = {
            task
            for task in self.bg_tasks
            if task is not asyncio.current_task() and not task.done()
        }
        for task in pending:
            task.cancel()
        return pending

    async def target_send(
        self,
        message: Message | list[Message] | list[str] | str | bytes,
        target_type: _TargetType,
        target_id: str | None,
        bot_id: str,
        bot_self_id: str,
        msg_id: str = "",
        at_sender: bool = False,
        sender_id: str | None = "",
        group_id: str | None = None,
        task_id: str = "",
        task_event: asyncio.Event | None = None,
        extra_metadata: Mapping[str, object] | None = None,
        wait_recall: bool = False,
        quote_msg_id: str = "",
        auto_decorate: bool = False,
    ) -> list[str] | None:
        from sayu_api.connection import CommandChannel

        if task_event is not None:
            from plugin_task_projection import capture_task

            return await capture_task(
                self, message, target_type, target_id, bot_id, bot_self_id, msg_id, at_sender,
                sender_id, group_id, task_id, task_event, extra_metadata, wait_recall, quote_msg_id,
                auto_decorate,
            )
        if type(self.bot) is CommandChannel:
            return await self.bot.send_bound(
                self, message, target_type, target_id, bot_id, bot_self_id,
                msg_id, at_sender, sender_id, group_id, task_id, task_event,
                extra_metadata, wait_recall, quote_msg_id, auto_decorate,
            )
        raise Unsupported("adapter registration does not authorize targeted delivery")

    async def ban(
        self,
        user_id: str | int,
        group_id: str | int,
        duration: int,
        target_type: _TargetType,
        target_id: str | None,
        bot_id: str,
        bot_self_id: str,
    ) -> None:
        raise Unsupported("adapter registration does not authorize moderation")

    async def unsend(
        self,
        message_id: str | int | list[str | int],
        target_type: _TargetType,
        target_id: str | None,
        bot_id: str,
        bot_self_id: str,
    ) -> None:
        raise Unsupported("adapter registration does not authorize recall")


class _ServerRegistry:
    def __init__(self):
        if self.is_initialized:
            return
        self._bots = {}
        self._sockets = {}
        self.active_bot = MappingProxyType(self._bots)
        self.active_ws = MappingProxyType(self._sockets)
        self.is_initialized = True

    async def send(self, message, bot_id):
        adapter = self._sockets.get(bot_id)
        if adapter is not None:
            await adapter.send_text(message)

    async def broadcast(self, message):
        await asyncio.gather(
            *(self.send(message, name) for name in tuple(self._sockets))
        )

    async def connect(self, websocket, bot_id):
        raise Unsupported("only the host can attach an adapter")

    async def disconnect(self, bot_id, websocket=None):
        raise Unsupported("only the host can disconnect an adapter")


class AdapterRegistry:
    """Only a host-owned connection can register a live transport; package code gets a view."""

    def __init__(self, server):
        self.server = server
        self.retired = False
        self._callbacks = set()
        self.inflight = {}

    def _cancel_inbound(self, transport):
        tasks = {task for socket, task in self.inflight.values()
                 if socket is transport and task is not asyncio.current_task()}
        for task in tasks:
            task.cancel()
        return tasks

    async def attach(self, bot_id, transport):
        from plugin_bot_hooks import BotConnectionState

        if self.retired:
            raise Unsupported("adapter generation has stopped")
        await transport.accept()
        if self.retired:
            await transport.close(code=1001)
            raise Unsupported("adapter generation stopped during handshake")
        bot = self.server._bots.get(bot_id)
        expired = set()
        if bot is None or bot.connection_state is BotConnectionState.EXPIRED:
            if bot is not None:
                expired = bot._stop_queues() | bot._cancel_background()
            bot = _Bot(bot_id, transport)
        elif bot.bot is not None and bot.bot is not transport:
            self._cancel_inbound(bot.bot)
        if bot.bot is not transport:
            bot._bind(transport)
        self.server._bots[bot_id] = bot
        self.server._sockets[bot_id] = transport
        bot._start_queues()
        if expired:
            await asyncio.gather(*expired, return_exceptions=True)
            if self.retired or self.server._sockets.get(bot_id) is not transport:
                raise Unsupported("adapter changed during reconnect")
        tasks = []
        for callback in tuple(self.server.bot_connect_def):
            if inspect.iscoroutinefunction(callback):
                # Calling an async hook can itself raise, e.g. if it declares
                # a required argument. The connection has already succeeded.
                try:
                    task = asyncio.create_task(callback())
                except Exception:
                    self._report_failure("Adapter connection callback failed")
                    break
                self._callbacks.add(task)
                task.add_done_callback(self._callbacks.discard)
                tasks.append(task)
            else:
                try:
                    callback()
                except Exception:
                    self._report_failure("Adapter connection callback failed")
        if tasks:
            try:
                await asyncio.gather(*tasks)
            except Exception:
                self._report_failure("Adapter connection callback failed")
        return bot

    @staticmethod
    def _report_failure(message):
        from plugin_logger import logger

        logger.error(message)

    async def detach(self, bot_id, transport):
        if self.server._sockets.get(bot_id) is not transport or transport is None:
            return
        self._cancel_inbound(transport)
        try:
            await transport.close(code=1001)
        except Exception:
            self._report_failure("Adapter close failed")
        finally:
            # A new connection can win while the old transport is closing.
            if self.server._sockets.get(bot_id) is transport:
                self.server._sockets.pop(bot_id)
                bot = self.server._bots[bot_id]
                bot._unbind()
                pending = bot._cancel_background()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)

    async def retire(self):
        self.retired = True
        sockets = tuple(self.server._sockets.values())
        pending = {task for transport in sockets for task in self._cancel_inbound(transport)}
        self.server._sockets.clear()
        for bot in self.server._bots.values():
            if bot.bot is not None:
                bot._unbind()
            pending.update(bot._stop_queues())
            pending.update(bot._cancel_background())
        self.server._bots.clear()
        self.server.bot_connect_def.clear()
        callbacks = self._callbacks - {asyncio.current_task()}
        for task in callbacks:
            task.cancel()
        if callbacks or pending:
            await asyncio.gather(*callbacks | pending, return_exceptions=True)
        for transport in sockets:
            try:
                await transport.close(code=1001)
            except Exception:
                self._report_failure("Adapter close failed")


def _discard_imports(root, previous):
    # Imported helpers can belong to an already successful sibling, or use
    # absolute names. Check their source, not just the failed entry's prefix.
    for name in sorted(set(sys.modules) - previous, reverse=True):
        module = sys.modules.get(name)
        if not isinstance(module, ModuleType):
            continue
        location = vars(module).get("__file__")
        if not isinstance(location, str):
            continue
        source = Path(location)
        if not source.is_relative_to(root) or ".." in source.parts:
            continue
        parent, _, child = name.rpartition(".")
        package = sys.modules.get(parent)
        if isinstance(package, ModuleType) and vars(package).get(child) is module:
            del vars(package)[child]
        if sys.modules.get(name) is module:
            del sys.modules[name]


def load_entry(name, path):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"no importer for {name}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return module


def install_gss(package, server_module, *, layout=None, import_profile=None):
    from plugin_bot_hooks import BotConnectionState
    from service_settings import _active_profile as profile, _grant, check_service_mutation

    declarations = {}
    modules = {}
    importing = set()
    import_memory = {}

    def get_plugin_import_memory():
        return {name: round(mb, 2) for name, mb in import_memory.items()}

    def can_load():
        grant = _grant.get()
        return (
            not registry.retired and import_profile is not None and profile is not None and profile._active
            and grant is not None and grant.writable and grant.profile is profile
        )

    def require_load():
        if not can_load():
            raise Unsupported("loading this profile requires active lifecycle permissions")

    def declare(entries):
        for name, path, kind in entries:
            if name in declarations and declarations[name] != (path, kind):
                raise Unsupported("conflicting package entry declaration")
        for name, path, kind in entries:
            declarations[name] = (path, kind)
            parent = path.parent.parent
            if parent.is_relative_to(layout.root):
                registry.imports.add_path(parent)

    class GsServer(_ServerRegistry):
        _instance = None
        is_initialized = False
        is_load = False
        bot_connect_def = set()

        def __new__(cls):
            if cls._instance is None:
                cls._instance = super().__new__(cls)
            return cls._instance

        @classmethod
        def on_bot_connect(cls, func: Callable):
            check_service_mutation()
            if registry.retired:
                raise Unsupported("adapter generation has stopped")
            cls.bot_connect_def.difference_update([
                old for old in cls.bot_connect_def
                if (old.__module__, old.__name__) == (func.__module__, func.__name__)
            ])
            cls.bot_connect_def.add(func)
            return func

        async def load_plugins(self, dev_mode=False):
            require_load()
            from gsuid_core.config import core_config

            import_profile(dev_mode)
            core_config.lazy_write_config()

        def load_plugin(self, plugin, dev_mode=False):
            if registry.retired or layout is None:
                raise Unsupported("package discovery requires an active profile")
            entries = layout.load_plugin(plugin, dev_mode)
            if isinstance(entries, list):
                if layout.root.is_dir() and (not entries or entries[0][2] != "single"):
                    from gsuid_core.i18n import discover_and_register_plugin_locales

                    discover_and_register_plugin_locales(layout.root, layout.owner)
                    # Discovery is also a public read API. Only the owning load
                    # scope can add requirements to this generation's queue.
                    if can_load():
                        project = layout._checked(layout.root / "pyproject.toml")
                        if project.is_file():
                            server_module.check_pyproject(project)
                            if server_module.has_pending_installs():
                                from gsuid_core.logger import logger

                                logger.warning(
                                    "Plugin dependency changes pending. Rebuild the private worker "
                                    "environment to apply them. Automatic installation is disabled."
                                )
                registry.imports.add_path(layout.root.parent)
                declare(entries)
            return entries

        def cached_import(self, module_name, filepath, _type):
            if registry.retired or layout is None:
                raise Unsupported("package import requires an active profile")
            path = Path(filepath).absolute()
            if not declarations:
                self.load_plugin(layout.owner)
            if declarations.get(module_name) != (path, _type) or path.resolve() != path:
                raise Unsupported("module does not match this generation's package declaration")
            if module_name in modules:
                return modules[module_name]
            if module_name in importing:
                return sys.modules[module_name]
            check_service_mutation()
            if module_name in sys.modules:
                spec = getattr(sys.modules[module_name], "__spec__", None)
                origin = getattr(spec, "origin", None)
                if not origin or Path(origin).absolute() != path:
                    raise Unsupported("already imported module belongs to another source")
                if getattr(spec, "_initializing", False):
                    return sys.modules[module_name]
                modules[module_name] = sys.modules[module_name]
                return modules[module_name]
            import psutil
            from plugin_sdk import service_registration

            process = psutil.Process()
            before = process.memory_info().rss
            importing.add(module_name)
            try:
                with service_registration(modules, import_memory) as undo:
                    undo.callback(_discard_imports, layout.root, set(sys.modules))
                    module = load_entry(module_name, path)
                parts = module_name.split(".")
                owner = parts[1] if len(parts) > 1 and parts[0] in ("plugins", "buildin_plugins") else (
                    path.stem if _type == "single" else path.parent.stem
                )
                delta = (process.memory_info().rss - before) / (1024 * 1024)
                import_memory[owner] = import_memory.get(owner, 0.0) + delta
                modules[module_name] = module
                return module
            finally:
                importing.discard(module_name)

        def bind_loaded_meta_plugin(self, info, modules):
            if registry.retired or layout is None or info.plugin_name != layout.owner:
                raise Unsupported("infrastructure provider belongs to another generation")
            from gsuid_core.logger import logger
            from gsuid_core.meta_plugins import bind_meta_plugin_facade

            names = []
            for name, path, kind in modules:
                if declarations.get(name) != (path, kind):
                    raise Unsupported("infrastructure module is outside this profile")
                names.append(name)
            if not bind_meta_plugin_facade(info.provides, info.plugin_name, names):
                logger.warning("Infrastructure plugin has no loaded API facade")

    if layout is not None:
        def load_dir_plugins(self, plugin, plugin_parent, nest=False, dev_mode=False):
            require_load()
            if layout.resolve_plugin_path(layout.owner) != layout.root:
                raise Unsupported("directory is not the selected package")
            entries = layout.load_dir_plugins(plugin, plugin_parent, nest, dev_mode)
            declare(entries)
            return entries

        GsServer.resolve_plugin_path = staticmethod(layout.resolve_plugin_path)
        GsServer.load_dir_plugins = load_dir_plugins
        server_module.should_load_plugin = layout.should_load_plugin

    GsServer.__module__ = "gsuid_core.server"
    GsServer.__qualname__ = "GsServer"
    instance = GsServer()
    registry = AdapterRegistry(instance)
    if layout is not None:
        from plugin_package_finder import ProfileImports

        registry.imports = ProfileImports(package, layout)
        from gsuid_core.plugin_package_finder import install_plugin_package_finder

        server_module.install_plugin_package_finder = install_plugin_package_finder

    async def load_gss(dev_mode=False):
        if not instance.is_load:
            require_load()
            from gsuid_core.aps import remove_repeat_job

            instance.is_load = True
            await instance.load_plugins(dev_mode)
            remove_repeat_job()

    server_module.GsServer = GsServer
    server_module._Bot = _Bot
    server_module.BotConnectionState = BotConnectionState
    if "gsuid_core.bot" in sys.modules:
        sys.modules["gsuid_core.bot"]._Bot = _Bot
        sys.modules["gsuid_core.bot"].BOT_RETAIN_TIMEOUT = BOT_RETAIN_TIMEOUT
    if "gsuid_core.handler" in sys.modules:
        sys.modules["gsuid_core.handler"]._Bot = _Bot
    server_module.normalize_name = normalize_name
    server_module.get_plugin_import_memory = get_plugin_import_memory
    module = package("gsuid_core.gss")
    module.GsServer = GsServer
    module.gss, module.load_gss = instance, load_gss
    return registry
